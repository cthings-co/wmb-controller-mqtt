"""MCUmgr transport for one WMB through the Wirepas MQTT gateway API."""
import asyncio
from concurrent.futures import Future
from threading import Lock

from smp.header import Header, OP
from smpclient.transport import SMPTransport, SMPTransportDisconnected
from wirepas_mesh_messaging import GatewayResultCode

from mqtt_wmb import route_options, unicast

HOST_EP = 70
WMB_EP = 84
MTU = 512


class _Reply:
    """One bounded response, shared by the gateway worker and the asyncio client."""

    def __init__(self, node, request):
        self.node = node
        self.request = request
        self.result = Future()
        self.buffer = bytearray()
        self.length = 0
        self.event_ids = set()
        self.lock = Lock()

    def close(self):
        with self.lock:
            if not self.result.done():
                self.result.set_result(None)

    def on_packet(self, event):
        payload = event.data_payload
        if event.source_address != self.node or not payload:
            return
        with self.lock:
            if self.result.done() or event.event_id in self.event_ids:
                return
            if not self.buffer:
                if len(payload) < Header.SIZE:
                    return
                try:
                    header = Header.loads(payload[:Header.SIZE])
                except ValueError:
                    return
                if (header.sequence != self.request.sequence or header.op != self.request.op + 1
                        or header.group_id != self.request.group_id
                        or header.command_id != self.request.command_id):
                    return
                self.length = Header.SIZE + header.length
            if self.length > MTU or len(self.buffer) + len(payload) > self.length:
                self.result.set_result(ValueError("SMP response exceeds its declared length or MTU"))
                return
            # MQTT QoS 1 can redeliver a gateway event. Only retain IDs of
            # accepted, nonempty fragments, bounded by the response MTU.
            self.event_ids.add(event.event_id)
            self.buffer.extend(payload)
            if len(self.buffer) == self.length:
                self.result.set_result(bytes(self.buffer))


class MqttSMPTransport(SMPTransport):
    """Use one gateway/sink and one outstanding request per session."""

    def __init__(self, interface, gateway, sink, *, csma_hops=None):
        self._route = route_options(csma_hops)
        self.interface = interface
        self.gateway = gateway
        self.sink = sink
        self.node = None
        self._reply = None
        self._subscription = None
        self._session = None
        self._request_lock = asyncio.Lock()

    @property
    def session(self):
        return self._session

    @property
    def mtu(self):
        return MTU

    @property
    def max_unencoded_size(self):
        return min(MTU, super().max_unencoded_size)

    async def connect(self, address, timeout_s):
        node = unicast(str(address))
        await self.disconnect()
        self.node = node
        self._session = object()
        self._smp_server_transport_buffer_size = None

    def _release(self, reply):
        if reply is not None and self._reply is reply:
            reply.close()
            self.interface.unregister_uplink_traffic_cb(self._subscription)
            self._reply = self._subscription = None

    async def disconnect(self):
        self.node = self._session = None
        self._release(self._reply)

    async def send(self, data):
        if self.node is None:
            raise SMPTransportDisconnected("MQTT SMP session is closed")
        if self._reply is not None:
            raise RuntimeError("An SMP request is already in flight")
        if not Header.SIZE <= len(data) <= self.max_unencoded_size:
            raise ValueError("Invalid WMB SMP request size")
        header = Header.loads(data[:Header.SIZE])
        if header.op not in (OP.READ, OP.WRITE) or header.length != len(data) - Header.SIZE:
            raise ValueError("Invalid SMP request header")

        reply = _Reply(self.node, header)
        self._subscription = self.interface.register_uplink_traffic_cb(
            reply.on_packet, gateway=self.gateway, sink=self.sink, src_ep=WMB_EP, dst_ep=HOST_EP)
        self._reply = reply
        try:
            # The gateway API waits for its own submission acknowledgement. An
            # uplink can arrive first. Cancellation must drain the blocking call.
            submit = asyncio.create_task(asyncio.to_thread(
                self.interface.send_message, self.gateway, self.sink, self.node, HOST_EP, WMB_EP, data,
                **self._route))
            try:
                status = await asyncio.shield(submit)
            except asyncio.CancelledError:
                # A second cancellation (e.g. shutdown during timeout cleanup)
                # cannot stop the worker thread. Keep the route busy until it exits.
                finished = asyncio.gather(submit, return_exceptions=True)
                while not finished.done():
                    try:
                        await asyncio.shield(finished)
                    except asyncio.CancelledError:
                        continue
                raise
            if self._reply is not reply:
                raise SMPTransportDisconnected("MQTT SMP session changed")
            if status != GatewayResultCode.GW_RES_OK:
                raise RuntimeError(f"Gateway {self.gateway}/{self.sink} rejected SMP send: {status}")
        except BaseException:
            self._release(reply)
            raise

    async def receive(self):
        reply = self._reply
        if reply is None:
            raise SMPTransportDisconnected("No pending MQTT SMP request")
        try:
            data = await asyncio.shield(asyncio.wrap_future(reply.result))
            if data is None:
                raise SMPTransportDisconnected("MQTT SMP session closed while receiving")
            if isinstance(data, ValueError):
                raise data
            return data
        finally:
            self._release(reply)

    async def send_and_receive(self, data):
        session = self._session
        async with self._request_lock:
            if session is None or session is not self._session:
                raise SMPTransportDisconnected("MQTT SMP session changed")
            await self.send(data)
            return await self.receive()
