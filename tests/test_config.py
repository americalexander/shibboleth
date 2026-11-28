import pytest

from receiverctl.__main__ import main
from receiverctl.config import ConfigError, load_config, parse_config
from receiverctl.lifecycle import BackoffConfig


def base(**receiver):
    return {
        "receiver": {"type": "tx_sr706", "serial": {"device": "/dev/ttyUSB0"}, **receiver},
        "mqtt": {"host": "mqtt.example", "username": "u", "password": "p"},
    }


def test_tx_defaults():
    cfg = parse_config(base())
    assert cfg.receiver_type == "tx_sr706"
    assert cfg.serial.baudrate == 9600
    assert cfg.mqtt.port == 1883
    assert cfg.mqtt.base_topic == "receiver"
    assert "password" not in repr(cfg.mqtt)


def test_sr_default_baud_and_override():
    data = base(type="sr_h1000")
    assert parse_config(data).serial.baudrate == 57600
    data["receiver"]["serial"]["baudrate"] = 115200
    assert parse_config(data).serial.baudrate == 115200


def test_reconnect_section():
    cfg = parse_config(base(reconnect={"max_delay": 30}))
    assert cfg.backoff == BackoffConfig(max_delay=30.0)


@pytest.mark.parametrize("mutate", [
    lambda d: d["mqtt"].update(hots="x"),
    lambda d: d["mqtt"].pop("host"),
    lambda d: d["mqtt"].update(port=70000),
    lambda d: d["mqtt"].update(password=1234),
    lambda d: d["mqtt"].update(base_topic="a/#"),
    lambda d: d["receiver"]["serial"].pop("device"),
    lambda d: d["receiver"].update(type="nope"),
    lambda d: d["receiver"]["serial"].update(baudrate=True),
    lambda d: d["receiver"].update(reconnect={"initial_delay": 0}),
])
def test_invalid_configs(mutate):
    data = base()
    mutate(data)
    with pytest.raises(ConfigError):
        parse_config(data)


def test_load_from_file(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "receiver:\n  type: sr_h1000\n  serial:\n    device: COM3\n"
        "mqtt:\n  host: broker\n",
        encoding="utf-8",
    )
    assert load_config(path).serial.device == "COM3"


def test_main_missing_file_returns_2(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "missing.yaml")]) == 2
    assert "configuration error" in capsys.readouterr().err


def test_backoff_overflow_is_capped():
    assert BackoffConfig().next_delay(10_000) == 60
