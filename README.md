## 0.2.1 transaction-edge-case hardening

This release hardens the shared SSP/ISCP transaction layer:

- SSP pending transactions are correlated by full `(PROTO, MODID, SEQ)` identity.
- SSP duplicate MSG handling is based on transaction identity and payload rather than a one-second timer. The exact cached ACK is replayed for retransmissions.
- SSP keeps the 100 ms link ACK deadline separate from a 200 ms higher-level response deadline.
- ISCP response matching distinguishes `QSTN` notifications from status responses and supports an `expected_parameter` constraint for commands whose responses echo the requested value.
- ISCP CR/LF is consumed as a single terminator.
- Pending waits tolerate condition-variable wakeups by waiting against a monotonic deadline.
- The TX-SR706 command path uses echoed parameters to reject unrelated same-command notifications when possible.

The ISCP protocol has no transaction identifier, so a same-command unsolicited status that is otherwise identical to a solicited response remains fundamentally ambiguous; callers should use `expected_parameter` where the receiver semantics permit it.

# Receiver Serial Controller

A protocol-independent Python controller for RS-232 audio receivers.

The first supported devices are:

* Polk Audio SR-H1000, using Sirius Standard Protocol (SSP).
* Onkyo TX-SR706, using Onkyo/Integra Serial Control Protocol (ISCP).

The architectural rule is:

    MQTT -> normalized receiver contract -> device driver
         -> protocol implementation -> generic serial transport

MQTT and the normalized receiver state model do not contain SSP or ISCP
syntax.

## Current implementation status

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

## Configuration

A future application configuration can select exactly one receiver:

    receiver:
      type: tx_sr706

    serial:
      device: /dev/serial/by-id/usb-...
      baudrate: 9600

or:

    receiver:
      type: sr_h1000

    serial:
      device: /dev/serial/by-id/usb-...
      baudrate: 57600

The driver can also supply its protocol-default serial profile so that the
baud rate need not be duplicated in ordinary configurations.

## Design principle

Do not force ISCP to imitate SSP.

SSP has a binary link layer with framing, sequence numbers, checksums,
acknowledgements, and retransmission. ISCP is an ASCII command/status stream
with questions and unsolicited notifications. The common abstraction is the
receiver semantic API, not the wire protocol.
