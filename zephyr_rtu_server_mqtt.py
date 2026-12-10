import argparse
import logging
import string
from contextlib import closing

from mbproto import mb_protocol_pb2 as protocol
from mbproto.mb_protocol_iface import MBProto
from pymodbus.client import ModbusFrameGenerator
from pymodbus.framer import FramerType

from mqtt_wmb import OneShot, connect, listen, wmb_parser, send, subscribe


def regs_type(value):
    if not 1 <= len(value) <= 8:
        raise argparse.ArgumentTypeError("Regs must be 1 to 8 characters long")
    if not all(c in string.ascii_letters + string.digits for c in value):
        raise argparse.ArgumentTypeError("Regs must contain only ASCII letters and digits")
    return value

def show_response(message, port, unit):
    answer = message.payload.payload_answer_frame
    if message.cmd != protocol.CMD_MODBUS_ONE_SHOT or answer.WhichOneof("answer_frame") != "modbus_response_frame":
        return
    response = answer.modbus_response_frame
    if response.modbus_port != port or response.modbus_frame[:1] != bytes([unit]):
        return
    try:
        decoded = MBProto().decode_modbus_frame(response.modbus_frame)
        name, fields = next(iter(decoded.items()))
        if name == "ReadHoldingRegistersResponse":
            logging.info("Holding registers: %s", [chr(value) for value in fields["registers"]])
        elif name == "ReadCoilsResponse" and fields["bits"]:
            logging.info("LED is %s", "on" if fields["bits"][0] else "off")
        elif name == "WriteMultipleRegistersResponse":
            logging.info("Wrote %d registers", fields["count"])
        elif name == "WriteSingleCoilResponse" and fields["bits"]:
            logging.info("LED set to %s", "on" if fields["bits"][0] else "off")
        else:
            logging.info("Modbus reply: %s", decoded)
    except ValueError as error:
        logging.warning("Invalid Modbus reply: %s", error)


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
    parser.add_argument('--cmd',
                        required=True,
                        type=str,
                        choices=['write_coil', 'read_coil', 'write_regs', 'read_regs'],
                        help='Command Types')
    parser.add_argument('--led-num',
                        required=False,
                        type=int,
                        choices=[0, 1, 2],
                        help='LED number')
    parser.add_argument('--led-val',
                        required=False,
                        type=int,
                        choices=[0, 1],
                        help='LED value')
    parser.add_argument('--regs',
                        required=False,
                        type=regs_type,
                        help='Regs value')

    args = parser.parse_args()

    logging.basicConfig(format='%(levelname)s %(asctime)s %(message)s', level=logging.INFO)

    generator = ModbusFrameGenerator(framer=FramerType.RTU, slave=args.modbus_addr)

    if args.cmd == "write_coil":
        if args.led_num is None or args.led_val is None:
            parser.error("Both --led-num and --led-val arguments are required")
        led_value = args.led_val == 1
        modbus_frame = generator.write_coil(args.led_num, led_value)
    elif args.cmd == "read_coil":
        if args.led_num is None:
            parser.error("Argument --led-num is required")
        modbus_frame = generator.read_coils(args.led_num)
    elif args.cmd == "write_regs":
        if args.regs is None:
            parser.error("Argument --regs is required")
        modbus_frame = generator.write_registers(0, list(args.regs.encode('ascii')))
    elif args.cmd == "read_regs":
        modbus_frame = generator.read_holding_registers(0, count=8)

    mbproto = MBProto(protocol_version=args.protocol_version)

    mbproto.target_port = args.target_port
    poll = OneShot(mbproto, lambda msg: show_response(msg, args.target_port, args.modbus_addr))

    try:
        with closing(connect(args)) as wni:
            subscribe(wni, args, poll.on_answer)
            send(wni, args, poll.request(modbus_frame))
            listen()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
