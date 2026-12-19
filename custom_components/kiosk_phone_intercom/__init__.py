"""Experimental kiosk intercom bridge for one authorized HA user."""
from contextlib import suppress
import asyncio
import base64
import ipaddress
import logging
from pathlib import Path
from urllib.parse import urlencode

import probatio
from homeassistant.components import websocket_api, persistent_notification, frontend, panel_custom
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from aiohttp import web
from homeassistant.components.network import MDNS_TARGET_IP, async_get_source_ip
from homeassistant.components.zeroconf import async_get_async_instance
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.translation import async_get_translations

from .bridge import Bridge, LAN_NETWORKS
from .const import DO_NOT_DISTURB, DOMAIN, NAME, PLAY_ANNOUNCEMENTS_LIVE, STT_ENTITY
from .dashboard import ensure_dashboard, remove_dashboard_view
from .discovery import IdentityCoordinator, KioskDiscovery, safe_admin_origin
from .mdns import Announcer, announcement
from .network import async_available_networks
from .tls import server_context
from .notifications import mobile_notify_target
from .notification_settings import notification_data, notification_text, saved_announcement_notification
from .transcript import transcribe_pcm

_LOGGER = logging.getLogger(__name__)
MANAGEMENT_PATH = 'kiosk-phone-intercom-manage'
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = ['binary_sensor', 'event', 'select', 'sensor', 'switch', 'text']
TRANSCRIPTION_TIMEOUT = 20
OWNER_GRACE_SECONDS = 30  # Dashboard refresh window to reclaim a call.


async def _notification_translations(hass):
    """Load integration messages using the system language and HA's English fallback."""
    strings = await async_get_translations(hass, hass.config.language, 'common', {DOMAIN})
    prefix = f'component.{DOMAIN}.common.'
    return {key.removeprefix(prefix): value for key, value in strings.items() if key.startswith(prefix)}


async def async_setup(hass, config):
    hass.http.register_view(VideoMediaView(hass))
    await hass.http.async_register_static_paths([
        StaticPathConfig('/kiosk_phone_intercom/card.js', str(Path(__file__).parent / 'frontend' / 'card.js'), False),
        StaticPathConfig('/kiosk_phone_intercom/management.js', str(Path(__file__).parent / 'frontend' / 'management.js'), False),
        StaticPathConfig('/kiosk_phone_intercom/management.css', str(Path(__file__).parent / 'frontend' / 'management.css'), False),
        StaticPathConfig('/kiosk_phone_intercom/frontend-translations', str(Path(__file__).parent / 'frontend' / 'translations'), False),
        StaticPathConfig('/kiosk_phone_intercom/icon.png', str(Path(__file__).parent / 'brand' / 'icon.png'), False),
    ])
    for handler in (ws_subscribe, ws_action, ws_audio, ws_video, ws_talk, ws_call, ws_broadcast, ws_announcement,
                    ws_delete_announcement, ws_management):
        websocket_api.async_register_command(hass, handler)
    data = hass.data.setdefault(DOMAIN, {})
    data['management_panel_available'] = False
    try:
        if frontend.async_panel_exists(hass, MANAGEMENT_PATH):
            raise ValueError('The virtual kiosk management URL is already in use')
        await panel_custom.async_register_panel(
            hass, frontend_url_path=MANAGEMENT_PATH,
            webcomponent_name='kiosk-phone-management',
            module_url='/kiosk_phone_intercom/management.js',
            sidebar_title=None, require_admin=False,
        )
        data['management_panel_available'] = True
    except Exception:
        _LOGGER.exception('Could not register the virtual kiosk management page')
        translated = await _notification_translations(hass)
        persistent_notification.async_create(
            hass, translated.get('management_error', 'The virtual kiosk management page could not be registered. Check Home Assistant logs for a URL conflict.'),
            title=translated.get('management_title', 'Phone Intercom management'), notification_id='kiosk_phone_intercom_management')
    return True


async def video_media(hass, request):
    protocols = [p.strip() for p in request.headers.get('Sec-WebSocket-Protocol', '').split(',')]
    if len(protocols) != 2 or protocols[0] != 'kiosk-intercom-video' or not protocols[1]:
        raise web.HTTPForbidden()
    for active in hass.data.get(DOMAIN, {}).get('entries', {}).values():
        bridge = active['bridge']
        claim = bridge.claim_video_ticket(protocols[1])
        if claim is not None:
            return await bridge.browser_video(request, *claim)
    raise web.HTTPForbidden()


class VideoMediaView(HomeAssistantView):
    url = '/api/kiosk_phone_intercom/video'
    name = 'api:kiosk_phone_intercom:video'
    requires_auth = False  # One-use capability from the authenticated HA WebSocket.

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request):
        return await video_media(self.hass, request)


def management_target(hass, entry, local_ip):
    """Return only a Home Assistant-configured LAN origin, never a request Host."""
    if not hass.data.get(DOMAIN, {}).get('management_panel_available'):
        return None
    if hass.config.internal_url:
        origin = safe_admin_origin(hass.config.internal_url)
    else:
        api = hass.config.api
        origin = safe_admin_origin(f'{"https" if api.use_ssl else "http"}://{local_ip}:{api.port}') if api else ''
    return f'{origin}/{MANAGEMENT_PATH}?{urlencode({"entry_id": entry.entry_id})}' if origin else None


async def async_get_local_address(hass, selected_network=None):
    """Select the IPv4 address Home Assistant uses for multicast discovery."""
    try:
        if selected_network is not None:
            networks = await async_available_networks(hass)
            if selected_network not in networks:
                raise ValueError('Selected network is no longer enabled or available')
            return networks[selected_network]['address']
        address = await async_get_source_ip(hass, target_ip=MDNS_TARGET_IP)
        ip = ipaddress.IPv4Address(address)
        if ip.is_loopback or not any(ip in network for network in LAN_NETWORKS):
            raise ValueError('No usable private LAN IPv4 address was selected')
        return str(ip)
    except (HomeAssistantError, ValueError, TypeError) as exc:
        raise ConfigEntryNotReady(
            'Cannot determine a usable Home Assistant LAN IPv4 address; check enabled network adapters'
        ) from exc


async def async_migrate_entry(hass, entry):
    if entry.version != 1:
        return False
    if entry.minor_version < 2:
        data = dict(entry.data)
        options = dict(entry.options)
        obsolete = 'transcribe_announcements'
        # An old selection with transcription off was not consent to send audio.
        if not options.pop(obsolete, False):
            data.pop(STT_ENTITY, None)
        registry = er.async_get(hass)
        if entity_id := registry.async_get_entity_id('switch', DOMAIN, f'{entry.entry_id}_{obsolete}'):
            registry.async_remove(entity_id)
        hass.config_entries.async_update_entry(entry, data=data, options=options, minor_version=2)
    return True


async def async_setup_entry(hass, entry):
    local_ip = await async_get_local_address(hass, entry.data.get('network'))
    if entry.title == 'Kiosk Phone Intercom':
        hass.config_entries.async_update_entry(entry, title=NAME)
    try:
        translated = await _notification_translations(hass)
        await ensure_dashboard(hass, entry, title=translated.get('dashboard_title'))
    except Exception as exc:
        _LOGGER.exception('Could not automatically create the intercom dashboard')
        translated = await _notification_translations(hass)
        persistent_notification.async_create(
            hass, translated.get('setup_error', 'Could not create the Phone Intercom dashboard or card resource. '
                                 'See the integration README for manual setup and the Home Assistant logs for details.'),
            title=translated.get('setup_title', 'Phone Intercom setup'), notification_id='kiosk_phone_intercom_dashboard')
    d = entry.data
    subscribers = {}
    state_listeners = set()
    virtual_id = 'phone-' + entry.entry_id.lower()[:20]

    def publish(event, owner):
        if event.get('type') == 'state':
            for listener in list(state_listeners):
                try:
                    listener(event)
                except Exception:
                    _LOGGER.exception('Could not deliver call state to entities')
        for connection, send in list(subscribers.items()):
            if owner is None or connection is owner:
                try:
                    send(event)
                except Exception:
                    _LOGGER.exception('Could not deliver intercom event')

    notification_lock = asyncio.Lock()

    def notification_service():
        if 'notify_entity' in d:
            target = mobile_notify_target(hass, d['notify_entity'])
            if not target:
                raise HomeAssistantError('The selected Companion app notification entity or action is unavailable')
            return target[1]
        return d['notify_service']  # Existing configurations retain their original action.

    async def notify(call):
        if getattr(call, 'kind', 'call') == 'broadcast':
            return
        async with notification_lock:
            if bridge.call is not call or call.state != 'ringing':
                return
            translated = await _notification_translations(hass)
            if bridge.call is not call or call.state != 'ringing':
                return
            title, message = notification_text(call, translated)
            await hass.services.async_call('notify', notification_service(), {
                'title': title, 'message': message,
                'data': notification_data(entry, call, translated),
            }, blocking=True)

    async def on_saved(saved):
        if saved.deleted:
            return
        text = ''
        entity_id = entry.data.get(STT_ENTITY) or ''
        if entity_id:
            try:
                async with asyncio.timeout(TRANSCRIPTION_TIMEOUT):
                    text = await transcribe_pcm(hass, entity_id, saved.pcm)
            except TimeoutError:
                _LOGGER.warning('Announcement transcription timed out')
            except Exception:
                _LOGGER.exception('Could not transcribe an announcement')
        if saved.deleted:
            return
        if text:
            bridge.set_transcript(saved.announcement_id, text)
        if saved.audible:
            return
        translated = await _notification_translations(hass)
        title, message, data = saved_announcement_notification(entry, saved.name, saved.announcement_id, text, translated)
        async with notification_lock:
            if saved.deleted:
                return
            await hass.services.async_call('notify', notification_service(), {
                'title': title, 'message': message, 'data': data,
            }, blocking=True)

    async def clear_notification(call):
        if getattr(call, 'kind', 'call') == 'broadcast':
            return
        async with notification_lock:
            await hass.services.async_call('notify', notification_service(), {
                'message': 'clear_notification',
                'data': {'tag': notification_data(entry, call)['tag']},
            }, blocking=True)

    tls = d.get('tls', False)
    context = await hass.async_add_executor_job(server_context, local_ip) if tls else None
    bridge = Bridge(d['key'], local_ip, d['port'], virtual_id,
                    d['display_name'], publish, notify, management_url=lambda: management_target(hass, entry, local_ip),
                    call_ended=clear_notification, tls=tls, ssl_context=context,
                    do_not_disturb=lambda: entry.options.get(DO_NOT_DISTURB, False),
                    play_announcements_live=lambda: entry.options.get(PLAY_ANNOUNCEMENTS_LIVE, True),
                    on_announcement=on_saved)
    try:
        await bridge.start()
        packet = announcement(virtual_id, d['display_name'], local_ip, d['port'])
        goodbye = announcement(virtual_id, d['display_name'], local_ip, d['port'], 0)
        announcer = Announcer(local_ip, packet, goodbye)
        await announcer.start()
        aio_zeroconf = await async_get_async_instance(hass)
        coordinator = hass.data[DOMAIN].setdefault('identity_coordinator', IdentityCoordinator())
        discovery = KioskDiscovery(aio_zeroconf.zeroconf, bridge, coordinator)
        bridge.discovery = discovery
        await discovery.start()
    except Exception as exc:
        if 'discovery' in locals():
            with suppress(Exception):
                await discovery.stop()
        if 'announcer' in locals():
            with suppress(Exception):
                await announcer.stop()
        if bridge.runner:
            with suppress(Exception):
                await bridge.stop()
        if isinstance(exc, OSError):
            # A bind race or a network that is not up yet at boot should
            # retry instead of failing the entry permanently.
            raise ConfigEntryNotReady(f'Cannot start LAN listener or discovery: {exc}') from exc
        raise HomeAssistantError(f'Cannot start LAN listener or discovery: {exc}') from exc

    @callback
    def on_notification(event):
        c = bridge.call
        listening = c and c.kind == 'broadcast' and c.state == 'listening'
        if (c and (c.state == 'ringing' or listening) and event.data.get('action') == c.action
            and event.context.user_id == d['user_id']):
            hass.async_create_task(bridge.end(
                notify_peer=True, expected=c,
                outcome='declined' if c.state == 'ringing' else None))

    remove_listener = hass.bus.async_listen('mobile_app_notification_action', on_notification)
    active = {'bridge': bridge, 'subscribers': subscribers, 'entry': entry,
              'announcer': announcer, 'discovery': discovery, 'remove_listener': remove_listener,
              'state_listeners': state_listeners, 'owner_grace': None}
    hass.data[DOMAIN].setdefault('entries', {})[entry.entry_id] = active
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        # Do not leave a listening bridge behind for a failed entry.
        hass.data[DOMAIN].get('entries', {}).pop(entry.entry_id, None)
        with suppress(Exception):
            await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        await _stop_active(active)
        raise
    return True


async def _stop_active(active):
    """Stop every component, even when one of them fails."""
    first_error = None
    try:
        active['remove_listener']()
    except Exception as exc:
        first_error = exc
    for key in ('announcer', 'discovery', 'bridge'):
        try:
            await active[key].stop()
        except Exception as exc:
            if first_error is None:
                first_error = exc
            _LOGGER.exception('Could not stop intercom %s', key)
    if first_error is not None:
        raise first_error


async def async_unload_entry(hass, entry):
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    active = hass.data[DOMAIN].get('entries', {}).pop(entry.entry_id, None)
    if active:
        await _stop_active(active)
    return True


async def async_remove_entry(hass, entry):
    await remove_dashboard_view(hass, entry)


def get_active(hass, connection, msg, *, management=False):
    """Resolve an entry and enforce its user authorization."""
    entries = hass.data.get(DOMAIN, {}).get('entries', {})
    entry_id = msg.get('entry_id')
    if entry_id:
        active = entries.get(entry_id)
        if not active:
            connection.send_error(msg['id'], 'not_ready', 'Phone configuration is not available')
            return None
        if connection.user.id != active['entry'].data['user_id'] and not (management and connection.user.is_admin):
            connection.send_error(msg['id'], 'unauthorized', 'This user is not authorized for this phone')
            return None
        return active
    allowed = [active for active in entries.values()
               if connection.user.id == active['entry'].data['user_id'] or (management and connection.user.is_admin)]
    path = msg.get('dashboard_path', '').split('/')
    if len(path) > 1 and path[1]:
        full_path = '/' + '/'.join(path[1:3])
        matches = [key for key, active in entries.items() if active['entry'].data.get('dashboard_path') == full_path]
        if not matches:
            matches = [key for key, active in entries.items() if active['entry'].data.get('managed_dashboard') == path[1]]
        if len(matches) == 1:
            return get_active(hass, connection, {**msg, 'entry_id': matches[0]}, management=management)
    if len(allowed) == 1:
        return allowed[0]
    if not entries:
        code, message = 'not_ready', 'Integration is not configured'
    elif not allowed:
        code, message = 'unauthorized', 'This user is not authorized for intercom'
    else:
        code, message = 'entry_required', 'Select a phone configuration for this card'
    connection.send_error(msg['id'], code, message)
    return None


@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/subscribe', probatio.Optional('entry_id'): str, probatio.Optional('dashboard_path'): str})
@callback
def ws_subscribe(hass, connection, msg):
    active = get_active(hass, connection, msg)
    if not active:
        return
    subscribers = active['subscribers']
    if connection in subscribers:
        connection.send_error(msg['id'], 'already_subscribed', 'Already subscribed')
        return
    message_id = msg['id']
    def send(event):
        c = active['bridge'].call
        if (event.get('type') == 'state' and c and c.owner is not None
                and c.call_id == event['call_id']):
            event = {**event, 'owner': c.owner is connection}
        connection.send_event(message_id, event)

    subscribers[connection] = send
    bridge = active['bridge']
    c = bridge.call
    grace = active.get('owner_grace')
    if c and c.owner is not None and c.owner not in subscribers:
        # Authenticated ownership handoff: get_active already proved this
        # connection is the phone's user. The previous owner is gone
        # (dashboard refresh), so reclaim instead of hanging up. A
        # second live connection never steals: owner in subscribers
        # skips this branch entirely.
        if grace is not None:
            grace[1].cancel()
            active['owner_grace'] = None
        if c.video_data and c.video_data.browser_socket is not None:
            hass.async_create_task(c.video_data.browser_socket.close())
        c.owner = connection
        bridge._publish_state()

    @callback
    def unsubscribe():
        subscribers.pop(connection, None)
        c = bridge.call
        if c and c.owner is connection:
            if c.video_data and c.video_data.browser_socket is not None:
                hass.async_create_task(c.video_data.browser_socket.close())
            # Grace period: a dashboard refresh resubscribes as the same
            # user and reclaims the call; only end it if nobody returns.
            async def expire():
                await asyncio.sleep(OWNER_GRACE_SECONDS)
                if active.get('owner_grace') is grace_entry:
                    active['owner_grace'] = None
                if bridge.call is c and c.owner is connection and connection not in subscribers:
                    await bridge.end(owner=connection, expected=c)
            grace_entry = (c, hass.async_create_task(expire()))
            active['owner_grace'] = grace_entry

    connection.subscriptions[message_id] = unsubscribe
    connection.send_result(message_id)
    send({'type': 'state', **bridge.snapshot()})


def _still_subscribed(active, connection, subscription):
    """True while the owning card is present or reclaimable after refresh."""
    subscribers = active['subscribers']
    if subscribers.get(connection) is subscription:
        return True
    c = active['bridge'].call
    return c is not None and (c.owner in subscribers or active.get('owner_grace') is not None)

@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/action', probatio.Required('action'): str,
                                  probatio.Optional('call_id'): str, probatio.Optional('entry_id'): str,
                                  probatio.Optional('dashboard_path'): str})
@websocket_api.async_response
async def ws_action(hass, connection, msg):
    active = get_active(hass, connection, msg)
    if not active:
        return
    if connection not in active['subscribers']:
        connection.send_error(msg['id'], 'not_subscribed', 'Open the intercom card first')
        return
    try:
        action = msg['action']
        if action == 'answer':
            await active['bridge'].answer(connection, call_id=msg.get('call_id'))
        elif action == 'reply':
            subscribers = active['subscribers']
            subscription = subscribers.get(connection)
            await active['bridge'].reply(
                connection, call_id=msg.get('call_id'),
                still_subscribed=lambda: _still_subscribed(active, connection, subscription))
        elif action in ('decline', 'hangup'):
            await active['bridge'].end(owner=connection, call_id=msg.get('call_id'),
                                       outcome='declined' if action == 'decline' else None)
        else:
            raise ValueError('Unknown action')
    except ValueError as exc:
        connection.send_error(msg['id'], 'invalid_action', str(exc))
        return
    connection.send_result(msg['id'])


@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/audio', probatio.Required('pcm'): str,
                                  probatio.Optional('segment', default=0): int, probatio.Optional('call_id'): str,
                                  probatio.Optional('entry_id'): str, probatio.Optional('dashboard_path'): str})
@websocket_api.async_response
async def ws_audio(hass, connection, msg):
    active = get_active(hass, connection, msg)
    if not active:
        return
    try:
        await active['bridge'].send_pcm(connection, msg['pcm'], msg.get('segment', 0), call_id=msg.get('call_id'))
    except (ValueError, ConnectionError) as exc:
        connection.send_error(msg['id'], 'audio_error', str(exc))
        return
    connection.send_result(msg['id'])


@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/talk', probatio.Required('on'): bool,
                                  probatio.Optional('segment', default=0): int, probatio.Optional('call_id'): str,
                                  probatio.Optional('entry_id'): str, probatio.Optional('dashboard_path'): str})
@websocket_api.async_response
async def ws_talk(hass, connection, msg):
    active = get_active(hass, connection, msg)
    if not active:
        return
    try:
        await active['bridge'].set_talk(connection, msg['on'], msg.get('segment', 0), call_id=msg.get('call_id'))
    except (ValueError, ConnectionError) as exc:
        connection.send_error(msg['id'], 'talk_error', str(exc))
        return
    connection.send_result(msg['id'])


@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/video', probatio.Required('call_id'): str,
                                  probatio.Required('stream'): int, probatio.Required('action'): str,
                                  probatio.Optional('ticket_digest'): str,
                                  probatio.Optional('n'): int, probatio.Optional('entry_id'): str,
                                  probatio.Optional('dashboard_path'): str})
@websocket_api.async_response
async def ws_video(hass, connection, msg):
    active = get_active(hass, connection, msg)
    if not active:
        return
    if connection not in active['subscribers']:
        connection.send_error(msg['id'], 'not_subscribed', 'Open the intercom card first')
        return
    try:
        if msg['action'] not in ('open', 'ack', 'key'):
            raise ValueError('Invalid video action')
        subscription = active['subscribers'][connection]
        result = await active['bridge'].video_command(connection, msg['call_id'], msg['stream'], msg['action'],
            ticket_digest=msg.get('ticket_digest'), n=msg.get('n'),
            still_subscribed=lambda: active['subscribers'].get(connection) is subscription)
    except (ValueError, ConnectionError) as exc:
        connection.send_error(msg['id'], 'video_error', str(exc))
        return
    connection.send_result(msg['id'], result)


@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/call', probatio.Required('kiosk_id'): str, probatio.Optional('video', default=False): bool, probatio.Optional('entry_id'): str, probatio.Optional('dashboard_path'): str})
@websocket_api.async_response
async def ws_call(hass, connection, msg):
    await _ws_place(hass, connection, msg)


@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/broadcast',
                                  probatio.Optional('entry_id'): str, probatio.Optional('dashboard_path'): str})
@websocket_api.async_response
async def ws_broadcast(hass, connection, msg):
    await _ws_place(hass, connection, msg, broadcast=True)


async def _ws_place(hass, connection, msg, *, broadcast=False):
    active = get_active(hass, connection, msg)
    if not active:
        return
    subscribers = active['subscribers']
    subscription = subscribers.get(connection)
    if subscription is None:
        connection.send_error(msg['id'], 'not_subscribed', 'Open the intercom card first')
        return
    try:
        def still_subscribed():
            return _still_subscribed(active, connection, subscription)

        if broadcast:
            await active['bridge'].place_broadcast(connection, still_subscribed=still_subscribed)
        else:
            if msg.get('video', False):
                await active['bridge'].place_call(connection, msg['kiosk_id'], still_subscribed=still_subscribed, video=True)
            else:
                await active['bridge'].place_call(connection, msg['kiosk_id'], still_subscribed=still_subscribed)
    except (ValueError, ConnectionError) as exc:
        connection.send_error(msg['id'], 'call_error', str(exc))
        return
    connection.send_result(msg['id'])


@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/announcement',
                                  probatio.Required('announcement_id'): str,
                                  probatio.Optional('entry_id'): str,
                                  probatio.Optional('dashboard_path'): str})
@websocket_api.async_response
async def ws_announcement(hass, connection, msg):
    active = get_active(hass, connection, msg)
    if not active:
        return
    pcm = active['bridge'].announcement_pcm(msg['announcement_id'])
    if pcm is None:
        connection.send_error(msg['id'], 'not_found', 'That announcement is no longer saved')
        return
    connection.send_result(msg['id'], {'pcm': base64.b64encode(pcm).decode()})


@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/delete_announcement',
                                  probatio.Required('announcement_id'): str,
                                  probatio.Optional('entry_id'): str,
                                  probatio.Optional('dashboard_path'): str})
@callback
def ws_delete_announcement(hass, connection, msg):
    active = get_active(hass, connection, msg)
    if not active:
        return
    if not active['bridge'].delete_announcement(msg['announcement_id']):
        connection.send_error(msg['id'], 'not_found', 'That announcement is no longer saved')
        return
    connection.send_result(msg['id'])


@websocket_api.websocket_command({'type': 'kiosk_phone_intercom/management', probatio.Optional('entry_id'): str})
@callback
def ws_management(hass, connection, msg):
    active = get_active(hass, connection, msg, management=True)
    if not active:
        return
    bridge = active['bridge']
    path = active['entry'].data.get('dashboard_path', '/lovelace/intercom')
    if not isinstance(path, str) or not path.startswith('/') or path.startswith('//'):
        path = '/lovelace/intercom'
    connection.send_result(msg['id'], {
        'name': bridge.display_name,
        'state': bridge.snapshot()['state'],
        'version': '0.5.0',
        'kiosks': active['discovery'].management_snapshot(),
        'dashboard_path': path,
    })
