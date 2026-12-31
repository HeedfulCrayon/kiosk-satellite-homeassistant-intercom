"""Configuration and network selection flows."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import pytest

from custom_components.kiosk_phone_intercom.config_flow import ConfigFlow

NETWORKS = {
    'lan': {'address': '192.168.1.2', 'label': 'LAN — 192.168.1.2/24'},
    'iot': {'address': '10.0.1.2', 'label': 'IoT — 10.0.1.2/24'},
}
@pytest.fixture(autouse=True)
def notify_selection():
    with patch('custom_components.kiosk_phone_intercom.config_flow.mobile_notify_target', return_value=('entity-registry-id', 'mobile_app_phone')):
        yield


DATA = {'user_id': 'user', 'key': 'a-long-enough-shared-key', 'notify_entity': 'notify.phone',
        'port': 8768, 'display_name': 'Second'}


def flow_for(entries=()):
    flow = ConfigFlow()
    flow.hass = SimpleNamespace(auth=SimpleNamespace(async_get_users=AsyncMock(return_value=[
        SimpleNamespace(id='user', name='User', is_active=True, system_generated=False)
    ])))
    flow._async_current_entries = Mock(return_value=list(entries))
    flow.async_show_form = Mock(side_effect=lambda **kwargs: kwargs)
    flow.async_create_entry = Mock(side_effect=lambda **kwargs: kwargs)
    return flow


async def _target(hass, entity_id):
    return ('entity-registry-id', 'mobile_app_phone')


async def test_single_network_is_automatic_and_port_conflicts_are_rejected():
    flow = flow_for([SimpleNamespace(data={'local_ip': '192.168.1.2', 'port': 8767})])
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', new_callable=AsyncMock, return_value={'lan': NETWORKS['lan']}):
        form = await flow.async_step_phone()
        assert not {'network', 'tls'} & {str(key) for key in form['data_schema'].schema}
        assert form['data_schema']({key: value for key, value in DATA.items() if key != 'port'})['port'] == 8768
        conflict = await flow.async_step_phone({**DATA, 'port': 8767})
        assert conflict['errors']['port'] == 'port_in_use'
        created = await flow.async_step_phone(DATA)
        assert created['title'] == 'Second' and created['data']['network'] == 'lan'


async def test_multiple_networks_require_a_valid_selection():
    flow = flow_for()
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', new_callable=AsyncMock, return_value=NETWORKS):
        form = await flow.async_step_phone()
        assert 'network' in {str(key) for key in form['data_schema'].schema}
        assert (await flow.async_step_phone(DATA))['errors']['base'] == 'invalid_network'
        assert (await flow.async_step_phone({**DATA, 'network': 'missing'}))['errors']['base'] == 'invalid_network'
        result = await flow.async_step_phone({**DATA, 'network': 'iot'})
        assert result['data']['network'] == 'iot'


async def test_no_network_prevents_configuration():
    flow = flow_for()
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', new_callable=AsyncMock, return_value={}):
        assert (await flow.async_step_phone(DATA))['errors']['base'] == 'network_unavailable'


async def test_reconfigure_changes_network_without_losing_credentials():
    flow = flow_for()
    entry = SimpleNamespace(data={'network': 'lan', 'key': 'secret', 'tls': True})
    flow._get_reconfigure_entry = Mock(return_value=entry)
    flow.async_update_reload_and_abort = Mock(return_value={'type': 'abort'})
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', new_callable=AsyncMock, return_value=NETWORKS):
        form = await flow.async_step_reconfigure()
        assert form['step_id'] == 'reconfigure'
        assert 'tls' not in {str(key) for key in form['data_schema'].schema}
        assert (await flow.async_step_reconfigure({'network': 'stale'}))['errors']['base'] == 'invalid_network'
        await flow.async_step_reconfigure({'network': 'iot'})
        flow.async_update_reload_and_abort.assert_called_once_with(entry, data_updates={'network': 'iot'})


async def test_whisper_entity_is_optional_and_must_be_speech_to_text():
    flow = flow_for()
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', new_callable=AsyncMock, return_value={'lan': NETWORKS['lan']}):
        created = await flow.async_step_phone({**DATA, 'stt_entity': 'notify.phone'})
        assert created['errors']['stt_entity'] == 'invalid_stt'
        created = await flow.async_step_phone({**DATA, 'stt_entity': 'stt.whisper'})
        assert created['data']['stt_entity'] == 'stt.whisper'
        created = await flow.async_step_phone(DATA)
        assert 'stt_entity' not in created['data']


async def test_invalid_notify_entity_is_rejected():
    flow = flow_for()
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', new_callable=AsyncMock, return_value={'lan': NETWORKS['lan']}), \
         patch('custom_components.kiosk_phone_intercom.config_flow.mobile_notify_target', return_value=None):
        assert (await flow.async_step_phone(DATA))['errors']['notify_entity'] == 'invalid_notify'


async def test_short_shared_key_is_rejected_and_whitespace_is_stripped():
    flow = flow_for()
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', new_callable=AsyncMock, return_value={'lan': NETWORKS['lan']}):
        assert (await flow.async_step_phone({**DATA, 'key': 'short'}))['errors']['key'] == 'invalid_key'
        assert (await flow.async_step_phone({**DATA, 'key': '  too-short  '}))['errors']['key'] == 'invalid_key'
        created = await flow.async_step_phone({**DATA, 'key': '  a-long-enough-shared-key  '})
        assert created['data']['key'] == 'a-long-enough-shared-key'
