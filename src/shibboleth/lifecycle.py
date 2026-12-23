"""Production lifecycle and recovery management.

Provides automatic reconnection with exponential backoff when the serial
connection fails. The state machine handles:

- Serial port unavailability (USB removed, adapter reset, device offline)
- Receiver power cycles
- Protocol initialization failures
- Automatic re-queries when connection is restored
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Callable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HealthCheckConfig:
    """Bounds for receiver response checks and state freshness."""

    interval: float = 30.0
    timeout: float = 2.0
    inactivity_timeout: float = 120.0

    def __post_init__(self) -> None:
        for name, value in (
            ("interval", self.interval),
            ("timeout", self.timeout),
            ("inactivity_timeout", self.inactivity_timeout),
        ):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a finite number greater than 0")
        if self.inactivity_timeout <= self.interval:
            raise ValueError("inactivity_timeout must be greater than interval")


class ConnectionState(str, Enum):
    """State in the connection lifecycle."""

    DISCONNECTED = "disconnected"
    OPENING_SERIAL = "opening_serial"
    PROTOCOL_INIT = "protocol_init"
    WAITING_READY = "waiting_ready"
    QUERY_STATE = "query_state"
    OPERATIONAL = "operational"
    STANDBY = "standby"
    BACKOFF = "backoff"
    RECONNECT = "reconnect"


@dataclass(frozen=True)
class BackoffConfig:
    """Exponential backoff configuration.

    Backoff sequence: 1s, 2s, 4s, 8s, 16s, 32s, 60s, 60s, ...
    with optional maximum retry interval.
    """

    initial_delay: float = 1.0
    multiplier: float = 2.0
    max_delay: float = 60.0

    def __post_init__(self) -> None:
        if not self.initial_delay > 0:
            raise ValueError("initial_delay must be greater than 0")
        if not self.multiplier >= 1:
            raise ValueError("multiplier must be at least 1")
        if not self.max_delay >= self.initial_delay:
            raise ValueError("max_delay must be at least initial_delay")

    def next_delay(self, attempt: int) -> float:
        """Calculate delay for the given attempt (0-indexed)."""
        if attempt < 0:
            return self.initial_delay
        try:
            delay = self.initial_delay * (self.multiplier ** attempt)
        except OverflowError:
            return self.max_delay
        return min(delay, self.max_delay)


class ConnectionLifecycle:
    """Manages connection state machine and automatic recovery.

    Transitions:
      DISCONNECTED
        ↓
      OPENING_SERIAL (attempt to open serial port)
        ├→ PROTOCOL_INIT (port opened, start driver)
        │   ├→ WAITING_READY (waiting for device readiness, e.g., SSP PutModuleReady)
        │   │   ├→ QUERY_STATE (ready, start state query)
        │   │   │   └→ OPERATIONAL (success, continuous monitoring)
        │   │   └→ BACKOFF (timeout/failure)
        │   └→ BACKOFF (init failure)
        └→ BACKOFF (port open failed)
            ↓
      RECONNECT (wait exponential backoff)
        └→ OPENING_SERIAL (retry)

    A driver that supports silent standby may enter STANDBY while retaining
    wake controls, then return to QUERY_STATE on an observed wake.

    When OPERATIONAL, a health-check failure or serial I/O error triggers:
      OPERATIONAL → BACKOFF → RECONNECT → OPENING_SERIAL → ...

    Consumers can:
    - Poll state() to check current connection state
    - Subscribe with add_state_listener() for state change notifications
    - Set on_error() callback for explicit error handling
    """

    def __init__(
        self,
        backoff_config: BackoffConfig | None = None,
        event_sink: Callable[[str], None] | None = None,
    ) -> None:
        self.backoff_config = backoff_config or BackoffConfig()
        self.event_sink = event_sink
        self._state = ConnectionState.DISCONNECTED
        self._attempt = 0
        self._last_error: Exception | None = None
        self._lock = threading.RLock()
        self._state_listeners: list[Callable[[ConnectionState], None]] = []
        self._stop_event = threading.Event()

    @property
    def state(self) -> ConnectionState:
        """Current connection state."""
        with self._lock:
            return self._state

    @property
    def attempt(self) -> int:
        """Current reconnection attempt (0-indexed)."""
        with self._lock:
            return self._attempt

    @property
    def last_error(self) -> Exception | None:
        """Last error that occurred."""
        with self._lock:
            return self._last_error

    def add_state_listener(self, callback: Callable[[ConnectionState], None]) -> None:
        """Subscribe to state change notifications."""
        with self._lock:
            self._state_listeners.append(callback)

    def transition_to(self, new_state: ConnectionState, error: Exception | None = None) -> None:
        """Transition to a new state.

        Args:
            new_state: Target state
            error: Optional error that triggered the transition
        """
        with self._lock:
            old_state = self._state
            self._state = new_state
            self._last_error = error

            if new_state == ConnectionState.BACKOFF and old_state != ConnectionState.BACKOFF:
                self._attempt += 1

            if new_state == ConnectionState.OPERATIONAL:
                recovered_attempts = self._attempt
                self._attempt = 0
            else:
                recovered_attempts = 0
            attempt = self._attempt
            delay = self.backoff_config.next_delay(attempt - 1) if new_state == ConnectionState.BACKOFF else 0

            listeners = self._state_listeners.copy()

        if error:
            # Log each failure at DEBUG, but summarize persistent recovery
            # failures at attempts 1, 2, 4, 8, ... without mutable log counters.
            level = logging.WARNING if attempt <= 1 or attempt & (attempt - 1) == 0 else logging.DEBUG
            logger.log(level, "connection %s -> %s attempt=%d retry_delay=%.3fs error=%s",
                       old_state.value, new_state.value, attempt, delay, error)
        else:
            logger.debug("connection state: %s -> %s attempt=%d", old_state.value, new_state.value, attempt)
        if new_state == ConnectionState.OPERATIONAL:
            logger.info("receiver operational recovered_after_attempts=%d", recovered_attempts)

        for listener in listeners:
            try:
                listener(new_state)
            except Exception:
                logger.exception("error in state listener")

    def get_backoff_delay(self) -> float:
        """Calculate current backoff delay in seconds."""
        with self._lock:
            return self.backoff_config.next_delay(self._attempt - 1)

    def reset_backoff(self) -> None:
        """Reset attempt counter and backoff delay."""
        with self._lock:
            self._attempt = 0

    def should_stop(self) -> bool:
        """Check if the lifecycle loop should exit."""
        return self._stop_event.is_set()

    def request_stop(self) -> None:
        """Signal that the lifecycle loop should exit."""
        self._stop_event.set()


class LifecycleContext:
    """Context manager for safe lifecycle transitions during operations.

    Automatically handles errors and transitions to BACKOFF state if an
    exception occurs during an operation.

    Example:
        with LifecycleContext(lifecycle, "open_serial") as ctx:
            transport.open()
            ctx.success()  # Mark as successful
        # If exception occurs, automatically transitions to BACKOFF
    """

    def __init__(self, lifecycle: ConnectionLifecycle, operation: str) -> None:
        self.lifecycle = lifecycle
        self.operation = operation
        self._succeeded = False

    def __enter__(self) -> LifecycleContext:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        if exc_type is not None:
            logger.debug("lifecycle operation=%s failed", self.operation,
                         exc_info=(exc_type, exc_val, exc_tb))
            self.lifecycle.transition_to(
                ConnectionState.BACKOFF,
                error=exc_val if isinstance(exc_val, Exception) else None,
            )
            return True  # Suppress exception

        if not self._succeeded:
            logger.debug("lifecycle operation=%s did not confirm success", self.operation)
            self.lifecycle.transition_to(
                ConnectionState.BACKOFF,
                error=RuntimeError(f"{self.operation} incomplete"),
            )

        return False

    def success(self) -> None:
        """Mark the operation as successful."""
        self._succeeded = True
