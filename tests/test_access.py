from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock
import pytest
from custom_components.kiosk_phone_intercom import ws_subscribe, ws_action, ws_audio, ws_talk, ws_call, ws_delete_announcement
from custom_components.kiosk_phone_intercom.bridge import Bridge as PhoneBridge, SavedAnnouncement

class Connection:
    def __init__(self, user):
        self.user = SimpleNamespace(id=user); self.subscriptions = {}; self.events = []; self.results = []; self.errors = []
    def send_result(self, id, result=None): self.results.append((id, result))
    def send_event(self, id, event): self.events.append((id, event))
    def send_error(self, id, code, message): self.errors.append((id, code, message))

class Bridge:
    def __init__(self):
        self.call = None; self.answer = AsyncMock(); self.end = AsyncMock(); self.send_pcm = AsyncMock(); self.set_talk = AsyncMock(); self.place_call = AsyncMock()
    def snapshot(self): return {'state':'idle', 'caller':'', 'call_id':''}

@pytest.fixture
def env():
    bridge = Bridge()
    active = {'entry':SimpleNamespace(data={'user_id':'allowed'}), 'bridge':bridge, 'subscribers':{}}
    hass = SimpleNamespace(data={'kiosk_phone_intercom':{'entries':{'first':active}}})
    return hass, bridge, active

async def test_unauthorized_cannot_subscribe_or_control(env):
    hass, bridge, active = env
    conn = Connection('other')
    ws_subscribe(hass, conn, {'id':1})
    await ws_action.__wrapped__(hass, conn, {'id':2,'action':'answer'})
    await ws_audio.__wrapped__(hass, conn, {'id':3,'pcm':'AAA='})
    await ws_talk.__wrapped__(hass, conn, {'id':4,'on':True})
    await ws_call.__wrapped__(hass, conn, {'id':5,'kiosk_id':'kitchen'})
    assert [e[1] for e in conn.errors] == ['unauthorized'] * 5
    assert not active['subscribers']; bridge.answer.assert_not_awaited(); bridge.send_pcm.assert_not_awaited()

async def test_authorized_user_must_subscribe_and_can_answer(env):
    hass, bridge, active = env
    conn = Connection('allowed')
    await ws_action.__wrapped__(hass, conn, {'id':1,'action':'answer'})
    assert conn.errors[-1][1] == 'not_subscribed'
    ws_subscribe(hass, conn, {'id':2})
    assert conn.events[-1][1]['state'] == 'idle'
    await ws_action.__wrapped__(hass, conn, {'id':3,'action':'answer'})
    bridge.answer.assert_awaited_once_with(conn, call_id=None)
    await ws_audio.__wrapped__(hass, conn, {'id':4,'pcm':'AAA='})
    bridge.send_pcm.assert_awaited_once_with(conn, 'AAA=', 0, call_id=None)
    await ws_talk.__wrapped__(hass, conn, {'id':5,'on':True})
    bridge.set_talk.assert_awaited_once_with(conn, True, 0, call_id=None)
    await ws_call.__wrapped__(hass, conn, {'id':6,'kiosk_id':'kitchen'})
    bridge.place_call.assert_awaited_once_with(conn, 'kitchen', still_subscribed=ANY)
    conn.subscriptions[2]()
    assert not active['subscribers']


async def test_multiple_phones_route_independently_and_enforce_authorization(env):
    hass, first_bridge, first = env
    second_bridge = Bridge()
    second = {'entry': SimpleNamespace(data={'user_id': 'allowed', 'managed_dashboard': 'phone-two'}),
              'bridge': second_bridge, 'subscribers': {}}
    first['entry'].data['managed_dashboard'] = 'phone-one'
    hass.data['kiosk_phone_intercom']['entries']['second'] = second
    conn = Connection('allowed')
    ws_subscribe(hass, conn, {'id': 1, 'entry_id': 'first'})
    ws_subscribe(hass, conn, {'id': 2, 'entry_id': 'second'})
    await ws_action.__wrapped__(hass, conn, {'id': 3, 'entry_id': 'second', 'action': 'answer', 'call_id': 'incoming'})
    second_bridge.answer.assert_awaited_once_with(conn, call_id='incoming')
    await ws_action.__wrapped__(hass, conn, {'id': 8, 'entry_id': 'second', 'action': 'decline', 'call_id': 'incoming'})
    second_bridge.end.assert_awaited_once_with(owner=conn, call_id='incoming', outcome='declined')
    first_bridge.answer.assert_not_awaited()
    conn.subscriptions[1]()
    assert conn not in first['subscribers'] and conn in second['subscribers']
    ws_subscribe(hass, conn, {'id': 4})
    assert conn.errors[-1][1] == 'entry_required'
    ws_subscribe(hass, conn, {'id': 5, 'dashboard_path': '/phone-one/call'})
    assert conn in first['subscribers']
    other = Connection('other')
    ws_subscribe(hass, other, {'id': 6, 'entry_id': 'second'})
    assert other.errors[-1][1] == 'unauthorized'
    ws_subscribe(hass, conn, {'id': 7, 'entry_id': 'missing'})
    assert conn.errors[-1][1] == 'not_ready'


async def test_unloading_one_entry_keeps_the_other(env):
    from custom_components.kiosk_phone_intercom import async_unload_entry
    hass, _, first = env
    hass.config_entries = SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True))
    for key in ('announcer', 'discovery', 'bridge'):
        first[key] = SimpleNamespace(stop=AsyncMock())
    first['remove_listener'] = lambda: None
    second = {'entry': SimpleNamespace(data={'user_id': 'allowed'})}
    hass.data['kiosk_phone_intercom']['entries']['second'] = second
    await async_unload_entry(hass, SimpleNamespace(entry_id='first', data={}))
    assert hass.data['kiosk_phone_intercom']['entries'] == {'second': second}
    first['bridge'].stop.assert_awaited_once()


def test_shared_dashboard_legacy_card_routes_by_view_and_enforces_user(env):
    hass, _, first = env
    first['entry'].data.update({'managed_dashboard': 'shared', 'dashboard_path': '/shared/alice'})
    second = {'entry': SimpleNamespace(data={'user_id': 'other', 'managed_dashboard': 'shared',
                                              'dashboard_path': '/shared/bob'}),
              'bridge': Bridge(), 'subscribers': {}}
    hass.data['kiosk_phone_intercom']['entries']['second'] = second
    first_user = Connection('allowed')
    ws_subscribe(hass, first_user, {'id': 1, 'dashboard_path': '/shared/alice'})
    assert first_user in first['subscribers']
    ws_subscribe(hass, first_user, {'id': 2, 'dashboard_path': '/shared/bob'})
    assert first_user.errors[-1][1] == 'unauthorized'


def test_delete_announcement_routes_to_legacy_dashboard_view_with_same_owner():
    def phone(view, recordings):
        bridge = PhoneBridge('key', '127.0.0.1', 8124, view, view, lambda *_: None, None)
        bridge.saved_announcements.extend(recordings)
        return {'entry': SimpleNamespace(data={'user_id': 'owner', 'managed_dashboard': 'shared',
                                               'dashboard_path': f'/shared/{view}'}), 'bridge': bridge}

    first = phone('first', [SavedAnnouncement('first-recording', 'kitchen', 'Kitchen', b'\x01\x00')])
    second = phone('second', [SavedAnnouncement('second-recording', 'kitchen', 'Kitchen', b'\x02\x00')])
    hass = SimpleNamespace(data={'kiosk_phone_intercom': {'entries': {'first': first, 'second': second}}})
    owner = Connection('owner')
    ws_delete_announcement(hass, owner, {'id': 1, 'dashboard_path': '/shared/second',
                                          'announcement_id': 'first-recording'})
    assert owner.errors[0][1] == 'not_found'
    assert first['bridge'].announcement_pcm('first-recording') == b'\x01\x00'
    assert second['bridge'].announcement_pcm('second-recording') == b'\x02\x00'

    ws_delete_announcement(hass, owner, {'id': 2, 'dashboard_path': '/shared/second',
                                          'announcement_id': 'second-recording'})
    assert owner.results == [(2, None)]
    assert second['bridge'].announcement_pcm('second-recording') is None
    assert first['bridge'].announcement_pcm('first-recording') == b'\x01\x00'


async def test_unload_stops_everything_even_when_announcer_fails(env):
    from custom_components.kiosk_phone_intercom import async_unload_entry
    hass, _, first = env
    hass.config_entries = SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True))
    first['announcer'] = SimpleNamespace(stop=AsyncMock(side_effect=RuntimeError('boom')))
    first['discovery'] = SimpleNamespace(stop=AsyncMock())
    first['bridge'] = SimpleNamespace(stop=AsyncMock())
    first['remove_listener'] = lambda: None
    with pytest.raises(RuntimeError, match='boom'):
        await async_unload_entry(hass, SimpleNamespace(entry_id='first', data={}))
    first['discovery'].stop.assert_awaited_once()
    first['bridge'].stop.assert_awaited_once()
    assert hass.data['kiosk_phone_intercom']['entries'] == {}
