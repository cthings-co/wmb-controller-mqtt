import asyncio
import threading
import unittest
from dataclasses import replace
from types import SimpleNamespace

from smp.header import OP
from smp.os_management import EchoWriteResponse
from smpclient.requests.os_management import EchoWrite
from smpclient.transport import SMPTransportDisconnected
from wirepas_mesh_messaging import GatewayResultCode

from mqtt_smp_transport import MqttSMPTransport


class Gateway:
    def __init__(self):
        self.callback = None
        self.sends = []
        self.status = GatewayResultCode.GW_RES_OK

    def register_uplink_traffic_cb(self, callback, **filters):
        self.callback = callback
        self.filters = filters
        return 0

    def unregister_uplink_traffic_cb(self, identifier):
        assert identifier == 0
        self.callback = None

    def send_message(self, *args):
        self.sends.append(args)
        return self.status


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = Gateway()
        self.transport = MqttSMPTransport(self.gateway, 'gw', 'sink1')
        await self.transport.connect('22', 1)
        self.addAsyncCleanup(self.transport.disconnect)
        self.req = EchoWrite(d='x', sequence=4)
        self.resp = EchoWriteResponse(r='x', sequence=4)

    def packet(self, data, node=22):
        return SimpleNamespace(source_address=node, data_payload=data, event_id=object())

    async def test_route_late_replies_and_fragments(self):
        await self.transport.send(self.req.BYTES)
        self.assertEqual(self.gateway.filters, dict(gateway='gw', sink='sink1', src_ep=84, dst_ep=70))
        self.assertEqual(self.gateway.sends, [('gw', 'sink1', 22, 70, 84, self.req.BYTES)])
        receive = self.gateway.callback
        receive(self.packet(self.resp.BYTES, node=21))
        for change in (dict(sequence=3), dict(op=OP.READ_RSP), dict(group_id=1), dict(command_id=5)):
            receive(self.packet(replace(self.resp.header, **change).BYTES + self.resp.BYTES[8:]))
        self.assertFalse(self.transport._reply.result.done())
        first = self.packet(self.resp.BYTES[:9])
        receive(first)
        receive(first)
        receive(self.packet(self.resp.BYTES[9:]))
        self.assertEqual(await self.transport.receive(), self.resp.BYTES)
        self.assertIsNone(self.gateway.callback)

    async def test_timeout_unsubscribes_and_old_callback_cannot_finish_next_request(self):
        await self.transport.send(self.req.BYTES)
        old_callback = self.gateway.callback
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.transport.receive(), 0.02)
        self.assertIsNone(self.gateway.callback)
        await self.transport.send(self.req.BYTES)
        old_callback(self.packet(self.resp.BYTES))
        self.assertFalse(self.transport._reply.result.done())
        await self.transport.disconnect()
        self.assertIsNone(self.gateway.callback)

    async def test_gateway_error_and_size_limits(self):
        self.gateway.status = GatewayResultCode.GW_RES_SINK_TIMEOUT
        with self.assertRaisesRegex(RuntimeError, 'rejected'):
            await self.transport.send_and_receive(self.req.BYTES)
        self.assertIsNone(self.gateway.callback)
        self.transport.initialize(32)
        with self.assertRaises(ValueError):
            await self.transport.send(bytes(33))
        self.assertEqual(len(self.gateway.sends), 1)
        self.gateway.status = GatewayResultCode.GW_RES_OK
        for data in (replace(self.resp.header, length=65535).BYTES, self.resp.BYTES + b'x'):
            await self.transport.send(self.req.BYTES)
            self.gateway.callback(self.packet(data))
            with self.assertRaises(ValueError):
                await self.transport.receive()
            self.assertIsNone(self.gateway.callback)

    async def test_disconnect_wakes_receiver(self):
        await self.transport.send(self.req.BYTES)
        waiting = asyncio.create_task(self.transport.receive())
        await asyncio.sleep(0)
        await self.transport.disconnect()
        with self.assertRaises(SMPTransportDisconnected):
            await asyncio.wait_for(waiting, 1)

    async def test_repeated_cancellation_keeps_submission_serialized(self):
        entered, release = threading.Event(), threading.Event()

        def slow_send(*args):
            entered.set()
            release.wait(2)
            return GatewayResultCode.GW_RES_OK

        self.gateway.send_message = slow_send
        task = asyncio.create_task(self.transport.send_and_receive(self.req.BYTES))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
            done, _ = await asyncio.wait([task], timeout=0.05)
            self.assertFalse(done, "The blocking gateway call is still running")
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNone(self.gateway.callback)
