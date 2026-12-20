"""Onkyo/Integra Serial Control Protocol (ISCP) over RS-232C.

The supplied TX-SR706 workbook specifies 9600 8N1, no flow control, with
messages beginning with ``!1`` and terminated by CR, LF, or CR/LF.  The
receiver responds to commands/questions with status messages and may also send
unsolicited notifications when state changes.
"""

from __future__ import annotations

import math

import threading
import logging
import time
from dataclasses import dataclass
from typing import Callable, Final

from ..contracts import SerialTransport
from .base import (
    ProtocolEvent,
    ProtocolMessageError,
    ProtocolTimeout,
    StreamProtocol,
    TransactionRegistry,
)


CR: Final[bytes] = b"\r"
LF: Final[bytes] = b"\n"
EOF: Final[bytes] = b"\x1a"
logger = logging.getLogger(__name__)
wire_logger = logging.getLogger(__name__ + ".wire")


@dataclass(frozen=True)
class ISCPMessage:
    """One decoded ISCP message."""

    command: str
    parameter: str
    unit_type: str = "1"

    @property
    def is_question(self) -> bool:
        return self.parameter.upper() == "QSTN"

    def encode(self, terminator: bytes = CR) -> bytes:
        if len(self.command) != 3:
            raise ValueError("ISCP command must contain exactly three characters")
        if len(self.unit_type) != 1:
            raise ValueError("ISCP unit_type must contain exactly one character")
        return (
            b"!" + self.unit_type.encode("ascii")
            + self.command.encode("ascii")
            + self.parameter.encode("ascii")
            + terminator
        )


class ISCPParser:
    """Incremental parser for the RS-232 ISCP byte stream."""

    def __init__(self, terminators: tuple[bytes, ...] = (CR, LF, b"\r\n", EOF)) -> None:
        self.terminators = tuple(sorted(terminators, key=len, reverse=True))
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[ISCPMessage]:
        self._buffer.extend(data)
        messages: list[ISCPMessage] = []
        while True:
            start = self._buffer.find(b"!")
            if start < 0:
                self._buffer.clear()
                break
            if start:
                del self._buffer[:start]

            found = self._find_terminator()
            if found is None:
                break
            end, term_len = found
            raw = bytes(self._buffer[:end])
            del self._buffer[: end + term_len]
            messages.append(self.decode(raw))
        return messages

    def _find_terminator(self) -> tuple[int, int] | None:
        candidates: list[tuple[int, int]] = []
        for terminator in self.terminators:
            position = self._buffer.find(terminator)
            if position >= 0:
                candidates.append((position, len(terminator)))
        # Prefer the earliest terminator; when CR and CRLF begin at the same
        # byte, consume CRLF as one terminator rather than leaving its LF to
        # be discarded on the next parser iteration.
        return min(candidates, key=lambda item: (item[0], -item[1])) if candidates else None

    @staticmethod
    def decode(raw: bytes) -> ISCPMessage:
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ProtocolMessageError("ISCP message is not ASCII") from exc
        if len(text) < 5 or text[0] != "!":
            raise ProtocolMessageError(f"invalid ISCP message: {raw!r}")
        return ISCPMessage(
            command=text[2:5],
            parameter=text[5:],
            unit_type=text[1],
        )


class ISCPProtocol(StreamProtocol):
    """Continuous ISCP reader with serialized command transactions."""

    RESPONSE_TIMEOUT = 0.5

    def __init__(
        self,
        transport: SerialTransport,
        *,
        tx_terminator: bytes = CR,
        response_terminators: tuple[bytes, ...] = (CR, LF, b"\r\n", EOF),
        event_sink: Callable[[ISCPMessage], None] | None = None,
        error_sink: Callable[[BaseException], None] | None = None,
        response_timeout: float = RESPONSE_TIMEOUT,
    ) -> None:
        super().__init__(transport, self._protocol_event)
        self._validate_timeout(response_timeout)
        self.response_timeout = response_timeout
        self.tx_terminator = tx_terminator
        self.parser = ISCPParser(response_terminators)
        self._event_sink = event_sink
        self._error_sink = error_sink
        self._tx_lock = threading.Lock()
        self._response_lock = threading.RLock()
        self._pending: TransactionRegistry[str, ISCPMessage] = TransactionRegistry()
        self._pending_key = "request"
        self._expected_command: tuple[str, str] | None = None
        self._expected_parameter: str | None = None

    def encode(self, command: str, parameter: str = "", unit_type: str = "1") -> bytes:
        return ISCPMessage(command, parameter, unit_type).encode(self.tx_terminator)

    def send(self, command: str, parameter: str = "") -> None:
        """Send a command without waiting for its status response."""
        with self._tx_lock:
            self._log_message("TX", ISCPMessage(command, parameter))
            self.transport.write(self.encode(command, parameter))

    @staticmethod
    def _log_message(direction: str, message: ISCPMessage) -> None:
        safe_parameter = (
            message.parameter in {"QSTN", "UP", "DOWN", "TG", "N/A"}
            or (len(message.parameter) <= 5 and message.parameter
                and all(c in "0123456789ABCDEF+-" for c in message.parameter))
        )
        public_status = message.command in {
            "PWR", "AMT", "MVL", "SLI", "TUN", "PRS", "LMD",
            "ZPW", "ZMT", "ZVL", "SLZ", "TUZ", "PRZ", "SLP",
            "SWL", "CTL", "DIF", "DIM", "SLA", "RES", "LTN", "RAS", "XCH",
        }
        logger.debug("ISCP %s unit=%s command=%s parameter=%s parameter_bytes=%d",
                     direction, message.unit_type, message.command,
                     message.parameter if safe_parameter and public_status else "<redacted>",
                     len(message.parameter))
        if wire_logger.isEnabledFor(logging.DEBUG):
            safe = direction == "TX" and safe_parameter and public_status
            wire_logger.debug("ISCP %s wire=%s", direction,
                              message.encode()[:64].hex() if safe else "<parameter redacted>")

    def transact(
        self,
        command: str,
        parameter: str = "",
        *,
        timeout: float | None = None,
        expected_parameter: str | None = None,
        total_timeout: float | None = None,
    ) -> ISCPMessage:
        """Send a command/question and wait for its matching status message.

        ISCP has no sequence number, so requests are serialized.  By default
        a response must have the same command and unit type and must not be
        another ``QSTN``.  For commands whose response is expected to echo the
        requested value, ``expected_parameter`` can be supplied to prevent a
        same-command unsolicited notification from being consumed as the
        response.

        The response timeout starts after transport.write completes. Waiting
        for another transaction has its own bounded budget of the same length;
        serial transmission is bounded by the transport. total_timeout also
        caps lock/response waits against a shared deadline for health checks.

        ISCP provides no transaction ID, so a same-command unsolicited status
        which is otherwise indistinguishable from the solicited response
        cannot be identified perfectly by the protocol layer.  In that case
        the caller should supply ``expected_parameter`` when the protocol
        semantics permit it.
        """
        timeout = self.response_timeout if timeout is None else timeout
        self._validate_timeout(timeout)
        if total_timeout is not None:
            self._validate_timeout(total_timeout)
        started = time.monotonic()
        deadline = None if total_timeout is None else started + total_timeout
        lock_timeout = timeout if total_timeout is None else min(timeout, total_timeout)
        if not self._tx_lock.acquire(timeout=lock_timeout):
            logger.warning("ISCP transaction lock timeout command=%s timeout=%.3fs", command, timeout)
            raise ProtocolTimeout(f"timed out waiting to send ISCP command {command}")
        try:
            if deadline is not None and deadline <= time.monotonic():
                raise ProtocolTimeout(f"ISCP command {command} expired before transmission")
            transaction = self._pending.create(self._pending_key)
            with self._response_lock:
                self._expected_command = (command, "1")
                self._expected_parameter = expected_parameter
            try:
                self._log_message("TX", ISCPMessage(command, parameter))
                self.transport.write(self.encode(command, parameter))
                response_timeout = timeout
                if deadline is not None:
                    response_timeout = min(timeout, deadline - time.monotonic())
                    if response_timeout <= 0:
                        raise ProtocolTimeout(f"ISCP command {command} exceeded total timeout")
                response = transaction.wait(response_timeout)
                logger.debug("ISCP transaction completed command=%s elapsed=%.3fs",
                             command, time.monotonic() - started)
                return response
            except ProtocolTimeout:
                logger.warning("ISCP response timeout command=%s timeout=%.3fs", command, timeout)
                raise
            finally:
                with self._response_lock:
                    self._expected_command = None
                    self._expected_parameter = None
                self._pending.pop(self._pending_key)
        finally:
            self._tx_lock.release()

    @staticmethod
    def _validate_timeout(timeout: float) -> None:
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("ISCP timeout must be a finite number greater than 0")

    def _feed(self, data: bytes) -> None:
        for message in self.parser.feed(data):
            self._log_message("RX", message)
            with self._response_lock:
                if self._is_matching_response(message):
                    if self._pending.complete(self._pending_key, message):
                        logger.debug("ISCP matched response command=%s", message.command)
                        continue
            logger.debug("ISCP dispatching unsolicited/unmatched status command=%s", message.command)
            self._emit_event(ProtocolEvent(message=message, raw=message))

    def _is_matching_response(self, message: ISCPMessage) -> bool:
        expected = self._expected_command
        if expected is None or (message.command, message.unit_type) != expected:
            return False
        if message.is_question:
            # A QSTN notification cannot be the status response to a command
            # or question.
            return False
        if self._expected_parameter is not None:
            return message.parameter.upper() == self._expected_parameter.upper()
        return True

    def _protocol_event(self, event: ProtocolEvent) -> None:
        if self._event_sink is not None and isinstance(event.message, ISCPMessage):
            self._event_sink(event.message)
        elif self._error_sink is not None and isinstance(event.message, BaseException):
            self._error_sink(event.message)

    def _fail_pending(self, error: BaseException) -> None:
        self._pending.fail_all(error)
