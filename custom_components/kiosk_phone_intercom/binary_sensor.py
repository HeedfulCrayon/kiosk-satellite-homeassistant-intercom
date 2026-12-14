"""Binary sensors so automations can react to ringing / in-call directly."""
from homeassistant.components.binary_sensor import BinarySensorEntity

from .call_state import CallStateEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([RingingBinarySensor(entry), InCallBinarySensor(entry)])


class RingingBinarySensor(CallStateEntity, BinarySensorEntity):
    """On while an incoming call is ringing (flash lights on ring)."""

    _key = 'ringing'
    _attr_icon = 'mdi:bell-ring-outline'

    @property
    def is_on(self):
        return self.tracker.state == 'ringing'

    @property
    def extra_state_attributes(self):
        attrs = self.tracker.attributes()
        return {'caller': attrs['caller'], 'caller_id': attrs['caller_id']}


class InCallBinarySensor(CallStateEntity, BinarySensorEntity):
    """On while a call is connected (pause media during a call)."""

    _key = 'in_call'
    _attr_icon = 'mdi:phone-in-talk-outline'

    @property
    def is_on(self):
        return self.tracker.state == 'in_call'

    @property
    def extra_state_attributes(self):
        attrs = self.tracker.attributes()
        return {'caller': attrs['caller'], 'caller_id': attrs['caller_id'],
                'direction': attrs['direction']}
