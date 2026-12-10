"""MQTT example tests with real protobuf and RTU frames and an in-process gateway."""
import runpy
import sys
from threading import Timer
from tempfile import NamedTemporaryFile

from crccheck.crc import Crc16Modbus
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mbproto import mb_protocol_answers_pb2 as answers
from mbproto import mb_protocol_pb2 as protocol
from mbproto.mb_protocol_iface import MBProto
from wirepas_mesh_messaging import GatewayResultCode

from le_01mq_mqtt import poll_meter
from mqtt_wmb import CommandAck, PeriodicSetup, exchange, route_options, send, subscribe, voltage, wmb_parser


class Gateway:
    def __init__(self):
        self.sent = []
        self.closed = False

    def close(self):
        self.closed = True

    def register_uplink_traffic_cb(self, callback, **filters):
        self.callback = callback
        self.filters = filters
        return 0

    def unregister_uplink_traffic_cb(self, token):
        assert token == 0
        self.callback = None

    def send_message(self, gw, sink, node, source, dest, payload):
        assert (gw, sink, node, source, dest) == ("bench", "sink0", 22, 77, 66)
        codec = MBProto()
        valid, _, message = codec.decode_response(payload)
        assert valid
        self.sent.append(message)
        reply = protocol.MbMessage(header=codec.PROTOCOL_HEADER, version=message.version, cmd=message.cmd,
                                   request_id=message.request_id)
        answer = reply.payload.payload_answer_frame
        if message.cmd == protocol.CMD_DIAGNOSTICS:
            answer.diagnostics_ans_frame.SetInParent()
        elif message.cmd == protocol.CMD_MODBUS_ONE_SHOT:
            request = message.payload.payload_cmd_frame.modbus_one_shot_frame
            frame = request.modbus_frame
            count = int.from_bytes(frame[4:6], "big")
            if frame[1] in (1, 3, 4):
                size = (count + 7) // 8 if frame[1] == 1 else count * 2
                body = frame[:2] + bytes([size]) + bytes(size)
            else:
                body = frame[:6]
            answer.modbus_response_frame.modbus_port = request.modbus_port
            answer.modbus_response_frame.modbus_frame = body + Crc16Modbus.calc(body).to_bytes(2, "little")
        else:
            answer.ack_frame.acknowladge = answers.ACKNOWLADGE_ACK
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

    def test_modbus_commands_use_the_requested_port_and_wire_format(self):
        with NamedTemporaryFile() as f:
            frame = bytes.fromhex("010300000001840a")
            f.write(frame)
            f.flush()
            options = ["--target-port", "2", "--modbus-file", f.name]
            for version in (1, 2, 3):
                message, = self.run_example("configuration_mqtt.py", "--cmd", "modbus_1s",
                                            "--protocol-version", str(version), *options)
                req = message.payload.payload_cmd_frame.modbus_one_shot_frame
                self.assertEqual((req.modbus_port, req.modbus_frame), (2, frame))
                self.assertEqual((message.version, bool(message.request_id)), (version, version == 3))
            for interval in (0, 60):
                message, = self.run_example("configuration_mqtt.py", "--cmd", "modbus_p", *options,
                                            "--modbus-cfg-idx", "64", "--modbus-interval", str(interval))
                req = message.payload.payload_cmd_frame.modbus_periodical_frame
                self.assertEqual((req.modbus_port, req.modbus_frame, req.configuration_index,
                                  req.interval, message.request_id), (2, frame, 64, interval, 0))

    def test_only_disabling_a_slot_can_omit_the_frame(self):
        options = ["--cmd", "modbus_p", "--target-port", "1", "--modbus-cfg-idx", "64"]
        msg, = self.run_example("configuration_mqtt.py", *options, "--modbus-interval", "0")
        req = msg.payload.payload_cmd_frame.modbus_periodical_frame
        self.assertEqual((req.configuration_index, req.interval, req.modbus_frame), (64, 0, b""))
        with self.assertRaises(SystemExit) as raised:
            self.run_example("configuration_mqtt.py", *options, "--modbus-interval", "60")
        self.assertEqual(raised.exception.code, 2)

    def test_legacy_reply_routes_never_duplicate_the_command(self):
        gateway = Gateway()
        args = wmb_parser().parse_args(["--host", "localhost", "--gw", "bench", "--node", "22",
                                       "--reply-sink", "sink1", "--reply-sink", "sink0"])
        payload = MBProto().create_diagnostics()
        exchange(gateway, args, payload, timeout=0)
        self.assertEqual(gateway.filters["sink"], ["sink0", "sink1"])
        self.assertEqual(len(gateway.sent), 1)
        self.assertIsNone(gateway.callback)

        def empty(*args):
            msg = protocol.MbMessage(header=0x47, version=1, cmd=protocol.CMD_DIAGNOSTICS)
            msg.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_ACK
            data = MBProto()._add_crc(msg.SerializeToString())
            gateway.callback(SimpleNamespace(source_address=22, data_payload=data))
            return GatewayResultCode.GW_RES_OK

        gateway.send_message = empty
        with self.assertRaisesRegex(RuntimeError, "diagnostic response"):
            exchange(gateway, args, payload, timeout=0)
        self.assertIsNone(gateway.callback)

    def test_reject_legacy_reset_and_bound_command_wait(self):
        gateway = Gateway()
        codec = MBProto(protocol_version=3)
        args = SimpleNamespace(gw="test", sink="sink0", node=22)
        def respond(version, ack):
            def send(*unused):
                msg = protocol.MbMessage(header=codec.PROTOCOL_HEADER, version=version, cmd=protocol.CMD_NETWORK_RESET)
                msg.payload.payload_answer_frame.ack_frame.acknowladge = ack
                gateway.callback(SimpleNamespace(source_address=22, data_payload=codec._add_crc(msg.SerializeToString())))
                return GatewayResultCode.GW_RES_OK
            gateway.send_message = Mock(side_effect=send)

        respond(1, answers.ACKNOWLADGE_ACK)
        with self.assertRaises(TimeoutError):
            exchange(gateway, args, codec.create_network_reset(), timeout=0)
        self.assertIsNone(gateway.callback)
        gateway.send_message.assert_called_once()
        respond(4, answers.ACKNOWLADGE_NACK)
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            exchange(gateway, args, codec.create_network_reset(), timeout=0)
        self.assertIsNone(gateway.callback)
        respond(2, answers.ACKNOWLADGE_ACK)
        self.assertEqual(exchange(gateway, args, codec.create_network_reset(), timeout=0).version, 2)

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

    def test_reply_during_subscription_cannot_confirm_a_later_reset(self):
        gateway, codec = Gateway(), MBProto(protocol_version=3)
        args = SimpleNamespace(gw="bench", sink="sink0", node=22)
        message = protocol.MbMessage(header=0x47, version=3, cmd=protocol.CMD_NETWORK_RESET)
        message.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_ACK
        previous = SimpleNamespace(source_address=22, event_id=1,
                                   data_payload=codec._add_crc(message.SerializeToString()))
        register = gateway.register_uplink_traffic_cb

        def replay(callback, **filters):
            token = register(callback, **filters)
            callback(previous)
            return token

        gateway.register_uplink_traffic_cb = replay
        gateway.send_message = Mock(return_value=GatewayResultCode.GW_RES_OK)
        with self.assertRaises(TimeoutError):
            exchange(gateway, args, codec.create_network_reset(), timeout=0)
        gateway.send_message.assert_called_once()
        self.assertIsNone(gateway.callback)

    def test_gateway_timeout_does_not_hide_device_result_or_repeat_reset(self):
        args = SimpleNamespace(gw="bench", sink="sink0", node=22)
        codec = MBProto(protocol_version=3)
        payload = codec.create_network_reset()
        gateway = Gateway()
        ack = CommandAck(protocol.CMD_NETWORK_RESET)
        event = protocol.MbMessage(header=0x47, version=3, cmd=protocol.CMD_NETWORK_RESET)

        def delayed(*unused):
            data = codec._add_crc(event.SerializeToString())
            respond = Timer(.01, gateway.callback, [SimpleNamespace(source_address=22, data_payload=data)])
            respond.start()
            self.addCleanup(respond.join)
            raise TimeoutError("Cannot get response for request")

        for result in (answers.ACKNOWLADGE_ACK, answers.ACKNOWLADGE_NACK):
            event.payload.payload_answer_frame.ack_frame.acknowladge = result
            for path in ("exchange", "command_ack"):
                with self.subTest(path=path, result=result):
                    gateway.send_message = Mock(side_effect=delayed)

                    def perform():
                        if path == "exchange":
                            exchange(gateway, args, payload, timeout=1)
                        else:
                            subscribe(gateway, args, ack.on_answer)
                            ack.wait(lambda: send(gateway, args, payload), timeout=1)

                    if result == answers.ACKNOWLADGE_ACK:
                        perform()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "WMB rejected"):
                            perform()
                    gateway.send_message.assert_called_once()

        gateway.send_message = Mock(side_effect=TimeoutError("gateway timeout"))
        with self.assertRaisesRegex(TimeoutError, "outcome is unknown"):
            exchange(gateway, args, payload, timeout=.01)
        gateway.send_message.assert_called_once()
        self.assertIsNone(gateway.callback)

    def test_redelivered_slot_ack_cannot_confirm_next_write(self):
        gateway, setup, codec = Gateway(), PeriodicSetup(), MBProto()
        subscribe(gateway, SimpleNamespace(gw="bench", sink="sink0", node=22), setup.on_answer)
        message = protocol.MbMessage(header=0x47, version=3, cmd=protocol.CMD_MODBUS_PERIODICAL)

        def emit(event_id, result=answers.ACKNOWLADGE_ACK):
            message.payload.payload_answer_frame.ack_frame.acknowladge = result
            gateway.callback(SimpleNamespace(source_address=22, event_id=event_id,
                                             data_payload=codec._add_crc(message.SerializeToString())))

        setup.configure(lambda: emit(0), timeout=0)
        with self.assertRaises(TimeoutError):
            setup.configure(lambda: emit(0), timeout=0)
        with self.assertRaisesRegex(RuntimeError, "WMB rejected"):
            setup.configure(lambda: (emit(0), emit(1, answers.ACKNOWLADGE_NACK)), timeout=0)
        setup.configure(lambda: emit(2), timeout=0)

    def test_legacy_poll_ignores_redelivered_event_across_requests(self):
        gateway, codec = Gateway(), MBProto(protocol_version=3)
        codec.target_port = 1
        args = SimpleNamespace(gw="bench", sink="sink0", node=22, period=1,
                               target_port=1, modbus_addr=1)
        readings = []

        def submit(*params):
            if readings:
                gateway.callback(readings[-1])
            value = len(readings) + 1
            reply = protocol.MbMessage(header=0x47, version=1, cmd=protocol.CMD_MODBUS_ONE_SHOT)
            data = reply.payload.payload_answer_frame.modbus_response_frame
            data.modbus_port = 1
            body = bytes.fromhex("010404000000") + bytes([value])
            data.modbus_frame = body + Crc16Modbus.calc(body).to_bytes(2, "little")
            readings.append(SimpleNamespace(source_address=22, event_id=value,
                                            data_payload=codec._add_crc(reply.SerializeToString())))
            gateway.callback(readings[-1])
            return GatewayResultCode.GW_RES_OK

        gateway.send_message = submit
        with patch("time.sleep", side_effect=[None, KeyboardInterrupt]), \
                patch("le_01mq_mqtt.voltage") as show, self.assertRaises(KeyboardInterrupt):
            poll_meter(gateway, args, codec, bytes.fromhex("01040000000271cb"), timeout=.1)
        self.assertEqual([call.args[0].payload.payload_answer_frame.modbus_response_frame.modbus_frame[6]
                          for call in show.call_args_list], [1, 2])

    def test_poll_continues_after_gateway_errors_and_waits_for_slow_meter(self):
        gateway = Gateway()
        original = gateway.send_message
        received = []
        calls = []

        def submit(*params):
            calls.append(params[-1])
            if len(calls) == 1:
                raise TimeoutError("broker unavailable")
            if len(calls) == 2:
                return GatewayResultCode.GW_RES_INVALID_SINK_STATE
            callback = gateway.callback
            gateway.callback = lambda event: received.append(event)
            original(*params)
            gateway.callback = callback
            timer = Timer(.01, callback, [received[-1]])
            timer.start()
            self.addCleanup(timer.join)
            return GatewayResultCode.GW_RES_OK

        gateway.send_message = submit
        args = SimpleNamespace(gw="bench", sink="sink0", node=22, period=.005,
                               target_port=1, modbus_addr=1)
        codec = MBProto(protocol_version=3)
        codec.target_port = 1
        with patch("time.sleep", side_effect=[None] * 6 + [KeyboardInterrupt]), \
                patch("le_01mq_mqtt.voltage") as show, self.assertLogs(level="WARNING") as logs, \
                self.assertRaises(KeyboardInterrupt):
            poll_meter(gateway, args, codec, bytes.fromhex("01040000000271cb"), timeout=.1)
        self.assertEqual(len(calls), 7)
        self.assertEqual(show.call_count, 5)
        self.assertEqual(len(set(calls)), 7)
        self.assertIsNone(gateway.callback)
        self.assertTrue(any("rejected" in line for line in logs.output))
        self.assertTrue(any("timed out" in line for line in logs.output))

    def test_csma_route(self):
        gateway = Mock()
        gateway.send_message.return_value = GatewayResultCode.GW_RES_OK
        args = wmb_parser().parse_args(["--host", "localhost", "--gw", "test", "--node", "22",
                                        "--sink", "sink1", "--csma-hops", "2"])
        send(gateway, args, b"request")
        gateway.send_message.assert_called_once_with("test", "sink1", 22, 77, 66, b"request",
                                                     csma_ca_only=True, hop_limit=2)
        for hops in (0, 16, -1, True, 2.5):
            with self.subTest(hops=hops), self.assertRaises(ValueError):
                route_options(hops)
        parser = wmb_parser()
        with patch.object(parser, "error", side_effect=ValueError), self.assertRaises(ValueError):
            parser.parse_args(["--host", "localhost", "--gw", "test", "--csma-hops", "0"])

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
            raw = codec.create_modbus_oneshot(bytes.fromhex("010300000001840a"))
            ok, error, message = codec.decode_response(raw)
            self.assertTrue(ok, error)
            self.assertEqual(message.version, version)
            self.assertEqual(bool(message.request_id), version == 3)
            message.ClearField("request_id")
            self.assertEqual(raw == codec._add_crc(message.SerializeToString()), version < 3)

    def test_only_current_one_shot_is_delivered(self):
        codec = MBProto(protocol_version=3)
        codec.target_port = 1
        gateway = Gateway()
        args = SimpleNamespace(gw="bench", sink="sink0", node=22)
        requests = [codec.create_modbus_oneshot(bytes.fromhex("010300000001840a")) for _ in range(2)]
        ids = [codec.decode_response(raw)[2].request_id for raw in requests]
        self.assertNotEqual(*ids)

        def emit(version, request_id, raw="010302002a399b"):
            msg = protocol.MbMessage(header=0x47, version=version,
                                     cmd=protocol.CMD_MODBUS_ONE_SHOT, request_id=request_id)
            response = msg.payload.payload_answer_frame.modbus_response_frame
            response.modbus_port = 1
            response.modbus_frame = bytes.fromhex(raw)
            gateway.callback(SimpleNamespace(source_address=22, data_payload=codec._add_crc(msg.SerializeToString())))

        def answer(*unused):
            for version, request_id in ((3, ids[0]), (1, ids[1]), (4, 0), (0, 0)):
                emit(version, request_id)
            emit(4, ids[1])
            emit(4, ids[1])
            return GatewayResultCode.GW_RES_OK

        gateway.send_message = Mock(return_value=GatewayResultCode.GW_RES_OK)
        with self.assertRaises(TimeoutError):
            exchange(gateway, args, requests[0], timeout=0)
        gateway.send_message = answer
        result = exchange(gateway, args, requests[1], timeout=0)
        self.assertEqual((result.version, result.request_id), (4, ids[1]))
        for version in (1, 2):
            def legacy(*unused):
                emit(version, 0, "01030200000000")
                emit(version, 0)
                emit(version, 0)
                return GatewayResultCode.GW_RES_OK
            gateway.send_message = legacy
            result = exchange(gateway, args, requests[1], timeout=0)
            self.assertEqual(result.version, version)
            self.assertEqual(result.payload.payload_answer_frame.modbus_response_frame.modbus_frame,
                             bytes.fromhex("010302002a399b"))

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

    def test_voltage_reports_modbus_exceptions_on_the_selected_route(self):
        message = protocol.MbMessage(cmd=protocol.CMD_MODBUS_ONE_SHOT)
        data = message.payload.payload_answer_frame.modbus_response_frame
        data.modbus_port = 1
        body = bytes.fromhex("01 84 0b")
        data.modbus_frame = body + Crc16Modbus.calc(body).to_bytes(2, "little")
        with self.assertLogs(level="WARNING") as logs:
            voltage(message, message.cmd, 1, 1)
        self.assertIn("0x0B", logs.output[0])
        with self.assertNoLogs(level="WARNING"):
            voltage(message, message.cmd, 2, 1)
            data.modbus_frame = body + b"\x00\x00"
            voltage(message, message.cmd, 1, 1)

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
