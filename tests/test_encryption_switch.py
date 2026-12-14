"""Encryption switch persists its setting and reloads the correct phone."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.kiosk_phone_intercom.switch import IntercomEncryptionSwitch


def setup_switch(data=None, reload_result=True):
    entry = SimpleNamespace(entry_id='phone-one', title='Phone', data=data or {}, options={})
    entity = IntercomEncryptionSwitch(entry)
    def update(config_entry, *, data):
        config_entry.data = data
    config_entries = SimpleNamespace(async_update_entry=Mock(side_effect=update),
                                     async_reload=AsyncMock(return_value=reload_result))
    entity.hass = SimpleNamespace(
        config_entries=config_entries,
        auth=SimpleNamespace(async_get_user=AsyncMock(return_value=SimpleNamespace(is_active=True, is_admin=True))))
    entity._context = SimpleNamespace(user_id='admin')
    entity.entity_id = 'switch.phone_intercom_tls'
    return entity, entry, config_entries


async def test_switch_persists_and_reloads_without_losing_other_settings():
    entity, entry, config_entries = setup_switch({'key': 'secret', 'network': 'lan'})
    assert entity.is_on is False
    await entity.async_turn_on()
    assert entity.is_on is True
    assert entry.data == {'key': 'secret', 'network': 'lan', 'tls': True}
    config_entries.async_reload.assert_awaited_once_with('phone-one')
    await entity.async_turn_on()
    assert config_entries.async_reload.await_count == 1
    await entity.async_turn_off()
    assert entity.is_on is False and entry.data['tls'] is False
    assert config_entries.async_reload.await_count == 2


async def test_failed_reload_is_reported():
    entity, _, _ = setup_switch(reload_result=False)
    with pytest.raises(HomeAssistantError, match='reload'):
        await entity.async_turn_on()
