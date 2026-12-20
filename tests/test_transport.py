import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import serial

from shibboleth.transport import PySerialTransport, SerialConfig


def test_blocking_read_does_not_block_write_and_close_waits_for_io(monkeypatch):
    reading = threading.Event()
    release_read = threading.Event()
    written = threading.Event()
    closed = threading.Event()

    class SerialPort:
        is_open = True

        def read(self, size):
            reading.set()
            assert release_read.wait(2)
            assert not closed.is_set()
            return b"x"

        def write(self, data):
            assert not closed.is_set()
            written.set()
            return len(data)

        def flush(self):
            raise AssertionError("unbounded output drain must not be used")

        def close(self):
            self.is_open = False
            closed.set()

    monkeypatch.setattr("shibboleth.transport.serial.Serial", lambda **kwargs: SerialPort())
    transport = PySerialTransport(SerialConfig("test", 9600))
    transport.open()
    with ThreadPoolExecutor(max_workers=3) as pool:
        read = pool.submit(transport.read)
        try:
            assert reading.wait(1)
            write = pool.submit(transport.write, b"command")
            assert written.wait(0.5), "write was blocked by an idle read"
            write.result(1)
            close = pool.submit(transport.close)
            assert not closed.wait(0.05), "port closed while read was active"
        finally:
            release_read.set()
        assert read.result(1) == b"x"
        close.result(1)
    assert closed.is_set()
    assert not transport.is_open


def test_close_waits_for_write_rejects_new_io_and_serializes_reopen(monkeypatch):
    writing = threading.Event()
    release_write = threading.Event()
    close_waiting = threading.Event()
    closed = threading.Event()
    opened_again = threading.Event()

    class SerialPort:
        is_open = True

        def write(self, data):
            writing.set()
            assert release_write.wait(2)
            assert not closed.is_set()
            return len(data)

        def close(self):
            assert release_write.is_set()
            self.is_open = False
            closed.set()

    ports = []

    def open_port(**kwargs):
        if ports:
            assert closed.is_set()
            opened_again.set()
        port = SerialPort()
        ports.append(port)
        return port

    monkeypatch.setattr("shibboleth.transport.serial.Serial", open_port)
    transport = PySerialTransport(SerialConfig("test", 9600))
    transport.open()
    with ThreadPoolExecutor(max_workers=3) as pool:
        write = pool.submit(transport.write, b"command")
        try:
            assert writing.wait(1)

            def close_port():
                close_waiting.set()
                transport.close()

            close = pool.submit(close_port)
            assert close_waiting.wait(1)
            # Wait until close has detached the port, not just started.
            deadline = time.monotonic() + 1
            while transport.is_open and time.monotonic() < deadline:
                time.sleep(0.001)
            assert not transport.is_open
            with pytest.raises(RuntimeError, match="not open"):
                transport.read()
            reopen = pool.submit(transport.open)
            assert not opened_again.wait(0.05)
        finally:
            release_write.set()
        write.result(1)
        close.result(1)
        reopen.result(1)
    assert opened_again.is_set()
    transport.close()


def test_partial_serial_write_is_an_error(monkeypatch):
    from unittest.mock import MagicMock

    port = MagicMock()
    port.write.return_value = 1
    monkeypatch.setattr("shibboleth.transport.serial.Serial", lambda **kwargs: port)
    transport = PySerialTransport(SerialConfig("test", 9600))
    transport.open()
    with pytest.raises(serial.SerialTimeoutException, match="complete command"):
        transport.write(b"command")
    transport.close()
