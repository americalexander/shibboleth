import pytest
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from shibboleth.__main__ import configure_logging, main
from shibboleth.config import ConfigError, load_config, parse_config
from shibboleth.lifecycle import BackoffConfig, HealthCheckConfig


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


def test_health_check_section():
    cfg = parse_config(base(health_check={
        "interval": 10, "timeout": 1, "inactivity_timeout": 45,
    }))
    assert cfg.health_check == HealthCheckConfig(
        interval=10, timeout=1, inactivity_timeout=45,
    )


def test_response_timeout_reaches_tx_driver():
    from shibboleth.app import ReceiverApplication

    app = ReceiverApplication(parse_config(base(response_timeout=0.75)))
    assert app.driver.protocol.response_timeout == 0.75


@pytest.mark.parametrize("timeout", [0, -1, True, "slow", None, float("inf"), float("nan")])
def test_invalid_response_timeout(timeout):
    with pytest.raises(ConfigError, match="receiver.response_timeout"):
        parse_config(base(response_timeout=timeout))


def test_response_timeout_is_tx_only():
    with pytest.raises(ConfigError, match="only supported for tx_sr706"):
        parse_config(base(type="sr_h1000", response_timeout=1))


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
    lambda d: d["receiver"].update(health_check={"timeout": float("inf")}),
    lambda d: d["receiver"].update(health_check={
        "interval": 10, "inactivity_timeout": 10,
    }),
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


def test_logging_logger_overrides():
    data = base()
    data["logging"] = {"level": "info", "loggers": {"shibboleth.protocol.ssp": "debug"}}
    config = parse_config(data)
    assert config.log_level == "INFO"
    assert config.log_levels == {"shibboleth.protocol.ssp": "DEBUG"}


@pytest.mark.parametrize("overrides", [
    [], {"": "DEBUG"}, {"unrelated": "DEBUG"}, {"shibboleth.protocol": "TRACE"},
    {"shibboleth..ssp": "DEBUG"}, {"shibboleth.protocol": True},
])
def test_invalid_logger_overrides_rejected(overrides):
    data = base()
    data["logging"] = {"loggers": overrides}
    with pytest.raises(ConfigError):
        parse_config(data)


def test_queue_logging_filters_and_preserves_concurrent_records(monkeypatch):
    from io import StringIO

    output = StringIO()
    monkeypatch.setattr("sys.stderr", output)
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    for name in ("shibboleth.protocol.ssp", "shibboleth.protocol.ssp.wire",
                 "shibboleth.protocol.iscp.wire", "shibboleth.app"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.NOTSET)
    data = base()
    data["logging"] = {"level": "INFO", "loggers": {"shibboleth.protocol.ssp": "DEBUG"}}
    with configure_logging(parse_config(data)):
        logging.getLogger("shibboleth.app").debug("filtered application detail")
        logging.getLogger("shibboleth.protocol.ssp.wire").debug("filtered wire detail")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda n: logging.getLogger("shibboleth.protocol.ssp").debug("record-%d", n), range(40)))
    lines = output.getvalue().splitlines()
    assert len(lines) == 40
    assert all("ThreadPoolExecutor" in line for line in lines)
    assert {line.split("record-")[1] for line in lines} == {str(n) for n in range(40)}
    assert root.handlers == []
    assert logging.getLogger("shibboleth.protocol.ssp").level == logging.NOTSET


def test_logging_output_does_not_block_producer(monkeypatch):
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    for name in ("shibboleth.protocol.ssp.wire", "shibboleth.protocol.iscp.wire"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.NOTSET)
    writing = threading.Event()
    release = threading.Event()

    class SlowOutput:
        def write(self, text):
            writing.set()
            assert release.wait(2)

        def flush(self):
            pass

    monkeypatch.setattr("sys.stderr", SlowOutput())
    with configure_logging(parse_config(base())):
        try:
            root.info("first record")
            assert writing.wait(1)
            producer_done = threading.Event()

            def produce():
                root.info("second record")
                producer_done.set()

            thread = threading.Thread(target=produce)
            thread.start()
            assert producer_done.wait(1)
            thread.join(1)
        finally:
            release.set()
