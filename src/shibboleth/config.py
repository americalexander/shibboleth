"""YAML deployment configuration.

Example (TX-SR706)::

    receiver:
      type: tx_sr706
      response_timeout: 0.5      # optional ISCP response wait after transmission
      serial:
        device: /dev/serial/by-id/usb-...
        baudrate: 9600          # optional; defaults per receiver type
      reconnect:                # optional serial reconnect backoff
        initial_delay: 1
        multiplier: 2
        max_delay: 60
      health_check:             # optional receiver liveness/freshness checks
        interval: 30
        timeout: 2
        inactivity_timeout: 120

    mqtt:
      host: mqtt.example
      port: 1883
      username: shibboleth
      password: "..."           # quote it; keep the file mode 0600
      base_topic: receiver
      reconnect_min_delay: 1
      reconnect_max_delay: 60

    logging:
      level: INFO

Unknown keys are rejected so that a typo cannot silently fall back to a
default.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from typing import Any

import yaml

from .app import AppConfig
from .lifecycle import BackoffConfig, HealthCheckConfig
from .mqtt import MQTTConfig
from .protocol.iscp import ISCPProtocol
from .transport import SerialConfig

DEFAULT_BAUDRATES = {"sr_h1000": 57600, "tx_sr706": 9600}
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class ConfigError(ValueError):
    """The configuration file is missing, unreadable, or invalid."""


def load_config(path: str | os.PathLike[str]) -> AppConfig:
    try:
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    return parse_config(data)


def parse_config(data: Any) -> AppConfig:
    root = _mapping(data, "configuration", {"receiver", "mqtt", "logging"})
    receiver = _mapping(
        _require(root, "receiver", "configuration"),
        "receiver", {"type", "serial", "reconnect", "health_check", "response_timeout"},
    )
    mqtt = _mapping(
        _require(root, "mqtt", "configuration"),
        "mqtt",
        {"host", "port", "username", "password", "base_topic",
         "reconnect_min_delay", "reconnect_max_delay"},
    )

    receiver_type = _string(_require(receiver, "type", "receiver"), "receiver.type")
    if receiver_type not in DEFAULT_BAUDRATES:
        choices = ", ".join(sorted(DEFAULT_BAUDRATES))
        raise ConfigError(f"receiver.type must be one of: {choices}")

    response_timeout = ISCPProtocol.RESPONSE_TIMEOUT
    if "response_timeout" in receiver:
        if receiver_type != "tx_sr706":
            raise ConfigError("receiver.response_timeout is only supported for tx_sr706")
        response_timeout = _number(receiver["response_timeout"], "receiver.response_timeout")
        if not math.isfinite(response_timeout) or response_timeout <= 0:
            raise ConfigError("receiver.response_timeout must be finite and greater than 0")

    serial = _mapping(
        _require(receiver, "serial", "receiver"),
        "receiver.serial", {"device", "baudrate"},
    )
    serial_config = SerialConfig(
        device=_string(_require(serial, "device", "receiver.serial"), "receiver.serial.device"),
        baudrate=_integer(
            serial.get("baudrate", DEFAULT_BAUDRATES[receiver_type]),
            "receiver.serial.baudrate", minimum=1,
        ),
    )

    backoff = None
    if receiver.get("reconnect") is not None:
        reconnect = _mapping(
            receiver["reconnect"], "receiver.reconnect",
            {"initial_delay", "multiplier", "max_delay"},
        )
        try:
            backoff = BackoffConfig(**{
                key: _number(value, f"receiver.reconnect.{key}")
                for key, value in reconnect.items()
            })
        except ValueError as exc:
            raise ConfigError(f"receiver.reconnect: {exc}") from exc

    health_check = None
    if receiver.get("health_check") is not None:
        health = _mapping(
            receiver["health_check"], "receiver.health_check",
            {"interval", "timeout", "inactivity_timeout"},
        )
        try:
            health_check = HealthCheckConfig(**{
                key: _number(value, f"receiver.health_check.{key}")
                for key, value in health.items()
            })
        except ValueError as exc:
            raise ConfigError(f"receiver.health_check: {exc}") from exc

    min_delay = _number(mqtt.get("reconnect_min_delay", 1.0), "mqtt.reconnect_min_delay")
    max_delay = _number(mqtt.get("reconnect_max_delay", 60.0), "mqtt.reconnect_max_delay")
    if min_delay <= 0 or max_delay < min_delay:
        raise ConfigError(
            "mqtt.reconnect_min_delay must be > 0 and <= mqtt.reconnect_max_delay"
        )

    base_topic = _string(mqtt.get("base_topic", "receiver"), "mqtt.base_topic")
    if base_topic != base_topic.strip("/") or any(c in base_topic for c in "+#"):
        raise ConfigError(
            "mqtt.base_topic must not contain wildcards or leading/trailing '/'"
        )

    mqtt_config = MQTTConfig(
        host=_string(_require(mqtt, "host", "mqtt"), "mqtt.host"),
        port=_integer(mqtt.get("port", 1883), "mqtt.port", minimum=1, maximum=65535),
        username=_optional_string(mqtt.get("username"), "mqtt.username"),
        password=_optional_string(mqtt.get("password"), "mqtt.password"),
        base_topic=base_topic,
        reconnect_min_delay=min_delay,
        reconnect_max_delay=max_delay,
    )

    logging_section = _mapping(root.get("logging") or {}, "logging", {"level", "loggers"})
    level = _string(logging_section.get("level", "INFO"), "logging.level").upper()
    if level not in LOG_LEVELS:
        raise ConfigError(f"logging.level must be one of: {', '.join(LOG_LEVELS)}")
    overrides = logging_section.get("loggers", {})
    if not isinstance(overrides, Mapping):
        raise ConfigError("logging.loggers must be a mapping")
    log_levels = {}
    for name, value in overrides.items():
        if not isinstance(name, str) or not (
            name == "shibboleth" or name.startswith("shibboleth.")
        ) or any(not part.isidentifier() for part in name.split(".")):
            raise ConfigError("logging.loggers names must be shibboleth logger names")
        override = _string(value, f"logging.loggers.{name}").upper()
        if override not in LOG_LEVELS:
            raise ConfigError(f"logging.loggers.{name} must be one of: {', '.join(LOG_LEVELS)}")
        log_levels[name] = override

    return AppConfig(
        receiver_type=receiver_type,
        serial=serial_config,
        mqtt=mqtt_config,
        backoff=backoff,
        log_level=level,
        log_levels=log_levels,
        health_check=health_check,
        response_timeout=response_timeout,
    )


def _mapping(value: Any, name: str, allowed: set[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{name} must be a mapping")
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ConfigError(
            f"unknown key(s) in {name}: {', '.join(unknown)} "
            f"(allowed: {', '.join(sorted(allowed))})"
        )
    return value


def _require(section: Mapping[str, Any], key: str, where: str) -> Any:
    if section.get(key) is None:
        raise ConfigError(f"{where}: missing required key '{key}'")
    return section[key]


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty string")
    return value


def _optional_string(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string (quote it in YAML)")
    return value


def _integer(value: Any, name: str, minimum: int | None = None,
             maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer")
    if (minimum is not None and value < minimum) or (
        maximum is not None and value > maximum
    ):
        raise ConfigError(f"{name} is out of range ({value})")
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a number")
    return float(value)
