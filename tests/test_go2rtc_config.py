"""Native Home Assistant setup and reconfigure for standalone intercoms."""
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from zeroconf import IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from custom_components.kiosk_phone_intercom.config_flow import ConfigFlow
from custom_components.kiosk_phone_intercom.discovery import SERVICE

NETWORKS = {'lan': {'address': '192.168.1.2', 'label': 'LAN'}}
STREAM_URL = 'rtsp://192.168.10.81:8554/doorbell_twoway'
DATA = {'display_name': 'Side Gate', 'go2rtc_url': STREAM_URL,
        'call_sensor': 'binary_sensor.bell', 'door_sensor': 'lock.gate',
        'ring_targets': ['hallway', 'phone-kim'], 'key': 'a-long-enough-shared-key', 'tls': False}


@pytest.fixture(autouse=True)
def isolated_browse():
    with patch('homeassistant.components.zeroconf.async_get_async_instance',
               AsyncMock(side_effect=HomeAssistantError('No mDNS in a form unit test'))):
        yield


def flow_for():
    flow = ConfigFlow()
    flow.hass = SimpleNamespace(data={}, config_entries=SimpleNamespace(async_entries=lambda _: []),
        states=SimpleNamespace(get=lambda entity_id: entity_id if entity_id in
                               {'binary_sensor.bell', 'binary_sensor.gate', 'lock.gate'} else None))
    flow.async_show_menu = Mock(side_effect=lambda **kw: kw)
    flow.async_show_form = Mock(side_effect=lambda **kw: kw)
    flow.async_create_entry = Mock(side_effect=lambda **kw: kw)
    return flow


async def test_add_integration_chooses_distinct_endpoint_types():
    menu = await flow_for().async_step_user()
    assert menu == {'step_id': 'user', 'menu_options': ['phone', 'go2rtc']}


async def test_go2rtc_endpoint_does_not_require_phone_account():
    flow = flow_for()
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', AsyncMock(return_value=NETWORKS)):
        setup = await flow.async_step_go2rtc()
        fields = {str(key) for key in setup['data_schema'].schema}
        assert fields == DATA.keys()
        entry = await flow.async_step_go2rtc(DATA)
    assert entry == {'title': 'Side Gate', 'data': {**DATA, 'kind': 'go2rtc', 'network': 'lan'}}


async def test_go2rtc_rejects_non_lan_url_wrong_sensor_and_empty_targets():
    flow = flow_for()
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', AsyncMock(return_value=NETWORKS)):
        result = await flow.async_step_go2rtc({**DATA, 'go2rtc_url': 'rtsp://8.8.8.8/stream',
                                                   'call_sensor': 'lock.gate',
                                                   'door_sensor': 'binary_sensor.missing', 'ring_targets': []})
    assert result['errors'] == {'go2rtc_url': 'invalid_go2rtc_url', 'call_sensor': 'invalid_call_sensor',
                                'door_sensor': 'invalid_door_sensor', 'ring_targets': 'invalid_ring_targets'}


async def test_go2rtc_saves_plain_url_and_reconfigures_optional_contact():
    flow = flow_for()
    entry = SimpleNamespace(data={**DATA, 'kind': 'go2rtc', 'network': 'lan'}, title='Side Gate')
    flow._get_reconfigure_entry = lambda: entry
    flow.async_update_reload_and_abort = Mock(return_value={'type': 'abort'})
    data = {**DATA, 'go2rtc_url': STREAM_URL + '?audio&backchannel=1'}
    data.pop('door_sensor')
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', AsyncMock(return_value=NETWORKS)):
        form = await flow.async_step_reconfigure()
        assert form['step_id'] == 'reconfigure_go2rtc'
        await flow.async_step_reconfigure_go2rtc(data)
    assert flow.async_update_reload_and_abort.call_args.kwargs['data_updates'] == {
        **DATA, 'kind': 'go2rtc', 'network': 'lan', 'door_sensor': ''}


async def test_go2rtc_lists_discovered_kiosks_and_registered_phones():
    flow = flow_for()
    flow.hass.data = {'kiosk_phone_intercom': {'entries': {'entry': {'discovery': SimpleNamespace(
        peers={'hallway': SimpleNamespace(kiosk_id='hallway', name='Hallway kiosk')})}}}}
    flow.hass.config_entries.async_entries = lambda _: [SimpleNamespace(
        title='Kim’s phone', entry_id='kim', data={})]
    with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', AsyncMock(return_value=NETWORKS)):
        setup = await flow.async_step_go2rtc()
    field, select = next((key, value) for key, value in setup['data_schema'].schema.items() if str(key) == 'ring_targets')
    assert field.default() == [], 'Starting a new entry must not preselect a recipient'
    assert select.config['options'] == [
        {'value': 'hallway', 'label': 'Hallway kiosk (hallway)'},
        {'value': 'phone-kim', 'label': 'Kim’s phone (phone-kim)'},
    ]


async def test_standalone_setup_discovers_a_kiosk_without_a_phone():
    flow = flow_for()
    client = AsyncZeroconf(interfaces=['127.0.0.1'], ip_version=IPVersion.V4Only)
    publisher = AsyncZeroconf(interfaces=['127.0.0.1'], ip_version=IPVersion.V4Only)
    info = AsyncServiceInfo(SERVICE, f'Kitchen.{SERVICE}', port=8080,
                            addresses=[socket.inet_aton('127.0.0.1')],
                            properties={'id': 'kitchen-id', 'name': 'Kitchen kiosk'})
    try:
        await publisher.async_register_service(info)
        with patch('custom_components.kiosk_phone_intercom.config_flow.async_available_networks', AsyncMock(return_value=NETWORKS)), \
                patch('homeassistant.components.zeroconf.async_get_async_instance', AsyncMock(return_value=client)):
            setup = await flow.async_step_go2rtc()
        targets = next(value for key, value in setup['data_schema'].schema.items() if str(key) == 'ring_targets')
        assert targets.config['options'] == [{'value': 'kitchen-id', 'label': 'Kitchen kiosk (kitchen-id)'}]
    finally:
        await publisher.async_close()
        await client.async_close()
