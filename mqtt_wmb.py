"""Wirepas MQTT routing and response handling shared by the WMB examples."""
import argparse
import logging
import os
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


def mqtt_parser():
    parser = argparse.ArgumentParser(fromfile_prefix_chars='@')
    parser.add_argument('--host', required=True, help='MQTT broker hostname')
    parser.add_argument('--port', type=int, default=8883, help='MQTT broker port (default 8883)')
    parser.add_argument('--username', default='mqttmasteruser', help='MQTT username')
    parser.add_argument('--password', help='MQTT password (defaults to WMB_MQTT_PASSWORD or a prompt)')
    parser.add_argument('--insecure', action='store_true', help='Use plaintext MQTT')
    parser.add_argument('--gw', required=True, help='Wirepas gateway ID')
    parser.add_argument('--sink', default='sink0', help='Wirepas sink ID (default sink0)')
    parser.add_argument('--node', type=unicast, default=21, help='WMB unicast address (default 21)')
    return parser


def wmb_parser():
    parser = mqtt_parser()
    parser.add_argument('--protocol-version', type=int, choices=(1, 2, 3), default=3,
                        help='Outgoing WMB command version (default 3)')
    return parser


def connect(args):
    return wirepas_mqtt_library.WirepasNetworkInterface(
        args.host, args.port, args.username, password(args), insecure=args.insecure)


def subscribe(wni, args, handler):
    codec = MBProto(protocol_version=args.protocol_version)

    def from_target(data):
        if data.source_address != args.node or not data.data_payload:
            return
        ok, _, message = codec.decode_response(data.data_payload)
        if not (ok and message.header == codec.PROTOCOL_HEADER
                and message.payload.WhichOneof("payload_frame") == "payload_answer_frame"):
            return
        if message.version < 1:
            return
        if message.request_id and (message.version < 3 or message.cmd != protocol.CMD_MODBUS_ONE_SHOT):
            return
        handler(message)

    return wni.register_uplink_traffic_cb(from_target, gateway=args.gw, sink=args.sink,
                                          src_ep=66, dst_ep=77)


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


class PeriodicSetup:
    """Slot ACKs identify the command and node. Send one configuration at a time."""
    def __init__(self):
        self._lock = Lock()
        self._pending = None

    def on_answer(self, message):
        answer = message.payload.payload_answer_frame
        if message.cmd != protocol.CMD_MODBUS_PERIODICAL or answer.WhichOneof("answer_frame") != "ack_frame":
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

    def configure(self, submit, timeout=30):
        with self._lock:
            if self._pending is not None:
                raise RuntimeError("A periodic configuration is already pending")
            waiting = self._pending = Queue(maxsize=1)
        try:
            submit()
            try:
                ack = waiting.get(timeout=timeout)
            except Empty:
                raise TimeoutError("WMB did not acknowledge the slot; check its configuration") from None
            if ack == answers.ACKNOWLADGE_NACK:
                raise RuntimeError("WMB rejected the periodic configuration")
        finally:
            with self._lock:
                self._pending = None


def listen():
    logging.info("Listening for WMB responses; press Ctrl+C to exit")
    Event().wait()
