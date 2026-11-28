"""Thin MQTT adapter.

The MQTT adapter exposes normalized receiver semantics. It does not know
ISCP command strings or SSP opcodes.

Topic layout:

    receiver/availability                      MQTT bridge online/offline (LWT)
    receiver/connection                        serial lifecycle state (retained)
    receiver/errors                            command errors (JSON, not retained)
    receiver/<zone>/<field>/set
    receiver/<zone>/<field>/state
    receiver/sources/<source>/<field>/set
    receiver/sources/<source>/<field>/state

Examples:

    receiver/main/power/set              -> on
    receiver/main/volume/set             -> 35
    receiver/zone2/source/set            -> 10
    receiver/sources/sirius/power/set    -> on
    receiver/sources/sirius/channel/set  -> 42

A command that is malformed, out of range, unsupported, or fails on the
device never raises out of the MQTT callback. It is reported on
``receiver/errors`` as ``{"topic": "<set topic>", "error": "<message>"}``.

Retained ``/set`` messages are ignored: replaying a stale command on every
broker reconnect would be unsafe.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any, Callable

import paho.mqtt.client as mqtt

from .contracts import ReceiverDriver, ReceiverEvent

logger = logging.getLogger(__name__)

MAX_PAYLOAD_BYTES = 256
_SOURCE_TOKEN = re.compile(r"[A-Za-z0-9]{1,8}")
_TRUE = {"on", "1", "true"}
_FALSE = {"off", "0", "false"}


@dataclass(frozen=True)
class MQTTConfig:
    host: str
    port: int = 1883
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    base_topic: str = "receiver"
    reconnect_min_delay: float = 1.0
    reconnect_max_delay: float = 60.0


class CommandError(ValueError):
    """A command that cannot be executed; the message is safe to publish."""


def _shorten(value: str) -> str:
    return value if len(value) <= 40 else value[:37] + "..."


def _parse_bool(value: str) -> bool:
    lowered = value.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise CommandError(f"expected on/off, got {_shorten(value)!r}")


def _parse_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise CommandError(f"expected a number, got {_shorten(value)!r}") from None
    if not math.isfinite(number):
        raise CommandError(f"expected a finite number, got {_shorten(value)!r}")
    return number


def _parse_int(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        raise CommandError(f"expected an integer, got {_shorten(value)!r}") from None


def _parse_source_token(value: str) -> str:
    # Reaches the serial line verbatim on some receivers, so reject anything
    # that is not a short alphanumeric token (notably CR/LF).
    if not _SOURCE_TOKEN.fullmatch(value):
        raise CommandError(f"invalid source selector {_shorten(value)!r}")
    return value


# field -> (payload parser, driver method). Capability attribute == field.
_ZONE_COMMANDS = {
    "power": (_parse_bool, "set_power"),
    "mute": (_parse_bool, "set_mute"),
    "volume": (_parse_float, "set_volume"),
    "source": (_parse_source_token, "set_source"),
}
_SOURCE_COMMANDS = {
    "power": (_parse_bool, "set_source_power"),
    "mute": (_parse_bool, "set_source_mute"),
    "volume": (_parse_float, "set_source_volume"),
    "channel": (_parse_int, "set_source_channel"),
}


def format_value(value: Any) -> str:
    """Render a state value for MQTT (``str()`` of a str-Enum is not its value)."""
    if isinstance(value, Enum):
        return str(value.value)
    return str(value)


def _is_unknown(value: Any) -> bool:
    return value is None or (isinstance(value, Enum) and value.value == "unknown")


class MQTTAdapter:
    """Translate MQTT messages to normalized driver calls."""

    def __init__(
        self,
        config: MQTTConfig,
        driver: ReceiverDriver,
        event_sink: Callable[[ReceiverEvent], None],
    ) -> None:
        self.config = config
        self.driver = driver
        self.event_sink = event_sink
        self._connection_state: str | None = None
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if config.username is not None:
            self.client.username_pw_set(config.username, config.password)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def _topic(self, suffix: str) -> str:
        return f"{self.config.base_topic}/{suffix}"

    # -- connection handling -------------------------------------------------

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            # Paho keeps retrying with backoff; credentials may be fixed
            # broker-side, so this is logged rather than treated as fatal.
            logger.error(
                "MQTT broker %s:%s refused connection: %s (will retry)",
                self.config.host, self.config.port, reason_code,
            )
            return
        logger.info("MQTT connected to %s:%s", self.config.host, self.config.port)
        # Subscriptions do not survive a clean session, so redo them on every
        # connect, then republish everything: QoS 0 publishes made while the
        # broker was unreachable were dropped, leaving retained state stale.
        client.subscribe(self._topic("+/+/set"))
        client.subscribe(self._topic("sources/+/+/set"))
        client.publish(self._topic("availability"), "online", retain=True)
        self._publish_snapshot()

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            logger.warning("MQTT connection lost: %s (reconnecting)", reason_code)
        else:
            logger.info("MQTT disconnected")

    # -- commands ------------------------------------------------------------

    def _on_message(self, client, userdata, msg) -> None:
        try:
            self._handle_command(msg)
        except CommandError as exc:
            logger.warning("rejected command on %s: %s", msg.topic, exc)
            self._publish_error(msg.topic, str(exc))
        except Exception as exc:  # never let an exception kill the Paho thread
            logger.exception("command on %s failed", msg.topic)
            detail = str(exc) or type(exc).__name__
            self._publish_error(msg.topic, detail)

    def _handle_command(self, msg) -> None:
        prefix = self.config.base_topic + "/"
        if not msg.topic.startswith(prefix):
            return
        parts = msg.topic[len(prefix):].split("/")

        if len(parts) == 3 and parts[2] == "set":
            kind, owner, field = "zone", parts[0], parts[1]
        elif len(parts) == 4 and parts[0] == "sources" and parts[3] == "set":
            kind, owner, field = "source", parts[1], parts[2]
        else:
            return

        if getattr(msg, "retain", False):
            logger.warning("ignoring retained command on %s", msg.topic)
            return
        if len(msg.payload) > MAX_PAYLOAD_BYTES:
            raise CommandError("payload too large")
        try:
            value = msg.payload.decode("utf-8").strip()
        except UnicodeDecodeError:
            raise CommandError("payload is not valid UTF-8") from None

        caps = self.driver.capabilities
        if kind == "zone":
            table, known, label = _ZONE_COMMANDS, caps.zones, "zone"
        else:
            table, known, label = _SOURCE_COMMANDS, caps.sources, "source"

        if owner not in known:
            raise CommandError(f"unknown {label} {_shorten(owner)!r}")
        if field not in table or not getattr(known[owner], field, False):
            raise CommandError(f"{label} {owner!r} does not support {_shorten(field)!r}")

        state = self.driver.state
        if not (state.connected and state.ready):
            raise CommandError("receiver is not connected")

        parser, method = table[field]
        argument = parser(value)
        result = getattr(self.driver, method)(owner, argument)
        if result is not None and not result.accepted:
            raise CommandError(result.message or "command rejected")

    def _publish_error(self, topic: str, error: str) -> None:
        payload = json.dumps({"topic": topic, "error": error})
        self.client.publish(self._topic("errors"), payload, retain=False)

    # -- state publication ---------------------------------------------------

    def _state_topic(self, zone: str | None, source: str | None, field: str) -> str:
        if source is not None:
            return self._topic(f"sources/{source}/{field}/state")
        if zone is not None:
            return self._topic(f"{zone}/{field}/state")
        return self._topic(f"{field}/state")

    def publish_event(self, event: ReceiverEvent) -> None:
        topic = self._state_topic(event.zone, event.source, event.field)
        self.client.publish(topic, format_value(event.value), retain=True)

    def publish_connection_state(self, state: Any) -> None:
        """Publish the serial lifecycle state so consumers can tell when the
        retained values below are last-known rather than current."""
        self._connection_state = format_value(state)
        self.client.publish(
            self._topic("connection"), self._connection_state, retain=True
        )

    def _publish_snapshot(self) -> None:
        if self._connection_state is not None:
            self.client.publish(
                self._topic("connection"), self._connection_state, retain=True
            )
        state = self.driver.state
        for zone, zone_state in list(state.zones.items()):
            self._publish_object(zone, None, zone_state)
        for source, source_state in list(state.sources.items()):
            self._publish_object(None, source, source_state)

    def _publish_object(self, zone: str | None, source: str | None, obj: Any) -> None:
        for f in fields(obj):
            value = getattr(obj, f.name)
            if f.name == "extras":
                for key, extra in list(value.items()):
                    topic = self._state_topic(zone, source, f"extras/{key}")
                    self.client.publish(topic, format_value(extra), retain=True)
            elif not _is_unknown(value):
                topic = self._state_topic(zone, source, f.name)
                self.client.publish(topic, format_value(value), retain=True)

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Begin connecting in the background.

        Never raises for an unreachable broker: Paho retries with backoff, so
        MQTT can come up after (or independently of) the serial link.
        """
        self.client.will_set(self._topic("availability"), "offline", retain=True)
        self.client.reconnect_delay_set(
            min_delay=self.config.reconnect_min_delay,
            max_delay=self.config.reconnect_max_delay,
        )
        self.client.connect_async(self.config.host, self.config.port)
        self.client.loop_start()

    def stop(self) -> None:
        try:
            if self.client.is_connected():
                info = self.client.publish(
                    self._topic("availability"), "offline", retain=True
                )
                info.wait_for_publish(timeout=2.0)
        except Exception:
            logger.debug("could not publish offline availability", exc_info=True)
        self.client.disconnect()
        self.client.loop_stop()
