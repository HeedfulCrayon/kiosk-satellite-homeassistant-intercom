"""Optional full HA 2026.11 smoke test, with local mock peer and real HA WebSocket.

Run from repository root with Home Assistant and aiohttp installed in an isolated venv.
"""
import asyncio
import base64
from hashlib import sha256
from io import BytesIO
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch
import secrets
import socket
import tempfile
from types import SimpleNamespace
import wave

from aiohttp import ClientSession, web, WSMsgType, WSServerHandshakeError
from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.core import Context
from homeassistant.components.stt import SpeechResult, SpeechResultState
from homeassistant.components.zeroconf.const import DATA_INSTANCE
from homeassistant.components.zeroconf.models import HaAsyncZeroconf, HaZeroconf
from zeroconf import IPVersion
from homeassistant.setup import async_setup_component
from custom_components.kiosk_phone_intercom.auth import TokenVerifier, issue, fingerprint
from custom_components.kiosk_phone_intercom.bridge import SavedAnnouncement
from custom_components.kiosk_phone_intercom.mdns import Announcer, announcement

KEY = 'test-key-not-a-real-secret'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


async def next_matching(ws, predicate):
    for _ in range(20):
        msg = await asyncio.wait_for(ws.receive_json(), 5)
        if predicate(msg): return msg
    raise AssertionError('expected websocket message not seen')


async def check_outgoing_broadcast(session, url, access, other_token, entry, mock_data, frames, notifications):
    async def auth(ws, token):
        assert (await ws.receive_json())['type'] == 'auth_required'
        await ws.send_json({'type': 'auth', 'access_token': token})
        assert (await ws.receive_json())['type'] == 'auth_ok'

    async def result(ws, msg_id):
        return await next_matching(ws, lambda msg: msg.get('type') == 'result' and msg.get('id') == msg_id)

    async def active(ws):
        msg = await next_matching(ws, lambda msg: msg.get('event', {}).get('state') == 'in_call')
        return msg['event']

    target = {'entry_id': entry.entry_id}
    broadcast = {'type': 'kiosk_phone_intercom/broadcast'}
    before = notifications.copy()
    async with session.ws_connect(url) as denied:
        await auth(denied, other_token)
        await denied.send_json({'id': 1, **broadcast, **target})
        rejected = await result(denied, 1)
        assert rejected.get('error', {}).get('code') == 'unauthorized', rejected

    async with session.ws_connect(url) as phone, session.ws_connect(url) as spectator:
        await auth(phone, access)
        await auth(spectator, access)
        await phone.send_json({'id': 1, **broadcast, **target})
        rejected = await result(phone, 1)
        assert rejected.get('error', {}).get('code') == 'not_subscribed', rejected
        for ws in (phone, spectator):
            await ws.send_json({'id': 2, 'type': 'kiosk_phone_intercom/subscribe', **target})
            assert (await result(ws, 2))['success']
        await phone.send_json({'id': 3, **broadcast, 'dashboard_path': entry.data['dashboard_path']})
        event = await active(phone)
        peer_event = await active(spectator)
        assert event['kind'] == 'broadcast' and event['direction'] == 'outgoing' and event['recipients'] == 1
        assert event['owner'] is True and peer_event['owner'] is False
        assert (await result(phone, 3))['success']
        call_id = event['call_id']
        assert mock_data['invite']['kind'] == 'broadcast' and mock_data['invite']['call'] == call_id
        assert '"on": false' in await asyncio.wait_for(frames.get(), 5)
        hangup = {'type': 'kiosk_phone_intercom/action', 'action': 'hangup', 'call_id': call_id, **target}
        await spectator.send_json({'id': 3, **hangup})
        rejected = await result(spectator, 3)
        assert rejected.get('error', {}).get('code') == 'invalid_action', rejected

        talk = {'type': 'kiosk_phone_intercom/talk', 'on': True, 'segment': 7, **target}
        await phone.send_json({'id': 4, **talk, 'call_id': 'stale'})
        rejected = await result(phone, 4)
        assert rejected.get('error', {}).get('code') == 'talk_error', rejected
        await phone.send_json({'id': 5, **talk, 'call_id': call_id})
        assert (await result(phone, 5))['success']
        assert '"on": true' in await asyncio.wait_for(frames.get(), 5)
        pcm = b'\x34\x12' * 1280
        await phone.send_json({'id': 6, 'type': 'kiosk_phone_intercom/audio', 'call_id': call_id,
                               'segment': 7, 'pcm': base64.b64encode(pcm).decode(), **target})
        assert (await result(phone, 6))['success']
        assert await asyncio.wait_for(frames.get(), 5) == pcm
        await phone.send_json({'id': 7, **hangup})
        msg = await next_matching(phone, lambda msg: msg.get('event', {}).get('state') == 'idle')
        assert not msg['event']['announcements']
        assert (await result(phone, 7))['success']
        assert '"end"' in await asyncio.wait_for(frames.get(), 5)
        assert notifications == before


async def check_video_access(session, ha_url, bridge_url, kiosk_port, access, other_token, entry):
    call_id = 'video-ha-smoke'
    target = {'entry_id': entry.entry_id}
    video = {'type': 'kiosk_phone_intercom/video', 'call_id': call_id, **target}
    frame = b'\x01\x01\x40\x00\xf0' + bytes(4) + b'\x00\x00\x00\x01\x65\x01'
    secret = secrets.token_bytes(32)
    digest = sha256(secret).hexdigest()


    def token():
        return issue(KEY, call_id, 'kiosk123', secrets.token_urlsafe(12))

    async def auth(ws, credential):
        assert (await ws.receive_json())['type'] == 'auth_required'
        await ws.send_json({'type': 'auth', 'access_token': credential})
        assert (await ws.receive_json())['type'] == 'auth_ok'

    async def command(ws, ident, msg, **fields):
        await ws.send_json({'id': ident, **msg, **fields})
        return await next_matching(ws, lambda data: data.get('type') == 'result' and data.get('id') == ident)

    subscribe = {'type': 'kiosk_phone_intercom/subscribe', **target}
    action = {'type': 'kiosk_phone_intercom/action', 'call_id': call_id, **target}
    async with (session.ws_connect(ha_url) as owner, session.ws_connect(ha_url) as spectator,
                session.ws_connect(ha_url) as denied):
        await auth(owner, access)
        await auth(spectator, access)
        await auth(denied, other_token)
        denied_result = await command(denied, 1, video, stream=1, action='open', ticket_digest=digest)
        assert denied_result['error']['code'] == 'unauthorized'
        unsubscribed = await command(owner, 1, video, stream=1, action='open', ticket_digest=digest)
        assert unsubscribed['error']['code'] == 'not_subscribed'
        assert (await command(owner, 2, subscribe))['success']
        assert (await command(spectator, 1, subscribe))['success']

        async with session.post(bridge_url + '/call', headers={'Authorization': 'Bearer ' + token()}, json={
            'call': call_id, 'kind': 'call', 'video': {'camera': True},
            'from': {'id': 'kiosk123', 'name': 'Kitchen', 'port': kiosk_port},
        }) as reply:
            data = await reply.json()
            assert data == {'status': 'ringing', 'video': True}, data

        async with session.ws_connect(bridge_url + '/video/' + call_id, params={'token': token()}) as kiosk:
            await kiosk.send_bytes(frame)
            assert await asyncio.wait_for(kiosk.receive_json(), 2) == {'type': 'ack', 'n': 1}
            result = await next_matching(owner, lambda data: data.get('event', {}).get('video', {}).get('connected'))
            stream = result['event']['video']['stream']
            assert result['event']['state'] == 'ringing' and not result['event'].get('owner')
            assert (await command(owner, 3, video, stream=stream, action='open', ticket_digest=digest))['error']['code'] == 'video_error'
            assert (await command(owner, 4, action, action='answer'))['success']
            assert await asyncio.wait_for(kiosk.receive_json(), 2) == {'type': 'key'}

            disallowed = await command(spectator, 2, video, stream=stream, action='key')
            assert disallowed['error']['code'] == 'video_error'
            stale = await command(owner, 5, video, stream=stream + 1, action='key')
            assert stale['error']['code'] == 'video_error'
            assert (await command(spectator, 3, video, stream=stream, action='open', ticket_digest=digest))['error']['code'] == 'video_error'
            approval = await command(owner, 6, video, stream=stream, action='open', ticket_digest=digest)
            assert approval['success'] and approval.get('result') is None
            media_url = ha_url.replace('/api/websocket', '/api/kiosk_phone_intercom/video')
            try:
                await session.ws_connect(media_url, protocols=['kiosk-intercom-video', digest])
            except WSServerHandshakeError as err:
                assert err.status == 403
            else:
                raise AssertionError('The public digest was accepted instead of the ticket secret')
            async with session.ws_connect(media_url, protocols=['kiosk-intercom-video', secret.hex()]) as media:
                assert media.protocol == 'kiosk-intercom-video'
                assert await media.receive_json() == {'type': 'ready'}
                assert await asyncio.wait_for(kiosk.receive_json(), 2) == {'type': 'key'}
                await kiosk.send_bytes(frame)
                assert await asyncio.wait_for(kiosk.receive_json(), 2) == {'type': 'ack', 'n': 2}
                assert (await asyncio.wait_for(media.receive(), 2)).data == (1).to_bytes(4, 'big') + frame
                assert (await command(owner, 7, video, stream=stream, action='ack', n=1))['success']
                await media.send_json({'type': 'camera', 'on': True})
                assert await asyncio.wait_for(kiosk.receive_json(), 2) == {'type': 'camera', 'on': True}
                event = await next_matching(spectator, lambda data: data.get('event', {}).get('type') == 'video'
                    or data.get('event', {}).get('video', {}).get('local_camera'))
                assert event['event']['type'] == 'state' and event['event']['owner'] is False
                await media.send_bytes(frame)
                msg = await asyncio.wait_for(kiosk.receive(), 2)
                assert msg.type == WSMsgType.BINARY and msg.data == frame
                assert (await command(owner, 8, action, action='hangup'))['success']
                assert (await asyncio.wait_for(kiosk.receive(), 2)).type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
    print('PASS: video negotiates over real HA and isolates media and controls to the owning connection')


async def start_intercom_flow(admin, flow_url, kind='phone'):
    async with admin.post(flow_url, json={'handler': 'kiosk_phone_intercom'}) as response:
        menu = await response.json()
        assert response.status == 200 and menu['type'] == 'menu', menu
        assert set(menu['menu_options']) == {'phone', 'go2rtc'}, menu
    async with admin.post(f'{flow_url}/{menu["flow_id"]}', json={'next_step_id': kind}) as response:
        flow = await response.json()
        assert response.status == 200 and flow['type'] == 'form' and flow['step_id'] == kind, flow
        return flow


async def check_go2rtc_door(hass, ha_url, access, receiving_entry):
    from homeassistant.helpers import device_registry as dr
    from custom_components.kiosk_phone_intercom.discovery import Peer
    from tests.test_go2rtc_call import until

    bell = 'binary_sensor.smoke_doorbell'
    contact = 'binary_sensor.smoke_door_contact'
    for entity_id in (bell, contact):
        hass.states.async_set(entity_id, 'off')
    await hass.async_block_till_done()
    data = hass.data['kiosk_phone_intercom']
    phone = data['entries'][receiving_entry.entry_id]['bridge']
    flow_url = f'{ha_url}/api/config/config_entries/flow'
    config = {'display_name': 'Side Gate', 'go2rtc_url': 'rtsp://192.168.88.5:8554/gate',
              'call_sensor': bell, 'door_sensor': contact, 'ring_targets': [phone.virtual_id],
              'key': KEY, 'network': 'test-network', 'tls': False}
    async with ClientSession(headers={'Authorization': f'Bearer {access}'}) as admin:
        flow = await start_intercom_flow(admin, flow_url, 'go2rtc')
        selector = next(f for f in flow['data_schema'] if f['name'] == 'ring_targets')
        assert phone.virtual_id in str(selector), selector
        assert not any(f['name'] == 'notify_entity' for f in flow['data_schema'])
        async with admin.post(f'{flow_url}/{flow["flow_id"]}', json=config) as response:
            result = await response.json()
            assert response.status == 200 and result['type'] == 'create_entry', result
    entry_id = result['result']['entry_id']
    try:
        assert hass.config_entries.async_get_entry(entry_id).state.value == 'loaded'
        assert entry_id not in data['entries'], 'go2rtc must not create a phone endpoint or dashboard'
        device = next((device for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
                       if ('kiosk_phone_intercom', entry_id) in device.identifiers), None)
        assert device is not None and device.name == 'Side Gate'
        door = data['go2rtc_entries'][entry_id]['bridge']
        door.discovery.peers[phone.virtual_id] = Peer(
            phone.virtual_id, phone.virtual_id, phone.display_name, phone.local_ip, phone.port, False,
        )

        def no_media_while_ringing():
            raise AssertionError('Opening media while the doorbell is ringing')

        door.media_factory = no_media_while_ringing
        hass.states.async_set(bell, 'on')
        async with asyncio.timeout(4):
            await until(lambda: phone.call is not None)
            assert phone.call.name == 'Side Gate' and door.call.state == 'calling'
            assert door.call.media_task is None
            hass.states.async_set(contact, 'on')
            await until(lambda: door.call is None and phone.call is None)
            assert door.last_reason == 'Door opened'
        async with ClientSession(headers={'Authorization': f'Bearer {access}'}) as admin:
            async with admin.post(flow_url, json={'handler': 'kiosk_phone_intercom', 'entry_id': entry_id}) as response:
                form = await response.json()
                assert response.status == 200 and form['step_id'] == 'reconfigure_go2rtc', form
                assert KEY not in str(form), 'Reconfigure must not return the shared key'
            config.pop('key')
            config.pop('door_sensor')
            async with admin.post(f'{flow_url}/{form["flow_id"]}', json=config) as response:
                updated = await response.json()
                assert response.status == 200 and updated['reason'] == 'reconfigure_successful', updated
        await hass.async_block_till_done()
        restored = hass.config_entries.async_get_entry(entry_id)
        assert restored.state.value == 'loaded' and not restored.data['door_sensor']
        assert restored.data['ring_targets'] == [phone.virtual_id] and restored.data['key'] == KEY
        assert data['go2rtc_entries'][entry_id]['bridge'] is not door and door.session.closed
    finally:
        await hass.config_entries.async_remove(entry_id)
    assert entry_id not in data['go2rtc_entries']
    print('PASS: Go2rtc setup, doorbell rings the selected phone without opening media, and opening the door cancels the ring')


async def check_registered_companion_push(hass, ha_url, kiosk_port, access, user_id, pushes):
    """Use real Mobile App registrations and notify services, with a local relay."""
    from homeassistant.helpers import entity_registry as er

    registrations = {}
    flow_url = f'{ha_url}/api/config/config_entries/flow'
    apps = {
        'iOS': ('io.robbie.HomeAssistant', 'Apple', 'iPhone', '26.1'),
        'Android': ('io.homeassistant.companion.android', 'Google', 'Pixel', '16'),
    }
    async with ClientSession(headers={'Authorization': f'Bearer {access}'}) as admin, ClientSession() as peer:
        for os_name, (app_id, manufacturer, model, version) in apps.items():
            async with admin.post(f'{ha_url}/api/mobile_app/registrations', json={
                'app_id': app_id, 'app_name': 'Home Assistant', 'app_version': 'Test',
                'device_id': f'test-{os_name}', 'device_name': f'Test {os_name}',
                'manufacturer': manufacturer, 'model': model, 'os_name': os_name,
                'os_version': version, 'supports_encryption': False,
                'app_data': {'push_url': f'http://127.0.0.1:{kiosk_port}/push', 'push_token': f'mock-{os_name}'},
            }) as response:
                assert response.status == 201, await response.text()
                registrations[os_name] = (await response.json())['webhook_id']
        await hass.async_block_till_done()

        for os_name, (app_id, _, _, _) in apps.items():
            entry = next(e for e in hass.config_entries.async_entries('mobile_app')
                         if e.data['webhook_id'] == registrations[os_name])
            entity = next(e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
                          if e.domain == 'notify')
            flow = await start_intercom_flow(admin, flow_url)
            bridge_port = free_port()
            async with admin.post(f'{flow_url}/{flow["flow_id"]}', json={
                'network': 'test-network', 'key': KEY, 'notify_entity': entity, 'port': bridge_port,
                'display_name': f'Test {os_name}', 'user_id': user_id,
            }) as response:
                result = await response.json()
                assert result['type'] == 'create_entry', result
            await hass.async_block_till_done()
            phone_id = result['result']['entry_id']
            phone = hass.config_entries.async_get_entry(phone_id)
            assert phone.state.value == 'loaded'
            try:
                call_id = f'test-{os_name}'
                token = issue(KEY, call_id, 'kiosk123', secrets.token_urlsafe(9))
                async with peer.post(f'http://127.0.0.1:{bridge_port}/api/intercom/call', json={
                    'call': call_id, 'kind': 'call', 'from': {'id': 'kiosk123', 'name': 'Kitchen', 'port': kiosk_port},
                }, headers={'Authorization': f'Bearer {token}'}) as response:
                    assert (await response.json())['status'] == 'ringing'
                push = await asyncio.wait_for(pushes.get(), 5)
                assert push['registration_info']['app_id'] == app_id
                assert push['push_token'] == f'mock-{os_name}'
                assert push['message'] == 'Kitchen is calling'
                data = push['data']
                tag_bytes = len(data['tag'].encode('utf-8'))
                assert tag_bytes <= 64
                link_key = 'url' if os_name == 'iOS' else 'clickAction'
                assert data[link_key] == data['actions'][0]['uri'] == phone.data['dashboard_path']
                decline = data['actions'][1]
                assert decline['title'] == 'Decline' and decline['authenticationRequired']
                async with peer.post(f'{ha_url}/api/webhook/{registrations[os_name]}', json={
                    'type': 'fire_event', 'data': {'event_type': 'mobile_app_notification_action',
                                                  'event_data': {'action': decline['action']}},
                }) as response:
                    assert response.status == 200
                clear = await asyncio.wait_for(pushes.get(), 5)
                assert clear['registration_info']['app_id'] == app_id
                assert clear['message'] == 'clear_notification' and clear['data']['tag'] == data['tag']
                bridge = hass.data['kiosk_phone_intercom']['entries'][phone_id]['bridge']
                assert bridge.call is None
                await bridge.on_announcement(SavedAnnouncement(
                    name='Kitchen', caller_id='kiosk123', announcement_id='saved', pcm=b'', audible=False))
                announcement = await asyncio.wait_for(pushes.get(), 5)
                assert announcement['registration_info']['app_id'] == app_id
                assert announcement['message'] == 'Kitchen made an announcement'
                assert announcement['data'][link_key] == phone.data['dashboard_path']
                assert announcement['data']['tag'] != data['tag']
                assert pushes.empty(), 'push must only reach the selected Companion registration'
                print(f'PASS: {os_name} call and announcement pushes received by the local relay')
                print(f'      Dashboard link, Decline, and matching clear ({tag_bytes}-byte call tag)')
            finally:
                await hass.config_entries.async_remove(phone_id)


async def main():
    logging.basicConfig(level=logging.ERROR)
    with tempfile.TemporaryDirectory(prefix='kiosk-ha-test-') as tmp:
        cfg = Path(tmp)
        (cfg/'custom_components').mkdir()
        (cfg/'custom_components'/'kiosk_phone_intercom').symlink_to(Path('custom_components/kiosk_phone_intercom').resolve(), target_is_directory=True)
        hass = HomeAssistant(str(cfg))
        loader.async_setup(hass)
        # Keep HA's shared discovery instance off the surrounding network.
        test_zc = HaAsyncZeroconf(zc=HaZeroconf(interfaces=['127.0.0.1'], ip_version=IPVersion.V4Only))
        hass.data[DATA_INSTANCE] = test_zc
        ha_port, bridge_port = free_port(), free_port()
        ha = await bootstrap.async_from_config_dict({'homeassistant':{}, 'http':{'server_host':'127.0.0.1','server_port':ha_port}, 'mobile_app':{}}, hass)
        assert ha is not None
        hass.config.internal_url = f'http://127.0.0.1:{ha_port}'
        assert await async_setup_component(hass, 'kiosk_phone_intercom', {})
        # Isolate the virtual phone on loopback while testing the real HA flow.
        address_patch = patch('custom_components.kiosk_phone_intercom.async_get_local_address', new_callable=AsyncMock, return_value='127.0.0.1')
        address_patch.start()
        network_patch = patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', new_callable=AsyncMock, return_value={'test-network': {'address':'127.0.0.1', 'label':'Loopback test'}, 'other-network': {'address':'127.0.0.1', 'label':'Other network'}})
        network_patch.start()
        notification_flow_patch = patch('custom_components.kiosk_phone_intercom.config_flow.mobile_notify_target', return_value=('entity-test', 'mobile_app_test'))
        notification_flow_patch.start()
        notification_send_patch = patch('custom_components.kiosk_phone_intercom.mobile_notify_target', return_value=('entity-test', 'mobile_app_test'))
        notification_send_patch.start()
        assert await async_setup_component(hass, 'config', {})
        user = await hass.auth.async_create_user('Test user', group_ids=[GROUP_ID_ADMIN])
        await hass.async_start()
        refresh = await hass.auth.async_create_refresh_token(user, client_id='http://localhost/')
        access = hass.auth.async_create_access_token(refresh)
        stt_entity = 'stt.intercom_test'
        hass.states.async_set(stt_entity, 'idle')
        next_entity = 'stt.next_intercom_test'
        info = {'network':'test-network', 'key':KEY,
                'notify_entity':'notify.test_phone', 'port':bridge_port,
                'display_name':'Test Phone', 'user_id':user.id}
        flow_url = f'http://127.0.0.1:{ha_port}/api/config/config_entries/flow'

        async def open_reconfigure(admin, entry):
            async with admin.post(flow_url, json={'handler':'kiosk_phone_intercom', 'entry_id':entry.entry_id}) as response:
                form = await response.json()
                assert response.status == 200 and form['type'] == 'form' and form['step_id'] == 'reconfigure', form
                return form

        async def submit_reconfigure(admin, form, data, *, error=None):
            async with admin.post(f'{flow_url}/{form["flow_id"]}', json=data) as response:
                result = await response.json()
                assert response.status == 200, result
                if error:
                    assert result['type'] == 'form' and result['errors'] == {'stt_entity': error}, result
                    return result
                assert result['type'] == 'abort' and result['reason'] == 'reconfigure_successful', result
            await hass.async_block_till_done()
        # The real UI uses this REST endpoint; its flow context does not include a user_id.
        async with ClientSession(headers={'Authorization': 'Bearer '+access}) as admin:
            async with admin.get(f'http://127.0.0.1:{ha_port}/kiosk_phone_intercom/frontend-translations/fr.json') as response:
                assert response.status == 200
                assert (await response.json())['Answer'] == 'Répondre'
            # An unrelated existing dashboard must never be overwritten.
            async with admin.ws_connect(f'http://127.0.0.1:{ha_port}/api/websocket') as admin_ws:
                await admin_ws.receive_json()
                await admin_ws.send_json({'type':'auth','access_token':access})
                assert (await admin_ws.receive_json())['type'] == 'auth_ok'
                await admin_ws.send_json({'id':101,'type':'lovelace/dashboards/create',
                                          'url_path':'kiosk-phone-intercom','title':'Existing dashboard'})
                assert (await next_matching(admin_ws,lambda x:x.get('id')==101))['success']
                await admin_ws.send_json({'id':102,'type':'lovelace/config/save','url_path':'kiosk-phone-intercom',
                                          'config':{'views':[{'title':'Existing view','cards':[]}]}})
                assert (await next_matching(admin_ws,lambda x:x.get('id')==102))['success']
            flow = await start_intercom_flow(admin, flow_url)
            names = {field['name'] for field in flow['data_schema']}
            assert not names.intersection({'peer_ip','peer_id','dashboard_path','local_ip'}), names
            assert 'network' in names, names
            user_field = next(field for field in flow['data_schema'] if field['name']=='user_id')
            assert user.id in str(user_field), user_field
            hass.config.language = 'fr'
            async with admin.post(f'http://127.0.0.1:{ha_port}/api/config/config_entries/flow/{flow["flow_id"]}',
                                  json=info) as response:
                result = await response.json()
                assert response.status == 200 and result['type'] == 'create_entry', result
        await hass.async_block_till_done()
        entry = hass.config_entries.async_entries('kiosk_phone_intercom')[0]
        assert entry.title == 'Test Phone'
        assert entry.data['user_id'] == user.id
        assert entry.data['managed_dashboard'] == 'kiosk-phone-intercom-2', entry.data
        assert entry.data['dashboard_path'] == '/' + entry.data['managed_dashboard'] + '/phone-' + entry.entry_id.lower()
        from homeassistant.components.lovelace.const import LOVELACE_DATA
        dashboard = hass.data[LOVELACE_DATA].dashboards[entry.data['managed_dashboard']]
        from custom_components.kiosk_phone_intercom.dashboard import dashboards_collection, ensure_dashboard
        sidebar = next(item for item in dashboards_collection(hass).async_items()
                       if item['url_path'] == entry.data['managed_dashboard'])
        assert sidebar['title'] == 'Interphone téléphonique'
        hass.config.language = 'en'
        dash_config = await dashboard.async_load(False)
        assert dash_config['views'][0]['visible'] == [{'user': user.id}]
        assert dash_config['views'][0]['cards'][0] == {'type': 'custom:kiosk-phone-intercom-card', 'entry_id': entry.entry_id}
        existing = hass.data[LOVELACE_DATA].dashboards['kiosk-phone-intercom']
        assert (await existing.async_load(False))['views'][0]['title'] == 'Existing view'
        dash_config['views'][0]['title'] = 'User edited'
        await dashboard.async_save(dash_config)
        await ensure_dashboard(hass, entry)
        assert sidebar['title'] == 'Interphone téléphonique', 'do not rename an existing dashboard on language change'
        assert (await dashboard.async_load(False))['views'][0]['title'] == 'User edited'
        assert (await existing.async_load(False))['views'][0]['title'] == 'Existing view'
        assert any(item.get('url') == '/kiosk_phone_intercom/card.js' for item in hass.data[LOVELACE_DATA].resources.async_items())
        assert entry.state.value == 'loaded', entry.state
        from homeassistant.helpers import entity_registry as er
        registry = er.async_get(hass)
        def setting_id(domain, key):
            return registry.async_get_entity_id(domain, 'kiosk_phone_intercom', f'{entry.entry_id}_{key}')
        select_id = setting_id('select', 'stt_entity')
        assert select_id, 'an existing phone must expose a speech-to-text select even without a provider'
        assert hass.states.get(select_id).state == 'none'
        assert hass.states.get(select_id).attributes['options'] == ['none', stt_entity]
        async with ClientSession(headers={'Authorization': 'Bearer '+access}) as admin:
            form = await open_reconfigure(admin, entry)
            form = await submit_reconfigure(admin, form, {'network':'test-network', 'stt_entity':'stt.missing'}, error='invalid_stt')
            await submit_reconfigure(admin, form, {'network':'test-network', 'stt_entity':stt_entity})
        assert entry.data['stt_entity'] == stt_entity and entry.state.value == 'loaded'
        assert hass.states.get(select_id).state == stt_entity
        assert not setting_id('switch', 'transcribe_announcements')
        channel_id = setting_id('text', 'notification_channel')
        vibration_id = setting_id('text', 'notification_vibration')
        persistent_id = setting_id('switch', 'notification_persistent')
        dnd_id = setting_id('switch', 'do_not_disturb')
        assert dnd_id and hass.states.get(dnd_id).state == 'off'
        assert channel_id and vibration_id and persistent_id
        await hass.services.async_call('text', 'set_value', {'entity_id': channel_id, 'value': 'Intercom'}, blocking=True, context=Context(user_id=user.id))
        await hass.services.async_call('text', 'set_value', {'entity_id': vibration_id, 'value': '0, 500'}, blocking=True, context=Context(user_id=user.id))
        await hass.services.async_call('switch', 'turn_on', {'entity_id': persistent_id}, blocking=True, context=Context(user_id=user.id))
        assert entry.options['notification_channel'] == 'Intercom'
        bridge = hass.data['kiosk_phone_intercom']['entries'][entry.entry_id]['bridge']
        notifications = []
        started, release = asyncio.Event(), asyncio.Event()
        delay_notification = True
        async def fake_notify(service):
            notifications.append(service.data)
            if delay_notification and service.data.get('message') != 'clear_notification':
                started.set()
                await release.wait()
        hass.services.async_register('notify', 'mobile_app_test', fake_notify)
        # Notifications use HA's system language, even without a frontend session.
        delay_notification = False
        translated_call = SimpleNamespace(action='translated', name='Cuisine', state='ringing')
        bridge.call = translated_call
        hass.config.language = 'fr'
        await bridge.notify(translated_call)
        assert notifications[-1]['title'] == 'Appel interphone', notifications[-1]
        assert notifications[-1]['message'] == 'Cuisine vous appelle'
        assert [action['title'] for action in notifications[-1]['data']['actions']] == ['Ouvrir', 'Refuser']
        broadcast = SimpleNamespace(action='broadcast', name='Cuisine', kind='broadcast')
        bridge.call = broadcast
        await bridge.notify(broadcast)
        assert len(notifications) == 1, 'a live broadcast should not send a duplicate notification'
        bridge.call = None
        # Everyday switches (DND, live announcements) are written without a
        # user context below, as an automation would; config entities above
        # need the admin context.
        live_id = setting_id('switch', 'play_announcements_live')
        assert live_id and hass.states.get(live_id).state == 'on'
        await hass.services.async_call('switch', 'turn_off', {'entity_id': live_id}, blocking=True)
        saved = SavedAnnouncement('saved', 'kiosk123', 'Cuisine', b'', audible=False)
        with patch('custom_components.kiosk_phone_intercom.transcribe_pcm', return_value=''):
            await bridge.on_announcement(saved)
        assert notifications[-1]['title'] == 'Annonce interphone'
        assert notifications[-1]['message'] == 'Cuisine a diffusé une annonce'
        assert [action['title'] for action in notifications[-1]['data']['actions']] == ['Ouvrir']
        await hass.services.async_call('switch', 'turn_on', {'entity_id': live_id}, blocking=True)
        bridge.call = translated_call
        hass.config.language = 'de'
        await bridge.notify(translated_call)
        assert notifications[-1]['title'] == 'Intercom call'
        assert notifications[-1]['message'] == 'Cuisine is calling'
        assert [action['title'] for action in notifications[-1]['data']['actions']] == ['Open', 'Decline']
        hass.config.language = 'en'
        notifications.clear()
        # Answering while translation loads must not send a stale incoming-call alert.
        loading_translation, resume_translation = asyncio.Event(), asyncio.Event()

        async def slow_translation(_):
            loading_translation.set()
            await resume_translation.wait()
            return {}

        with patch('custom_components.kiosk_phone_intercom._notification_translations', side_effect=slow_translation):
            send_task = asyncio.create_task(bridge.notify(translated_call))
            async with asyncio.timeout(5):
                await loading_translation.wait()
                translated_call.state = 'connecting'
                resume_translation.set()
                await send_task
        assert not notifications, 'answered call must not receive a new ringing alert'
        delay_notification = True
        # A call ending during delivery must clear only after the send completes.
        race_call = SimpleNamespace(action='race', name='Test kiosk', state='ringing')
        bridge.call = race_call
        send_task = asyncio.create_task(bridge.notify(race_call))
        await started.wait()
        bridge.call = None
        clear_task = asyncio.create_task(bridge.call_ended(race_call))
        await asyncio.sleep(0)
        assert len(notifications) == 1
        release.set()
        await asyncio.gather(send_task, clear_task)
        assert notifications[1]['message'] == 'clear_notification'
        assert notifications[1]['data']['tag'] == notifications[0]['data']['tag']
        notifications.clear()
        delay_notification = False
        verifier = TokenVerifier(KEY)
        signals = []
        async def on_signal(request):
            bearer = request.headers.get('Authorization', '')
            if not bearer.startswith('Bearer ') or not verifier.verify(bearer[7:], request.match_info['call'], bridge.virtual_id):
                raise web.HTTPForbidden()
            signals.append(await request.json()); return web.json_response({'ok':True})
        mock_data = {'port':0, 'invite':None, 'socket':None}
        mock_frames = asyncio.Queue()
        async def on_identity(request):
            return web.json_response({'id':'kiosk123','name':'Kitchen','enabled':True,'key':fingerprint(KEY),
                'dnd':False,'video':True,'endpoint':{'port':mock_data['port'],'tls':False}})
        async def on_invite(request):
            body = await request.json()
            bearer = request.headers.get('Authorization', '')
            if not bearer.startswith('Bearer ') or not verifier.verify(bearer[7:], body['call'], bridge.virtual_id):
                raise web.HTTPForbidden()
            mock_data['invite'] = body
            return web.json_response({'status':'listening' if body['kind'] == 'broadcast' else 'auto','video':False})
        async def on_audio(request):
            if not verifier.verify(request.query.get('token',''), request.match_info['call'], bridge.virtual_id):
                raise web.HTTPForbidden()
            ws=web.WebSocketResponse(); await ws.prepare(request); mock_data['socket']=ws
            async for msg in ws:
                if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY): await mock_frames.put(msg.data)
            return ws
        pushes = asyncio.Queue()
        async def on_push(request):
            pushes.put_nowait(await request.json())
            return web.json_response({})
        mock = web.Application()
        mock.router.add_get('/api/intercom/identity',on_identity)
        mock.router.add_post('/api/intercom/call',on_invite)
        mock.router.add_post('/api/intercom/call/{call}',on_signal)
        mock.router.add_get('/api/intercom/audio/{call}',on_audio)
        mock.router.add_post('/push', on_push)
        runner=web.AppRunner(mock); await runner.setup(); site=web.TCPSite(runner,'127.0.0.1',0); await site.start()
        kiosk_port=site._server.sockets[0].getsockname()[1]
        mock_data['port']=kiosk_port
        packet=announcement('kiosk123','Kitchen','127.0.0.1',kiosk_port)
        goodbye=announcement('kiosk123','Kitchen','127.0.0.1',kiosk_port,0)
        kiosk_advertiser=Announcer('127.0.0.1',packet,goodbye)
        await kiosk_advertiser.start()
        try:
            async with ClientSession() as session:
                # The virtual LAN endpoint redirects to an HA-authenticated panel;
                # its response contains neither the key nor management data.
                async with session.get(f'http://127.0.0.1:{bridge_port}/#intercom', allow_redirects=False) as landing:
                    assert landing.status == 302
                    assert landing.headers['Location'] == f'http://127.0.0.1:{ha_port}/kiosk-phone-intercom-manage?entry_id={entry.entry_id}#virtual-kiosk'
                    assert KEY not in await landing.text()
                async with session.get(f'http://127.0.0.1:{ha_port}/kiosk-phone-intercom-manage') as page:
                    assert page.status == 200
                async with session.get(f'http://127.0.0.1:{ha_port}/kiosk_phone_intercom/management.js') as script:
                    assert script.status == 200 and 'kiosk-phone-management' in await script.text()
                for asset in ('management.css', 'icon.png'):
                    async with session.get(f'http://127.0.0.1:{ha_port}/kiosk_phone_intercom/{asset}') as response:
                        assert response.status == 200 and len(await response.read()) > 100
                for _ in range(100):
                    peer=bridge.discovery.peers.get('kiosk123')
                    if peer and peer.status=='ready': break
                    await asyncio.sleep(.05)
                assert bridge.discovery.peers['kiosk123'].status=='ready'
                async with session.ws_connect(f'http://127.0.0.1:{ha_port}/api/websocket') as management:
                    assert (await management.receive_json())['type']=='auth_required'
                    await management.send_json({'type':'auth','access_token':access})
                    assert (await management.receive_json())['type']=='auth_ok'
                    await management.send_json({'id':1,'type':'kiosk_phone_intercom/management'})
                    result=await next_matching(management,lambda x:x.get('id')==1)
                    assert result['success'], result
                    assert result['result']['name'] == 'Test Phone'
                    assert result['result']['kiosks'][0]['origin'] == f'http://127.0.0.1:{kiosk_port}'
                other=await hass.auth.async_create_user('Other user', group_ids=[GROUP_ID_USER])
                other_refresh=await hass.auth.async_create_refresh_token(other,client_id='http://localhost/')
                other_token=hass.auth.async_create_access_token(other_refresh)
                async with session.ws_connect(f'http://127.0.0.1:{ha_port}/api/websocket') as denied:
                    await denied.receive_json(); await denied.send_json({'type':'auth','access_token':other_token})
                    assert (await denied.receive_json())['type']=='auth_ok'
                    await denied.send_json({'id':1,'type':'kiosk_phone_intercom/management'})
                    result=await next_matching(denied,lambda x:x.get('id')==1)
                    assert not result['success'] and result['error']['code']=='unauthorized'

                    for msg_id, service, service_data in (
                        (2, 'select_option', {'option': 'none'}),
                        (3, 'select_first', {}),
                    ):
                        await denied.send_json({'id':msg_id, 'type':'call_service', 'domain':'select',
                            'service':service, 'target':{'entity_id':select_id}, 'service_data':service_data})
                        result = await next_matching(denied, lambda x:x.get('id') == msg_id)
                        assert not result['success'] and result['error']['message'] == 'Unauthorized', result
                        assert hass.states.get(select_id).state == stt_entity
                    await denied.send_json({'id':4,'type':'kiosk_phone_intercom/subscribe'})
                    result=await next_matching(denied,lambda x:x.get('id')==4)
                    assert not result['success'] and result['error']['code']=='unauthorized'
                async with session.ws_connect(f'http://127.0.0.1:{ha_port}/api/websocket') as phone:
                    assert (await phone.receive_json())['type']=='auth_required'
                    await phone.send_json({'type':'auth','access_token':access})
                    assert (await phone.receive_json())['type']=='auth_ok'
                    await phone.send_json({'id':1,'type':'kiosk_phone_intercom/subscribe'})
                    assert (await next_matching(phone,lambda x:x.get('id')==1 and x.get('type')=='result'))['success']
                    idle = await next_matching(phone,lambda x:x.get('event',{}).get('state')=='idle')
                    assert idle['event']['kiosks'] == [
                        {'id':'kiosk123', 'name':'Kitchen', 'status':'ready', 'video':True, 'announce':True},
                    ]
                    t=lambda: issue(KEY, 'call1', 'kiosk123', secrets.token_urlsafe(9))
                    res=await session.post(f'http://127.0.0.1:{bridge_port}/api/intercom/call',
                        json={'call':'call1','kind':'call','from':{'id':'kiosk123','name':'Kitchen','port':kiosk_port}},
                        headers={'Authorization':'Bearer '+t()})
                    assert (await res.json())['status']=='ringing'
                    await next_matching(phone,lambda x:x.get('event',{}).get('state')=='ringing')
                    await phone.send_json({'id':2,'type':'kiosk_phone_intercom/action','action':'answer'})
                    assert (await next_matching(phone,lambda x:x.get('id')==2 and x.get('type')=='result'))['success']
                    assert signals[-1]['action']=='answer'
                    async with session.ws_connect(f'http://127.0.0.1:{bridge_port}/api/intercom/audio/call1',params={'token':t()}) as kiosk:
                        await kiosk.receive_json()
                        await next_matching(phone,lambda x:x.get('event',{}).get('state')=='in_call')
                        await hass.services.async_call('switch', 'turn_on', {'entity_id': dnd_id}, blocking=True)
                        async with session.get(f'http://127.0.0.1:{bridge_port}/api/intercom/identity') as identity:
                            assert (await identity.json())['dnd'] is True
                        pcm=b'\x00\x01\x02\x03'
                        await kiosk.send_bytes(pcm)
                        msg=await next_matching(phone,lambda x:x.get('event',{}).get('type')=='audio')
                        assert base64.b64decode(msg['event']['pcm'])==pcm
                        await phone.send_json({'id':3,'type':'kiosk_phone_intercom/talk','on':True})
                        assert (await kiosk.receive_json()) == {'type':'talk','on':True}
                        assert (await next_matching(phone,lambda x:x.get('id')==3 and x.get('type')=='result'))['success']
                        await phone.send_json({'id':4,'type':'kiosk_phone_intercom/audio','pcm':base64.b64encode(pcm).decode()})
                        result = await next_matching(phone,lambda x:x.get('id')==4 and x.get('type')=='result')
                        assert result['success'], result
                        assert (await asyncio.wait_for(kiosk.receive(), 5)).data==pcm
                        await phone.send_json({'id':5,'type':'kiosk_phone_intercom/action','action':'hangup'})
                        assert (await next_matching(phone,lambda x:x.get('id')==5 and x.get('type')=='result'))['success']
                    assert signals[-1]['action']=='hangup'
                    assert notifications and notifications[0]['data']['actions'][0]['action']=='URI'
                    assert notifications[0]['data']['actions'][0]['uri'] == entry.data['dashboard_path']
                    assert notifications[0]['data']['channel'] == 'Intercom'
                    assert notifications[0]['data']['vibrationPattern'] == '0, 500'
                    assert notifications[0]['data']['persistent'] and notifications[0]['data']['sticky']
                    for _ in range(100):
                        if len(notifications) > 1: break
                        await asyncio.sleep(.01)
                    assert notifications[1] == {'message': 'clear_notification', 'data': {'tag': notifications[0]['data']['tag']}}
                    # Discover the kiosk from a real mDNS packet and place a call
                    # through the same authenticated HA WebSocket as the card.
                    for _ in range(100):
                        peer=bridge.discovery.peers.get('kiosk123')
                        if peer and peer.status=='ready': break
                        await asyncio.sleep(.05)
                    assert bridge.discovery.peers['kiosk123'].status=='ready'
                    await phone.send_json({'id':6,'type':'kiosk_phone_intercom/call','kiosk_id':'kiosk123'})
                    mode_event = await next_matching(phone, lambda x: x.get('event', {}).get('invite_status') == 'auto')
                    assert mode_event['event']['state'] == 'calling'
                    result=await next_matching(phone,lambda x:x.get('id')==6 and x.get('type')=='result')
                    assert result['success'], result
                    call_id=mock_data['invite']['call']
                    signed=issue(KEY,call_id,'kiosk123',secrets.token_urlsafe(9))
                    reply=await session.post(f'http://127.0.0.1:{bridge_port}/api/intercom/call/{call_id}',
                                              json={'action':'answer'},headers={'Authorization':'Bearer '+signed})
                    assert reply.status == 200
                    assert '"on": false' in await asyncio.wait_for(mock_frames.get(),5)
                    await next_matching(phone,lambda x:x.get('event',{}).get('state')=='in_call')
                    await mock_data['socket'].send_bytes(pcm)
                    received=await next_matching(phone,lambda x:x.get('event',{}).get('type')=='audio')
                    assert base64.b64decode(received['event']['pcm']) == pcm
                    await phone.send_json({'id':7,'type':'kiosk_phone_intercom/talk','on':True,'segment':101})
                    assert '"on": true' in await asyncio.wait_for(mock_frames.get(),5)
                    assert (await next_matching(phone,lambda x:x.get('id')==7 and x.get('type')=='result'))['success']
                    packets = [b'\x01\x00', b'\x02\x00', b'\x03\x00']
                    for ident, chunk in zip((8,9,10), packets):
                        await phone.send_json({'id':ident,'type':'kiosk_phone_intercom/audio',
                                               'pcm':base64.b64encode(chunk).decode(),'segment':101})
                    assert [await asyncio.wait_for(mock_frames.get(),5) for _ in packets] == packets
                    pending = {8,9,10}
                    while pending:
                        msg = await next_matching(phone, lambda x: x.get('id') in pending and x.get('type')=='result')
                        assert msg['success'], msg
                        pending.remove(msg['id'])
                    await phone.send_json({'id':11,'type':'kiosk_phone_intercom/action','action':'hangup','call_id':call_id})
                    assert (await next_matching(phone,lambda x:x.get('id')==11 and x.get('type')=='result'))['success']
                    await check_outgoing_broadcast(session, f'http://127.0.0.1:{ha_port}/api/websocket',
                                                   access, other_token, entry, mock_data, mock_frames, notifications)


                    # Verify the saved broadcast and its later transcript reach the dashboard
                    # over real WebSockets; only the speech recognizer is simulated here.
                    hass.states.async_set(next_entity, 'idle')
                    await hass.async_block_till_done()
                    assert hass.states.get(select_id).attributes['options'] == ['none', stt_entity, next_entity]
                    original_bridge = hass.data['kiosk_phone_intercom']['entries'][entry.entry_id]['bridge']

                    async def select_provider(option):
                        await hass.services.async_call('select', 'select_option',
                            {'entity_id': select_id, 'option': option}, blocking=True, context=Context(user_id=user.id))
                        await hass.async_block_till_done()
                        assert hass.states.get(select_id).state == option
                        assert hass.data['kiosk_phone_intercom']['entries'][entry.entry_id]['bridge'] is original_bridge

                    await select_provider(next_entity)
                    await hass.services.async_call('switch', 'turn_off', {'entity_id': dnd_id}, blocking=True)
                    await check_video_access(session, f'http://127.0.0.1:{ha_port}/api/websocket',
                                             f'http://127.0.0.1:{bridge_port}/api/intercom',
                                             kiosk_port, access, other_token, entry)
                    audible = setting_id('switch', 'play_announcements_live')
                    await hass.services.async_call('switch', 'turn_off', {'entity_id': audible}, blocking=True)
                    await next_matching(phone, lambda msg: msg.get('event', {}).get('audible_announcements') is False)
                    notifications.clear()
                    broadcast_pcm = b'\x01\x00\xff\x7f'
                    received_audio = []
                    finish_recognition = asyncio.Event()
                    async def recognize(metadata, stream):
                        audio = b''.join([chunk async for chunk in stream])
                        with wave.open(BytesIO(audio), 'rb') as recording:
                            received_audio.append(recording.readframes(recording.getnframes()))
                        await finish_recognition.wait()
                        return SpeechResult('Dinner is ready', SpeechResultState.SUCCESS)

                    async def send_broadcast(call_id):
                        def broadcast_token():
                            return issue(KEY, call_id, 'kiosk123', secrets.token_urlsafe(9))
                        async with session.post(f'http://127.0.0.1:{bridge_port}/api/intercom/call',
                            json={'call':call_id,'kind':'broadcast','from':{'id':'kiosk123','name':'Kitchen','port':kiosk_port}},
                            headers={'Authorization':'Bearer '+broadcast_token()}) as invite:
                            assert (await invite.json())['status'] == 'listening'
                        async with session.ws_connect(f'http://127.0.0.1:{bridge_port}/api/intercom/audio/{call_id}',
                                                      params={'token':broadcast_token()}) as kiosk:
                            assert await asyncio.wait_for(kiosk.receive_json(), 5) == {'type':'talk','on':False}
                            await kiosk.send_bytes(broadcast_pcm)
                            await kiosk.send_json({'type':'end'})
                            await asyncio.wait_for(kiosk.receive(), 5)

                    engine = SimpleNamespace(supported_languages=['en'], async_process_audio_stream=recognize)
                    hass.config.language = 'fr'
                    with patch('custom_components.kiosk_phone_intercom.transcript.async_get_speech_to_text_engine', return_value=engine) as lookup:
                        try:
                            await send_broadcast('broadcast1')
                            saved = await next_matching(phone, lambda x: bool(x.get('event', {}).get('announcements')))
                            recording = saved['event']['announcements'][0]
                            assert recording['text'] == ''
                            await phone.send_json({'id':12, 'type':'kiosk_phone_intercom/announcement', 'announcement_id':recording['id']})
                            result = await next_matching(phone, lambda x:x.get('id')==12 and x.get('type')=='result')
                            assert result['success'] and base64.b64decode(result['result']['pcm']) == broadcast_pcm
                        finally:
                            finish_recognition.set()
                        update = await next_matching(phone, lambda x: any(item['text'] for item in x.get('event', {}).get('announcements', [])))
                        assert update['event']['announcements'][0] == {**recording, 'text':'Dinner is ready'}
                        lookup.assert_called_once_with(hass, next_entity)
                        assert received_audio == [broadcast_pcm]
                    async with asyncio.timeout(5):
                        while not notifications:
                            await asyncio.sleep(.01)
                    assert [notice['title'] for notice in notifications] == ['Annonce de Kitchen']
                    assert [notice['message'] for notice in notifications] == ['Transcription : Dinner is ready']
                    assert [action['title'] for action in notifications[0]['data']['actions']] == ['Ouvrir']
                    hass.config.language = 'en'

                    stall = asyncio.Event()
                    async def unavailable(*_):
                        await stall.wait()

                    notifications.clear()
                    with patch('custom_components.kiosk_phone_intercom.transcribe_pcm', side_effect=unavailable) as slow:
                        with patch('custom_components.kiosk_phone_intercom.TRANSCRIPTION_TIMEOUT', .05):
                            await send_broadcast('slow-provider')
                            async with asyncio.timeout(5):
                                while not notifications:
                                    await asyncio.sleep(.01)
                        slow.assert_awaited_once()
                    assert [notice['message'] for notice in notifications] == ['Kitchen made an announcement']

                    await select_provider('none')
                    assert entry.data['stt_entity'] == ''
                    notifications.clear()
                    with patch('custom_components.kiosk_phone_intercom.transcribe_pcm', side_effect=AssertionError) as unused:
                        await send_broadcast('no-provider')
                        async with asyncio.timeout(5):
                            while not notifications:
                                await asyncio.sleep(.01)
                        unused.assert_not_called()
                    assert [notice['message'] for notice in notifications] == ['Kitchen made an announcement']
                    hass.states.async_remove(next_entity)
                    await hass.async_block_till_done()
                    assert hass.states.get(select_id).attributes['options'] == ['none', stt_entity]
                    await phone.send_json({'id':13, 'type':'kiosk_phone_intercom/announcement', 'announcement_id':recording['id']})
                    result = await next_matching(phone, lambda x:x.get('id')==13 and x.get('type')=='result')
                    assert result['success'] and base64.b64decode(result['result']['pcm']) == broadcast_pcm
                    delete = {'type':'kiosk_phone_intercom/delete_announcement', 'entry_id':entry.entry_id,
                              'announcement_id':recording['id']}
                    async with session.ws_connect(f'http://127.0.0.1:{ha_port}/api/websocket') as denied:
                        await denied.receive_json()
                        await denied.send_json({'type':'auth','access_token':other_token})
                        assert (await denied.receive_json())['type']=='auth_ok'
                        await denied.send_json({'id':1, **delete})
                        result = await next_matching(denied, lambda x:x.get('id') == 1)
                        assert not result['success'] and result['error']['code'] == 'unauthorized', result

                    async with session.ws_connect(f'http://127.0.0.1:{ha_port}/api/websocket') as other_card:
                        await other_card.receive_json()
                        await other_card.send_json({'type':'auth','access_token':access})
                        assert (await other_card.receive_json())['type']=='auth_ok'
                        await other_card.send_json({'id':1, 'type':'kiosk_phone_intercom/subscribe',
                                                    'entry_id':entry.entry_id})
                        before = (await next_matching(other_card, lambda x:x.get('type') == 'event'))['event']
                        remaining = [item for item in before['announcements'] if item['id'] != recording['id']]
                        assert len(remaining) == 2 and len(before['announcements']) == 3
                        await phone.send_json({'id':14, **delete})
                        result = await next_matching(phone, lambda x:x.get('id') == 14)
                        assert result['success'], result
                        after = (await next_matching(other_card, lambda x:x.get('type') == 'event'))['event']
                        assert after['announcements'] == remaining

                    async def saved_command(msg_id, payload):
                        await phone.send_json({'id':msg_id, **payload})
                        return await next_matching(phone, lambda x:x.get('id') == msg_id)

                    assert bridge.set_transcript(recording['id'], 'Late transcript') is None
                    result = await saved_command(15, {**delete, 'type':'kiosk_phone_intercom/announcement'})
                    assert not result['success'] and result['error']['code'] == 'not_found', result
                    result = await saved_command(16, delete)
                    assert not result['success'] and result['error']['code'] == 'not_found', result
                    result = await saved_command(17, {**delete, 'type':'kiosk_phone_intercom/announcement',
                                                      'announcement_id':remaining[0]['id']})
                    assert result['success'] and base64.b64decode(result['result']['pcm']) == broadcast_pcm
                    await select_provider(stt_entity)

                    # Delete while text-only recognition is waiting, not after its push.
                    notifications.clear()
                    finish_recognition.clear()
                    recognition_started = asyncio.get_running_loop().create_future()

                    async def recognize_pending_recording(metadata, stream):
                        recognition_started.set_result(asyncio.current_task())
                        return await recognize(metadata, stream)

                    engine.async_process_audio_stream = recognize_pending_recording
                    with patch('custom_components.kiosk_phone_intercom.transcript.async_get_speech_to_text_engine', return_value=engine):
                        try:
                            await send_broadcast('delete-during-recognition')
                            delivery = await asyncio.wait_for(recognition_started, 5)
                            saved = await next_matching(phone, lambda x:
                                len(x.get('event', {}).get('announcements', [])) == len(remaining) + 1)
                            *previous, pending_recording = saved['event']['announcements']
                            assert previous == remaining
                            assert pending_recording['text'] == '' and not notifications
                            await phone.send_json({'id':18, **delete, 'announcement_id':pending_recording['id']})
                            await next_matching(phone, lambda x: x.get('event', {}).get('announcements') == remaining)
                            result = await next_matching(phone, lambda x: x.get('id') == 18)
                            assert result['success'], result
                        finally:
                            finish_recognition.set()
                        # Wait for the whole delivery task, including any blocking notify call.
                        await asyncio.wait_for(delivery, 5)
                    assert bridge.snapshot()['announcements'] == remaining
                    assert not notifications, 'Deleted announcement sent a late Companion push'
                    print('PASS: deleting a text-only announcement during recognition suppresses its push and keeps it removed')
                    await hass.services.async_call('switch', 'turn_on', {'entity_id': dnd_id}, blocking=True)
            # Migrate both old switch settings without opting a phone into audio sharing.
            for previously_enabled in (True, False):
                assert await hass.config_entries.async_unload(entry.entry_id)
                legacy_toggle = registry.async_get_or_create('switch', 'kiosk_phone_intercom',
                    f'{entry.entry_id}_transcribe_announcements', config_entry=entry)
                hass.config_entries.async_update_entry(entry, minor_version=1,
                    data={**entry.data, 'stt_entity':stt_entity},
                    options={**entry.options, 'transcribe_announcements':previously_enabled})
                assert await hass.config_entries.async_setup(entry.entry_id)
                assert not registry.async_get(legacy_toggle.entity_id)
                assert entry.minor_version == 2 and 'transcribe_announcements' not in entry.options
                expected_provider = stt_entity if previously_enabled else 'none'
                assert hass.states.get(select_id).state == expected_provider
            await hass.services.async_call('select', 'select_option',
                {'entity_id': select_id, 'option': stt_entity}, blocking=True, context=Context(user_id=user.id))
            # Simulate a 0.2 upgrade with a previously generated, edited dashboard.
            saved_data = dict(entry.data)
            assert await hass.config_entries.async_unload(entry.entry_id)
            hass.config_entries.async_update_entry(entry, title='Kiosk Phone Intercom')
            assert await hass.config_entries.async_setup(entry.entry_id)
            assert entry.title == 'Kiosk Satellite HomeAssistant Intercom'
            assert dict(entry.data) == saved_data
            assert hass.states.get(channel_id).state == 'Intercom'
            assert hass.states.get(vibration_id).state == '0, 500'
            assert hass.states.get(persistent_id).state == 'on'
            assert hass.states.get(dnd_id).state == 'on'
            assert hass.states.get(select_id).state == stt_entity
            assert (await dashboard.async_load(False))['views'][0]['title'] == 'User edited'
            # Change and clear the provider through the same Home Assistant form.
            hass.states.async_set(next_entity, 'idle')
            async with ClientSession(headers={'Authorization': 'Bearer '+access}) as admin:
                form = await open_reconfigure(admin, entry)
                stt_field = next(field for field in form['data_schema'] if field['name'] == 'stt_entity')
                assert stt_field.get('description', {}).get('suggested_value') == stt_entity, stt_field
                await submit_reconfigure(admin, form, {'network':'other-network', 'stt_entity':next_entity})
                assert entry.data['stt_entity'] == next_entity
                form = await open_reconfigure(admin, entry)
                # The UI omits the optional field when the entity picker is cleared.
                await submit_reconfigure(admin, form, {'network':'other-network'})
            assert entry.data['stt_entity'] == ''
            assert hass.states.get(select_id).state == 'none'
            assert entry.data['network'] == 'other-network' and entry.data['key'] == KEY
            assert entry.state.value == 'loaded'
            # Simulate updating a 0.1.x entry in place. Existing peer fields are
            # tolerated; credentials are retained and a new dashboard is created.
            legacy = dict(entry.data)
            legacy.pop('managed_dashboard')
            legacy.pop('network')
            legacy.update({'local_ip':'192.168.1.99', 'peer_ip':'192.168.1.12', 'peer_id':'old-kiosk', 'dashboard_path':'/lovelace/old'})
            assert await hass.config_entries.async_unload(entry.entry_id)
            hass.config_entries.async_update_entry(entry, data=legacy, title='My intercom')
            assert await hass.config_entries.async_setup(entry.entry_id)
            assert entry.title == 'My intercom'
            assert entry.data['key'] == KEY and entry.data['user_id'] == user.id
            assert hass.data['kiosk_phone_intercom']['entries'][entry.entry_id]['bridge'].local_ip == '127.0.0.1'
            assert entry.data['managed_dashboard'] == 'kiosk-phone-intercom-3'
            shared_dashboard = hass.data[LOVELACE_DATA].dashboards[entry.data['managed_dashboard']]
            assert (await existing.async_load(False))['views'][0]['title'] == 'Existing view'
            assert (await dashboard.async_load(False))['views'][0]['title'] == 'User edited'
            # Add a second phone with the same HA user and verify real WS routing.
            second_info = {**info, 'port': free_port(), 'display_name': 'Second Phone'}
            async with ClientSession(headers={'Authorization': 'Bearer '+access}) as admin:
                second_flow = await start_intercom_flow(admin, flow_url)
                async with admin.post(f'http://127.0.0.1:{ha_port}/api/config/config_entries/flow/{second_flow["flow_id"]}',
                                      json=second_info) as response:
                    result = await response.json()
                    assert result['type'] == 'create_entry', result
            await hass.async_block_till_done()
            second = next(e for e in hass.config_entries.async_entries('kiosk_phone_intercom') if e.entry_id != entry.entry_id)
            assert second.state.value == 'loaded'
            active = hass.data['kiosk_phone_intercom']['entries']
            assert active[entry.entry_id]['discovery'].coordinator is active[second.entry_id]['discovery'].coordinator
            assert second.data['managed_dashboard'] == entry.data['managed_dashboard']
            second_config = await shared_dashboard.async_load(False)
            second_view = next(view for view in second_config['views'] if any(card.get('entry_id') == second.entry_id for card in view.get('cards', [])))
            assert second_view['visible'] == [{'user': user.id}]
            assert second.data['dashboard_path'] == f'/{second.data["managed_dashboard"]}/{second_view["path"]}'
            assert (await dashboard.async_load(False))['views'][0]['title'] == 'User edited'
            await check_go2rtc_door(hass, f'http://127.0.0.1:{ha_port}', access, second)
            async with ClientSession() as session:
                async with session.ws_connect(f'http://127.0.0.1:{ha_port}/api/websocket') as ws:
                    await ws.receive_json(); await ws.send_json({'type':'auth','access_token':access})
                    assert (await ws.receive_json())['type'] == 'auth_ok'
                    await ws.send_json({'id':1, 'type':'kiosk_phone_intercom/subscribe', 'entry_id':second.entry_id})
                    assert (await next_matching(ws, lambda x:x.get('id') == 1 and x.get('type') == 'result'))['success']
                    await ws.send_json({'id':2, 'type':'kiosk_phone_intercom/management', 'entry_id':second.entry_id})
                    result = await next_matching(ws, lambda x:x.get('id') == 2 and x.get('type') == 'result')
                    assert result['success'] and result['result']['name'] == 'Second Phone', result
                    await ws.send_json({'id':3, 'type':'kiosk_phone_intercom/subscribe'})
                    result = await next_matching(ws, lambda x:x.get('id') == 3 and x.get('type') == 'result')
                    assert not result['success'] and result['error']['code'] == 'entry_required', result
                    path = second.data['managed_dashboard']
                    await ws.send_json({'id':4, 'type':'lovelace/config', 'url_path':path})
                    config = (await next_matching(ws, lambda x:x.get('id') == 4))['result']
                    assert config['kiosk_phone_intercom_owner'] == second.data['dashboard_owner']
                    await ws.send_json({'id':5, 'type':'lovelace/config/save', 'url_path':path, 'config':config})
                    assert (await next_matching(ws, lambda x:x.get('id') == 5))['success']
            assert await hass.config_entries.async_unload(second.entry_id)
            assert entry.entry_id in hass.data['kiosk_phone_intercom']['entries']
            assert len((await shared_dashboard.async_load(False))['views']) == 2
            await hass.config_entries.async_remove(second.entry_id)
            assert [v['title'] for v in (await shared_dashboard.async_load(False))['views']] == ['Test Phone']
            await hass.config_entries.async_remove(entry.entry_id)
            assert path not in hass.data[LOVELACE_DATA].dashboards
            assert (await existing.async_load(False))['views'][0]['title'] == 'Existing view'
            assert (await dashboard.async_load(False))['views'][0]['title'] == 'User edited'
            notification_flow_patch.stop()
            notification_send_patch.stop()
            await check_registered_companion_push(hass, f'http://127.0.0.1:{ha_port}', kiosk_port, access, user.id, pushes)
            print('PASS: setup, dashboard preservation and removal, upgrade, multiple phone routing, calls, audio, outgoing broadcasts, broadcast transcription and deletion, and registered Companion push')
        finally:
            if hass.config_entries.async_get_entry(entry.entry_id):
                await hass.config_entries.async_unload(entry.entry_id)
            await kiosk_advertiser.stop()
            await runner.cleanup()
            await hass.async_stop(force=True)
            notification_flow_patch.stop()
            notification_send_patch.stop()
            network_patch.stop()
            address_patch.stop()
            await test_zc.ha_async_close()

asyncio.run(main())
