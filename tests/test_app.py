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
