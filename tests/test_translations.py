"""Translation files work with Home Assistant's backend loader."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from homeassistant import loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

from custom_components.kiosk_phone_intercom import _notification_translations
from custom_components.kiosk_phone_intercom.const import DOMAIN
from custom_components.kiosk_phone_intercom.notification_settings import (
    notification_data, notification_text, saved_announcement_notification)
from custom_components.kiosk_phone_intercom.switch import PlayAnnouncementsLiveSwitch, TranscribeAnnouncementsSwitch

ROOT = Path(__file__).resolve().parents[1] / 'custom_components' / 'kiosk_phone_intercom'


@pytest.fixture
async def hass(tmp_path):
    components = tmp_path / 'custom_components'
    components.mkdir()
    (components / 'kiosk_phone_intercom').symlink_to(ROOT, target_is_directory=True)
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    try:
        yield hass
    finally:
        await hass.async_stop()


async def test_notification_translations_use_system_language_and_english_fallback(hass):
    entry = SimpleNamespace(entry_id='phone', data={}, options={})
    call = SimpleNamespace(action='call', name='Cuisine')
    hass.config.language = 'fr'
    french = await _notification_translations(hass)
    assert notification_text(call, french) == ('Appel interphone', 'Cuisine vous appelle')
    assert [item['title'] for item in notification_data(entry, call, french)['actions']] == ['Ouvrir', 'Refuser']
    hass.config.language = 'de'
    fallback = await _notification_translations(hass)
    assert notification_text(call, fallback) == ('Intercom call', 'Cuisine is calling')
    assert [item['title'] for item in notification_data(entry, call, fallback)['actions']] == ['Open', 'Decline']


@pytest.mark.parametrize(('language', 'title', 'live', 'saved', 'transcribed', 'open_label', 'dismiss'), [
    ('fr', 'Annonce interphone', 'Cuisine diffuse une annonce', 'Cuisine a diffusé une annonce',
     'Annonce de Cuisine', 'Ouvrir', 'Quitter'),
    ('de', 'Intercom announcement', 'Cuisine is announcing', 'Cuisine made an announcement',
     'Announcement from Cuisine', 'Open', 'Dismiss'),
])
async def test_announcement_notification_translations(hass, language, title, live, saved, transcribed, open_label, dismiss):
    hass.config.language = language
    strings = await _notification_translations(hass)
    entry = SimpleNamespace(entry_id='phone', data={}, options={})
    call = SimpleNamespace(action='broadcast', kind='broadcast', name='Cuisine')
    assert notification_text(call, strings) == (title, live)
    assert [item['title'] for item in notification_data(entry, call, strings)['actions']] == [open_label, dismiss]
    sent_title, message, data = saved_announcement_notification(entry, call.name, 'saved', translations=strings)
    assert (sent_title, message) == (title, saved)
    assert [item['title'] for item in data['actions']] == [open_label]
    sent_title, message, _ = saved_announcement_notification(entry, call.name, 'saved', 'Dinner is ready', strings)
    assert (sent_title, message) == (transcribed, 'Dinner is ready')


async def test_announcement_switch_names_use_entity_translations(hass):
    entry = SimpleNamespace(entry_id='phone', title='Phone', data={}, options={})
    french = await async_get_translations(hass, 'fr', 'entity', {DOMAIN})
    for switch, name in ((PlayAnnouncementsLiveSwitch(entry), 'Écouter les annonces en direct'),
                         (TranscribeAnnouncementsSwitch(entry), 'Transcrire les annonces')):
        assert french[f'component.{DOMAIN}.entity.switch.{switch.translation_key}.name'] == name


def test_translation_files_match_keys_and_placeholders():
    english = json.loads((ROOT / 'translations/en.json').read_text())
    french = json.loads((ROOT / 'translations/fr.json').read_text())
    assert english == json.loads((ROOT / 'strings.json').read_text())

    def check(source, target):
        assert source.keys() == target.keys()
        for key, value in source.items():
            if isinstance(value, dict):
                check(value, target[key])
            else:
                from string import Formatter
                fields = lambda text: {name for _, name, _, _ in Formatter().parse(text) if name}
                assert fields(value) == fields(target[key])
    check(english, french)
