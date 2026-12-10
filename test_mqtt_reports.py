import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from mbproto import mb_protocol_pb2 as protocol
from mbproto.mb_protocol_iface import MBProto

from mqtt_wmb import subscribe, subscribe_reports
from reports_mqtt import arguments, show_report


class Reports(unittest.TestCase):
    def setUp(self):
        self.codec = MBProto()
        self.gateway = Mock()
        self.args = SimpleNamespace(node=22, gw="test", sink="sink0", protocol_version=1)
        self.seen = []
        subscribe_reports(self.gateway, self.args, self.seen.append)
        calls = self.gateway.register_uplink_traffic_cb.call_args_list
        self.assertEqual([call.kwargs for call in calls], [
            dict(gateway="test", sink="sink0", src_ep=66, dst_ep=77),
            dict(gateway="test", sink="sink0", src_ep=78, dst_ep=67)])
        self.periodic, self.sniffer = [call.args[0] for call in calls]

    def packet(self, version, slot, *, port=2, request_id=0, command=None, ack=False):
        if command is None:
            command = protocol.CMD_MODBUS_PERIODICAL if slot else protocol.CMD_MODBUS_ONE_SHOT
        msg = protocol.MbMessage(header=self.codec.PROTOCOL_HEADER, version=version,
                                 cmd=command, request_id=request_id)
        answer = msg.payload.payload_answer_frame
        if ack:
            answer.ack_frame.SetInParent()
        else:
            data = answer.modbus_response_frame
            data.modbus_port = port
            data.configuration_index = slot
            # Deliberately keep an incomplete RTU frame for the raw sniffer.
            data.modbus_frame = bytes.fromhex("01 04 00")
        return SimpleNamespace(source_address=22, data_payload=self.codec._add_crc(msg.SerializeToString()))

    def test_sniffer_port_and_multiple_sinks(self):
        options = ["--host", "localhost", "--gw", "test", "--node", "22", "--reports", "sniffer",
                   "--target-port", "2"]
        for extra, sinks in (([], "sink0"), (["--all-sinks"], None),
                             (["--sink", "a", "--sink", "b"], ["a", "b"])):
            args = arguments(options + extra)
            gateway = Mock()
            seen = []
            subscribe_reports(gateway, args, seen.append, reports=args.reports, port=args.target_port)
            gateway.register_uplink_traffic_cb.assert_called_once()
            call = gateway.register_uplink_traffic_cb.call_args
            self.assertEqual(call.kwargs, dict(gateway="test", sink=sinks, src_ep=78, dst_ep=67))
            receive = call.args[0]
            receive(self.packet(3, 0, port=1))
            receive(self.packet(3, 1))
            receive(self.packet(4, 0, port=2))
            self.assertEqual([msg.version for msg in seen], [4])
            gateway.send_message.assert_not_called()

    def test_keep_raw_sniffer_requests_and_bad_crc(self):
        self.sniffer(self.packet(3, 0))
        message, = self.seen
        for frame, status in (("010300000001840a", "ok"), ("0103000000018400", "bad"), ("01", "short")):
            message.payload.payload_answer_frame.modbus_response_frame.modbus_frame = bytes.fromhex(frame)
            with self.assertLogs(level="INFO") as logs:
                show_report(message)
            self.assertIn("CRC " + status, logs.output[0])
            self.assertIn(bytes.fromhex(frame).hex(" "), logs.output[0])

    def test_passive_reports_across_versions(self):
        for version in (1, 2, 3, 4):
            self.periodic(self.packet(version, 64))
            self.sniffer(self.packet(version, 0))
        self.assertEqual([msg.version for msg in self.seen], [1, 1, 2, 2, 3, 3, 4, 4])
        with self.assertLogs(level="INFO") as log:
            for msg in self.seen[-2:]:
                show_report(msg)
        self.assertIn("Periodic port 2 slot 64: 01 04 00", log.output[0])
        self.assertIn("Sniffer port 2: 01 04 00", log.output[1])
        self.gateway.send_message.assert_not_called()

    def test_wrong_route_envelope_and_direct_responses_are_ignored(self):
        for callback, slot in ((self.sniffer, 0), (self.periodic, 1)):
            callback(self.packet(0, slot))
            callback(self.packet(3, slot, ack=True))
            callback(self.packet(3, slot, request_id=123))
            callback(self.packet(3, slot, port=0))
            packet = self.packet(3, slot)
            callback(SimpleNamespace(source_address=21, data_payload=packet.data_payload))
            callback(SimpleNamespace(source_address=22, data_payload=packet.data_payload[:-1]))
        self.periodic(self.packet(3, 0))
        self.periodic(self.packet(3, 0, command=protocol.CMD_MODBUS_PERIODICAL))
        self.sniffer(self.packet(3, 1))
        self.sniffer(self.packet(3, 1, command=protocol.CMD_MODBUS_ONE_SHOT))
        self.assertEqual(self.seen, [])

    def test_continuous_example_receives_v3_data_with_legacy_command_version(self):
        subscribe(self.gateway, self.args, self.seen.append)
        callback = self.gateway.register_uplink_traffic_cb.call_args.args[0]
        callback(self.packet(3, 1))
        self.assertEqual([message.version for message in self.seen], [3])
