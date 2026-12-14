"""Call-state sensor for each phone."""
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity

from .call_state import CALL_STATES, CallStateEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([CallStateSensor(entry)])


class CallStateSensor(CallStateEntity, SensorEntity):
    """idle/ringing/calling/connecting/in_call/listening/ending."""

    _key = 'call_state'
    _attr_icon = 'mdi:phone-outline'
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = CALL_STATES

    @property
    def native_value(self):
        return self.tracker.state

    @property
    def extra_state_attributes(self):
        return self.tracker.attributes()
