"""Coordinate kiosk identity probes across phone configurations."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.kiosk_phone_intercom.auth import fingerprint
from custom_components.kiosk_phone_intercom.discovery import IdentityCoordinator, KioskDiscovery, Peer


class Session:
    def __init__(self, statuses, identity):
        self.statuses = list(statuses)
        self.identity = identity
        self.calls = 0

    @asynccontextmanager
    async def get(self, url, **kwargs):
        self.calls += 1
        await asyncio.sleep(0)
        status = self.statuses.pop(0)
        raw = json.dumps(self.identity).encode()
        stream = asyncio.StreamReader()
        stream.feed_data(raw[:5])
        loop = asyncio.get_running_loop()
        loop.call_soon(stream.feed_data, raw[5:])
        loop.call_soon(stream.feed_eof)
        yield SimpleNamespace(status=status, content_length=len(raw), content=stream)


def phone(coordinator, session, key):
    bridge = SimpleNamespace(session=session, key=key, _publish_state=Mock())
    discovery = KioskDiscovery(None, bridge, coordinator)
    peer = Peer('instance', 'kitchen', 'Kitchen', '192.168.1.2', 2324, False)
    discovery.peers[peer.kiosk_id] = peer
    return discovery, peer


def identity():
    return {'id': 'kitchen', 'name': 'Kitchen', 'enabled': True,
            'key': fingerprint('correct'), 'dnd': False,
            'endpoint': {'port': 8767, 'tls': False}}


async def test_phones_share_probe_but_check_their_own_keys():
    coordinator = IdentityCoordinator()
    session = Session([200], identity())
    first, p1 = phone(coordinator, session, 'correct')
    second, p2 = phone(coordinator, session, 'different')
    await asyncio.gather(first.probe(p1), second.probe(p2))
    assert session.calls == 1
    assert (p1.status, p1.intercom_port) == ('ready', 8767)
    assert p2.status == 'key'


@pytest.mark.parametrize('advertised,expected', [(True, True), (False, False), ('true', False), (1, False)])
async def test_discovery_exposes_only_boolean_video_capability(advertised, expected):
    session = Session([200], {**identity(), 'video': advertised})
    discovery, peer = phone(IdentityCoordinator(), session, 'correct')

    await discovery.probe(peer)

    assert discovery.snapshot() == [
        {'id': 'kitchen', 'name': 'Kitchen', 'status': 'ready', 'video': expected, 'announce': True},
    ]


async def test_missing_video_capability_clears_previous_support(monkeypatch):
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.discovery.PROBE_INTERVAL', 0)
    session = Session([200, 200], {**identity(), 'video': True})
    discovery, peer = phone(IdentityCoordinator(), session, 'correct')
    await discovery.probe(peer)
    assert discovery.snapshot()[0]['video'] is True

    session.identity = identity()
    await discovery.probe(peer)

    assert discovery.snapshot()[0]['video'] is False
    assert peer.status == 'ready'


async def test_rate_limit_retries_and_does_not_mark_kiosk_unreachable(monkeypatch):
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.discovery.PROBE_INTERVAL', 0.001)
    session = Session([429, 200], identity())
    discovery, peer = phone(IdentityCoordinator(), session, 'correct')
    await discovery.probe(peer)
    assert session.calls == 2 and peer.status == 'ready'

    # Even repeated 429s mean the server responded, not that the kiosk is offline.
    session = Session([429, 429], identity())
    discovery, peer = phone(IdentityCoordinator(), session, 'correct')
    peer.status, peer.intercom_port = 'ready', 8767
    peer.video = True
    await discovery.probe(peer)
    assert session.calls == 2 and (peer.status, peer.intercom_port) == ('ready', 8767)
    assert discovery.snapshot()[0]['video'] is True


async def test_other_failed_responses_still_mark_kiosk_unreachable():
    session = Session([503], identity())
    discovery, peer = phone(IdentityCoordinator(), session, 'correct')
    peer.status, peer.intercom_port = 'ready', 8767
    peer.video = True
    await discovery.probe(peer)
    assert peer.status == 'unreachable' and peer.intercom_port == 0
    assert discovery.snapshot()[0]['video'] is False


async def test_encryption_must_match_each_phone():
    data = identity()
    data['endpoint']['tls'] = True
    session = Session([200], data)
    coordinator = IdentityCoordinator()
    encrypted, secure_peer = phone(coordinator, session, 'correct')
    encrypted.bridge.tls = True
    plain, plain_peer = phone(coordinator, session, 'correct')
    await asyncio.gather(encrypted.probe(secure_peer), plain.probe(plain_peer))
    assert secure_peer.status == 'ready'
    assert plain_peer.status == 'tls'


def test_stale_peers_and_junk_generations_are_evicted():
    import time
    discovery, peer = phone(IdentityCoordinator(), Session([], identity()), 'correct')
    now = time.monotonic()
    peer.instance = 'kitchen._kiosk-satellite._tcp.local.'
    peer.last_seen = now - 601
    discovery.generations[peer.instance] = (1, now - 601)
    discovery.generations['junk._kiosk-satellite._tcp.local.'] = (2, now - 601)
    fresh = Peer('fresh', 'office', 'Office', '192.168.1.3', 2324, False)
    discovery.peers[fresh.kiosk_id] = fresh
    discovery.generations[fresh.instance] = (3, now - 601)
    assert discovery._evict_stale(now) == ['kitchen']
    assert list(discovery.peers) == ['office']
    # A live peer keeps its generation entry even when it is old.
    assert list(discovery.generations) == ['fresh']
    # Evicted names are retained (bounded) for re-resolution retry.
    assert set(discovery.evicted) == {peer.instance, 'junk._kiosk-satellite._tcp.local.'}


async def test_invalid_service_names_never_enter_generations():
    from zeroconf import ServiceStateChange
    discovery, _ = phone(IdentityCoordinator(), Session([], identity()), 'correct')
    for name in ('junk', 'x' * 300, '._kiosk-satellite._tcp.local.',
                 'bad' + chr(10) + 'name._kiosk-satellite._tcp.local.', None):
        discovery._changed(None, '_kiosk-satellite._tcp.local.', name, ServiceStateChange.Added)
    assert discovery.generations == {} and discovery.tasks == set()


@pytest.mark.parametrize(('version', 'is_phone'), [('bridge-0.5', True), ('1.2.3', False), (None, False)])
async def test_probe_identifies_virtual_phones_by_version(version, is_phone):
    data = {**identity(), 'dnd': True}
    if version is not None:
        data['version'] = version
    session = Session([200], data)
    discovery, peer = phone(IdentityCoordinator(), session, 'correct')
    await discovery.probe(peer)
    assert peer.status == 'dnd'
    assert peer.is_phone is is_phone
    # Roster display stays 'dnd' either way, but only a DND phone (not a
    # DND kiosk) can still receive a phone-originated announcement.
    assert discovery.snapshot()[0]['status'] == 'dnd'
    assert discovery.snapshot()[0]['announce'] is is_phone


@pytest.mark.parametrize(('status', 'is_phone', 'announce'), [
    ('ready', False, True), ('ready', True, True),
    ('dnd', True, True), ('dnd', False, False),
    ('off', True, False), ('key', True, False), ('tls', True, False),
    ('unreachable', True, False), ('checking', True, False),
])
def test_snapshot_announce_eligibility(status, is_phone, announce):
    discovery, peer = phone(IdentityCoordinator(), Session([], identity()), 'correct')
    peer.status, peer.is_phone = status, is_phone
    assert discovery.snapshot()[0]['announce'] is announce
    assert peer.can_receive_announcement is announce


async def test_evicted_peer_returns_when_http_recovers_without_txt_change(monkeypatch):
    import time
    from custom_components.kiosk_phone_intercom import discovery as discovery_module
    monkeypatch.setattr(discovery_module, 'PROBE_INTERVAL', 0)
    session = Session([200], identity())
    discovery, peer = phone(IdentityCoordinator(), session, 'correct')
    discovery.bridge.virtual_id = 'self-phone'
    discovery.zc = object()
    peer.instance = 'kitchen._kiosk-satellite._tcp.local.'
    await discovery.probe(peer)
    assert peer.status == 'ready'
    now = time.monotonic()
    peer.last_seen = now - 601
    assert discovery._evict_stale(now) == ['kitchen']
    assert discovery.peers == {} and peer.instance in discovery.evicted

    # The service is still advertised with the same TXT; only HTTP is down.
    class CachedInfo:
        port = 2324
        decoded_properties = {'id': 'kitchen', 'name': 'Kitchen', 'port': '2324'}
        def __init__(self, service_type, name):
            assert name == peer.instance
        def load_from_cache(self, zc):
            return True
        async def async_request(self, zc, timeout):
            raise AssertionError('cache hit must not need a fresh request')
        def parsed_addresses(self, version):
            return ['192.168.1.2']
    monkeypatch.setattr(discovery_module, 'AsyncServiceInfo', CachedInfo)

    session.statuses = [503]
    await discovery._retry_evicted(now + 31)
    assert discovery.peers == {}, 'identity still down: peer stays evicted'
    next_retry, backoff, expires = discovery.evicted[peer.instance]
    assert backoff == 60 and next_retry == now + 31 + 60
    assert expires > now + 3600, 'still advertised: retention is renewed'

    # HTTP recovers; no TXT change or discovery event happens.
    session.statuses = [200]
    await discovery._retry_evicted(next_retry)
    assert discovery.evicted == {}
    restored = discovery.peers['kitchen']
    assert restored.status == 'ready' and restored.intercom_port == 8767
    assert discovery.snapshot()[0]['announce'] is True


async def test_evicted_retention_is_bounded_and_expires():
    import time
    from custom_components.kiosk_phone_intercom.discovery import EVICTED_MAX, SERVICE
    discovery, _ = phone(IdentityCoordinator(), Session([], identity()), 'correct')
    now = time.monotonic()
    for index in range(EVICTED_MAX + 50):
        discovery._remember_evicted(f'peer-{index}.' + SERVICE, now + index)
    assert len(discovery.evicted) == EVICTED_MAX
    # A name that stopped advertising is forgotten after its expiry, and a
    # not-yet-due retry is left alone.
    discovery.evicted = {
        'gone.' + SERVICE: (now - 1, 30, now - 1),
        'later.' + SERVICE: (now + 100, 30, now + 1000),
    }
    await discovery._retry_evicted(now)
    assert list(discovery.evicted) == ['later.' + SERVICE]


def _evicted_kitchen(monkeypatch, session):
    """A ready peer evicted for silence, retained for retry."""
    import time
    from custom_components.kiosk_phone_intercom import discovery as discovery_module
    monkeypatch.setattr(discovery_module, 'PROBE_INTERVAL', 0)
    discovery, peer = phone(IdentityCoordinator(), session, 'correct')
    discovery.bridge.virtual_id = 'self-phone'
    discovery.zc = object()
    peer.instance = 'kitchen._kiosk-satellite._tcp.local.'
    peer.status = 'ready'
    now = time.monotonic()
    peer.last_seen = now - 601
    assert discovery._evict_stale(now) == ['kitchen']
    assert discovery.peers == {} and peer.instance in discovery.evicted
    discovery.bridge._publish_state.reset_mock()
    return discovery, peer, now


async def test_removed_during_retry_resolution_never_republishes_peer(monkeypatch):
    from zeroconf import ServiceStateChange
    from custom_components.kiosk_phone_intercom import discovery as discovery_module
    session = Session([200], identity())
    discovery, peer, now = _evicted_kitchen(monkeypatch, session)
    started, release = asyncio.Event(), asyncio.Event()

    class GatedInfo:
        port = 0
        decoded_properties = {}
        def __init__(self, service_type, name):
            assert name == peer.instance
        def load_from_cache(self, zc):
            return False
        async def async_request(self, zc, timeout):
            started.set()
            await release.wait()
            self.port = 2324
            self.decoded_properties = {'id': 'kitchen', 'name': 'Kitchen', 'port': '2324'}
            return True
        def parsed_addresses(self, version):
            return ['192.168.1.2']
    monkeypatch.setattr(discovery_module, 'AsyncServiceInfo', GatedInfo)

    retry = asyncio.create_task(discovery._retry_evicted(now + 31))
    await asyncio.wait_for(started.wait(), 1)
    # Discovery removes the service while DNS resolution is pending;
    # releasing the stale result must not bring the peer back.
    discovery._changed(None, discovery_module.SERVICE, peer.instance,
                       ServiceStateChange.Removed)
    release.set()
    await asyncio.wait_for(retry, 1)
    assert discovery.peers == {} and discovery.snapshot() == []
    assert discovery.evicted == {}
    discovery.bridge._publish_state.assert_not_called()


async def test_superseded_during_retry_probe_never_republishes_peer(monkeypatch):
    from custom_components.kiosk_phone_intercom import discovery as discovery_module
    started, release = asyncio.Event(), asyncio.Event()

    class GatedSession(Session):
        @asynccontextmanager
        async def get(self, url, **kwargs):
            started.set()
            await release.wait()
            async with super().get(url, **kwargs) as response:
                yield response
    session = GatedSession([200], identity())
    discovery, peer, now = _evicted_kitchen(monkeypatch, session)

    class CachedInfo:
        port = 2324
        decoded_properties = {'id': 'kitchen', 'name': 'Kitchen', 'port': '2324'}
        def __init__(self, service_type, name):
            assert name == peer.instance
        def load_from_cache(self, zc):
            return True
        def parsed_addresses(self, version):
            return ['192.168.1.2']
    monkeypatch.setattr(discovery_module, 'AsyncServiceInfo', CachedInfo)

    retry = asyncio.create_task(discovery._retry_evicted(now + 31))
    await asyncio.wait_for(started.wait(), 1)
    # A fresh advertisement supersedes the retry while the identity probe
    # is pending (its own resolve has not inserted a peer yet).
    discovery.evicted.pop(peer.instance)
    release.set()
    await asyncio.wait_for(retry, 1)
    assert discovery.peers == {} and discovery.snapshot() == []
    discovery.bridge._publish_state.assert_not_called()


async def test_updated_during_retry_probe_keeps_newer_peer(monkeypatch):
    from zeroconf import ServiceStateChange
    from custom_components.kiosk_phone_intercom import discovery as discovery_module
    started, release = asyncio.Event(), asyncio.Event()

    class GatedSession(Session):
        @asynccontextmanager
        async def get(self, url, **kwargs):
            started.set()
            await release.wait()
            async with super().get(url, **kwargs) as response:
                yield response
    # Both the retry probe and the fresh resolve probe answer successfully.
    session = GatedSession([200, 200], identity())
    discovery, peer, now = _evicted_kitchen(monkeypatch, session)

    class CachedInfo:
        port = 2324
        decoded_properties = {'id': 'kitchen', 'name': 'Kitchen', 'port': '2324'}
        def __init__(self, service_type, name):
            assert name == peer.instance
        def load_from_cache(self, zc):
            return True
        def parsed_addresses(self, version):
            return ['192.168.1.2']
    monkeypatch.setattr(discovery_module, 'AsyncServiceInfo', CachedInfo)

    retry = asyncio.create_task(discovery._retry_evicted(now + 31))
    await asyncio.wait_for(started.wait(), 1)
    # The retry candidate stays private while its probe is pending, so a
    # fresh announcement cannot reuse (and then lose) the same object.
    assert discovery.peers == {}
    # A real Updated callback supersedes the retry; its resolver inserts
    # its own candidate and probes it while the retry probe is gated.
    discovery._changed(None, discovery_module.SERVICE, peer.instance,
                       ServiceStateChange.Updated)
    for _ in range(100):
        if discovery.peers:
            break
        await asyncio.sleep(0)
    assert list(discovery.peers) == ['kitchen']
    release.set()
    await asyncio.wait_for(retry, 1)
    await asyncio.wait_for(asyncio.gather(*discovery.tasks), 1)
    # The superseded retry must not remove the newer peer: after both
    # identity probes succeed the peer is in the roster and published.
    assert discovery.evicted == {}
    restored = discovery.peers['kitchen']
    assert restored.status == 'ready' and restored.intercom_port == 8767
    assert discovery.snapshot()[0]['announce'] is True
    discovery.bridge._publish_state.assert_called()
