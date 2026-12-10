import asyncio
import hashlib
import io
import struct
import threading
from contextlib import redirect_stdout
from dataclasses import replace

import cbor2
import paho.mqtt.client as paho
import wirepas_mesh_messaging as wmm
from smp.header import Header, OP
from wirepas_mqtt_library.topic_helper import TopicGenerator as Topics

import smp_mqtt
from test_mqtt_tls import BrokerFixture


class MqttCommands(BrokerFixture):
    def test_wirepas_gateway_over_mutual_tls(self):
        port = self.broker(require_cert=True, certificate_identity=True)
        args = ['--host', 'localhost', *port, *self.cert, *self.ca, '--gw', 'test', '--node', '22']
        header = struct.pack('<LLHHLLBBHL4x', 0x96F3B83D, 0, 32, 0, 1200, 0, 1, 0, 0, 0)
        content = header + bytes(1200)
        digest = hashlib.sha256(content).digest()
        image = content + struct.pack('<HHBxH', 0x6907, 40, 0x10, 32) + digest
        path = self.root / 'test.bin'
        path.write_bytes(image)
        staged = bytearray()
        active = dict(image=0, slot=0, version='1', active=True, confirmed=True, hash=b'a' * 32)
        slots = [active]
        resets = []
        permit_trial = threading.Event()
        chunks = []
        errors = []
        subscribed = threading.Event()
        peer = paho.Client()
        peer.tls_set(ca_certs=str(self.root / 'ca.pem'), certfile=str(self.root / 'client.pem'),
                     keyfile=str(self.root / 'client.key'))

        routing = []

        def answer(client, userdata, msg):
            try:
                request = wmm.SendDataRequest.from_payload(msg.payload)
                routing.append((request.is_unack_csma_ca, request.hop_limit))
                self.assertEqual((request.destination_address, request.source_endpoint,
                                  request.destination_endpoint), (22, 70, 84))
                data = request.data_payload
                self.assertLessEqual(len(data), 512)
                h = Header.loads(data[:8])
                body = cbor2.loads(data[8:])
                cmd = (h.group_id, h.command_id, h.op)
                if cmd == (0, 6, OP.READ):
                    response = dict(buf_size=512, buf_count=1)
                elif cmd == (0, 0, OP.WRITE):
                    response = dict(rc=8) if body['d'] == 'unsupported' else dict(r=body['d'])
                elif cmd == (1, 0, OP.READ):
                    response = dict(images=slots)
                elif cmd == (1, 1, OP.WRITE):
                    self.assertEqual(body['off'], len(staged))
                    staged.extend(body['data'])
                    chunks.append(len(data))
                    response = dict(off=len(staged))
                    if len(staged) == len(image):
                        self.assertEqual(staged, image)
                        slots.append(dict(image=0, slot=1, version='2', hash=digest, pending=False))
                        response['match'] = True
                elif cmd == (1, 0, OP.WRITE):
                    self.assertEqual(body, dict(hash=digest, confirm=False))
                    slots[1]['pending'] = permit_trial.is_set()
                    response = dict(images=slots)
                elif cmd == (0, 5, OP.WRITE):
                    resets.append(True)
                    response = {}
                else:
                    self.fail(f'unexpected SMP request: {h}')
                body = cbor2.dumps(response)
                frame = replace(h, op=OP(h.op + 1), length=len(body)).BYTES + body
                # Deliver the WMB response before acknowledging the gateway send.
                for part in (frame[:9], frame[9:]):
                    if part:
                        uplink = wmm.ReceivedDataEvent('test', 'sink0', 0, 22, 1, 84, 70, 0, 0, data=part)
                        client.publish(Topics.make_received_data_topic('test', 'sink0', 208, 84, 70),
                                       uplink.payload, qos=1)
                ack = wmm.SendDataResponse(request.req_id, 'test', wmm.GatewayResultCode.GW_RES_OK, 'sink0')
                client.publish(Topics.make_send_data_response_topic('test', 'sink0'), ack.payload, qos=1)
            except Exception as error:
                errors.append(error)

        peer.on_connect = lambda c, u, f, rc: c.subscribe(Topics.make_send_data_request_topic('test', 'sink0'), qos=1)
        peer.on_subscribe = lambda *unused: subscribed.set()
        peer.on_message = answer
        peer.connect('localhost', int(port[1]))
        peer.loop_start()
        self.addCleanup(peer.loop_stop)
        self.addCleanup(peer.disconnect)
        self.assertTrue(subscribed.wait(4))

        def command(*words):
            output = io.StringIO()
            try:
                with redirect_stdout(output):
                    asyncio.run(asyncio.wait_for(smp_mqtt.main(smp_mqtt.parser().parse_args(args + list(words))), 8))
            finally:
                if errors:
                    raise errors[0]
            return output.getvalue()

        self.assertIn('ack echo', command('echo', 'ack echo'))
        self.assertEqual(set(routing), {(False, 0)})
        routing.clear()
        self.assertIn('bounded', command('--csma-hops', '2', 'echo', 'bounded'))
        self.assertEqual(set(routing), {(True, 2)})
        with self.assertRaisesRegex(RuntimeError, 'WMB rejected EchoWrite'):
            command('echo', 'unsupported')
        self.assertIn('confirmed', command('image-list'))
        active['confirmed'] = False
        with self.assertRaisesRegex(RuntimeError, 'rollback slot'):
            command('upload', str(path))
        active['confirmed'] = True
        self.assertIn(digest.hex(), command('upload', str(path)))
        self.assertGreater(len(chunks), 2)
        self.assertFalse(slots[1]['pending'])
        self.assertFalse(resets)
        with self.assertRaisesRegex(RuntimeError, 'requested hash'):
            command('test', 'ab' * 32)
        with self.assertRaisesRegex(RuntimeError, 'did not mark'):
            command('test', digest.hex())
        permit_trial.set()
        self.assertIn(digest.hex(), command('test', digest.hex()))
        with self.assertRaisesRegex(RuntimeError, 'already pending'):
            command('upload', str(path))
        self.assertFalse(resets)
        self.assertIn('acknowledged', command('reset'))
        self.assertEqual(resets, [True])
