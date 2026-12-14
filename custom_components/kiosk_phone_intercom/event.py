"""Call lifecycle event entity for each phone."""
from homeassistant.components.event import EventEntity
from homeassistant.core import callback

from .call_state import EVENT_TYPES, CallStateEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([CallEventEntity(entry)])


class CallEventEntity(CallStateEntity, EventEntity):
    """Fires ringing/answered/declined/missed/ended and announcement events."""

    _key = 'call_event'
    _attr_icon = 'mdi:phone-log-outline'
    _attr_event_types = EVENT_TYPES

    @callback
    def _handle_snapshot(self, snapshot):
        for event_type, attrs in self.tracker.update(snapshot):
            self._trigger_event(event_type, attrs)
        self.async_write_ha_state()
