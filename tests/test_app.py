from unittest.mock import MagicMock

import pytest

from shibboleth.app import AppConfig, ReceiverApplication
from shibboleth.mqtt import MQTTConfig
from shibboleth.protocol.iscp import ISCPMessage
from shibboleth.protocol.ssp import LinkOp, SSPFrame
from shibboleth.transport import SerialConfig


class UnusedTransport:
    def open(self):
        raise AssertionError("transport should not be opened by application construction")

    def close(self):
        pass

    @property
    def is_open(self):
        return False

    def write(self, data):
        raise AssertionError("transport should not be used by state-event integration test")

    def read(self, size=1):
        return b""

    def read_until(self, terminator, size=4096):
        return b""


@pytest.fixture
def application(monkeypatch, request):
    receiver_type = request.param
    monkeypatch.setattr("shibboleth.app.PySerialTransport", lambda config: UnusedTransport())
    app = ReceiverApplication(
        AppConfig(
            receiver_type=receiver_type,
            serial=SerialConfig(device="unused", baudrate=57600),
            mqtt=MQTTConfig(host="unused"),
        )
    )
    app.mqtt.client = MagicMock()
    app.mqtt.client.publish.return_value.rc = 0
    return app


@pytest.mark.parametrize(
    "application",
    ["tx_sr706", "sr_h1000"],
    indirect=True,
)
def test_application_initializes_authoritative_state_and_routes_driver_events_to_mqtt(application):
    state = application.state.state
    assert set(state.zones) == set(application.driver.capabilities.zones)
    assert set(state.sources) == set(application.driver.capabilities.sources)
    assert state.zones.keys() == application.driver.state.zones.keys()
    assert state.sources.keys() == application.driver.state.sources.keys()

    if application.driver.capabilities.model == "TX-SR706":
        application.driver.apply_message(ISCPMessage("PWR", "01"))
        expected_topic = "receiver/main/power/state"
        expected_value = "on"
        assert application.state.state.zones["main"].power.value == "on"
    else:
        application.driver._handle_ssp_frame(
            SSPFrame(3, 0, 7, LinkOp.MSG, b"\x80\x05\x03\x02\x01")
        )
        expected_topic = "receiver/sources/sirius/extras/signal_quality/state"
        expected_value = "{'composite': 3, 'satellite': 2, 'terrestrial': 1}"
        assert application.state.state.sources["sirius"].extras["signal_quality"]["composite"] == 3

    assert (expected_topic, expected_value) in [
        (call.args[0], call.args[1])
        for call in application.mqtt.client.publish.call_args_list
    ]


@pytest.mark.parametrize(
    "application",
    ["tx_sr706", "sr_h1000"],
    indirect=True,
)
def test_application_state_is_a_snapshot_not_an_independently_mutable_copy(application):
    snapshot = application.state.state
    driver_snapshot = application.driver.state
    if snapshot.zones:
        snapshot.zones["main"].extras["private"] = True
        driver_snapshot.zones["main"].extras["private"] = True
        assert "private" not in application.driver.state.zones["main"].extras
    else:
        snapshot.sources["sirius"].extras["private"] = True
        driver_snapshot.sources["sirius"].extras["private"] = True
        assert "private" not in application.driver.state.sources["sirius"].extras


@pytest.mark.parametrize("application", ["sr_h1000"], indirect=True)
def test_unsolicited_sr_h1000_status_flows_through_application_state_and_mqtt(application):
    application.driver._handle_ssp_frame(
        SSPFrame(3, 0, 9, LinkOp.MSG, b"\x80\x04\x00\x00\x2a")
    )
    assert application.state.state.sources["sirius"].channel == 42
    assert (
        "receiver/sources/sirius/channel/state",
        "42",
    ) in [
        (call.args[0], call.args[1])
        for call in application.mqtt.client.publish.call_args_list
    ]


@pytest.mark.parametrize("application", ["tx_sr706"], indirect=True)
def test_mqtt_command_round_trip_updates_the_single_application_state(application):
    application.driver._set_connected(True)
    application.driver.protocol.transact = MagicMock(return_value=ISCPMessage("MVL", "32"))
    message = type("Message", (), {
        "topic": "receiver/main/volume/set",
        "payload": b"50",
        "retain": False,
    })()

    application.mqtt._on_message(application.mqtt.client, None, message)

    assert application.driver.state.zones["main"].volume == 50
    assert application.state.state.zones["main"].volume == 50
    assert (
        "receiver/main/volume/state",
        "50.0",
    ) in [
        (call.args[0], call.args[1])
        for call in application.mqtt.client.publish.call_args_list
    ]


@pytest.mark.parametrize("application", ["tx_sr706"], indirect=True)
@pytest.mark.parametrize("zone,field,payload,command,status", [
    ("main", "power", "on", "PWR", "01"),
    ("zone2", "power", "on", "ZPW", "01"),
    ("main", "source", "23", "SLI", "23"),
    ("zone2", "source", "23", "SLZ", "23"),
])
def test_mqtt_can_wake_either_onkyo_zone_from_standby(
    application, zone, field, payload, command, status,
):
    from types import SimpleNamespace

    driver = application.driver
    driver.apply_message(ISCPMessage("PWR", "00"))
    driver.apply_message(ISCPMessage("ZPW", "00"))
    driver.protocol.transact = MagicMock(return_value=ISCPMessage(command, status))

    application.mqtt._on_message(None, None, SimpleNamespace(
        topic=f"receiver/{zone}/{field}/set", payload=payload.encode(), retain=False,
    ))

    driver.protocol.transact.assert_called_once_with(
        command, status, expected_parameter=status,
    )
    assert not driver.standby
    assert not driver.state.ready
    assert not any(
        call.args[0] == "receiver/errors"
        for call in application.mqtt.client.publish.call_args_list
    )


@pytest.mark.parametrize("application", ["tx_sr706"], indirect=True)
@pytest.mark.parametrize("field,payload,retained,disconnect", [
    ("volume", "50", False, False),
    ("power", "on", True, False),
    ("source", "23", False, True),
])
def test_onkyo_standby_does_not_bypass_other_command_guards(
    application, field, payload, retained, disconnect,
):
    from types import SimpleNamespace

    driver = application.driver
    driver.apply_message(ISCPMessage("PWR", "00"))
    driver.apply_message(ISCPMessage("ZPW", "00"))
    if disconnect:
        driver.invalidate_state()
    driver.protocol.transact = MagicMock()
    application.mqtt._on_message(None, None, SimpleNamespace(
        topic=f"receiver/main/{field}/set", payload=payload.encode(), retain=retained,
    ))
    driver.protocol.transact.assert_not_called()


@pytest.mark.parametrize("application", ["tx_sr706"], indirect=True)
@pytest.mark.parametrize("zone,field,payload,command,status,expected", [
    ("main", "tuner_frequency", "10055", "TUN", "10055", "10055"),
    ("zone2", "tuner_frequency", "00530", "TUZ", "00530", "00530"),
    ("main", "preset", "40", "PRS", "28", 40),
    ("zone2", "preset", "1", "PRZ", "01", 1),
])
def test_mqtt_tuner_command_round_trip(application, zone, field, payload, command, status, expected):
    from types import SimpleNamespace

    application.driver._set_connected(True)
    application.driver.protocol.send = MagicMock()
    application.driver.protocol.transact = MagicMock(return_value=ISCPMessage(command, status))
    application.mqtt._on_message(None, None, SimpleNamespace(
        topic=f"receiver/{zone}/{field}/set", payload=payload.encode(), retain=False,
    ))
    assert getattr(application.state.state.zones[zone], field) == expected
    application.driver.protocol.send.assert_called_once_with(command, status)
    application.driver.protocol.transact.assert_called_once_with(command, "QSTN")
    published = [(c.args[0], c.args[1]) for c in application.mqtt.client.publish.call_args_list]
    assert (f"receiver/{zone}/{field}/state", str(expected)) in published
    assert not any(topic == "receiver/errors" for topic, _ in published)


@pytest.mark.parametrize("application", ["tx_sr706"], indirect=True)
@pytest.mark.parametrize("field,payload", [("tuner_frequency", "10055"), ("preset", "1")])
@pytest.mark.parametrize("retained", [True, False])
def test_tuner_commands_do_not_transmit_when_retained_or_unready(application, field, payload, retained):
    from types import SimpleNamespace

    application.driver._set_connected(True, ready=retained)
    application.driver.protocol.transact = MagicMock()
    application.mqtt._on_message(None, None, SimpleNamespace(
        topic=f"receiver/main/{field}/set", payload=payload.encode(), retain=retained,
    ))
    application.driver.protocol.transact.assert_not_called()
    assert getattr(application.state.state.zones["main"], field) is None
    published = [(c.args[0], c.args[1]) for c in application.mqtt.client.publish.call_args_list]
    assert not any(topic == f"receiver/main/{field}/state" for topic, _ in published)
    assert any(topic == "receiver/errors" for topic, _ in published) == (not retained)


@pytest.mark.parametrize("application", ["tx_sr706"], indirect=True)
@pytest.mark.parametrize("zone,command", [("main", "MVL"), ("zone2", "ZVL")])
@pytest.mark.parametrize("payload,parameter", [("up", "UP"), ("DOWN", "DOWN")])
def test_mqtt_volume_step_sends_relative_command(application, zone, command, payload, parameter):
    from types import SimpleNamespace

    application.driver._set_connected(True)
    application.driver.protocol.transact = MagicMock(return_value=ISCPMessage(command, "32"))
    application.mqtt._on_message(None, None, SimpleNamespace(
        topic=f"receiver/{zone}/volume_step/set", payload=payload.encode(), retain=False,
    ))
    application.driver.protocol.transact.assert_called_once_with(
        command, parameter, expected_parameter=None,
    )


@pytest.mark.parametrize("application", ["tx_sr706"], indirect=True)
def test_mqtt_volume_step_rejects_other_payloads(application):
    from types import SimpleNamespace

    application.driver._set_connected(True)
    application.driver.protocol.transact = MagicMock()
    application.mqtt._on_message(None, None, SimpleNamespace(
        topic="receiver/main/volume_step/set", payload=b"loud", retain=False,
    ))
    application.driver.protocol.transact.assert_not_called()
    published = [c.args[0] for c in application.mqtt.client.publish.call_args_list]
    assert "receiver/errors" in published


@pytest.mark.parametrize("application", ["sr_h1000"], indirect=True)
def test_application_listener_failure_does_not_break_other_event_consumers(application, caplog):
    application.state.add_listener(
        lambda event: (_ for _ in ()).throw(RuntimeError("listener failed"))
    )
    application.driver._set_source_field("sirius", "channel", 17)
    assert application.state.state.sources["sirius"].channel == 17
    assert (
        "receiver/sources/sirius/channel/state",
        "17",
    ) in [
        (call.args[0], call.args[1])
        for call in application.mqtt.client.publish.call_args_list
    ]
    assert "state event listener failed" in caplog.text


@pytest.mark.parametrize("application", ["tx_sr706"], indirect=True)
def test_application_fans_out_concurrent_updates_in_authoritative_order(application):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(
            lambda value: application.driver._set_zone_extra("main", "counter", value),
            range(100),
        ))
    published = [
        call.args[1]
        for call in application.mqtt.client.publish.call_args_list
        if call.args[0] == "receiver/main/extras/counter/state"
    ]
    assert len(published) == 100
    assert published[-1] == str(application.state.state.zones["main"].extras["counter"])


@pytest.mark.parametrize("application", ["sr_h1000"], indirect=True)
def test_state_manager_rejects_events_for_unknown_state_fields(application):
    from shibboleth.contracts import ReceiverEvent

    with pytest.raises(KeyError, match="unknown source"):
        application.state.apply(
            ReceiverEvent(zone=None, source="missing", field="channel", value=1)
        )
    with pytest.raises(ValueError, match="unknown state field"):
        application.state.apply(
            ReceiverEvent(zone=None, source="sirius", field="missing", value=1)
        )


@pytest.mark.parametrize("application", ["tx_sr706"], indirect=True)
def test_application_always_stops_mqtt_when_receiver_shutdown_fails(application):
    application.managed_driver.stop = MagicMock(
        side_effect=RuntimeError("receiver worker did not stop")
    )
    application.mqtt.stop = MagicMock()

    with pytest.raises(RuntimeError, match="receiver worker did not stop"):
        application.stop()

    application.mqtt.stop.assert_called_once_with()
