"""Translation files work with Home Assistant's backend loader."""
import json
from pathlib import Path
from types import SimpleNamespace

from homeassistant import loader
from homeassistant.core import HomeAssistant

from custom_components.kiosk_phone_intercom import _notification_translations
from custom_components.kiosk_phone_intercom.notification_settings import notification_data

ROOT = Path(__file__).resolve().parents[1] / 'custom_components' / 'kiosk_phone_intercom'


async def test_notification_translations_use_system_language_and_english_fallback(tmp_path):
    components = tmp_path / 'custom_components'
    components.mkdir()
    (components / 'kiosk_phone_intercom').symlink_to(ROOT, target_is_directory=True)
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    entry = SimpleNamespace(entry_id='phone', data={}, options={})
    call = SimpleNamespace(action='call', name='Cuisine')
    try:
        hass.config.language = 'fr'
        french = await _notification_translations(hass)
        assert french['notification_title'] == 'Appel interphone'
        assert french['notification_message'].format(caller=call.name) == 'Cuisine vous appelle'
        assert [item['title'] for item in notification_data(entry, call, french)['actions']] == ['Ouvrir', 'Refuser']
        hass.config.language = 'de'
        fallback = await _notification_translations(hass)
        assert fallback['notification_title'] == 'Intercom call'
        assert fallback['notification_message'].format(caller=call.name) == 'Cuisine is calling'
        assert [item['title'] for item in notification_data(entry, call, fallback)['actions']] == ['Open', 'Decline']
    finally:
        await hass.async_stop()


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
