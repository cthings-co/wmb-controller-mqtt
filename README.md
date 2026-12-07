# Wireless Modbus Bridge MQTT Examples

Those examples shows how to integrate Wireless Modbus Bridge with python code using MQTT an Wirepas. They provide sample solutions for [Zephyr RTU Server](https://docs.zephyrproject.org/latest/samples/subsys/modbus/rtu_server/README.html) and [F&F le-01mq energy metter](https://www.fif.com.pl/en/usage-electric-power-meters/630-electricity-consumption-meter-le-01mq.html)

## Usage
Use Python 3.11 or later in a fresh virtual environment. Install the examples with
`python -m pip install -r requirements.txt`. CI uses mbproto 2.0.0 from PyPI.
Existing environments containing `cthingsco-pymodbus` should be recreated because both
distributions install the same import package.

Supply the broker password at the prompt or through `WMB_MQTT_PASSWORD`.
Set `--node` to the WMB's unicast address. The periodic setup writes slots 1–8.
Run one configuration client per WMB at a time. Periodic acknowledgments
carry no slot or request ID. If setup times out, inspect the saved configuration
before rerunning it; the WMB may already have applied the last write.

WMB commands use protocol v3 by default. Each one-shot read or write gets its own request ID.
A 3.7 WMB accepts the request and replies in v1. The examples accept v1 and v2
replies and apply v3 rules to replies marked v3 or higher. Legacy one-shot replies
carry no request ID, so identical delayed Modbus replies can be ambiguous. The
optional `--protocol-version` selects the outgoing format.

Example commands to use:

* Device Configuration:
`python configuration_mqtt.py --host <host> --gw <gw_id> --cmd <cmd> <cmd_depndent_args>`

* le-01mq example (this example send read voltage command every set period and displays answet in the console):
`python le_01mq_mqtt.py --host <host> --gw <gw_id>`

* le-01mq continous mode example (this example configure WMB to automatically send multiple read parameters commands every set interval and displays voltage answer in the console):
`python le_01mq_set_continous_mqtt.py --host <host> --gw <gw_id>`

* zephyr RTU server example (this example allows sending commands to the device):
`python zephyr_rtu_server_mqtt.py --host <host> --gw <gw_id> --cmd <cmd> <cmd_depndent_args>`

for complete list of the arguments look into the code.




