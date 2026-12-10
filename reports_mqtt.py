"""Listen for periodic readings and sniffer captures from a WMB."""
import logging
from contextlib import closing

from mbproto import mb_protocol_pb2 as protocol

from mqtt_wmb import connect, listen, mqtt_parser, subscribe_reports


def show_report(message):
    data = message.payload.payload_answer_frame.modbus_response_frame
    if message.cmd == protocol.CMD_MODBUS_PERIODICAL:
        logging.info("Periodic port %d slot %d: %s", data.modbus_port, data.configuration_index,
                     data.modbus_frame.hex(" "))
    else:
        logging.info("Sniffer port %d: %s", data.modbus_port, data.modbus_frame.hex(" "))


if __name__ == "__main__":
    args = mqtt_parser(require_node=True).parse_args()
    logging.basicConfig(format="%(message)s", level=logging.INFO)
    try:
        with closing(connect(args)) as wni:
            subscribe_reports(wni, args, show_report)
            listen()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
