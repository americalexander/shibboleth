"""Application composition root.

This is where configuration chooses exactly one receiver implementation.
Nothing below this point needs to know the wire protocol.

For production use with automatic recovery, use ReceiverApplication.
For testing or manual control, use the driver directly.
"""

from __future__ import annotations

from dataclasses import dataclass

from .lifecycle import BackoffConfig
from .managed_driver import ManagedReceiverDriver
from .mqtt import MQTTAdapter, MQTTConfig
from .receiver.sr_h1000 import SRH1000Driver
from .receiver.tx_sr706 import TXSR706Driver
from .state import StateManager
from .transport import PySerialTransport, SerialConfig


@dataclass(frozen=True)
class AppConfig:
    receiver_type: str
    serial: SerialConfig
    mqtt: MQTTConfig
    backoff: BackoffConfig | None = None
    log_level: str = "INFO"


class ReceiverApplication:
    """High-level receiver application with automatic recovery.

    The serial link and the MQTT connection are independent failure domains;
    each reconnects on its own with exponential backoff.
    """

    def __init__(self, config: AppConfig) -> None:
        self.state = StateManager()
        transport = PySerialTransport(config.serial)

        if config.receiver_type == "sr_h1000":
            driver = SRH1000Driver(transport, self.state.apply)
        elif config.receiver_type == "tx_sr706":
            driver = TXSR706Driver(transport, self.state.apply)
        else:
            raise ValueError(f"unsupported receiver type: {config.receiver_type}")

        self.managed_driver = ManagedReceiverDriver(driver, transport, config.backoff)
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
        self.mqtt.start()
        self.managed_driver.start()

    def stop(self) -> None:
        """Stop the serial lifecycle, then MQTT (so the final state is published)."""
        self.managed_driver.stop()
        self.mqtt.stop()

