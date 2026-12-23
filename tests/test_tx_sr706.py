from unittest.mock import MagicMock

import pytest

from shibboleth.models import MuteState, PowerState
from shibboleth.protocol.base import ProtocolMessageError, ProtocolTimeout
from shibboleth.protocol.iscp import ISCPMessage
from shibboleth.receiver.tx_sr706 import TXSR706Driver


def test_tx_sr706_volume_encoding():
    assert TXSR706Driver._volume_parameter(0) == "00"
    assert TXSR706Driver._volume_parameter(100) == "64"


def test_tx_sr706_volume_decoding():
    assert TXSR706Driver._volume_value("00") == 0
    assert TXSR706Driver._volume_value("64") == 100


@pytest.fixture
def driver():
    receiver = TXSR706Driver(MagicMock())
    receiver.protocol = MagicMock()
    return receiver


@pytest.mark.parametrize("method,args,command,parameter,status", [
    ("set_power", ("main", True), "PWR", "01", "01"),
    ("set_power", ("zone2", False), "ZPW", "00", "00"),
    ("set_mute", ("main", True), "AMT", "01", "01"),
    ("set_mute", ("zone2", False), "ZMT", "00", "00"),
    ("set_volume", ("main", 49.6), "MVL", "32", "32"),
    ("set_volume", ("zone2", 100), "ZVL", "64", "64"),
    ("set_source", ("main", "30"), "SLI", "30", "30"),
    ("set_source", ("zone2", "80"), "SLZ", "80", "80"),
    ("set_listening_mode", ("8c",), "LMD", "8C", "8C"),
    ("set_sleep", (90,), "SLP", "5A", "5A"),
    ("set_sleep", (None,), "SLP", "OFF", "OFF"),
    ("set_subwoofer_level", (-15,), "SWL", "-F", "-F"),
    ("set_subwoofer_level", (12,), "SWL", "+C", "+C"),
    ("set_center_level", (0,), "CTL", "00", "00"),
    ("set_center_level", (-12,), "CTL", "-C", "-C"),
    ("set_display_mode", ("audio_format",), "DIF", "02", "02"),
    ("set_dimmer", ("bright_led_off",), "DIM", "08", "08"),
    ("set_audio_selector", ("analog",), "SLA", "02", "02"),
    ("set_resolution", ("1080p",), "RES", "05", "05"),
    ("set_late_night", ("auto",), "LTN", "03", "03"),
    ("set_re_eq", (True,), "RAS", "01", "01"),
    ("set_xm_channel", (255,), "XCH", "255", "255"),
])
def test_absolute_commands(driver, method, args, command, parameter, status):
    driver.protocol.transact.return_value = ISCPMessage(command, status)
    result = getattr(driver, method)(*args)
    driver.protocol.transact.assert_called_once_with(
        command, parameter, expected_parameter=parameter
    )
    assert result.accepted and result.confirmed
    if method == "set_volume" and args[0] == "main":
        assert driver.state.zones["main"].volume == 50


@pytest.mark.parametrize("method,args,command,parameter,status", [
    ("toggle_mute", ("main",), "AMT", "TG", "01"),
    ("toggle_mute", ("zone2",), "ZMT", "TG", "00"),
    ("step_volume", ("main", "up"), "MVL", "UP", "32"),
    ("step_volume", ("zone2", "down"), "ZVL", "DOWN", "31"),
    ("step_source", ("down",), "SLI", "DOWN", "10"),
    ("step_listening_mode", ("up",), "LMD", "UP", "40"),
    ("cycle_listening_mode", ("movie",), "LMD", "MOVIE", "42"),
    ("cycle_listening_mode", ("music",), "LMD", "MUSIC", "81"),
    ("cycle_listening_mode", ("game",), "LMD", "GAME", "86"),
    ("cycle_sleep", (), "SLP", "UP", "1E"),
    ("step_subwoofer_level", ("up",), "SWL", "UP", "+1"),
    ("step_center_level", ("down",), "CTL", "DOWN", "-1"),
    ("cycle_display_mode", (), "DIF", "TG", "00"),
    ("cycle_dimmer", (), "DIM", "DIM", "01"),
    ("cycle_audio_selector", (), "SLA", "UP", "00"),
    ("cycle_resolution", (), "RES", "UP", "03"),
    ("cycle_late_night", (), "LTN", "UP", "02"),
    ("toggle_re_eq", (), "RAS", "UP", "00"),
    ("step_xm_channel", ("up",), "XCH", "UP", "001"),
    ("step_xm_category", ("down",), "XCT", "DOWN", "Jazz"),
])
def test_relative_commands_accept_actual_status(driver, method, args, command, parameter, status):
    driver.protocol.transact.return_value = ISCPMessage(command, status)
    result = getattr(driver, method)(*args)
    driver.protocol.transact.assert_called_once_with(
        command, parameter, expected_parameter=None
    )
    assert result.confirmed


@pytest.mark.parametrize("method,args,command,parameter,status,confirmed", [
    ("set_tuner_frequency", ("main", "10055"), "TUN", "10055", "10055", True),
    ("set_tuner_frequency", ("zone2", "01341"), "TUZ", "01341", "01341", True),
    ("set_tuner_frequency", ("main", "10055"), "TUN", "10055", "10050", False),
    ("set_preset", ("main", 40), "PRS", "28", "28", True),
    ("set_preset", ("zone2", 1), "PRZ", "01", "01", True),
    ("step_tuner_frequency", ("main", "up"), "TUN", "UP", "10050", True),
    ("step_preset", ("zone2", "down"), "PRZ", "DOWN", "01", True),
])
def test_unannounced_tuner_commands_confirm_by_query(
    driver, method, args, command, parameter, status, confirmed
):
    driver.protocol.transact.return_value = ISCPMessage(command, status)
    result = getattr(driver, method)(*args)
    driver.protocol.send.assert_called_once_with(command, parameter)
    driver.protocol.transact.assert_called_once_with(command, "QSTN")
    assert result.accepted and result.confirmed is confirmed


def test_unannounced_tuner_command_without_readback_is_unconfirmed(driver):
    driver.protocol.transact.side_effect = ProtocolTimeout("silent")
    result = driver.set_tuner_frequency("main", "10010")
    assert result.accepted and not result.confirmed


@pytest.mark.parametrize("method,args,command,parameter", [
    ("calibrate_speakers", ("test",), "SLC", "TEST"),
    ("calibrate_speakers", ("select_channel",), "SLC", "CHSEL"),
    ("calibrate_speakers", ("up",), "SLC", "UP"),
    ("calibrate_speakers", ("down",), "SLC", "DOWN"),
    ("setup_operation", ("menu",), "OSD", "MENU"),
    ("setup_operation", ("up",), "OSD", "UP"),
    ("setup_operation", ("down",), "OSD", "DOWN"),
    ("setup_operation", ("right",), "OSD", "RIGHT"),
    ("setup_operation", ("left",), "OSD", "LEFT"),
    ("setup_operation", ("enter",), "OSD", "ENTER"),
    ("setup_operation", ("exit",), "OSD", "EXIT"),
    ("setup_operation", ("audio",), "OSD", "AUDIO"),
    ("setup_operation", ("video",), "OSD", "VIDEO"),
    ("set_memory_lock", (True,), "MEM", "LOCK"),
    ("set_memory_lock", (False,), "MEM", "UNLK"),
    ("store_preset", (40,), "PRM", "28"),
])
def test_action_only_commands_do_not_invent_state(driver, method, args, command, parameter):
    result = getattr(driver, method)(*args)
    driver.protocol.send.assert_called_once_with(command, parameter)
    driver.protocol.transact.assert_not_called()
    assert result.accepted and not result.confirmed and not result.state_changed
    assert driver.state.zones["main"].extras == {}


@pytest.mark.parametrize("method,args,command,status", [
    ("query_power", ("main",), "PWR", "01"),
    ("query_power", ("zone2",), "ZPW", "00"),
    ("query_mute", ("main",), "AMT", "00"),
    ("query_mute", ("zone2",), "ZMT", "01"),
    ("query_volume", ("main",), "MVL", "32"),
    ("query_volume", ("zone2",), "ZVL", "31"),
    ("query_source", ("main",), "SLI", "31"),
    ("query_source", ("zone2",), "SLZ", "80"),
    ("query_tuner_frequency", ("main",), "TUN", "10055"),
    ("query_tuner_frequency", ("zone2",), "TUZ", "01341"),
    ("query_preset", ("main",), "PRS", "28"),
    ("query_preset", ("zone2",), "PRZ", "01"),
    ("query_listening_mode", (), "LMD", "40"),
    ("query_sleep", (), "SLP", "OFF"),
    ("query_subwoofer_level", (), "SWL", "-F"),
    ("query_center_level", (), "CTL", "+C"),
    ("query_display_mode", (), "DIF", "00"),
    ("query_dimmer", (), "DIM", "02"),
    ("query_audio_selector", (), "SLA", "02"),
    ("query_resolution", (), "RES", "05"),
    ("query_late_night", (), "LTN", "01"),
    ("query_re_eq", (), "RAS", "01"),
    ("query_xm_channel_name", (), "XCN", "Channel"),
    ("query_xm_artist", (), "XAT", "Artist"),
    ("query_xm_title", (), "XTI", "Title"),
    ("query_xm_channel", (), "XCH", "001"),
    ("query_xm_category", (), "XCT", "Jazz"),
])
def test_named_queries_update_state(driver, method, args, command, status):
    response = ISCPMessage(command, status)
    driver.protocol.transact.return_value = response
    assert getattr(driver, method)(*args) == response
    driver.protocol.transact.assert_called_once_with(command, "QSTN")


@pytest.mark.parametrize("method,args", [
    ("set_source", ("main", "29")),
    ("set_source", ("zone2", "30")),
    ("set_source", ("main", "10\r!1PWR01")),
    ("set_volume", ("main", float("nan"))),
    ("set_tuner_frequency", ("main", "100.5")),
    ("set_tuner_frequency", ("zone3", "10055")),
    ("set_preset", ("main", 0)),
    ("store_preset", (41,)),
    ("set_preset", ("zone2", True)),
    ("set_listening_mode", ("90",)),
    ("set_listening_mode", ("88",)),
    ("set_sleep", (0,)),
    ("set_sleep", (91,)),
    ("set_subwoofer_level", (-16,)),
    ("set_center_level", (13,)),
    ("set_dimmer", ("shut_off",)),
    ("set_display_mode", ("video_format",)),
    ("set_audio_selector", ("hdmi",)),
    ("set_resolution", ("4k",)),
    ("step_volume", ("zone2", "UP1")),
    ("calibrate_speakers", ("off",)),
    ("setup_operation", ("home",)),
    ("set_xm_channel", (256,)),
    ("query", ("TFR", "main")),
    ("query", ("LMD", "zone2")),
])
def test_unsupported_parameters_rejected_before_io(driver, method, args):
    with pytest.raises(ValueError):
        getattr(driver, method)(*args)
    driver.protocol.transact.assert_not_called()
    driver.protocol.send.assert_not_called()


def test_unsolicited_status_routes_without_zone_hint(driver):
    for code, parameter in [
        ("PWR", "01"), ("ZMT", "01"), ("TUN", "10055"), ("TUZ", "01341"),
        ("PRS", "28"), ("PRZ", "01"), ("LMD", "40"), ("SWL", "-F"),
        ("XAT", "Artist"), ("SLP", "OFF"),
    ]:
        driver.apply_message(ISCPMessage(code, parameter))
    main, zone2 = driver.state.zones["main"], driver.state.zones["zone2"]
    assert main.power == PowerState.ON
    assert zone2.mute == MuteState.MUTED
    assert main.tuner_frequency == "10055" and zone2.tuner_frequency == "01341"
    assert main.preset == 40 and zone2.preset == 1
    assert main.listening_mode == "40"
    assert main.extras == {"subwoofer_level": -15, "xm_artist": "Artist", "sleep_minutes": 0}


def test_main_power_off_to_on_starts_new_initialization_epoch(driver):
    driver.apply_message(ISCPMessage("PWR", "00"))
    epoch = driver.initialization_epoch

    driver.apply_message(ISCPMessage("PWR", "01"))

    assert driver.initialization_epoch == epoch + 1
    assert driver.state.connected and not driver.state.ready


def test_tx_start_stays_unready_until_initial_state_refresh(driver):
    driver.start()

    assert driver.state.connected
    assert not driver.state.ready
    assert driver.initialization_complete

    driver.complete_initialization(driver.initialization_epoch)

    assert driver.state.ready


def test_timeout_and_unavailable_response_preserve_state(driver):
    driver.apply_message(ISCPMessage("MVL", "32"))
    driver.protocol.transact.side_effect = ProtocolTimeout("no response")
    with pytest.raises(ProtocolTimeout):
        driver.set_volume("main", 60)
    assert driver.state.zones["main"].volume == 50
    driver.protocol.transact.side_effect = None
    driver.protocol.transact.return_value = ISCPMessage("MVL", "N/A")
    result = driver.step_volume("main", "up")
    assert result.accepted and not result.confirmed
    assert driver.state.zones["main"].volume == 50


def test_repeated_status_does_not_report_state_change(driver):
    driver.protocol.transact.return_value = ISCPMessage("PWR", "01")
    assert driver.set_power("main", True).state_changed
    assert not driver.set_power("main", True).state_changed


def test_malformed_status_is_not_a_confirmed_value(driver):
    with pytest.raises(ProtocolMessageError):
        driver.apply_message(ISCPMessage("PWR", "banana"))
    assert driver.state.zones["main"].power == PowerState.UNKNOWN


def test_query_all_refreshes_every_applicable_family(driver):
    driver.protocol.transact.side_effect = lambda command, parameter: ISCPMessage(
        command, "31" if command == "SLI" else "N/A"
    )
    driver.query_all()
    commands = {call.args[0] for call in driver.protocol.transact.call_args_list}
    assert commands == {
        "PWR", "AMT", "MVL", "SLI", "TUN", "PRS", "LMD",
        "ZPW", "ZMT", "ZVL", "SLZ", "TUZ", "PRZ",
        "SLP", "SWL", "CTL", "DIF", "DIM", "SLA", "RES", "LTN", "RAS",
        "XCN", "XAT", "XTI", "XCH", "XCT",
    }


def test_both_zones_off_enter_standby_without_fabricating_fresh_state(driver):
    driver._set_connected(True)
    driver.apply_message(ISCPMessage("MVL", "32"))
    driver.apply_message(ISCPMessage("PWR", "00"))
    assert not driver.standby
    driver.apply_message(ISCPMessage("ZPW", "00"))

    assert driver.standby
    assert driver.state.connected and not driver.state.ready
    assert driver.state.zones["main"].volume == 50
    driver.protocol.transact.side_effect = ProtocolTimeout("sleeping")
    driver.health_check(0.2)
    assert driver.protocol.transact.call_count == 2
    assert driver.standby and not driver.state.ready


def test_startup_silence_keeps_wake_path_without_assuming_power_off(driver):
    driver.start()
    driver.protocol.transact.side_effect = ProtocolTimeout("sleeping")

    driver.query_all()

    assert driver.standby
    assert driver.state.connected and not driver.state.ready
    assert all(zone.power == PowerState.UNKNOWN for zone in driver.state.zones.values())
    assert [call.args for call in driver.protocol.transact.call_args_list] == [
        ("PWR", "QSTN"), ("ZPW", "QSTN"),
    ]
    driver.protocol.send.assert_not_called()


def test_active_receiver_silence_is_not_treated_as_standby(driver):
    driver.apply_message(ISCPMessage("PWR", "01"))
    driver.protocol.transact.side_effect = ProtocolTimeout("unresponsive")
    with pytest.raises(ProtocolTimeout):
        driver.health_check(0.2)
    with pytest.raises(ProtocolTimeout):
        driver.query_all()
    assert not driver.standby


def test_zone2_only_health_check_queries_zone2(driver):
    driver.apply_message(ISCPMessage("PWR", "00"))
    driver.apply_message(ISCPMessage("ZPW", "01"))
    driver.protocol.transact.return_value = ISCPMessage("ZPW", "01")

    driver.health_check(0.2)

    driver.protocol.transact.assert_called_once_with(
        "ZPW", "QSTN", timeout=0.2, total_timeout=0.2,
    )


def test_refresh_does_not_query_inactive_zone_controls(driver):
    driver.apply_message(ISCPMessage("SLI", "31"))

    def reply(command, parameter):
        return ISCPMessage(command, {"PWR": "00", "ZPW": "01"}.get(command, "N/A"))

    driver.protocol.transact.side_effect = reply
    driver.query_all()
    commands = {call.args[0] for call in driver.protocol.transact.call_args_list}
    assert commands == {"PWR", "ZPW", "ZMT", "ZVL", "SLZ", "TUZ", "PRZ"}


def test_source_wake_and_power_readback_start_only_one_refresh_epoch(driver):
    driver.apply_message(ISCPMessage("PWR", "00"))
    driver.apply_message(ISCPMessage("ZPW", "00"))
    epoch = driver.initialization_epoch

    driver.apply_message(ISCPMessage("SLZ", "23"))

    assert not driver.standby
    assert driver.state.connected and not driver.state.ready
    assert driver.state.zones["zone2"].power == PowerState.OFF
    driver.apply_message(ISCPMessage("ZPW", "01"))
    assert driver.initialization_epoch == epoch + 1
    driver.complete_initialization(epoch + 1)
    assert driver.state.ready


def test_standby_probe_detects_remote_zone2_wake(driver):
    driver.apply_message(ISCPMessage("PWR", "00"))
    driver.apply_message(ISCPMessage("ZPW", "00"))
    driver.protocol.transact.side_effect = [
        ProtocolTimeout("main silent"), ISCPMessage("ZPW", "01"),
    ]

    driver.health_check(0.2)

    assert not driver.standby
    assert driver.state.zones["zone2"].power == PowerState.ON
    assert not driver.state.ready
