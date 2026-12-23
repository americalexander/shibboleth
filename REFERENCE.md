# shibboleth technical reference

This reference supplements the [README](README.md). It describes the runtime
architecture, configuration and MQTT details, logging, and the full Python
driver APIs.

## Contents

- [Architecture](#architecture)
- [Connection lifecycle and recovery](#connection-lifecycle-and-recovery)
- [State model](#state-model)
- [Configuration reference](#configuration-reference)
- [MQTT reference](#mqtt-reference)
- [Logging](#logging)
- [Embedding in Python](#embedding-in-python)
- [Driver APIs](#driver-apis)

## Architecture

The architectural rule is:

    MQTT -> normalized receiver contract -> device driver
         -> protocol implementation -> generic serial transport

MQTT and the normalized receiver state model do not contain SSP or ISCP
syntax. Do not force ISCP to imitate SSP: SSP has a binary link layer with
framing, sequence numbers, checksums, acknowledgments, and retransmission,
while ISCP is an ASCII command/status stream with queries and unsolicited
notifications. The common abstraction is the receiver semantic API, not the
wire protocol.

### Shared transaction/event runtime

Both protocol implementations use the same runtime pattern:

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

For SSP, the reader also acknowledges valid incoming MSG frames immediately.
PutModuleReady status=0 marks the protocol epoch queryable, but the SR-H1000
state remains unready (and all values last-known) until the lifecycle manager
completes a state refresh for that same epoch. For ISCP, the reader remains
active continuously so unsolicited receiver status changes are not lost while
no command is outstanding.

### RS-232 profiles

The Onkyo workbook specifies:

    9600 8N1, no flow control

and a three-wire RS-232C connection.

The SSP specification specifies:

    57600 8N1

for the SSP serial interface.

Use a real RS-232 interface or a USB-to-RS-232 adapter. A Raspberry Pi UART
must not be connected directly to true RS-232 voltage levels.

## Connection lifecycle and recovery

`ReceiverApplication` uses `ManagedReceiverDriver` to run the serial
connection state machine on a background thread:

```
DISCONNECTED -> OPENING_SERIAL -> PROTOCOL_INIT -> WAITING_READY
             -> QUERY_STATE -> OPERATIONAL

failure in any phase -> BACKOFF -> RECONNECT -> OPENING_SERIAL
reset/wake while OPERATIONAL -> WAITING_READY or QUERY_STATE
TX-SR706 both zones off (or silent startup) -> STANDBY -> QUERY_STATE on wake
```

The default reconnect delays are 1, 2, 4, 8, 16, 32, then 60 seconds for
each later attempt. Configure `initial_delay`, `multiplier`, and `max_delay`
under `receiver.reconnect`.

`WAITING_READY` allows up to 45 seconds for protocol readiness. The TX-SR706
is ready after its reader starts. The SR-H1000 must send `PutModuleReady`
with status 0; if the daemon attaches to a radio that already sent it, the wait
times out and the daemon retries. Power-cycle the radio after starting the
daemon if this happens.

Each reset or wake starts a new initialization epoch. State stays unready
until the lifecycle manager refreshes state for that same epoch.

### State machine details

| State | Purpose |
|-------|---------|
| `DISCONNECTED` | Initial state; request serial opening |
| `OPENING_SERIAL` | Attempt to open serial port (retry on failure) |
| `PROTOCOL_INIT` | Start driver protocol layer |
| `WAITING_READY` | Wait for device readiness (e.g., SSP PutModuleReady) |
| `QUERY_STATE` | Refresh device state for the current initialization epoch |
| `OPERATIONAL` | Device is healthy; monitor for connection loss |
| `STANDBY` | TX-SR706 awaiting wake; power/input commands available, cached values not fresh |
| `BACKOFF` | Wait before reconnection attempt |
| `RECONNECT` | Close old connection and retry |

While operational, the manager periodically sends a bounded protocol query
(`PWR` or `ZPW` for an active TX-SR706 zone, power status for SR-H1000). A timeout or expired
inactivity window invalidates connection/readiness immediately, preserves the
last-known values, and enters the normal reconnect backoff. This detects a
silent receiver even when the USB serial port remains open.

The TX-SR706 is an exception when both zones report off: queries become silent
in deep standby. The manager keeps the port open in `standby`, with
`connected=True`, `ready=False`, and only power/input MQTT commands enabled.
Periodic, bounded power probes detect a remote wake; silence is not counted as
a successful health check, and the normal freshness deadline does not cause a
reconnect loop in this state. Startup with silent power queries and no known-on
zone also waits here without inferring power state or receiver presence.
A confirmed wake triggers a refresh; serial I/O errors still trigger recovery.
See [TX-SR706 standby behavior](TX-SR706.md#standby-and-wake).

Health checks default to a 30-second interval, a 2-second response timeout,
and a 120-second maximum freshness age. Configure them under
`receiver.health_check`; `inactivity_timeout` must exceed `interval`.

### Recovery scenarios

| Failure | Detection | Recovery |
|---------|-----------|----------|
| USB serial device disappears | Reader or write I/O error | Invalidate state, back off, reopen the port |
| USB adapter is briefly unavailable | Open fails in `OPENING_SERIAL` | Back off until the port can be opened |
| Active receiver is silent while the port stays open | Health-check timeout or inactivity window | Invalidate state, back off, reconnect |
| TX-SR706 both zones off, or silent startup with no known-on zone | Power status or initial query timeout | Wait in `standby`; allow power/input commands without claiming fresh state |
| Receiver resets or wakes | New initialization epoch | Wait for readiness if needed, then refresh state |

The daemon does not need a process restart for these failures. Unexpected
death of the lifecycle worker is different: the CLI exits nonzero so a
process supervisor can restart it.

Shutdown stops the driver and closes the transport before joining the
lifecycle thread. If the thread is still active after 5 seconds, shutdown
retries once and fails after 10 seconds total.

## State model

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
- State is marked last-known as soon as connection loss, a failed health
  check, shutdown, or a new reset/wake epoch is detected

### CommandResult semantics

```python
@dataclass(frozen=True)
class CommandResult:
    accepted: bool             # Command was successfully transmitted
    message: str = ""          # Human-readable detail
    confirmed: bool = False    # Device supplied a successful response
    state_changed: bool = False  # A device response or update changed state
```

SSP commands are confirmed by the module's protocol response. ISCP commands
are confirmed by matching receiver status. Commands with no readable status,
such as calibration or setup keys, can be accepted without being confirmed.
Requested values are never written to state; only device responses, queries,
and unsolicited updates change it.

### State invalidation

Invalidation sets `connected=False` and `ready=False` while keeping zone and
source values. Consumers must check both flags before treating values as
current. Over MQTT, the equivalent check is `<base>/connection == operational`.

### State convergence

State becomes device-confirmed through:

1. Command responses, such as an SSP set-power response.
2. Query responses, such as ISCP `PWRQSTN` or SSP GetPower.
3. Unsolicited device updates, such as ISCP status messages or SSP Put messages.

The source of truth is always information sent by the device.

## Configuration reference

The daemon reads one YAML file:

    shibboleth --config /etc/shibboleth.yaml

Top-level sections are `receiver`, `mqtt`, and optional `logging`. Unknown
keys are rejected, so typos fail at startup. Invalid configuration exits with
status 2.

| Key | Required | Default | Notes |
|-----|----------|---------|-------|
| `receiver.type` | yes | | `tx_sr706` or `sr_h1000` |
| `receiver.serial.device` | yes | | Serial device, such as `/dev/serial/by-id/...` or `COM3` |
| `receiver.serial.baudrate` | no | 9600 for `tx_sr706`; 57600 for `sr_h1000` | Positive integer |
| `receiver.response_timeout` | no | 0.5 | TX-SR706 only; finite positive seconds for startup/ordinary ISCP responses, starting after transmission |
| `receiver.reconnect.initial_delay` | no | 1 | Seconds; greater than 0 |
| `receiver.reconnect.multiplier` | no | 2 | At least 1 |
| `receiver.reconnect.max_delay` | no | 60 | Seconds; at least `initial_delay` |
| `receiver.health_check.interval` | no | 30 | Seconds between bounded queries |
| `receiver.health_check.timeout` | no | 2 | Seconds allowed for each health query |
| `receiver.health_check.inactivity_timeout` | no | 120 | Maximum freshness age; greater than `interval` |
| `mqtt.host` | yes | | Broker host name or address |
| `mqtt.port` | no | 1883 | 1..65535 |
| `mqtt.username` | no | | String |
| `mqtt.password` | no | | Quote it in YAML; protect the file (`chmod 600`) |
| `mqtt.base_topic` | no | `receiver` | No `+`, `#`, or leading/trailing `/` |
| `mqtt.reconnect_min_delay` | no | 1 | Seconds; greater than 0 |
| `mqtt.reconnect_max_delay` | no | 60 | Seconds; at least the minimum |
| `logging.level` | no | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL` |
| `logging.loggers` | no | | Per-logger levels for `shibboleth` loggers |

Complete example:

```yaml
receiver:
  type: tx_sr706
  response_timeout: 0.5
  serial:
    device: /dev/serial/by-id/usb-...
    baudrate: 9600
  reconnect:
    initial_delay: 1
    multiplier: 2
    max_delay: 60
  health_check:
    interval: 30
    timeout: 2
    inactivity_timeout: 120

mqtt:
  host: mqtt.example
  port: 1883
  username: shibboleth
  password: "..."
  base_topic: receiver
  reconnect_min_delay: 1
  reconnect_max_delay: 60

logging:
  level: INFO
  loggers:
    shibboleth.protocol.iscp: DEBUG
```

ISCP waits for transaction ownership for at most the response timeout, then
uses a fresh response budget after writing. Serial writes use a 1-second
write timeout; they do not perform an unbounded output-buffer drain.
Concurrent serial reads do not hold the write lock. Close prevents new I/O,
waits for active read/write operations, and serializes reopening.

Health checks retain a shared lock/response deadline from
`receiver.health_check.timeout`; they do not inherit `receiver.response_timeout`.
An in-progress serial write remains subject to its transport timeout and cannot
be forcibly interrupted by the protocol deadline.

## MQTT reference

In the tables below, `<base>` is `mqtt.base_topic`.

### Status topics

| Topic | Retained | Payload |
|-------|----------|---------|
| `<base>/availability` | yes | `online` while connected to the broker; `offline` by last will |
| `<base>/connection` | yes | Lifecycle state, such as `waiting_ready`, `operational`, or `backoff` |
| `<base>/errors` | no | JSON: `{"topic": "<set topic>", "error": "<message>"}` |

Only `<base>/connection == operational` means retained state values are
current. Any other value means they are last-known.

### Command topics

| Topic | Payload | Supported by |
|-------|---------|--------------|
| `<base>/<zone>/power/set` | `on`, `off`, `true`, `false`, `1`, `0` | TX-SR706 `main`, `zone2` |
| `<base>/<zone>/mute/set` | Boolean, as above | TX-SR706 `main`, `zone2` |
| `<base>/<zone>/volume/set` | Number 0..100 | TX-SR706 `main`, `zone2` |
| `<base>/<zone>/volume_step/set` | `up` or `down`; one receiver volume step; no state topic | TX-SR706 `main`, `zone2` |
| `<base>/<zone>/source/set` | Workbook input code, such as `10` or `31` | TX-SR706 `main`, `zone2` |
| `<base>/<zone>/tuner_frequency/set` | Exactly five decimal digits; e.g. `10055` for FM 100.55 MHz or `00530` for AM 530 kHz | TX-SR706 `main`, `zone2` |
| `<base>/<zone>/preset/set` | Integer 1..40; recalls an existing preset | TX-SR706 `main`, `zone2` |
| `<base>/sources/sirius/power/set` | Boolean | SR-H1000 |
| `<base>/sources/sirius/mute/set` | Boolean | SR-H1000 |
| `<base>/sources/sirius/volume/set` | Integer gain in dB; range depends on generation | SR-H1000 |
| `<base>/sources/sirius/channel/set` | Integer channel 0..223 | SR-H1000 |

Command payloads are limited to 256 bytes and must be UTF-8. Retained `/set`
messages are ignored so a stale command is never replayed. Commands are
rejected with `receiver is not connected` unless driver state is both connected
and ready. Malformed, unsupported,
out-of-range, and device-rejected commands are reported on `<base>/errors`;
exceptions do not escape the MQTT callback. Advanced driver methods are not
available over MQTT.

Select the appropriate tuner input before setting a frequency or recalling a
preset. Tuning does not implicitly change the input or store a station.
The physical tuner is shared between Main and Zone 2.

The TX-SR706 sends no status reply to `TUN`/`TUZ`/`PRS`/`PRZ` commands and does
not announce changes made from the remote. The driver sends the command and then
confirms it by querying (`QSTN`), which the receiver does answer. A readback
that differs from the request (for example a frequency snapped to the tuning
grid) or that times out leaves the command accepted but unconfirmed. Changes made
at the front panel or remote are only seen on the next query or refresh.

### State topics

| Topic | Notes |
|-------|-------|
| `<base>/<zone>/<field>/state` | TX-SR706 fields: `power`, `mute`, `volume`, `source`, `tuner_frequency`, `preset`, `listening_mode` |
| `<base>/<zone>/extras/<name>/state` | Additional TX-SR706 observations, such as `sleep_minutes` or `xm_artist` |
| `<base>/sources/sirius/<field>/state` | SR-H1000 fields: `power`, `mute`, `volume`, `channel` |
| `<base>/sources/sirius/extras/<name>/state` | SR-H1000 metadata, status, and settings |

State topics are retained and published at QoS 0. Enum values use their
plain value, such as `on` or `muted`. Other values use Python `str()`: booleans
are `True` or `False`, and dictionaries or lists use Python representation,
not JSON. Unknown fields are omitted from reconnect snapshots.

### Broker recovery

The daemon starts even if the broker is unavailable. It retries with
exponential backoff between `reconnect_min_delay` and `reconnect_max_delay`,
including after authentication failures. After every reconnect, it
resubscribes and republishes availability, connection state, and a full
retained state snapshot.

## Logging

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
acknowledgment or downstream delivery.

## Embedding in Python

The CLI is the normal entry point. Applications can construct the same
runtime directly:

```python
from shibboleth.app import AppConfig, ReceiverApplication
from shibboleth.lifecycle import BackoffConfig, ConnectionState
from shibboleth.mqtt import MQTTConfig
from shibboleth.transport import SerialConfig

config = AppConfig(
    receiver_type="sr_h1000",
    serial=SerialConfig(device="/dev/serial/by-id/usb-...", baudrate=57600),
    mqtt=MQTTConfig(host="mqtt.example"),
    backoff=BackoffConfig(initial_delay=1.0, multiplier=2.0, max_delay=60.0),
)

app = ReceiverApplication(config)


def on_state_change(state: ConnectionState) -> None:
    if state == ConnectionState.BACKOFF:
        print(f"retrying in {app.lifecycle.get_backoff_delay()} seconds")


app.lifecycle.add_state_listener(on_state_change)
app.start()  # Serial lifecycle and MQTT run on background threads.
try:
    ...
finally:
    app.stop()
```

## Driver APIs

Detailed method signatures, parameter ranges, wire command mappings, returned
data, and device-specific limitations:

- [TX-SR706 driver reference](TX-SR706.md)
- [SR-H1000 driver reference](SR-H1000.md)

The sections below provide a shorter overview.

### Implementation summary

* Serial transport: pyserial implementation behind a generic transport
  contract.
* ISCP: stream parser and command builder, continuous reader, serialized
  requests, configurable response timeout (0.5 seconds by default), and
  unsolicited status dispatch.
* SSP: frame builder and parser, byte stuffing, checksum, ACK/NACK handling,
  100-ms link timeout, up to three retransmissions, duplicate suppression,
  and asynchronous Put-message dispatch.
* TX-SR706: Main and Zone 2 commands from the supplied workbook, including
  queries, relative controls, calibration, display/setup operations, tuner
  presets, and XM metadata.
* SR-H1000: SSP consumer controls, channel/category browsing, metadata,
  time, monitoring, instant replay, and data services. It is modeled as the
  independent `sirius` source, not as a zone.

The MQTT adapter maps normalized commands and state to topics. It does not
know receiver-specific command strings.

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

All listed controls are available through the Python driver API. MQTT exposes
zone power, mute, volume, source, frequency tuning, and preset recall; other
controls remain Python-only. Additional observed values are emitted as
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
- Beep profiles require eight `(amplitude, frequency, duration)` bins.
  These are integer codes: amplitude -15..0 with 2-dB steps per code,
  frequency 0..255 with 15.625-Hz steps, duration 0..7 with 32-ms steps;
  mix ratio is 0..5.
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

Feature/status monitor selections and data filters set through these methods
are retained as desired configuration in the running driver and reapplied
during the state refresh after an SR-H1000 reset or wake. This desired
configuration is in-memory only and is not restored after a daemon restart.

These methods do not expand MQTT command routing. Source field/extras events
use the existing MQTT bridge. Protocol tests use synthetic wire frames;
physical receiver compatibility has not been verified.
