## 0.2.1 transaction-edge-case hardening

This release hardens the shared SSP/ISCP transaction layer:

- SSP link acknowledgements are correlated by `(PROTO, MODID, SEQ)`.
  Protocol responses match `(PROTO, MODID, response opcode)` because the
  module assigns its own response sequence number.
- SSP duplicates replay the exact cached ACK without redispatch. Only the
  latest message per module is retained, allowing sequence reuse after wrap
  or reset.
- SSP keeps the 100 ms link ACK deadline separate from a 200 ms higher-level response deadline.
- ISCP response matching distinguishes `QSTN` notifications from status responses and supports an `expected_parameter` constraint for commands whose responses echo the requested value.
- ISCP CR/LF is consumed as a single terminator.
- Pending waits tolerate condition-variable wakeups by waiting against a monotonic deadline.
- The TX-SR706 command path uses echoed parameters to reject unrelated same-command notifications when possible.

The ISCP protocol has no transaction identifier, so a same-command unsolicited status that is otherwise identical to a solicited response remains fundamentally ambiguous; callers should use `expected_parameter` where the receiver semantics permit it.

**Device-confirmed state model:**
- `CommandResult` now explicitly distinguishes `accepted` (transmitted) from `confirmed` (device acknowledged).
- State values are marked as "device-confirmed" only when `connected=True` and `ready=True`.
- When the serial connection drops, `_invalidate_state()` marks all zone/source state as "last known" rather than current-confirmed.
- Drivers no longer perform optimistic state updates; state converges through unsolicited device updates (ISCP/SSP frames) and query responses.

**Production lifecycle and recovery:**
- `ConnectionLifecycle` manages a state machine with explicit states: DISCONNECTED, OPENING_SERIAL, PROTOCOL_INIT, WAITING_READY, QUERY_STATE, OPERATIONAL, BACKOFF, RECONNECT.
- `ManagedReceiverDriver` wraps drivers with automatic recovery from transient failures (USB disappearance, power cycles, adapter resets).
- Exponential backoff (1s, 2s, 4s, 8s, 16s, 30s, 60s, ...) with configurable maximum prevents flood-retry on persistent failures.
- No Python process restart required for recovery.

# shibboleth

A protocol-independent Python controller for RS-232 audio receivers.

The distribution, Python package, and CLI command are all named `shibboleth`.
Import modules from `shibboleth`, or run `python -m shibboleth`.
Existing deployment commands, imports, and logger overrides must use this name;
MQTT topic names remain configurable and unchanged.

The first supported devices are:

* Polk Audio SR-H1000, using Sirius Standard Protocol (SSP).
* Onkyo TX-SR706, using Onkyo/Integra Serial Control Protocol (ISCP).

The architectural rule is:

    MQTT -> normalized receiver contract -> device driver
         -> protocol implementation -> generic serial transport

MQTT and the normalized receiver state model do not contain SSP or ISCP
syntax.

## Production Lifecycle and Automatic Recovery

For production deployments, `ReceiverApplication` with `ManagedReceiverDriver` provides automatic connection recovery:

```
Desired Application Lifecycle:
  DISCONNECTED → OPENING_SERIAL → PROTOCOL_INIT → WAITING_READY
      ↑                                               ↓
      ├← BACKOFF ← RECONNECT ← OPERATIONAL (healthy)
      └← BACKOFF ← RECONNECT ← OPERATIONAL (error)

Exponential Backoff Sequence:
  Attempt 1: 1 second
  Attempt 2: 2 seconds
  Attempt 3: 4 seconds
  Attempt 4: 8 seconds
  Attempt 5: 16 seconds
  Attempt 6: 32 seconds
  Attempt 7: 60 seconds (capped)
  Attempt 8+: 60 seconds (maximum)
```

### State Machine Details

| State | Purpose |
|-------|---------|
| `DISCONNECTED` | Initial state; request serial opening |
| `OPENING_SERIAL` | Attempt to open serial port (retry on failure) |
| `PROTOCOL_INIT` | Start driver protocol layer |
| `WAITING_READY` | Wait for device readiness (e.g., SSP PutModuleReady) |
| `QUERY_STATE` | Query initial device state |
| `OPERATIONAL` | Device is healthy; monitor for connection loss |
| `BACKOFF` | Wait before reconnection attempt |
| `RECONNECT` | Close old connection and retry |

### Configuration (Python API)

Normally the YAML file described under *Configuration* below is used; the same
settings can be built in code:

```python
from shibboleth.app import AppConfig, ReceiverApplication
from shibboleth.lifecycle import BackoffConfig
from shibboleth.transport import SerialConfig
from shibboleth.mqtt import MQTTConfig

config = AppConfig(
    receiver_type="sr_h1000",
    serial=SerialConfig(
        device="/dev/serial/by-id/usb-...",
        baudrate=57600,
    ),
    mqtt=MQTTConfig(host="mqtt.example.com"),
    backoff=BackoffConfig(
        initial_delay=1.0,
        multiplier=2.0,
        max_delay=60.0,  # Cap retry interval at 60 seconds
    ),
)

app = ReceiverApplication(config)

# Non-blocking: serial lifecycle and MQTT run in background threads
app.start()
```

### Monitoring Connection State

```python
def on_state_change(state):
    print(f"Connection state: {state}")
    if state == ConnectionState.OPERATIONAL:
        print("✓ Device is ready")
    elif state == ConnectionState.BACKOFF:
        delay = app.lifecycle.get_backoff_delay()
        print(f"⏳ Retrying in {delay}s")

app.lifecycle.add_state_listener(on_state_change)
```

### Recovery Scenarios

**USB Serial Disappears:**
1. Driver reader thread encounters I/O error
2. Driver calls `_invalidate_state()` (connection lost)
3. Lifecycle detects `connected=False`, transitions to BACKOFF
4. Backoff delay elapses
5. Reconnection attempt opens serial port
6. Recovers cleanly if device is reconnected

**Receiver Power-Cycled:**
1. Existing serial connection becomes unresponsive
2. Protocol timeout or read error triggers driver error
3. Same recovery sequence as USB disappearance
4. When device powers back on, reconnection succeeds

**USB Adapter Briefly Resets:**
1. Serial port briefly unavailable
2. OPENING_SERIAL state catches the error
3. Exponential backoff prevents flood-retry
4. Reconnection succeeds once adapter recovers

**Device Briefly Unresponsive:**
1. Protocol I/O timeout or no response to query
2. Driver reports loss of connection
3. Automatic recovery triggers
4. Device recovers from temporary glitch

The key advantage: No Python process restart required. The daemon continues running and automatically reconnects when hardware becomes available again.

## State Model: Device-Confirmed vs. Last-Known

The receiver maintains a clear distinction between *device-confirmed* and *last-known* state:

The receiver driver is the sole owner and writer of state. Its `state` property
and the application's `StateManager.state` both return detached snapshots;
`StateManager` does not keep a second mutable cache. It validates driver-applied
events and relays them to consumers such as MQTT, so unsolicited protocol updates
and command responses follow the same state-publication path.

**Device-confirmed** (authoritative):
- When `receiver.state.connected == True` and `receiver.state.ready == True`
- Zone and source field values reflect the device's actual current state
- Safe for UI display, automation, and control logic

**Last-known** (cached, not current-confirmed):
- When `receiver.state.connected == False` or `receiver.state.ready == False`
- Zone and source field values are retained from the last confirmed update
- Useful for informing users of "last known" state, but **not** authoritative
- Stale state is immediately invalidated when connection is lost

### CommandResult Semantics

```python
@dataclass(frozen=True)
class CommandResult:
    accepted: bool      # Command was successfully transmitted to the device
    confirmed: bool     # Device supplied a successful response/acknowledgement
    state_changed: bool # State converged via response or unsolicited update
    message: str        # Human-readable description
```

Synchronous protocols like SSP set `confirmed=True` immediately after receiving the device's response. Asynchronous protocols like ISCP set `confirmed=True` after the device echoes the command. In both cases, `state_changed=True` means the receiver's state model has been updated with actual device state.

### State Invalidation

When the serial connection fails:

```python
# In BaseReceiverDriver.stop()
self._invalidate_state()  # Sets connected=False, ready=False
                           # Preserves zone/source values as "last known"
```

Downstream consumers should check `receiver.state.connected` and `receiver.state.ready` before treating state values as authoritative.

### State Convergence

State becomes device-confirmed through three mechanisms:

1. **Command acknowledgements**: Protocol-level confirmation (e.g., set power response)
2. **Query responses**: Explicit status queries (e.g., GetPower opcode)
3. **Unsolicited device updates**: Async notifications (ISCP Put events, SSP Put messages)

The ultimate source of truth is always device-originated information.

## Current implementation status

The project deliberately starts with the contractual layers before adding
device-specific behavior.

Implemented:

* Generic serial transport contract and pyserial implementation.
* Device-confirmed state model with explicit connection/readiness semantics.
* Receiver-driver contract.
* Protocol contract.
* ISCP stream parser and command builder, with a continuous reader, serialized
  request transactions, 50-ms response timeout, and unsolicited notification
  dispatch.
* SSP frame builder/parser, specification-correct byte stuffing, checksum,
  ACK/NACK handling, 100-ms link timeout, up to three retransmissions,
  duplicate-message suppression, and asynchronous Put-message dispatch.
* TX-SR706 driver with parameter-specific Main and Zone 2 command support
  from the supplied workbook, including queries, relative controls,
  calibration, display/setup operations, tuner presets, and XM metadata.
* SR-H1000 driver covering SSP consumer controls, channel/category browsing,
  metadata, time, monitoring, instant replay, and data services. The SR-H1000 is
  modeled as the independent `sirius` source, not as a Main-zone device; the
  same source can therefore be selected by Main and Zone 2 independently on
  a receiver such as the TX-SR706.

The MQTT adapter is intentionally kept thin. It maps normalized commands and
state to MQTT topics; it does not know receiver-specific command strings.

### TX-SR706 driver API

The driver exposes named semantic methods for every supported command family.
For zone-aware methods, `zone` is `"main"` or `"zone2"`; directions are `"up"`
or `"down"`. All query methods return the device's `ISCPMessage` and update
the same state model as unsolicited notifications.

| Family | Commands | Methods (in addition to `query_*`) |
| --- | --- | --- |
| Power | PWR / ZPW | `set_power(zone, on)`, `query_power(zone)` |
| Muting | AMT / ZMT | `set_mute(zone, muted)`, `toggle_mute(zone)`, `query_mute(zone)` |
| Volume | MVL / ZVL | `set_volume(zone, value)`, `step_volume(zone, direction)`, `query_volume(zone)` |
| Input | SLI / SLZ | `set_source(zone, code)`, `step_source(direction)` (Main only), `query_source(zone)` |
| Tuning | TUN / TUZ | `set_tuner_frequency(zone, digits)`, `step_tuner_frequency(zone, direction)`, `query_tuner_frequency(zone)` |
| Presets | PRS / PRZ / PRM | `set_preset(zone, number)`, `step_preset(zone, direction)`, `query_preset(zone)`, `store_preset(number)` |
| Listening mode | LMD | `set_listening_mode(code)`, `step_listening_mode(direction)`, `cycle_listening_mode(category)`, `query_listening_mode()` |
| Sleep | SLP | `set_sleep(minutes)`, `cycle_sleep()`, `query_sleep()` |
| Speaker calibration | SLC | `calibrate_speakers(action)` |
| Temporary speaker levels | SWL / CTL | `set_subwoofer_level(db)`, `step_subwoofer_level(direction)`, `query_subwoofer_level()`; corresponding `*_center_level` methods |
| Display | DIF | `set_display_mode(mode)`, `cycle_display_mode()`, `query_display_mode()` |
| Dimmer | DIM | `set_dimmer(level)`, `cycle_dimmer()`, `query_dimmer()` |
| Setup | OSD | `setup_operation(action)` |
| Memory lock | MEM | `set_memory_lock(locked)` |
| Audio selector | SLA | `set_audio_selector(selector)`, `cycle_audio_selector()`, `query_audio_selector()` |
| Resolution | RES | `set_resolution(resolution)`, `cycle_resolution()`, `query_resolution()` |
| Late night | LTN | `set_late_night(level)`, `cycle_late_night()`, `query_late_night()` |
| Re-EQ | RAS | `set_re_eq(enabled)`, `toggle_re_eq()`, `query_re_eq()` |
| XM channel | XCH | `set_xm_channel(number)`, `step_xm_channel(direction)`, `query_xm_channel()` |
| XM category | XCT | `step_xm_category(direction)`, `query_xm_category()` |
| XM metadata | XCN / XAT / XTI | `query_xm_channel_name()`, `query_xm_artist()`, `query_xm_title()` |

Values and limits:

- Volume: 0..100, rounded to the receiver's integer level. State contains the
  returned level, never the unrounded request.
- Inputs: Main `00,01,02,03,10,20,22,23,24,25,26,30,31,32`;
  Zone 2 omits `30` and adds `7F` (off) and `80` (follow Main).
  Use workbook input codes, not source names.
- Tuning: exactly five decimal digits (FM MHz multiplied by 100, AM kHz,
  or satellite channel). Presets: 1..40.
- Listening modes: workbook-supported hexadecimal codes only. Category
  cycling accepts `movie`, `music`, or `game`.
- Sleep: 1..90 minutes; `None` disables it.
- Subwoofer: -15..12 dB; center: -12..12 dB.
- Display: `default`, `audio_format`. Dimmer: `bright`, `dim`, `dark`,
  `bright_led_off`.
- Calibration: `test`, `select_channel`, `up`, `down`.
- Setup: `menu`, `up`, `down`, `left`, `right`, `enter`, `exit`, `audio`, `video`.
- Audio selector: `auto`, `analog`.
- Resolution: `through`, `auto`, `480p`, `720p`, `1080i`, `1080p`.
- Late night: `off`, `low`, `high`, `auto`; applicability depends on the
  Dolby input format (low corresponds to on for TrueHD).
- XM channel: 0..255. XM commands/input require XM-equipped hardware;
  the Sirius selector likewise requires the appropriate model/accessory.
  `query_all()` queries XM metadata only when Main selects XM (`31`).

Unsupported model columns/parameters are not exposed: speaker A/B/layout,
tone commands, Zone 2 balance/listening modes/input stepping, network/USB,
HDMI output selection, Audyssey controls, A/V sync, 1-dB volume stepping,
digit-by-digit direct tuning, memory store/recall, and newer setup keys.

```python
driver.set_tuner_frequency("main", "10055")  # FM 100.55 MHz
driver.set_preset("zone2", 40)
driver.set_sleep(30)
driver.set_subwoofer_level(-5)
driver.set_resolution("720p")
driver.query_xm_artist()
```

All added controls are available through the Python driver API; this does not
expand the MQTT command routing. Additional observed values are emitted as
Main-zone `extras` (e.g. `sleep_minutes`, `subwoofer_level`, `resolution`,
`xm_artist`) and are published by the existing MQTT state bridge.
Relative operations match actual status rather than expecting an echo of
`UP`, `DOWN`, or `TG`. Calibration, setup keys, memory lock, and preset storage
have no documented readable state here, so return `accepted=True`,
`confirmed=False` after transmission without fabricating cached values.
An unavailable status leaves the last known value intact.

### SR-H1000 driver API

The consumer API follows SSP v1.07.00. It exposes named methods rather than
arbitrary opcode submission. `get_*` and `browse_*` return decoded dictionaries;
setters return `CommandResult`. Binary vectors are returned as hexadecimal
strings so results and state extras remain JSON-compatible.

| Family | Methods |
|--------|---------|
| Basic controls | `set_source_power`, `set_source_mute`, `set_source_volume`, `set_source_channel` (source is `"sirius"`); `get_power_mode`, `set_power_mode`, `get_mute`, `get_gain`, `reset` |
| Channel/category selection | `tune_channel`, `browse_channel`, `tune_category`, `browse_category`, `get_current_channel` |
| Browsing and attributes | `get_channel_list`, `get_service_channel`, `get_channel_attributes`, `set_channel_attributes`, `get_category_info`, `get_channel_status_vector`, `get_category_vector`, `get_category_mode`, `set_category_mode` |
| Metadata and identity | `get_pdt`, `get_pid`, `get_sirius_id`, `get_version` |
| Audio/antenna settings | `get_tune_params`, `set_tune_params`, `get_antenna_configuration`, `set_antenna_configuration` |
| Time and monitoring | `get_time_params`, `set_time_params`, `get_time`, `get_feature_monitor`, `set_feature_monitor`, `get_status_monitor`, `set_status_monitor`, `get_status`, `get_activation_status`, `get_signal` |
| Instant replay | `get_ir_buffer_params`, `set_ir_buffer_params`, `get_ir_pause`, `set_ir_pause`, `seek_ir`, `get_ir_buffer_pdt`, `get_ir_buffer_stats`, `get_ir_fade_params`, `set_ir_fade_params`, `flush_ir_buffer` |
| Notification beep | `get_beep_profile`, `set_beep_profile`, `beep` |
| Data services | `get_data_bitrate`, `set_data_bitrate`, `get_data_filter`, `set_data_filter`, `get_data_lsi`, `get_data_membership`, `get_data_status_vector`, `get_data_text` |

**Validation and hardware restrictions**

- Channels: integers 0..223, including the Sirius ID channel 0. Direction:
  -1 (previous), 0 (direct), +1 (next). Selection includes the category/highest
  flag and overrides byte required by SSP.
- Category limits are checked against the queried category mode: normal
  0..51, restricted 0..11, truncated 0..31.
- Overrides: bits 1..3 (unsubscribed, locked, skipped). Only
  `get_channel_status_vector` may also use bit 0 (invalid). Only locked/skipped
  attributes can be changed; setting all-channel attributes writes persistent
  receiver settings.
- Gain is integral dB, not a percentage: Gen2.x -16..+5; Gen3 -76..0.
  Generation is discovered through `get_version`. Fractional and non-finite
  values are rejected rather than silently truncated.
- Power modes: 0 sleep, 1 safe shutdown (Gen3), 2 managed (selected Gen3
  hardware), 3 full. Power commands allow a 5.5-second response deadline;
  bulk attributes allow 0.8 seconds, category operations 0.4 seconds.
  `query_all()` queries power first and sends no unsupported queries in
  sleep/safe shutdown. No-tune startup is normal, not a recovery error.
- Tune and replay fades: 0..15 audio frames. Gen2 tune combinations are
  restricted to `(0, 0, True)` or `(3, even 0..14, False)`.
- Time offset: -720..720 minutes; DST is a boolean.
- Feature-monitor bits 0..5 select time, signal, current PDT, all PDT,
  all PID, and replay stats. Status-monitor bits 0..11 select SSP systems.
- Replay warning offset: 0..255 seconds; update interval: 1..255 seconds.
  `seek_ir(offset, marker_type, move_type, paused)` uses signed 16-bit offsets,
  marker type 0 seconds / 1 songs, move type -1 oldest / 0 relative / +1 live.
  `get_ir_buffer_pdt(32767)` (live), replay fades/flush, and beep require Gen3.
  Flush requires playback at live; the receiver reports an error otherwise.
- Beep profiles require eight `(amplitude, frequency, duration)` bins:
  amplitude -15..0 in 2-dB steps, frequency 0..255 in 15.625-Hz steps,
  duration 0..7 in 32-ms steps; mix ratio is 0..5.
- Data bitrate codes 0..7 select 1200, 2400, 9600, 19200, 38400, 57600,
  115200, 230400 bps on the **data port**, not the SSP control port.
  Data filters accept exactly 32 bytes; type 0 PSI / 1 LSI, modification
  0 overwrite / 1 add / 2 remove. USI: 0..1023; LSI: 0..255.
  Data-status type 0 PSI / 1 LSI / 2 USI, overrides 0..3.

This is a protocol API, not proof that every optional feature is present in
the SR-H1000's particular firmware/hardware. Known incompatible generations
are rejected locally; unsupported hardware, unavailable broadcast data, power
mode restrictions, and subscription errors raise `SSPCommandError`, preserving
its numeric `opcode` and `code`. Malformed replies raise
`ProtocolMessageError`; malformed notifications are logged without killing the
reader. Serial read/write failures and request timeouts invalidate connection
state for lifecycle recovery.

Factory provisioning, module-address/SSP-baud changes, I2S configuration,
personalization, ALC calibration, region programming, RF/debug statistics,
test operating modes, and tone/noise/impulse/diagnostic tests are deliberately
excluded from the requested consumer scope. `get_version` is included only
to identify compatibility. The CategoryInfo response table omits byte 4;
the decoder follows the listed field order without inventing an undocumented
padding byte. This layout still needs hardware confirmation.

**Observed state and completion**

Set responses containing only an error code never write the requested value
into state. Readable setters perform a Get readback and store the returned
value. A readback failure is raised explicitly, not disguised as a successful
state update. `beep` and all-channel attribute writes have no invented state.

Tune replies contain actual channel information and confirm tune execution;
they do **not** prove that audio is available. `extras["tune_completed"]`
becomes true from tune-complete status. A completion notification arriving
before the tune response is preserved. `extras["channel_valid"]` becomes false
on reset, sleep, no-tune status, or GCI/program-guide updates; the channel
number remains last-known. Check this flag as well as connection/readiness.

All seven Put messages are handled: ready, PDT, PID, time, status, signal, and
replay statistics. Channel data is kept under `extras["channels"]`, indexed by
decimal channel strings. Browsing or updates for other channels do not change
the tuned channel or its metadata. Empty/clear PDT removes obsolete text;
Latin-1 strings are decoded with strict length checks. Buffered metadata is
returned separately from live channel metadata. Channel caches are discarded
when invalidated so old channel-map data cannot be republished as fresh.

```python
driver.set_source_power("sirius", True)
driver.set_feature_monitor(0x07)  # Time, signal, and current-channel PDT
driver.set_status_monitor(0x0FFF)
driver.tune_channel(42)
info = driver.browse_channel(42, direction=1)
driver.set_source_volume("sirius", -12)
driver.set_ir_pause(True)  # Requires firmware/hardware with instant replay
driver.seek_ir(offset=-30, paused=False)
```

These methods do not expand MQTT command routing. Source field/extras events
use the existing MQTT bridge. Protocol tests use synthetic wire frames;
physical receiver compatibility has not been verified.

## Shared transaction/event runtime

Both protocol implementations now use the same runtime pattern:

    Serial transport
          │
          ▼
    dedicated reader thread
          │
          ├── matching response -> pending transaction
          │
          └── asynchronous message -> protocol event sink -> driver -> state/MQTT

The transaction mechanics are shared, but correlation remains protocol-specific:
SSP matches link ACK/NACK by sequence and serialized protocol responses by
module/opcode (the module owns its response sequence), while ISCP serializes
requests and correlates status responses by command because the RS-232 protocol
provides no transaction identifier.

For SSP, the reader also acknowledges valid incoming MSG frames immediately and
waits for PutModuleReady status=0 before the SR-H1000 driver reports itself ready.
For ISCP, the reader remains active continuously so unsolicited receiver status
changes are not lost while no command is outstanding.

## RS-232 profiles

The Onkyo workbook specifies:

    9600 8N1, no flow control

and a three-wire RS-232C connection.

The SSP specification specifies:

    57600 8N1

for the SSP serial interface.

Use a real RS-232 interface or a USB-to-RS-232 adapter. A Raspberry Pi UART
must not be connected directly to true RS-232 voltage levels.

## Configuration

The daemon is configured with a YAML file passed on the command line:

    shibboleth --config /etc/shibboleth.yaml

TX-SR706:

    receiver:
      type: tx_sr706
      serial:
        device: /dev/serial/by-id/usb-...
        baudrate: 9600            # optional (default 9600)
      reconnect:                  # optional serial backoff
        initial_delay: 1
        multiplier: 2
        max_delay: 60

    mqtt:
      host: mqtt.example
      port: 1883
      username: shibboleth
      password: "..."             # quote it; restrict file mode (chmod 600)
      base_topic: receiver
      reconnect_min_delay: 1
      reconnect_max_delay: 60

    logging:
      level: INFO
      loggers:
        shibboleth.protocol.ssp: DEBUG
        shibboleth.protocol.iscp: DEBUG

SR-H1000:

    receiver:
      type: sr_h1000
      serial:
        device: /dev/serial/by-id/usb-...
        baudrate: 57600           # optional (default 57600)

    mqtt:
      host: mqtt.example

Unknown keys are rejected, so a typo fails at startup instead of silently using
a default. Invalid configuration exits with status 2.

### Logging

`logging.level` defaults to `INFO` and accepts `DEBUG`, `INFO`, `WARNING`,
`ERROR`, or `CRITICAL`. Optional `logging.loggers` overrides named
`shibboleth` loggers and their children; logger names and levels are validated
at startup.

| Level | Events |
|-------|--------|
| INFO | Application and connection lifecycle, readiness, command outcomes, tune completion, reconnect snapshot summaries |
| WARNING | Recoverable connection failures, rejected commands, malformed/checksum-invalid frames, exhausted protocol retries |
| ERROR | Unexpected reader/callback failures, failed subscriptions/publications, confirmed commands whose state readback failed |
| CRITICAL | Fatal lifecycle-runner failures |
| DEBUG | Decoded commands/status, ACK/NACK/retry attempts, response matching, duplicate suppression, resynchronization, transaction timings, state field names and publication queue status |

For protocol diagnosis without application DEBUG noise:

```yaml
logging:
  level: INFO
  loggers:
    shibboleth.protocol.ssp: DEBUG
    shibboleth.protocol.iscp: DEBUG
    shibboleth.mqtt.paho: WARNING
```

Wire loggers (`shibboleth.protocol.ssp.wire` and
`shibboleth.protocol.iscp.wire`) default to `WARNING`, even when the general
level is DEBUG. Explicitly set either to DEBUG to enable bounded (64-byte)
hex dumps of safe outgoing commands/link replies. Received payloads and
unknown/sensitive command parameters are redacted; decoded public control
values are available at protocol DEBUG. Credentials, command payload text,
and full state/metadata snapshots are not logged. Serial reads are not logged
byte by byte.

The standalone CLI uses a thread-safe `QueueHandler`/`QueueListener`, so
console I/O runs on a logging thread rather than the serial reader or Paho
callback. Records retain the originating thread name. The logging queue is
unbounded to avoid silently dropping diagnostic records; sustained DEBUG
output therefore requires an output sink that can keep up. Shutdown drains
the queue after application workers stop and restores logger settings.
Existing handlers supplied by an embedding application are preserved; such
applications are responsible for their own handler performance.

Retry counters and connection-log context are captured under locks; repeated
serial/MQTT connection failures are summarized at attempts 1, 2, 4, 8, ...
with intervening failures at DEBUG. Each protocol transaction has local
timing/context rather than shared mutable diagnostic state. MQTT logs
distinguish queued publications and QoS-0 network transmission from broker
acknowledgement or downstream delivery.

### MQTT behaviour

- **Commands** are published to `<base>/<zone>/<field>/set` and
  `<base>/sources/<source>/<field>/set`. Payloads are validated (booleans:
  `on/off/true/false/1/0`; finite numbers; short alphanumeric source tokens).
  Retained `/set` messages are ignored so a stale command is never replayed.
- **Errors**: any rejected or failed command is published (non-retained) to
  `<base>/errors` as `{"topic": "<base>/main/volume/set", "error": "..."}`.
  Out-of-range messages come from the driver, and commands sent while the
  receiver is disconnected are rejected with `receiver is not connected`.
- **State** is published retained to `.../state` topics using plain values
  (`on`, not `PowerState.ON`).
- **`<base>/connection`** (retained) carries the serial lifecycle state;
  anything other than `operational` means the retained values are last-known.
- **`<base>/availability`** is `online` while the daemon is connected to the
  broker; the broker publishes `offline` via last-will if it dies.
- **Broker recovery**: the daemon starts even if the broker is down, retries
  with exponential backoff (`reconnect_min_delay`..`reconnect_max_delay`),
  keeps retrying on authentication failure (logged), and after every
  reconnect resubscribes and republishes a full state snapshot.

## Design principle

Do not force ISCP to imitate SSP.

SSP has a binary link layer with framing, sequence numbers, checksums,
acknowledgements, and retransmission. ISCP is an ASCII command/status stream
with questions and unsolicited notifications. The common abstraction is the
receiver semantic API, not the wire protocol.


The project deliberately starts with the contractual layers before adding
device-specific behavior.

Implemented:

* Generic serial transport contract and pyserial implementation.
* Normalized zone/state/capability data model, including independent source
  devices that may be selected by multiple zones.
* Receiver-driver contract.
* Protocol contract.
* ISCP stream parser and command builder, with a continuous reader, serialized
  request transactions, 50-ms response timeout, and unsolicited notification
  dispatch.
* SSP frame builder/parser, specification-correct byte stuffing, checksum,
  ACK/NACK handling, 100-ms link timeout, up to three retransmissions,
  duplicate-message suppression, and asynchronous Put-message dispatch.
* TX-SR706 driver for the common Main and Zone 2 controls:
  power, mute, volume, source, tuner frequency, preset, and listening mode
  where the workbook documents those controls for the TX-SR706.
* SR-H1000 driver for the SSP power, mute, gain, and channel controls for
  which the SSP specification supplies the required opcodes. The SR-H1000 is
  modeled as the independent `sirius` source, not as a Main-zone device; the
  same source can therefore be selected by Main and Zone 2 independently on
  a receiver such as the TX-SR706.

The MQTT adapter is intentionally kept thin. It maps normalized commands and
state to MQTT topics; it does not know receiver-specific command strings.

## Shared transaction/event runtime

Both protocol implementations now use the same runtime pattern:

    Serial transport
          │
          ▼
    dedicated reader thread
          │
          ├── matching response -> pending transaction
          │
          └── asynchronous message -> protocol event sink -> driver -> state/MQTT

The transaction mechanics are shared, but correlation remains protocol-specific:
SSP uses its sequence number and link ACK/NACK exchange, while ISCP serializes
requests and correlates status responses by command because the RS-232 protocol
provides no transaction identifier.

For SSP, the reader also acknowledges valid incoming MSG frames immediately and
waits for PutModuleReady status=0 before the SR-H1000 driver reports itself ready.
For ISCP, the reader remains active continuously so unsolicited receiver status
changes are not lost while no command is outstanding.

## RS-232 profiles

The Onkyo workbook specifies:

    9600 8N1, no flow control

and a three-wire RS-232C connection.

The SSP specification specifies:

    57600 8N1

for the SSP serial interface.

Use a real RS-232 interface or a USB-to-RS-232 adapter. A Raspberry Pi UART
must not be connected directly to true RS-232 voltage levels.

## Design principle

Do not force ISCP to imitate SSP.

SSP has a binary link layer with framing, sequence numbers, checksums,
acknowledgements, and retransmission. ISCP is an ASCII command/status stream
with questions and unsolicited notifications. The common abstraction is the
receiver semantic API, not the wire protocol.
