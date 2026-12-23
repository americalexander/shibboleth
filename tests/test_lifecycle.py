"""Integration tests for connection lifecycle and recovery."""

from __future__ import annotations

import threading
import time
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from shibboleth.lifecycle import (
    BackoffConfig,
    ConnectionLifecycle,
    ConnectionState,
    HealthCheckConfig,
)
from shibboleth.managed_driver import ManagedReceiverDriver


def test_backoff_config_exponential_sequence():
    """Verify exponential backoff sequence."""
    config = BackoffConfig(initial_delay=1.0, multiplier=2.0, max_delay=60.0)
    
    assert config.next_delay(0) == 1.0
    assert config.next_delay(1) == 2.0
    assert config.next_delay(2) == 4.0
    assert config.next_delay(3) == 8.0
    assert config.next_delay(4) == 16.0
    assert config.next_delay(5) == 32.0  # 1 * 2^5 = 32
    assert config.next_delay(6) == 60.0  # 1 * 2^6 = 64, capped to 60
    assert config.next_delay(7) == 60.0  # Caps at max


def test_backoff_config_with_custom_max():
    """Verify custom max delay is respected."""
    config = BackoffConfig(initial_delay=1.0, multiplier=2.0, max_delay=10.0)
    
    assert config.next_delay(3) == 8.0
    assert config.next_delay(4) == 10.0  # Capped to 10
    assert config.next_delay(5) == 10.0


def test_connection_lifecycle_state_transitions():
    """Test basic state transitions."""
    lifecycle = ConnectionLifecycle()
    
    assert lifecycle.state == ConnectionState.DISCONNECTED
    
    lifecycle.transition_to(ConnectionState.OPENING_SERIAL)
    assert lifecycle.state == ConnectionState.OPENING_SERIAL
    
    lifecycle.transition_to(ConnectionState.PROTOCOL_INIT)
    assert lifecycle.state == ConnectionState.PROTOCOL_INIT


def test_connection_lifecycle_backoff_increments_attempt():
    """Verify attempt counter increments on backoff transition."""
    lifecycle = ConnectionLifecycle()
    
    assert lifecycle.attempt == 0
    
    lifecycle.transition_to(ConnectionState.BACKOFF)
    assert lifecycle.attempt == 1
    
    lifecycle.transition_to(ConnectionState.RECONNECT)
    lifecycle.transition_to(ConnectionState.BACKOFF)
    assert lifecycle.attempt == 2


def test_connection_lifecycle_operational_resets_attempt():
    """Verify OPERATIONAL state resets attempt counter."""
    lifecycle = ConnectionLifecycle()
    
    lifecycle.transition_to(ConnectionState.BACKOFF)
    assert lifecycle.attempt == 1
    
    lifecycle.transition_to(ConnectionState.OPERATIONAL)
    assert lifecycle.attempt == 0


def test_connection_lifecycle_state_listeners():
    """Test state change listener notifications."""
    lifecycle = ConnectionLifecycle()
    states_seen = []
    
    lifecycle.add_state_listener(lambda state: states_seen.append(state))
    
    lifecycle.transition_to(ConnectionState.OPENING_SERIAL)
    lifecycle.transition_to(ConnectionState.PROTOCOL_INIT)
    
    assert states_seen == [ConnectionState.OPENING_SERIAL, ConnectionState.PROTOCOL_INIT]


def test_connection_lifecycle_error_tracking():
    """Test that errors are tracked."""
    lifecycle = ConnectionLifecycle()
    
    assert lifecycle.last_error is None
    
    error = RuntimeError("test error")
    lifecycle.transition_to(ConnectionState.BACKOFF, error=error)
    
    assert lifecycle.last_error is error


def test_recovery_logging_summarizes_failures_without_duplicate_errors(caplog):
    from shibboleth.lifecycle import LifecycleContext

    lifecycle = ConnectionLifecycle()
    with caplog.at_level(logging.DEBUG):
        for _ in range(5):
            lifecycle.transition_to(ConnectionState.OPENING_SERIAL)
            with LifecycleContext(lifecycle, "open_serial"):
                raise OSError("unavailable")
        lifecycle.transition_to(ConnectionState.OPERATIONAL)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3
    assert "recovered_after_attempts=5" in caplog.text


def test_connection_lifecycle_stop_signal():
    """Test stop request signal."""
    lifecycle = ConnectionLifecycle()
    
    assert not lifecycle.should_stop()
    
    lifecycle.request_stop()
    assert lifecycle.should_stop()


def test_managed_driver_basic_initialization():
    """Test ManagedReceiverDriver initialization."""
    mock_driver = MagicMock()
    mock_transport = MagicMock()
    
    managed = ManagedReceiverDriver(mock_driver, mock_transport)
    
    assert managed.driver is mock_driver
    assert managed.transport is mock_transport
    assert managed.lifecycle.state == ConnectionState.DISCONNECTED


def test_managed_driver_lifecycle_integration():
    """Test that ManagedReceiverDriver integrates lifecycle correctly."""
    mock_driver = MagicMock()
    mock_transport = MagicMock()
    mock_driver.state.connected = False
    mock_driver.state.ready = False
    
    # Track state transitions
    states = []
    
    def track_state(state):
        states.append(state)
        # Stop after reaching WAITING_READY to avoid timeout waiting for device
        if state == ConnectionState.WAITING_READY:
            managed.lifecycle.request_stop()
    
    managed = ManagedReceiverDriver(mock_driver, mock_transport)
    managed.lifecycle.add_state_listener(track_state)
    
    # Run lifecycle in a thread with timeout
    thread = threading.Thread(target=managed._run_lifecycle, daemon=True)
    thread.start()
    thread.join(timeout=5.0)
    
    # Verify we transitioned through expected states
    # At minimum, should go from DISCONNECTED through protocol initialization
    assert ConnectionState.DISCONNECTED in states
    assert ConnectionState.OPENING_SERIAL in states
    assert ConnectionState.PROTOCOL_INIT in states
    assert ConnectionState.WAITING_READY in states


def test_shutdown_unblocks_and_joins_a_blocked_lifecycle_worker():
    started = threading.Event()
    release = threading.Event()
    driver = MagicMock()

    def block_start():
        started.set()
        assert release.wait(2)

    driver.start.side_effect = block_start
    driver.stop.side_effect = release.set
    transport = MagicMock()
    managed = ManagedReceiverDriver(driver, transport)

    managed.start()
    assert started.wait(1)
    managed.stop()

    assert not managed.is_running
    assert driver.stop.call_count >= 1
    transport.close.assert_called()
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        managed.start()


def test_lifecycle_worker_supervises_unexpected_operation_errors():
    driver = MagicMock()
    transport = MagicMock()
    managed = ManagedReceiverDriver(
        driver, transport, BackoffConfig(initial_delay=0.01, max_delay=0.01)
    )
    transitions = []
    managed.lifecycle.add_state_listener(transitions.append)
    calls = 0

    def fail_once():
        nonlocal calls
        calls += 1
        raise RuntimeError("unexpected lifecycle error")

    def stop_after_backoff():
        managed.lifecycle.request_stop()

    managed._handle_disconnected = fail_once
    managed._handle_backoff = stop_after_backoff
    managed.start()
    runner = managed._runner_thread
    assert runner is not None
    runner.join(timeout=2)

    assert not runner.is_alive()
    assert calls == 1
    assert ConnectionState.BACKOFF in transitions
    driver.invalidate_state.assert_called_once_with()
    managed.stop()


def test_receiver_silence_recovers_while_serial_transport_stays_available():
    failed_probe = threading.Event()
    successful_probe = threading.Event()

    class OpenTransport:
        def __init__(self):
            self.opened = False

        @property
        def is_open(self):
            return self.opened

        def open(self):
            self.opened = True

        def close(self):
            self.opened = False

    class IntermittentReceiver:
        standby = False

        def __init__(self, transport):
            self.transport = transport
            self.state = SimpleNamespace(connected=False, ready=False)
            self.initialization_epoch = 0
            self.starts = 0
            self.probes = 0

        def start(self):
            self.starts += 1
            self.state.connected = True
            self.state.ready = True

        @property
        def initialization_complete(self):
            return self.state.connected

        def stop(self):
            self.invalidate_state()

        def query_all(self):
            pass

        def complete_initialization(self, epoch):
            assert epoch == self.initialization_epoch
            self.state.ready = True

        def health_check(self, timeout):
            assert timeout == 0.01
            assert self.transport.is_open
            self.probes += 1
            if self.probes == 1:
                failed_probe.set()
                raise TimeoutError("receiver did not answer; serial port remains open")
            successful_probe.set()

        def invalidate_state(self):
            self.state.connected = False
            self.state.ready = False

    transport = OpenTransport()
    driver = IntermittentReceiver(transport)
    managed = ManagedReceiverDriver(
        driver,
        transport,
        BackoffConfig(initial_delay=0.01, max_delay=0.01),
        HealthCheckConfig(interval=0.01, timeout=0.01, inactivity_timeout=0.05),
    )
    managed.start()
    try:
        assert failed_probe.wait(2)
        assert successful_probe.wait(2)
        assert driver.starts >= 2
        assert driver.probes >= 2
        assert managed.lifecycle.state == ConnectionState.OPERATIONAL
        assert driver.state.connected and driver.state.ready
    finally:
        managed.stop()


def test_inactivity_deadline_invalidates_last_known_state():
    driver = MagicMock()
    driver.standby = False
    driver.state = SimpleNamespace(connected=True, ready=True)
    managed = ManagedReceiverDriver(
        driver,
        MagicMock(),
        health_check_config=HealthCheckConfig(
            interval=1, timeout=0.1, inactivity_timeout=2,
        ),
    )
    managed.lifecycle.transition_to(ConnectionState.OPERATIONAL)
    managed._last_health_success = time.monotonic() - 3

    managed._handle_operational()

    assert managed.lifecycle.state == ConnectionState.BACKOFF
    driver.invalidate_state.assert_called_once_with()
    driver.health_check.assert_not_called()


def test_onkyo_standby_survives_inactivity_then_refreshes_after_source_wake():
    from shibboleth.protocol.iscp import ISCPMessage
    from shibboleth.receiver.tx_sr706 import TXSR706Driver

    driver = TXSR706Driver(MagicMock())
    driver.protocol = MagicMock()
    driver._set_connected(True)
    driver.apply_message(ISCPMessage("PWR", "00"))
    driver.apply_message(ISCPMessage("ZPW", "00"))
    managed = ManagedReceiverDriver(driver, MagicMock())
    managed.lifecycle.transition_to(ConnectionState.OPERATIONAL)
    managed._last_health_success = time.monotonic() - 1000

    managed._handle_operational()

    assert managed.lifecycle.state == ConnectionState.STANDBY
    assert managed._last_health_success is None
    driver.protocol.transact.assert_not_called()
    driver.apply_message(ISCPMessage("SLI", "23"))
    managed._handle_standby()
    assert managed.lifecycle.state == ConnectionState.QUERY_STATE
    driver.protocol.transact.side_effect = lambda command, parameter: ISCPMessage(
        command, {"PWR": "01", "ZPW": "00", "SLI": "23"}.get(command, "N/A"),
    )
    managed._handle_query_state()
    assert managed.lifecycle.state == ConnectionState.OPERATIONAL
    assert driver.state.ready


def test_onkyo_startup_in_standby_does_not_complete_initialization():
    from shibboleth.protocol.base import ProtocolTimeout
    from shibboleth.receiver.tx_sr706 import TXSR706Driver

    driver = TXSR706Driver(MagicMock())
    driver.protocol = MagicMock()
    driver.start()
    driver.protocol.transact.side_effect = ProtocolTimeout("sleeping")
    managed = ManagedReceiverDriver(driver, MagicMock())
    managed.lifecycle.transition_to(ConnectionState.QUERY_STATE)

    managed._handle_query_state()

    assert managed.lifecycle.state == ConnectionState.STANDBY
    assert not driver.state.ready
    managed._last_standby_probe = time.monotonic() - 1000
    managed._handle_standby()
    assert managed.lifecycle.state == ConnectionState.STANDBY
    assert managed._last_health_success is None
    assert not driver.state.ready
    managed.transport.is_open = False
    managed._handle_standby()
    assert managed.lifecycle.state == ConnectionState.BACKOFF
    assert not driver.state.connected


def test_health_response_turning_off_last_zone_enters_standby_not_backoff():
    from shibboleth.protocol.iscp import ISCPMessage
    from shibboleth.receiver.tx_sr706 import TXSR706Driver

    driver = TXSR706Driver(MagicMock())
    driver.apply_message(ISCPMessage("PWR", "01"))
    driver.apply_message(ISCPMessage("ZPW", "00"))
    driver._set_connected(True)
    driver.protocol = MagicMock()
    driver.protocol.transact.return_value = ISCPMessage("PWR", "00")
    managed = ManagedReceiverDriver(driver, MagicMock())
    managed.lifecycle.transition_to(ConnectionState.OPERATIONAL)
    managed._last_health_success = time.monotonic() - 31

    managed._handle_operational()

    assert managed.lifecycle.state == ConnectionState.STANDBY
    assert driver.state.connected and not driver.state.ready
    assert managed._last_health_success is None


@pytest.mark.parametrize("ready_on_epoch_change", [False, True])
def test_initialization_epoch_refreshes_state_after_reset_or_wake(ready_on_epoch_change):
    class EpochReceiver:
        standby = False

        def __init__(self):
            self.initialization_epoch = 4
            self.state = SimpleNamespace(connected=True, ready=True)
            self.initialization_complete = True
            self.queries = []

        def query_all(self):
            assert not self.state.ready
            self.queries.append(self.initialization_epoch)

        def complete_initialization(self, epoch):
            assert epoch == self.initialization_epoch
            self.state.ready = True

        def health_check(self, timeout):
            raise AssertionError("health check should not run during epoch refresh")

        def invalidate_state(self):
            self.state.connected = False
            self.state.ready = False

        def stop(self):
            pass

    driver = EpochReceiver()
    managed = ManagedReceiverDriver(
        driver,
        MagicMock(),
        health_check_config=HealthCheckConfig(
            interval=10, timeout=1, inactivity_timeout=20,
        ),
    )
    managed.lifecycle.transition_to(ConnectionState.OPERATIONAL)
    managed._operational_epoch = driver.initialization_epoch
    managed._last_health_success = time.monotonic()
    driver.initialization_epoch += 1
    driver.state.ready = False
    driver.initialization_complete = ready_on_epoch_change

    managed._handle_operational()
    if not ready_on_epoch_change:
        assert managed.lifecycle.state == ConnectionState.WAITING_READY
        driver.initialization_complete = True
        managed._handle_waiting_ready()

    assert managed.lifecycle.state == ConnectionState.QUERY_STATE
    managed._handle_query_state()
    assert driver.queries == [5]
    assert driver.state.ready
    assert managed.lifecycle.state == ConnectionState.OPERATIONAL
    assert managed._operational_epoch == 5


def test_lifecycle_context_success():
    """Test LifecycleContext marks success correctly."""
    from shibboleth.lifecycle import LifecycleContext
    
    lifecycle = ConnectionLifecycle()
    
    with LifecycleContext(lifecycle, "test_op") as ctx:
        ctx.success()
    
    assert lifecycle.state == ConnectionState.DISCONNECTED  # No state change without transition


def test_lifecycle_context_error_handling():
    """Test LifecycleContext handles errors and transitions to BACKOFF."""
    from shibboleth.lifecycle import LifecycleContext
    
    lifecycle = ConnectionLifecycle()
    
    with LifecycleContext(lifecycle, "test_op"):
        raise RuntimeError("test error")
    
    # Exception should be suppressed and state should be BACKOFF
    assert lifecycle.state == ConnectionState.BACKOFF


def test_lifecycle_context_missing_success_transitions_to_backoff():
    """Test LifecycleContext transitions to BACKOFF if success not called."""
    from shibboleth.lifecycle import LifecycleContext
    
    lifecycle = ConnectionLifecycle()
    
    with LifecycleContext(lifecycle, "test_op"):
        pass  # Don't call ctx.success()
    
    assert lifecycle.state == ConnectionState.BACKOFF
