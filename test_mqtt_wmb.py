"""MQTT example tests with real protobuf and RTU frames and an in-process gateway."""
import runpy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mbproto import mb_protocol_answers_pb2 as answers
from mbproto import mb_protocol_pb2 as protocol
from mbproto.mb_protocol_iface import MBProto
from wirepas_mesh_messaging import GatewayResultCode

from mqtt_wmb import CommandAck, OneShot, PeriodicSetup, subscribe, voltage


class Gateway:
    def __init__(self):
        self.sent = []
        self.closed = False

    def close(self):
        self.closed = True

    def register_uplink_traffic_cb(self, callback, **filters):
        self.callback = callback
        self.filters = filters

    def send_message(self, gw, sink, node, source, dest, payload):
        assert (gw, sink, node, source, dest) == ("bench", "sink0", 22, 77, 66)
        codec = MBProto()
        valid, _, message = codec.decode_response(payload)
        assert valid
        self.sent.append(message)
        reply = protocol.MbMessage(header=codec.PROTOCOL_HEADER, version=message.version, cmd=message.cmd,
                                   request_id=message.request_id)
        reply.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_ACK
        self.callback(SimpleNamespace(source_address=node, data_payload=codec._add_crc(reply.SerializeToString())))
        return GatewayResultCode.GW_RES_OK


class Examples(unittest.TestCase):
    def run_example(self, script, *extra):
        gateway = Gateway()
        argv = [script, "--host", "localhost", "--password", "example", "--gw", "bench", "--node", "22", *extra]
        with patch.object(sys, "argv", argv), patch("wirepas_mqtt_library.WirepasNetworkInterface", return_value=gateway), \
             patch("mqtt_wmb.listen", side_effect=KeyboardInterrupt), patch("time.sleep", side_effect=KeyboardInterrupt):
            runpy.run_path(str(Path(__file__).with_name(script)), run_name="__main__")
        self.assertTrue(gateway.closed)
        return gateway.sent

    def test_network_reset(self):
        for version in (2, 3):
            args = [] if version == 3 else ["--protocol-version", "2"]
            message, = self.run_example("network_reset_mqtt.py", *args)
            self.assertEqual((message.cmd, message.version, message.request_id),
                             (protocol.CMD_NETWORK_RESET, version, 0))

    def test_network_reset_refuses_v1_or_missing_target_before_connect(self):
        for options in (["--node", "22", "--protocol-version", "1"], []):
            with patch.object(sys, "argv", ["network_reset_mqtt.py", "--host", "localhost",
                                            "--gw", "bench", *options]), patch("mqtt_wmb.connect") as connect:
                with self.assertRaises(SystemExit) as exc:
                    runpy.run_path(str(Path(__file__).with_name("network_reset_mqtt.py")), run_name="__main__")
                self.assertEqual(exc.exception.code, 2)
                connect.assert_not_called()

    def test_network_reset_does_not_retry_or_accept_an_unrelated_ack(self):
        waiter = CommandAck(protocol.CMD_NETWORK_RESET)
        request = protocol.MbMessage(header=MBProto.PROTOCOL_HEADER, version=3, cmd=protocol.CMD_DEV_RESET)
        ack = request.payload.payload_answer_frame.ack_frame
        ack.acknowladge = answers.ACKNOWLADGE_ACK
        submitted = []

        def send_once():
            submitted.append(1)
            waiter.on_answer(request)

        with self.assertRaises(TimeoutError):
            waiter.wait(send_once, timeout=0)
        self.assertEqual(len(submitted), 1)
        request.cmd = protocol.CMD_NETWORK_RESET
        ack.acknowladge = answers.ACKNOWLADGE_NACK
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            waiter.wait(send_once, timeout=0)
        self.assertEqual(len(submitted), 2)

    def test_examples_send_the_expected_commands(self):
        for cmd, extra in (("diag", []), ("port_cfg", ["--target-port", "2", "--port-cfg", "19200", "0", "1"])):
            self.assertEqual(len(self.run_example("configuration_mqtt.py", "--cmd", cmd, *extra)), 1)
        for cmd, extra in (("write_coil", ["--led-num", "2", "--led-val", "1"]), ("read_coil", ["--led-num", "1"]),
                           ("write_regs", ["--regs", "AB"]), ("read_regs", [])):
            with self.subTest(cmd=cmd):
                self.assertEqual(len(self.run_example("zephyr_rtu_server_mqtt.py", "--cmd", cmd, *extra)), 1)
        self.assertEqual(len(self.run_example("le_01mq_mqtt.py")), 1)
        sent = self.run_example("le_01mq_set_continous_mqtt.py")
        self.assertEqual([msg.payload.payload_cmd_frame.modbus_periodical_frame.configuration_index for msg in sent],
                         list(range(1, 9)))

    def test_rejects_bad_uplinks_nack_and_timeout(self):
        codec, setup, gw = MBProto(), PeriodicSetup(), Gateway()
        subscribe(gw, SimpleNamespace(node=22, gw="bench", sink="sink0", protocol_version=1), setup.on_answer)
        msg = protocol.MbMessage(header=codec.PROTOCOL_HEADER, version=1, cmd=protocol.CMD_MODBUS_PERIODICAL)
        msg.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_NACK
        raw = codec._add_crc(msg.SerializeToString())
        for node, data in ((21, raw), (22, raw[:-1]), (22, None)):
            with self.assertRaises(TimeoutError):
                setup.configure(lambda: gw.callback(SimpleNamespace(source_address=node, data_payload=data)), 0)
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            setup.configure(lambda: gw.callback(SimpleNamespace(source_address=22, data_payload=raw)), 0)

    def test_legacy_and_current_wire_versions(self):
        for version in (1, 2, 3):
            args = [] if version == 3 else ["--protocol-version", str(version)]
            msg, = self.run_example("le_01mq_mqtt.py", *args)
            self.assertEqual(msg.version, version)
            self.assertEqual(bool(msg.request_id), version == 3)
            diag, = self.run_example("configuration_mqtt.py", "--cmd", "diag", *args)
            self.assertEqual((diag.version, diag.request_id), (version, 0))

    def test_one_shot_id_is_absent_from_legacy_wire_bytes(self):
        for version in (1, 2, 3):
            codec = MBProto(protocol_version=version)
            codec.target_port = 1
            poll = OneShot(codec, self.fail)
            raw = poll.request(bytes.fromhex("010300000001840a"))
            ok, error, message = codec.decode_response(raw)
            self.assertTrue(ok, error)
            self.assertEqual(message.version, version)
            self.assertEqual(bool(message.request_id), version == 3)
            message.ClearField("request_id")
            self.assertEqual(raw == codec._add_crc(message.SerializeToString()), version < 3)

    def test_only_current_one_shot_is_delivered(self):
        codec = MBProto(protocol_version=3)
        codec.target_port = 1
        seen = []
        poll = OneShot(codec, seen.append)
        ids = [codec.decode_response(poll.request(bytes.fromhex("010300000001840a")))[2].request_id
               for _ in range(2)]
        self.assertNotEqual(*ids)
        def emit(version, request_id, raw="010302002a399b"):
            msg = protocol.MbMessage(version=version, cmd=protocol.CMD_MODBUS_ONE_SHOT, request_id=request_id)
            response = msg.payload.payload_answer_frame.modbus_response_frame
            response.modbus_port = 1
            response.modbus_frame = bytes.fromhex(raw)
            poll.on_answer(msg)

        for version, request_id in ((3, ids[0]), (1, ids[1]), (4, 0), (0, 0)):
            emit(version, request_id)
        emit(4, ids[1])
        emit(4, ids[1])
        self.assertEqual([msg.request_id for msg in seen], [ids[1]])
        for version in (1, 2):
            poll.request(bytes.fromhex("010300000001840a"))
            emit(version, 0, "01030200000000")
            emit(version, 0)
            emit(version, 0)
        self.assertEqual([msg.version for msg in seen], [4, 1, 2])

    def test_legacy_and_future_reports_and_acks_on_default_listener(self):
        gw, seen, codec = Gateway(), [], MBProto()
        subscribe(gw, SimpleNamespace(node=22, gw="bench", sink="sink0", protocol_version=3), seen.append)
        msg = protocol.MbMessage(header=codec.PROTOCOL_HEADER, cmd=protocol.CMD_MODBUS_PERIODICAL)
        answer = msg.payload.payload_answer_frame
        for version in (0, 1, 2, 3, 4):
            msg.version = version
            answer.ack_frame.acknowladge = answers.ACKNOWLADGE_ACK
            gw.callback(SimpleNamespace(source_address=22, data_payload=codec._add_crc(msg.SerializeToString())))
            answer.modbus_response_frame.configuration_index = 1
            gw.callback(SimpleNamespace(source_address=22, data_payload=codec._add_crc(msg.SerializeToString())))
        self.assertEqual([m.version for m in seen], [1, 1, 2, 2, 3, 3, 4, 4])

    def test_voltage_from_meter_capture(self):
        msg = protocol.MbMessage(cmd=protocol.CMD_MODBUS_PERIODICAL)
        frame = msg.payload.payload_answer_frame.modbus_response_frame
        frame.modbus_port, frame.configuration_index = 1, 1
        frame.modbus_frame = bytes.fromhex("01 04 04 43 6b 18 92 14 71")
        with self.assertLogs(level="INFO") as logs:
            voltage(msg, msg.cmd, 1, 1)
        self.assertIn("235.095978", logs.output[0])
        with self.assertNoLogs(level="INFO"):
            voltage(msg, msg.cmd, 2, 1)
            frame.modbus_frame = frame.modbus_frame[:-1]
            voltage(msg, msg.cmd, 1, 1)
