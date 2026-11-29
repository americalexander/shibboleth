"""Reusable base class for receiver drivers."""

from __future__ import annotations

import threading
import logging

from ..contracts import ReceiverDriver, ReceiverEvent
from ..models import ReceiverCapabilities, ReceiverState, SourceState, ZoneState

logger = logging.getLogger(__name__)


class BaseReceiverDriver(ReceiverDriver):
    """Common state/event plumbing.

    Protocol-specific drivers only need to translate native messages into
    normalized fields and invoke `_emit`.
    
    State invalidation: When a connection is lost, drivers should call
    `_invalidate_state()` to mark all zone/source values as "last known"
    rather than confirmed. This prevents downstream consumers from treating
    stale cached values as current device state.
    """

    def __init__(self, capabilities: ReceiverCapabilities, event_sink) -> None:
        self._capabilities = capabilities
        self._state = ReceiverState(
            connected=False,
            ready=False,
            zones={zone: ZoneState() for zone in capabilities.zones},
            sources={source: SourceState() for source in capabilities.sources}
        )
        self._event_sink = event_sink
        self._lock = threading.RLock()

    @property
    def capabilities(self) -> ReceiverCapabilities:
        return self._capabilities

    @property
    def state(self) -> ReceiverState:
        with self._lock:
            # State objects are mutable; a real application may prefer a
            # deep-copy snapshot. For now this is a documented read model.
            return self._state

    def _set_connected(self, value: bool, ready: bool | None = None) -> None:
        """Update connection/readiness status.
        
        When transitioning from connected=True to connected=False, drivers
        should typically call _invalidate_state() to mark state as uncertain.
        """
        with self._lock:
            previous = (self._state.connected, self._state.ready)
            self._state.connected = value
            self._state.ready = value if ready is None else ready
            current = (self._state.connected, self._state.ready)
        if previous != current:
            logger.info("receiver model=%s connected=%s ready=%s", self.capabilities.model, *current)

    def _invalidate_state(self) -> None:
        """Mark all zone/source state as "last known" rather than confirmed.
        
        This should be called when the connection drops or the device goes
        offline. The state values are retained (allowing UI to show "last
        known values"), but downstream consumers should understand that
        connected=False means values are not current-confirmed.
        """
        with self._lock:
            changed = self._state.connected or self._state.ready
            # State values remain; only connection/ready flags change.
            # The docstrings in ReceiverState, ZoneState, and SourceState
            # explain that when connected=False or ready=False, values are
            # "last known" rather than device-confirmed.
            self._state.connected = False
            self._state.ready = False
        if changed:
            logger.info("receiver model=%s state invalidated; values are last-known", self.capabilities.model)

    def _set_zone_field(self, zone: str, field: str, value) -> None:
        with self._lock:
            setattr(self._state.zones[zone], field, value)
        self._emit(ReceiverEvent(zone=zone, field=field, value=value))

    def _set_zone_extra(self, zone: str, key: str, value) -> None:
        with self._lock:
            self._state.zones[zone].extras[key] = value
        self._emit(ReceiverEvent(zone=zone, field=f"extras/{key}", value=value))

    def _set_source_field(self, source: str, field: str, value) -> None:
        with self._lock:
            setattr(self._state.sources[source], field, value)
        self._emit(ReceiverEvent(zone=None, source=source, field=field, value=value))

    def _set_source_extra(self, source: str, key: str, value) -> None:
        with self._lock:
            self._state.sources[source].extras[key] = value
        self._emit(ReceiverEvent(
            zone=None, source=source, field=f"extras/{key}", value=value
        ))

    def _emit(self, event: ReceiverEvent) -> None:
        logger.debug("observed state zone=%s source=%s field=%s", event.zone, event.source, event.field)
        if self._event_sink is not None:
            self._event_sink(event)
