# Wireless Modbus Bridge over MQTT

Send configuration commands, run Modbus requests, and receive readings from a Wireless Modbus Bridge (WMB) through a Wirepas MQTT gateway. You need the broker hostname, gateway ID, sink ID and the WMB's unicast node address. For Modbus requests, also select the physical WMB port and the slave address on that bus.

## Install

From this checkout, install the examples’ dependencies from PyPI using Python 3.11 or later in a fresh virtual environment.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

The examples use upstream PyModbus 3.16.3. If an existing environment contains `cthingsco-pymodbus`, use a fresh one because both distributions provide the same Python module.

WMB commands use protocol v3 by default. Each one-shot read or write gets its own request ID.
A 3.7 WMB accepts the original seven commands and replies in v1. The examples accept v1 and v2
replies and apply v3 rules to replies marked v3 or higher. Legacy one-shot replies
carry no request ID, so identical delayed Modbus replies can be ambiguous. The
optional `--protocol-version` selects the outgoing format.

## Connect

All scripts accept the same broker, gateway, sink and node options. Replace the example hostname and IDs with your own. TLS uses port 8883 by default and verifies the broker certificate and hostname.

**Username and password.** This [diagnostic request](configuration_mqtt.py) prompts for the broker password. For unattended use, supply it via `WMB_MQTT_PASSWORD`. If you omit the username in password mode, the default is `mqttmasteruser`.

```sh
python configuration_mqtt.py --host broker.example.org --username operator \
  --gw gateway-1 --sink sink0 --node 22 --cmd diag
```

### Reaching a WMB through another sink

Use the sink receiving the WMB’s periodic reports for normal routing.
Older WMB firmware can reply through any sink on its mesh. For WMB commands
use `--sink sink0 --reply-sink sink1` to transmit once through sink0 and
listen on both. Repeat `--reply-sink` only for sinks on the same mesh.
If a low-latency WMB is outside the selected sink’s routing tree, the
[WMB commands](configuration_mqtt.py) accept
`--csma-hops N` to send via unacknowledged CSMA-CA with a limit of 1–15 hops.

```sh
python configuration_mqtt.py --host broker.example.org --gw gateway-1 --sink sink1 --node 22 --csma-hops 2 --cmd diag
```

Omit the option for the gateway’s normal routing. Wait for the WMB reply
before retrying a write or reset.

## Examples

Append the options below to the broker and routing options for the chosen script. Run that script with `--help` for its complete argument list.

| Example | What it does | Example options |
| --- | --- | --- |
| [Configure or diagnose a WMB](configuration_mqtt.py) | Read diagnostics, reset the WMB, or configure its mode, antenna or serial port. | `--cmd diag` |
| [Poll an LE-01MQ meter](le_01mq_mqtt.py) | Request voltage from the host at the specified interval and print each valid reply. Polling ends when the script exits. | `--target-port 1 --modbus-addr 1 --period 20` |
| [Set up continuous LE-01MQ readings](le_01mq_set_continous_mqtt.py) | Store eight periodic reads on the WMB and display voltage while listening. The WMB continues polling after the script exits. | `--target-port 1 --modbus-addr 1 --modbus-interval 120` |
| [Read and write a Zephyr Modbus RTU server](zephyr_rtu_server_mqtt.py) | Read or set a coil, or read or write holding registers. | `--target-port 2 --modbus-addr 1 --cmd read_coil --led-num 0` |

The [LE-01MQ poller](le_01mq_mqtt.py) keeps one read in flight. `--period`
sets the minimum time between starts. A slower response can still arrive
within the 30-second command timeout. The poller logs failed reads and
continues with a fresh request. For v1/v2 replies it remembers the last 64
reply event IDs to ignore MQTT redeliveries. A late legacy reply seen for
the first time can still match a subsequent identical request.

The [continuous setup](le_01mq_set_continous_mqtt.py) replaces WMB periodic
slots 1–8. It ignores redelivered MQTT acknowledgments with the same Wirepas
event ID. Run one configuration client per WMB at a time because the WMB
acknowledgment contains neither a slot number nor a request ID. A duplicate
with a new event ID cannot be distinguished from a new acknowledgment.
If setup times out, inspect the saved configuration before retrying.
The WMB may already have applied the last write.

### Send a binary Modbus request

The [configuration tool](configuration_mqtt.py) also accepts binary RTU requests with
their CRC. This example reads one holding register at address 0 from unit 1 on port 2.

```sh
printf '\001\003\000\000\000\001\204\012' > read.rtu
python configuration_mqtt.py --host broker.example.org --gw gateway-1 --node 22 \
  --sink sink0 --cmd modbus_1s --target-port 2 --modbus-file read.rtu
```

For continuous reads, replace `--cmd modbus_1s` with
`--cmd modbus_p --modbus-cfg-idx 64 --modbus-interval 120`. This replaces
global slot 64. Slots range from 1 to 64 and intervals from 60 to 2592000 seconds.
Use interval 0 to disable the slot. The file is optional when disabling it.

Configuration and one-shot commands wait for a matching device response and exit.
A gateway response timeout leaves the device reply window open until the
30-second command deadline. The tool sends the command only once.
A gateway rejection, WMB NACK or reply timeout returns a nonzero status.
Check the device state before repeating a timed-out write.
