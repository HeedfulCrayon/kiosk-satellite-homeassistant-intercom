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
        {'id': 'kitchen', 'name': 'Kitchen', 'status': 'ready', 'video': expected},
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
    # Roster display stays 'dnd' either way.
    assert discovery.snapshot()[0]['status'] == 'dnd'
