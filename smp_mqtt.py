"""Manage the WMB host's MCUboot images through a Wirepas MQTT gateway."""
import argparse
import asyncio
import logging
from contextlib import closing
from pathlib import Path
from struct import error as StructError

from smpclient import SMPClient
from smpclient.exceptions import SMPClientException
from smpclient.generics import error_v1, error_v2, success
from smpclient.mcuboot import IMAGE_TLV, ImageInfo, MCUBootImageError
from smpclient.requests.image_management import ImageStatesRead, ImageStatesWrite, ImageUploadWrite
from smpclient.requests.os_management import EchoWrite, ResetWrite
from smpclient.transport import SMPTransportDisconnected

from mqtt_smp_transport import MqttSMPTransport
from mqtt_wmb import connect, mqtt_parser


class MqttSMPClient(SMPClient):
    """The native Wirepas retry policy does not run on the MQTT transport."""

    def __init__(self, transport, address, timeout_s=30):
        super().__init__(transport, address, timeout_s)
        self.transport = transport

    async def upload(self, *args, **kwargs):
        session = self.transport.session
        async for offset in super().upload(*args, **kwargs):
            if self.transport.session is not session:
                raise SMPTransportDisconnected("MQTT session changed during upload")
            yield offset
            # A caller can disconnect or select another WMB while reporting progress.
            if self.transport.session is not session:
                raise SMPTransportDisconnected("MQTT session changed during upload")

    async def request(self, request, timeout_s=None):
        if not isinstance(request, ImageUploadWrite):
            return await super().request(request, timeout_s)

        session = self.transport.session
        for attempt in range(4):
            try:
                reply = await super().request(request, timeout_s)
            except TimeoutError:
                if attempt == 3:
                    raise
            else:
                if not success(reply):
                    return reply
                if reply.rc not in (None, 0) or reply.match is False:
                    raise RuntimeError(f"WMB rejected image data at offset {request.off}")
                if reply.off is not None and reply.off < request.off:
                    raise RuntimeError(f"WMB moved the image offset back to {reply.off}")
                if (reply.off is not None and request.sha is None
                        and reply.off > request.off + len(request.data)):
                    raise RuntimeError("WMB acknowledged unsent image data")
                if reply.off != request.off:
                    return reply
            if self.transport.session is not session:
                raise SMPTransportDisconnected("MQTT session changed during upload")
            if attempt == 3:
                raise RuntimeError(f"Image upload stalled at offset {request.off}")
            logging.warning("Retrying image offset %d (%d/3)", request.off, attempt + 1)
            # Allocate a fresh SMP sequence so a late reply cannot confirm this attempt.
            request = ImageUploadWrite(off=request.off, data=request.data, image=request.image,
                                       len=request.len, sha=request.sha, upgrade=request.upgrade)


def image_hash(value):
    try:
        digest = bytes.fromhex(value)
    except ValueError:
        digest = b""
    if len(digest) != 32:
        raise argparse.ArgumentTypeError("expected a SHA-256 MCUboot image hash")
    return digest


def parser():
    cli = mqtt_parser(require_node=True, transmit=True)
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("echo").add_argument("text", nargs="?", default="hello")
    commands.add_parser("image-list")
    commands.add_parser("upload").add_argument("image", type=Path, help="signed MCUboot binary")
    commands.add_parser("test").add_argument("hash", type=image_hash, help="standby image hash")
    commands.add_parser("reset")
    return cli


async def request(client, message):
    response = await client.request(message)
    # Legacy servers can acknowledge a write with an explicit zero status.
    # Reads still require data, and trial selection is verified by reading it back.
    if isinstance(message, (ResetWrite, ImageStatesWrite)):
        if error_v1(response) and response.rc == 0:
            return response
        if error_v2(response) and response.err.group == message.header.group_id and response.err.rc == 0:
            return response
    if not success(response):
        raise RuntimeError(f"WMB rejected {type(message).__name__}: {response}")
    return response


async def image_slots(client):
    state = await request(client, ImageStatesRead())
    return [slot for slot in state.images if slot.image in (0, None)]


async def update_slots(client, *, previous=None):
    slots = await image_slots(client)
    active = [s for s in slots if s.slot == 0]
    if len(active) != 1 or not active[0].active or not active[0].confirmed:
        raise RuntimeError("The active image is unconfirmed or unknown; preserve its rollback slot")
    if previous is not None and active[0].hash != previous.hash:
        raise RuntimeError("The active image changed during the operation")
    standby = [s for s in slots if s.slot == 1]
    if len(standby) > 1 or any(s.active for s in standby):
        raise RuntimeError("Ambiguous WMB standby slot")
    return active[0], standby[0] if standby else None


async def run(client, args):
    if args.command == "echo":
        reply = await request(client, EchoWrite(d=args.text))
        if reply.r != args.text:
            raise RuntimeError("WMB returned a different echo")
        print(reply.r)
    elif args.command == "image-list":
        for slot in await image_slots(client):
            flags = [name for name in ("active", "confirmed", "pending", "permanent")
                     if getattr(slot, name)]
            print(slot.slot, slot.version, slot.hash.hex() if slot.hash else "-", *flags)
    elif args.command == "upload":
        if args.image.suffix.lower() == ".hex":
            raise ValueError("upload requires a signed MCUboot binary")
        try:
            digest = ImageInfo.load_file(str(args.image)).get_tlv(IMAGE_TLV.SHA256).value
        except (StructError, MCUBootImageError) as error:
            raise ValueError(f"Invalid MCUboot image: {error}") from error
        if len(digest) != 32:
            raise ValueError("Invalid MCUboot SHA-256 digest")
        active, standby = await update_slots(client)
        if standby is not None and (standby.pending or standby.permanent):
            raise RuntimeError("An image is already pending; preserve the standby slot")
        if standby is None or standby.hash != digest:
            image = args.image.read_bytes()
            previous = -1
            async for offset in client.upload(image):
                if not previous < offset <= len(image):
                    raise RuntimeError(f"Invalid SMP upload progress at offset {offset}")
                previous = offset
            _, standby = await update_slots(client, previous=active)
            if standby is not None and (standby.pending or standby.permanent):
                raise RuntimeError("An update became pending during upload. Check the image list before reset.")
        if standby is None or standby.hash != digest:
            raise RuntimeError("WMB standby hash does not match the requested image")
        print(f"Staged {digest.hex()}")
    elif args.command == "test":
        active, standby = await update_slots(client)
        if standby is None or standby.hash != args.hash or standby.permanent:
            raise RuntimeError("The requested hash is not available for a trial boot")
        if not standby.pending:
            await request(client, ImageStatesWrite(hash=args.hash, confirm=False))
            _, standby = await update_slots(client, previous=active)
            if standby is None or standby.hash != args.hash or not standby.pending or standby.permanent:
                raise RuntimeError("WMB did not mark the requested standby image for a trial")
        print(f"Trial selected for the next reset: {args.hash.hex()}")
    elif args.command == "reset":
        await request(client, ResetWrite())
        print("WMB acknowledged reset")


async def main(args):
    with closing(connect(args)) as interface:
        transport = MqttSMPTransport(interface, args.gw, args.sink, csma_hops=args.csma_hops)
        client = MqttSMPClient(transport, str(args.node))
        try:
            await client.connect()
            await run(client, args)
        finally:
            await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main(parser().parse_args()))
    except (OSError, RuntimeError, ValueError, SMPClientException, SMPTransportDisconnected) as error:
        raise SystemExit(str(error)) from None
