"""Network tests with an actual HTTP/WebSocket mock kiosk on loopback."""
import asyncio
import base64
import json
import secrets
import socket
import struct
import pytest
from aiohttp import ClientSession, web
from custom_components.kiosk_phone_intercom.auth import TokenVerifier, issue
from custom_components.kiosk_phone_intercom.bridge import Bridge
from custom_components.kiosk_phone_intercom.mdns import announcement

KEY = 'test-key-not-a-real-secret'
KIOSK = 'kiosk123'
VIRTUAL = 'phone-test'


def token(call, sender=KIOSK, key=KEY):
    return issue(key, call, sender, secrets.token_urlsafe(8))


@pytest.fixture
def phone_options():
    return {}


@pytest.fixture
async def setup_peer(phone_options):
    signals, events, notifications = [], [], []
    verifier = TokenVerifier(KEY)
    async def signal(request):
        bearer = request.headers.get('Authorization', '')
        if not bearer.startswith('Bearer ') or not verifier.verify(bearer[7:], request.match_info['call'], VIRTUAL):
            raise web.HTTPForbidden()
        signals.append((await request.json(), bearer))
        return web.json_response({'ok': True})
    app = web.Application()
    app.router.add_post('/api/intercom/call/{call}', signal)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
    port = site._server.sockets[0].getsockname()[1]
    async def notify(c): notifications.append(c.call_id)
    bridge = Bridge(KEY, '127.0.0.1', 0, VIRTUAL, 'Phone',
                    lambda event, owner: events.append((event, owner)), notify,
                    do_not_disturb=lambda: phone_options.get('dnd', False))
    await bridge.start()
    bridge_port = bridge.runner.sites.copy().pop()._server.sockets[0].getsockname()[1]
    client = ClientSession()
    yield bridge, f'http://127.0.0.1:{bridge_port}', port, signals, events, notifications, client
    await client.close(); await bridge.stop(); await runner.cleanup()


async def invite(client, base, port, call='call1', sender=KIOSK, key=KEY, tok=None, kind='call'):
    return await client.post(base + '/api/intercom/call', json={
        'call':call,'kind':kind,'from':{'id':sender,'name':'Kitchen','port':port}},
        headers={'Authorization':'Bearer ' + (tok or token(call, sender, key))})


async def test_ring_answer_duplex_hangup(setup_peer):
    bridge, base, port, signals, events, notifications, client = setup_peer
    res = await invite(client, base, port)
    assert res.status == 200 and (await res.json())['status'] == 'ringing'
    await asyncio.sleep(0)
    assert notifications == ['call1']
    owner = object()
    await bridge.answer(owner)
    assert signals[0][0] == {'action':'answer'}
    async with client.ws_connect(base.replace('http:', 'ws:') + '/api/intercom/audio/call1', params={'token':token('call1')}) as ws:
        assert (await ws.receive_json()) == {'type':'talk','on':False}
        assert bridge.snapshot()['state'] == 'in_call'
        kiosk_pcm = b'\x01\x00\xff\x7f'
        await ws.send_bytes(kiosk_pcm)
        for _ in range(100):
            if any(e[0]['type'] == 'audio' for e in events): break
            await asyncio.sleep(.001)
        packet, recipient = [e for e in events if e[0]['type'] == 'audio'][0]
        assert recipient is owner and base64.b64decode(packet['pcm']) == kiosk_pcm
        with pytest.raises(ValueError): await bridge.send_pcm(object(), base64.b64encode(kiosk_pcm).decode())
        await bridge.set_talk(owner, True)
        assert (await ws.receive_json()) == {'type':'talk', 'on':True}
        await bridge.send_pcm(owner, base64.b64encode(kiosk_pcm).decode())
        assert (await ws.receive()).data == kiosk_pcm
        await bridge.end(owner=owner)
        assert signals[-1][0] == {'action':'hangup'}
    assert bridge.snapshot()['state'] == 'idle'


async def test_wrong_key_replay_busy_and_cancel(setup_peer):
    bridge, base, port, signals, events, notifications, client = setup_peer
    assert (await invite(client, base, port, key='wrong')).status == 403
    first = token('call1')
    assert (await invite(client, base, port, tok=first)).status == 200
    assert (await invite(client, base, port, tok=first)).status == 403
    busy = await invite(client, base, port, call='call2')
    assert (await busy.json())['status'] == 'busy'
    cancel = await client.post(base+'/api/intercom/call/call1', json={'action':'cancel'},
                               headers={'Authorization':'Bearer '+token('call1')})
    assert cancel.status == 200 and bridge.call is None
    assert (await invite(client, base, port, tok=first)).status == 403


async def test_do_not_disturb_advertises_and_silences_new_calls(setup_peer, phone_options):
    bridge, base, port, _, events, notifications, client = setup_peer
    identity_url = base + '/api/intercom/identity'
    assert (await (await client.get(identity_url)).json())['dnd'] is False

    phone_options['dnd'] = True
    assert (await (await client.get(identity_url)).json())['dnd'] is True
    assert (await invite(client, base, port, key='wrong')).status == 403
    refused = await invite(client, base, port)
    assert refused.status == 200 and await refused.json() == {'status': 'dnd'}
    await asyncio.sleep(0)
    assert bridge.call is None
    assert events == [] and notifications == []

    phone_options['dnd'] = False
    assert (await (await client.get(identity_url)).json())['dnd'] is False
    ringing = await invite(client, base, port, call='next-call')
    assert (await ringing.json())['status'] == 'ringing'
    phone_options['dnd'] = True
    await bridge.answer(object())
    refused = await invite(client, base, port, call='another-call')
    assert (await refused.json())['status'] == 'dnd'
    assert bridge.call.call_id == 'next-call' and bridge.call.state == 'connecting'
    assert notifications == ['next-call']


async def test_decline_and_invalid_audio(setup_peer):
    bridge, base, port, signals, _, _, client = setup_peer
    await invite(client, base, port)
    await bridge.end()
    assert signals[-1][0] == {'action':'decline'}
    assert bridge.call is None
    with pytest.raises(ValueError): await bridge.send_pcm(object(), 'not-base64')


async def test_bad_sender_and_odd_input(setup_peer):
    bridge, base, port, signals, events, _, client = setup_peer
    assert (await invite(client, base, port, sender='bad/kiosk')).status == 400
    await invite(client, base, port)
    owner = object(); await bridge.answer(owner)
    async with client.ws_connect(base.replace('http:', 'ws:')+'/api/intercom/audio/call1', params={'token':token('call1')}) as ws:
        await ws.receive_json()
        with pytest.raises(ValueError): await bridge.send_pcm(owner, base64.b64encode(b'x').decode())
        await ws.send_bytes(b'x')
        await asyncio.sleep(.01)
        assert not [e for e in events if e[0]['type'] == 'audio']


def test_discovery_packet_contains_records():
    packet = announcement('phone-test', 'My phone', '192.0.2.1', 8767)
    assert struct.unpack('!HHHHHH', packet[:12]) == (0, 0x8400, 0, 5, 0, 0)
    assert b'_kiosk-satellite' in packet and b'id=phone-test' in packet and socket.inet_aton('192.0.2.1') in packet
    assert announcement('phone-test', 'My phone', '192.0.2.1', 8767, 0) != packet


async def test_missed_call_signals_and_releases_state(setup_peer):
    bridge, base, port, signals, _, _, client = setup_peer
    await invite(client, base, port)
    c = bridge.call
    await bridge._expire(c, .001, 'missed')
    assert bridge.call is None
    assert signals[-1][0] == {'action': 'missed'}


async def test_answer_without_audio_reports_connection_timeout(setup_peer):
    bridge, base, port, signals, events, _, client = setup_peer
    await invite(client, base, port)
    await bridge.answer(object())
    await bridge._expire(bridge.call, 0, 'hangup')
    assert signals[-1][0] == {'action': 'hangup'}
    assert events[-1][0]['state'] == 'idle'
    assert events[-1][0]['reason'] == 'Unable to connect audio'


async def test_stale_cleanup_cannot_end_a_new_call(setup_peer):
    bridge, base, port, signals, _, _, client = setup_peer
    await invite(client, base, port, call='first')
    old = bridge.call
    await bridge.end(notify_peer=False)
    await invite(client, base, port, call='second')
    await bridge.end(expected=old)
    assert bridge.call.call_id == 'second'


async def test_stale_card_actions_cannot_answer_or_end_a_new_call(setup_peer):
    bridge, base, port, signals, _, _, client = setup_peer
    owner = object()
    await invite(client, base, port, call='first')
    await bridge.end(notify_peer=False)
    await invite(client, base, port, call='second')
    with pytest.raises(ValueError, match='call has ended'):
        await bridge.answer(owner, call_id='first')
    with pytest.raises(ValueError, match='call has ended'):
        await bridge.end(owner=owner, call_id='first')
    assert bridge.call.call_id == 'second' and bridge.call.state == 'ringing'
    assert signals == []
    await bridge.answer(owner, call_id='second')
    await bridge.end(owner=owner, call_id='second')
    assert [message['action'] for message, _ in signals] == ['answer', 'hangup']


async def test_any_valid_kiosk_can_call_but_bad_key_cannot(setup_peer):
    bridge, base, port, signals, _, _, client = setup_peer
    response = await invite(client, base, port, call='another', sender='living-room')
    assert response.status == 200 and (await response.json())['status'] == 'ringing'
    assert bridge.call.caller_id == 'living-room'
    assert bridge.call.address == '127.0.0.1'
    await bridge.end(notify_peer=False)
    assert (await invite(client, base, port, sender='other-kiosk', key='wrong')).status == 403


async def test_talk_state_is_sent_only_by_call_owner(setup_peer):
    bridge, base, port, _, _, _, client = setup_peer
    await invite(client, base, port)
    owner = object(); await bridge.answer(owner)
    async with client.ws_connect(base.replace('http:', 'ws:')+'/api/intercom/audio/call1', params={'token':token('call1')}) as ws:
        assert (await ws.receive_json()) == {'type':'talk', 'on':False}
        with pytest.raises(ValueError):
            await bridge.set_talk(object(), True)
        await bridge.set_talk(owner, True)
        assert (await ws.receive_json()) == {'type':'talk', 'on':True}
        await bridge.set_talk(owner, False)
        assert (await ws.receive_json()) == {'type':'talk', 'on':False}


async def test_audio_disconnect_on_first_frame_releases_phone(setup_peer, monkeypatch):
    bridge, base, port, signals, _, _, client = setup_peer
    await invite(client, base, port)
    await bridge.answer(object())

    async def disconnected(socket, message):
        raise ConnectionResetError

    monkeypatch.setattr(web.WebSocketResponse, 'send_json', disconnected)
    async with client.ws_connect(base + '/api/intercom/audio/call1', params={'token': token('call1')}) as ws:
        await asyncio.wait_for(ws.receive(), 2)

    assert bridge.snapshot()['reason'] == 'Audio connection lost'
    assert signals[-1][0] == {'action': 'hangup'}
    response = await invite(client, base, port, call='next-call')
    assert (await response.json())['status'] == 'ringing'


async def test_audio_is_dropped_when_talk_is_released(setup_peer):
    bridge, base, port, _, _, _, client = setup_peer
    await invite(client, base, port)
    owner = object(); await bridge.answer(owner)
    pcm = b'\x01\x00\x02\x00'
    encoded = base64.b64encode(pcm).decode()
    async with client.ws_connect(base.replace('http:', 'ws:')+'/api/intercom/audio/call1', params={'token':token('call1')}) as ws:
        await ws.receive_json()
        await bridge.send_pcm(owner, encoded)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive(), .03)
        await bridge.set_talk(owner, True)
        assert (await ws.receive_json())['on'] is True
        await bridge.send_pcm(owner, encoded)
        assert (await ws.receive()).data == pcm
        await bridge.set_talk(owner, False)
        assert (await ws.receive_json())['on'] is False
        await bridge.send_pcm(owner, encoded)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive(), .03)


async def test_live_call_rejects_signaling_from_another_ip(setup_peer):
    from types import SimpleNamespace
    bridge, base, port, _, _, _, client = setup_peer
    await invite(client, base, port)
    async def json_body(): return {'action':'hangup'}
    request = SimpleNamespace(remote='192.168.1.22', match_info={'call_id':'call1'},
                              json=json_body, headers={'Authorization':'Bearer '+token('call1')})
    with pytest.raises(web.HTTPForbidden):
        await bridge.signal(request)
    assert bridge.call is not None


async def test_management_landing_redirects_without_leaking_secrets(setup_peer):
    bridge, base, _, _, _, _, client = setup_peer
    bridge.management_url = lambda: 'https://home.local/kiosk-phone-intercom-manage'
    response = await client.get(base+'/#intercom', allow_redirects=False)
    assert response.status == 302
    assert response.headers['Location'] == 'https://home.local/kiosk-phone-intercom-manage#virtual-kiosk'
    assert response.headers['Cache-Control'] == 'no-store'
    assert KEY not in await response.text()
    assert 'key' not in response.headers['Location']
    bridge.management_url = lambda: None
    response = await client.get(base+'/', allow_redirects=False)
    assert response.status == 503
    assert KEY not in await response.text()


async def test_announcement_plays_and_ends_without_hanging_up_the_kiosk(setup_peer):
    bridge, base, port, signals, events, notifications, client = setup_peer
    response = await invite(client, base, port, call='announce-1', kind='broadcast')
    assert response.status == 200
    assert await response.json() == {'status': 'listening', 'video': False}
    await asyncio.sleep(0)
    assert notifications == ['announce-1']
    snap = bridge.snapshot()
    assert (snap['state'], snap['kind'], snap['caller'], snap['caller_id']) == ('listening', 'broadcast', 'Kitchen', KIOSK)
    pcm = b'\x01\x00\xff\x7f'
    async with client.ws_connect(base.replace('http:', 'ws:') + '/api/intercom/audio/announce-1',
                                  params={'token': token('announce-1')}) as ws:
        assert await ws.receive_json() == {'type': 'talk', 'on': False}
        assert bridge.snapshot()['state'] == 'listening'
        await ws.send_bytes(pcm)
        for _ in range(100):
            if any(event.get('type') == 'audio' for event, _ in events):
                break
            await asyncio.sleep(.001)
        heard = next(event['pcm'] for event, _ in events if event.get('type') == 'audio')
        assert base64.b64decode(heard) == pcm
        await ws.send_json({'type': 'end'})
        await asyncio.wait_for(ws.receive(), 2)
    assert bridge.call is None
    assert bridge.snapshot()['reason'] == 'Announcement ended'
    assert signals == []
    follow = await invite(client, base, port, call='next-call')
    assert (await follow.json())['status'] == 'ringing'


async def test_second_announcement_audio_socket_is_rejected(setup_peer):
    bridge, base, port, signals, events, notifications, client = setup_peer
    await invite(client, base, port, call='announce-1', kind='broadcast')
    pcm = b'\x01\x00\xff\x7f'
    async with client.ws_connect(base.replace('http:', 'ws:') + '/api/intercom/audio/announce-1',
                                  params={'token': token('announce-1')}) as ws:
        assert await ws.receive_json() == {'type': 'talk', 'on': False}
        duplicate = await client.get(base + '/api/intercom/audio/announce-1',
                                     params={'token': token('announce-1')})
        assert duplicate.status == 403
        await ws.send_bytes(pcm)
        await ws.send_json({'type': 'end'})
        await asyncio.wait_for(ws.receive(), 2)
    assert bridge.call is None
    saved = bridge.snapshot()['announcements']
    assert len(saved) == 1 and bridge.announcement_pcm(saved[0]['id']) == pcm


async def test_dismissing_an_announcement_tells_only_this_phones_audio_socket(setup_peer):
    bridge, base, port, signals, _, _, client = setup_peer
    await invite(client, base, port, call='announce-1', kind='broadcast')
    async with client.ws_connect(base.replace('http:', 'ws:') + '/api/intercom/audio/announce-1',
                                  params={'token': token('announce-1')}) as ws:
        assert await ws.receive_json() == {'type': 'talk', 'on': False}
        leaving = asyncio.create_task(bridge.end(notify_peer=True))
        assert await asyncio.wait_for(ws.receive_json(), 2) == {'type': 'end'}
        await leaving
    assert signals == []
    assert bridge.call is None


async def test_do_not_disturb_saves_announcements_but_refuses_calls(setup_peer, phone_options):
    bridge, base, port, signals, events, notifications, client = setup_peer
    delivered = []

    async def on_saved(saved):
        delivered.append(saved)

    bridge.on_announcement = on_saved
    # Audible announcements are on; Do not disturb still keeps it silent.
    phone_options['dnd'] = True
    accepted = await invite(client, base, port, call='quiet', kind='broadcast')
    assert await accepted.json() == {'status': 'listening', 'video': False}
    snap = bridge.snapshot()
    assert (snap['state'], snap['kind'], snap['live']) == ('listening', 'broadcast', False)
    pcm = b'\x01\x00\xff\x7f'
    async with client.ws_connect(base.replace('http:', 'ws:') + '/api/intercom/audio/quiet',
                                  params={'token': token('quiet')}) as ws:
        assert await ws.receive_json() == {'type': 'talk', 'on': False}
        await ws.send_bytes(pcm)
        for _ in range(100):
            if bridge.call and bridge.call.recorded:
                break
            await asyncio.sleep(.001)
        await ws.send_json({'type': 'end'})
        await asyncio.wait_for(ws.receive(), 2)
    assert bridge.call is None and signals == []
    assert not [event for event, _ in events if event.get('type') == 'audio']
    saved = bridge.snapshot()['announcements']
    assert len(saved) == 1 and bridge.announcement_pcm(saved[0]['id']) == pcm
    for _ in range(100):
        if delivered:
            break
        await asyncio.sleep(.001)
    # audible=False is what sends the saved-announcement text notification.
    assert len(delivered) == 1 and delivered[0].audible is False and delivered[0].pcm == pcm

    refused = await invite(client, base, port, call='quiet-call')
    assert await refused.json() == {'status': 'dnd'}
    assert bridge.call is None

    phone_options['dnd'] = False
    assert (await (await invite(client, base, port, call='call1')).json())['status'] == 'ringing'
    busy = await invite(client, base, port, call='during-call', kind='broadcast')
    assert await busy.json() == {'status': 'busy'}
    assert bridge.call.call_id == 'call1' and bridge.call.kind == 'call'
    assert signals == []


async def test_unknown_invite_kind_is_rejected(setup_peer):
    bridge, base, port, _, _, _, client = setup_peer
    assert (await invite(client, base, port, kind='shout')).status == 400
    assert bridge.call is None


async def test_announcement_without_audio_releases_the_phone(setup_peer):
    bridge, base, port, signals, _, _, client = setup_peer
    await invite(client, base, port, call='announce-1', kind='broadcast')
    await bridge._expire(bridge.call, 0, 'hangup')
    assert bridge.call is None
    assert bridge.snapshot()['reason'] == 'The announcement did not connect'
    assert signals == []


async def test_announcement_audio_drop_releases_the_phone(setup_peer, monkeypatch):
    bridge, base, port, signals, _, _, client = setup_peer
    await invite(client, base, port, call='announce-1', kind='broadcast')

    async def disconnected(socket, message):
        raise ConnectionResetError

    monkeypatch.setattr(web.WebSocketResponse, 'send_json', disconnected)
    async with client.ws_connect(base + '/api/intercom/audio/announce-1', params={'token': token('announce-1')}) as ws:
        await asyncio.wait_for(ws.receive(), 2)
    assert bridge.snapshot()['reason'] == 'Audio connection lost'
    assert signals == []
    response = await invite(client, base, port, call='next-call')
    assert (await response.json())['status'] == 'ringing'


async def test_announcement_can_be_saved_instead_of_played_live(setup_peer):
    bridge, base, port, _, events, _, client = setup_peer
    bridge.play_announcements_live = lambda: False
    await invite(client, base, port, call='announce-1', kind='broadcast')
    assert bridge.snapshot()['live'] is False
    bridge.play_announcements_live = lambda: True
    assert bridge.snapshot()['live'] is False  # A change applies to the next broadcast.
    pcm = b'\x01\x00\xff\x7f'
    async with client.ws_connect(base.replace('http:', 'ws:') + '/api/intercom/audio/announce-1',
                                  params={'token': token('announce-1')}) as ws:
        await ws.receive_json()
        await ws.send_bytes(pcm)
        for _ in range(100):
            if bridge.call and bridge.call.recorded:
                break
            await asyncio.sleep(.001)
        await ws.send_json({'type': 'end'})
        await asyncio.wait_for(ws.receive(), 2)
    assert not [event for event, _ in events if event.get('type') == 'audio']
    saved = bridge.snapshot()['announcements']
    assert len(saved) == 1 and saved[0]['name'] == 'Kitchen'
    assert bridge.announcement_pcm(saved[0]['id']) == pcm
    bridge.set_transcript(saved[0]['id'], 'Dinner is ready')
    assert bridge.snapshot()['announcements'][0]['text'] == 'Dinner is ready'


async def test_live_announcement_is_kept_for_replay(setup_peer):
    bridge, base, port, _, events, _, client = setup_peer
    await invite(client, base, port, call='announce-1', kind='broadcast')
    pcm = b'\x01\x00\xff\x7f'
    async with client.ws_connect(base.replace('http:', 'ws:') + '/api/intercom/audio/announce-1',
                                  params={'token': token('announce-1')}) as ws:
        await ws.receive_json()
        await ws.send_bytes(pcm)
        for _ in range(100):
            if any(event.get('type') == 'audio' for event, _ in events):
                break
            await asyncio.sleep(.001)
        await ws.send_json({'type': 'end'})
        await asyncio.wait_for(ws.receive(), 2)
    assert any(event.get('type') == 'audio' for event, _ in events)
    assert bridge.announcement_pcm(bridge.snapshot()['announcements'][0]['id']) == pcm


async def test_reply_is_only_for_an_announcement(setup_peer):
    bridge, base, port, signals, _, _, client = setup_peer
    await invite(client, base, port)
    with pytest.raises(ValueError, match='No announcement to reply to'):
        await bridge.reply(object(), call_id='call1')
    assert bridge.call.state == 'ringing' and signals == []


def _lifecycle(events):
    from custom_components.kiosk_phone_intercom.call_state import CallStateTracker
    tracker = CallStateTracker({'state': 'idle'})
    fired = []
    for event, _ in events:
        if event.get('type') == 'state':
            fired.extend(name for name, _ in tracker.update(event))
    return fired


async def test_local_decline_while_ringing_reports_declined(setup_peer):
    # Dashboard/Companion Decline land in Bridge.end() while ringing.
    bridge, base, port, signals, events, _, client = setup_peer
    await invite(client, base, port)
    await bridge.end(owner=object(), outcome='declined')
    assert bridge.snapshot()['outcome'] == 'declined'
    assert _lifecycle(events) == ['ringing', 'declined']


async def test_ring_timeout_reports_missed(setup_peer):
    bridge, base, port, signals, events, _, client = setup_peer
    await invite(client, base, port)
    await bridge._expire(bridge.call, .001, 'missed')
    assert bridge.snapshot()['outcome'] == 'missed'
    assert _lifecycle(events) == ['ringing', 'missed']


async def test_peer_cancel_while_ringing_is_not_a_decline(setup_peer):
    bridge, base, port, signals, events, _, client = setup_peer
    await invite(client, base, port)
    cancel = await client.post(base + '/api/intercom/call/call1',
                               json={'action': 'cancel'},
                               headers={'Authorization': 'Bearer ' + token('call1')})
    assert cancel.status == 200
    assert bridge.snapshot()['outcome'] == 'ended'
    assert _lifecycle(events) == ['ringing', 'ended']


async def test_announcement_without_audio_socket_emits_no_lifecycle(setup_peer):
    bridge, base, port, signals, events, _, client = setup_peer
    await invite(client, base, port, call='announce-1', kind='broadcast')
    assert bridge.snapshot()['announcement_started'] is False
    await bridge.end(notify_peer=True)
    assert bridge.snapshot()['outcome'] == 'announcement_not_connected'
    assert _lifecycle(events) == []


async def test_announcement_lifecycle_starts_when_socket_connects(setup_peer):
    bridge, base, port, signals, events, _, client = setup_peer
    await invite(client, base, port, call='announce-1', kind='broadcast')
    async with client.ws_connect(base.replace('http:', 'ws:') + '/api/intercom/audio/announce-1',
                                  params={'token': token('announce-1')}) as ws:
        assert await ws.receive_json() == {'type': 'talk', 'on': False}
        assert bridge.snapshot()['announcement_started'] is True
        await ws.send_json({'type': 'end'})
        await asyncio.wait_for(ws.receive(), 2)
    assert bridge.snapshot()['outcome'] == 'announcement_ended'
    assert _lifecycle(events) == ['announcement_started', 'announcement_ended']


async def _peer_hangup(client, base, call):
    return await client.post(base + f'/api/intercom/call/{call}',
                             json={'action': 'hangup'},
                             headers={'Authorization': 'Bearer ' + token(call)})


async def test_announcement_peer_hangup_before_socket_reports_not_connected(setup_peer):
    # Phone-to-phone announcements clean up an accepted invite with an
    # HTTP hangup when audio cannot open; that teardown must keep the
    # announcement-specific outcome instead of a generic 'ended'.
    bridge, base, port, signals, events, _, client = setup_peer
    await invite(client, base, port, call='announce-1', kind='broadcast')
    assert bridge.snapshot()['announcement_started'] is False
    hangup = await _peer_hangup(client, base, 'announce-1')
    assert hangup.status == 200 and bridge.call is None
    assert bridge.snapshot()['outcome'] == 'announcement_not_connected'
    assert bridge.snapshot()['reason'] == 'The announcement did not connect'
    assert _lifecycle(events) == []


async def test_announcement_peer_hangup_after_socket_reports_announcement_ended(setup_peer):
    bridge, base, port, signals, events, _, client = setup_peer
    await invite(client, base, port, call='announce-1', kind='broadcast')
    async with client.ws_connect(base.replace('http:', 'ws:') + '/api/intercom/audio/announce-1',
                                  params={'token': token('announce-1')}) as ws:
        assert await ws.receive_json() == {'type': 'talk', 'on': False}
        assert bridge.snapshot()['announcement_started'] is True
        hangup = await _peer_hangup(client, base, 'announce-1')
        assert hangup.status == 200 and bridge.call is None
    assert bridge.snapshot()['outcome'] == 'announcement_ended'
    assert bridge.snapshot()['reason'] == 'Announcement ended'
    assert _lifecycle(events) == ['announcement_started', 'announcement_ended']
