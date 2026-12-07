import logging
from contextlib import closing

from mbproto.mb_protocol_iface import MBProto
from pymodbus.client import ModbusFrameGenerator
from pymodbus.framer import FramerType
from mbproto import mb_protocol_pb2 as protocol
import time

from mqtt_wmb import OneShot, connect, wmb_parser, send, subscribe, voltage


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
    parser.add_argument('--period',
                        required=False,
                        type=int,
                        default=20,
                        help='Period in seconds')

    args = parser.parse_args()

    logging.basicConfig(format='%(levelname)s %(asctime)s %(message)s', level=logging.INFO)

    generator = ModbusFrameGenerator(framer=FramerType.RTU, slave=args.modbus_addr)
    if args.period <= 0:
        parser.error("--period must be positive")
    codec = MBProto(protocol_version=args.protocol_version)
    codec.target_port = args.target_port
    frame = generator.read_input_registers(0, count=2)
    poll = OneShot(codec, lambda msg: voltage(msg, protocol.CMD_MODBUS_ONE_SHOT,
                                              args.target_port, args.modbus_addr))

    try:
        with closing(connect(args)) as wni:
            subscribe(wni, args, poll.on_answer)
            while True:
                send(wni, args, poll.request(frame))
                time.sleep(args.period)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
