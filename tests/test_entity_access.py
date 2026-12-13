"""Config entities are admin-only; everyday phone controls allow the owner."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import Unauthorized

from custom_components.kiosk_phone_intercom.switch import (
    DoNotDisturbSwitch, IntercomEncryptionSwitch, PersistentNotificationSwitch)
from custom_components.kiosk_phone_intercom.text import NotificationText

USERS = {
    'admin': SimpleNamespace(is_active=True, is_admin=True),
    'owner': SimpleNamespace(is_active=True, is_admin=False),
    'other': SimpleNamespace(is_active=True, is_admin=False),
    'inactive-admin': SimpleNamespace(is_active=False, is_admin=True),
}


def entity_for(cls, user_id, *args):
    entry = SimpleNamespace(entry_id='phone-one', title='Phone',
                            data={'user_id': 'owner'}, options={})
    entity = cls(entry, *args)
    entity.hass = SimpleNamespace(
        auth=SimpleNamespace(async_get_user=AsyncMock(side_effect=lambda uid: USERS.get(uid))),
        config_entries=SimpleNamespace(
            async_update_entry=Mock(side_effect=lambda e, **kw: (
                e.options.update(kw.get('options', {})), setattr(e, 'data', kw.get('data', e.data)))),
            async_reload=AsyncMock(return_value=True)),
        data={})
    entity._context = SimpleNamespace(user_id=user_id) if user_id else None
    entity.entity_id = 'switch.test'
    entity.async_write_ha_state = Mock()
    return entity, entry


@pytest.mark.parametrize('user_id', ['owner', 'other', 'inactive-admin', None])
async def test_encryption_switch_is_admin_only(user_id):
    entity, entry = entity_for(IntercomEncryptionSwitch, user_id)
    with pytest.raises(Unauthorized):
        await entity.async_turn_on()
    assert 'tls' not in entry.data


async def test_admin_can_change_encryption():
    entity, entry = entity_for(IntercomEncryptionSwitch, 'admin')
    await entity.async_turn_on()
    assert entry.data['tls'] is True


@pytest.mark.parametrize('user_id', ['owner', 'other', None])
async def test_persistent_notification_switch_is_admin_only(user_id):
    entity, entry = entity_for(PersistentNotificationSwitch, user_id)
    with pytest.raises(Unauthorized):
        await entity.async_turn_on()
    assert entry.options == {}


async def test_owner_can_toggle_do_not_disturb_but_others_cannot():
    entity, entry = entity_for(DoNotDisturbSwitch, 'owner')
    await entity.async_turn_on()
    assert entry.options['do_not_disturb'] is True
    entity, entry = entity_for(DoNotDisturbSwitch, 'other')
    with pytest.raises(Unauthorized):
        await entity.async_turn_on()
    assert entry.options == {}


@pytest.mark.parametrize('user_id', ['owner', 'other', None])
async def test_notification_text_is_admin_only(user_id):
    entity, entry = entity_for(NotificationText, user_id, 'notification_channel', 'Channel', 'mdi:bell')
    with pytest.raises(Unauthorized):
        await entity.async_set_value('alerts')
    assert entry.options == {}


async def test_admin_can_change_notification_text():
    entity, entry = entity_for(NotificationText, 'admin', 'notification_channel', 'Channel', 'mdi:bell')
    await entity.async_set_value('alerts')
    assert entry.options['notification_channel'] == 'alerts'
