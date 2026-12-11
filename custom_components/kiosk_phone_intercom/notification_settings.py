"""Shared settings for a phone's incoming-call notifications."""
from hashlib import blake2s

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


def notification_text(call, translations=None):
    """Title and message for a call or a live Announce to all."""
    translations = translations or {}
    if getattr(call, 'kind', 'call') == 'broadcast':
        return (translations.get('announcement_title', 'Intercom announcement'),
                translations.get('announcement_live_message', '{caller} is announcing').format(caller=call.name))
    return (translations.get('notification_title', 'Intercom call'),
            translations.get('notification_message', '{caller} is calling').format(caller=call.name))


def saved_announcement_notification(entry, name, announcement_id, text='', translations=None):
    """Notification for a saved announcement, optionally with its transcript."""
    translations = translations or {}
    if text:
        # Companion App interprets some exact message bodies as commands.
        title = translations.get('announcement_transcript_title', 'Announcement from {caller}').format(caller=name)
        message = translations.get('announcement_transcript_message', 'Transcript: {transcript}').format(transcript=text)
    else:
        title = translations.get('announcement_title', 'Intercom announcement')
        message = translations.get('announcement_saved_message', '{caller} made an announcement').format(caller=name)
    return title, message, _dashboard_notification_data(entry, announcement_id, translations)


def notification_data(entry, call, translations=None):
    """Build Companion app data using the latest settings for this phone."""
    translations = translations or {}
    action_title = (translations.get('announcement_dismiss', 'Dismiss') if getattr(call, 'kind', 'call') == 'broadcast'
                    else translations.get('notification_decline', 'Decline'))
    data = _dashboard_notification_data(entry, call.action, translations)
    data['actions'].append({'action': call.action, 'title': action_title, 'authenticationRequired': True})
    return data


def _dashboard_notification_data(entry, identifier, translations):
    path = entry.data.get('dashboard_path', '/lovelace/intercom')
    # The iOS relay uses tag as the APNs collapse ID, limited to 64 bytes.
    digest = blake2s(f'{entry.entry_id}:{identifier}'.encode(), digest_size=16).hexdigest()
    data = {
        'tag': f'kiosk-phone-intercom-{digest}',
        'url': path,  # iOS
        'clickAction': path,  # Android
        'actions': [{'action': 'URI', 'title': translations.get('notification_open', 'Open'), 'uri': path}],
    }
    for setting, key in (('notification_channel', 'channel'), ('notification_vibration', 'vibrationPattern')):
        if value := entry.options.get(setting, '').strip():
            data[key] = value
    if entry.options.get(STICKY, False):
        data.update(persistent=True, sticky=True)
    return data
