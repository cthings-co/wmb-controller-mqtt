"""Listen for periodic readings and sniffer captures from a WMB."""
import logging
from contextlib import closing

from crccheck.crc import Crc16Modbus
from mbproto import mb_protocol_pb2 as protocol

from mqtt_wmb import connect, listen, mqtt_parser, subscribe_reports


def show_report(message):
    data = message.payload.payload_answer_frame.modbus_response_frame
    if message.cmd == protocol.CMD_MODBUS_PERIODICAL:
        logging.info("Periodic port %d slot %d: %s", data.modbus_port, data.configuration_index,
                     data.modbus_frame.hex(" "))
    else:
        frame = data.modbus_frame
        crc = "short"
        if len(frame) >= 4:
            crc = "ok" if Crc16Modbus.calc(frame[:-2]) == int.from_bytes(frame[-2:], "little") else "bad"
        logging.info("Sniffer port %d: %s (CRC %s)", data.modbus_port, frame.hex(" "), crc)


def arguments(argv=None):
    parser = mqtt_parser(require_node=True, reports=True)
    parser.description = __doc__
    parser.add_argument("--reports", choices=("all", "sniffer", "periodic"), default="all")
    parser.add_argument("--target-port", type=int, choices=(1, 2), help="Filter captures by Modbus port")
    args = parser.parse_args(argv)
    if not args.all_sinks and args.sink is None:
        args.sink = "sink0"
    return args


if __name__ == "__main__":
    args = arguments()
    logging.basicConfig(format="%(message)s", level=logging.INFO)
    try:
        with closing(connect(args)) as wni:
            subscribe_reports(wni, args, show_report, reports=args.reports, port=args.target_port)
            listen()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
