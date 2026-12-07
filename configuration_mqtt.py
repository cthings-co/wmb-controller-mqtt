import logging
from contextlib import closing
from pathlib import Path

from mbproto.mb_protocol_iface import MBProto

from mqtt_wmb import connect, exchange, wmb_parser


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
                        help='Target port: 1 - Port 1, 2 - Port 2')
    parser.add_argument('--cmd',
                        required=True,
                        type=str,
                        choices=['reset', 'diag', 'dev_mode', 'ant_cfg', 'port_cfg', 'modbus_1s', 'modbus_p'],
                        help='Command Types')
    parser.add_argument('--dev-mode',
                        required=False,
                        type=int,
                        choices=[0, 1],
                        help='Device mode: 0 - Modbus Master, 1 - Modbus Sniffer')
    parser.add_argument('--ant-cfg',
                        required=False,
                        type=int,
                        choices=[0, 1],
                        help='Antenna config: 0 - Internal Antenna, 1 - External Antenna')
    parser.add_argument('--port-cfg',
                        required=False,
                        nargs=3,
                        help='Port Serial configuration: <baudrate> <parity (0 - none, 1 - odd, 2 - even)> <stop_bits (1 or 2)>')

    parser.add_argument('--modbus-file', type=Path, help='Binary Modbus RTU request including CRC')
    parser.add_argument('--modbus-cfg-idx', type=int, help='Global periodic slot (1–64)')
    parser.add_argument('--modbus-interval', type=int, help='Interval in seconds (0 disables the slot)')
    args = parser.parse_args()

    logging.basicConfig(format='%(levelname)s %(asctime)s %(message)s', level=logging.INFO)

    mbproto = MBProto(protocol_version=args.protocol_version)

    if args.cmd == "reset":
        payload_coded = mbproto.create_device_reset()
    elif args.cmd == "diag":
        payload_coded = mbproto.create_diagnostics()
    elif args.cmd == "dev_mode":
        if args.dev_mode is None:
            parser.error("Argument --dev-mode is required")
        mbproto.device_mode = args.dev_mode
        payload_coded = mbproto.create_device_mode()
    elif args.cmd == "ant_cfg":
        if args.ant_cfg is None:
            parser.error("Argument --ant-cfg is required")
        mbproto.antenna_config = args.ant_cfg
        payload_coded = mbproto.create_antenna_config()
    elif args.cmd == "port_cfg":
        if args.target_port is None or args.port_cfg is None:
            parser.error("Both --target-port and --port-cfg are required")
        try:
            mbproto.target_port = args.target_port
            mbproto.baudrate_config = int(args.port_cfg[0])
            mbproto.parity_bit = int(args.port_cfg[1])
            mbproto.stop_bits = int(args.port_cfg[2])
        except ValueError as e:
            parser.error(e)
        payload_coded = mbproto.create_port_config()
    elif args.cmd in ("modbus_1s", "modbus_p"):
        disable = args.cmd == "modbus_p" and args.modbus_interval == 0
        if args.target_port is None or (args.modbus_file is None and not disable):
            parser.error("Supply --target-port and, unless disabling a slot, --modbus-file")
        try:
            frame = args.modbus_file.read_bytes() if args.modbus_file is not None else b""
            if not 4 <= len(frame) <= 256 and not (disable and not frame):
                parser.error("Expected a Modbus RTU frame of 4 to 256 bytes")
            mbproto.target_port = args.target_port
            if args.cmd == "modbus_1s":
                payload_coded = mbproto.create_modbus_oneshot(frame)
            else:
                if args.modbus_cfg_idx is None or args.modbus_interval is None:
                    parser.error("modbus_p requires --modbus-cfg-idx and --modbus-interval")
                if args.modbus_interval != 0 and args.modbus_interval < 60:
                    parser.error("Use 0 to disable the slot or an interval of at least 60 seconds")
                payload_coded = mbproto.create_modbus_periodic(args.modbus_cfg_idx, args.modbus_interval, frame)
        except (OSError, ValueError) as error:
            parser.error(str(error))

    try:
        with closing(connect(args)) as wni:
            message = exchange(wni, args, payload_coded)
            answer = message.payload.payload_answer_frame
            if answer.HasField("modbus_response_frame"):
                data = answer.modbus_response_frame
                logging.info("Modbus port %d: %s", data.modbus_port, data.modbus_frame.hex(" "))
            else:
                logging.info("%s", message)
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
