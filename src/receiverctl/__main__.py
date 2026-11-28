"""Command-line entry point.

    receiverctl --config /etc/receiverctl.yaml
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from pathlib import Path

from .app import ReceiverApplication
from .config import ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="receiverctl")
    parser.add_argument(
        "-c", "--config", type=Path, required=True,
        help="path to the YAML configuration file",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"receiverctl: configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())

    app = ReceiverApplication(config)
    app.start()
    try:
        stop.wait()
    finally:
        app.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
