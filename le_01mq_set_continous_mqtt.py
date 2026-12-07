import logging
from contextlib import closing

from mbproto.mb_protocol_iface import MBProto
from pymodbus.client import ModbusFrameGenerator
from pymodbus.framer import FramerType
from mbproto import mb_protocol_pb2 as protocol

from mqtt_wmb import PeriodicSetup, connect, listen, wmb_parser, send, subscribe, voltage


if __name__ == "__main__":
    parser = wmb_parser()
    parser.add_argument('--modbus-addr',
                        required=False,
                        type=int,
                        default=1,
                        choices=range(1, 248), metavar='1..247', help='Modbus slave address')
    parser.add_argument('--target-port',
                        required=False,
                        type=int,
                        choices=[1, 2],
                        default=1,
                        help='Target port: 1 - Port 1, 2 - Port 2')
    parser.add_argument('--modbus-interval',
                        required=False,
                        type=int,
                        default=120,
                        help='Interval in seconds')

    args = parser.parse_args()
    if args.modbus_interval != 0 and not 60 <= args.modbus_interval <= 2592000:
        parser.error("--modbus-interval must be 0 or between 60 and 2592000 seconds")

    logging.basicConfig(format='%(levelname)s %(asctime)s %(message)s', level=logging.INFO)

    generator = ModbusFrameGenerator(framer=FramerType.RTU, slave=args.modbus_addr)
    codec = MBProto(protocol_version=args.protocol_version)
    codec.target_port = args.target_port
    blocks = ((0, 2), (6, 2), (11, 18), (36, 2), (70, 2), (72, 8), (86, 2), (342, 4))
    payloads = [codec.create_modbus_periodic(slot, args.modbus_interval,
                    generator.read_input_registers(address, count=count))
                for slot, (address, count) in enumerate(blocks, 1)]
    setup = PeriodicSetup()

    def on_answer(message):
        setup.on_answer(message)
        voltage(message, protocol.CMD_MODBUS_PERIODICAL, args.target_port, args.modbus_addr)

    try:
        with closing(connect(args)) as wni:
            subscribe(wni, args, on_answer)
            for slot, payload in enumerate(payloads, 1):
                setup.configure(lambda: send(wni, args, payload))
                logging.info("WMB acknowledged slot %d", slot)
            if args.modbus_interval:
                listen()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
