"""Minimal periodic DNS-SD announcement for Kiosk Satellite's fleet parser."""
import asyncio
import ipaddress
import logging
import socket
import struct

_LOGGER = logging.getLogger(__name__)
SERVICE = "_kiosk-satellite._tcp.local"
GROUP = ("224.0.0.251", 5353)
ANNOUNCE_INTERVAL = 25


def dns_name(name):
    result = b""
    for label in name.rstrip(".").split("."):
        data = label.encode("utf8")
        if not 0 < len(data) < 64:
            raise ValueError("invalid DNS label")
        result += bytes([len(data)]) + data
    return result + b"\0"


def record(name, kind, ttl, data, unique=False):
    return dns_name(name) + struct.pack("!HHIH", kind, 0x8001 if unique else 1, ttl, len(data)) + data


def announcement(device_id, display_name, ip, port, ttl=120):
    instance = f"ks-{device_id}.{SERVICE}"
    host = f"ks-{device_id}.local"
    txt = []
    for value in (f"id={device_id}", f"name={display_name}", "version=bridge-0.5", f"port={port}"):
        raw = value.encode("utf-8")
        if len(raw) > 255:
            raise ValueError("mDNS TXT record too long")
        txt.append(bytes([len(raw)]) + raw)
    records = [
        record("_services._dns-sd._udp.local", 12, ttl, dns_name(SERVICE)),
        record(SERVICE, 12, ttl, dns_name(instance)),
        record(instance, 33, ttl, struct.pack("!HHH", 0, 0, port) + dns_name(host), True),
        record(instance, 16, ttl, b"".join(txt), True),
        record(host, 1, ttl, ipaddress.IPv4Address(ip).packed, True),
    ]
    return struct.pack("!HHHHHH", 0, 0x8400, 0, len(records), 0, 0) + b"".join(records)


class Announcer:
    def __init__(self, ip, packet, goodbye):
        self.ip, self.packet, self.goodbye = ip, packet, goodbye
        self.sock = None
        self.task = None

    async def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.ip))
        self.task = asyncio.create_task(self._run())

    async def _run(self):
        while True:
            try:
                self.sock.sendto(self.packet, GROUP)
            except OSError as err:
                _LOGGER.debug("Could not send mDNS announcement on %s: %s", self.ip, err)
            await asyncio.sleep(ANNOUNCE_INTERVAL)

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.exception("Virtual phone mDNS announcer stopped unexpectedly")
        if self.sock:
            try:
                self.sock.sendto(self.goodbye, GROUP)
            except OSError:
                pass
            self.sock.close()
