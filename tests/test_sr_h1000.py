from shibboleth.models import MuteState, PowerState
from shibboleth.receiver.sr_h1000 import SRH1000Driver
import struct
import threading

import pytest
from unittest.mock import MagicMock
from shibboleth.protocol.base import ProtocolMessageError, ProtocolTimeout
from shibboleth.protocol.ssp import LinkOp, SSPFrame
from shibboleth.receiver.sr_h1000 import SSPCommandError


class DummyTransport:
    def open(self):
        pass

    def close(self):
        pass

    @property
    def is_open(self):
        return True

    def write(self, data):
        pass

    def read(self, size=1):
        raise TimeoutError

    def read_until(self, terminator, size=4096):
        raise TimeoutError


def test_sr_h1000_is_an_independent_sirius_source():
    driver = SRH1000Driver(DummyTransport())

    assert driver.capabilities.zones == {}
    assert "sirius" in driver.capabilities.sources
    assert "sirius" in driver.state.sources
    assert driver.state.zones == {}


def test_sr_h1000_source_state_is_not_zone_state():
    driver = SRH1000Driver(DummyTransport())

    driver._set_source_field("sirius", "power", PowerState.ON)
    driver._set_source_field("sirius", "mute", MuteState.MUTED)
    driver._set_source_field("sirius", "volume", -12)
    driver._set_source_field("sirius", "channel", 42)

    state = driver.state
    assert state.sources["sirius"].power == PowerState.ON
    assert state.sources["sirius"].mute == MuteState.MUTED
    assert state.sources["sirius"].volume == -12
    assert state.sources["sirius"].channel == 42
    assert state.zones == {}


def test_mute_ack_reads_actual_value_not_desired(monkeypatch):
    driver = SRH1000Driver(DummyTransport())
    calls = []

    def request(opcode, params=b"", **kwargs):
        calls.append((opcode, params))
        return struct.pack(">HH", opcode | 0x2000, 0) + (
            b"\x00" if opcode == 0x4003 else b""
        )

    monkeypatch.setattr(driver, "_request", request)
    result = driver.set_source_mute("sirius", True)
    assert calls == [(0x0003, b"\x01"), (0x4003, b"")]
    assert driver.state.sources["sirius"].mute == MuteState.UNMUTED
    assert result.confirmed


@pytest.mark.parametrize("channel", [-1, 224, 255, 1.5, True])
def test_channel_rejects_invalid_identifiers(channel):
    driver = SRH1000Driver(DummyTransport())
    with pytest.raises(ValueError):
        driver.set_source_channel("sirius", channel)


def reply(opcode, body=b"", error=0):
    return struct.pack(">HH", opcode | 0x2000, error) + body


def text(value):
    encoded = value.encode("latin1")
    return bytes([len(encoded)]) + encoded


def channel_info(channel=42, artist="Artist", title="Title"):
    return bytes([channel, 12, 3, 0, 0]) + (
        text("Channel") + text("Channel long") + text("Cat") + text("Category")
        + b"\x02\x01" + text(artist) + b"\x02" + text(title)
    )


def put(driver, opcode, body):
    driver._handle_ssp_frame(SSPFrame(3, 0, 77, LinkOp.MSG, struct.pack(">H", opcode) + body))


def scripted_driver(monkeypatch, responses):
    driver = SRH1000Driver(DummyTransport())
    calls = []

    def request(opcode, params=b"", **kwargs):
        calls.append((opcode, params, kwargs.get("timeout")))
        return reply(opcode, responses[opcode])

    monkeypatch.setattr(driver, "_request", request)
    return driver, calls


def test_tune_payload_and_observed_channel_not_requested(monkeypatch):
    driver, calls = scripted_driver(monkeypatch, {0x000A: channel_info(43)})
    result = driver.tune_channel(42, direction=1, within_category=True, overrides=8)
    assert calls == [(0x000A, b"\x2a\x01\x01\x08", 0.2)]
    state = driver.state.sources["sirius"]
    assert state.channel == 43
    assert state.extras["metadata"]["title"] == "Title"
    assert state.extras["channel_valid"]
    assert not state.extras["tune_completed"]
    assert result.confirmed and result.state_changed
    put(driver, 0x8004, b"\x00\x00\x2b")
    assert driver.state.sources["sirius"].extras["tune_completed"]


def test_browse_and_other_channel_put_do_not_replace_current_metadata(monkeypatch):
    driver, _ = scripted_driver(monkeypatch, {0x000A: channel_info(42), 0x4008: channel_info(43)})
    driver.tune_channel(42)
    info = driver.browse_channel(43)
    put(driver, 0x8001, b"\x2b\x01\x02" + text("Other title"))
    assert info["channel"] == 43
    state = driver.state.sources["sirius"]
    assert state.channel == 42
    assert state.extras["metadata"]["title"] == "Title"
    assert state.extras["channels"]["43"]["metadata"] == {"title": "Other title"}


def test_metadata_empty_clear_and_latin1(monkeypatch):
    driver, _ = scripted_driver(monkeypatch, {0x000A: channel_info()})
    driver.tune_channel(42)
    put(driver, 0x8001, b"\x2a\x01\x01" + text("Beyonc\u00e9"))
    assert driver.state.sources["sirius"].extras["metadata"] == {"artist": "Beyonc\u00e9"}
    put(driver, 0x8001, b"\x2a\x01\xe0\x00")
    assert driver.state.sources["sirius"].extras["metadata"] == {}
    put(driver, 0x8001, b"\x2a\x00")
    assert driver.state.sources["sirius"].extras["metadata"] == {}


def test_pid_updates_are_channel_scoped(monkeypatch):
    driver, _ = scripted_driver(monkeypatch, {0x000A: channel_info()})
    driver.tune_channel(42)
    put(driver, 0x8002, b"\x2b" + text("123") + text("456"))
    assert "program_id" not in driver.state.sources["sirius"].extras["metadata"]
    put(driver, 0x8002, b"\x2a" + text("123") + text(""))
    assert driver.state.sources["sirius"].extras["metadata"]["program_id"] == "123"


@pytest.mark.parametrize("generation,value", [(0x25, -16), (0x26, 5), (0x30, -76), (0x30, 0)])
def test_gain_generation_limits_and_readback(monkeypatch, generation, value):
    driver, calls = scripted_driver(monkeypatch, {
        0x4019: bytes([generation, 0, 1, 7, 0]) + text("SSP"),
        0x0002: b"", 0x4002: struct.pack(">b", value),
    })
    result = driver.set_source_volume("sirius", float(value))
    assert calls[1][1] == struct.pack(">b", value)
    assert calls[2][0] == 0x4002
    assert driver.state.sources["sirius"].volume == value
    assert result.confirmed


@pytest.mark.parametrize("generation,value", [
    (0x25, -17), (0x26, 6), (0x30, 1), (0x30, -77),
    (0x30, 1.5), (0x30, float("nan")), (0x30, float("inf")), (0x30, True),
])
def test_invalid_gain_never_sent(monkeypatch, generation, value):
    driver, calls = scripted_driver(monkeypatch, {})
    driver._generation = generation
    with pytest.raises(ValueError):
        driver.set_source_volume("sirius", value)
    assert calls == []


@pytest.mark.parametrize("body", [b"", b"\x00\xff", b"\x02"])
def test_malformed_get_response_does_not_update_state(monkeypatch, body):
    driver, _ = scripted_driver(monkeypatch, {0x4003: body})
    with pytest.raises(ProtocolMessageError):
        driver.get_mute()
    assert driver.state.sources["sirius"].mute == MuteState.UNKNOWN


def test_receiver_rejection_is_typed_and_does_not_set_desired_value(monkeypatch):
    driver = SRH1000Driver(DummyTransport())
    monkeypatch.setattr(driver, "_request", lambda opcode, *args, **kwargs: reply(opcode, error=0x0402))
    with pytest.raises(SSPCommandError) as error:
        driver.tune_channel(42)
    assert error.value.code == 0x0402
    assert error.value.opcode == 0x000A
    assert driver.state.sources["sirius"].channel is None


def test_sleep_refresh_does_not_send_illegal_queries(monkeypatch):
    driver, calls = scripted_driver(monkeypatch, {0x4007: b"\x00"})
    driver.query_all()
    assert [call[0] for call in calls] == [0x4007]
    assert driver.state.sources["sirius"].power == PowerState.OFF


def test_awake_refresh_uses_current_channel_opcode(monkeypatch):
    driver, calls = scripted_driver(monkeypatch, {
        0x4007: b"\x03", 0x4019: b"\x30\x00\x01\x07\x00" + text("SSP"),
        0x4003: b"\x00", 0x4002: b"\xf4", 0x4016: b"\x00\x00\x2a",
        0x400A: b"\x2a", 0x400D: b"\x2a\x01\x02" + text("Current"), 0x4018: b"\x03\x02\x01",
    })
    driver.query_all()
    assert 0x400A in [call[0] for call in calls]
    assert 0x4008 not in [call[0] for call in calls]
    assert driver.state.sources["sirius"].extras["metadata"] == {"title": "Current"}
    assert driver.state.sources["sirius"].extras["tune_completed"]


def test_refresh_without_tune_is_not_a_failure(monkeypatch):
    driver, calls = scripted_driver(monkeypatch, {
        0x4007: b"\x03", 0x4019: b"\x25\x00\x01\x07\x00" + text("SSP"),
        0x4003: b"\x00", 0x4002: b"\x00", 0x4016: b"\x00\x02\xff", 0x4018: b"\x00\x00\x00",
    })
    driver.query_all()
    assert 0x400A not in [call[0] for call in calls]
    assert not driver.state.sources["sirius"].extras["channel_valid"]


def test_ready_and_gci_invalidate_retained_observations():
    driver = SRH1000Driver(DummyTransport())
    driver._set_source_field("sirius", "channel", 42)
    put(driver, 0x8000, b"\x00")
    put(driver, 0x8004, b"\x00\x00\x2a")
    put(driver, 0x8004, b"\x04\x01\x32")
    assert driver.state.sources["sirius"].channel == 42
    assert not driver.state.sources["sirius"].extras["channel_valid"]
    put(driver, 0x8000, b"\x01")
    assert driver.state.connected and not driver.state.ready
    assert not driver._module_ready.is_set()
    put(driver, 0x8000, b"\x00")
    assert driver.initialization_complete and driver._module_ready.is_set()
    assert not driver.state.ready


def test_duplicate_ready_notification_does_not_invalidate_confirmed_epoch():
    driver = SRH1000Driver(DummyTransport())
    driver._set_connected(True, True)
    driver._module_ready.set()
    driver._generation = 0x30
    driver._set_source_extra("sirius", "channel_valid", True)
    epoch = driver.initialization_epoch

    put(driver, 0x8000, b"\x00")

    assert driver.initialization_epoch == epoch
    assert driver.state.ready
    assert driver._generation == 0x30
    assert driver.state.sources["sirius"].extras["channel_valid"]


def test_invalid_notification_logs_and_next_notification_survives(caplog):
    driver = SRH1000Driver(DummyTransport())
    put(driver, 0x8004, b"\x00\x00\xff")
    assert driver.state.sources["sirius"].extras == {}
    put(driver, 0x8005, b"\x01\x02\x03")
    assert driver.state.sources["sirius"].extras["signal_quality"]["terrestrial"] == 3
    assert "malformed SSP notification" in caplog.text


@pytest.mark.parametrize("method,params,opcode,body,expected", [
    ("get_channel_list", (42, True, 2, 8), 0x400B, b"\x02\x2a\x2b", {"channels": [42, 43]}),
    ("get_service_channel", (12,), 0x400C, b"\x0c\x2a", {"service_id": 12, "channel": 42}),
    ("get_pid", (42,), 0x400E, b"\x2a" + text("123") + text("456"),
     {"channel": 42, "metadata": {"program_id": "123", "artist_id": "456"}}),
    ("get_channel_attributes", (42,), 0x4006, b"\x2a\x0c", {"channel": 42, "attributes": 12}),
    ("get_channel_status_vector", (15,), 0x4010, b"\x01" * 28, {"vector": "01" * 28}),
    ("get_category_vector", (), 0x403C, b"\x01" * 8, {"vector": "01" * 8}),
    ("get_sirius_id", (), 0x4011, text("012345678901"), {"sirius_id": "012345678901"}),
    ("get_time_params", (), 0x4012, struct.pack(">hB", -300, 1), {"minutes_offset": -300, "dst": True}),
    ("get_feature_monitor", (), 0x4014, struct.pack(">IB", 63, 14), {"vector": 63, "overrides": 14}),
    ("get_status_monitor", (), 0x4015, struct.pack(">I", 0xFFF), {"vector": 0xFFF}),
    ("get_activation_status", (), 0x4017, b"\x01\x0f" + struct.pack(">I", 1234),
     {"subscribed": True, "security": 15, "minutes_left": 1234}),
    ("get_antenna_configuration", (), 0x4027, b"\x00\x01", {"configuration": 0, "auto_configuration": 1}),
    ("get_data_bitrate", (), 0x4029, b"\x05", {"bitrate": 5}),
    ("get_ir_buffer_params", (), 0x402A, b"\x0a\x01", {"warning_offset": 10, "update_interval": 1}),
    ("get_ir_pause", (), 0x402B, b"\x01", {"paused": True}),
    ("get_ir_buffer_pdt", (-2,), 0x402C, struct.pack(">h", -2) + b"\x01\x02" + text("Old song"),
     {"offset": -2, "metadata": {"title": "Old song"}}),
    ("get_data_filter", (), 0x4032, b"\x01" + b"\xff" * 32, {"filter_type": 1, "vector": "ff" * 32}),
    ("get_data_lsi", (1023,), 0x4033, b"\xff\x0c", {"lsi": 255, "service_id": 12}),
    ("get_data_membership", (255,), 0x4034, b"\xaa" * 32, {"vector": "aa" * 32}),
    ("get_data_status_vector", (2, 3), 0x4035, b"\x02\x80" + b"\xff" * 128,
     {"identifier_type": 2, "vector": "ff" * 128}),
    ("get_data_text", (255,), 0x4036, b"\xff\x03\xff\x0c" + text("Data"),
     {"lsi": 255, "usi": 1023, "service_id": 12, "text": "Data"}),
])
def test_information_commands_decode_real_wire_shapes(monkeypatch, method, params, opcode, body, expected):
    driver, calls = scripted_driver(monkeypatch, {opcode: body})
    assert getattr(driver, method)(*params) == expected
    assert calls[0][0] == opcode


def test_category_selection_validates_mode_and_encodes_signed_direction(monkeypatch):
    driver, calls = scripted_driver(monkeypatch, {
        0x403B: b"\x01", 0x000B: channel_info(43),
        0x400F: b"\x03" + text("Cat") + text("Category") + b"\x02\x2a\x2b",
    })
    driver.tune_category(3, direction=-1, highest_channel=True, overrides=12)
    assert calls[1] == (0x000B, b"\x03\xff\x01\x0c", 0.4)
    assert driver.get_category_info(3)["channels"] == [42, 43]
    with pytest.raises(ValueError):
        driver.browse_category(12)


def test_seek_decodes_replay_metadata_without_replacing_live_metadata(monkeypatch):
    stats = b"\x64\x32\x00\x01\x02"
    driver, calls = scripted_driver(monkeypatch, {
        0x001A: stats + b"\x01\x02" + text("Buffered song"),
    })
    driver._set_source_extra("sirius", "metadata", {"title": "Live song"})
    result = driver.seek_ir(offset=-300, marker_type=0, move_type=0, paused=True)
    assert calls[0][1] == struct.pack(">BbhB", 0, 0, -300, 1)
    state = driver.state.sources["sirius"]
    assert state.extras["instant_replay"]["playback_position"] == 50
    assert state.extras["replay_metadata"] == {"title": "Buffered song"}
    assert state.extras["metadata"] == {"title": "Live song"}
    assert result.confirmed and result.state_changed


def test_time_and_replay_puts_use_same_validated_shape_as_queries():
    driver = SRH1000Driver(DummyTransport())
    put(driver, 0x8003, struct.pack(">H9B", 2026, 6, 13, 12, 34, 56, 6, 1, 31, 30))
    assert driver.state.sources["sirius"].extras["time"]["year"] == 2026
    put(driver, 0x8006, b"\x64\x32\x00\x01\x02")
    assert driver.state.sources["sirius"].extras["instant_replay"]["minute"] == 1


@pytest.mark.parametrize("method,args", [
    ("tune_channel", (42, 2)), ("browse_channel", (42, 0, False, 1)),
    ("get_channel_list", (42, True, 225)), ("set_channel_attributes", (42, 3, True)),
    ("set_time_params", (721,)), ("set_feature_monitor", (64,)),
    ("set_status_monitor", (0x1000,)), ("set_ir_buffer_params", (10, 0)),
    ("seek_ir", (32768,)), ("get_data_lsi", (1024,)),
    ("set_data_filter", (0, b"\x00" * 31)), ("get_data_status_vector", (0, 4)),
])
def test_invalid_consumer_parameters_fail_before_transmission(monkeypatch, method, args):
    driver, calls = scripted_driver(monkeypatch, {})
    with pytest.raises(ValueError):
        getattr(driver, method)(*args)
    assert calls == []


def test_gen3_features_are_rejected_for_gen2(monkeypatch):
    driver, calls = scripted_driver(monkeypatch, {})
    driver._generation = 0x25
    with pytest.raises(ValueError, match="Gen3"):
        driver.get_ir_fade_params()
    assert calls == []


def test_beep_profile_signed_bins_and_ack_does_not_invent_state(monkeypatch):
    bins = [(-10, 228, 3)] * 8
    body = b"\x03" + struct.pack(">bBB", -10, 228, 3) * 8
    driver, calls = scripted_driver(monkeypatch, {0x001B: b"", 0x402E: body, 0x001C: b""})
    driver._generation = 0x30
    driver.set_beep_profile(3, bins)
    assert calls[0][1] == body
    assert driver.state.sources["sirius"].extras["beep_profile"]["bins"] == bins
    assert not driver.beep().state_changed


def test_timeout_invalidates_state(monkeypatch):
    driver = SRH1000Driver(DummyTransport())
    driver._set_connected(True, True)
    driver._set_source_field("sirius", "channel", 42)

    def timeout(*args, **kwargs):
        raise ProtocolTimeout("not responding")

    monkeypatch.setattr(driver.link, "transact", timeout)
    with pytest.raises(ProtocolTimeout):
        driver.get_mute()
    assert not driver.state.connected and not driver.state.ready
    assert driver.state.sources["sirius"].channel == 42


def test_bounded_health_check_detects_receiver_silence_with_open_serial_port():
    transport = DummyTransport()
    driver = SRH1000Driver(transport)
    driver._set_connected(True, True)
    driver._set_source_field("sirius", "volume", -12)
    driver.link.transact = MagicMock(side_effect=ProtocolTimeout("receiver is silent"))

    with pytest.raises(ProtocolTimeout, match="receiver is silent"):
        driver.health_check(timeout=0.025)

    driver.link.transact.assert_called_once_with(
        b"\x40\x07", response_opcode=0x6007, timeout=0.025,
    )
    assert transport.is_open
    assert not driver.state.connected and not driver.state.ready
    assert driver.state.sources["sirius"].volume == -12


def test_health_check_has_a_bounded_wait_for_other_commands():
    driver = SRH1000Driver(DummyTransport())
    driver._command_lock = threading.Lock()
    driver._command_lock.acquire()
    driver.link.transact = MagicMock()
    try:
        with pytest.raises(ProtocolTimeout, match="waiting to send SSP command"):
            driver.health_check(timeout=0.01)
    finally:
        driver._command_lock.release()
    driver.link.transact.assert_not_called()


@pytest.mark.parametrize("method,args,opcode,params,get_opcode,body", [
    ("set_time_params", (-300, True), 0x000C, struct.pack(">hB", -300, 1),
     0x4012, struct.pack(">hB", -360, 0)),
    ("set_feature_monitor", (63, 14), 0x000D, struct.pack(">IB", 63, 14),
     0x4014, struct.pack(">IB", 4, 0)),
    ("set_status_monitor", (0xFFF,), 0x000E, struct.pack(">I", 0xFFF),
     0x4015, struct.pack(">I", 1)),
    ("set_category_mode", (2,), 0x0024, b"\x02", 0x403B, b"\x01"),
    ("set_tune_params", (3, 4, False), 0x0004, b"\x03\x04\x00", 0x4004, b"\x03\x06\x00"),
    ("set_channel_attributes", (42, 12, True), 0x0006, b"\x00\x2a\x0c\x01", 0x4006, b"\x2a\x04"),
    ("set_antenna_configuration", (1,), 0x0014, b"\x01", 0x4027, b"\x00\x01"),
    ("set_data_bitrate", (7,), 0x0017, b"\x07", 0x4029, b"\x05"),
    ("set_ir_buffer_params", (10, 2), 0x0018, b"\x0a\x02", 0x402A, b"\x05\x01"),
    ("set_ir_pause", (True,), 0x0019, b"\x01", 0x402B, b"\x00"),
    ("set_ir_fade_params", (3, 4), 0x0022, b"\x03\x04", 0x403A, b"\x01\x02"),
    ("flush_ir_buffer", (), 0x0023, b"\x00", 0x402D, b"\x00\x00\x00\x00\x00"),
    ("set_data_filter", (1, b"\xff" * 32, 1), 0x0020, b"\x01\x01" + b"\xff" * 32,
     0x4032, b"\x01" + b"\x00" * 32),
])
def test_setters_encode_parameters_and_read_device_values(monkeypatch, method, args, opcode, params, get_opcode, body):
    driver, calls = scripted_driver(monkeypatch, {opcode: b"", get_opcode: body})
    driver._generation = 0x30
    result = getattr(driver, method)(*args)
    assert [(call[0], call[1]) for call in calls] == [(opcode, params), (get_opcode, b"" if opcode != 6 else b"\x2a")]
    assert result.accepted and result.confirmed


def test_query_all_restores_desired_monitoring_config():
    driver = SRH1000Driver(DummyTransport())
    driver._set = MagicMock()
    vector = b"\xaa" * 32
    driver.set_feature_monitor(7, 14)
    driver.set_status_monitor(0x0FFF)
    driver.set_data_filter(1, vector, 2)

    driver.get_power_mode = MagicMock(return_value={"power_mode": 3})
    driver.get_version = MagicMock()
    driver.get_mute = MagicMock()
    driver.get_gain = MagicMock()
    driver.get_status = MagicMock(return_value={"code": 2, "subcode": 0})
    driver.get_signal = MagicMock()

    driver.query_all()

    assert [call.args[0] for call in driver._set.call_args_list] == [
        0x000D, 0x000E, 0x0020, 0x000D, 0x000E, 0x0020,
    ]
    assert driver._set.call_args_list[-3].args[1] == struct.pack(">IB", 7, 14)
    assert driver._set.call_args_list[-2].args[1] == struct.pack(">I", 0x0FFF)
    assert driver._set.call_args_list[-1].args[1] == bytes([1, 2]) + vector


def test_same_channel_retune_requires_new_completion(monkeypatch):
    driver, _ = scripted_driver(monkeypatch, {0x000A: channel_info()})
    driver.tune_channel(42)
    put(driver, 0x8004, b"\x00\x00\x2a")
    assert driver.state.sources["sirius"].extras["tune_completed"]
    driver.tune_channel(42)
    assert not driver.state.sources["sirius"].extras["tune_completed"]


def test_completion_before_tune_response_is_not_lost(monkeypatch):
    driver = SRH1000Driver(DummyTransport())

    def request(opcode, params=b"", **kwargs):
        put(driver, 0x8004, b"\x00\x00\x2a")
        return reply(opcode, channel_info())

    monkeypatch.setattr(driver, "_request", request)
    driver.tune_channel(42)
    assert driver.state.sources["sirius"].extras["tune_completed"]


def test_reset_ack_retains_values_as_last_known(monkeypatch):
    driver, calls = scripted_driver(monkeypatch, {0x0009: b""})
    driver._set_connected(True, True)
    driver._set_source_field("sirius", "volume", -12)
    epoch = driver.initialization_epoch
    result = driver.reset()
    assert calls[0][0] == 0x0009
    assert result.confirmed
    assert driver.initialization_epoch == epoch + 1
    assert driver.state.connected and not driver.state.ready
    assert driver.state.sources["sirius"].volume == -12


def test_unobserved_gen3_can_wake_into_managed_power_without_illegal_version_query(monkeypatch):
    driver, calls = scripted_driver(monkeypatch, {0x0008: b"", 0x4007: b"\x02"})
    epoch = driver.initialization_epoch
    driver.set_power_mode(2)
    assert [call[0] for call in calls] == [0x0008, 0x4007]
    assert calls[0][2] >= 5
    assert driver.initialization_epoch == epoch + 1
    assert driver.state.sources["sirius"].extras["power_mode"] == 2


def test_module_not_ready_event_starts_new_initialization_epoch():
    driver = SRH1000Driver(DummyTransport())
    driver._set_connected(True, True)
    epoch = driver.initialization_epoch

    put(driver, 0x8000, b"\x01")
    assert driver.initialization_epoch == epoch + 1
    assert driver.state.connected and not driver.state.ready

    put(driver, 0x8000, b"\x00")
    assert driver.initialization_epoch == epoch + 1
    assert driver.state.connected and not driver.state.ready
    assert driver.initialization_complete


def test_response_identifier_mismatch_is_rejected_without_cache_mutation(monkeypatch):
    driver, _ = scripted_driver(monkeypatch, {0x400D: b"\x2b\x01\x02" + text("Other")})
    with pytest.raises(ProtocolMessageError, match="identifier"):
        driver.get_pdt(42)
    assert driver.state.sources["sirius"].extras == {}


@pytest.mark.parametrize("method,args,opcode,body", [
    ("get_pdt", (42,), 0x400D, b"\x2a\x01\x01\x05abc"),
    ("get_channel_list", (42, True, 1), 0x400B, b"\x02\x2a\x2b"),
    ("get_ir_buffer_stats", (), 0x402D, b"\x32\x64\x00\x00\x00"),
    ("get_ir_buffer_stats", (), 0x402D, b"\x64\x32\x00\x3c\x00"),
    ("get_data_status_vector", (2,), 0x4035, b"\x02\x20" + b"\x00" * 32),
    ("get_sirius_id", (), 0x4011, text("not-a-number")),
])
def test_malformed_information_is_rejected_atomically(monkeypatch, method, args, opcode, body):
    driver, _ = scripted_driver(monkeypatch, {opcode: body})
    with pytest.raises(ProtocolMessageError):
        getattr(driver, method)(*args)
    assert driver.state.sources["sirius"].extras == {}


def test_readback_failure_logs_confirmation_without_claiming_verified_state(monkeypatch, caplog):
    driver = SRH1000Driver(DummyTransport())

    def request(opcode, params=b"", **kwargs):
        if opcode == 0x4003:
            raise ProtocolTimeout("no readback")
        return reply(opcode)

    monkeypatch.setattr(driver, "_request", request)
    with pytest.raises(ProtocolTimeout):
        driver.set_source_mute("sirius", True)
    assert "confirmed but readback=4003 failed; state not verified" in caplog.text
    assert driver.state.sources["sirius"].mute == MuteState.UNKNOWN
