"""Clear one WMB's radio network settings and start Open Join."""
from contextlib import closing

from mbproto import mb_protocol_pb2 as protocol
from mbproto.mb_protocol_iface import MBProto

from mqtt_wmb import CommandAck, connect, send, subscribe, wmb_parser


def main():
    parser = wmb_parser(require_node=True)
    parser.description = __doc__
    args = parser.parse_args()
    codec = MBProto(protocol_version=args.protocol_version)
    try:
        payload = codec.create_network_reset()
    except ValueError as error:
        parser.error(str(error))

    ack = CommandAck(protocol.CMD_NETWORK_RESET)
    try:
        with closing(connect(args)) as interface:
            subscribe(interface, args, ack.on_answer)
            ack.wait(lambda: send(interface, args, payload))
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
    print(f"WMB {args.node} acknowledged the network reset.")


if __name__ == "__main__":
    main()
