"""Thread-safe state snapshots and event fan-out for one receiver driver."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from copy import deepcopy

from .contracts import ReceiverEvent
from .models import ReceiverState

logger = logging.getLogger(__name__)


class StateManager:
    """Expose the driver's state and relay its observations to subscribers.

    The driver is the only owner and writer of receiver state. The manager
    deliberately does not maintain a second mutable copy: it requests atomic
    snapshots from the driver and fans out events after the driver applies
    them.
    """

    def __init__(self, snapshot_provider: Callable[[], ReceiverState]) -> None:
        self._snapshot_provider = snapshot_provider
        self._listeners: list[Callable[[ReceiverEvent], None]] = []
        self._lock = threading.RLock()

    @property
    def state(self) -> ReceiverState:
        """Return a detached, consistent snapshot of the authoritative state."""
        return deepcopy(self._snapshot_provider())

    def add_listener(self, listener: Callable[[ReceiverEvent], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def apply(self, event: ReceiverEvent) -> None:
        """Validate an already-applied driver event and notify listeners."""
        state = self._snapshot_provider()
        if event.source is not None:
            if event.source not in state.sources:
                raise KeyError(f"driver emitted an unknown source: {event.source}")
            target = state.sources[event.source]
        elif event.zone is not None:
            if event.zone not in state.zones:
                raise KeyError(f"driver emitted an unknown zone: {event.zone}")
            target = state.zones[event.zone]
        else:
            target = None

        if event.field.startswith("extras/"):
            key = event.field.removeprefix("extras/")
            extras = state.extras if target is None else target.extras
            if key not in extras or extras[key] != event.value:
                raise ValueError(f"driver emitted an unapplied state event: {event.field}")
        elif target is not None and not hasattr(target, event.field):
            raise ValueError(f"driver emitted an unknown state field: {event.field}")
        elif target is not None and getattr(target, event.field) != event.value:
            raise ValueError(f"driver emitted an unapplied state event: {event.field}")

        with self._lock:
            listeners = tuple(self._listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                logger.exception("state event listener failed field=%s", event.field)
