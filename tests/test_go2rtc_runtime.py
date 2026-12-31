"""A standalone doorbell config entry driven by Home Assistant state changes."""
import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
import pytest
from zeroconf import IPVersion
from zeroconf.asyncio import AsyncZeroconf

from custom_components.kiosk_phone_intercom import go2rtc_runtime
from custom_components.kiosk_phone_intercom.const import DOMAIN
from custom_components.kiosk_phone_intercom.discovery import Peer
from tests.test_go2rtc_call import GateMedia, KEY, phone, until


@pytest.mark.parametrize(('door_sensor', 'closed', 'opened', 'phase'), [
    ('binary_sensor.door', 'off', 'on', 'ringing'),
    ('lock.door', 'unlocking', 'unlocked', 'connecting'),
    ('lock.door', 'locked', 'unlocked', 'active'),
])
async def test_entity_transition_ends_call_and_unload_removes_listener(
        tmp_path, monkeypatch, door_sensor, closed, opened, phase):
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(entry_id='testentry', data={
        'kind': 'go2rtc', 'key': KEY, 'display_name': 'Gate',
        'go2rtc_url': 'rtsp://127.0.0.1/front', 'network': '127.0.0.0/8',
        'call_sensor': 'binary_sensor.bell', 'door_sensor': door_sensor,
        'ring_targets': ['phone-test'],
    })
    notifications = asyncio.Queue()
    media = GateMedia()
    if phase == 'active':
        run = media.run

        async def active(ws, connected):
            connected()
            await run(ws, connected)

        media.run = active

    async with AsyncExitStack() as stack:
        stack.push_async_callback(hass.async_stop, force=True)
        remote = await phone(stack, 'phone-test', notifications)
        zc = AsyncZeroconf(interfaces=['127.0.0.1'], ip_version=IPVersion.V4Only)
        stack.push_async_callback(zc.async_close)

        async def zeroconf(_):
            return zc

        monkeypatch.setattr(go2rtc_runtime, 'async_get_async_instance', zeroconf)
        monkeypatch.setattr(go2rtc_runtime, 'which', lambda _: 'ffmpeg')
        hass.states.async_set('binary_sensor.bell', 'unknown')
        hass.states.async_set(door_sensor, closed)
        await hass.async_block_till_done()
        assert await go2rtc_runtime.async_setup_go2rtc_entry(hass, entry, '127.0.0.1')
        stack.push_async_callback(go2rtc_runtime.async_unload_go2rtc_entry, hass, entry)
        door = hass.data[DOMAIN]['go2rtc_entries'][entry.entry_id]['bridge']
        door.media_factory = lambda: media
        door.discovery.peers[remote.virtual_id] = Peer(
            remote.virtual_id, remote.virtual_id, remote.display_name, remote.local_ip, remote.port, False,
        )
        hass.states.async_set('binary_sensor.bell', 'on')  # Unknown -> on does not ring.
        await hass.async_block_till_done()
        assert door.call is None
        hass.states.async_set('binary_sensor.bell', 'off')
        hass.states.async_set('binary_sensor.bell', 'on')
        async with asyncio.timeout(2):
            await notifications.get()
            if phase != 'ringing':
                await remote.answer(object())
                await media.started.wait()
                assert door.call.state == ('connecting' if phase == 'connecting' else 'in_call')
            hass.states.async_set(door_sensor, opened)
            await until(lambda: remote.call is None and door.call is None)
            assert hass.states.get(door_sensor).state == opened
            assert door.last_reason == 'Door opened'
            if phase != 'ringing':
                await media.closed.wait()
            else:
                assert not media.started.is_set()
        assert await go2rtc_runtime.async_unload_go2rtc_entry(hass, entry)
        hass.states.async_set('binary_sensor.bell', 'off')
        hass.states.async_set('binary_sensor.bell', 'on')
        await hass.async_block_till_done()
        assert door.session.closed
        assert remote.call is None
