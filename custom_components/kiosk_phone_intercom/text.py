"""Editable notification channel and vibration pattern for each phone."""
import re

from homeassistant.components.text import TextEntity, TextMode
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory

from .access import async_require_admin
from .const import DOMAIN
from .notification_settings import TEXT_SETTINGS, device_info, save_option


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(NotificationText(entry, key, name, icon) for key, (name, icon) in TEXT_SETTINGS.items())


class NotificationText(TextEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min = 0
    _attr_native_max = 255
    _attr_mode = TextMode.TEXT

    def __init__(self, entry, key, name, icon):
        self.entry = entry
        self.key = key
        self._attr_unique_id = f'{entry.entry_id}_{key}'
        self._attr_translation_key = key
        self._attr_icon = icon
        self._attr_device_info = device_info(entry)

    @property
    def native_value(self):
        return self.entry.options.get(self.key, '')

    async def async_set_value(self, value):
        await async_require_admin(self)
        value = value.strip()
        if self.key == 'notification_vibration' and value and not re.fullmatch(r'\d+(?:\s*,\s*\d+)*', value):
            raise HomeAssistantError('Enter comma-separated non-negative millisecond values',
                                     translation_domain=DOMAIN, translation_key='invalid_vibration')
        save_option(self.hass, self.entry, self.key, value)
        self.async_write_ha_state()
