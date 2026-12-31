"""Discover kiosk services and probe their public intercom identity."""
import asyncio
from dataclasses import dataclass, field
import ipaddress
import logging
import re
import time
from urllib.parse import urlsplit
from weakref import WeakValueDictionary
from types import SimpleNamespace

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
# Evicted service names are retried so a peer whose identity endpoint was
# down past PEER_TTL returns when HTTP recovers, even though its mDNS TXT
# never changed to trigger a fresh discovery event. Retention is bounded:
# at most EVICTED_MAX names, forgotten EVICTED_TTL after they were last
# seen still advertised, with retry backoff between these bounds.
EVICTED_MAX = 128
EVICTED_TTL = 3600
EVICTED_RETRY_INITIAL = 30
EVICTED_RETRY_MAX = 300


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

    @property
    def can_receive_announcement(self):
        # A DND kiosk is skipped, but a DND phone from this integration
        # still accepts a phone-originated announcement and saves it.
        return self.status == 'ready' or (self.status == 'dnd' and self.is_phone)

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
        self.evicted = {}  # service name -> (next_retry, backoff, expires)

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
            self.evicted.pop(name, None)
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
            self.evicted.pop(name, None)  # A fresh advertisement supersedes retry.
            self._task(self._resolve(zeroconf, service_type, name, generation))

    @staticmethod
    def _valid_service_name(name):
        if not isinstance(name, str) or len(name) > 255 or not name.endswith(SERVICE):
            return False
        instance = name[:-len(SERVICE)].rstrip('.')
        return bool(instance) and len(instance) <= 128 and all(c.isprintable() for c in instance)

    def _candidate(self, info, name):
        # Build a Peer from resolved service info, or None if unusable.
        props = info.decoded_properties
        kiosk_id = props.get('id', '') or ''
        display = props.get('name', '') or kiosk_id
        if (not re.fullmatch(r'[A-Za-z0-9-]{1,48}', kiosk_id)
            or kiosk_id == getattr(self.bridge, 'virtual_id', None)
            or not isinstance(display, str) or len(display) > 128
            or not 1 <= info.port <= 65535):
            return None
        addresses = info.parsed_addresses(IPVersion.V4Only)
        address = next((x for x in addresses if self._allowed_address(x)), None)
        if not address:
            return None
        # Kiosk Satellite uses the advertised TXT port when present,
        # falling back to the SRV port.
        try:
            txt_port = int(props.get('port', '') or '')
            admin_port = txt_port if 1 <= txt_port <= 65535 else info.port
        except ValueError:
            admin_port = info.port
        version = props.get('version', '') or ''
        if not isinstance(version, str) or len(version) > 128:
            version = ''
        return Peer(name, kiosk_id, display, address, admin_port, props.get('tls') == '1',
                    admin_origin=safe_admin_origin(props.get('admin', '') or ''),
                    dns_name=safe_dns_name(props.get('dns', '') or ''), version=version,
                    is_phone=version == PHONE_VERSION)

    async def _resolve(self, zeroconf, service_type, name, generation):
        try:
            info = AsyncServiceInfo(service_type, name)
            if not info.load_from_cache(zeroconf):
                await info.async_request(zeroconf, 2000)
            if self.closed or self.generations.get(name, (None,))[0] != generation:
                return
            peer = self._candidate(info, name)
            if peer is None:
                return
            if peer.kiosk_id not in self.peers and len(self.peers) >= MAX_PEERS:
                return
            old = self.peers.get(peer.kiosk_id)
            # A fresh service update replaces stale address/port details.
            if (old and old.instance == name and old.address == peer.address
                    and old.admin_port == peer.admin_port and old.admin_tls == peer.admin_tls):
                old.last_seen = time.monotonic()
                old.name = peer.name
                old.admin_origin = peer.admin_origin
                old.dns_name = peer.dns_name
                old.version = peer.version
                old.is_phone = peer.is_phone
                await self.probe(old)
                return
            self.peers[peer.kiosk_id] = peer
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

    async def probe(self, peer, *, publish=True, require_roster=True):
        # require_roster=False probes a private candidate that is not in
        # the roster yet (evicted-peer retry); the caller commits it only
        # if it is still entitled to when the probe returns.
        if self.closed or (require_roster and self.peers.get(peer.kiosk_id) is not peer):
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
        if publish and not self.closed and self.peers.get(peer.kiosk_id) is peer:
            self.bridge._publish_state()

    def _remember_evicted(self, name, now):
        if not self._valid_service_name(name):
            return
        if name not in self.evicted and len(self.evicted) >= EVICTED_MAX:
            oldest = min(self.evicted, key=lambda key: self.evicted[key][2])
            self.evicted.pop(oldest, None)
        self.evicted[name] = (now + EVICTED_RETRY_INITIAL, EVICTED_RETRY_INITIAL,
                              now + EVICTED_TTL)

    async def _restore_evicted(self, name, entry):
        # Re-resolve an evicted name; restore only if identity answers.
        # Returns (restored, still_advertised). The entry object is this
        # retry's identity: a Removed/Added event (or a fresh eviction)
        # replaces or clears it, and a superseded retry must never
        # republish the peer from its stale resolution.
        advertised = False
        try:
            info = AsyncServiceInfo(SERVICE, name)
            if self.zc and info.load_from_cache(self.zc):
                advertised = True
            elif self.zc:
                await info.async_request(self.zc, 2000)
                advertised = bool(info.port or info.decoded_properties)
            if self.closed or self.evicted.get(name) is not entry:
                return False, advertised
            peer = self._candidate(info, name)
            if peer is None:
                return False, advertised
            advertised = True
            if peer.kiosk_id in self.peers:
                return True, advertised  # Already back via another event.
            if len(self.peers) >= MAX_PEERS:
                return False, advertised
            # Keep the candidate private until it can commit: inserting
            # it before the probe would let a fresh Added/Updated resolve
            # reuse (and then lose) this same object when the superseded
            # retry withdraws it. A newer event inserts its own candidate,
            # which this retry must never remove.
            await self.probe(peer, publish=False, require_roster=False)
            if self.closed or self.evicted.get(name) is not entry:
                # Superseded while probing: publish nothing and leave any
                # peer a fresher resolve inserted untouched.
                return False, advertised
            if peer.status == 'unreachable':
                # Still advertised but identity is down: stay evicted and
                # retry with backoff instead of flapping in the roster.
                return False, advertised
            if peer.kiosk_id in self.peers:
                return True, advertised  # Already back via another event.
            if len(self.peers) >= MAX_PEERS:
                return False, advertised
            self.peers[peer.kiosk_id] = peer
            if name not in self.generations and len(self.generations) < 128:
                self._next_generation += 1
                self.generations[name] = (self._next_generation, time.monotonic())
            self.bridge._publish_state()
            return True, advertised
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.debug('Evicted kiosk retry failed', exc_info=True)
            return False, advertised

    async def _retry_evicted(self, now=None):
        now = time.monotonic() if now is None else now
        due = []
        for name, entry in list(self.evicted.items()):
            next_retry, _, expires = entry
            if now > expires:
                self.evicted.pop(name, None)
            elif next_retry <= now:
                due.append((name, entry))
        async def retry(name, entry):
            _, backoff, expires = entry
            if any(peer.instance == name for peer in self.peers.values()):
                self.evicted.pop(name, None)
                return
            restored, advertised = await self._restore_evicted(name, entry)
            if self.evicted.get(name) is not entry:
                return  # Superseded by a discovery event while retrying.
            if restored:
                self.evicted.pop(name, None)
                return
            backoff = min(backoff * 2, EVICTED_RETRY_MAX)
            # Still-advertised names keep their retention renewed; names
            # that stopped advertising expire EVICTED_TTL after last seen.
            self.evicted[name] = (now + backoff, backoff,
                                  now + EVICTED_TTL if advertised else expires)
        await asyncio.gather(*(retry(name, entry) for name, entry in due))

    def _evict_stale(self, now=None):
        now = time.monotonic() if now is None else now
        stale = [key for key, peer in self.peers.items() if now - peer.last_seen > PEER_TTL]
        for key in stale:
            peer = self.peers.pop(key)
            self.generations.pop(peer.instance, None)
            self._remember_evicted(peer.instance, now)
        # Junk advertisements that never became peers must not fill the
        # generations table forever either.
        live_instances = {peer.instance for peer in self.peers.values()}
        for name, (_, seen) in list(self.generations.items()):
            if name not in live_instances and now - seen > PEER_TTL:
                self.generations.pop(name, None)
                self._remember_evicted(name, now)
        for name, (_, _, expires) in list(self.evicted.items()):
            if now > expires:
                self.evicted.pop(name, None)
        if stale:
            self.bridge._publish_state()
        return stale

    async def _poll(self):
        while True:
            await asyncio.sleep(30)
            self._evict_stale()
            await asyncio.gather(*(self.probe(peer) for peer in list(self.peers.values())))
            await self._retry_evicted()

    def snapshot(self):
        return [{'id': p.kiosk_id, 'name': p.name, 'status': p.status, 'video': p.video,
                 'announce': p.can_receive_announcement}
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
        self.evicted.clear()


async def async_advertised_targets(zeroconf):
    """Collect initial mDNS names for a first-time standalone setup.

    Do not connect to any advertised endpoint; identity is checked separately
    by the configured caller at runtime with its chosen shared key.
    """
    class NameBrowse(KioskDiscovery):
        async def probe(self, peer, **kwargs):
            return None

    browser = NameBrowse(zeroconf, SimpleNamespace(_publish_state=lambda: None))
    try:
        await browser.start()
        await asyncio.sleep(1.25)
        return {peer_id: peer.name for peer_id, peer in browser.peers.items()}
    finally:
        await browser.stop()
