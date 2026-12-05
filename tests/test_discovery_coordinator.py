"""Coordinate kiosk identity probes across phone configurations."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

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
    await discovery.probe(peer)
    assert session.calls == 2 and (peer.status, peer.intercom_port) == ('ready', 8767)


async def test_other_failed_responses_still_mark_kiosk_unreachable():
    session = Session([503], identity())
    discovery, peer = phone(IdentityCoordinator(), session, 'correct')
    peer.status, peer.intercom_port = 'ready', 8767
    await discovery.probe(peer)
    assert peer.status == 'unreachable' and peer.intercom_port == 0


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
