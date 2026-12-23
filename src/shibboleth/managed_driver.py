"""Managed driver with automatic lifecycle recovery.

Wraps a receiver driver with connection state machine and automatic recovery,
providing resilience to transient failures.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

from .contracts import SerialTransport
from .lifecycle import (
    BackoffConfig,
    ConnectionLifecycle,
    ConnectionState,
    HealthCheckConfig,
    LifecycleContext,
)

if TYPE_CHECKING:
    from .contracts import ReceiverDriver

logger = logging.getLogger(__name__)


class ManagedReceiverDriver:
    """Wraps a ReceiverDriver with automatic connection recovery.

    Manages the full lifecycle:
    1. Opens serial port (retrying on failure)
    2. Initializes driver protocol
    3. Waits for device readiness
    4. Queries initial state
    5. Maintains connection
    6. Auto-recovers on transient failures

    Usage:
        managed = ManagedReceiverDriver(driver, transport, backoff_config)
        managed.start()  # Blocks in recovery/connection loop
        # In another thread, monitor lifecycle:
        lifecycle.add_state_listener(on_state_change)
    """

    def __init__(
        self,
        driver: ReceiverDriver,
        transport: SerialTransport,
        backoff_config: BackoffConfig | None = None,
        health_check_config: HealthCheckConfig | None = None,
    ) -> None:
        self.driver = driver
        self.transport = transport
        self.lifecycle = ConnectionLifecycle(backoff_config=backoff_config)
        self.health_check_config = health_check_config or HealthCheckConfig()
        self._last_health_success: float | None = None
        self._operational_epoch: int | None = None
        self._last_standby_probe: float | None = None
        self._runner_thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the lifecycle runner in a background thread."""
        if self._runner_thread is not None:
            raise RuntimeError("lifecycle already running")
        if self.lifecycle.should_stop():
            raise RuntimeError("a stopped lifecycle runner cannot be restarted")

        runner = threading.Thread(
            target=self._run_lifecycle,
            name="receiver-lifecycle",
            daemon=False,
        )
        self._runner_thread = runner
        try:
            runner.start()
        except Exception:
            self._runner_thread = None
            raise

    @property
    def is_running(self) -> bool:
        """Whether the lifecycle worker is alive."""
        return self._runner_thread is not None and self._runner_thread.is_alive()

    def stop(self) -> None:
        """Stop receiver I/O, unblock lifecycle work, and join the runner."""
        self.lifecycle.request_stop()
        errors: list[Exception] = []
        try:
            self.driver.stop()
        except Exception as error:
            errors.append(error)
            logger.exception("error stopping receiver driver")
        try:
            self.transport.close()
        except Exception as error:
            errors.append(error)
            logger.exception("error closing receiver transport")

        runner = self._runner_thread
        if runner is not None and runner is not threading.current_thread():
            runner.join(timeout=5.0)
            if runner.is_alive():
                logger.warning("receiver lifecycle thread is still active; retrying shutdown")
                try:
                    self.driver.stop()
                except Exception as error:
                    errors.append(error)
                    logger.exception("error retrying receiver driver shutdown")
                try:
                    self.transport.close()
                except Exception as error:
                    errors.append(error)
                    logger.exception("error retrying receiver transport close")
                runner.join(timeout=5.0)
            if runner.is_alive():
                raise TimeoutError("receiver lifecycle thread did not stop within 10 seconds")
            self._runner_thread = None
        if errors:
            raise RuntimeError("receiver shutdown completed with errors") from errors[0]

    def _run_lifecycle(self) -> None:
        """Main lifecycle loop (runs in background thread)."""
        try:
            self.lifecycle.transition_to(ConnectionState.DISCONNECTED)

            while not self.lifecycle.should_stop():
                try:
                    state = self.lifecycle.state

                    if state == ConnectionState.DISCONNECTED:
                        self._handle_disconnected()
                    elif state == ConnectionState.OPENING_SERIAL:
                        self._handle_opening_serial()
                    elif state == ConnectionState.PROTOCOL_INIT:
                        self._handle_protocol_init()
                    elif state == ConnectionState.WAITING_READY:
                        self._handle_waiting_ready()
                    elif state == ConnectionState.QUERY_STATE:
                        self._handle_query_state()
                    elif state == ConnectionState.OPERATIONAL:
                        self._handle_operational()
                    elif state == ConnectionState.STANDBY:
                        self._handle_standby()
                    elif state == ConnectionState.BACKOFF:
                        self._handle_backoff()
                    elif state == ConnectionState.RECONNECT:
                        self._handle_reconnect()
                    else:
                        logger.warning("unhandled state: %s", state)
                        time.sleep(0.1)
                except Exception as error:
                    logger.exception("lifecycle operation failed; scheduling recovery")
                    if self.lifecycle.should_stop():
                        break
                    self._last_health_success = None
                    try:
                        self.driver.invalidate_state()
                    except Exception:
                        logger.exception("failed to invalidate receiver after lifecycle error")
                    self.lifecycle.transition_to(ConnectionState.BACKOFF, error=error)

        except Exception:
            logger.critical("fatal error in lifecycle loop", exc_info=True)
        finally:
            logger.info("lifecycle loop exiting")
            try:
                self.driver.stop()
            except Exception:
                logger.exception("error stopping driver during shutdown")
            try:
                self.transport.close()
            except Exception:
                logger.exception("error closing transport during shutdown")
            self.lifecycle.transition_to(ConnectionState.DISCONNECTED)

    def _handle_disconnected(self) -> None:
        """DISCONNECTED: Request opening serial port."""
        logger.info("starting connection sequence")
        self.lifecycle.transition_to(ConnectionState.OPENING_SERIAL)

    def _handle_opening_serial(self) -> None:
        """OPENING_SERIAL: Attempt to open the serial port."""
        if self.lifecycle.should_stop():
            return
        with LifecycleContext(self.lifecycle, "open_serial") as ctx:
            if self.transport.is_open:
                logger.debug("serial port already open")
            else:
                self.transport.open()
                if not self.transport.is_open:
                    raise RuntimeError("transport.open() succeeded but port not open")
                logger.info("serial port opened")
            if self.lifecycle.should_stop():
                ctx.success()
                return
            ctx.success()
        
        if self.lifecycle.state == ConnectionState.OPENING_SERIAL:
            # Context succeeded, move to protocol init
            self.lifecycle.transition_to(ConnectionState.PROTOCOL_INIT)

    def _handle_protocol_init(self) -> None:
        """PROTOCOL_INIT: Start the driver protocol."""
        if self.lifecycle.should_stop():
            return
        with LifecycleContext(self.lifecycle, "protocol_init") as ctx:
            self.driver.start()
            if self.lifecycle.should_stop():
                ctx.success()
                return
            logger.debug("driver protocol started")
            ctx.success()
        
        if self.lifecycle.state == ConnectionState.PROTOCOL_INIT:
            # Context succeeded, move to waiting for ready
            self.lifecycle.transition_to(ConnectionState.WAITING_READY)

    def _handle_waiting_ready(self) -> None:
        """WAITING_READY: Wait for device to signal readiness.

        This may be instantaneous (some devices are ready immediately)
        or may require waiting for specific protocol messages (e.g., SSP
        PutModuleReady status=0).
        """
        # Protocol readiness allows a refresh; state.ready stays false until
        # that refresh completes for the current initialization epoch.
        timeout = 45.0  # Match SR-H1000 READY_TIMEOUT
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            if self.lifecycle.should_stop():
                return

            state = self.driver.state
            if state.connected and self.driver.initialization_complete:
                logger.info("device is ready")
                self.lifecycle.transition_to(ConnectionState.QUERY_STATE)
                return

            time.sleep(0.1)

        # Timeout
        error = TimeoutError(f"device did not report ready within {timeout}s")
        logger.debug("readiness wait failed: %s", error)
        self.lifecycle.transition_to(ConnectionState.BACKOFF, error=error)

    def _handle_query_state(self) -> None:
        """QUERY_STATE: Query initial device state."""
        if self.lifecycle.should_stop():
            return
        epoch = self.driver.initialization_epoch
        with LifecycleContext(self.lifecycle, "query_state") as ctx:
            state = self.driver.state
            if not state.connected or not self.driver.initialization_complete:
                raise RuntimeError("receiver protocol is not initialized for state refresh")
            self.driver.query_all()
            state = self.driver.state
            if not state.connected or not self.driver.initialization_complete:
                raise RuntimeError("receiver became uninitialized during state refresh")
            if self.driver.standby:
                self._last_health_success = None
                self._last_standby_probe = time.monotonic()
                self.lifecycle.transition_to(ConnectionState.STANDBY)
                ctx.success()
                return
            if self.driver.initialization_epoch != epoch:
                raise RuntimeError("receiver initialization changed during state refresh")
            self.driver.complete_initialization(epoch)
            state = self.driver.state
            if not state.connected or not state.ready:
                raise RuntimeError("receiver state refresh did not complete")
            logger.info("initial device state queried")
            ctx.success()
        
        if self.lifecycle.state == ConnectionState.QUERY_STATE:
            # Context succeeded, device is operational
            self._operational_epoch = epoch
            self._last_health_success = time.monotonic()
            self.lifecycle.transition_to(ConnectionState.OPERATIONAL)

    def _handle_operational(self) -> None:
        """OPERATIONAL: Device is connected and healthy.

        Monitor for connection failures. This is typically where the driver's
        reader threads are actively monitoring the protocol. If a protocol
        error or serial I/O failure occurs, the driver will call stop() or
        _invalidate_state().
        """
        if self.lifecycle.should_stop():
            return

        state = self.driver.state
        epoch = self.driver.initialization_epoch
        if state.connected and self.driver.standby:
            self._last_health_success = None
            self._last_standby_probe = time.monotonic()
            self.lifecycle.transition_to(ConnectionState.STANDBY)
            return
        if self._operational_epoch is not None and epoch != self._operational_epoch:
            self._operational_epoch = epoch
            self._last_health_success = None
            if not state.connected:
                self._fail_health_check(RuntimeError(
                    "receiver disconnected during protocol reinitialization"
                ))
            elif self.driver.initialization_complete:
                self.lifecycle.transition_to(ConnectionState.QUERY_STATE)
            else:
                self.lifecycle.transition_to(ConnectionState.WAITING_READY)
            return

        if not state.connected or not state.ready:
            self._fail_health_check(RuntimeError("driver lost connection"))
            return

        now = time.monotonic()
        if self._last_health_success is None:
            self._last_health_success = now
        inactivity = now - self._last_health_success
        if inactivity >= self.health_check_config.inactivity_timeout:
            self._fail_health_check(TimeoutError(
                f"receiver status expired after {inactivity:.1f}s without a response"
            ))
            return

        if inactivity >= self.health_check_config.interval:
            try:
                self.driver.health_check(self.health_check_config.timeout)
            except Exception as error:
                logger.warning("receiver health check failed: %s", error)
                self._fail_health_check(error)
                return

            state = self.driver.state
            if state.connected and self.driver.standby:
                self._last_health_success = None
                self._last_standby_probe = time.monotonic()
                self.lifecycle.transition_to(ConnectionState.STANDBY)
                return
            if self.driver.initialization_epoch != epoch:
                return
            if not state.connected or not state.ready:
                self._fail_health_check(RuntimeError(
                    "receiver did not remain ready after health check"
                ))
                return
            self._last_health_success = time.monotonic()
            logger.debug("receiver health check succeeded")
            return

        remaining = min(
            self.health_check_config.interval - inactivity,
            self.health_check_config.inactivity_timeout - inactivity,
            0.1,
        )
        time.sleep(max(remaining, 0.0))

    def _handle_standby(self) -> None:
        """Keep wake controls usable without claiming silent hardware is healthy."""
        if self.lifecycle.should_stop():
            return
        if not self.driver.state.connected or not self.transport.is_open:
            self._fail_health_check(RuntimeError("serial connection lost in standby"))
            return
        if not self.driver.standby:
            self.lifecycle.transition_to(ConnectionState.QUERY_STATE)
            return
        now = time.monotonic()
        if (
            self._last_standby_probe is None
            or now - self._last_standby_probe >= self.health_check_config.interval
        ):
            try:
                self.driver.health_check(self.health_check_config.timeout)
            except Exception as error:
                self._fail_health_check(error)
                return
            self._last_standby_probe = time.monotonic()
            return
        time.sleep(0.1)

    def _fail_health_check(self, error: Exception) -> None:
        self._last_health_success = None
        try:
            self.driver.invalidate_state()
        except Exception:
            logger.exception("failed to invalidate receiver state after health check failure")
        self.lifecycle.transition_to(ConnectionState.BACKOFF, error=error)

    def _handle_backoff(self) -> None:
        """BACKOFF: Wait before attempting reconnection."""
        delay = self.lifecycle.get_backoff_delay()
        attempt = self.lifecycle.attempt
        logger.debug("backing off before reconnection attempt=%d delay=%.3fs", attempt, delay)

        # Sleep in small increments so we can respond to stop() quickly
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if self.lifecycle.should_stop():
                return
            time.sleep(min(0.1, deadline - time.monotonic()))

        self.lifecycle.transition_to(ConnectionState.RECONNECT)

    def _handle_reconnect(self) -> None:
        """RECONNECT: Close old connection and attempt a new one."""
        try:
            self.driver.stop()
        except Exception:
            logger.exception("error stopping driver during reconnect")

        try:
            self.transport.close()
        except Exception:
            logger.exception("error closing transport during reconnect")

        # Clear state invalidation so we don't retain stale values
        logger.debug("attempting reconnection")
        self.lifecycle.transition_to(ConnectionState.OPENING_SERIAL)
