"""Authenticated ownership handoff across dashboard refresh."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import custom_components.kiosk_phone_intercom as integration


class Connection:
    def __init__(self, user_id):
        self.user = SimpleNamespace(id=user_id, is_admin=False)
        self.subscriptions = {}
        self.events = []
        self.errors = []
    def send_event(self, message_id, event):
        self.events.append((message_id, event))
    def send_result(self, message_id):
        pass
    def send_error(self, message_id, code, message):
        self.errors.append((code, message))


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(integration, 'OWNER_GRACE_SECONDS', .05)
    call = SimpleNamespace(owner=None, video_data=None, call_id='c1')
    bridge = SimpleNamespace(call=call, snapshot=lambda: {'state': 'in_call', 'call_id': 'c1'},
                             end=AsyncMock(), _publish_state=Mock())
    active = {'bridge': bridge, 'subscribers': {}, 'entry': SimpleNamespace(data={'user_id': 'user1'}),
              'owner_grace': None}
    hass = SimpleNamespace(data={'kiosk_phone_intercom': {'entries': {'phone': active}}},
                           async_create_task=asyncio.create_task)
    return hass, active, bridge, call


def subscribe(hass, connection, message_id=1):
    integration.ws_subscribe(hass, connection, {'id': message_id, 'entry_id': 'phone'})


async def test_dashboard_refresh_reclaims_call(env):
    hass, active, bridge, call = env
    first, second = Connection('user1'), Connection('user1')
    subscribe(hass, first)
    call.owner = first
    first.subscriptions[1]()  # Refresh: old connection unsubscribes.
    subscribe(hass, second, 2)  # Same user, new connection reclaims.
    assert call.owner is second
    await asyncio.sleep(.1)  # Past grace: call must survive.
    bridge.end.assert_not_awaited()
    assert second.events[-1][1]['owner'] is True


async def test_second_live_connection_cannot_steal(env):
    hass, active, bridge, call = env
    first, second = Connection('user1'), Connection('user1')
    subscribe(hass, first)
    call.owner = first
    subscribe(hass, second, 2)
    assert call.owner is first


async def test_different_user_cannot_reclaim(env):
    hass, active, bridge, call = env
    first, stranger = Connection('user1'), Connection('user2')
    subscribe(hass, first)
    call.owner = first
    first.subscriptions[1]()
    subscribe(hass, stranger, 2)
    assert stranger.errors and stranger.errors[0][0] == 'unauthorized'
    assert call.owner is first
    await asyncio.sleep(.1)
    bridge.end.assert_awaited_once()  # Nobody valid returned: grace ends call.


async def test_owner_never_returns_call_ends_after_grace(env):
    hass, active, bridge, call = env
    first = Connection('user1')
    subscribe(hass, first)
    call.owner = first
    first.subscriptions[1]()
    await asyncio.sleep(.02)
    bridge.end.assert_not_awaited()  # Still inside grace.
    await asyncio.sleep(.08)
    bridge.end.assert_awaited_once()
