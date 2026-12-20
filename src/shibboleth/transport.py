"""Concrete serial transport.

The rest of the application receives a byte-stream abstraction rather than a
pyserial object. This makes protocol tests independent of real hardware.
"""

from __future__ import annotations

import threading
import time
import logging
from dataclasses import dataclass

import serial

from .contracts import SerialTransport

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SerialConfig:
    device: str
    baudrate: int
    timeout: float = 0.05
    write_timeout: float = 1.0


class PySerialTransport(SerialTransport):
    """Thread-safe pyserial-backed byte-stream transport."""

    def __init__(self, config: SerialConfig) -> None:
        self.config = config
        self._serial: serial.Serial | None = None
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._write_lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        with self._lock:
            return bool(self._serial and self._serial.is_open)

    def open(self) -> None:
        with self._lifecycle_lock, self._lock:
            if self.is_open:
                return
            self._serial = serial.Serial(
                port=self.config.device,
                baudrate=self.config.baudrate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=self.config.timeout,
                write_timeout=self.config.write_timeout,
                xonxoff=False,
                rtscts=False,
                dsrdtr=False,
            )
            logger.debug("serial opened device=%s baudrate=%d", self.config.device, self.config.baudrate)

    def close(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                port = self._serial
                self._serial = None
            if port is not None:
                # Reject new I/O before waiting for in-flight reads and writes.
                with self._write_lock, self._read_lock:
                    port.close()
                logger.debug("serial closed device=%s", self.config.device)

    def _open_port(self) -> serial.Serial:
        with self._lock:
            if self._serial is None or not self._serial.is_open:
                raise RuntimeError("serial transport is not open")
            return self._serial

    def write(self, data: bytes) -> None:
        with self._write_lock:
            port = self._open_port()
            if port.write(data) != len(data):
                raise serial.SerialTimeoutException("serial write did not transmit the complete command")

    def read(self, size: int = 1) -> bytes:
        with self._read_lock:
            return self._open_port().read(size)

    def read_until(self, terminator: bytes, size: int = 4096) -> bytes:
        """Read through a terminator.

        This uses a bounded manual loop rather than assuming every protocol
        has pyserial's exact framing behavior.
        """
        if not terminator:
            raise ValueError("terminator must not be empty")

        buf = bytearray()
        deadline = time.monotonic() + max(self.config.timeout, 0.01) * max(size, 1)

        while len(buf) < size:
            if time.monotonic() > deadline:
                break
            chunk = self.read(1)
            if not chunk:
                continue
            buf.extend(chunk)
            if buf.endswith(terminator):
                break

        return bytes(buf)
