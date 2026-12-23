# Onkyo TX-SR706 driver reference

[README](README.md) | [Shared technical reference](REFERENCE.md) |
[Driver implementation](src/shibboleth/receiver/tx_sr706.py)

This documents the implemented `TXSR706Driver` Python API, not every command
available on other Onkyo models. Physical receiver compatibility still needs
hardware testing.

## Connection and conventions

- Configuration type: `tx_sr706`; default serial profile: 9600 baud, 8N1,
  no flow control. Use a true RS-232 interface.
- Import: `from shibboleth.receiver.tx_sr706 import TXSR706Driver`.
- Constructor: `TXSR706Driver(transport, event_sink=None, *, response_timeout=0.5)`. The transport
  implements the shared `SerialTransport` contract.
- `zone` is exactly `"main"` or `"zone2"`. Methods without a zone argument
  operate on Main.
- `direction` is exactly `"up"` or `"down"`.
- Power, mute, memory-lock, and Re-EQ arguments are Python booleans.
- Input and listening-mode codes are strings, not integers. These two setters
  uppercase codes; other named choices are case-sensitive.

For normal use, let `ReceiverApplication` manage the transport, initialization,
refresh, recovery, and shutdown. Access its driver as `app.driver`.
See [embedding in Python](REFERENCE.md#embedding-in-python).

## Results, confirmation, and errors

Control methods return `CommandResult`:

| Field | Meaning |
|-------|---------|
| `accepted` | The command was transmitted |
| `confirmed` | A matching successful receiver status was received |
| `state_changed` | Applying that response changed a modeled value |
| `message` | Command detail or an unavailable-status explanation |

Relative controls match the returned status rather than expecting the receiver
to echo `UP`, `DOWN`, or `TG`. Requested values never become observed state
without device feedback.

Action-only commands (`store_preset`, `calibrate_speakers`, `setup_operation`,
`set_memory_lock`) return `accepted=True`, `confirmed=False` after sending.
They have no modeled readable result.

A control response of `N/A` returns an accepted but unconfirmed result and
preserves last-known state. Queries return the `ISCPMessage`, including `N/A`,
without fabricating a value. Invalid arguments raise `ValueError`; malformed
status raises `ProtocolMessageError`. Transport/protocol failures propagate
and trigger connection invalidation through the protocol error path.

## Zone controls

### Standby and wake

Hardware testing shows that after both zones have been off for a few seconds,
the receiver stops answering power queries. It still accepts power and input
selection (`PWR`, `ZPW`, `SLI`, `SLZ`); power-on and input selection can wake the
corresponding zone.

The driver enters `standby` when both zones report off. It keeps the serial
reader and MQTT power/input controls available, but sets `ready=False`:
cached volume, input, and other values are last-known, not freshly confirmed.
It periodically probes both zones within the health-check timeout to detect
remote/front-panel wake, without sending any command that would power a zone on.
An observed wake starts an initialization epoch and refreshes state before
returning to `operational`. Off-zone controls are not queried during refresh;
when only Zone 2 is on, health checks use `ZPW QSTN`.

If initial power queries are silent and neither zone is known to be on, startup
also waits in `standby` so MQTT can wake the receiver. This is a possible-standby
condition, **not proof that the receiver is present or off**: power stays unknown
or last-known until a response arrives. Silent standby cannot distinguish an
unpowered receiver from one awaiting wake. USB/serial I/O failures still trigger
normal recovery; silence while a zone is known to be on remains a health failure.

All methods in this table support both zones. Queries take only `zone`,
except for the optional timeout on `query_power`.

| Python methods | Parameters and behavior | Main / Zone 2 ISCP |
|----------------|-------------------------|-------------------|
| `set_power(zone, on)`; `query_power(zone, *, timeout=None)` | Boolean; on=`01`, off=`00`; omitted timeout uses the configured driver response timeout | `PWR` / `ZPW` |
| `set_mute(zone, muted)`; `toggle_mute(zone)`; `query_mute(zone)` | Boolean; toggle sends `TG` | `AMT` / `ZMT` |
| `set_volume(zone, value)`; `step_volume(zone, direction)`; `query_volume(zone)` | Number 0..100, rounded with Python `round()` to an integer, encoded as hex `00`..`64`; not a dB value | `MVL` / `ZVL` |
| `set_source(zone, source)`; `query_source(zone)` | Input code from the list below | `SLI` / `SLZ` |
| `set_tuner_frequency(zone, frequency)`; `step_tuner_frequency(zone, direction)`; `query_tuner_frequency(zone)` | Exactly five decimal digits as a string; FM MHz × 100, AM kHz, or satellite channel | `TUN` / `TUZ` |
| `set_preset(zone, preset)`; `step_preset(zone, direction)`; `query_preset(zone)` | Integer preset 1..40, encoded as hex | `PRS` / `PRZ` |

Supported input codes:

- Main: `00`, `01`, `02`, `03`, `10`, `20`, `22`, `23`, `24`, `25`,
  `26`, `30`, `31`, `32`.
- Zone 2: the Main list without `30`, plus `7F` (off) and `80` (follow Main).
- `31` is XM. Satellite selectors require the corresponding model/accessory.
  Other input labels and physical audio routing should be checked against the
  receiver installation; the API takes codes, not names such as `sirius`.

## Main-only controls

Zero-argument queries shown below return the current device status.
`step_*` uses `direction="up"` or `"down"`.

| Python methods | Accepted parameters | ISCP |
|----------------|---------------------|------|
| `step_source(direction)` | Main input stepping only | `SLI` |
| `store_preset(preset)` | Integer 1..40; action-only preset storage | `PRM` |
| `set_listening_mode(mode)`; `step_listening_mode(direction)`; `cycle_listening_mode(category)`; `query_listening_mode()` | Mode code below; category=`movie`, `music`, `game` | `LMD` |
| `set_sleep(minutes)`; `cycle_sleep()`; `query_sleep()` | Integer 1..90 minutes; `None` sends `OFF`; cycle sends `UP` | `SLP` |
| `calibrate_speakers(action)` | `test`, `select_channel`, `up`, `down`; action-only | `SLC` |
| `set_subwoofer_level(decibels)`; `step_subwoofer_level(direction)`; `query_subwoofer_level()` | Integer −15..12 dB | `SWL` |
| `set_center_level(decibels)`; `step_center_level(direction)`; `query_center_level()` | Integer −12..12 dB | `CTL` |
| `set_display_mode(mode)`; `cycle_display_mode()`; `query_display_mode()` | `default`, `audio_format`; cycle sends `TG` | `DIF` |
| `set_dimmer(level)`; `cycle_dimmer()`; `query_dimmer()` | `bright`, `dim`, `dark`, `bright_led_off` | `DIM` |
| `setup_operation(action)` | `menu`, `up`, `down`, `left`, `right`, `enter`, `exit`, `audio`, `video`; action-only | `OSD` |
| `set_memory_lock(locked)` | Boolean; sends `LOCK` or `UNLK`; action-only | `MEM` |
| `set_audio_selector(selector)`; `cycle_audio_selector()`; `query_audio_selector()` | `auto`, `analog` | `SLA` |
| `set_resolution(resolution)`; `cycle_resolution()`; `query_resolution()` | `through`, `auto`, `480p`, `720p`, `1080i`, `1080p` | `RES` |
| `set_late_night(level)`; `cycle_late_night()`; `query_late_night()` | `off`, `low`, `high`, `auto`; depends on Dolby input format | `LTN` |
| `set_re_eq(enabled)`; `toggle_re_eq()`; `query_re_eq()` | Boolean | `RAS` |
| `set_xm_channel(channel)`; `step_xm_channel(direction)`; `query_xm_channel()` | Integer 0..255, encoded as three decimal digits | `XCH` |
| `step_xm_category(direction)`; `query_xm_category()` | Relative category stepping | `XCT` |
| `query_xm_channel_name()` | No parameters | `XCN` |
| `query_xm_artist()` | No parameters | `XAT` |
| `query_xm_title()` | No parameters | `XTI` |

Supported listening-mode codes:

```text
00 01 02 04 07 08 09 0A 0B 0C 0D 0F 11 13
40 41 42 43 44 45 50 51 52
80 81 82 83 84 85 86 89 8A 8B 8C
```

Only these codes are accepted. Availability depends on the receiver's current
signal and speaker configuration; local validation does not guarantee that
the receiver can apply a mode.

## Queries and runtime integration

| Method | Behavior |
|--------|----------|
| `query(command, zone, *, timeout=None)` | Sends `QSTN` for a supported command in the selected zone; returns an `ISCPMessage` and applies its status; omitted timeout uses the configured driver response timeout |
| `query_all()` | Queries all zone fields, then sleep, speaker levels, display, dimmer, audio selector, resolution, late night, and Re-EQ; queries XM fields only if Main source is `31`; returns `None` |
| `health_check(timeout)` | Bounded Main power query; returns `None` on success |
| `start()` / `stop()` | Start/stop protocol I/O; stop invalidates connection/readiness |
| `apply_message(message, zone_hint=None)` | Integration hook for an `ISCPMessage`; returns whether applying recognized status changed state; normally called by the protocol reader |

Generic `query` accepts only codes listed in the zone and Main-only tables
that have queries. Action-only codes are not queryable. An `ISCPMessage`
contains `unit_type`, `command`, and `parameter`; it also exposes
`is_question`. The default response timeout is 0.5 seconds, configurable through
YAML `receiver.response_timeout` or the driver constructor. Normal commands
and queries receive this full response budget after writing; waiting for another
transaction is separately bounded by the same timeout. Explicit query timeouts
override the response/lock budgets for that query only. Health checks instead
share a total lock/response deadline and use the health-check timeout.

`start()` alone does not mark the state ready. The lifecycle manager finishes
initialization after refreshing the current epoch. Observing an OFF-to-ON
power transition starts another epoch.

## Observed state

Read `driver.state.zones["main"]` or `driver.state.zones["zone2"]`.
Snapshots are detached from driver-owned state.

| Field | Representation |
|-------|----------------|
| `power` | `PowerState.ON`, `OFF`, or initial `UNKNOWN` |
| `mute` | `MuteState.MUTED`, `UNMUTED`, or initial `UNKNOWN` |
| `volume` | Returned numeric integer level, represented as a float |
| `source` | Raw input-code string |
| `tuner_frequency` | Raw five-digit string |
| `preset` | Integer decoded from hex |
| `listening_mode` | Raw mode-code string; Main only |

Main `extras` contains these observed fields:

| Keys | Representation |
|------|----------------|
| `sleep_minutes` | Integer; 0 means disabled |
| `subwoofer_level`, `center_level` | Signed integer dB |
| `display_mode`, `dimmer`, `audio_selector`, `resolution`, `late_night` | Named choices from the control tables |
| `re_eq` | Boolean |
| `xm_channel` | Integer |
| `xm_category`, `xm_channel_name`, `xm_artist`, `xm_title` | Receiver strings |

Values are last-known whenever the parent `connected` or `ready` flag is
false. Unknown/unavailable responses do not replace them with requested values.

## MQTT subset and examples

Zone `power`, `mute`, `volume`, `volume_step` (`up`/`down`), `source`,
`tuner_frequency`, and `preset`
setters are routed from MQTT.
All observed fields/extras can flow through the existing state bridge, but
there are no MQTT endpoints for calibration, preset storage, listening modes, or
other advanced Python methods.

```sh
mosquitto_pub -h mqtt.local -t home/onkyo/main/volume/set -m 20
mosquitto_pub -h mqtt.local -t home/onkyo/zone2/source/set -m 80
mosquitto_pub -h mqtt.local -t home/onkyo/main/source/set -m 24
mosquitto_pub -h mqtt.local -t home/onkyo/main/tuner_frequency/set -m 10055
mosquitto_pub -h mqtt.local -t home/onkyo/zone2/preset/set -m 3
```

With an operational `ReceiverApplication`:

```python
driver = app.driver
driver.set_tuner_frequency("main", "10055")
driver.set_preset("zone2", 3)
result = driver.set_sleep(30)
status = driver.query_sleep()
print(result.confirmed, status.parameter)
```

## Deliberate exclusions

The driver does not expose unsupported model columns/parameters: speaker
A/B/layout, tone, Zone 2 balance/listening modes/input stepping, network/USB,
HDMI output selection, Audyssey, A/V sync, 1-dB volume stepping, digit-by-digit
direct tuning, memory store/recall, or newer setup keys. Preset storage via
`store_preset` is supported and is distinct from general memory store/recall.
