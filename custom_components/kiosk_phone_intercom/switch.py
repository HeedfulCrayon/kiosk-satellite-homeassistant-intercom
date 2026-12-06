"""Home Assistant switches for each phone."""
from homeassistant.components.switch import SwitchEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory

from .const import DO_NOT_DISTURB, DOMAIN
from .notification_settings import STICKY, device_info, save_option


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([DoNotDisturbSwitch(entry), PersistentNotificationSwitch(entry), IntercomEncryptionSwitch(entry)])


class _PhoneOptionSwitch(SwitchEntity):
    """Store a switch value in the phone's config entry options."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    option: str

    def __init__(self, entry):
        self.entry = entry
        self._attr_unique_id = f'{entry.entry_id}_{self.option}'
        self._attr_device_info = device_info(entry)

    @property
    def is_on(self):
        return self.entry.options.get(self.option, False)

    async def async_turn_on(self, **kwargs):
        save_option(self.hass, self.entry, self.option, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs):
        save_option(self.hass, self.entry, self.option, False)
        self.async_write_ha_state()


class DoNotDisturbSwitch(_PhoneOptionSwitch):
    """Silence new incoming calls to this phone."""

    option = DO_NOT_DISTURB
    _attr_translation_key = DO_NOT_DISTURB
    _attr_icon = 'mdi:bell-off-outline'


class PersistentNotificationSwitch(_PhoneOptionSwitch):
    option = STICKY
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = 'notification_persistent'
    _attr_icon = 'mdi:bell-ring-outline'


class IntercomEncryptionSwitch(SwitchEntity):
    """Reload the phone endpoint when its intercom encryption changes."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = 'intercom_tls'
    _attr_icon = 'mdi:lock-outline'

    def __init__(self, entry):
        self.entry = entry
        self._attr_unique_id = f'{entry.entry_id}_intercom_tls'
        self._attr_device_info = device_info(entry)

    @property
    def is_on(self):
        return self.entry.data.get('tls', False)

    async def _set_encryption(self, enabled):
        if self.is_on == enabled:
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, 'tls': enabled})
        if not await self.hass.config_entries.async_reload(self.entry.entry_id):
            raise HomeAssistantError('Could not reload the phone intercom after changing encryption',
                                     translation_domain=DOMAIN, translation_key='encryption_reload_failed')

    async def async_turn_on(self, **kwargs):
        await self._set_encryption(True)

    async def async_turn_off(self, **kwargs):
        await self._set_encryption(False)
