"""Per-phone settings for incoming calls."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.kiosk_phone_intercom.notification_settings import notification_data
from custom_components.kiosk_phone_intercom.text import NotificationText
from custom_components.kiosk_phone_intercom.switch import DoNotDisturbSwitch, PersistentNotificationSwitch


def entry(identifier):
    return SimpleNamespace(entry_id=identifier, title=identifier, data={'dashboard_path': '/phone/view'}, options={})


def attach(entity):
    def update(config_entry, *, options):
        config_entry.options = options
    entity.hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=update))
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
    call = SimpleNamespace(action='unique-action')
    data = notification_data(first, call)
    assert data['channel'] == 'Intercom'
    assert data['vibrationPattern'] == '0, 500, 200, 500'
    assert data['persistent'] is True and data['sticky'] is True
    assert data['actions'][1]['action'] == 'unique-action'
    assert not {'channel', 'vibrationPattern', 'sticky', 'persistent'} & notification_data(second, call).keys()
    assert notification_data(second, call)['tag'] != data['tag']
    assert notification_data(first, SimpleNamespace(action='another'))['tag'] != data['tag']
    await channel.async_set_value('')
    await persistent.async_turn_off()
    assert 'channel' not in notification_data(first, call)
    assert 'persistent' not in notification_data(first, call)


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
