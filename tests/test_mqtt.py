import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from receiverctl.models import PowerState, ReceiverState, ZoneState
from receiverctl.mqtt import MQTTAdapter, MQTTConfig


class FakeDriver:
    def __init__(self, connected=True, ready=True):
        zone_caps = SimpleNamespace(power=True, mute=True, volume=True, source=True)
        source_caps = SimpleNamespace(power=True, mute=False, volume=True, channel=True)
        self.capabilities = SimpleNamespace(
            zones={"main": zone_caps}, sources={"sirius": source_caps}
        )
        self.state = SimpleNamespace(connected=connected, ready=ready)
        self.calls = []

    def set_volume(self, zone, value):
        if not 0 <= value <= 100:
            raise ValueError("volume must be between 0 and 100")
        self.calls.append(("set_volume", zone, value))

    def set_source(self, zone, value):
        self.calls.append(("set_source", zone, value))

    def set_source_channel(self, source, value):
        if not 0 <= value <= 255:
            raise ValueError("channel must be between 0 and 255")
        self.calls.append(("set_source_channel", source, value))


def make(driver=None):
    adapter = MQTTAdapter(MQTTConfig(host="h"), driver or FakeDriver(), lambda e: None)
    adapter.client = MagicMock()
    return adapter


def send(adapter, topic, payload, retain=False):
    msg = SimpleNamespace(topic=topic, payload=payload.encode(), retain=retain)
    adapter._on_message(None, None, msg)


def errors(adapter):
    return [
        json.loads(c.args[1])
        for c in adapter.client.publish.call_args_list
        if c.args[0] == "receiver/errors"
    ]


def test_valid_command_reaches_driver():
    a = make()
    send(a, "receiver/main/volume/set", "42")
    assert a.driver.calls == [("set_volume", "main", 42.0)]
    assert errors(a) == []


def test_non_numeric_volume_publishes_error():
    a = make()
    send(a, "receiver/main/volume/set", "banana")
    [err] = errors(a)
    assert err["topic"] == "receiver/main/volume/set"
    assert "banana" in err["error"]
    assert a.driver.calls == []


def test_nan_volume_rejected():
    a = make()
    send(a, "receiver/main/volume/set", "nan")
    assert len(errors(a)) == 1


def test_out_of_range_channel_reports_driver_error():
    a = make()
    send(a, "receiver/sources/sirius/channel/set", "999999")
    assert errors(a)[0]["error"] == "channel must be between 0 and 255"


def test_out_of_range_volume_reports_driver_error():
    a = make()
    send(a, "receiver/main/volume/set", "500")
    assert errors(a)[0]["error"] == "volume must be between 0 and 100"


def test_unknown_zone_and_unsupported_field():
    a = make()
    send(a, "receiver/zone9/volume/set", "1")
    send(a, "receiver/sources/sirius/mute/set", "on")
    assert len(errors(a)) == 2


def test_not_connected_rejected():
    a = make(FakeDriver(connected=False))
    send(a, "receiver/main/volume/set", "10")
    assert "not connected" in errors(a)[0]["error"]
    assert a.driver.calls == []


def test_source_token_rejects_line_injection():
    a = make()
    send(a, "receiver/main/source/set", "SIRIUS\rPWR00")
    assert len(errors(a)) == 1
    assert a.driver.calls == []


def test_retained_set_ignored():
    a = make()
    send(a, "receiver/main/volume/set", "10", retain=True)
    assert a.driver.calls == []
    assert errors(a) == []


def test_unexpected_exception_does_not_escape():
    a = make()
    a.driver.set_volume = MagicMock(side_effect=RuntimeError("boom"))
    send(a, "receiver/main/volume/set", "10")
    assert errors(a)[0]["error"] == "boom"


def test_connect_failure_does_not_subscribe():
    a = make()
    a._on_connect(a.client, None, None, SimpleNamespace(is_failure=True), None)
    a.client.subscribe.assert_not_called()


def test_connect_subscribes_and_republishes_snapshot():
    a = make()
    a.driver.state = ReceiverState(connected=True, ready=True)
    a.driver.state.zones["main"] = ZoneState(power=PowerState.ON, volume=50.0)
    a._on_connect(a.client, None, None, SimpleNamespace(is_failure=False), None)
    assert a.client.subscribe.call_count == 2
    published = {c.args[0]: c.args[1] for c in a.client.publish.call_args_list}
    assert published["receiver/availability"] == "online"
    assert published["receiver/main/power/state"] == "on"
    assert published["receiver/main/volume/state"] == "50.0"
    assert "receiver/main/mute/state" not in published
