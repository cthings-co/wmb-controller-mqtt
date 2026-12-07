# Wireless Modbus Bridge over MQTT

Send configuration commands, run Modbus requests, and receive readings from a Wireless Modbus Bridge (WMB) through a Wirepas MQTT gateway. You need the broker hostname, gateway ID, sink ID and the WMB's unicast node address. For Modbus requests, also select the physical WMB port and the slave address on that bus.

## Install

From this checkout, install the examples’ dependencies from PyPI using Python 3.11 or later in a fresh virtual environment.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

CI tests with mbproto 2.0.0. The examples use upstream PyModbus 3.16.3. If an existing environment contains `cthingsco-pymodbus`, use a fresh one because both distributions provide the same Python module.

WMB commands use protocol v3 by default. Each one-shot read or write gets its own request ID.
A 3.7 WMB accepts the request and replies in v1. The examples accept v1 and v2
replies and apply v3 rules to replies marked v3 or higher. Legacy one-shot replies
carry no request ID, so identical delayed Modbus replies can be ambiguous. The
optional `--protocol-version` selects the outgoing format.

## Connect

All scripts accept the same broker and routing options. Replace the example hostname and IDs with your own. TLS uses port 8883 by default and verifies the broker certificate and hostname.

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

## Examples

Append the options below to the broker and routing options for the chosen script. Run that script with `--help` for its complete argument list.

| Example | What it does | Example options |
| --- | --- | --- |
| [Configure or diagnose a WMB](configuration_mqtt.py) | Read diagnostics, reset the WMB, or configure its mode, antenna or serial port. | `--cmd diag` |
| [Poll an LE-01MQ meter](le_01mq_mqtt.py) | Request voltage from the host at the specified interval and print each valid reply. Polling ends when the script exits. | `--target-port 1 --modbus-addr 1 --period 20` |
| [Set up continuous LE-01MQ readings](le_01mq_set_continous_mqtt.py) | Store eight periodic reads on the WMB and display voltage while listening. The WMB continues polling after the script exits. | `--target-port 1 --modbus-addr 1 --modbus-interval 120` |
| [Read and write a Zephyr Modbus RTU server](zephyr_rtu_server_mqtt.py) | Read or set a coil, or read or write holding registers. | `--target-port 2 --modbus-addr 1 --cmd read_coil --led-num 0` |

The [continuous setup](le_01mq_set_continous_mqtt.py) replaces WMB periodic slots 1–8. Run one configuration client per WMB at a time because periodic setup acknowledgments carry no slot or request ID. If setup times out, inspect the saved configuration before retrying. The WMB may already have applied the last write.
