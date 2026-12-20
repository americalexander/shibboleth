"""Application composition root.

This is where configuration chooses exactly one receiver implementation.
Nothing below this point needs to know the wire protocol.

For production use with automatic recovery, use ReceiverApplication.
For testing or manual control, use the driver directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging

from .lifecycle import BackoffConfig, HealthCheckConfig
from .managed_driver import ManagedReceiverDriver
from .mqtt import MQTTAdapter, MQTTConfig
from .protocol.iscp import ISCPProtocol
from .receiver.sr_h1000 import SRH1000Driver
from .receiver.tx_sr706 import TXSR706Driver
from .state import StateManager
from .transport import PySerialTransport, SerialConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AppConfig:
    receiver_type: str
    serial: SerialConfig
    mqtt: MQTTConfig
    backoff: BackoffConfig | None = None
    log_level: str = "INFO"
    log_levels: dict[str, str] = field(default_factory=dict)
    health_check: HealthCheckConfig | None = None
    response_timeout: float = ISCPProtocol.RESPONSE_TIMEOUT


class ReceiverApplication:
    """High-level receiver application with automatic recovery.

    The serial link and the MQTT connection are independent failure domains;
    each reconnects on its own with exponential backoff.
    """

    def __init__(self, config: AppConfig) -> None:
        transport = PySerialTransport(config.serial)

        if config.receiver_type == "sr_h1000":
            driver = SRH1000Driver(transport)
        elif config.receiver_type == "tx_sr706":
            driver = TXSR706Driver(transport, response_timeout=config.response_timeout)
        else:
            raise ValueError(f"unsupported receiver type: {config.receiver_type}")

        self.state = StateManager(driver.snapshot_state)
        driver.add_event_sink(self.state.apply)
        self.managed_driver = ManagedReceiverDriver(
            driver, transport, config.backoff, config.health_check
        )
        self.mqtt = MQTTAdapter(config.mqtt, self.managed_driver.driver, self.state.apply)
        self.state.add_listener(self.mqtt.publish_event)
        self.lifecycle.add_state_listener(self.mqtt.publish_connection_state)

    @property
    def driver(self):
        """Access to the underlying driver for direct commands."""
        return self.managed_driver.driver

    @property
    def lifecycle(self):
        """Access to connection lifecycle for monitoring."""
        return self.managed_driver.lifecycle

    def start(self) -> None:
        """Start MQTT and the serial lifecycle; both run in background threads."""
        logger.info("starting receiver application model=%s", self.driver.capabilities.model)
        try:
            self.mqtt.start()
            self.managed_driver.start()
        except Exception:
            try:
                self.mqtt.stop()
            except Exception:
                logger.exception("failed to stop MQTT after receiver startup failure")
            raise

    def stop(self) -> None:
        """Stop the serial lifecycle, then MQTT (so the final state is published)."""
        try:
            self.managed_driver.stop()
        except Exception:
            try:
                self.mqtt.stop()
            except Exception:
                logger.exception("failed to stop MQTT after receiver shutdown failure")
            raise
        else:
            self.mqtt.stop()
            logger.info("receiver application stopped")

