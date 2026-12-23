"""Onkyo TX-SR706 receiver driver.

The command tables are derived from the supplied Onkyo workbook.

The workbook identifies the TX-SR706/TX-SA706 column on Main and Zone 2.
The driver intentionally exposes the semantic controls first and keeps the
native ISCP strings here.

Support is parameter-specific: commands for newer receivers are not exposed.
XM commands require an XM-equipped model. Action-only operations report
transmission acceptance; state is populated exclusively from device status.

The workbook documents hexadecimal volume parameters. The driver therefore
uses a normalized 0..100 percentage-like level for volume and converts it to
the receiver's documented 00..64 hexadecimal representation.
"""

from __future__ import annotations

import logging
import re

from ..contracts import SerialTransport
from ..models import (
    CommandResult,
    MuteState,
    PowerState,
    ReceiverCapabilities,
    ZoneCapabilities,
)
from ..protocol.iscp import ISCPMessage, ISCPProtocol
from ..protocol.base import ProtocolMessageError, ProtocolTimeout
from .base import BaseReceiverDriver


logger = logging.getLogger(__name__)

_ZONE_COMMANDS = {
    "main": {
        "power": "PWR", "mute": "AMT", "volume": "MVL", "source": "SLI",
        "tuner_frequency": "TUN", "preset": "PRS", "listening_mode": "LMD",
    },
    "zone2": {
        "power": "ZPW", "mute": "ZMT", "volume": "ZVL", "source": "SLZ",
        "tuner_frequency": "TUZ", "preset": "PRZ",
    },
}
_EXTRA_COMMANDS = {
    "SLP": "sleep_minutes", "SWL": "subwoofer_level", "CTL": "center_level",
    "DIF": "display_mode", "DIM": "dimmer", "SLA": "audio_selector",
    "RES": "resolution", "XCN": "xm_channel_name", "XAT": "xm_artist",
    "XTI": "xm_title", "XCH": "xm_channel", "XCT": "xm_category",
}
_MAIN_INPUTS = frozenset({
    "00", "01", "02", "03", "10", "20", "22", "23", "24", "25",
    "26", "30", "31", "32",
})
_ZONE2_INPUTS = (_MAIN_INPUTS - {"30"}) | {"7F", "80"}
_LISTENING_MODES = frozenset({
    "00", "01", "02", "04", "07", "08", "09", "0A", "0B", "0C",
    "0D", "0F", "11", "13", "40", "41", "42", "43", "44", "45",
    "50", "51", "52", "80", "81", "82", "83", "84", "85", "86",
    "89", "8A", "8B", "8C",
})
_DISPLAY_MODES = {"default": "00", "audio_format": "02"}
_DIMMER_LEVELS = {"bright": "00", "dim": "01", "dark": "02", "bright_led_off": "08"}
_AUDIO_SELECTORS = {"auto": "00", "analog": "02"}
_RESOLUTIONS = {
    "through": "00", "auto": "01", "480p": "02", "720p": "03",
    "1080i": "04", "1080p": "05",
}

TX_SR706_CAPABILITIES = ReceiverCapabilities(
    model="TX-SR706",
    protocol="ISCP/RS-232C",
    zones={
        "main": ZoneCapabilities(
            power=True, mute=True, volume=True, source=True, tuner=True,
            preset=True, listening_mode=True, video=True, metadata=True,
            extras=frozenset(_EXTRA_COMMANDS.values()) | {
                "speaker_calibration", "setup_operation", "memory_lock", "preset_memory",
                "late_night", "re_eq",
            },
        ),
        "zone2": ZoneCapabilities(
            power=True, mute=True, volume=True, source=True, tuner=True,
            preset=True
        ),
    },
)


class TXSR706Driver(BaseReceiverDriver):
    """Semantic TX-SR706 driver."""

    def __init__(
        self, transport: SerialTransport, event_sink=None, *,
        response_timeout: float = ISCPProtocol.RESPONSE_TIMEOUT,
    ) -> None:
        super().__init__(TX_SR706_CAPABILITIES, event_sink)
        self._standby = False
        self._wake_refresh_pending = False
        self.protocol = ISCPProtocol(
            transport, event_sink=self._handle_protocol_message, error_sink=self._link_failed,
            response_timeout=response_timeout,
        )

    def _link_failed(self, error: BaseException) -> None:
        logger.debug("ISCP connection invalidated: %s", error)
        self._invalidate_state()

    @property
    def standby(self) -> bool:
        with self._lock:
            return self._standby

    def _enter_standby(self) -> None:
        with self._lock:
            self._standby = True
        self._set_connected(True, False)
        logger.info("TX-SR706 awaiting wake; cached values are last-known, not fresh")

    def start(self) -> None:
        with self._lock:
            self._standby = False
            self._wake_refresh_pending = False
        self.protocol.start()
        self._set_connected(True, False)

    def complete_initialization(self, epoch: int) -> None:
        with self._lock:
            super().complete_initialization(epoch)
            self._wake_refresh_pending = False

    def stop(self) -> None:
        try:
            self.protocol.stop()
        finally:
            self._invalidate_state()

    def _command(
        self, command: str, parameter: str, *, echo: bool = True
    ) -> CommandResult:
        message = self.protocol.transact(
            command, parameter, expected_parameter=parameter if echo else None
        )
        if message.parameter == "N/A":
            logger.warning("TX-SR706 command %s is not available", command)
            return CommandResult(accepted=True, message=f"{command}: not available")
        changed = self.apply_message(message)
        logger.info("TX-SR706 command=%s accepted=True confirmed=True state_changed=%s", command, changed)
        return CommandResult(
            accepted=True,
            message=f"{command}{parameter}",
            confirmed=True,
            state_changed=changed,
        )

    def _command_with_query(
        self, command: str, parameter: str, *, expected: str | None = None
    ) -> CommandResult:
        """Send a command the receiver does not acknowledge, then read it back.

        The TX-SR706 sends no status reply to TUN/PRS (or TUZ/PRZ) commands, but
        it does answer their QSTN. The query is therefore the confirmation.
        """
        self.protocol.send(command, parameter)
        try:
            message = self.protocol.transact(command, "QSTN")
        except ProtocolTimeout:
            logger.warning("TX-SR706 command=%s sent but readback timed out", command)
            return CommandResult(accepted=True, message=f"{command}{parameter}: not confirmed")
        changed = self.apply_message(message)
        confirmed = expected is None or message.parameter.upper() == expected.upper()
        logger.info("TX-SR706 command=%s accepted=True confirmed=%s state_changed=%s",
                    command, confirmed, changed)
        return CommandResult(
            accepted=True, message=f"{command}{parameter}",
            confirmed=confirmed, state_changed=changed,
        )

    def _action(self, command: str, parameter: str) -> CommandResult:
        self.protocol.send(command, parameter)
        logger.info("TX-SR706 action=%s accepted=True confirmed=False", command)
        return CommandResult(accepted=True, message=f"{command}{parameter}")

    @staticmethod
    def _zone_command(zone: str, field: str) -> str:
        if zone not in _ZONE_COMMANDS or field not in _ZONE_COMMANDS[zone]:
            raise ValueError(f"{field} is not supported in zone: {zone}")
        return _ZONE_COMMANDS[zone][field]

    @staticmethod
    def _choice(value: str, choices: dict[str, str]) -> str:
        if value not in choices:
            raise ValueError(f"expected one of: {', '.join(choices)}")
        return choices[value]

    @staticmethod
    def _integer(value: int, minimum: int, maximum: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f"value must be an integer between {minimum} and {maximum}")
        return value

    @classmethod
    def _level_parameter(cls, value: int, minimum: int, maximum: int) -> str:
        cls._integer(value, minimum, maximum)
        return "00" if value == 0 else f"{'+' if value > 0 else '-'}{abs(value):X}"

    def _step(self, command: str, direction: str) -> CommandResult:
        return self._command(
            command, self._choice(direction, {"up": "UP", "down": "DOWN"}), echo=False
        )

    def _handle_protocol_message(self, message: ISCPMessage) -> None:
        self.apply_message(message)

    def set_power(self, zone: str, on: bool) -> CommandResult:
        if zone == "main":
            result = self._command("PWR", "01" if on else "00")
        elif zone == "zone2":
            result = self._command("ZPW", "01" if on else "00")
        else:
            raise ValueError(f"unsupported zone: {zone}")

        return result

    def set_mute(self, zone: str, muted: bool) -> CommandResult:
        command = {"main": "AMT", "zone2": "ZMT"}.get(zone)
        if command is None:
            raise ValueError(f"unsupported zone: {zone}")
        result = self._command(command, "01" if muted else "00")
        return result

    def toggle_mute(self, zone: str) -> CommandResult:
        return self._command(self._zone_command(zone, "mute"), "TG", echo=False)

    @staticmethod
    def _volume_parameter(value: float) -> str:
        if not 0 <= value <= 100:
            raise ValueError("TX-SR706 normalized volume must be 0..100")
        return f"{round(value):02X}"

    @staticmethod
    def _volume_value(parameter: str) -> float:
        return float(int(parameter, 16))

    def set_volume(self, zone: str, value: float) -> CommandResult:
        command = {"main": "MVL", "zone2": "ZVL"}.get(zone)
        if command is None:
            raise ValueError(f"unsupported zone: {zone}")
        parameter = self._volume_parameter(value)
        result = self._command(command, parameter)
        return result

    def step_volume(self, zone: str, direction: str) -> CommandResult:
        return self._step(self._zone_command(zone, "volume"), direction)

    def set_source(self, zone: str, source: str) -> CommandResult:
        command = {"main": "SLI", "zone2": "SLZ"}.get(zone)
        if command is None:
            raise ValueError(f"unsupported zone: {zone}")
        parameter = source.upper()
        if parameter not in (_MAIN_INPUTS if zone == "main" else _ZONE2_INPUTS):
            raise ValueError(f"unsupported TX-SR706 input for {zone}: {source}")
        return self._command(command, parameter)

    def step_source(self, direction: str) -> CommandResult:
        """Cycle the Main input. SLZ stepping is not supported on this model."""
        return self._step("SLI", direction)

    def set_tuner_frequency(self, zone: str, frequency: str) -> CommandResult:
        """Use five decimal digits: FM MHz * 100, AM kHz, or satellite channel."""
        command = self._zone_command(zone, "tuner_frequency")
        if not re.fullmatch(r"[0-9]{5}", frequency):
            raise ValueError("tuner frequency must contain five decimal digits")
        return self._command_with_query(command, frequency, expected=frequency)

    def step_tuner_frequency(self, zone: str, direction: str) -> CommandResult:
        return self._command_with_query(
            self._zone_command(zone, "tuner_frequency"),
            self._choice(direction, {"up": "UP", "down": "DOWN"}),
        )

    def set_preset(self, zone: str, preset: int) -> CommandResult:
        command = self._zone_command(zone, "preset")
        parameter = f"{self._integer(preset, 1, 40):02X}"
        return self._command_with_query(command, parameter, expected=parameter)

    def step_preset(self, zone: str, direction: str) -> CommandResult:
        return self._command_with_query(
            self._zone_command(zone, "preset"),
            self._choice(direction, {"up": "UP", "down": "DOWN"}),
        )

    def store_preset(self, preset: int) -> CommandResult:
        return self._action("PRM", f"{self._integer(preset, 1, 40):02X}")

    def set_listening_mode(self, mode: str) -> CommandResult:
        parameter = mode.upper()
        if parameter not in _LISTENING_MODES:
            raise ValueError(f"unsupported TX-SR706 listening mode: {mode}")
        return self._command("LMD", parameter)

    def step_listening_mode(self, direction: str) -> CommandResult:
        return self._step("LMD", direction)

    def cycle_listening_mode(self, category: str) -> CommandResult:
        return self._command(
            "LMD", self._choice(category, {"movie": "MOVIE", "music": "MUSIC", "game": "GAME"}),
            echo=False,
        )

    def set_sleep(self, minutes: int | None) -> CommandResult:
        parameter = "OFF" if minutes is None else f"{self._integer(minutes, 1, 90):02X}"
        return self._command("SLP", parameter)

    def cycle_sleep(self) -> CommandResult:
        return self._command("SLP", "UP", echo=False)

    def calibrate_speakers(self, action: str) -> CommandResult:
        return self._action("SLC", self._choice(action, {
            "test": "TEST", "select_channel": "CHSEL", "up": "UP", "down": "DOWN",
        }))

    def set_subwoofer_level(self, decibels: int) -> CommandResult:
        return self._command("SWL", self._level_parameter(decibels, -15, 12))

    def step_subwoofer_level(self, direction: str) -> CommandResult:
        return self._step("SWL", direction)

    def set_center_level(self, decibels: int) -> CommandResult:
        return self._command("CTL", self._level_parameter(decibels, -12, 12))

    def step_center_level(self, direction: str) -> CommandResult:
        return self._step("CTL", direction)

    def set_display_mode(self, mode: str) -> CommandResult:
        return self._command("DIF", self._choice(mode, _DISPLAY_MODES))

    def cycle_display_mode(self) -> CommandResult:
        return self._command("DIF", "TG", echo=False)

    def set_dimmer(self, level: str) -> CommandResult:
        return self._command("DIM", self._choice(level, _DIMMER_LEVELS))

    def cycle_dimmer(self) -> CommandResult:
        return self._command("DIM", "DIM", echo=False)

    def setup_operation(self, action: str) -> CommandResult:
        return self._action("OSD", self._choice(action, {
            "menu": "MENU", "up": "UP", "down": "DOWN", "right": "RIGHT",
            "left": "LEFT", "enter": "ENTER", "exit": "EXIT",
            "audio": "AUDIO", "video": "VIDEO",
        }))

    def set_memory_lock(self, locked: bool) -> CommandResult:
        return self._action("MEM", "LOCK" if locked else "UNLK")

    def set_audio_selector(self, selector: str) -> CommandResult:
        return self._command("SLA", self._choice(selector, _AUDIO_SELECTORS))

    def cycle_audio_selector(self) -> CommandResult:
        return self._command("SLA", "UP", echo=False)

    def set_resolution(self, resolution: str) -> CommandResult:
        return self._command("RES", self._choice(resolution, _RESOLUTIONS))

    def cycle_resolution(self) -> CommandResult:
        return self._command("RES", "UP", echo=False)

    def set_late_night(self, level: str) -> CommandResult:
        return self._command("LTN", self._choice(level, {
            "off": "00", "low": "01", "high": "02", "auto": "03",
        }))

    def cycle_late_night(self) -> CommandResult:
        return self._command("LTN", "UP", echo=False)

    def set_re_eq(self, enabled: bool) -> CommandResult:
        return self._command("RAS", "01" if enabled else "00")

    def toggle_re_eq(self) -> CommandResult:
        return self._command("RAS", "UP", echo=False)

    def set_xm_channel(self, channel: int) -> CommandResult:
        return self._command("XCH", f"{self._integer(channel, 0, 255):03d}")

    def step_xm_channel(self, direction: str) -> CommandResult:
        return self._step("XCH", direction)

    def step_xm_category(self, direction: str) -> CommandResult:
        return self._step("XCT", direction)

    def query(
        self, command: str, zone: str, *, timeout: float | None = None
    ) -> ISCPMessage:
        supported = set(_ZONE_COMMANDS.get(zone, {}).values())
        if zone == "main":
            supported.update(_EXTRA_COMMANDS)
            supported.update({"LTN", "RAS"})
        if command not in supported:
            raise ValueError(f"query {command} is not supported in zone: {zone}")
        if timeout is None:
            message = self.protocol.transact(command, "QSTN")
        else:
            message = self.protocol.transact(command, "QSTN", timeout=timeout)
        self.apply_message(message)
        return message

    def health_check(self, timeout: float) -> None:
        """Probe an active zone, or passively check both zones in standby."""
        state = self.state
        if self.standby:
            for zone in state.zones:
                try:
                    message = self.protocol.transact(
                        self._zone_command(zone, "power"), "QSTN",
                        timeout=timeout / 2, total_timeout=timeout / 2,
                    )
                except ProtocolTimeout:
                    logger.debug("TX-SR706 standby power probe silent zone=%s", zone)
                    continue
                self.apply_message(message)
                if not self.standby:
                    break
            return
        zone = next(
            (zone for zone, status in state.zones.items() if status.power == PowerState.ON),
            "main",
        )
        message = self.protocol.transact(
            self._zone_command(zone, "power"), "QSTN",
            timeout=timeout, total_timeout=timeout,
        )
        self.apply_message(message)

    def query_power(
        self, zone: str, *, timeout: float | None = None
    ) -> ISCPMessage:
        return self.query(self._zone_command(zone, "power"), zone, timeout=timeout)

    def query_mute(self, zone: str) -> ISCPMessage:
        return self.query(self._zone_command(zone, "mute"), zone)

    def query_volume(self, zone: str) -> ISCPMessage:
        return self.query(self._zone_command(zone, "volume"), zone)

    def query_source(self, zone: str) -> ISCPMessage:
        return self.query(self._zone_command(zone, "source"), zone)

    def query_tuner_frequency(self, zone: str) -> ISCPMessage:
        return self.query(self._zone_command(zone, "tuner_frequency"), zone)

    def query_preset(self, zone: str) -> ISCPMessage:
        return self.query(self._zone_command(zone, "preset"), zone)

    def query_listening_mode(self) -> ISCPMessage:
        return self.query("LMD", "main")

    def query_sleep(self) -> ISCPMessage:
        return self.query("SLP", "main")

    def query_subwoofer_level(self) -> ISCPMessage:
        return self.query("SWL", "main")

    def query_center_level(self) -> ISCPMessage:
        return self.query("CTL", "main")

    def query_display_mode(self) -> ISCPMessage:
        return self.query("DIF", "main")

    def query_dimmer(self) -> ISCPMessage:
        return self.query("DIM", "main")

    def query_audio_selector(self) -> ISCPMessage:
        return self.query("SLA", "main")

    def query_resolution(self) -> ISCPMessage:
        return self.query("RES", "main")

    def query_late_night(self) -> ISCPMessage:
        return self.query("LTN", "main")

    def query_re_eq(self) -> ISCPMessage:
        return self.query("RAS", "main")

    def query_xm_channel_name(self) -> ISCPMessage:
        return self.query("XCN", "main")

    def query_xm_artist(self) -> ISCPMessage:
        return self.query("XAT", "main")

    def query_xm_title(self) -> ISCPMessage:
        return self.query("XTI", "main")

    def query_xm_channel(self) -> ISCPMessage:
        return self.query("XCH", "main")

    def query_xm_category(self) -> ISCPMessage:
        return self.query("XCT", "main")

    def query_all(self) -> None:
        power_errors: list[ProtocolTimeout] = []
        for zone in _ZONE_COMMANDS:
            try:
                self.query_power(zone)
            except ProtocolTimeout as error:
                power_errors.append(error)
                logger.debug("TX-SR706 refresh power probe silent zone=%s", zone)
        state = self.state
        if all(status.power != PowerState.ON for status in state.zones.values()):
            if power_errors or all(
                status.power == PowerState.OFF for status in state.zones.values()
            ):
                self._enter_standby()
                return
        if power_errors:
            raise power_errors[0]
        for zone, commands in _ZONE_COMMANDS.items():
            if state.zones[zone].power == PowerState.OFF:
                continue
            for field, command in commands.items():
                if field != "power":
                    self.query(command, zone)
        if state.zones["main"].power != PowerState.OFF:
            for command in ("SLP", "SWL", "CTL", "DIF", "DIM", "SLA", "RES", "LTN", "RAS"):
                self.query(command, "main")
        if (
            state.zones["main"].power != PowerState.OFF
            and self.state.zones["main"].source == "31"
        ):
            for command in ("XCN", "XAT", "XTI", "XCH", "XCT"):
                self.query(command, "main")

    def apply_message(self, message: ISCPMessage, zone_hint: str | None = None) -> bool:
        """Translate a native ISCP status message into normalized state."""
        command = message.command
        parameter = message.parameter
        zone = zone_hint or next(
            (name for name, commands in _ZONE_COMMANDS.items() if command in commands.values()),
            "main" if command in _EXTRA_COMMANDS or command in {"PST", "LTN", "RAS"} else None,
        )

        if zone is None or message.unit_type != "1" or message.is_question:
            return False
        if parameter == "N/A":
            logger.warning("TX-SR706 status %s is not available", command)
            return False

        field = next(
            (key for key, code in _ZONE_COMMANDS[zone].items() if code == command),
            "power" if command == "PST" else None,
        )
        try:
            value: str | float | int | bool | PowerState | MuteState
            if field == "power":
                value = {"00": PowerState.OFF, "01": PowerState.ON}[parameter]
            elif field == "mute":
                value = {"00": MuteState.UNMUTED, "01": MuteState.MUTED}[parameter]
            elif field == "volume":
                value = self._volume_value(parameter)
                if not 0 <= value <= 100:
                    raise ValueError("volume outside 0..100")
            elif field == "preset":
                value = int(parameter, 16)
            elif field is not None:
                value = parameter
            elif command == "SLP":
                value = 0 if parameter == "OFF" else int(parameter, 16)
            elif command in {"SWL", "CTL"}:
                if not re.fullmatch(r"00|[+-][0-9A-F]", parameter):
                    raise ValueError("invalid signed hexadecimal level")
                value = int(parameter, 16)
            elif command == "XCH":
                if not re.fullmatch(r"[0-9]{3}", parameter):
                    raise ValueError("invalid XM channel")
                value = self._integer(int(parameter), 0, 255)
            elif command in {"DIF", "DIM", "SLA", "RES"}:
                choices = {
                    "DIF": _DISPLAY_MODES, "DIM": _DIMMER_LEVELS,
                    "SLA": _AUDIO_SELECTORS, "RES": _RESOLUTIONS,
                }[command]
                value = {code: name for name, code in choices.items()}[parameter]
            elif command == "LTN":
                value = {"00": "off", "01": "low", "02": "high", "03": "auto"}[parameter]
            elif command == "RAS":
                value = {"00": False, "01": True}[parameter]
            else:
                value = parameter
        except (ValueError, KeyError) as exc:
            raise ProtocolMessageError(f"invalid {command} status: {parameter!r}") from exc

        waking = self.standby and (
            (field == "power" and value == PowerState.ON)
            or (field == "source" and parameter != "7F")
        )
        if waking or (
            field == "power"
            and value == PowerState.ON
            and self.state.zones[zone].power == PowerState.OFF
            and not self._wake_refresh_pending
        ):
            with self._lock:
                self._standby = False
                self._wake_refresh_pending = True
                self._initialization_epoch += 1
                epoch = self._initialization_epoch
            self._set_connected(True, False)
            logger.info("TX-SR706 initialization epoch=%d started after power-up", epoch)

        if field is not None:
            changed = getattr(self.state.zones[zone], field) != value
            self._set_zone_field(zone, field, value)
            if field == "power" and value == PowerState.OFF and all(
                status.power == PowerState.OFF for status in self.state.zones.values()
            ):
                self._enter_standby()
        else:
            key = _EXTRA_COMMANDS.get(command, {"LTN": "late_night", "RAS": "re_eq"}.get(command))
            if key is None:
                return False
            changed = self.state.zones[zone].extras.get(key) != value
            self._set_zone_extra(zone, key, value)
        return changed
