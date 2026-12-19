"""Phone-initiated calling over real local HTTP and WebSocket sockets."""
import asyncio
import base64
from contextlib import AsyncExitStack
import secrets
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from aiohttp import ClientSession, ClientWebSocketResponse, web, WSMsgType
from custom_components.kiosk_phone_intercom import ws_broadcast, ws_call, ws_subscribe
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
            'key':state['key'], 'dnd':state['dnd'], 'video': state.get('video', False), 'endpoint':{'port':peer['port'], 'tls':state['tls']}})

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
        return web.json_response({'status':state.get('invite_status', 'ringing'), 'video':state.get('accept_video', False)},
                                 status=state.get('invite_http_status', 200))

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

    async def video(request):
        if not verifier.verify(request.query.get('token',''), request.match_info['call'], 'phone-test'):
            raise web.HTTPForbidden()
        if state.get('fail_video_handshake'):
            raise web.HTTPServiceUnavailable()
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        peer['video_ws'] = ws
        async for msg in ws:
            if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                await received.put(msg.data)
        return ws

    app = web.Application()
    app.router.add_get('/api/intercom/identity', identity)
    app.router.add_post('/api/intercom/call', invite)
    app.router.add_post('/api/intercom/call/{call}', signal)
    app.router.add_get('/api/intercom/audio/{call}', audio)
    app.router.add_get('/api/intercom/video/{call}', video)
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


async def test_outgoing_video_negotiates_and_connects_independently(outgoing_env):
    bridge, _, peer, state, _, received, *_ = outgoing_env
    owner = object()
    state.update(video=True, accept_video=True)
    await bridge.place_call(owner, 'living-room', video=True)
    assert peer['invite']['video'] == {'camera': False}
    async with asyncio.timeout(2):
        while not bridge.snapshot()['video']['connected']:
            await asyncio.sleep(.001)
    assert peer['video_ws'] is not None
    call = bridge.call
    assert call.state == 'calling' and call.socket is None
    with pytest.raises(ValueError):
        await bridge.video_command(owner, call.call_id, call.video_stream, 'camera', on=True)
    with pytest.raises(ValueError):
        await bridge.video_command(owner, call.call_id, call.video_stream, 'open')


async def test_outgoing_answer_requests_video_key(outgoing_env):
    bridge, _, _, state, client, received, *_ = outgoing_env
    state.update(video=True, accept_video=True)
    await bridge.place_call(object(), 'living-room', video=True)
    async with asyncio.timeout(2):
        while not bridge.snapshot()['video']['connected']:
            await asyncio.sleep(.001)
    await answer(bridge, bridge.call.call_id, client)
    messages = {await asyncio.wait_for(received.get(), 2), await asyncio.wait_for(received.get(), 2)}
    assert '{"type": "key"}' in messages


async def test_outgoing_video_socket_failure_keeps_audio_call(outgoing_env):
    bridge, _, _, state, client, received, *_ = outgoing_env
    state.update(video=True, accept_video=True, fail_video_handshake=True)
    await bridge.place_call(object(), 'living-room', video=True)
    call = bridge.call
    # A failed video handshake now retries with backoff instead of
    # failing terminally; the audio call is unaffected either way.
    async with asyncio.timeout(1):
        while not bridge.snapshot()['video'].get('reconnecting'):
            await asyncio.sleep(.001)
    assert not bridge.snapshot()['video']['connected']
    assert not bridge.snapshot()['video']['failed']
    assert (await answer(bridge, call.call_id, client)).status == 200
    assert await asyncio.wait_for(received.get(), 1) == '{"type": "talk", "on": false}'
    assert bridge.call is call and call.state == 'in_call'


@pytest.fixture
async def receiving_phones(outgoing_env):
    _, discovery, *_ = outgoing_env
    async with AsyncExitStack() as stack:
        async def notify(_):
            pass

        async def add(kiosk_id):
            events = asyncio.Queue()
            phone = Bridge(KEY, '127.0.0.1', 0, kiosk_id, kiosk_id, lambda event, _: events.put_nowait(event), notify)
            await phone.start()
            stack.push_async_callback(phone.stop)
            discovery.peers[kiosk_id] = Peer(kiosk_id, kiosk_id, kiosk_id, '127.0.0.1', phone.port, False)
            return phone, events

        yield add


async def wait_for_state(bridge, *, state, recipients=None):
    async with asyncio.timeout(2):
        while True:
            snapshot = bridge.snapshot()
            if snapshot['state'] == state and snapshot.get('recipients') == recipients:
                return snapshot
            await asyncio.sleep(.001)


async def next_audio(events):
    async with asyncio.timeout(2):
        while (event := await events.get())['type'] != 'audio':
            pass
        return base64.b64decode(event['pcm'])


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


async def test_phone_broadcast_sends_one_way_audio_and_ends(outgoing_env):
    bridge, _, peer, state, _, received, _, events = outgoing_env
    state['invite_status'] = 'listening'
    owner = object()
    await bridge.place_broadcast(owner)
    snapshot = bridge.snapshot()
    call_id = snapshot['call_id']
    assert call_id and snapshot['kind'] == 'broadcast' and snapshot['direction'] == 'outgoing'
    assert snapshot['state'] == 'in_call' and snapshot['recipients'] == 1
    assert peer['invite']['kind'] == 'broadcast' and peer['invite']['call'] == call_id
    assert peer['invite']['video'] == {'camera': False}
    assert peer['invite']['from']['id'] == 'phone-test'
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": false}'

    with pytest.raises(ValueError, match='No active call for this connection'):
        await bridge.set_talk(object(), True)
    with pytest.raises(ValueError, match='Call belongs to another connection'):
        await bridge.end(owner=object(), call_id=call_id)
    with pytest.raises(ValueError, match='No announcement to reply to'):
        await bridge.reply(object(), call_id=call_id)

    pcm = b'\x12\x00\x34\x00'
    encoded = base64.b64encode(pcm).decode()
    await peer['ws'].send_bytes(pcm)
    await bridge.send_pcm(owner, encoded, 1)
    # These commands may all complete before the recipient's writer runs.
    await bridge.set_talk(owner, True, 1)
    await bridge.send_pcm(owner, encoded, 0)
    await bridge.send_pcm(owner, encoded, 1)
    await bridge.set_talk(owner, False, 2)
    await bridge.send_pcm(owner, encoded, 1)
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": true}'
    assert await asyncio.wait_for(received.get(), 2) == pcm
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": false}'
    await bridge.end(owner=owner, call_id=call_id)
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "end"}'
    assert bridge.snapshot()['state'] == 'idle'
    assert not bridge.saved_announcements
    assert not any(event.get('type') == 'audio' for event, _ in events)


async def test_end_announcement_drains_accepted_audio_before_end(outgoing_env, monkeypatch):
    bridge, _, _, state, _, received, _, _ = outgoing_env
    state['invite_status'] = 'listening'
    owner = object()
    await bridge.place_broadcast(owner)
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": false}'

    pcm = b'\x12\x00\x34\x00'
    writing, release_pcm = asyncio.Event(), asyncio.Event()
    send_bytes = ClientWebSocketResponse.send_bytes

    async def pause_pcm(ws, data, *args, **kwargs):
        writing.set()
        await release_pcm.wait()
        return await send_bytes(ws, data, *args, **kwargs)

    monkeypatch.setattr(ClientWebSocketResponse, 'send_bytes', pause_pcm)
    try:
        await bridge.set_talk(owner, True, 1)
        assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": true}'
        await bridge.send_pcm(owner, base64.b64encode(pcm).decode(), 1)
        await asyncio.wait_for(writing.wait(), 2)
        await bridge.set_talk(owner, False, 2)
        ending = asyncio.create_task(bridge.end(owner=owner))
        # Let End enter teardown, then let the healthy socket finish its write.
        await asyncio.sleep(0)
    finally:
        release_pcm.set()
    await asyncio.wait_for(ending, 3)

    frame = await asyncio.wait_for(received.get(), 2)
    assert frame == pcm, 'End must not arrive before accepted speech'
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": false}'
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "end"}'


async def test_end_announcement_waits_before_offering_another_broadcast(outgoing_env, receiving_phones, monkeypatch):
    bridge, discovery, _, _, _, _, _, _ = outgoing_env
    discovery.peers.pop('living-room')
    receiver, _ = await receiving_phones('hallway')
    owner = object()
    await bridge.place_broadcast(owner)
    old_call = receiver.call
    assert old_call is not None

    ending_on_wire, release_end = asyncio.Event(), asyncio.Event()
    send_json = ClientWebSocketResponse.send_json

    async def pause_end(ws, payload, *args, **kwargs):
        if payload.get('type') == 'end':
            ending_on_wire.set()
            await release_end.wait()
        return await send_json(ws, payload, *args, **kwargs)

    monkeypatch.setattr(ClientWebSocketResponse, 'send_json', pause_end)
    ending = asyncio.create_task(bridge.end(owner=owner))
    try:
        await asyncio.wait_for(ending_on_wire.wait(), 2)
        assert receiver.call is old_call
        assert bridge.snapshot()['state'] == 'ending'
        with pytest.raises(ValueError, match='Another call is already active'):
            await bridge.place_broadcast(owner)
    finally:
        release_end.set()
        await asyncio.wait_for(ending, 3)
    await wait_for_state(receiver, state='idle')
    await wait_for_state(bridge, state='idle')
    await bridge.place_broadcast(owner)
    assert receiver.call is not None and receiver.call is not old_call


async def test_end_waits_for_an_invited_receiver_that_already_accepted(outgoing_env, receiving_phones, monkeypatch):
    bridge, discovery, _, _, _, _, _, _ = outgoing_env
    discovery.peers.pop('living-room')
    accepted, release_invite = asyncio.Event(), asyncio.Event()
    incoming = Bridge.incoming

    async def delay_first_response(receiver, request):
        result = await incoming(receiver, request)
        if receiver.virtual_id == 'delayed' and not accepted.is_set():
            assert receiver.call is not None
            accepted.set()
            await release_invite.wait()
        return result

    monkeypatch.setattr(Bridge, 'incoming', delay_first_response)
    fast, _ = await receiving_phones('fast')
    delayed, _ = await receiving_phones('delayed')
    owner = object()
    await bridge.place_broadcast(owner)
    await asyncio.wait_for(accepted.wait(), 2)
    assert fast.call.socket is not None and delayed.call.socket is None

    ending = asyncio.create_task(bridge.end(owner=owner))
    try:
        await wait_for_state(fast, state='idle')
        assert delayed.call is not None
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(ending), .15)
        assert bridge.snapshot()['state'] == 'ending'
        with pytest.raises(ValueError, match='Another call is already active'):
            await bridge.place_broadcast(owner)
    finally:
        release_invite.set()
        await asyncio.wait_for(ending, 3)
    assert delayed.call is None
    await bridge.place_broadcast(owner)
    await wait_for_state(bridge, state='in_call', recipients=2)


async def test_end_announcement_times_out_a_stalled_writer(outgoing_env, monkeypatch):
    bridge, _, _, state, _, received, _, _ = outgoing_env
    state['invite_status'] = 'listening'
    owner = object()
    await bridge.place_broadcast(owner)
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": false}'

    writing, cancelled = asyncio.Event(), asyncio.Event()

    async def stalled_pcm(*_args):
        writing.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(ClientWebSocketResponse, 'send_bytes', stalled_pcm)
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.bridge.BROADCAST_DRAIN_TIMEOUT', .05)
    await bridge.set_talk(owner, True, 1)
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": true}'
    await bridge.send_pcm(owner, base64.b64encode(b'\x01\x00').decode(), 1)
    await asyncio.wait_for(writing.wait(), 2)
    await asyncio.wait_for(bridge.end(owner=owner), 1)
    assert cancelled.is_set()
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "end"}'
    assert bridge.snapshot()['state'] == 'idle'


async def test_audio_drain_deadline_does_not_interrupt_socket_close(outgoing_env, monkeypatch):
    bridge, _, _, state, _, received, _, _ = outgoing_env
    state['invite_status'] = 'listening'
    owner = object()
    await bridge.place_broadcast(owner)
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": false}'
    closing, release_close = asyncio.Event(), asyncio.Event()
    close = ClientWebSocketResponse.close

    async def pause_close(ws, *args, **kwargs):
        closing.set()
        await release_close.wait()
        return await close(ws, *args, **kwargs)

    monkeypatch.setattr(ClientWebSocketResponse, 'close', pause_close)
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.bridge.BROADCAST_DRAIN_TIMEOUT', .05)
    ending = asyncio.create_task(bridge.end(owner=owner))
    try:
        assert await asyncio.wait_for(received.get(), 2) == '{"type": "end"}'
        await asyncio.wait_for(closing.wait(), 2)
        # Audio drain has already completed; the peer still needs to close.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(ending), .15)
        assert bridge.snapshot()['state'] == 'ending'
    finally:
        release_close.set()
        await asyncio.wait_for(ending, 2)
    assert bridge.snapshot()['state'] == 'idle'


async def test_broadcast_fans_out_to_phone_and_delayed_kiosk_without_displacing_busy_phone(outgoing_env, receiving_phones):
    bridge, _, peer, state, client, received, _, _ = outgoing_env
    state.update(invite_gate=asyncio.Event(), invite_started=asyncio.Event(), invite_status='listening')
    phone, events = await receiving_phones('phone-recipient')
    busy, _ = await receiving_phones('phone-busy')
    signed = issue(KEY, 'existing', 'caller-id', secrets.token_urlsafe(8))
    async with client.post(f'http://127.0.0.1:{busy.port}/api/intercom/call',
                           headers={'Authorization': 'Bearer ' + signed},
                           json={'call': 'existing', 'kind': 'call',
                                 'from': {'id': 'caller-id', 'port': peer['port']}}) as result:
        assert (await result.json())['status'] == 'ringing'
    existing = busy.call

    owner = object()
    try:
        await asyncio.wait_for(bridge.place_broadcast(owner), 2)
        await asyncio.wait_for(state['invite_started'].wait(), 2)
        assert bridge.snapshot()['recipients'] == 1 and phone.snapshot()['state'] == 'listening'
        assert phone.snapshot()['call_id'] == bridge.snapshot()['call_id']
        assert phone.snapshot()['caller_id'] == bridge.virtual_id and phone.snapshot()['live']
        assert busy.call is existing

        first = b'\x34\x12'
        await bridge.set_talk(owner, True, 1)
        await bridge.send_pcm(owner, base64.b64encode(first).decode(), 1)
        assert await next_audio(events) == first
    finally:
        state['invite_gate'].set()
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": true}'
    assert bridge.snapshot()['recipients'] == 2

    second = b'\x78\x56'
    await bridge.send_pcm(owner, base64.b64encode(second).decode(), 1)
    assert await asyncio.wait_for(received.get(), 2) == second
    assert await next_audio(events) == second
    await phone.end()  # Recipient dismisses without ending anyone else's stream.
    await wait_for_state(bridge, state='in_call', recipients=1)
    assert phone.saved_announcements[0].pcm == first + second
    assert busy.call is existing
    await bridge.end(owner=owner)
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "end"}'


async def test_broadcast_invites_dnd_phone_but_skips_dnd_kiosk(outgoing_env, receiving_phones):
    bridge, discovery, peer, state, _, _, actions, _ = outgoing_env
    # The mock kiosk is on Do not disturb and must be skipped; the phone
    # from this integration is also on Do not disturb but saves the audio.
    state.update(dnd=True, invite_status='listening')
    phone, phone_events = await receiving_phones('quiet-phone')
    phone.do_not_disturb = lambda: True
    owner = object()
    await bridge.place_broadcast(owner)
    await asyncio.sleep(.05)  # Let the skipped kiosk's task finish probing.
    assert bridge.snapshot()['recipients'] == 1
    assert peer['invite'] is None and not actions
    kiosk_peer = discovery.peers['living-room']
    phone_peer = discovery.peers['quiet-phone']
    assert (kiosk_peer.status, kiosk_peer.is_phone) == ('dnd', False)
    assert (phone_peer.status, phone_peer.is_phone) == ('dnd', True)
    snap = phone.snapshot()
    assert (snap['state'], snap['kind'], snap['live']) == ('listening', 'broadcast', False)

    pcm = b'\x12\x00\x34\x00'
    await bridge.set_talk(owner, True, 1)
    await bridge.send_pcm(owner, base64.b64encode(pcm).decode(), 1)
    for _ in range(100):
        if phone.call and phone.call.recorded:
            break
        await asyncio.sleep(.001)
    await bridge.end(owner=owner)
    await wait_for_state(phone, state='idle')
    assert len(phone.saved_announcements) == 1
    assert phone.saved_announcements[0].pcm == pcm
    assert phone.saved_announcements[0].audible is False
    heard = []
    while not phone_events.empty():
        heard.append(phone_events.get_nowait())
    assert not [event for event in heard if event.get('type') == 'audio']


@pytest.mark.parametrize(('identity', 'result'), [({'tls': True}, 'tls'), ({'dnd': True}, 'dnd'),
    ({'enabled': False}, 'off'), ({'key': 'wrong'}, 'key'), ({}, 'busy')])
async def test_broadcast_reports_no_listeners_without_inviting_ineligible_peers(outgoing_env, identity, result):
    bridge, discovery, peer, state, _, _, actions, _ = outgoing_env
    state.update(identity, invite_status='busy')
    error = 'No devices are ready to receive announcements' if identity else 'No devices accepted the announcement'
    with pytest.raises(ValueError, match=error):
        await bridge.place_broadcast(object())
    assert bridge.snapshot()['state'] == 'idle' and bridge.snapshot()['reason'] == error
    assert discovery.peers['living-room'].status == ('ready' if result == 'busy' else result)
    assert (peer['invite'] is None) == bool(identity)
    assert not actions


async def test_refresh_resubscribe_reclaims_late_broadcast_acceptance(outgoing_env):
    bridge, _, peer, state, _, _, actions, _ = outgoing_env
    state.update(invite_started=asyncio.Event(), invite_gate=asyncio.Event(), invite_status='listening')
    connection = Mock(subscriptions={})
    connection.user.id = 'allowed'
    active = {'bridge': bridge, 'entry': SimpleNamespace(data={'user_id': 'allowed'}), 'subscribers': {},
              'owner_grace': None}
    hass = SimpleNamespace(data={'kiosk_phone_intercom': {'entries': {'phone': active}}},
                           async_create_task=asyncio.create_task)
    ws_subscribe(hass, connection, {'id': 1, 'entry_id': 'phone'})
    dialing = asyncio.create_task(ws_broadcast.__wrapped__(hass, connection, {'id': 2, 'entry_id': 'phone'}))
    try:
        await asyncio.wait_for(state['invite_started'].wait(), 2)
        connection.subscriptions.pop(1)()  # Dashboard refresh.
        ws_subscribe(hass, connection, {'id': 3, 'entry_id': 'phone'})
        state['invite_gate'].set()
        await asyncio.wait_for(dialing, 2)  # Reclaimed, not ended.
        connection.send_error.assert_not_called()
        assert bridge.snapshot()['state'] != 'idle'
        await bridge.end(owner=connection)
    finally:
        state['invite_gate'].set()
    await asyncio.wait_for(asyncio.gather(*bridge.broadcast_tasks), 2)
    assert bridge.snapshot()['state'] == 'idle' and not bridge.broadcast_tasks


async def test_broadcast_does_not_signal_a_peer_that_explicitly_rejected_the_invite(outgoing_env):
    bridge, _, peer, state, _, _, actions, _ = outgoing_env
    state.update(invite_http_status=409, invite_status='tls')
    with pytest.raises(ValueError, match='No devices accepted the announcement'):
        await bridge.place_broadcast(object())
    await asyncio.wait_for(asyncio.gather(*bridge.broadcast_tasks), 2)
    assert peer['invite']['kind'] == 'broadcast' and peer['ws'] is None
    assert not actions


async def test_broadcast_drops_a_blocked_audio_writer_without_blocking_other_receivers(
        outgoing_env, receiving_phones, monkeypatch):
    bridge, _, peer, state, _, received, _, _ = outgoing_env
    state['invite_status'] = 'listening'
    _, events = await receiving_phones('phone-recipient')
    send = ClientWebSocketResponse.send_bytes
    blocked = asyncio.Event()

    async def stalled_send(ws, *args, **kwargs):
        if ws._response.url.port == peer['port']:
            blocked.set()
            await asyncio.Future()  # Never writable; the sender must evict this peer.
        await send(ws, *args, **kwargs)

    monkeypatch.setattr(ClientWebSocketResponse, 'send_bytes', stalled_send)
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.bridge.BROADCAST_QUEUE_SIZE', 2)
    owner = object()
    await bridge.place_broadcast(owner)
    await wait_for_state(bridge, state='in_call', recipients=2)
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": false}'
    await bridge.set_talk(owner, True, 1)
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": true}'
    pcm = b'\x08\x09'
    for _ in range(5):
        await bridge.send_pcm(owner, base64.b64encode(pcm).decode(), 1)
        assert await next_audio(events) == pcm
    assert blocked.is_set()
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "end"}'
    await wait_for_state(bridge, state='in_call', recipients=1)


async def test_broadcast_duration_limit_ends_the_audio_socket(outgoing_env, monkeypatch):
    bridge, _, _, state, _, received, _, _ = outgoing_env
    state['invite_status'] = 'listening'
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.bridge.BROADCAST_DURATION', .15)
    await bridge.place_broadcast(object())
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "talk", "on": false}'
    assert await asyncio.wait_for(received.get(), 2) == '{"type": "end"}'
    await wait_for_state(bridge, state='idle')
    assert bridge.snapshot()['reason'] == 'Announcement ended'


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


def _lifecycle(events):
    from custom_components.kiosk_phone_intercom.call_state import CallStateTracker
    tracker = CallStateTracker({'state': 'idle'})
    fired = []
    for event, _ in events:
        if event.get('type') == 'state':
            fired.extend(name for name, _ in tracker.update(event))
    return fired


async def test_outgoing_decline_and_missed_report_specific_events(outgoing_env):
    bridge, _, peer, state, client, received, actions, events = outgoing_env
    await bridge.place_call(object(), 'living-room')
    assert (await answer(bridge, bridge.call.call_id, client, 'decline')).status == 200
    assert bridge.snapshot()['outcome'] == 'declined'
    assert _lifecycle(events) == ['declined']

    events.clear()
    await bridge.place_call(object(), 'living-room')
    assert (await answer(bridge, bridge.call.call_id, client, 'missed')).status == 200
    assert bridge.snapshot()['outcome'] == 'missed'
    assert _lifecycle(events) == ['missed']


async def test_outgoing_no_answer_timeout_reports_missed(outgoing_env):
    bridge, _, peer, state, client, received, actions, events = outgoing_env
    await bridge.place_call(object(), 'living-room')
    await bridge._expire(bridge.call, .001, 'cancel')
    assert bridge.snapshot()['outcome'] == 'missed'
    assert _lifecycle(events) == ['missed']


async def test_outgoing_announcement_with_no_listeners_emits_nothing(outgoing_env):
    bridge, _, peer, state, client, received, actions, events = outgoing_env
    state['invite_status'] = 'busy'
    with pytest.raises(ValueError, match='No devices accepted'):
        await bridge.place_broadcast(object())
    assert bridge.snapshot()['state'] == 'idle'
    assert bridge.snapshot()['outcome'] == 'announcement_not_connected'
    assert _lifecycle(events) == []


async def test_outgoing_announcement_lifecycle_on_first_listener(outgoing_env):
    bridge, _, peer, state, client, received, actions, events = outgoing_env
    state['invite_status'] = 'listening'
    owner = object()
    await bridge.place_broadcast(owner)
    assert bridge.snapshot()['announcement_started'] is True
    await bridge.end(owner=owner)
    # Broadcast cleanup finishes asynchronously; wait for idle publish.
    async with asyncio.timeout(2):
        while bridge.snapshot()['state'] != 'idle':
            await asyncio.sleep(.001)
    assert bridge.snapshot()['outcome'] == 'announcement_ended'
    assert _lifecycle(events) == ['announcement_started', 'announcement_ended']
