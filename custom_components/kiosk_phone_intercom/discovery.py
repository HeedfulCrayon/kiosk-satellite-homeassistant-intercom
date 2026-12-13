"""Discover kiosk services and probe their public intercom identity."""
import asyncio
from dataclasses import dataclass, field
import ipaddress
import logging
import re
import time
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from aiohttp import ClientError
from zeroconf import IPVersion, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo
from .auth import fingerprint
from .bridge import LAN_NETWORKS, PHONE_VERSION, read_kiosk_json

_LOGGER = logging.getLogger(__name__)
SERVICE = '_kiosk-satellite._tcp.local.'
MAX_PEERS = 64
_HOST = re.compile(r'^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$', re.I)
PROBE_INTERVAL = 1.1  # Kiosk Satellite allows one identity probe per source IP per second.
PEER_TTL = 600  # Evict peers that have not answered a probe for 10 minutes.


class ProbeRateLimited(Exception):
    """The kiosk is reachable but has temporarily rejected identity probes."""


class IdentityCoordinator:
    """Share recent identity probes between phone entries on this HA instance."""

    def __init__(self):
        self._locks = WeakValueDictionary()
        self._results = {}

    async def get(self, session, address, port, tls):
        key = (address, port, tls)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._results.get(key)
            if cached and time.monotonic() - cached[0] < PROBE_INTERVAL:
                return cached[1]
            scheme = 'https' if tls else 'http'
            url = f'{scheme}://{address}:{port}/api/intercom/identity'
            for attempt in range(2):
                async with session.get(url, ssl=False if tls else None, allow_redirects=False) as response:
                    if response.status == 429:
                        rate_limited = True
                    elif response.status != 200:
                        raise ValueError('identity refused')
                    else:
                        rate_limited = False
                        data = await read_kiosk_json(response)
                if rate_limited:
                    if attempt == 0:
                        await asyncio.sleep(PROBE_INTERVAL)
                        continue
                    raise ProbeRateLimited
                now = time.monotonic()
                self._results = {k: value for k, value in self._results.items()
                                 if now - value[0] < PROBE_INTERVAL}
                self._results[key] = (now, data)
                return data


def safe_admin_origin(value):
    """Accept only the origin form that Kiosk Satellite's switcher accepts."""
    if not isinstance(value, str) or len(value) > 240 or any(c in value for c in '\\\r\n\t'):
        return ''
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (parsed.scheme not in ('http', 'https') or not host or not _HOST.fullmatch(host)
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            return ''
        port = parsed.port
        if port is not None and not 1 <= port <= 65535:
            return ''
        return f'{parsed.scheme}://{host}' + (f':{port}' if port is not None else '')
    except ValueError:
        return ''


def safe_dns_name(value):
    if isinstance(value, str) and '.' in value and _HOST.fullmatch(value):
        return value.lower()
    return ''


@dataclass
class Peer:
    instance: str
    kiosk_id: str
    name: str
    address: str
    admin_port: int
    admin_tls: bool
    intercom_port: int = 0
    status: str = 'checking'
    admin_origin: str = ''
    dns_name: str = ''
    version: str = ''
    is_phone: bool = False  # A virtual phone from this integration, not a kiosk.
    video: bool = False
    last_seen: float = field(default_factory=time.monotonic)

    def management_origin(self):
        if self.admin_origin:
            return self.admin_origin
        host = self.dns_name if self.admin_tls and self.dns_name else self.address
        return f'{"https" if self.admin_tls else "http"}://{host}:{self.admin_port}'


class KioskDiscovery:
    def __init__(self, zeroconf, bridge, coordinator=None):
        self.zc = zeroconf
        self.bridge = bridge
        self.coordinator = coordinator or IdentityCoordinator()
        self.browser = None
        self.peers = {}
        self.tasks = set()
        self.poller = None
        self.closed = False
        self.generations = {}
        self._next_generation = 0

    async def start(self):
        self.browser = AsyncServiceBrowser(self.zc, SERVICE, handlers=[self._changed])
        self.poller = asyncio.create_task(self._poll())

    def _task(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def _changed(self, zeroconf, service_type, name, state_change):
        if self.closed:
            return
        if state_change is ServiceStateChange.Removed:
            self.generations.pop(name, None)
            removed = [key for key, peer in self.peers.items() if peer.instance == name]
            for key in removed:
                self.peers.pop(key, None)
            if removed:
                self.bridge._publish_state()
        else:
            if not self._valid_service_name(name) or len(self.tasks) >= 128:
                return
            if name not in self.generations and len(self.generations) >= 128:
                return
            self._next_generation += 1
            generation = self._next_generation
            self.generations[name] = (generation, time.monotonic())
            self._task(self._resolve(zeroconf, service_type, name, generation))

    @staticmethod
    def _valid_service_name(name):
        if not isinstance(name, str) or len(name) > 255 or not name.endswith(SERVICE):
            return False
        instance = name[:-len(SERVICE)].rstrip('.')
        return bool(instance) and len(instance) <= 128 and all(c.isprintable() for c in instance)

    async def _resolve(self, zeroconf, service_type, name, generation):
        try:
            info = AsyncServiceInfo(service_type, name)
            if not info.load_from_cache(zeroconf):
                await info.async_request(zeroconf, 2000)
            if self.closed or self.generations.get(name, (None,))[0] != generation:
                return
            props = info.decoded_properties
            kiosk_id = props.get('id', '') or ''
            display = props.get('name', '') or kiosk_id
            if (not re.fullmatch(r'[A-Za-z0-9-]{1,48}', kiosk_id) or kiosk_id == self.bridge.virtual_id
                or not isinstance(display, str) or len(display) > 128
                or not 1 <= info.port <= 65535):
                return
            addresses = info.parsed_addresses(IPVersion.V4Only)
            address = next((x for x in addresses if self._allowed_address(x)), None)
            if not address:
                return
            if kiosk_id not in self.peers and len(self.peers) >= MAX_PEERS:
                return
            # Kiosk Satellite uses the advertised TXT port when present,
            # falling back to the SRV port.
            try:
                txt_port = int(props.get('port', '') or '')
                admin_port = txt_port if 1 <= txt_port <= 65535 else info.port
            except ValueError:
                admin_port = info.port
            old = self.peers.get(kiosk_id)
            admin_origin = safe_admin_origin(props.get('admin', '') or '')
            dns_name = safe_dns_name(props.get('dns', '') or '')
            version = props.get('version', '') or ''
            if not isinstance(version, str) or len(version) > 128:
                version = ''
            # A fresh service update replaces stale address/port details.
            if old and old.instance == name and old.address == address and old.admin_port == admin_port and old.admin_tls == (props.get('tls') == '1'):
                old.last_seen = time.monotonic()
                old.name = display
                old.admin_origin = admin_origin
                old.dns_name = dns_name
                old.version = version
                old.is_phone = version == PHONE_VERSION
                await self.probe(old)
                return
            peer = Peer(name, kiosk_id, display, address, admin_port, props.get('tls') == '1',
                        admin_origin=admin_origin, dns_name=dns_name, version=version,
                        is_phone=version == PHONE_VERSION)
            self.peers[kiosk_id] = peer
            self.bridge._publish_state()
            await self.probe(peer)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.debug('Kiosk discovery resolution failed', exc_info=True)

    @staticmethod
    def _allowed_address(address):
        try:
            ip = ipaddress.IPv4Address(address)
            return any(ip in network for network in LAN_NETWORKS)
        except ValueError:
            return False

    async def probe(self, peer):
        if self.closed or self.peers.get(peer.kiosk_id) is not peer:
            return
        try:
            # Kiosk admin certificates are commonly self-signed. This GET is
            # public and never carries the intercom key or an auth token. Its
            # response is only a discovery hint; calls still need signed tokens.
            data = await self.coordinator.get(self.bridge.session, peer.address, peer.admin_port, peer.admin_tls)
            peer.last_seen = time.monotonic()
            if not isinstance(data, dict) or data.get('id') != peer.kiosk_id:
                raise ValueError('identity mismatch')
            endpoint = data.get('endpoint')
            if endpoint is None:
                call_port, encrypted = peer.admin_port, peer.admin_tls
            elif isinstance(endpoint, dict):
                call_port, encrypted = endpoint.get('port'), endpoint.get('tls')
            else:
                raise ValueError('bad endpoint')
            if type(call_port) is not int or not 1 <= call_port <= 65535 or type(encrypted) is not bool:
                raise ValueError('bad endpoint')
            if not data.get('enabled'):
                status = 'off'
            elif data.get('key') != fingerprint(self.bridge.key):
                status = 'key'
            elif encrypted != getattr(self.bridge, 'tls', False):
                status = 'tls'
            elif data.get('dnd'):
                status = 'dnd'
            else:
                status = 'ready'
            if 'version' in data:
                peer.is_phone = data.get('version') == PHONE_VERSION
            peer.intercom_port = call_port
            peer.status = status
            peer.video = data.get('video') is True
            if isinstance(data.get('name'), str) and 0 < len(data['name']) <= 128:
                peer.name = data['name']
        except ProbeRateLimited:
            # A 429 says the kiosk is reachable; retain its last known state.
            peer.last_seen = time.monotonic()
            return
        except (ClientError, OSError, ValueError, TypeError, asyncio.TimeoutError):
            peer.status = 'unreachable'
            peer.intercom_port = 0
            peer.video = False
        if not self.closed and self.peers.get(peer.kiosk_id) is peer:
            self.bridge._publish_state()

    def _evict_stale(self, now=None):
        now = time.monotonic() if now is None else now
        stale = [key for key, peer in self.peers.items() if now - peer.last_seen > PEER_TTL]
        for key in stale:
            peer = self.peers.pop(key)
            self.generations.pop(peer.instance, None)
        # Junk advertisements that never became peers must not fill the
        # generations table forever either.
        live_instances = {peer.instance for peer in self.peers.values()}
        for name, (_, seen) in list(self.generations.items()):
            if name not in live_instances and now - seen > PEER_TTL:
                self.generations.pop(name, None)
        if stale:
            self.bridge._publish_state()
        return stale

    async def _poll(self):
        while True:
            await asyncio.sleep(30)
            self._evict_stale()
            await asyncio.gather(*(self.probe(peer) for peer in list(self.peers.values())))

    def snapshot(self):
        return [{'id': p.kiosk_id, 'name': p.name, 'status': p.status, 'video': p.video}
                for p in sorted(self.peers.values(), key=lambda p: p.name.casefold())]

    def management_snapshot(self):
        return [{'id': p.kiosk_id, 'name': p.name, 'status': p.status,
                 'origin': p.management_origin(), 'version': p.version}
                for p in sorted(self.peers.values(), key=lambda p: p.name.casefold())]

    async def stop(self):
        self.closed = True
        if self.browser:
            await self.browser.async_cancel()
        if self.poller:
            self.poller.cancel()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.poller:
            await asyncio.gather(self.poller, return_exceptions=True)
        self.peers.clear()
        self.generations.clear()
