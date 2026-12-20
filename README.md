# shibboleth

`shibboleth` lets a Raspberry Pi control and monitor audio equipment over
RS-232, then exposes that equipment on the local network through MQTT.

It currently supports:

| Device | Protocol | Configuration `type` | Default serial settings |
|--------|----------|----------------------|-------------------------|
| Onkyo TX-SR706 receiver | Onkyo ISCP | `tx_sr706` | 9600 8N1 |
| Polk Audio SR-H1000 Sirius radio | Sirius Standard Protocol (SSP) | `sr_h1000` | 57600 8N1 |

Each running `shibboleth` process manages one serial device. To manage both
devices, run two processes with different serial ports and MQTT topic
prefixes.

```text
MQTT client  <->  MQTT broker  <->  shibboleth  <->  (USB-to-)RS-232  <->  receiver
```

## Project status

The software is ready for **supervised hardware testing**. It is not yet
field-proven for unattended deployment.

What is in place:

- Recovery from serial, receiver, and MQTT broker failures without restarting
  the process.
- Device-confirmed state: requested values are not published as if they were
  current.
- MQTT command validation and structured error reporting.
- Driver coverage of the supplied TX-SR706 command workbook and SR-H1000 SSP
  consumer protocol.
- Automated tests that use synthetic protocol frames.

Before unattended use:

- Verify each command and status message against the real devices.
- Document which TX-SR706 input receives audio from the SR-H1000.
- Confirm SR-H1000 behavior when `shibboleth` attaches to a radio that is
  already running. The daemon currently waits for the radio's ready message;
  power-cycling the radio after starting the daemon is the reliable path.
- Add a systemd unit and Pi provisioning steps to the repository. The
  `deploy/systemd` directory is currently empty.

## Before you begin

You need:

- Python 3.11 or newer.
- An MQTT broker, such as Mosquitto.
- A USB-to-RS-232 adapter or another true RS-232 interface for each device.
- MQTT client tools for testing, such as `mosquitto_pub` and `mosquitto_sub`.

> **Warning:** Do not connect a Raspberry Pi UART pin directly to an RS-232
> port. RS-232 voltages can damage the Pi.

## Install

With [uv](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/americalexander/shibboleth.git
cd shibboleth
uv sync
```

Without uv:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

## Configure

Create a YAML file for one device. Use stable Linux device paths from
`/dev/serial/by-id/` so the configuration survives USB re-enumeration.

```sh
ls -l /dev/serial/by-id/
```

On Windows, list ports with:

```powershell
.\.venv\Scripts\python.exe -m serial.tools.list_ports
```

### TX-SR706

```yaml
receiver:
  type: tx_sr706
  response_timeout: 0.5  # Optional ISCP response wait in seconds
  serial:
    device: /dev/serial/by-id/usb-REPLACE-ME

mqtt:
  host: mqtt.local
  base_topic: home/onkyo
```

### SR-H1000

```yaml
receiver:
  type: sr_h1000
  serial:
    device: /dev/serial/by-id/usb-REPLACE-ME

mqtt:
  host: mqtt.local
  base_topic: home/sirius
```

Add `username` and `password` under `mqtt` if your broker requires them.
Quote the password and make the file readable only by the service account.

Unknown keys are rejected. See the
[configuration reference](REFERENCE.md#configuration-reference) for
reconnect, health-check, logging, and other options.

The TX-SR706 response timeout applies to startup queries and ordinary commands.
It defaults to 0.5 seconds and starts after transmission; increase it to
`1.0` if hardware diagnostics show late replies. Health checks have a separate
timeout. This setting does not apply to the SR-H1000.

## Run

```sh
uv run shibboleth --config onkyo.yaml
```

If you installed without uv, activate `.venv` and run:

```sh
shibboleth --config onkyo.yaml
```

The process runs until it receives Ctrl+C or `SIGTERM`. Invalid
configuration exits with status 2. If its lifecycle worker stops
unexpectedly, the process exits nonzero so a supervisor can restart it.

## Use MQTT

Watch everything for one device:

```sh
mosquitto_sub -h mqtt.local -v -t 'home/onkyo/#'
```

### Know whether values are current

| Topic | Meaning |
|-------|---------|
| `<base>/availability` | `online` while `shibboleth` is connected to the broker; `offline` if the broker detects it is gone |
| `<base>/connection` | Serial lifecycle state |
| `<base>/errors` | JSON errors for rejected commands |

Only `<base>/connection = operational` means the state topics are current and
device-confirmed. Any other value, such as `waiting_ready` or `backoff`, means
they are last-known values.

### Send commands

TX-SR706 zones are `main` and `zone2`:

```sh
mosquitto_pub -h mqtt.local -t home/onkyo/main/power/set -m on
mosquitto_pub -h mqtt.local -t home/onkyo/main/volume/set -m 20
mosquitto_pub -h mqtt.local -t home/onkyo/main/source/set -m 10
```

The SR-H1000 is the `sirius` source:

```sh
mosquitto_pub -h mqtt.local -t home/sirius/sources/sirius/power/set -m on
mosquitto_pub -h mqtt.local -t home/sirius/sources/sirius/channel/set -m 42
```

State appears on matching `/state` topics, such as
`home/onkyo/main/volume/state`. A rejected command is reported like this:

```json
{"topic": "home/onkyo/main/volume/set", "error": "expected a number, got 'banana'"}
```

Do not publish `/set` commands with the retain flag; `shibboleth` ignores
retained commands. See the [MQTT reference](REFERENCE.md#mqtt-reference) for
all topics, payloads, and value formats.

## First hardware test

1. Start the broker and subscribe to `<base>/#`.
2. Connect one device through a true RS-232 interface.
3. Start `shibboleth` with that device's configuration.
4. For the SR-H1000, power-cycle the radio after `shibboleth` starts.
5. Wait for `<base>/connection` to become `operational`.
6. Try a low-risk command, such as a small volume change or a power command.
7. Confirm that the matching `/state` topic changes to the device-reported
   value and no error appears on `<base>/errors`.
8. Test recovery by unplugging the USB adapter or power-cycling the device.
   The connection topic should leave `operational`, then return to it after
   the device is available again.

For protocol diagnosis, add this to the configuration:

```yaml
logging:
  level: INFO
  loggers:
    shibboleth.protocol.iscp: DEBUG
    shibboleth.protocol.ssp: DEBUG
```

## Run as a service

The repository does not yet include a systemd unit. A starting point for an
installation in `/opt/shibboleth` is:

```ini
[Unit]
Description=shibboleth receiver bridge
Wants=network-online.target
After=network-online.target

[Service]
User=shibboleth
Group=dialout
ExecStart=/opt/shibboleth/.venv/bin/shibboleth --config /etc/shibboleth/onkyo.yaml
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Use one unit per device, each with its own configuration file, serial device,
and `mqtt.base_topic`.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| Configuration error at startup | Spelling, indentation, required keys, and value types |
| `connection` stays in `opening_serial` or `backoff` | Serial path, adapter connection, and permission to open the port |
| SR-H1000 never becomes `operational` | Power-cycle the radio after starting `shibboleth` |
| Commands return `receiver is not connected` | Wait until `connection` is `operational` |
| TX-SR706 repeatedly goes from `query_state` to `backoff` | Check the daemon's timeout/error log; for late ISCP replies, increase `receiver.response_timeout` (for example, to 1 second) |
| No MQTT messages | Broker host, port, credentials, and topic prefix |

## Development

```sh
uv sync --extra dev
uv run pytest -q
```

The source is in [src/shibboleth](src/shibboleth), and tests are in
[tests](tests).

## Learn more

Device-specific command and parameter references:

- [Onkyo TX-SR706](TX-SR706.md)
- [Polk Audio SR-H1000](SR-H1000.md)

The [technical reference](REFERENCE.md) covers:

- [Architecture](REFERENCE.md#architecture)
- [Connection lifecycle and recovery](REFERENCE.md#connection-lifecycle-and-recovery)
- [State model](REFERENCE.md#state-model)
- [Configuration](REFERENCE.md#configuration-reference)
- [MQTT topics](REFERENCE.md#mqtt-reference)
- [Logging](REFERENCE.md#logging)
- [Embedding in Python](REFERENCE.md#embedding-in-python)
- [Driver APIs](REFERENCE.md#driver-apis)
