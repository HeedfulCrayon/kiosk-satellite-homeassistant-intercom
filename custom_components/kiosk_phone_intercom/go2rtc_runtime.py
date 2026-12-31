"""Home Assistant runtime for standalone, outgoing-only go2rtc entries."""

from contextlib import AsyncExitStack
from shutil import which

from homeassistant.components.zeroconf import async_get_async_instance
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN
from .discovery import IdentityCoordinator, KioskDiscovery
from .go2rtc_call import Go2rtcBridge
from .go2rtc_media import Go2rtcMedia
from .tls import server_context


async def async_setup_go2rtc_entry(hass, entry, local_ip):
    """Start signaling and observe contact transitions without opening RTSP."""
    data = entry.data
    ffmpeg = await hass.async_add_executor_job(which, 'ffmpeg')
    if not ffmpeg:
        raise ConfigEntryError('The go2rtc intercom requires FFmpeg on the Home Assistant host PATH')
    tls = data.get('tls', False)
    context = await hass.async_add_executor_job(server_context, local_ip) if tls else None
    bridge = Go2rtcBridge(data['key'], local_ip, 'go2rtc-' + entry.entry_id.lower()[:20],
                         data['display_name'], data['go2rtc_url'], data['ring_targets'],
                         tls=tls, ssl_context=context,
                         media_factory=lambda: Go2rtcMedia(data['go2rtc_url'], ffmpeg=ffmpeg))
    domain = hass.data.setdefault(DOMAIN, {})
    call_sensor, door_sensor = data['call_sensor'], data.get('door_sensor')

    @callback
    def state_changed(event):
        before, after = event.data['old_state'], event.data['new_state']
        if before is None or after is None:
            return
        if event.data['entity_id'] == call_sensor:
            if before.state == STATE_OFF and after.state == STATE_ON:
                bridge.ring()
        elif after.domain == 'lock':
            if before.state in ('locked', 'unlocking') and after.state == 'unlocked':
                bridge.cancel('Door opened')
        elif before.state == STATE_OFF and after.state == STATE_ON:
            bridge.cancel('Door opened')

    try:
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(bridge.stop)
            await bridge.start()
            zeroconf = await async_get_async_instance(hass)
            coordinator = domain.setdefault('identity_coordinator', IdentityCoordinator())
            discovery = KioskDiscovery(zeroconf.zeroconf, bridge, coordinator)
            bridge.discovery = discovery
            cleanup.push_async_callback(discovery.stop)
            await discovery.start()
            unlisten = async_track_state_change_event(
                hass, [call_sensor, door_sensor] if door_sensor else [call_sensor], state_changed,
            )
            cleanup.callback(unlisten)
            domain.setdefault('go2rtc_entries', {})[entry.entry_id] = {
                'bridge': bridge, 'discovery': discovery, 'cleanup': cleanup.pop_all(),
            }
    except OSError as exc:
        raise ConfigEntryNotReady('Cannot start the go2rtc intercom LAN listener or discovery') from exc
    return True


async def async_unload_go2rtc_entry(hass, entry):
    """Remove observation and stop any ringing or active call."""
    active = hass.data.get(DOMAIN, {}).get('go2rtc_entries', {}).pop(entry.entry_id, None)
    if active is not None:
        active['bridge'].begin_shutdown()
        await active['cleanup'].aclose()
    return True
