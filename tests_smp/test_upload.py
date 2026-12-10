"""Use the real SMP client with an in-process MQTT route."""
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import cbor2
from smp.error import MGMT_ERR
from smp.header import OP, GroupId
from smp.image_management import ImageState, ImageUploadWriteResponse
from smpclient import SMPClient
from smpclient.requests.image_management import ImageStatesRead, ImageStatesWrite, ImageUploadWrite
from smpclient.requests.os_management import ResetWrite
from smpclient.transport import SMPTransportDisconnected

from wirepas_mesh_messaging import GatewayResultCode

import smp_mqtt
from mqtt_smp_transport import MqttSMPTransport
from smp_mqtt import MqttSMPClient


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = MqttSMPTransport(None, "test", "sink0")
        await self.transport.connect("22", 1)
        self.client = MqttSMPClient(self.transport, "22")
        self.addAsyncCleanup(self.transport.disconnect)
        self.chunk = ImageUploadWrite(off=40, data=b"abcd")

    async def test_only_writes_accept_a_matching_zero_status(self):
        for message in (ResetWrite(), ImageStatesWrite(hash=b"x" * 32), ImageStatesRead()):
            group = message.header.group_id
            other = GroupId.OS_MANAGEMENT if group == GroupId.IMAGE_MANAGEMENT else GroupId.IMAGE_MANAGEMENT
            cases = (
                (message._ErrorV1, {"rc": MGMT_ERR.EOK}, True),
                (message._ErrorV1, {"rc": MGMT_ERR.EUNKNOWN}, False),
                (message._ErrorV2, {"err": {"group": group, "rc": 0}}, True),
                (message._ErrorV2, {"err": {"group": group, "rc": 1}}, False),
                (message._ErrorV2, {"err": {"group": other, "rc": 0}}, False),
            )
            for model, result, ok in cases:
                with self.subTest(message=type(message).__name__, result=result):
                    data = cbor2.dumps(result)
                    op = OP.READ_RSP if message.header.op == OP.READ else OP.WRITE_RSP
                    header = replace(message.header, op=op, length=len(data))
                    response = model.loads(bytes(header) + data)
                    client = SimpleNamespace(request=AsyncMock(return_value=response))
                    if ok and op == OP.WRITE_RSP:
                        await smp_mqtt.request(client, message)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "rejected"):
                            await smp_mqtt.request(client, message)
                    client.request.assert_awaited_once_with(message)

    async def test_upload_does_not_loop_on_rewinding_offsets(self):
        replies = [ImageUploadWriteResponse(off=1), ImageUploadWriteResponse(off=0)]
        with patch.object(SMPClient, "request", AsyncMock(side_effect=replies)) as send:
            stream = self.client.upload(bytes(1024))
            self.assertEqual(await anext(stream), 1)
            with self.assertRaisesRegex(RuntimeError, "offset"):
                await anext(stream)
            self.assertEqual(send.await_count, 2)

    async def test_staged_image_cannot_be_pending_after_upload(self):
        digest = b"x" * 32
        active = ImageState(slot=0, version="1", active=True, confirmed=True, hash=b"a" * 32)
        path = Mock()
        path.suffix, path.read_bytes.return_value = ".bin", b"firmware"

        async def upload(image):
            yield len(image)

        for flag in ("pending", "permanent"):
            staged = ImageState(slot=1, version="2", hash=digest, **{flag: True})
            with self.subTest(flag=flag), patch.object(smp_mqtt.ImageInfo, "load_file") as load, \
                    patch.object(smp_mqtt, "image_slots", AsyncMock(side_effect=[[active], [active, staged]])):
                load.return_value.get_tlv.return_value.value = digest
                with self.assertRaisesRegex(RuntimeError, "pending"):
                    await smp_mqtt.run(SimpleNamespace(upload=upload), SimpleNamespace(command="upload", image=path))

    async def test_trial_rejects_an_active_image_change(self):
        args = SimpleNamespace(command="test", hash=b"x" * 32)
        current = ImageState(slot=0, version="1", active=True, confirmed=True, hash=b"a" * 32)
        next_image = ImageState(slot=1, version="2", hash=args.hash)
        after = [current.model_copy(update={"hash": b"b" * 32}), next_image.model_copy(update={"pending": True})]
        with patch.object(smp_mqtt, "image_slots", AsyncMock(side_effect=[[current, next_image], after])), \
                patch.object(smp_mqtt, "request", AsyncMock()) as select:
            with self.assertRaisesRegex(RuntimeError, "active image"):
                await smp_mqtt.run(None, args)
            self.assertEqual(select.await_count, 1)

    async def test_full_upload_with_lost_request_and_reply(self):
        image = bytes(range(250)) * 6
        staged = bytearray()
        attempts = []
        interface = self.transport.interface = SimpleNamespace(callback=None)

        def subscribe(callback, **kwargs):
            interface.callback = callback
            return 1

        def send(gateway, sink, node, source, destination, payload, **kwargs):
            request = ImageUploadWrite.loads(payload)
            attempts.append(request)
            n = len(attempts)
            if n != 2 and request.off == len(staged):
                staged.extend(request.data)
            if n not in (2, 4):
                reply = ImageUploadWriteResponse(off=len(staged), sequence=request.sequence)
                interface.callback(SimpleNamespace(data_payload=reply.BYTES, source_address=node,
                                                   event_id=n))
            return GatewayResultCode.GW_RES_OK

        interface.register_uplink_traffic_cb = subscribe
        interface.unregister_uplink_traffic_cb = lambda token: setattr(interface, "callback", None)
        interface.send_message = send
        offsets = [off async for off in self.client.upload(image, subsequent_timeout_s=0.15)]
        self.assertEqual(staged, image)
        self.assertEqual(offsets, sorted(set(offsets)))
        self.assertEqual(offsets[-1], len(image))
        self.assertEqual(len(attempts), len(offsets) + 2)
        for original, retry in [(attempts[1], attempts[2]), (attempts[3], attempts[4])]:
            self.assertEqual((original.off, original.data), (retry.off, retry.data))
            self.assertNotEqual(original.sequence, retry.sequence)
        self.assertIsNone(interface.callback)

    async def test_reconnect_between_chunks_stops_upload(self):
        async def answer(chunk, timeout_s):
            return ImageUploadWriteResponse(off=len(chunk.data))

        with patch.object(SMPClient, "request", AsyncMock(side_effect=answer)) as send:
            stream = self.client.upload(bytes(1024))
            self.assertGreater(await anext(stream), 0)
            await self.transport.connect("21", 1)
            with self.assertRaises(SMPTransportDisconnected):
                await anext(stream)
            self.assertEqual(send.await_count, 1)

    async def test_loss_and_stall_share_retries_and_refresh_sequence(self):
        ack = ImageUploadWriteResponse(off=44)
        with patch.object(SMPClient, "request", AsyncMock(side_effect=[
                TimeoutError(), ImageUploadWriteResponse(off=40), TimeoutError(), ack])) as send:
            self.assertIs(await self.client.request(self.chunk), ack)
            packets = [call.args[0] for call in send.await_args_list]
            self.assertEqual(len({packet.sequence for packet in packets}), 4)
            self.assertTrue(all((p.off, p.data) == (40, b"abcd") for p in packets))

    async def test_retry_limit_and_terminal_errors(self):
        for result, attempts, error in ((TimeoutError(), 4, TimeoutError),
                                         (ImageUploadWriteResponse(off=40), 4, RuntimeError),
                                         (ImageUploadWriteResponse(off=44, rc=8), 1, RuntimeError),
                                         (ImageUploadWriteResponse(off=44, match=False), 1, RuntimeError),
                                         (ImageUploadWriteResponse(off=45), 1, RuntimeError)):
            with self.subTest(result=result), patch.object(
                    SMPClient, "request", AsyncMock(side_effect=[result] * attempts)) as send:
                with self.assertRaises(error):
                    await self.client.request(self.chunk)
                self.assertEqual(send.await_count, attempts)

    async def test_reset_and_session_change_are_not_retried(self):
        with patch.object(SMPClient, "request", AsyncMock(side_effect=TimeoutError)) as send:
            with self.assertRaises(TimeoutError):
                await self.client.request(ResetWrite())
            self.assertEqual(send.await_count, 1)

        async def change(*args):
            await self.transport.connect("21", 1)
            raise TimeoutError

        with patch.object(SMPClient, "request", AsyncMock(side_effect=change)) as send:
            with self.assertRaises(SMPTransportDisconnected):
                await self.client.request(self.chunk)
            self.assertEqual(send.await_count, 1)
