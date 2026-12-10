import logging
from contextlib import closing

from mbproto.mb_protocol_iface import MBProto

from mqtt_wmb import connect, listen, wmb_parser, send, subscribe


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
                        choices=['reset', 'diag', 'dev_mode', 'ant_cfg', 'port_cfg'],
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

    command = mbproto.decode_response(payload_coded)[2].cmd

    def show_answer(message):
        if message.cmd == command:
            logging.info("%s", message)

    try:
        with closing(connect(args)) as wni:
            subscribe(wni, args, show_answer)
            send(wni, args, payload_coded)
            listen()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
