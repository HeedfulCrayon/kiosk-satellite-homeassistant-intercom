"""Phone-initiated calling over real local HTTP and WebSocket sockets."""
import asyncio
import base64
import secrets
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from aiohttp import ClientSession, web, WSMsgType
from custom_components.kiosk_phone_intercom import ws_call, ws_subscribe
from custom_components.kiosk_phone_intercom.auth import TokenVerifier, fingerprint, issue
from custom_components.kiosk_phone_intercom.bridge import Bridge, MAX_KIOSK_JSON
from custom_components.kiosk_phone_intercom.discovery import KioskDiscovery, Peer

KEY = 'not-a-real-key'


@pytest.fixture
async def outgoing_env(monkeypatch):
    # These tests change the simulated identity immediately between probes.
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.discovery.PROBE_INTERVAL', 0)
    client = ClientSession()
    received = asyncio.Queue()
    actions = []
    state = {'enabled':True, 'dnd':False, 'key':fingerprint(KEY), 'tls':False, 'invite_gate':None}
    verifier = TokenVerifier(KEY)
    peer = {'port':0, 'ws':None, 'invite':None}

    async def identity(request):
        if 'probe_started' in state:
            state['probe_started'].set()
            await state['probe_gate'].wait()
        return web.json_response({'id':'living-room', 'name':'Living Room', 'enabled':state['enabled'],
            'key':state['key'], 'dnd':state['dnd'], 'endpoint':{'port':peer['port'], 'tls':state['tls']}})

    async def invite(request):
        body = await request.json()
        auth = request.headers.get('Authorization','').removeprefix('Bearer ')
        if not verifier.verify(auth, body['call'], 'phone-test'):
            raise web.HTTPForbidden()
        peer['invite'] = body
        if 'invite_started' in state:
            state['invite_started'].set()
        if state['invite_gate'] is not None:
            await state['invite_gate'].wait()
        if 'invite_chunks' in state:
            response = web.StreamResponse()
            await response.prepare(request)
            first, second = state['invite_chunks']
            await response.write(first)
            await asyncio.sleep(0.02)
            await response.write(second)
            return response
        return web.json_response({'status':state.get('invite_status', 'ringing'), 'video':False})

    async def signal(request):
        auth = request.headers.get('Authorization','').removeprefix('Bearer ')
        if not verifier.verify(auth, request.match_info['call'], 'phone-test'):
            raise web.HTTPForbidden()
        actions.append((await request.json())['action'])
        return web.json_response({'ok':True})

    async def audio(request):
        if not verifier.verify(request.query.get('token',''), request.match_info['call'], 'phone-test'):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse()
        await ws.prepare(request); peer['ws'] = ws
        async for msg in ws:
            if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                await received.put(msg.data)
        return ws

    app = web.Application()
    app.router.add_get('/api/intercom/identity', identity)
    app.router.add_post('/api/intercom/call', invite)
    app.router.add_post('/api/intercom/call/{call}', signal)
    app.router.add_get('/api/intercom/audio/{call}', audio)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
    peer['port'] = site._server.sockets[0].getsockname()[1]
    events = []
    async def notify(_): raise AssertionError('outgoing calls do not send incoming push')
    bridge = Bridge(KEY,'127.0.0.1',0,'phone-test','Phone',lambda event, owner: events.append((event,owner)),notify)
    await bridge.start()
    bridge.port = bridge.runner.sites.copy().pop()._server.sockets[0].getsockname()[1]
    discovery = KioskDiscovery(None, bridge)
    discovery.peers['living-room'] = Peer('ks-living-room','living-room','Living Room','127.0.0.1',peer['port'],False)
    bridge.discovery = discovery
    yield bridge, discovery, peer, state, client, received, actions, events
    await discovery.stop(); await bridge.stop(); await runner.cleanup(); await client.close()


async def answer(bridge, call, client, action='answer'):
    signed = issue(KEY,call,'living-room',secrets.token_urlsafe(10))
    return await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call/{call}',
                             headers={'Authorization':'Bearer '+signed}, json={'action':action})


async def test_fragmented_invite_response_at_size_limit(outgoing_env):
    bridge, _, _, state, *_ = outgoing_env
    reply = b'{"status":"ringing"}'.ljust(MAX_KIOSK_JSON)
    state['invite_chunks'] = (reply[:5], reply[5:])
    await bridge.place_call(object(), 'living-room')
    assert bridge.snapshot()['state'] == 'calling'


async def test_chunked_invite_response_over_size_limit_ends_call(outgoing_env):
    bridge, _, _, state, *_ = outgoing_env
    # Even a complete JSON object in the first chunk is subject to the full limit.
    state['invite_chunks'] = (b'{"status":"ringing"}'.ljust(MAX_KIOSK_JSON), b' ')
    with pytest.raises(ValueError, match='Could not start the kiosk call') as exc:
        await bridge.place_call(object(), 'living-room')
    assert str(exc.value.__cause__) == 'Kiosk response too large'
    assert bridge.call is None


@pytest.mark.parametrize('invite_status', ['ringing', 'auto'])
async def test_outgoing_answer_audio_and_hangup(outgoing_env, invite_status):
    bridge, discovery, peer, state, client, received, actions, events = outgoing_env
    state['invite_status'] = invite_status
    owner=object()
    await discovery.probe(discovery.peers['living-room'])
    assert discovery.snapshot()[0]['status'] == 'ready'
    await bridge.place_call(owner,'living-room')
    call = bridge.call.call_id
    assert peer['invite']['from']['id'] == 'phone-test' and peer['invite']['from']['port'] == bridge.port
    assert bridge.snapshot()['state'] == 'calling'
    assert bridge.snapshot()['invite_status'] == invite_status
    assert events[-1][0]['invite_status'] == invite_status
    assert (await answer(bridge,call,client)).status == 200
    assert '"on": false' in (await asyncio.wait_for(received.get(),2))
    assert bridge.snapshot()['state'] == 'in_call'
    assert 'invite_status' not in bridge.snapshot()
    pcm = b'\x12\x00\x34\x00'
    await peer['ws'].send_bytes(pcm)
    for _ in range(100):
        if any(e[0].get('type') == 'audio' for e in events): break
        await asyncio.sleep(.001)
    assert base64.b64decode([e for e in events if e[0].get('type')=='audio'][0][0]['pcm']) == pcm
    await bridge.set_talk(owner,True)
    assert '"on": true' in (await asyncio.wait_for(received.get(),2))
    await bridge.send_pcm(owner,base64.b64encode(pcm).decode())
    assert await asyncio.wait_for(received.get(),2) == pcm
    await bridge.end(owner=owner)
    assert actions[-1]=='hangup' and bridge.snapshot()['state']=='idle'
    assert 'invite_status' not in bridge.snapshot()


async def test_early_answer_before_invite_response_keeps_connected_state(outgoing_env):
    bridge, _, peer, state, client, received, _, events = outgoing_env
    state.update(invite_started=asyncio.Event(), invite_gate=asyncio.Event(), invite_status='auto')
    dialing = asyncio.create_task(bridge.place_call(object(), 'living-room'))
    try:
        await asyncio.wait_for(state['invite_started'].wait(), 2)
        assert bridge.snapshot()['state'] == 'calling'
        assert 'invite_status' not in bridge.snapshot()
        assert (await answer(bridge, peer['invite']['call'], client)).status == 200
        await asyncio.wait_for(received.get(), 2)
    finally:
        state['invite_gate'].set()
        await dialing
    assert bridge.snapshot()['state'] == 'in_call'
    assert all('invite_status' not in event for event, _ in events)


async def test_unanswered_outgoing_call_reports_no_answer(outgoing_env):
    bridge, _, peer, _, _, _, actions, events = outgoing_env
    await bridge.place_call(object(), 'living-room')
    await bridge._expire(bridge.call, 0, 'cancel')
    assert actions == ['cancel']
    assert peer['ws'] is None
    assert events[-1][0]['state'] == 'idle'
    assert events[-1][0]['reason'] == 'No answer'


async def test_outgoing_cancel_decline_and_bad_key(outgoing_env):
    bridge, discovery, peer, state, client, _, actions, _ = outgoing_env
    owner=object()
    state['key']='bad'
    await discovery.probe(discovery.peers['living-room'])
    assert discovery.peers['living-room'].status == 'key'
    with pytest.raises(ValueError): await bridge.place_call(owner,'living-room')
    state['key']=fingerprint(KEY)
    await bridge.place_call(owner,'living-room')
    call=bridge.call.call_id
    await bridge.end(owner=owner)
    assert actions[-1]=='cancel'
    await bridge.place_call(owner,'living-room')
    call=bridge.call.call_id
    assert (await answer(bridge,call,client,action='decline')).status == 200
    assert bridge.call is None and bridge.snapshot()['reason']=='Call declined'


async def test_probe_refuses_dnd_tls_and_unknown(outgoing_env):
    bridge, discovery, _, state, _, _, _, _ = outgoing_env
    owner=object(); p=discovery.peers['living-room']
    with pytest.raises(ValueError): await bridge.place_call(owner,'nonexistent')
    state['dnd']=True; await discovery.probe(p); assert p.status=='dnd'
    with pytest.raises(ValueError): await bridge.place_call(owner,'living-room')
    state['dnd']=False; state['tls']=True; await discovery.probe(p); assert p.status=='tls'
    with pytest.raises(ValueError): await bridge.place_call(owner,'living-room')


async def test_real_mdns_service_discovery(outgoing_env):
    import socket
    from zeroconf import IPVersion
    from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf
    from custom_components.kiosk_phone_intercom.discovery import SERVICE

    bridge, old, peer, _, _, _, _, _ = outgoing_env
    azc = AsyncZeroconf(interfaces=['127.0.0.1'], ip_version=IPVersion.V4Only)
    actual = KioskDiscovery(azc.zeroconf, bridge)
    bridge.discovery = actual
    info = AsyncServiceInfo(SERVICE, 'ks-living-room.'+SERVICE,
        addresses=[socket.inet_aton('127.0.0.1')], port=1,
        properties={'id':'living-room','name':'Living Room','version':'test','port':str(peer['port']), 'admin':'https://kitchen.local:8443'},
        server='ks-living-room.local.')
    try:
        await actual.start()
        await azc.async_register_service(info)
        for _ in range(100):
            found = actual.peers.get('living-room')
            if found and found.status == 'ready': break
            await asyncio.sleep(.05)
        assert actual.peers['living-room'].status == 'ready'
        assert actual.snapshot()[0]['name'] == 'Living Room'
        assert actual.management_snapshot()[0]['origin'] == 'https://kitchen.local:8443'
        assert actual.management_snapshot()[0]['version'] == 'test'
    finally:
        await azc.async_unregister_service(info)
        await actual.stop()
        await azc.async_close()
        bridge.discovery = old


async def test_kiosk_style_unsolicited_packet_is_discovered(outgoing_env):
    from zeroconf import IPVersion
    from zeroconf.asyncio import AsyncZeroconf
    from custom_components.kiosk_phone_intercom.mdns import Announcer, announcement

    bridge, old, peer, _, _, _, _, _ = outgoing_env
    azc = AsyncZeroconf(interfaces=['127.0.0.1'], ip_version=IPVersion.V4Only)
    actual = KioskDiscovery(azc.zeroconf, bridge)
    bridge.discovery = actual
    packet = announcement('living-room','Living Room','127.0.0.1',peer['port'])
    goodbye = announcement('living-room','Living Room','127.0.0.1',peer['port'],0)
    sender = Announcer('127.0.0.1',packet,goodbye)
    try:
        await actual.start(); await sender.start()
        for _ in range(100):
            found = actual.peers.get('living-room')
            if found and found.status == 'ready': break
            await asyncio.sleep(.05)
        assert actual.peers['living-room'].status == 'ready'
    finally:
        await sender.stop(); await actual.stop(); await azc.async_close()
        bridge.discovery = old


async def test_disconnect_during_invite_sends_cancel_after_accept(outgoing_env):
    bridge, discovery, peer, state, _, _, actions, _ = outgoing_env
    state['invite_gate'] = asyncio.Event()
    owner = object()
    task = asyncio.create_task(bridge.place_call(owner, 'living-room'))
    for _ in range(100):
        if peer['invite'] is not None: break
        await asyncio.sleep(.005)
    assert peer['invite'] is not None
    await bridge.end(owner=owner)
    state['invite_gate'].set()
    with pytest.raises(ValueError, match='Call ended'):
        await task
    assert actions == ['cancel', 'cancel']
    assert bridge.call is None


@pytest.mark.parametrize('reopen', [False, True])
async def test_leaving_card_during_identity_check_prevents_invite(outgoing_env, reopen):
    bridge, _, peer, state, *_ = outgoing_env
    state.update(probe_started=asyncio.Event(), probe_gate=asyncio.Event())
    connection = Mock(subscriptions={})
    connection.user.id = 'allowed'
    active = {'bridge': bridge, 'entry': SimpleNamespace(data={'user_id': 'allowed'}), 'subscribers': {}}
    hass = SimpleNamespace(data={'kiosk_phone_intercom': {'entries': {'phone': active}}})
    ws_subscribe(hass, connection, {'id': 1, 'entry_id': 'phone'})
    command = {'id': 2, 'entry_id': 'phone', 'kiosk_id': 'living-room'}
    dialing = asyncio.create_task(ws_call.__wrapped__(hass, connection, command))
    try:
        await asyncio.wait_for(state['probe_started'].wait(), 2)
        connection.subscriptions.pop(1)()
        if reopen:
            ws_subscribe(hass, connection, {'id': 3, 'entry_id': 'phone'})
    finally:
        state['probe_gate'].set()
        await dialing
    assert bridge.call is None
    assert peer['invite'] is None
    connection.send_error.assert_called_once_with(2, 'call_error', 'The intercom card was closed before the call started')
    if reopen:
        await ws_call.__wrapped__(hass, connection, {**command, 'id': 4})
        assert peer['invite'] is not None
        connection.send_result.assert_called_with(4)


async def test_reply_to_announcement_calls_the_kiosk_back(outgoing_env):
    bridge, _, peer, _, client, _, actions, _ = outgoing_env
    notes = []

    async def notify(call):
        notes.append(call.call_id)

    bridge.notify = notify
    signed = issue(KEY, 'announce-1', 'living-room', secrets.token_urlsafe(8))
    response = await client.post(
        f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        json={'call': 'announce-1', 'kind': 'broadcast',
              'from': {'id': 'living-room', 'name': 'Living Room', 'port': peer['port']}},
        headers={'Authorization': 'Bearer ' + signed})
    assert response.status == 200 and await response.json() == {'status': 'listening', 'video': False}
    owner = object()
    audio = issue(KEY, 'announce-1', 'living-room', secrets.token_urlsafe(8))
    async with client.ws_connect(f'ws://127.0.0.1:{bridge.port}/api/intercom/audio/announce-1',
                                  params={'token': audio}) as ws:
        assert await ws.receive_json() == {'type': 'talk', 'on': False}
        calling = asyncio.create_task(bridge.reply(owner, call_id='announce-1'))
        assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'end'}
        await calling
    assert actions == []
    assert peer['invite']['kind'] == 'call'
    assert peer['invite']['from']['id'] == 'phone-test'
    assert bridge.snapshot()['state'] == 'calling'
    assert bridge.call.owner is owner
    assert notes == ['announce-1']
