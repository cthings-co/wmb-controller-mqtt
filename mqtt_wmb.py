"""Wirepas MQTT routing and response handling shared by the WMB examples."""
import argparse
import logging
import os
import ssl
import struct
from getpass import getpass
from queue import Empty, Full, Queue
from threading import Event, Lock

import wirepas_mqtt_library
from crccheck.crc import Crc16Modbus
from mbproto import mb_protocol_answers_pb2 as answers
from mbproto import mb_protocol_pb2 as protocol
from mbproto.mb_protocol_iface import MBProto
from wirepas_mesh_messaging import GatewayResultCode


def password(args):
    if args.password is not None:
        return args.password
    return os.environ.get("WMB_MQTT_PASSWORD") or getpass("MQTT password: ")


def unicast(value):
    node = int(value, 0)
    if not (1 <= node <= 0x7fffffff or 0x81000000 <= node <= 0xfffffffd):
        raise argparse.ArgumentTypeError("expected a unicast WMB node address")
    return node


def mqtt_parser(*, require_node=False):
    parser = argparse.ArgumentParser(fromfile_prefix_chars='@')
    parser.add_argument('--host', required=True, help='MQTT broker hostname')
    parser.add_argument('--port', type=int, default=8883, help='MQTT broker port (default 8883)')
    parser.add_argument('--username', help='MQTT username (password mode defaults to mqttmasteruser)')
    parser.add_argument('--password', help='MQTT password (defaults to WMB_MQTT_PASSWORD or a prompt)')
    parser.add_argument('--ca-cert', metavar='PEM', help='CA bundle for verifying the broker')
    parser.add_argument('--client-cert', metavar='PEM', help='Client certificate chain for mutual TLS')
    parser.add_argument('--client-key', metavar='PEM', help='Private key matching --client-cert')
    parser.add_argument('--insecure', action='store_true', help='Use plaintext MQTT')
    parser.add_argument('--gw', required=True, help='Wirepas gateway ID')
    parser.add_argument('--sink', default='sink0', help='Wirepas sink ID (default sink0)')
    parser.add_argument('--node', type=unicast, required=require_node, default=None if require_node else 21,
                        help='WMB unicast address' if require_node else 'WMB unicast address (default 21)')
    return parser


def wmb_parser(*, require_node=False):
    parser = mqtt_parser(require_node=require_node)
    parser.add_argument('--protocol-version', type=int, choices=(1, 2, 3), default=3,
                        help='Outgoing WMB command version (default 3)')
    return parser


class _TLSNetworkInterface(wirepas_mqtt_library.WirepasNetworkInterface):
    def __init__(self, host, port, username, secret, context):
        self._tls_context = context
        # Version 1.4.0 configures Paho and starts its worker in __init__.
        # Skip its default TLS setup so the worker can install our context.
        super().__init__(host, port, username, secret, insecure=True)

    def _execute_connection(self, host, port):
        self._mqtt_client.tls_set_context(self._tls_context)
        super()._execute_connection(host, port)


def connect(args):
    if bool(args.client_cert) != bool(args.client_key):
        raise ValueError('--client-cert and --client-key must be supplied together')
    if args.insecure and (args.ca_cert or args.client_cert):
        raise ValueError('--insecure cannot be used with TLS certificates')
    if args.client_cert and args.password is not None and not args.username:
        raise ValueError('supply --username to use a password with a client certificate')

    username = args.username
    if not args.client_cert and username is None:
        username = 'mqttmasteruser'
    if args.ca_cert or args.client_cert:
        context = ssl.create_default_context(cafile=args.ca_cert)
        if args.client_cert:
            context.load_cert_chain(args.client_cert, args.client_key)
        secret = password(args) if username is not None else None
        return _TLSNetworkInterface(args.host, args.port, username, secret, context)
    return wirepas_mqtt_library.WirepasNetworkInterface(
        args.host, args.port, username, password(args), insecure=args.insecure)


def _subscribe_uplink(wni, args, handler, src_ep, dst_ep):
    codec = MBProto()

    def from_target(data):
        if data.source_address != args.node or not data.data_payload:
            return
        ok, _, message = codec.decode_response(data.data_payload)
        if (ok and message.header == codec.PROTOCOL_HEADER and message.version >= 1
                and message.payload.WhichOneof("payload_frame") == "payload_answer_frame"):
            handler(message)

    return wni.register_uplink_traffic_cb(from_target, gateway=args.gw, sink=args.sink,
                                          src_ep=src_ep, dst_ep=dst_ep)


def _is_report(message, *, sniffer):
    command = protocol.CMD_MODBUS_ONE_SHOT if sniffer else protocol.CMD_MODBUS_PERIODICAL
    answer = message.payload.payload_answer_frame
    if (message.cmd != command or message.request_id
            or answer.WhichOneof("answer_frame") != "modbus_response_frame"):
        return False
    data = answer.modbus_response_frame
    return (data.modbus_port in (1, 2) and 0 < len(data.modbus_frame) <= 256
            and (data.configuration_index == 0 if sniffer else 1 <= data.configuration_index <= 64))


def subscribe(wni, args, handler):
    def on_answer(message):
        needs_id = message.cmd == protocol.CMD_MODBUS_ONE_SHOT and message.version >= 3
        if bool(message.request_id) == needs_id:
            handler(message)

    return _subscribe_uplink(wni, args, on_answer, 66, 77)


def subscribe_reports(wni, args, handler):
    """Subscribe a passive observer to periodic readings and raw sniffer captures."""
    def periodic(message):
        if _is_report(message, sniffer=False):
            handler(message)

    def capture(message):
        if _is_report(message, sniffer=True):
            handler(message)

    _subscribe_uplink(wni, args, periodic, 66, 77)
    _subscribe_uplink(wni, args, capture, 78, 67)


def send(wni, args, payload):
    result = wni.send_message(args.gw, args.sink, args.node, 77, 66, payload)
    if result != GatewayResultCode.GW_RES_OK:
        raise RuntimeError(f"Gateway {args.gw}/{args.sink} rejected send: {result}")


def voltage(message, command, port, unit):
    answer = message.payload.payload_answer_frame
    if message.cmd != command or answer.WhichOneof("answer_frame") != "modbus_response_frame":
        return
    response = answer.modbus_response_frame
    expected_slot = 1 if command == protocol.CMD_MODBUS_PERIODICAL else 0
    frame = response.modbus_frame
    if (response.modbus_port == port and response.configuration_index == expected_slot
            and len(frame) == 9 and frame[:3] == bytes((unit, 4, 4))
            and Crc16Modbus.calc(frame[:-2]) == int.from_bytes(frame[-2:], "little")):
        logging.info("Voltage is: %f [V]", struct.unpack_from(">f", frame, 3)[0])


def _matches_rtu(request, response):
    if len(request) < 4 or len(response) < 4 or request[0] != response[0]:
        return False
    if Crc16Modbus.calc(response[:-2]) != int.from_bytes(response[-2:], "little"):
        return False
    function = request[1]
    if response[1] == (function | 0x80):
        return len(response) == 5
    if response[1] != function:
        return False
    if function in (1, 2, 3, 4, 23):
        if len(request) < 8:
            return False
        count = int.from_bytes(request[4:6], "big")
        size = (count + 7) // 8 if function in (1, 2) else 2 * count
        return size > 0 and len(response) == size + 5 and response[2] == size
    if function in (5, 6, 15, 16, 22):
        end = 8 if function == 22 else 6
        return len(request) >= end + 2 and len(response) == end + 2 and request[2:end] == response[2:end]
    return True


class OneShot:
    """Keep the request until a matching result arrives or another poll starts."""
    def __init__(self, codec, handler):
        self.codec = codec
        self.handler = handler
        self._lock = Lock()
        self._pending = None

    def request(self, frame):
        request_id = self.codec.new_request_id() if self.codec.protocol_version == 3 else None
        payload = self.codec.create_modbus_oneshot(frame, request_id=request_id)
        with self._lock:
            self._pending = (request_id, bytes(frame))
        return payload

    def on_answer(self, message):
        if message.cmd != protocol.CMD_MODBUS_ONE_SHOT or message.version < 1:
            return
        with self._lock:
            if self._pending is None:
                return
            request_id, request = self._pending
            if message.version >= 3:
                if not request_id or message.request_id != request_id:
                    return
            elif message.request_id:
                return
            answer = message.payload.payload_answer_frame
            kind = answer.WhichOneof("answer_frame")
            if kind == "modbus_response_frame":
                data = answer.modbus_response_frame
                if (data.modbus_port != self.codec.target_port or data.configuration_index != 0
                        or not _matches_rtu(request, data.modbus_frame)):
                    return
            elif kind != "ack_frame" or answer.ack_frame.acknowladge != answers.ACKNOWLADGE_NACK:
                return
            self._pending = None
        self.handler(message)


class CommandAck:
    """Wait for one command acknowledgement from the subscribed WMB route."""
    def __init__(self, command):
        self.command = command
        self._lock = Lock()
        self._pending = None

    def on_answer(self, message):
        answer = message.payload.payload_answer_frame
        if message.cmd != self.command or answer.WhichOneof("answer_frame") != "ack_frame":
            return
        ack = answer.ack_frame.acknowladge
        if ack not in (answers.ACKNOWLADGE_ACK, answers.ACKNOWLADGE_NACK):
            return
        with self._lock:
            if self._pending is not None:
                try:
                    self._pending.put_nowait(ack)
                except Full:
                    pass

    def wait(self, submit, timeout=30):
        with self._lock:
            if self._pending is not None:
                raise RuntimeError("A command is already pending")
            waiting = self._pending = Queue(maxsize=1)
        try:
            submit()
            try:
                ack = waiting.get(timeout=timeout)
            except Empty:
                raise TimeoutError("WMB acknowledgement timed out. The command outcome is unknown.") from None
            if ack == answers.ACKNOWLADGE_NACK:
                raise RuntimeError("WMB rejected the command")
        finally:
            with self._lock:
                self._pending = None


class PeriodicSetup(CommandAck):
    def __init__(self):
        super().__init__(protocol.CMD_MODBUS_PERIODICAL)

    configure = CommandAck.wait


def listen():
    logging.info("Listening for WMB responses; press Ctrl+C to exit")
    Event().wait()
