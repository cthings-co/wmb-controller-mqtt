# Wireless Modbus Bridge over MQTT

Send configuration commands, run Modbus requests, and receive readings from a Wireless Modbus Bridge (WMB) through a Wirepas MQTT gateway. You need the broker hostname, gateway ID, sink ID and the WMB's unicast node address. For Modbus requests, also select the physical WMB port and the slave address on that bus.

## Install

From this checkout, install the examples’ dependencies from PyPI using Python 3.11 or later in a fresh virtual environment.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

CI tests with mbproto 2.0.1. The examples use upstream PyModbus 3.16.3. If an existing environment contains `cthingsco-pymodbus`, use a fresh one because both distributions provide the same Python module.

WMB commands use protocol v3 by default. Each one-shot read or write gets its own request ID.
A 3.7 WMB accepts the original seven commands and replies in v1. The examples accept v1 and v2
replies and apply v3 rules to replies marked v3 or higher. Legacy one-shot replies
carry no request ID, so identical delayed Modbus replies can be ambiguous. The
optional `--protocol-version` selects the outgoing format. SMP uses its own protocol.

## Network reset and Open Join

An uncommissioned WMB with Open Join firmware scans for a matching joining beacon. Enable joining
on the target network so a commissioned router or sink can act as its proxy. Wirepas supports
two ways to supply the network settings. [Wirepas Mesh Provisioning application note](https://developer.wirepas.com/support/solutions/articles/77000513338-wirepas-mesh-provisioning-application-note)

- **Remote provisioning** supports per-unit factory keys. Run the Wirepas reference service
  (`wm-prov-srv`) separately from the controller and connect it to the gateway's MQTT broker.
  In its private YAML configuration, set `method: 1` for secured provisioning. Use the
  8-byte factory radio UID for `uid` and the unit's 32-byte factory PSK for `factory_key`.
  Encode these as quoted `"0x…"` strings to preserve leading zero bytes. Supply the target
  mesh's `network_address`, `network_channel`, `encryption_key` and `authentication_key`.
  The proxy relays the request. The service looks up the UID and sends the encrypted settings.
  [Wirepas reference service](https://github.com/wirepas/wm-provisioning/tree/v1.2) · [Wirepas YAML example](https://github.com/wirepas/wm-provisioning/blob/v1.2/examples/provisioning_config.yml)
- **Local provisioning** uses Wirepas AppConfig to enable a commissioning profile on the
  network. The proxy supplies the settings directly to a radio with the matching provisioning key.
  This supports batches sharing a key and works without an MQTT provisioning service.

WMB 3.7 (0.0.34) ignores the network reset command without replying. Its
ordinary device reset still works. Use network reset only on Open Join firmware.

To rejoin an already commissioned WMB, prepare the chosen provisioning method first. Then run
the [network reset command](network_reset_mqtt.py) with the WMB's **current mesh node address**.
The command supports WMB protocol v2 and v3. It sends once and waits up to 30 seconds for the
WMB to acknowledge the reset. The WMB keeps its factory credential and Modbus settings.

```sh
python network_reset_mqtt.py --host broker.example.org --username operator \
  --gw gateway-1 --sink sink0 --node 22
```

The reset acknowledgement arrives before the radio rejoins. Confirm the WMB is back by running
[a diagnostic request](configuration_mqtt.py) with `--cmd diag` on the target network. If the
reset acknowledgement times out, check reachability before issuing another reset.

## Connect

All scripts accept the same broker, gateway, sink and node options. Replace the example hostname and IDs with your own. TLS uses port 8883 by default and verifies the broker certificate and hostname.

**Username and password.** This [diagnostic request](configuration_mqtt.py) prompts for the broker password. For unattended use, supply it via `WMB_MQTT_PASSWORD`. If you omit the username in password mode, the default is `mqttmasteruser`.

```sh
python configuration_mqtt.py --host broker.example.org --username operator \
  --gw gateway-1 --sink sink0 --node 22 --cmd diag
```

**Client certificate (mutual TLS).** Supply the client certificate chain and its matching private key in PEM format. Certificate-only login needs no MQTT username or password. If your broker requires both, also pass `--username` and supply the password as above.

```sh
python configuration_mqtt.py --host broker.example.org \
  --client-cert /path/to/client-chain.pem --client-key /path/to/client-key.pem \
  --ca-cert /path/to/broker-ca.pem \
  --gw gateway-1 --sink sink0 --node 22 --cmd diag
```

`--ca-cert` works with either authentication method. Omit it when the broker certificate chains to a system-trusted CA. For a deliberately plaintext local broker, pass `--insecure --port 1883`. This sends any MQTT credentials in clear text.

### Reaching a WMB through another sink

Use the sink receiving the WMB’s periodic reports for normal routing.
Older WMB firmware can reply through any sink on its mesh. For WMB commands
use `--sink sink0 --reply-sink sink1` to transmit once through sink0 and
listen on both. Repeat `--reply-sink` only for sinks on the same mesh.
The SMP transport uses a single sink.
If a low-latency WMB is outside the selected sink’s routing tree, the
[WMB commands](configuration_mqtt.py) and [SMP tool](smp_mqtt.py) accept
`--csma-hops N` to send via unacknowledged CSMA-CA with a limit of 1–15 hops.

```sh
python configuration_mqtt.py --host broker.example.org --gw gateway-1 --sink sink1 --node 22 --csma-hops 2 --cmd diag
python smp_mqtt.py --host broker.example.org --gw gateway-1 --sink sink1 --node 22 --csma-hops 2 echo hello
```

Omit the option for the gateway’s normal routing. Wait for the WMB reply
before retrying a write or reset. The [passive listener](reports_mqtt.py)
receives reports without sending commands.

## Examples

Append the options below to the broker and routing options for the chosen script. Run that script with `--help` for its complete argument list.

| Example | What it does | Example options |
| --- | --- | --- |
| [Configure or diagnose a WMB](configuration_mqtt.py) | Read diagnostics, reset the WMB, or configure its mode, antenna or serial port. | `--cmd diag` |
| [Poll an LE-01MQ meter](le_01mq_mqtt.py) | Request voltage from the host at the specified interval and print each valid reply. Polling ends when the script exits. | `--target-port 1 --modbus-addr 1 --period 20` |
| [Set up continuous LE-01MQ readings](le_01mq_set_continous_mqtt.py) | Store eight periodic reads on the WMB and display voltage while listening. The WMB continues polling after the script exits. | `--target-port 1 --modbus-addr 1 --modbus-interval 120` |
| [Read and write a Zephyr Modbus RTU server](zephyr_rtu_server_mqtt.py) | Read or set a coil, or read or write holding registers. | `--target-port 2 --modbus-addr 1 --cmd read_coil --led-num 0` |
| [Listen for WMB reports](reports_mqtt.py) | Display each periodic reading or raw sniffer capture with its port and frame bytes. | `--node 22` |

The [report listener](reports_mqtt.py) is passive. It reads v3 reports from both 4.5 firmware
profiles and v1/v2 reports from older WMBs. Periodic readings arrive on endpoints 66 → 77
with a slot number. Sniffer captures arrive on 78 → 67 with slot zero and no request ID.
Raw captures include frames with a bad Modbus CRC, which can help diagnose a bus problem.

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

### Listen to a sniffer or periodic slots

```sh
python reports_mqtt.py --host broker.example.org --gw gateway-1 --node 21 \
  --reports sniffer --target-port 2 --all-sinks
python reports_mqtt.py --host broker.example.org --gw gateway-1 --node 22 \
  --reports periodic --sink sink0 --sink sink1
```

Omit `--reports` to see both types and `--target-port` to see both ports.
The default sink is `sink0`. Use multiple sinks only on the same mesh because
node addresses may repeat across networks. The sniffer prints both RTU requests
and responses with CRC status `ok`, `bad` or `short`.

The listener leaves the device mode unchanged. Use [configuration_mqtt.py](configuration_mqtt.py)
with `--cmd dev_mode --dev-mode 1` for sniffer mode or `--dev-mode 0` for
master mode. Once acknowledged, send `--cmd reset` to the same node to reboot it.
The separate [network reset](network_reset_mqtt.py) clears provisioning.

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

## SMP over MQTT

Use [the SMP command](smp_mqtt.py) to manage the SAM host application on a WMB through its gateway. Install the optional SMP dependencies with `python -m pip install -r requirements-smp.txt`. This installs `cthingsco-smpclient>=7.5.2,<8` from PyPI. The MQTT client needs no local USB sink or D-Bus service. The route and TLS options above also apply to SMP. The gateway must forward Wirepas data from endpoint 70 to 84 and return replies from 84 to 70. Firmware uploads use messages up to 512 bytes.

WMB 3.7 (0.0.34) can return `ENOTSUP` for the optional MCUmgr parameter
probe. The client continues with the 512-byte Wirepas limit. Use `image-list` to check active and pending images.
The separate SMP slot information command is unavailable on this firmware.

The uploader retries the same image chunk up to three times after a timeout
or unchanged offset. Each attempt gets a new SMP sequence. A session change,
backward offset, rejection or digest mismatch stops the upload. The tool never retries a reset.

For example, set the route once and check that the host responds:

```bash
route=(--host broker.example.org --gw gateway-1 --sink sink0 --node 22
       --ca-cert ca.pem --client-cert operator.pem --client-key operator.key)
python smp_mqtt.py "${route[@]}" echo hello
python smp_mqtt.py "${route[@]}" image-list
```

To update the host, upload its signed MCUboot binary. The command checks the standby image hash and prints it. Pass that hash to `test` to select a trial, then reset when ready.

```bash
python smp_mqtt.py "${route[@]}" upload zephyr.signed.bin
read -r -p 'Standby SHA-256 printed by upload: ' IMAGE_HASH
python smp_mqtt.py "${route[@]}" test "$IMAGE_HASH"
python smp_mqtt.py "${route[@]}" reset
python smp_mqtt.py "${route[@]}" image-list
```

After the WMB rejoins, check that slot 0 has the expected hash and is confirmed. If the reset acknowledgement times out, check image state before retrying. Use one SMP management client per WMB at a time. Radio OTAP uses a separate Wirepas gateway operation.
