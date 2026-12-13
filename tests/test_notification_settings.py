"""Per-phone settings for incoming calls."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.kiosk_phone_intercom.notification_settings import (
    notification_data, notification_text, saved_announcement_notification)
from custom_components.kiosk_phone_intercom.text import NotificationText
from custom_components.kiosk_phone_intercom.switch import (
    DoNotDisturbSwitch, PersistentNotificationSwitch, PlayAnnouncementsLiveSwitch)


def entry(identifier):
    return SimpleNamespace(entry_id=identifier, title=identifier, data={'dashboard_path': '/phone/view'}, options={})


def attach(entity):
    def update(config_entry, *, options):
        config_entry.options = options
    entity.hass = SimpleNamespace(
        data={}, config_entries=SimpleNamespace(async_update_entry=update),
        auth=SimpleNamespace(async_get_user=AsyncMock(
            return_value=SimpleNamespace(is_active=True, is_admin=True))))
    entity._context = SimpleNamespace(user_id='admin')
    entity.entity_id = 'switch.test'
    entity.async_write_ha_state = Mock()


async def test_settings_are_independent_and_used_for_future_notifications():
    first, second = entry('first'), entry('second')
    channel = NotificationText(first, 'notification_channel', 'Channel', 'mdi:bell')
    vibration = NotificationText(first, 'notification_vibration', 'Vibration', 'mdi:vibrate')
    persistent = PersistentNotificationSwitch(first)
    for entity in (channel, vibration, persistent):
        attach(entity)
    await channel.async_set_value(' Intercom ')
    await vibration.async_set_value('0, 500, 200, 500')
    await persistent.async_turn_on()
    call = SimpleNamespace(action='unique-action', name='Kitchen')
    data = notification_data(first, call)
    assert data['clickAction'] == '/phone/view'
    assert data['channel'] == 'Intercom'
    assert data['vibrationPattern'] == '0, 500, 200, 500'
    assert data['persistent'] is True and data['sticky'] is True
    assert data['actions'][1]['action'] == 'unique-action'
    assert data['actions'][1]['title'] == 'Decline'
    assert notification_text(call) == ('Intercom call', 'Kitchen is calling')
    assert not {'channel', 'vibrationPattern', 'sticky', 'persistent'} & notification_data(second, call).keys()
    assert notification_data(second, call)['tag'] != data['tag']
    assert notification_data(first, SimpleNamespace(action='another'))['tag'] != data['tag']
    await channel.async_set_value('')
    await persistent.async_turn_off()
    assert 'channel' not in notification_data(first, call)
    assert 'persistent' not in notification_data(first, call)


def test_incoming_call_push_fits_apns_collapse_id_limit():
    phone = entry('01JABCDEF0123456789ABCDEFG')
    call = SimpleNamespace(action='KPI_DECLINE_' + 'a' * 32, name='Kitchen')
    tag = notification_data(phone, call)['tag']
    assert len(tag.encode('utf-8')) <= 64
    # Regenerating the tag to clear the call must give the same identifier.
    assert notification_data(phone, call)['tag'] == tag


def test_incoming_call_push_opens_the_dashboard_on_ios():
    call = SimpleNamespace(action='KPI_DECLINE_' + 'a' * 32, name='Kitchen')
    data = notification_data(entry('phone'), call)
    assert data['url'] == '/phone/view'
    assert data['actions'][1] == {
        'action': call.action, 'title': 'Decline', 'authenticationRequired': True,
    }


def test_saved_announcement_notification_uses_text_when_whisper_has_some():
    phone = entry('phone')
    title, message, data = saved_announcement_notification(phone, 'Kitchen', 'ann-1')
    assert (title, message) == ('Intercom announcement', 'Kitchen made an announcement')
    assert data['actions'] == [{'action': 'URI', 'title': 'Open', 'uri': '/phone/view'}]
    assert data['url'] == data['clickAction'] == '/phone/view'
    title, message, _ = saved_announcement_notification(phone, 'Kitchen', 'ann-1', 'Dinner is ready')
    assert (title, message) == ('Announcement from Kitchen', 'Transcript: Dinner is ready')
    _, message, _ = saved_announcement_notification(phone, 'Kitchen', 'ann-1', 'request_location_update')
    assert message == 'Transcript: request_location_update'


async def test_live_announcements_default_on_and_can_be_turned_off():
    phone = entry('phone')
    switch = PlayAnnouncementsLiveSwitch(phone)
    attach(switch)
    assert switch.is_on is True
    await switch.async_turn_off()
    assert switch.is_on is False
    await switch.async_turn_on()
    assert phone.options['play_announcements_live'] is True


def test_announcement_notification_is_not_described_as_a_call():
    call = SimpleNamespace(action='unique-action', kind='broadcast', name='Kitchen')
    assert notification_text(call) == ('Intercom announcement', 'Kitchen is announcing')
    data = notification_data(entry('phone'), call)
    assert data['actions'][1]['title'] == 'Dismiss'
    assert data['actions'][1]['action'] == 'unique-action'


async def test_invalid_vibration_does_not_replace_saved_value():
    phone = entry('phone')
    vibration = NotificationText(phone, 'notification_vibration', 'Vibration', 'mdi:vibrate')
    attach(vibration)
    await vibration.async_set_value('0, 500')
    with pytest.raises(HomeAssistantError):
        await vibration.async_set_value('0, -500')
    assert vibration.native_value == '0, 500'


async def test_do_not_disturb_is_persisted_per_phone():
    first, second = entry('first'), entry('second')
    first.options = {'notification_channel': 'Intercom'}
    switch = DoNotDisturbSwitch(first)
    attach(switch)
    assert switch.is_on is False
    await switch.async_turn_on()
    assert first.options == {'notification_channel': 'Intercom', 'do_not_disturb': True}
    assert DoNotDisturbSwitch(first).is_on is True
    assert DoNotDisturbSwitch(second).is_on is False
    await switch.async_turn_off()
    assert switch.is_on is False
