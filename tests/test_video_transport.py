"""Video negotiation and transport over authenticated loopback sockets."""
import asyncio
import base64
from hashlib import sha256
import secrets

import pytest
from aiohttp import ClientSession, WSServerHandshakeError, web
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

from custom_components.kiosk_phone_intercom.auth import issue
from custom_components.kiosk_phone_intercom.bridge import Bridge

KEY = 'video-test-key'
VALID_VIDEO = b'\x01\x01\x40\x00\xf0' + bytes(4) + b'\x00\x00\x00\x01\x65\x01'


@pytest.fixture
async def video_env():
    events = []
    async def notify(_):
        pass
    bridge = Bridge(KEY, '127.0.0.1', 0, 'phone-test', 'Phone',
                    lambda event, owner: events.append((event, owner)), notify)
    await bridge.start()
    async with ClientSession() as client:
        yield bridge, client, events
    await bridge.stop()


async def test_identity_advertises_video_support(video_env):
    bridge, client, _ = video_env
    response = await client.get(f'http://127.0.0.1:{bridge.port}/api/intercom/identity')
    assert (await response.json())['video'] is True


async def test_incoming_video_negotiates_and_authenticates_socket(video_env):
    bridge, client, events = video_env
    call = 'video-call'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    response = await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {'camera': True}})
    assert await response.json() == {'status': 'ringing', 'video': True}
    assert bridge.snapshot()['video']['available']
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
        assert bridge.snapshot()['video']['connected']
        await ws.send_json({'type': 'camera', 'on': True})
        await ws.send_bytes(VALID_VIDEO)
        assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'ack', 'n': 1}
        assert not any(event['type'] == 'video' for event, _ in events)


async def test_owned_video_frames_controls_and_ack_window(video_env):
    from custom_components.kiosk_phone_intercom import video_media
    bridge, client, events = video_env
    call = 'video-owned'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {}})
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
        owner = object()
        bridge.call.owner = owner
        bridge.call.state = 'in_call'
        stream = bridge.snapshot()['video']['stream']
        active = {'bridge': bridge, 'subscribers': {owner: object()}}
        hass = SimpleNamespace(data={'kiosk_phone_intercom': {'entries': {'phone': active}}})
        app = web.Application()
        async def media_handler(request):
            return await video_media(hass, request)
        app.router.add_get('/api/kiosk_phone_intercom/video', media_handler)
        runner = web.AppRunner(app); await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
        url = f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/api/kiosk_phone_intercom/video'
        try:
            secret = secrets.token_bytes(32)
            ticket, digest = secret.hex(), sha256(secret).hexdigest()
            with pytest.raises(ValueError, match='Video connection unavailable'):
                await bridge.video_command(owner, call, stream, 'open', still_subscribed=lambda: True)
            result = await bridge.video_command(owner, call, stream, 'open', ticket_digest=digest,
                still_subscribed=lambda: owner in active['subscribers'])
            assert result is None, 'a WebSocket debug log must not receive the reusable ticket secret'
            with pytest.raises(WSServerHandshakeError):
                await client.ws_connect(url, protocols=['kiosk-intercom-video', digest])
            async with client.ws_connect(url, protocols=['kiosk-intercom-video', ticket]) as browser:
                assert browser.protocol == 'kiosk-intercom-video'
                assert await browser.receive_json() == {'type': 'ready'}
                with pytest.raises(WSServerHandshakeError):
                    await client.ws_connect(url, protocols=['kiosk-intercom-video', ticket])
                assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'key'}
                await ws.send_json({'type': 'camera', 'on': True})
                await ws.send_bytes(b'invalid')
                assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'ack', 'n': 1}
                # A dropped first frame has no outstanding browser ACK to
                # trigger recovery, even when attachment just requested a key.
                assert await asyncio.wait_for(ws.receive_json(), 1) == {'type': 'key'}
                await ws.send_bytes(VALID_VIDEO)
                assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'ack', 'n': 2}
                assert (await asyncio.wait_for(browser.receive(), 2)).data == (1).to_bytes(4, 'big') + VALID_VIDEO
                assert not any(event['type'] == 'video' for event, _ in events)
                await browser.send_json({'type': 'camera', 'on': True})
                assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'camera', 'on': True}
                await browser.send_bytes(VALID_VIDEO)
                assert (await asyncio.wait_for(ws.receive(), 2)).data == VALID_VIDEO
                await bridge.video_command(owner, call, stream, 'ack', n=1)
                await browser.send_json({'type': 'camera', 'on': False})
                assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'camera', 'on': False}
                await browser.send_bytes(VALID_VIDEO)  # A late capture callback must not revive the camera or close playback.
                await ws.send_bytes(VALID_VIDEO)
                assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'ack', 'n': 3}
                assert (await asyncio.wait_for(browser.receive(), 2)).data == (2).to_bytes(4, 'big') + VALID_VIDEO
                await browser.send_json({'type': 'camera', 'on': True})
                assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'camera', 'on': True}
                for _ in range(6):
                    await browser.send_bytes(VALID_VIDEO)
                    await asyncio.sleep(.005)
                assert await asyncio.wait_for(browser.receive_json(), 2) == {'type': 'key'}
        finally:
            await runner.cleanup()


async def test_ha_video_requires_subscription_and_owner(video_env):
    from custom_components.kiosk_phone_intercom import ws_video
    bridge, _, _ = video_env
    connection = Mock(subscriptions={})
    connection.user.id = 'allowed'
    active = {'bridge': bridge, 'entry': SimpleNamespace(data={'user_id': 'allowed'}), 'subscribers': {}}
    hass = SimpleNamespace(data={'kiosk_phone_intercom': {'entries': {'phone': active}}})
    msg = {'id': 1, 'entry_id': 'phone', 'call_id': 'x', 'stream': 1, 'action': 'key'}
    await ws_video.__wrapped__(hass, connection, msg)
    connection.send_error.assert_called_with(1, 'not_subscribed', 'Open the intercom card first')


async def test_video_socket_closes_on_end(video_env):
    bridge, client, _ = video_env
    call = 'ending-video'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()}, json={'call': call, 'kind': 'call',
        'from': {'id': 'kiosk', 'port': 1234}, 'video': {}})
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
        await bridge.end(notify_peer=False)
        msg = await asyncio.wait_for(ws.receive(), .5)
        assert msg.type.name in ('CLOSE', 'CLOSED')


async def test_answer_requests_key_after_preanswer_frames(video_env):
    bridge, client, events = video_env
    call = 'answer-video'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()}, json={'call': call, 'kind': 'call',
        'from': {'id': 'kiosk', 'port': 1234}, 'video': {'camera': True}})
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
        bridge._send_signal = AsyncMock(return_value=True)
        await bridge.answer(object(), call)
        assert await asyncio.wait_for(ws.receive_json(), 1) == {'type': 'key'}


async def test_video_rejects_invalid_token_and_stale_stream(video_env):
    bridge, client, _ = video_env
    call = 'auth-video'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()}, json={'call': call, 'kind': 'call',
        'from': {'id': 'kiosk', 'port': 1234}, 'video': {}})
    with pytest.raises(WSServerHandshakeError) as exc:
        await client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': 'bad'})
    assert exc.value.status == 403
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}):
        owner = object()
        bridge.call.owner = owner
        bridge.call.state = 'in_call'
        with pytest.raises(ValueError):
            await bridge.video_command(owner, call, bridge.call.video_stream + 1, 'key')


async def test_queued_frame_does_not_survive_camera_off_on(video_env, monkeypatch):
    bridge, client, _ = video_env
    call = 'camera-epoch'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call', headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {}})
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
        owner = object(); bridge.call.owner = owner; bridge.call.state = 'in_call'
        stream = bridge.call.video_stream
        await bridge.video_command(owner, call, stream, 'camera', on=True)
        assert not bridge._send_video_frame(bridge.call, bridge.call.video_data, VALID_VIDEO)
        await bridge.video_command(owner, call, stream, 'camera', on=False)
        await bridge.video_command(owner, call, stream, 'camera', on=True)
        for expected in (True, False, True):
            assert await asyncio.wait_for(ws.receive_json(), 1) == {'type': 'camera', 'on': expected}


async def test_video_disconnect_resets_local_camera(video_env):
    bridge, client, _ = video_env
    call = 'disconnect-video'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call', headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {}})
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
        owner = object(); bridge.call.owner = owner; bridge.call.state = 'in_call'
        await bridge.video_command(owner, call, bridge.call.video_stream, 'camera', on=True)
        assert (await ws.receive_json())['on'] is True
    async with asyncio.timeout(1):
        while bridge.snapshot()['video']['connected']:
            await asyncio.sleep(.001)
    assert bridge.snapshot()['video']['local_camera'] is False


async def test_control_flood_does_not_lose_the_latest_kiosk_ack(video_env, monkeypatch):
    bridge, client, _ = video_env
    call = 'video-priority'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call', headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {}})
    writing = asyncio.Event()
    unstall = asyncio.Event()
    original = web.WebSocketResponse.send_json

    async def stalled(ws, data, *args, **kwargs):
        writing.set()
        await unstall.wait()
        await original(ws, data, *args, **kwargs)

    monkeypatch.setattr(web.WebSocketResponse, 'send_json', stalled)
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
        owner = object()
        bridge.call.owner = owner
        bridge.call.state = 'in_call'
        stream = bridge.call.video_stream
        try:
            await bridge.video_command(owner, call, stream, 'camera', on=True)
            await asyncio.wait_for(writing.wait(), 1)
            for _ in range(40):
                await bridge.video_command(owner, call, stream, 'key')
            # Sending camera status in FIFO after the frames proves the reader
            # handled every frame while the writer was still stalled.
            for _ in range(6):
                await ws.send_bytes(VALID_VIDEO)
            await ws.send_json({'type': 'camera', 'on': True})
            async with asyncio.timeout(1):
                while not bridge.call.remote_camera:
                    await asyncio.sleep(0)
        finally:
            unstall.set()

        assert await asyncio.wait_for(ws.receive_json(), 1) == {'type': 'camera', 'on': True}
        async with asyncio.timeout(.5):
            while (data := await ws.receive_json()) != {'type': 'ack', 'n': 6}:
                assert data == {'type': 'key'}


async def test_peer_control_flood_is_bounded_and_only_closes_video(video_env):
    bridge, client, events = video_env
    call = 'peer-flood'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call', headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {}})
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
        bridge.call.owner = object(); bridge.call.state = 'in_call'
        before = len(events)
        for _ in range(80):
            await ws.send_json({'type': 'camera', 'on': True})
        async with asyncio.timeout(2):
            while bridge.call.video_socket is not None:
                await asyncio.sleep(.001)
        assert bridge.call is not None and bridge.call.state == 'in_call'
        assert sum(e['type'] == 'state' and e.get('video', {}).get('remote_camera') for e, _ in events[before:]) == 1


async def test_tickets_expire_and_unsubscribe_revokes_them(video_env):
    bridge, client, _ = video_env
    call = 'tickets'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call', headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {}})
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}):
        owner = object(); bridge.call.owner = owner; bridge.call.state = 'in_call'
        subscribed = [True]
        secret = secrets.token_bytes(32)
        ticket = secret.hex()
        await bridge.video_command(owner, call, bridge.call.video_stream, 'open', ticket_digest=sha256(secret).hexdigest(),
                                   still_subscribed=lambda: subscribed[0])
        subscribed[0] = False
        assert bridge.claim_video_ticket(ticket) is None
        subscribed[0] = True
        bridge.call.video_data.ticket_expires = 0
        assert bridge.claim_video_ticket(ticket) is None


async def _owned_browser(bridge, client, call):
    """Start incoming video call with owner; return (kiosk_ws_ctx, url, owner)."""
    from custom_components.kiosk_phone_intercom import video_media
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {'camera': True}})
    owner = object()
    active = {'bridge': bridge, 'subscribers': {owner: object()}}
    hass = SimpleNamespace(data={'kiosk_phone_intercom': {'entries': {'phone': active}}})
    app = web.Application()
    async def media_handler(request):
        return await video_media(hass, request)
    app.router.add_get('/api/kiosk_phone_intercom/video', media_handler)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
    url = f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/api/kiosk_phone_intercom/video'
    return token, owner, url, runner


async def test_browser_video_reclaims_with_fresh_ticket_after_drop(video_env):
    bridge, client, _ = video_env
    call = 'reclaim-video'
    token, owner, url, runner = await _owned_browser(bridge, client, call)
    try:
        async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
            bridge.call.owner = owner; bridge.call.state = 'in_call'
            stream = bridge.call.video_stream
            for round_ in range(2):
                secret = secrets.token_bytes(32)
                await bridge.video_command(owner, call, stream, 'open',
                    ticket_digest=sha256(secret).hexdigest(), still_subscribed=lambda: True)
                async with client.ws_connect(url, protocols=['kiosk-intercom-video', secret.hex()]) as browser:
                    assert await browser.receive_json() == {'type': 'ready'}
                    # Ticket stays single-use even though re-claim is allowed.
                    with pytest.raises(WSServerHandshakeError):
                        await client.ws_connect(url, protocols=['kiosk-intercom-video', secret.hex()])
                    # The first relay inherits camera-on from the invite; a browser
                    # reclaim on the same relay doesn't require a camera control.
                    await ws.send_bytes(VALID_VIDEO)
                    assert (await asyncio.wait_for(browser.receive(), 2)).data[4:] == VALID_VIDEO
                # Browser dropped: kiosk link survives, claim released.
                async with asyncio.timeout(2):
                    while bridge.call.video_data.browser_claimed:
                        await asyncio.sleep(.001)
                assert bridge.snapshot()['video']['connected']
                assert not bridge.snapshot()['video']['failed']
                # Drain ack/key control frames before next round.
                while True:
                    try:
                        await asyncio.wait_for(ws.receive_json(), .2)
                    except asyncio.TimeoutError:
                        break
    finally:
        await runner.cleanup()


async def test_incoming_video_socket_replacement_mid_call(video_env):
    bridge, client, _ = video_env
    call = 'replace-video'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {'camera': True}})
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as first:
        first_stream = bridge.call.video_stream
        # Start with the phone camera on and the kiosk camera on, so
        # replacement must resynchronize both per-link flags.
        owner = object()
        bridge.call.owner = owner
        bridge.call.state = 'in_call'
        await bridge.video_command(owner, call, first_stream, 'camera', on=True)
        assert await asyncio.wait_for(first.receive_json(), 2) == {'type': 'camera', 'on': True}
        await first.send_json({'type': 'camera', 'on': True})
        for _ in range(100):
            if bridge.call.remote_camera:
                break
            await asyncio.sleep(.01)
        assert bridge.snapshot()['video']['local_camera']
        async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as second:
            assert bridge.call.video_stream > first_stream
            assert bridge.snapshot()['video']['connected']
            assert not bridge.snapshot()['video']['failed']
            assert not bridge.snapshot()['video']['local_camera'], 'replacement resets local camera state'
            assert not bridge.snapshot()['video']['remote_camera'], 'replacement resets remote camera state'
            msg = await asyncio.wait_for(first.receive(), 2)
            assert msg.type.name in ('CLOSE', 'CLOSED')
            # Drain the keyframe request queued on relay install.
            assert await asyncio.wait_for(second.receive_json(), 2) == {'type': 'key'}
            # The browser's fresh camera-on must reach the new socket
            # (not be ignored as a duplicate), before any frame.
            await bridge.video_command(owner, call, bridge.call.video_stream, 'camera', on=True)
            bridge._send_video_frame(bridge.call, bridge.call.video_data, VALID_VIDEO)
            assert await asyncio.wait_for(second.receive_json(), 2) == {'type': 'camera', 'on': True}
            assert (await asyncio.wait_for(second.receive(), 2)).data == VALID_VIDEO
            await second.send_bytes(VALID_VIDEO)
            assert await asyncio.wait_for(second.receive_json(), 2) == {'type': 'ack', 'n': 1}


async def test_outgoing_video_redials_with_backoff_and_stops_after_hangup(video_env, monkeypatch):
    import custom_components.kiosk_phone_intercom.bridge as bridge_mod
    monkeypatch.setattr(bridge_mod, 'VIDEO_RECONNECT_DELAYS', (.05, .05, .05))
    bridge, client, _ = video_env
    connections = []
    async def kiosk_video(request):
        ws = web.WebSocketResponse(); await ws.prepare(request)
        connections.append(ws)
        if len(connections) == 1:
            await ws.close()  # Drop first link; bridge must redial.
            return ws
        async for _ in ws:
            pass
        return ws
    app = web.Application(); app.router.add_get('/api/intercom/video/{call_id}', kiosk_video)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        from custom_components.kiosk_phone_intercom.bridge import Call
        c = Call('out-video', 'kiosk', '127.0.0.1', port, 'Kitchen', '', state='in_call', owner=object(), outgoing=True)
        c.video_available = True
        bridge.call = c
        task = asyncio.create_task(bridge._connect_video(c))
        async with asyncio.timeout(3):
            while len(connections) < 2 or not bridge.snapshot()['video']['connected']:
                await asyncio.sleep(.005)
        assert not bridge.snapshot()['video']['failed']
        await bridge.end(notify_peer=False)
        await asyncio.wait_for(task, 2)
        count = len(connections)
        await asyncio.sleep(.2)
        assert len(connections) == count, 'no redial after hangup'
    finally:
        await runner.cleanup()


async def test_video_watchdog_requests_key_then_reconnects(video_env, monkeypatch):
    import custom_components.kiosk_phone_intercom.bridge as bridge_mod
    monkeypatch.setattr(bridge_mod, 'VIDEO_STALL_SECONDS', .2)
    bridge, client, _ = video_env
    call = 'stall-video'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {'camera': True}})
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
        bridge.call.owner = object(); bridge.call.state = 'in_call'; bridge.call.remote_camera = True
        # No frames: watchdog asks for a keyframe first...
        assert await asyncio.wait_for(ws.receive_json(), 3) == {'type': 'key'}
        # ...then closes the stalled link so reconnect can happen.
        async with asyncio.timeout(3):
            while bridge.call.video_socket is not None:
                await asyncio.sleep(.005)
        assert bridge.snapshot()['video']['reconnecting']
        assert not bridge.snapshot()['video']['failed']


async def test_browser_claim_released_when_media_handler_cancelled(video_env):
    """HA cancelling the media view must not latch the browser claim."""
    from custom_components.kiosk_phone_intercom import video_media
    bridge, client, _ = video_env
    call = 'cancel-video'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {'camera': True}})
    owner = object()
    active = {'bridge': bridge, 'subscribers': {owner: object()}}
    hass = SimpleNamespace(data={'kiosk_phone_intercom': {'entries': {'phone': active}}})
    handler_tasks = []
    app = web.Application()
    async def media_handler(request):
        handler_tasks.append(asyncio.current_task())
        return await video_media(hass, request)
    app.router.add_get('/api/kiosk_phone_intercom/video', media_handler)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
    url = f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/api/kiosk_phone_intercom/video'
    try:
        async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}) as ws:
            bridge.call.owner = owner; bridge.call.state = 'in_call'
            stream = bridge.call.video_stream
            secret = secrets.token_bytes(32)
            await bridge.video_command(owner, call, stream, 'open',
                ticket_digest=sha256(secret).hexdigest(), still_subscribed=lambda: True)
            browser = await client.ws_connect(url, protocols=['kiosk-intercom-video', secret.hex()])
            assert await browser.receive_json() == {'type': 'ready'}
            handler_tasks[-1].cancel()  # HA cancels the media handler.
            async with asyncio.timeout(2):
                while bridge.call.video_data.browser_claimed:
                    await asyncio.sleep(.001)
            await browser.close()
            # Fresh ticket rejoins the same call and renders a new frame.
            secret = secrets.token_bytes(32)
            await bridge.video_command(owner, call, stream, 'open',
                ticket_digest=sha256(secret).hexdigest(), still_subscribed=lambda: True)
            async with client.ws_connect(url, protocols=['kiosk-intercom-video', secret.hex()]) as browser2:
                assert await browser2.receive_json() == {'type': 'ready'}
                await ws.send_json({'type': 'camera', 'on': True})
                await ws.send_bytes(VALID_VIDEO)
                assert (await asyncio.wait_for(browser2.receive(), 2)).data[4:] == VALID_VIDEO
    finally:
        await runner.cleanup()


async def test_incoming_rejoin_timer_scoped_to_disconnect_generation(video_env, monkeypatch):
    import custom_components.kiosk_phone_intercom.bridge as bridge_mod
    monkeypatch.setattr(bridge_mod, 'VIDEO_INCOMING_REJOIN_SECONDS', .3)
    bridge, client, _ = video_env
    call = 'double-drop-video'
    token = lambda: issue(KEY, call, 'kiosk', secrets.token_urlsafe(8))
    await client.post(f'http://127.0.0.1:{bridge.port}/api/intercom/call',
        headers={'Authorization': 'Bearer ' + token()},
        json={'call': call, 'kind': 'call', 'from': {'id': 'kiosk', 'port': 1234}, 'video': {'camera': True}})
    bridge.call.owner = object(); bridge.call.state = 'in_call'
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}):
        pass  # First drop starts a 0.3s rejoin timer.
    await asyncio.sleep(.15)
    async with client.ws_connect(f'http://127.0.0.1:{bridge.port}/api/intercom/video/{call}', params={'token': token()}):
        pass  # Second drop gets its own full window.
    await asyncio.sleep(.2)  # Past first timer, inside second window.
    assert bridge.snapshot()['video']['reconnecting']
    assert not bridge.snapshot()['video']['failed'], 'first timer must not fail second rejoin'
    await asyncio.sleep(.25)  # Second window expires.
    assert bridge.snapshot()['video']['failed']
