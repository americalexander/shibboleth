"""SR-H1000 consumer controls for SSP specification v1.07.00."""

from __future__ import annotations

from copy import deepcopy
import logging
import math
import struct
import threading
from typing import Any

from ..models import (
    CommandResult, MuteState, PowerState, ReceiverCapabilities, SourceCapabilities,
)
from ..protocol.base import ProtocolError, ProtocolMessageError, ProtocolTimeout
from ..protocol.ssp import SSPFrame, SSPLink
from .base import BaseReceiverDriver


logger = logging.getLogger(__name__)
Info = dict[str, Any]
PDT_NAMES = {
    0x01: "artist", 0x02: "title", 0x03: "album", 0x04: "label",
    0x06: "composer", 0x07: "alternate_artist", 0x08: "comments",
    0x20: "promo1", 0x21: "promo2", 0x22: "promo3", 0x23: "promo4",
    0x86: "program_id", 0x88: "artist_id",
}

SR_H1000_CAPABILITIES = ReceiverCapabilities(
    model="SR-H1000", protocol="SSP", zones={},
    sources={"sirius": SourceCapabilities(
        power=True, mute=True, volume=True, channel=True, metadata=True,
        extras=frozenset({
            "category", "metadata", "channels", "status", "signal_quality",
            "time", "tune_completed", "channel_valid", "instant_replay",
            "power_mode", "version", "channel_short", "channel_long",
            "category_short", "category_long", "service_id", "attributes", "type",
            "tune_params", "sirius_id", "time_params", "feature_monitor",
            "status_monitor", "activation", "antenna", "data_bitrate",
            "category_mode", "ir_buffer_params", "ir_pause", "ir_fade_params",
            "replay_metadata", "beep_profile", "data_filter",
        }),
    )},
)


class SSPCommandError(ValueError):
    """Receiver rejection, retaining the opcode and numeric SSP error code."""

    def __init__(self, opcode: int, code: int) -> None:
        self.opcode = opcode
        self.code = code
        super().__init__(f"SSP command 0x{opcode:04x} failed with error 0x{code:04x}")


def _integer(name: str, value: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    return value


def _boolean(name: str, value: bool) -> int:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return int(value)


def _overrides(value: int, *, invalid: bool = False) -> int:
    _integer("overrides", value, 0, 15)
    if not invalid and value & 1:
        raise ValueError("only GetCSV may override invalid channels")
    return value


class _Reader:
    """Bounds-checked SSP payload reader; no partially decoded state is applied."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def take(self, count: int) -> bytes:
        end = self.pos + count
        if end > len(self.data):
            raise ProtocolMessageError("truncated SSP payload")
        value = self.data[self.pos:end]
        self.pos = end
        return value

    def number(self, fmt: str = "B") -> int:
        return struct.unpack(">" + fmt, self.take(struct.calcsize(">" + fmt)))[0]

    def bounded(self, low: int, high: int, fmt: str = "B") -> int:
        value = self.number(fmt)
        if not low <= value <= high:
            raise ProtocolMessageError(f"SSP value {value} outside {low}..{high}")
        return value

    def boolean(self) -> bool:
        return bool(self.bounded(0, 1))

    def text(self, maximum: int) -> str:
        return self.take(self.bounded(0, maximum)).decode("latin1")

    def pdt(self) -> dict[str, str]:
        fields = {}
        for _ in range(self.number()):
            kind = self.number()
            text = self.text(0 if kind == 0xE0 else 8 if kind in (0x86, 0x88) else 36)
            if kind == 0xE0:
                fields.clear()
            else:
                fields[PDT_NAMES.get(kind, f"type_{kind:02x}")] = text
        return fields

    def ir_stats(self) -> Info:
        fill = self.bounded(0, 100)
        return {
            "fill_position": fill, "playback_position": self.bounded(0, fill),
            "hour": self.number(), "minute": self.bounded(0, 59),
            "second": self.bounded(0, 59),
        }

    def finish(self) -> None:
        if self.pos != len(self.data):
            raise ProtocolMessageError("unexpected trailing SSP payload bytes")


class SRH1000Driver(BaseReceiverDriver):
    """Named SSP consumer API; optional features remain hardware dependent."""

    READY_TIMEOUT = 45.0

    def __init__(self, transport, event_sink=None) -> None:
        super().__init__(SR_H1000_CAPABILITIES, event_sink)
        self._module_ready = threading.Event()
        self._command_lock = threading.RLock()
        self._generation: int | None = None
        self._tune_completions = 0
        self._desired_feature_monitor: tuple[int, int] | None = None
        self._desired_status_monitor: int | None = None
        self._desired_data_filter: tuple[int, bytes, int] | None = None
        self.link = SSPLink(
            transport, event_sink=self._handle_ssp_frame, error_sink=self._link_failed,
        )

    @property
    def initialization_complete(self) -> bool:
        with self._lock:
            return self._state.connected and self._module_ready.is_set()

    def start(self) -> None:
        self._begin_initialization_epoch()
        self._generation = None
        self._set_connected(True, False)
        try:
            self.link.start()
            if not self._module_ready.wait(self.READY_TIMEOUT):
                raise TimeoutError("timed out waiting for SSP PutModuleReady status=0")
            if not self.state.connected:
                raise ProtocolError("SR-H1000 initialization was interrupted")
        except Exception:
            self.link.stop()
            self._invalidate_state()
            raise

    def stop(self) -> None:
        self._module_ready.set()
        try:
            self.link.stop()
        finally:
            self._invalidate_state()

    def _begin_initialization_epoch(self) -> int:
        with self._lock:
            self._initialization_epoch += 1
            epoch = self._initialization_epoch
            connected = self._state.connected
        self._module_ready.clear()
        self._set_connected(connected, False)
        logger.info("SR-H1000 initialization epoch=%d started", epoch)
        return epoch

    def _link_failed(self, error: BaseException) -> None:
        logger.debug("SSP connection invalidated: %s", error)
        self._module_ready.set()
        self._invalidate_state()

    def _request(
        self, opcode: int, params: bytes = b"", *,
        response_opcode: int | None = None, timeout: float = SSPLink.RESPONSE_TIMEOUT,
    ) -> bytes:
        try:
            return self.link.transact(
                struct.pack(">H", opcode) + params,
                response_opcode=opcode | 0x2000 if response_opcode is None else response_opcode,
                timeout=timeout,
            )
        except (ProtocolError, OSError) as error:
            self._link_failed(error)
            raise

    def _exchange(
        self,
        opcode: int,
        params: bytes = b"",
        *,
        timeout: float = 0.2,
        lock_timeout: float | None = None,
    ) -> Info:
        if lock_timeout is None:
            with self._command_lock:
                return self._exchange_locked(opcode, params, timeout)
        if not self._command_lock.acquire(timeout=lock_timeout):
            raise ProtocolTimeout(f"timed out waiting to send SSP command 0x{opcode:04x}")
        try:
            return self._exchange_locked(opcode, params, timeout)
        finally:
            self._command_lock.release()

    def _exchange_locked(self, opcode: int, params: bytes, timeout: float) -> Info:
        with self._lock:
            completions = self._tune_completions
        response = self._request(opcode, params, timeout=timeout)
        reader = _Reader(response)
        actual, error = reader.number("H"), reader.number("H")
        if actual != opcode | 0x2000:
            raise ProtocolMessageError(f"unexpected SSP response opcode 0x{actual:04x}")
        if error:
            reader.finish()
            if error == 0x0101:
                self._invalidate_channel()
            logger.warning("SSP receiver rejected opcode=%04x error=%04x", opcode, error)
            raise SSPCommandError(opcode, error)
        info = self._decode(opcode, reader)
        reader.finish()
        self._validate_echo(opcode, params, info)
        if opcode in (0x000A, 0x000B):
            with self._lock:
                completed = (
                    self._tune_completions != completions
                    and self._state.sources["sirius"].channel == info["channel"]
                    and self._state.sources["sirius"].extras.get("tune_completed", False)
                )
            self._observe(opcode, info, tune_completed=completed)
        else:
            self._observe(opcode, info)
        return info

    @staticmethod
    def _validate_echo(opcode: int, params: bytes, info: Info) -> None:
        fields = {
            0x4006: "channel", 0x400C: "service_id", 0x400D: "channel",
            0x400E: "channel", 0x400F: "category", 0x4016: "system",
            0x4019: "system", 0x4035: "identifier_type", 0x4036: "lsi",
        }
        if opcode in fields and info[fields[opcode]] != params[0]:
            raise ProtocolMessageError("SSP response did not echo the requested identifier")
        if opcode == 0x400B and len(info["channels"]) > params[2]:
            raise ProtocolMessageError("SSP channel list exceeds requested length")

    def _set(
        self, opcode: int, params: bytes = b"", *, readback: int | None = None,
        readback_params: bytes = b"", timeout: float = 0.2,
    ) -> CommandResult:
        with self._command_lock:
            with self._lock:
                before = deepcopy(self._state)
            self._exchange(opcode, params, timeout=timeout)
            if readback is not None:
                logger.debug("SSP verifying command=%04x with readback=%04x", opcode, readback)
                try:
                    self._exchange(readback, readback_params)
                except (ProtocolError, SSPCommandError, OSError):
                    logger.error("SR-H1000 command=%04x confirmed but readback=%04x failed; state not verified",
                                 opcode, readback)
                    raise
            with self._lock:
                changed = before != self._state
            logger.info("SR-H1000 command=%04x accepted=True confirmed=True state_changed=%s",
                        opcode, changed)
            return CommandResult(True, "SSP response successful", True, changed)

    def _decode(self, opcode: int, r: _Reader) -> Info:
        if opcode in (0x000A, 0x000B, 0x4008, 0x4009):
            channel = r.bounded(0, 223)
            service = r.number()
            category = r.number()
            if category > 51 and category != 255:
                raise ProtocolMessageError("invalid SSP category")
            info = {
                "channel": channel, "service_id": service, "category": category,
                "attributes": r.bounded(0, 15), "type": r.number(),
                "channel_short": r.text(8), "channel_long": r.text(20),
                "category_short": r.text(8), "category_long": r.text(16),
                "metadata": r.pdt(),
            }
            if info["type"] not in (0, 1, 255):
                raise ProtocolMessageError("invalid SSP channel type")
            return info
        if opcode == 0x4002:
            low, high = (-76, 0) if self._generation == 0x30 else (-16, 5) if self._generation is not None else (-76, 5)
            return {"gain": r.bounded(low, high, "b")}
        if opcode == 0x4003:
            return {"mute": r.boolean()}
        if opcode == 0x4007:
            return {"power_mode": r.bounded(0, 3)}
        if opcode == 0x400A:
            return {"channel": r.bounded(0, 223)}
        if opcode == 0x4004:
            return {"fade_out": r.bounded(0, 15), "fade_in": r.bounded(0, 15),
                    "buffer_playout": r.boolean()}
        if opcode == 0x4006:
            return {"channel": r.bounded(0, 223), "attributes": r.bounded(0, 15)}
        if opcode == 0x400B:
            return {"channels": [r.bounded(0, 223) for _ in range(r.bounded(0, 224))]}
        if opcode == 0x400C:
            return {"service_id": r.number(), "channel": r.bounded(0, 223)}
        if opcode in (0x400D, 0x8001):
            return {"channel": r.bounded(0, 223), "metadata": r.pdt()}
        if opcode in (0x400E, 0x8002):
            return {"channel": r.bounded(0, 223),
                    "metadata": {"program_id": r.text(8), "artist_id": r.text(8)}}
        if opcode == 0x400F:
            return {"category": r.bounded(0, 51), "category_short": r.text(8),
                    "category_long": r.text(16),
                    "channels": [r.bounded(0, 223) for _ in range(r.bounded(0, 24))]}
        if opcode in (0x4010, 0x403C, 0x4034):
            size = {0x4010: 28, 0x403C: 8, 0x4034: 32}[opcode]
            return {"vector": r.take(size).hex()}
        if opcode == 0x4011:
            sid = r.text(12)
            if len(sid) != 12 or not sid.isascii() or not sid.isdigit():
                raise ProtocolMessageError("invalid 12-digit Sirius ID")
            return {"sirius_id": sid}
        if opcode == 0x4012:
            return {"minutes_offset": r.bounded(-720, 720, "h"), "dst": r.boolean()}
        if opcode in (0x4013, 0x8003):
            return {
                "year": r.number("H"), "month": r.bounded(1, 12),
                "date": r.bounded(1, 31), "hour": r.bounded(0, 23),
                "minute": r.bounded(0, 59), "second": r.bounded(0, 59),
                "day": r.bounded(0, 6), "dst_on": r.boolean(),
                "prev_month": r.bounded(1, 31), "curr_month": r.bounded(1, 31),
            }
        if opcode == 0x4014:
            return {"vector": r.bounded(0, 63, "I"),
                    "overrides": self._received_overrides(r)}
        if opcode == 0x4015:
            return {"vector": r.bounded(0, 0xFFF, "I")}
        if opcode in (0x4016, 0x8004):
            system, code, subcode = r.bounded(0, 11), r.number(), r.number()
            if system == 0 and (
                code not in (0, 1, 2) or (subcode != 255 if code == 2 else subcode > 223)
            ):
                raise ProtocolMessageError("invalid SSP tune status")
            return {"system": system, "code": code, "subcode": subcode}
        if opcode == 0x4017:
            return {"subscribed": r.boolean(), "security": r.bounded(0, 15),
                    "minutes_left": r.number("I")}
        if opcode in (0x4018, 0x8005):
            return {"composite": r.bounded(0, 3), "satellite": r.bounded(0, 3),
                    "terrestrial": r.bounded(0, 3)}
        if opcode == 0x4019:
            generation = r.number()
            if generation not in (0x25, 0x26, 0x30):
                raise ProtocolMessageError("unknown SSP module generation")
            return {"generation": generation, "system": r.bounded(0, 17),
                    "version": [r.number(), r.number(), r.number()],
                    "description": r.text(10)}
        if opcode == 0x4027:
            return {"configuration": r.bounded(0, 4), "auto_configuration": r.bounded(1, 2)}
        if opcode == 0x4029:
            return {"bitrate": r.bounded(0, 7)}
        if opcode == 0x403B:
            return {"category_mode": r.bounded(0, 2)}
        if opcode == 0x402A:
            return {"warning_offset": r.number(), "update_interval": r.bounded(1, 255)}
        if opcode == 0x402B:
            return {"paused": r.boolean()}
        if opcode == 0x001A:
            return {"stats": r.ir_stats(), "metadata": r.pdt()}
        if opcode == 0x402C:
            return {"offset": r.number("h"), "metadata": r.pdt()}
        if opcode in (0x402D, 0x8006):
            return r.ir_stats()
        if opcode == 0x403A:
            return {"fade_out": r.bounded(0, 15), "fade_in": r.bounded(0, 15)}
        if opcode == 0x402E:
            return {"mix_ratio": r.bounded(0, 5),
                    "bins": [(r.bounded(-15, 0, "b"), r.number(), r.bounded(0, 7))
                             for _ in range(8)]}
        if opcode == 0x4032:
            return {"filter_type": r.bounded(0, 1), "vector": r.take(32).hex()}
        if opcode == 0x4033:
            return {"lsi": r.number(), "service_id": r.number()}
        if opcode == 0x4035:
            kind = r.bounded(0, 2)
            length = r.number()
            if length != (128 if kind == 2 else 32):
                raise ProtocolMessageError("invalid SSP data vector length")
            return {"identifier_type": kind, "vector": r.take(length).hex()}
        if opcode == 0x4036:
            return {"lsi": r.number(), "usi": r.bounded(0, 1023, "H"),
                    "service_id": r.number(), "text": r.text(32)}
        if opcode < 0x2000:
            return {}
        raise ProtocolMessageError(f"unsupported SSP observation opcode 0x{opcode:04x}")

    @staticmethod
    def _received_overrides(r: _Reader) -> int:
        value = r.bounded(0, 15)
        if value & 1:
            raise ProtocolMessageError("invalid channel override in monitor response")
        return value

    def _observe(self, opcode: int, info: Info, *, tune_completed: bool = False) -> None:
        self._apply_observation(opcode, info, tune_completed=tune_completed)

    def _apply_observation(self, opcode: int, info: Info, *, tune_completed: bool) -> None:
        if opcode == 0x4007:
            mode = info["power_mode"]
            self._set_source_extra("sirius", "power_mode", mode)
            self._set_source_field("sirius", "power", PowerState.OFF if mode < 2 else PowerState.ON)
            if mode < 2:
                self._invalidate_channel()
        elif opcode == 0x4003:
            self._set_source_field("sirius", "mute",
                                   MuteState.MUTED if info["mute"] else MuteState.UNMUTED)
        elif opcode == 0x4002:
            self._set_source_field("sirius", "volume", info["gain"])
        elif opcode == 0x4019:
            self._generation = info["generation"]
            self._set_source_extra("sirius", "version", info)
        elif opcode in (0x000A, 0x000B, 0x4008, 0x4009, 0x4006, 0x400D, 0x400E, 0x8001, 0x8002):
            self._store_channel(info, ids_only=opcode in (0x400E, 0x8002))
            if opcode in (0x000A, 0x000B):
                self._select_channel(info["channel"])
                self._set_source_extra("sirius", "tune_completed", tune_completed)
        elif opcode == 0x400A:
            self._select_channel(info["channel"])
        elif opcode in (0x4016, 0x8004):
            system, code, subcode = info["system"], info["code"], info["subcode"]
            logger.debug("SSP status system=%d code=%d subcode=%d", system, code, subcode)
            with self._lock:
                statuses = dict(self._state.sources["sirius"].extras.get("status", {}))
            statuses[str(system)] = {"code": code, "subcode": subcode}
            self._set_source_extra("sirius", "status", statuses)
            if system == 0:
                if code == 2:
                    self._invalidate_channel()
                else:
                    self._select_channel(subcode)
                    self._set_source_extra("sirius", "tune_completed", code == 0)
                    if code == 0:
                        logger.info("SSP tune completed channel=%d", subcode)
                        with self._lock:
                            self._tune_completions += 1
            elif system in (4, 10) and code == 1:
                self._invalidate_channel()
        elif opcode in (0x4018, 0x8005):
            self._set_source_extra("sirius", "signal_quality", info)
        elif opcode in (0x4013, 0x8003):
            self._set_source_extra("sirius", "time", info)
        elif opcode in (0x402D, 0x8006, 0x001A):
            self._set_source_extra("sirius", "instant_replay",
                                   info["stats"] if opcode == 0x001A else info)
            if opcode == 0x001A:
                self._set_source_extra("sirius", "replay_metadata", info["metadata"])
        elif opcode >= 0x4000 and opcode < 0x8000:
            keys = {
                0x4004: "tune_params", 0x4011: "sirius_id", 0x4012: "time_params",
                0x4014: "feature_monitor", 0x4015: "status_monitor",
                0x4017: "activation", 0x4027: "antenna", 0x4029: "data_bitrate",
                0x403B: "category_mode", 0x402A: "ir_buffer_params",
                0x402B: "ir_pause", 0x403A: "ir_fade_params", 0x4032: "data_filter",
                0x402E: "beep_profile",
            }
            if opcode in keys:
                self._set_source_extra("sirius", keys[opcode], info)

    def _store_channel(self, info: Info, *, ids_only: bool = False) -> None:
        channel = info["channel"]
        with self._lock:
            channels = deepcopy(self._state.sources["sirius"].extras.get("channels", {}))
        old = channels.get(str(channel), {})
        # PDT is a complete snapshot, including the empty/clear case. PID
        # contains only IDs and must not erase unrelated text.
        if ids_only:
            info = dict(info, metadata=dict(old.get("metadata", {}), **info["metadata"]))
        channels[str(channel)] = dict(old, **info)
        self._set_source_extra("sirius", "channels", channels)
        if self.state.sources["sirius"].channel == channel:
            self._publish_channel(channels[str(channel)])

    def _publish_channel(self, info: Info) -> None:
        for key in ("metadata", "category", "channel_short", "channel_long",
                    "category_short", "category_long", "service_id", "attributes", "type"):
            if key in info:
                self._set_source_extra("sirius", key, info[key])

    def _select_channel(self, channel: int) -> None:
        with self._lock:
            source = self._state.sources["sirius"]
            changed = source.channel != channel or not source.extras.get("channel_valid", False)
            info = deepcopy(self._state.sources["sirius"].extras.get("channels", {}).get(str(channel), {}))
        self._set_source_field("sirius", "channel", channel)
        self._set_source_extra("sirius", "channel_valid", True)
        if changed:
            self._set_source_extra("sirius", "tune_completed", False)
            self._set_source_extra("sirius", "metadata", {})
            for key in ("category", "channel_short", "channel_long", "category_short",
                        "category_long", "service_id", "attributes", "type"):
                self._set_source_extra("sirius", key, None)
        self._publish_channel(info)

    def _invalidate_channel(self) -> None:
        logger.debug("SSP channel information invalidated; channel number retained as last-known")
        self._set_source_extra("sirius", "channel_valid", False)
        self._set_source_extra("sirius", "tune_completed", False)
        self._set_source_extra("sirius", "channels", {})

    def _handle_ssp_frame(self, frame: SSPFrame) -> None:
        if frame.modid != self.link.modid or frame.proto != self.link.proto:
            return
        try:
            r = _Reader(frame.payload)
            opcode = r.number("H")
            if opcode == 0x8000:
                status = r.bounded(0, 1)
                r.finish()
                logger.info("SSP module readiness status=%d", status)
                if status == 0:
                    was_ready = self._module_ready.is_set()
                    self._module_ready.set()
                    if not was_ready:
                        self._generation = None
                        self._invalidate_channel()
                        self._set_connected(True, False)
                else:
                    self._generation = None
                    self._invalidate_channel()
                    self._begin_initialization_epoch()
                    self._module_ready.clear()
                    self._set_connected(True, False)
                return
            info = self._decode(opcode, r)
            r.finish()
            self._observe(opcode, info)
        except ProtocolMessageError as error:
            logger.warning("malformed SSP notification module=%02x seq=%02x bytes=%d: %s",
                           frame.modid, frame.seq, len(frame.payload), error)
            logger.debug("malformed SSP notification details", exc_info=True)

    def set_power(self, zone: str, on: bool) -> CommandResult:
        raise ValueError("SR-H1000 power is a source-level control")

    def set_mute(self, zone: str, muted: bool) -> CommandResult:
        raise ValueError("SR-H1000 mute is a source-level control")

    def set_volume(self, zone: str, value: float) -> CommandResult:
        raise ValueError("SR-H1000 gain is a source-level control")

    def set_source(self, zone: str, source: str) -> CommandResult:
        raise NotImplementedError("SR-H1000 does not select a zone source")

    @staticmethod
    def _require_sirius(source: str) -> None:
        if source != "sirius":
            raise ValueError(f"unsupported SR-H1000 source: {source}")

    def set_source_power(self, source: str, on: bool) -> CommandResult:
        self._require_sirius(source)
        return self.set_power_mode(3 if _boolean("on", on) else 0)

    def set_source_mute(self, source: str, muted: bool) -> CommandResult:
        self._require_sirius(source)
        return self._set(0x0003, bytes([_boolean("muted", muted)]), readback=0x4003)

    def set_source_volume(self, source: str, value: float) -> CommandResult:
        self._require_sirius(source)
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value != int(value):
            raise ValueError("gain must be a finite whole number of dB")
        generation = self.get_version()["generation"] if self._generation is None else self._generation
        low, high = (-76, 0) if generation == 0x30 else (-16, 5)
        gain = _integer("gain", int(value), low, high)
        return self._set(0x0002, struct.pack(">b", gain), readback=0x4002)

    def set_source_channel(self, source: str, channel: int) -> CommandResult:
        self._require_sirius(source)
        return self.tune_channel(channel)

    def health_check(self, timeout: float) -> None:
        """Confirm the module responds to its power-status query."""
        self._exchange(0x4007, timeout=timeout, lock_timeout=timeout)

    def get_power_mode(self, *, timeout: float = 0.2) -> Info:
        return self._exchange(0x4007, timeout=timeout)

    def set_power_mode(self, mode: int) -> CommandResult:
        _integer("power mode", mode, 0, 3)
        # GetVersion is illegal in sleep/safe shutdown. An unknown generation
        # must let the power command itself report unsupported parameters.
        if mode in (1, 2) and self._generation not in (None, 0x30):
            raise ValueError("this SSP power mode requires a Gen3 module")
        previous_mode = self.state.sources["sirius"].extras.get("power_mode")
        if mode >= 2 and (previous_mode is None or previous_mode < 2):
            self._begin_initialization_epoch()
        return self._set(0x0008, bytes([mode]), readback=0x4007, timeout=5.5)

    def get_mute(self) -> Info:
        return self._exchange(0x4003)

    def get_gain(self) -> Info:
        return self._exchange(0x4002)

    def get_version(self, system: int = 0) -> Info:
        return self._exchange(0x4019, bytes([_integer("system", system, 0, 17)]))

    def reset(self) -> CommandResult:
        # Invalidate before sending: Ready can arrive before the caller wakes.
        with self._command_lock:
            self._begin_initialization_epoch()
            self._invalidate_channel()
            return self._set(0x0009)

    def _require_gen3(self) -> None:
        if self._generation is None:
            self.get_version()
        if self._generation != 0x30:
            raise ValueError("this SSP feature requires a Gen3 module")

    def _selection(self, identifier: int, direction: int, flag: bool, overrides: int, *, category: bool) -> bytes:
        maximum = 223
        if category:
            mode = self.get_category_mode()["category_mode"]
            maximum = (51, 11, 31)[mode]
        return struct.pack(">BbBB", _integer("category" if category else "channel", identifier, 0, maximum),
                           _integer("direction", direction, -1, 1),
                           _boolean("selection flag", flag), _overrides(overrides))

    def tune_channel(self, channel: int, direction: int = 0, within_category: bool = False, overrides: int = 0) -> CommandResult:
        return self._set(0x000A, self._selection(channel, direction, within_category, overrides, category=False))

    def browse_channel(self, channel: int, direction: int = 0, within_category: bool = False, overrides: int = 0) -> Info:
        return self._exchange(0x4008, self._selection(channel, direction, within_category, overrides, category=False))

    def tune_category(self, category: int, direction: int = 0, highest_channel: bool = False, overrides: int = 0) -> CommandResult:
        return self._set(0x000B, self._selection(category, direction, highest_channel, overrides, category=True), timeout=0.4)

    def browse_category(self, category: int, direction: int = 0, highest_channel: bool = False, overrides: int = 0) -> Info:
        return self._exchange(0x4009, self._selection(category, direction, highest_channel, overrides, category=True), timeout=0.4)

    def get_current_channel(self) -> Info:
        return self._exchange(0x400A)

    def get_channel_list(self, channel: int, upward: bool = True, length: int = 224, overrides: int = 0) -> Info:
        return self._exchange(0x400B, bytes([
            _integer("channel", channel, 0, 223), _boolean("upward", upward),
            _integer("length", length, 0, 224), _overrides(overrides),
        ]))

    def get_service_channel(self, service_id: int) -> Info:
        return self._exchange(0x400C, bytes([_integer("service ID", service_id, 0, 255)]))

    def get_pdt(self, channel: int, overrides: int = 0) -> Info:
        return self._exchange(0x400D, bytes([_integer("channel", channel, 0, 223), _overrides(overrides)]))

    def get_pid(self, channel: int, overrides: int = 0) -> Info:
        return self._exchange(0x400E, bytes([_integer("channel", channel, 0, 223), _overrides(overrides)]))

    def get_category_info(self, category: int, overrides: int = 0) -> Info:
        mode = self.get_category_mode()["category_mode"]
        return self._exchange(0x400F, bytes([
            _integer("category", category, 0, (51, 11, 31)[mode]), _overrides(overrides),
        ]))

    def get_channel_status_vector(self, overrides: int = 0) -> Info:
        return self._exchange(0x4010, bytes([_overrides(overrides, invalid=True)]))

    def get_category_vector(self) -> Info:
        return self._exchange(0x403C)

    def get_sirius_id(self) -> Info:
        return self._exchange(0x4011)

    def get_channel_attributes(self, channel: int) -> Info:
        return self._exchange(0x4006, bytes([_integer("channel", channel, 0, 223)]))

    def set_channel_attributes(self, channel: int, attributes: int, enabled: bool, all_channels: bool = False) -> CommandResult:
        _integer("attributes", attributes, 0, 12)
        if attributes & 3:
            raise ValueError("invalid and unsubscribed attributes are read-only")
        params = bytes([_boolean("all_channels", all_channels), _integer("channel", channel, 0, 223),
                        attributes, _boolean("enabled", enabled)])
        return self._set(0x0006, params, timeout=0.8,
                         readback=None if all_channels else 0x4006, readback_params=bytes([channel]))

    def get_category_mode(self) -> Info:
        return self._exchange(0x403B)

    def set_category_mode(self, mode: int) -> CommandResult:
        return self._set(0x0024, bytes([_integer("category mode", mode, 0, 2)]), readback=0x403B)

    def get_tune_params(self) -> Info:
        return self._exchange(0x4004)

    def set_tune_params(self, fade_out: int, fade_in: int, buffer_playout: bool = False) -> CommandResult:
        params = bytes([_integer("fade_out", fade_out, 0, 15), _integer("fade_in", fade_in, 0, 15),
                        _boolean("buffer_playout", buffer_playout)])
        if self._generation is None:
            self.get_version()
        if self._generation != 0x30 and not (
            (fade_out, fade_in, buffer_playout) == (0, 0, True)
            or (fade_out == 3 and fade_in <= 14 and fade_in % 2 == 0 and not buffer_playout)
        ):
            raise ValueError("Gen2 tune parameters require (0, 0, True) or (3, even 0..14, False)")
        return self._set(0x0004, params, readback=0x4004)

    def get_time_params(self) -> Info:
        return self._exchange(0x4012)

    def set_time_params(self, minutes_offset: int, dst: bool = True) -> CommandResult:
        return self._set(0x000C, struct.pack(">hB", _integer("minutes offset", minutes_offset, -720, 720),
                                           _boolean("dst", dst)), readback=0x4012)

    def get_time(self) -> Info:
        return self._exchange(0x4013)

    def get_feature_monitor(self) -> Info:
        return self._exchange(0x4014)

    def set_feature_monitor(self, vector: int, overrides: int = 0) -> CommandResult:
        vector = _integer("feature vector", vector, 0, 63)
        overrides = _overrides(overrides)
        with self._command_lock:
            result = self._set(
                0x000D, struct.pack(">IB", vector, overrides), readback=0x4014
            )
            with self._lock:
                self._desired_feature_monitor = (vector, overrides)
            return result

    def get_status_monitor(self) -> Info:
        return self._exchange(0x4015)

    def set_status_monitor(self, vector: int) -> CommandResult:
        vector = _integer("status vector", vector, 0, 0xFFF)
        with self._command_lock:
            result = self._set(0x000E, struct.pack(">I", vector), readback=0x4015)
            with self._lock:
                self._desired_status_monitor = vector
            return result

    def get_status(self, system: int = 0) -> Info:
        return self._exchange(0x4016, bytes([_integer("status system", system, 0, 11)]))

    def get_activation_status(self) -> Info:
        return self._exchange(0x4017)

    def get_signal(self) -> Info:
        return self._exchange(0x4018)

    def get_antenna_configuration(self) -> Info:
        return self._exchange(0x4027)

    def set_antenna_configuration(self, configuration: int) -> CommandResult:
        _integer("antenna configuration", configuration, 0, 4)
        if self._generation is None:
            self.get_version()
        if configuration >= 3:
            self._require_gen3()
        elif configuration == 2 and self._generation == 0x30:
            raise ValueError("dual-input antenna configuration requires Gen2")
        return self._set(0x0014, bytes([configuration]), readback=0x4027)

    def get_data_bitrate(self) -> Info:
        return self._exchange(0x4029)

    def set_data_bitrate(self, code: int) -> CommandResult:
        return self._set(0x0017, bytes([_integer("data bitrate code", code, 0, 7)]), readback=0x4029)

    def get_beep_profile(self) -> Info:
        self._require_gen3()
        return self._exchange(0x402E)

    def set_beep_profile(self, mix_ratio: int, bins: list[tuple[int, int, int]]) -> CommandResult:
        _integer("mix ratio", mix_ratio, 0, 5)
        if len(bins) != 8:
            raise ValueError("beep profile requires eight (amplitude, frequency, duration) bins")
        payload = bytes([mix_ratio])
        for amplitude, frequency, duration in bins:
            payload += struct.pack(">bBB", _integer("amplitude", amplitude, -15, 0),
                                   _integer("frequency", frequency, 0, 255),
                                   _integer("duration", duration, 0, 7))
        self._require_gen3()
        return self._set(0x001B, payload, readback=0x402E)

    def beep(self) -> CommandResult:
        self._require_gen3()
        return self._set(0x001C)

    def get_ir_buffer_params(self) -> Info:
        return self._exchange(0x402A)

    def set_ir_buffer_params(self, warning_offset: int, update_interval: int) -> CommandResult:
        return self._set(0x0018, bytes([_integer("warning offset", warning_offset, 0, 255),
                                       _integer("update interval", update_interval, 1, 255)]), readback=0x402A)

    def get_ir_pause(self) -> Info:
        return self._exchange(0x402B)

    def set_ir_pause(self, paused: bool) -> CommandResult:
        return self._set(0x0019, bytes([_boolean("paused", paused)]), readback=0x402B)

    def seek_ir(self, offset: int = 0, marker_type: int = 0, move_type: int = 0, paused: bool = False) -> CommandResult:
        return self._set(0x001A, struct.pack(">BbhB", _integer("marker type", marker_type, 0, 1),
                                           _integer("move type", move_type, -1, 1),
                                           _integer("offset", offset, -32768, 32767), _boolean("paused", paused)))

    def get_ir_buffer_pdt(self, offset: int = 0) -> Info:
        _integer("offset", offset, -32768, 32767)
        if offset == 32767:
            self._require_gen3()
        return self._exchange(0x402C, struct.pack(">h", offset))

    def get_ir_buffer_stats(self) -> Info:
        return self._exchange(0x402D)

    def get_ir_fade_params(self) -> Info:
        self._require_gen3()
        return self._exchange(0x403A)

    def set_ir_fade_params(self, fade_out: int, fade_in: int) -> CommandResult:
        params = bytes([_integer("fade_out", fade_out, 0, 15), _integer("fade_in", fade_in, 0, 15)])
        self._require_gen3()
        return self._set(0x0022, params, readback=0x403A)

    def flush_ir_buffer(self) -> CommandResult:
        self._require_gen3()
        return self._set(0x0023, b"\x00", readback=0x402D)

    def get_data_filter(self) -> Info:
        return self._exchange(0x4032)

    def set_data_filter(self, filter_type: int, vector: bytes, modification: int = 0) -> CommandResult:
        if not isinstance(vector, bytes) or len(vector) != 32:
            raise ValueError("data filter vector must be exactly 32 bytes")
        filter_type = _integer("filter type", filter_type, 0, 1)
        modification = _integer("modification", modification, 0, 2)
        with self._command_lock:
            result = self._set(
                0x0020, bytes([filter_type, modification]) + vector, readback=0x4032
            )
            with self._lock:
                self._desired_data_filter = (filter_type, vector, modification)
            return result

    def get_data_lsi(self, usi: int) -> Info:
        return self._exchange(0x4033, struct.pack(">H", _integer("USI", usi, 0, 1023)))

    def get_data_membership(self, lsi: int) -> Info:
        return self._exchange(0x4034, bytes([_integer("LSI", lsi, 0, 255)]))

    def get_data_status_vector(self, identifier_type: int, overrides: int = 0) -> Info:
        return self._exchange(0x4035, bytes([_integer("identifier type", identifier_type, 0, 2),
                                            _integer("data overrides", overrides, 0, 3)]))

    def get_data_text(self, lsi: int) -> Info:
        return self._exchange(0x4036, bytes([_integer("LSI", lsi, 0, 255)]))

    def query_all(self) -> None:
        # Sleeping modules reject everything except power/reset/address.
        if self.get_power_mode()["power_mode"] < 2:
            return
        self.get_version()
        self._restore_monitoring_config()
        self.get_mute()
        self.get_gain()
        status = self.get_status()
        if status["code"] != 2:
            self.get_current_channel()
            self.get_pdt(status["subcode"])
        self.get_signal()

    def _restore_monitoring_config(self) -> None:
        with self._command_lock:
            with self._lock:
                feature_monitor = self._desired_feature_monitor
                status_monitor = self._desired_status_monitor
                data_filter = self._desired_data_filter
            if feature_monitor is not None:
                self.set_feature_monitor(*feature_monitor)
            if status_monitor is not None:
                self.set_status_monitor(status_monitor)
            if data_filter is not None:
                self.set_data_filter(*data_filter)
