"""Encrypted intercom interoperability over real local sockets."""
import asyncio
import base64
import secrets

import pytest
from aiohttp import ClientSession

from custom_components.kiosk_phone_intercom.auth import issue
from custom_components.kiosk_phone_intercom.bridge import Bridge
from custom_components.kiosk_phone_intercom.discovery import KioskDiscovery, Peer
from custom_components.kiosk_phone_intercom.tls import server_context

KEY = 'test-shared-key'


@pytest.fixture
async def endpoints(monkeypatch):
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.discovery.PROBE_INTERVAL', 0)
    bridges = []
    events = [[], []]
    async def notify(_call):
        pass
    for number in range(2):
        bridge = Bridge(KEY, '127.0.0.1', 0, f'phone-{number}', f'Phone {number}',
                        lambda event, owner, n=number: events[n].append((event, owner)), notify,
                        tls=True, ssl_context=server_context('127.0.0.1'))
        await bridge.start()
        bridges.append(bridge)
    for bridge, peer in (bridges, bridges[::-1]):
        bridge.discovery = KioskDiscovery(None, bridge)
        bridge.discovery.peers[peer.virtual_id] = Peer('instance', peer.virtual_id, peer.display_name,
                                                       '127.0.0.1', peer.port, False)
    yield bridges, events
    for bridge in bridges:
        await bridge.discovery.stop()
        await bridge.stop()


async def test_encrypted_calls_in_both_directions(endpoints):
    bridges, events = endpoints
    for caller, receiver in (bridges, bridges[::-1]):
        await caller.discovery.probe(caller.discovery.peers[receiver.virtual_id])
        assert caller.discovery.peers[receiver.virtual_id].status == 'ready'
        owner, other_owner = object(), object()
        await caller.place_call(owner, receiver.virtual_id)
        assert receiver.call.state == 'ringing'
        await receiver.answer(other_owner)
        for _ in range(100):
            if caller.call.state == receiver.call.state == 'in_call':
                break
            await asyncio.sleep(.01)
        assert caller.call.state == receiver.call.state == 'in_call'
        pcm = b'\x01\x00\x02\x00'
        await caller.set_talk(owner, True)
        await caller.send_pcm(owner, base64.b64encode(pcm).decode())
        for _ in range(100):
            if any(event.get('type') == 'audio' for event, _ in events[bridges.index(receiver)]):
                break
            await asyncio.sleep(.01)
        assert any(event.get('type') == 'audio' and base64.b64decode(event['pcm']) == pcm
                   for event, _ in events[bridges.index(receiver)])
        await caller.end()
        assert receiver.call is None


async def test_phone_on_do_not_disturb_can_still_call_another_phone(endpoints):
    (quiet, other), _events = endpoints
    quiet.do_not_disturb = lambda: True
    with pytest.raises(ValueError, match='Kiosk is not ready: dnd'):
        await other.place_call(object(), quiet.virtual_id)
    await quiet.place_call(object(), other.virtual_id)
    assert other.call.state == 'ringing'
    await quiet.end()


async def test_encrypted_broadcast_uses_the_secure_intercom_listener(endpoints):
    (sender, listener), (_, received) = endpoints
    owner = object()
    await sender.place_broadcast(owner)
    assert sender.snapshot()['recipients'] == 1
    assert listener.snapshot()['state'] == 'listening'
    pcm = b'\x34\x12'
    await sender.set_talk(owner, True)
    await sender.send_pcm(owner, base64.b64encode(pcm).decode())
    async with asyncio.timeout(2):
        while not any(event.get('type') == 'audio' for event, _ in received):
            await asyncio.sleep(.01)
    await sender.end(owner=owner)
    async with asyncio.timeout(2):
        while listener.call is not None:
            await asyncio.sleep(.01)
    assert listener.saved_announcements[0].pcm == pcm
    assert not sender.saved_announcements


async def test_encrypted_listener_rejects_plaintext_and_mismatch(endpoints):
    (bridge, _), _events = endpoints
    async with ClientSession() as client:
        identity = await (await client.get(f'http://127.0.0.1:{bridge.port}/api/intercom/identity')).json()
        assert identity['endpoint'] == {'port': bridge.intercom_port, 'tls': True}
        payload = {'call': 'test', 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234, 'tls': True}}
        headers = {'Authorization': 'Bearer ' + issue(KEY, 'test', 'kiosk', secrets.token_urlsafe(8))}
        url = f'http://127.0.0.1:{bridge.port}/api/intercom/call'
        assert (await client.post(url, json=payload, headers=headers)).status == 426
        payload['from']['tls'] = False
        url = f'https://127.0.0.1:{bridge.intercom_port}/api/intercom/call'
        response = await client.post(url, json=payload, headers=headers, ssl=False)
        assert response.status == 409 and (await response.json())['status'] == 'tls'
        assert bridge.call is None


async def test_audio_websocket_does_not_follow_redirect_to_plaintext(endpoints):
    from aiohttp import web
    from custom_components.kiosk_phone_intercom.bridge import Call

    (bridge, _), _events = endpoints
    seen = []
    async def redirected(request):
        seen.append(request.path)
        return web.Response()
    plain_app = web.Application()
    plain_app.router.add_get('/stolen', redirected)
    plain_runner = web.AppRunner(plain_app)
    await plain_runner.setup()
    plain_site = web.TCPSite(plain_runner, '127.0.0.1', 0)
    await plain_site.start()
    plain_port = plain_site._server.sockets[0].getsockname()[1]
    async def redirect(_request):
        raise web.HTTPFound(f'http://127.0.0.1:{plain_port}/stolen')
    secure_app = web.Application()
    secure_app.router.add_get('/api/intercom/audio/test', redirect)
    secure_runner = web.AppRunner(secure_app)
    await secure_runner.setup()
    secure_site = web.TCPSite(secure_runner, '127.0.0.1', 0, ssl_context=server_context('127.0.0.1'))
    await secure_site.start()
    secure_port = secure_site._server.sockets[0].getsockname()[1]
    try:
        call = Call('test', 'kiosk', '127.0.0.1', secure_port, 'Kiosk', '', state='connecting')
        bridge.call = call
        await bridge._connect_outgoing(call)
        assert not seen
        assert bridge.call is None
    finally:
        await secure_runner.cleanup()
        await plain_runner.cleanup()
