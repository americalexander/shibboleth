import queue
import threading
import time
import logging
import pytest

from shibboleth.protocol.base import ProtocolTimeout
from shibboleth.protocol.iscp import ISCPMessage, ISCPProtocol
from shibboleth.protocol.ssp import LinkOp, SSPFrame, SSPLink, SSPStreamParser


class FakeTransport:
    def __init__(self, on_write=None):
        self._rx = queue.Queue()
        self._open = False
        self._on_write = on_write
        self.writes = []

    @property
    def is_open(self):
        return self._open

    def open(self):
        self._open = True

    def close(self):
        self._open = False

    def write(self, data):
        assert self._open
        self.writes.append(data)
        if self._on_write:
            self._on_write(data, self)

    def read(self, size=1):
        if not self._open:
            raise RuntimeError("closed")
        try:
            return self._rx.get(timeout=0.02)
        except queue.Empty:
            return b""

    def read_until(self, terminator, size=4096):
        raise NotImplementedError

    def inject(self, data):
        for b in data:
            self._rx.put(bytes([b]))


def test_ssp_stream_parser_uses_spec_escape_values():
    frame = SSPFrame(
        proto=0x03,
        modid=0x1B,
        seq=0xA4,
        linkop=LinkOp.MSG,
        payload=bytes([0xA4, 0x1B]),
    )
    wire = frame.encode()
    assert wire[0] == 0xA4
    assert b"\x1b\x53" in wire
    assert b"\x1b\x1b" in wire
    parser = SSPStreamParser()
    assert parser.feed(wire[:3]) == []
    assert parser.feed(wire[3:]) == [frame]


def test_iscp_transaction_lock_wait_is_bounded():
    protocol = ISCPProtocol(FakeTransport())
    protocol._tx_lock.acquire()
    try:
        with pytest.raises(ProtocolTimeout, match="waiting to send ISCP command"):
            protocol.transact("PWR", "QSTN", timeout=0.01)
    finally:
        protocol._tx_lock.release()


def test_iscp_default_accepts_reply_delayed_beyond_50ms():
    timers = []

    def on_write(data, transport):
        timer = threading.Timer(0.1, transport.inject, args=(b"!1PWR01\r",))
        timers.append(timer)
        timer.start()

    protocol = ISCPProtocol(FakeTransport(on_write))
    protocol.start()
    try:
        assert protocol.transact("PWR", "QSTN") == ISCPMessage("PWR", "01")
    finally:
        for timer in timers:
            timer.join(1)
        protocol.stop()


@pytest.mark.parametrize("delay_phase", ["write", "lock"])
def test_iscp_response_budget_starts_after_transmission(delay_phase):
    timers = []

    def on_write(data, transport):
        if delay_phase == "write":
            time.sleep(0.2)
        timer = threading.Timer(0.2, transport.inject, args=(b"!1PWR01\r",))
        timers.append(timer)
        timer.start()

    protocol = ISCPProtocol(FakeTransport(on_write))
    protocol.start()
    if delay_phase == "lock":
        protocol._tx_lock.acquire()
        timer = threading.Timer(0.2, protocol._tx_lock.release)
        timers.append(timer)
        timer.start()
    try:
        assert protocol.transact("PWR", "QSTN", timeout=0.3) == ISCPMessage("PWR", "01")
    finally:
        for timer in timers:
            timer.join(1)
        protocol.stop()


def test_iscp_silence_times_out_and_late_reply_remains_unsolicited():
    events = []
    transport = FakeTransport()
    protocol = ISCPProtocol(transport, response_timeout=0.02, event_sink=events.append)
    protocol.start()
    try:
        with pytest.raises(ProtocolTimeout):
            protocol.transact("PWR", "QSTN")
        assert protocol._expected_command is None
        protocol._feed(b"!1PWR01\r")
        assert events == [ISCPMessage("PWR", "01")]
        transport._on_write = lambda data, port: port.inject(b"!1PWR00\r")
        assert protocol.transact("PWR", "QSTN", timeout=0.5) == ISCPMessage("PWR", "00")
    finally:
        protocol.stop()


def test_tx_health_check_total_deadline_includes_transmission():
    from shibboleth.receiver.tx_sr706 import TXSR706Driver

    def on_write(data, transport):
        time.sleep(0.15)

    driver = TXSR706Driver(FakeTransport(on_write))
    driver.start()
    try:
        with pytest.raises(ProtocolTimeout, match="total timeout"):
            driver.health_check(0.05)
    finally:
        driver.stop()


def test_tx_health_check_lock_wait_stays_bounded():
    from shibboleth.receiver.tx_sr706 import TXSR706Driver

    driver = TXSR706Driver(FakeTransport(), response_timeout=2)
    driver.start()
    driver.protocol._tx_lock.acquire()
    started = time.monotonic()
    try:
        with pytest.raises(ProtocolTimeout, match="waiting to send"):
            driver.health_check(0.02)
        assert time.monotonic() - started < 0.5
    finally:
        driver.protocol._tx_lock.release()
        driver.stop()


def test_application_refresh_with_delayed_power_response_becomes_operational(monkeypatch):
    from unittest.mock import MagicMock
    from shibboleth.app import ReceiverApplication
    from shibboleth.config import parse_config
    from shibboleth.lifecycle import ConnectionState

    timers = []

    def on_write(data, transport):
        command = data[2:5]
        parameter = b"01" if command == b"PWR" else b"N/A"
        timer = threading.Timer(
            0.1 if command == b"PWR" else 0,
            transport.inject, args=(b"!1" + command + parameter + b"\r",),
        )
        timers.append(timer)
        timer.start()

    transport = FakeTransport(on_write)
    monkeypatch.setattr("shibboleth.app.PySerialTransport", lambda config: transport)
    app = ReceiverApplication(parse_config({
        "receiver": {"type": "tx_sr706", "serial": {"device": "test"}, "response_timeout": 0.5},
        "mqtt": {"host": "test"},
    }))
    app.mqtt.client = MagicMock()
    app.mqtt.client.publish.return_value.rc = 0
    operational = threading.Event()
    app.lifecycle.add_state_listener(
        lambda state: operational.set() if state == ConnectionState.OPERATIONAL else None
    )
    app.managed_driver.start()
    try:
        assert operational.wait(3)
        assert app.state.state.connected and app.state.state.ready
        assert app.state.state.zones["main"].power.value == "on"
        published = [(c.args[0], c.args[1]) for c in app.mqtt.client.publish.call_args_list]
        assert ("receiver/main/power/state", "on") in published
        assert ("receiver/connection", "operational") in published
        assert ("receiver/connection", "backoff") not in published
    finally:
        app.managed_driver.stop()
        for timer in timers:
            timer.join(1)


def test_ssp_transaction_handles_ack_response_and_put_event():
    events = []

    def on_write(data, transport):
        if data and data[0] == 0xA4:
            # Decode the outgoing frame with the public parser.
            from shibboleth.protocol.ssp import parse_frame
            outgoing = parse_frame(data)
            if outgoing.linkop == LinkOp.MSG:
                transport.inject(
                    SSPFrame(0x03, outgoing.modid, outgoing.seq, LinkOp.ACK).encode()
                )
                response = SSPFrame(
                    0x03,
                    outgoing.modid,
                    outgoing.seq,
                    LinkOp.MSG,
                    b"\x20\x02\x00\x00",
                )
                transport.inject(response.encode())

    transport = FakeTransport(on_write)
    link = SSPLink(transport, event_sink=events.append)
    link.start()
    try:
        payload = link.transact(b"\x00\x02\x00", response_opcode=0x2002)
        assert payload == b"\x20\x02\x00\x00"
        assert not events
    finally:
        link.stop()


def test_ssp_transaction_retries_after_timeout(caplog):
    attempts = []

    def on_write(data, transport):
        from shibboleth.protocol.ssp import parse_frame
        frame = parse_frame(data)
        if frame.linkop != LinkOp.MSG:
            return
        attempts.append(frame.seq)
        if len(attempts) == 2:
            transport.inject(SSPFrame(0x03, frame.modid, frame.seq, LinkOp.ACK).encode())
            transport.inject(
                SSPFrame(0x03, frame.modid, frame.seq, LinkOp.MSG, b"\x20\x02\x00\x00").encode()
            )

    transport = FakeTransport(on_write)
    link = SSPLink(transport)
    caplog.set_level(logging.DEBUG, logger="shibboleth.protocol.ssp")
    link.start()
    try:
        assert link.transact(b"\x00\x02\x00", response_opcode=0x2002) == b"\x20\x02\x00\x00"
        assert attempts == [1, 1]
        assert "SSP ACK timeout" in caplog.text
        assert "SSP transaction completed" in caplog.text
    finally:
        link.stop()


def test_ssp_response_has_independent_module_sequence():
    def on_write(data, transport):
        from shibboleth.protocol.ssp import parse_frame
        frame = parse_frame(data)
        if frame.linkop == LinkOp.MSG:
            transport.inject(SSPFrame(3, frame.modid, frame.seq, LinkOp.ACK).encode())
            transport.inject(SSPFrame(3, frame.modid, 99, LinkOp.MSG,
                                      b"\x20\x02\x00\x00").encode())

    link = SSPLink(FakeTransport(on_write))
    link.start()
    try:
        assert link.transact(b"\x00\x02\x00") == b"\x20\x02\x00\x00"
    finally:
        link.stop()


def test_ssp_response_after_interleaved_put_uses_opcode_and_not_sequence():
    events = []

    def on_write(data, transport):
        from shibboleth.protocol.ssp import parse_frame
        frame = parse_frame(data)
        if frame.linkop == LinkOp.MSG:
            transport.inject(SSPFrame(3, 0, frame.seq, LinkOp.ACK).encode())
            transport.inject(SSPFrame(3, 0, 10, LinkOp.MSG, b"\x80\x05\x01\x02\x03").encode())
            transport.inject(SSPFrame(3, 0, 11, LinkOp.MSG, b"\x60\x03\x00\x00\x01").encode())

    link = SSPLink(FakeTransport(on_write), event_sink=events.append)
    link.start()
    try:
        assert link.transact(b"\x40\x03") == b"\x60\x03\x00\x00\x01"
        assert [event.payload for event in events] == [b"\x80\x05\x01\x02\x03"]
    finally:
        link.stop()


def test_ssp_sequence_wrap_does_not_suppress_identical_new_notification():
    events = []
    transport = FakeTransport()
    transport.open()
    link = SSPLink(transport, event_sink=events.append)
    first = SSPFrame(3, 0, 1, LinkOp.MSG, b"\x80\x05\x01\x02\x03")
    next_frame = SSPFrame(3, 0, 2, LinkOp.MSG, b"\x80\x05\x00\x00\x00")
    link._feed(first.encode())
    link._feed(next_frame.encode())
    link._feed(first.encode())
    assert len(events) == 3


def test_ssp_serial_read_failure_reaches_driver_state():
    from shibboleth.receiver.sr_h1000 import SRH1000Driver

    class BrokenTransport(FakeTransport):
        def read(self, size=1):
            raise OSError("USB disappeared")

    driver = SRH1000Driver(BrokenTransport())
    driver._set_connected(True, True)
    driver.link.start()
    driver.link._reader.join(timeout=1)
    assert not driver.state.connected and not driver.state.ready
    driver.stop()


def test_ssp_corrupt_ack_does_not_complete_link_transaction():
    attempts = []

    def on_write(data, transport):
        from shibboleth.protocol.ssp import parse_frame
        frame = parse_frame(data)
        if frame.linkop == LinkOp.MSG:
            attempts.append(frame.seq)
            ack = SSPFrame(3, 0, frame.seq, LinkOp.ACK).encode()
            if len(attempts) == 1:
                ack = ack[:-1] + bytes([ack[-1] ^ 1])
                transport.inject(ack)
            else:
                transport.inject(ack)
                transport.inject(SSPFrame(3, 0, 22, LinkOp.MSG, b"\x20\x02\x00\x00").encode())

    link = SSPLink(FakeTransport(on_write))
    link.start()
    try:
        assert link.transact(b"\x00\x02\x00") == b"\x20\x02\x00\x00"
        assert len(attempts) == 2
    finally:
        link.stop()


def test_ssp_ack_write_failure_is_reported_not_silenced():
    errors = []
    transport = FakeTransport()

    def fail_write(data):
        raise OSError("USB disappeared")

    transport.write = fail_write
    link = SSPLink(transport, error_sink=errors.append)
    link._feed(SSPFrame(3, 0, 77, LinkOp.MSG, b"\x80\x00\x00").encode())
    assert len(errors) == 1 and isinstance(errors[0], OSError)


def test_iscp_reader_parse_failure_is_logged_and_invalidates_state(caplog):
    from shibboleth.receiver.tx_sr706 import TXSR706Driver

    transport = FakeTransport()
    driver = TXSR706Driver(transport)
    failed = threading.Event()
    original = driver._link_failed

    def failure(error):
        original(error)
        failed.set()

    driver.protocol._error_sink = failure
    driver.start()
    try:
        with caplog.at_level(logging.ERROR):
            transport.inject(b"!1MVL\xff\r")
            assert failed.wait(1)
        assert "ISCPProtocol reader dispatch failed" in caplog.text
        assert not driver.state.connected
    finally:
        driver.stop()


def test_protocol_debug_logging_redacts_received_metadata(caplog):
    from shibboleth.protocol.iscp import ISCPMessage

    transport = FakeTransport()
    transport.open()
    ssp = SSPLink(transport)
    iscp = ISCPProtocol(transport)
    with caplog.at_level(logging.DEBUG):
        ssp._feed(SSPFrame(3, 0, 77, LinkOp.MSG, b"\x80\x01\x2a\x01\x02\x0cprivate-song").encode())
        iscp._feed(ISCPMessage("XTI", "private-song").encode())
    assert "private-song" not in caplog.text
    assert "SSP RX" in caplog.text and "ISCP RX" in caplog.text


def test_iscp_transaction_dispatches_unrelated_notification():
    events = []

    def on_write(data, transport):
        transport.inject(b"!1SLI03\r")
        transport.inject(b"!1PWR01\r")

    transport = FakeTransport(on_write)
    protocol = ISCPProtocol(transport, event_sink=events.append)
    protocol.start()
    try:
        message = protocol.transact("PWR", "01")
        assert message == ISCPMessage("PWR", "01")
        assert events == [ISCPMessage("SLI", "03")]
    finally:
        protocol.stop()


def test_tx_sr706_command_updates_state_only_from_response():
    from shibboleth.receiver.tx_sr706 import TXSR706Driver

    def on_write(data, transport):
        transport.inject(data)

    transport = FakeTransport(on_write)
    driver = TXSR706Driver(transport)
    driver.start()
    try:
        result = driver.set_volume("main", 50)
        assert result.accepted is True
        assert driver.state.zones["main"].volume == 50
    finally:
        driver.stop()


def test_tx_sr706_relative_command_waits_for_actual_status():
    from shibboleth.receiver.tx_sr706 import TXSR706Driver

    def on_write(data, transport):
        assert data == b"!1MVLUP\r"
        transport.inject(b"!1MVL32\x1a")

    transport = FakeTransport(on_write)
    driver = TXSR706Driver(transport)
    driver.start()
    try:
        result = driver.step_volume("main", "up")
        assert result.accepted and result.confirmed
        assert driver.state.zones["main"].volume == 50
    finally:
        driver.stop()


def test_tx_sr706_action_only_command_does_not_wait_for_echo():
    from shibboleth.receiver.tx_sr706 import TXSR706Driver

    transport = FakeTransport()
    driver = TXSR706Driver(transport)
    driver.start()
    try:
        result = driver.setup_operation("menu")
        assert result.accepted and not result.confirmed
        assert transport.writes == [b"!1OSDMENU\r"]
        assert driver.state.zones["main"].extras == {}
    finally:
        driver.stop()


def test_sr_h1000_waits_for_module_ready_and_handles_command_response():
    from shibboleth.receiver.sr_h1000 import SRH1000Driver
    from shibboleth.protocol.ssp import parse_frame

    def on_write(data, transport):
        frame = parse_frame(data)
        if frame.linkop != LinkOp.MSG:
            return
        if frame.payload[:2] == b"\x00\x08":
            response_payload = b"\x20\x08\x00\x00"
        elif frame.payload[:2] == b"\x40\x07":
            response_payload = b"\x60\x07\x00\x00\x03"
        else:
            response_payload = b"\x20\x02\x00\x00"
        transport.inject(SSPFrame(0x03, frame.modid, frame.seq, LinkOp.ACK).encode())
        transport.inject(SSPFrame(0x03, frame.modid, frame.seq, LinkOp.MSG, response_payload).encode())

    transport = FakeTransport(on_write)
    original_open = transport.open
    def open_with_ready():
        original_open()
        transport.inject(SSPFrame(0x03, 0x00, 0x55, LinkOp.MSG, b"\x80\x00\x00").encode())
    transport.open = open_with_ready

    driver = SRH1000Driver(transport)
    driver.READY_TIMEOUT = 1.0
    driver.start()
    try:
        assert driver.state.connected is True
        assert driver.state.ready is False
        assert driver.initialization_complete is True
        result = driver.set_source_power("sirius", True)
        assert result.accepted is True
        assert driver.state.sources["sirius"].power.value == "on"
    finally:
        driver.stop()


def test_ssp_ignores_ack_from_wrong_module_and_matches_full_identity():
    attempts = []

    def on_write(data, transport):
        from shibboleth.protocol.ssp import parse_frame
        frame = parse_frame(data)
        if frame.linkop != LinkOp.MSG:
            return
        attempts.append(frame.seq)
        # Same SEQ, wrong MODID must not complete the link transaction.
        transport.inject(SSPFrame(0x03, frame.modid + 1, frame.seq, LinkOp.ACK).encode())
        transport.inject(SSPFrame(0x03, frame.modid, frame.seq, LinkOp.ACK).encode())
        # A response with the right SEQ but wrong MODID must also be ignored.
        transport.inject(
            SSPFrame(0x03, frame.modid + 1, frame.seq, LinkOp.MSG, b"\x20\x02\x99\x99").encode()
        )
        transport.inject(
            SSPFrame(0x03, frame.modid, frame.seq, LinkOp.MSG, b"\x20\x02\x00\x00").encode()
        )

    transport = FakeTransport(on_write)
    link = SSPLink(transport)
    link.start()
    try:
        assert link.transact(b"\x00\x02\x00", response_opcode=0x2002) == b"\x20\x02\x00\x00"
        assert attempts == [1]
    finally:
        link.stop()


def test_ssp_duplicate_message_replays_exact_ack_without_duplicate_event():
    events = []
    transport = FakeTransport()
    link = SSPLink(transport, event_sink=events.append)
    link.start()
    try:
        frame = SSPFrame(0x03, 0x12, 0x34, LinkOp.MSG, b"\x80\x00\x00")
        transport.inject(frame.encode())
        time.sleep(0.01)
        first_ack = transport.writes[-1]
        transport.inject(frame.encode())
        time.sleep(0.01)
        assert transport.writes[-1] == first_ack
        assert len(events) == 1
    finally:
        link.stop()


def test_ssp_same_sequence_different_payload_is_new_message():
    events = []
    transport = FakeTransport()
    link = SSPLink(transport, event_sink=events.append)
    link.start()
    try:
        first = SSPFrame(0x03, 0x12, 0x34, LinkOp.MSG, b"\x80\x00\x00")
        second = SSPFrame(0x03, 0x12, 0x34, LinkOp.MSG, b"\x80\x00\x01")
        transport.inject(first.encode())
        transport.inject(second.encode())
        time.sleep(0.01)
        assert len(events) == 2
    finally:
        link.stop()


def test_iscp_same_command_unexpected_parameter_is_dispatched_as_event():
    events = []

    def on_write(data, transport):
        # An unsolicited same-command notification arrives first; the actual
        # command response then echoes the requested parameter.
        transport.inject(b"!1PWR00\r")
        transport.inject(b"!1PWR01\r")

    transport = FakeTransport(on_write)
    protocol = ISCPProtocol(transport, event_sink=events.append)
    protocol.start()
    try:
        message = protocol.transact("PWR", "01", expected_parameter="01")
        assert message == ISCPMessage("PWR", "01")
        assert events == [ISCPMessage("PWR", "00")]
    finally:
        protocol.stop()


def test_iscp_question_response_rejects_qstn_notification():
    events = []

    def on_write(data, transport):
        transport.inject(b"!1SLIQSTN\r")
        transport.inject(b"!1SLI03\r")

    transport = FakeTransport(on_write, )
    protocol = ISCPProtocol(transport, event_sink=events.append)
    protocol.start()
    try:
        message = protocol.transact("SLI", "QSTN")
        assert message == ISCPMessage("SLI", "03")
        assert events == [ISCPMessage("SLI", "QSTN")]
    finally:
        protocol.stop()
