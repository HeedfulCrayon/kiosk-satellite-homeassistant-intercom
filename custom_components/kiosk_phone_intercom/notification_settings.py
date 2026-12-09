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


def notification_text(call):
    """Title and message for a call or a live Announce to all."""
    if getattr(call, 'kind', 'call') == 'broadcast':
        return 'Intercom announcement', f'{call.name} is announcing'
    return 'Intercom call', f'{call.name} is calling'


def saved_announcement_notification(entry, name, announcement_id, text=''):
    """Notification for an announcement the phone kept instead of playing live."""
    path = entry.data.get('dashboard_path', '/lovelace/intercom')
    if text:
        # Companion App interprets some exact message bodies as commands.
        title, message = f'Announcement from {name}', f'Transcript: {text}'
    else:
        title, message = 'Intercom announcement', f'{name} made an announcement'
    data = {
        'tag': f'kiosk-phone-intercom-{entry.entry_id}-{announcement_id}',
        'clickAction': path,
        'actions': [{'action': 'URI', 'title': 'Open', 'uri': path}],
    }
    for setting, key in (('notification_channel', 'channel'), ('notification_vibration', 'vibrationPattern')):
        if value := entry.options.get(setting, '').strip():
            data[key] = value
    if entry.options.get(STICKY, False):
        data.update(persistent=True, sticky=True)
    return title, message, data


def notification_data(entry, call):
    """Build Companion app data using the latest settings for this phone."""
    path = entry.data.get('dashboard_path', '/lovelace/intercom')
    action_title = 'Dismiss' if getattr(call, 'kind', 'call') == 'broadcast' else 'Decline'
    data = {
        'tag': f'kiosk-phone-intercom-{entry.entry_id}-{call.action}',
        'clickAction': path,
        'actions': [{'action': 'URI', 'title': 'Open', 'uri': path},
                    {'action': call.action, 'title': action_title, 'authenticationRequired': True}],
    }
    for setting, key in (('notification_channel', 'channel'), ('notification_vibration', 'vibrationPattern')):
        if value := entry.options.get(setting, '').strip():
            data[key] = value
    if entry.options.get(STICKY, False):
        data.update(persistent=True, sticky=True)
    return data
