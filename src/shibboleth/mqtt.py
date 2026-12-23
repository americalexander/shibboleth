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
    receiver/main/volume_step/set        -> up | down
    receiver/zone2/source/set            -> 10
    receiver/main/tuner_frequency/set    -> 10055
    receiver/zone2/preset/set            -> 3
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
import threading
import time
from copy import deepcopy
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


def _parse_direction(value: str) -> str:
    lowered = value.lower()
    if lowered not in {"up", "down"}:
        raise CommandError(f"expected up/down, got {_shorten(value)!r}")
    return lowered


def _parse_tuner_frequency(value: str) -> str:
    if not re.fullmatch(r"[0-9]{5}", value):
        raise CommandError("tuner frequency must contain five decimal digits")
    return value


# field -> (payload parser, driver method). tuner_frequency and volume_step use
# the tuner and volume capabilities (see _FIELD_CAPABILITY).
_ZONE_COMMANDS = {
    "power": (_parse_bool, "set_power"),
    "mute": (_parse_bool, "set_mute"),
    "volume": (_parse_float, "set_volume"),
    "volume_step": (_parse_direction, "step_volume"),
    "source": (_parse_source_token, "set_source"),
    "tuner_frequency": (_parse_tuner_frequency, "set_tuner_frequency"),
    "preset": (_parse_int, "set_preset"),
}
_FIELD_CAPABILITY = {"tuner_frequency": "tuner", "volume_step": "volume"}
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
        self._connection_lock = threading.Lock()
        self._connect_failures = 0
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.enable_logger(logging.getLogger(__name__ + ".paho"))
        if config.username is not None:
            self.client.username_pw_set(config.username, config.password)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.on_connect_fail = self._on_connect_fail
        self.client.on_subscribe = self._on_subscribe
        self.client.on_publish = self._on_publish

    def _topic(self, suffix: str) -> str:
        return f"{self.config.base_topic}/{suffix}"

    # -- connection handling -------------------------------------------------

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            # Paho keeps retrying with backoff; credentials may be fixed
            # broker-side, so this is logged rather than treated as fatal.
            self._log_connect_failure(reason_code)
            return
        with self._connection_lock:
            failures = self._connect_failures
            self._connect_failures = 0
        logger.info("MQTT connected to %s:%s recovered_after_attempts=%d",
                    self.config.host, self.config.port, failures)
        # Subscriptions do not survive a clean session, so redo them on every
        # connect, then republish everything: QoS 0 publishes made while the
        # broker was unreachable were dropped, leaving retained state stale.
        for suffix in ("+/+/set", "sources/+/+/set"):
            topic = self._topic(suffix)
            rc, mid = client.subscribe(topic)
            if rc != mqtt.MQTT_ERR_SUCCESS:
                logger.error("MQTT subscription could not be queued topic=%s rc=%s", topic, rc)
            else:
                logger.debug("MQTT subscription queued topic=%s mid=%s", topic, mid)
        self._publish(self._topic("availability"), "online", retain=True)
        self._publish_snapshot()

    def _log_connect_failure(self, reason: Any) -> None:
        with self._connection_lock:
            self._connect_failures += 1
            attempt = self._connect_failures
        level = logging.WARNING if attempt & (attempt - 1) == 0 else logging.DEBUG
        logger.log(level, "MQTT connection failed host=%s port=%d attempt=%d reason=%s (will retry)",
                   self.config.host, self.config.port, attempt, reason)

    def _on_connect_fail(self, client, userdata) -> None:
        self._log_connect_failure("broker unavailable")

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties) -> None:
        if any(code.is_failure for code in reason_codes):
            logger.error("MQTT subscription rejected mid=%s reason_codes=%s", mid, reason_codes)
        else:
            logger.debug("MQTT subscription confirmed mid=%s", mid)

    def _on_publish(self, client, userdata, mid, reason_code, properties) -> None:
        if reason_code.is_failure:
            logger.error("MQTT publication failed mid=%s reason=%s", mid, reason_code)
        else:
            # All bridge publishes use QoS 0: completion is network transfer,
            # not a broker acknowledgment or proof of downstream delivery.
            logger.debug("MQTT QoS0 transmission completed mid=%s", mid)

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
            logger.warning("rejected command on %s (validation/readiness failure)", msg.topic)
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
        capability = _FIELD_CAPABILITY.get(field, field)
        if field not in table or not getattr(known[owner], capability, False):
            raise CommandError(f"{label} {owner!r} does not support {_shorten(field)!r}")

        snapshot = getattr(self.driver, "snapshot_state", None)
        state = snapshot() if snapshot is not None else deepcopy(self.driver.state)
        standby_control = (
            self.driver.standby and kind == "zone" and field in {"power", "source"}
        )
        if not (state.connected and (state.ready or standby_control)):
            raise CommandError("receiver is not connected")

        parser, method = table[field]
        argument = parser(value)
        started = time.monotonic()
        logger.debug("dispatching MQTT command kind=%s owner=%s field=%s", kind, owner, field)
        result = getattr(self.driver, method)(owner, argument)
        if result is not None and not result.accepted:
            raise CommandError(result.message or "command rejected")
        logger.info("MQTT command kind=%s owner=%s field=%s accepted=%s confirmed=%s state_changed=%s elapsed=%.3fs",
                    kind, owner, field, result.accepted if result is not None else "unknown",
                    result.confirmed if result is not None else "unknown",
                    result.state_changed if result is not None else "unknown", time.monotonic() - started)

    def _publish(self, topic: str, payload: str, *, retain: bool):
        info = self.client.publish(topic, payload, retain=retain)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            level = logging.DEBUG if info.rc == mqtt.MQTT_ERR_NO_CONN else logging.ERROR
            logger.log(level, "MQTT publication not queued topic=%s rc=%s", topic, info.rc)
        else:
            logger.debug("MQTT publication queued topic=%s mid=%s retain=%s", topic, info.mid, retain)
        return info

    def _publish_error(self, topic: str, error: str) -> None:
        payload = json.dumps({"topic": topic, "error": error})
        self._publish(self._topic("errors"), payload, retain=False)

    # -- state publication ---------------------------------------------------

    def _state_topic(self, zone: str | None, source: str | None, field: str) -> str:
        if source is not None:
            return self._topic(f"sources/{source}/{field}/state")
        if zone is not None:
            return self._topic(f"{zone}/{field}/state")
        return self._topic(f"{field}/state")

    def publish_event(self, event: ReceiverEvent) -> None:
        topic = self._state_topic(event.zone, event.source, event.field)
        self._publish(topic, format_value(event.value), retain=True)

    def publish_connection_state(self, state: Any) -> None:
        """Publish the serial lifecycle state so consumers can tell when the
        retained values below are last-known rather than current."""
        value = format_value(state)
        with self._connection_lock:
            self._connection_state = value
        self._publish(self._topic("connection"), value, retain=True)

    def _publish_snapshot(self) -> None:
        with self._connection_lock:
            connection_state = self._connection_state
        if connection_state is not None:
            self._publish(self._topic("connection"), connection_state, retain=True)
        state = self.driver.state
        count = 0
        for zone, zone_state in list(state.zones.items()):
            count += self._publish_object(zone, None, zone_state)
        for source, source_state in list(state.sources.items()):
            count += self._publish_object(None, source, source_state)
        logger.info("MQTT retained snapshot attempted publications=%d", count)

    def _publish_object(self, zone: str | None, source: str | None, obj: Any) -> int:
        count = 0
        for f in fields(obj):
            value = getattr(obj, f.name)
            if f.name == "extras":
                for key, extra in list(value.items()):
                    topic = self._state_topic(zone, source, f"extras/{key}")
                    self._publish(topic, format_value(extra), retain=True)
                    count += 1
            elif not _is_unknown(value):
                topic = self._state_topic(zone, source, f.name)
                self._publish(topic, format_value(value), retain=True)
                count += 1
        return count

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
                info = self._publish(
                    self._topic("availability"), "offline", retain=True
                )
                info.wait_for_publish(timeout=2.0)
        except Exception:
            logger.debug("could not publish offline availability", exc_info=True)
        self.client.disconnect()
        self.client.loop_stop()
