"""Command-line entry point.

    shibboleth --config /etc/shibboleth.yaml
"""

from __future__ import annotations

import argparse
import logging
from logging.handlers import QueueHandler, QueueListener
import queue
from contextlib import contextmanager
from collections.abc import Generator
import signal
import sys
import threading
from pathlib import Path

from .app import AppConfig, ReceiverApplication
from .config import ConfigError, load_config


@contextmanager
def configure_logging(config: AppConfig) -> Generator[None]:
    """Configure once, before application worker threads start."""
    records = queue.SimpleQueue()
    output = logging.StreamHandler()
    output.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s [%(threadName)s]: %(message)s"
    ))
    queued = QueueHandler(records)
    root = logging.getLogger()
    previous_root_level = root.level
    levels = {
        "shibboleth.protocol.ssp.wire": "WARNING",
        "shibboleth.protocol.iscp.wire": "WARNING",
        **config.log_levels,
    }
    previous_levels = {name: logging.getLogger(name).level for name in levels}
    logging.basicConfig(
        level=config.log_level,
        handlers=[queued],
    )
    root.setLevel(config.log_level)
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)
    listener = QueueListener(records, output)
    listener.start()
    try:
        yield
    finally:
        listener.stop()
        root.removeHandler(queued)
        root.setLevel(previous_root_level)
        for name, level in previous_levels.items():
            logging.getLogger(name).setLevel(level)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shibboleth")
    parser.add_argument(
        "-c", "--config", type=Path, required=True,
        help="path to the YAML configuration file",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"shibboleth: configuration error: {exc}", file=sys.stderr)
        return 2

    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())

    with configure_logging(config):
        app = ReceiverApplication(config)
        try:
            app.start()
            while not stop.wait(0.25):
                if not app.managed_driver.is_running:
                    raise RuntimeError("receiver lifecycle worker exited unexpectedly")
        finally:
            app.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
