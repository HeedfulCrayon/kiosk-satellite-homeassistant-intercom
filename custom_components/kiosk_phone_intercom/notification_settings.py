"""Shared settings for a phone's incoming-call notifications."""
from homeassistant.helpers.entity import DeviceInfo

from .const import DOMAIN

TEXT_SETTINGS = {
    'notification_channel': ('Notification channel', 'mdi:message-badge-outline'),
    'notification_vibration': ('Notification vibration pattern', 'mdi:vibrate'),
}
STICKY = 'notification_persistent'


def device_info(entry):
    return DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name=entry.title, manufacturer='Kiosk Phone Intercom')


def save_option(hass, entry, key, value):
    hass.config_entries.async_update_entry(entry, options={**entry.options, key: value})


def notification_data(entry, call, translations=None):
    """Build Companion app data using the latest settings for this phone."""
    translations = translations or {}
    path = entry.data.get('dashboard_path', '/lovelace/intercom')
    data = {
        'tag': f'kiosk-phone-intercom-{entry.entry_id}-{call.action}',
        'clickAction': path,
        'actions': [{'action': 'URI', 'title': translations.get('notification_open', 'Open'), 'uri': path},
                    {'action': call.action, 'title': translations.get('notification_decline', 'Decline'), 'authenticationRequired': True}],
    }
    for setting, key in (('notification_channel', 'channel'), ('notification_vibration', 'vibrationPattern')):
        if value := entry.options.get(setting, '').strip():
            data[key] = value
    if entry.options.get(STICKY, False):
        data.update(persistent=True, sticky=True)
    return data
