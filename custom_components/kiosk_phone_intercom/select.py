"""Select a speech-to-text provider for each phone."""
from homeassistant.components.select import SelectEntity
from homeassistant.core import callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.event import async_track_state_added_domain, async_track_state_removed_domain

from .const import STT_ENTITY
from .notification_settings import device_info

NO_PROVIDER = 'None'


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([SpeechToTextSelect(entry)])


class SpeechToTextSelect(SelectEntity):
    """Change the provider without reloading the phone."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = STT_ENTITY
    _attr_icon = 'mdi:microphone-message'

    def __init__(self, entry):
        self.entry = entry
        self._attr_unique_id = f'{entry.entry_id}_{STT_ENTITY}'
        self._attr_device_info = device_info(entry)

    @property
    def current_option(self):
        return self.entry.data.get(STT_ENTITY) or NO_PROVIDER

    @property
    def options(self):
        providers = set(self.hass.states.async_entity_ids('stt'))
        if provider := self.entry.data.get(STT_ENTITY):
            # Keep the configured choice visible if its integration is offline.
            providers.add(provider)
        return [NO_PROVIDER, *sorted(providers)]

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_track_state_added_domain(self.hass, 'stt', self._providers_changed))
        self.async_on_remove(async_track_state_removed_domain(self.hass, 'stt', self._providers_changed))

    @callback
    def _providers_changed(self, _event):
        self.async_write_ha_state()

    async def async_select_option(self, option):
        # A provider can receive private audio. EntityCategory.CONFIG is only
        # a UI grouping, so keep changes restricted to authenticated admins.
        user_id = self._context.user_id if self._context else None
        user = await self.hass.auth.async_get_user(user_id) if user_id else None
        if not user or not user.is_active or not user.is_admin:
            raise Unauthorized(user_id=user_id, entity_id=self.entity_id)
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, STT_ENTITY: '' if option == NO_PROVIDER else option})
        self.async_write_ha_state()
