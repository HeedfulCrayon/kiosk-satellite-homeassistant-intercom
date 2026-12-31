"""Configure phone and standalone go2rtc intercom endpoints."""
import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components import zeroconf
from homeassistant.helpers import selector
from homeassistant.exceptions import HomeAssistantError
from .bridge import LAN_NETWORKS
from .const import DOMAIN, STT_ENTITY
from .discovery import async_advertised_targets
from .network import async_available_networks
from .notifications import mobile_notify_target

# The key's fingerprint is published for discovery, so a short key is
# offline-dictionary-attackable. Require a real passphrase-length secret.
MIN_KEY_LENGTH = 16


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = 2

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id='user', menu_options=['phone', 'go2rtc'])

    async def async_step_phone(self, user_input=None):
        entries = self._async_current_entries()
        used_ports = {entry.data.get('port') for entry in entries}
        default_port = next((port for port in range(8767, 65536) if port not in used_ports), 8767)
        errors = {}
        try:
            networks = await async_available_networks(self.hass)
        except HomeAssistantError:
            networks = {}
        if not networks:
            errors['base'] = 'network_unavailable'
        users = [user for user in await self.hass.auth.async_get_users()
                 if user.is_active and not user.system_generated]
        if user_input is not None:
            notify_target = mobile_notify_target(self.hass, user_input['notify_entity'])
            if not notify_target:
                errors['notify_entity'] = 'invalid_notify'
            key = user_input['key'].strip()
            if len(key) < MIN_KEY_LENGTH:
                errors['key'] = 'invalid_key'
            if user_input.get('user_id') not in {user.id for user in users}:
                errors['user_id'] = 'invalid_user'
            selected = user_input.get('network')
            if selected is not None and selected not in networks:
                errors['base'] = 'invalid_network'
            elif len(networks) > 1 and not selected:
                errors['base'] = 'invalid_network'
            if user_input['port'] in used_ports:
                errors['port'] = 'port_in_use'
            stt = accepted_stt_entity(self.hass, user_input.get(STT_ENTITY) or '')
            if stt is None:
                errors[STT_ENTITY] = 'invalid_stt'
            if not errors:
                data = {**user_input, 'key': key, 'notify_entity': notify_target[0],
                        'network': selected or next(iter(networks))}
                data.pop(STT_ENTITY, None)
                if stt:
                    data[STT_ENTITY] = stt
                return self.async_create_entry(title=user_input['display_name'], data=data)
        fields = {
            vol.Required('user_id'): selector.SelectSelector(selector.SelectSelectorConfig(
                options=[{'value': user.id, 'label': f'{user.name} ({user.id[:8]})'} for user in users],
                mode=selector.SelectSelectorMode.DROPDOWN)),
            vol.Required('key'): selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)),
            vol.Required('notify_entity'): selector.EntitySelector(selector.EntitySelectorConfig(
                filter={'domain': 'notify', 'integration': 'mobile_app'})),
            vol.Required('port', default=default_port): vol.All(vol.Coerce(int), vol.Range(min=1024, max=65535)),
            vol.Required('display_name', default='My phone'): vol.All(str, vol.Length(min=1, max=50)),
            vol.Optional(STT_ENTITY): _stt_selector(),
        }
        if len(networks) > 1:
            fields[vol.Required('network')] = self._network_selector(networks)
        return self.async_show_form(step_id='phone', errors=errors, data_schema=vol.Schema(fields))

    async def async_step_go2rtc(self, user_input=None):
        return await self._go2rtc_form('go2rtc', user_input)

    async def async_step_reconfigure_go2rtc(self, user_input=None):
        return await self._go2rtc_form('reconfigure_go2rtc', user_input, self._get_reconfigure_entry())

    async def _go2rtc_form(self, step, user_input, entry=None):
        errors = {}
        try:
            networks = await async_available_networks(self.hass)
        except HomeAssistantError:
            networks = {}
        if not networks:
            errors['base'] = 'network_unavailable'
        defaults = dict(entry.data) if entry else {}
        targets = {peer_id: peer_id for peer_id in defaults.get('ring_targets', [])}
        runtime = self.hass.data.get(DOMAIN, {})
        for group in ('entries', 'go2rtc_entries'):
            for active in runtime.get(group, {}).values():
                discovery = active.get('discovery')
                if discovery is not None:
                    targets.update((peer.kiosk_id, peer.name) for peer in discovery.peers.values())
        if user_input is None and networks and not (runtime.get('entries') or runtime.get('go2rtc_entries')):
            try:
                mdns = await zeroconf.async_get_async_instance(self.hass)
                targets.update(await async_advertised_targets(mdns.zeroconf))
            except (HomeAssistantError, OSError):
                # The administrator can still enter a known intercom ID.
                pass
        for phone in self.hass.config_entries.async_entries(DOMAIN):
            if phone.data.get('kind') != 'go2rtc':
                targets['phone-' + phone.entry_id.lower()[:20]] = phone.title
        if user_input is not None:
            url = _lan_rtsp_url(user_input['go2rtc_url'])
            if url is None:
                errors['go2rtc_url'] = 'invalid_go2rtc_url'
            call = user_input['call_sensor']
            door = user_input.get('door_sensor', '')
            if not _present_entity(self.hass, call, {'binary_sensor'}):
                errors['call_sensor'] = 'invalid_call_sensor'
            if door and (door == call or not _present_entity(self.hass, door, {'binary_sensor', 'lock'})):
                errors['door_sensor'] = 'invalid_door_sensor'
            ids = user_input['ring_targets']
            if not 1 <= len(ids) <= 32 or any(not re.fullmatch(r'[A-Za-z0-9-]{1,48}', peer) for peer in ids):
                errors['ring_targets'] = 'invalid_ring_targets'
            key = user_input.get('key', '').strip() or defaults.get('key', '')
            if len(key) < MIN_KEY_LENGTH:
                errors['key'] = 'invalid_key'
            network = user_input.get('network')
            if networks and (network not in networks if network else len(networks) > 1):
                errors['base'] = 'invalid_network'
            if not errors:
                data = {**user_input, 'kind': 'go2rtc', 'go2rtc_url': url, 'key': key, 'door_sensor': door,
                        'ring_targets': list(dict.fromkeys(ids)), 'network': network or next(iter(networks))}
                if entry is not None:
                    return self.async_update_reload_and_abort(entry, data_updates=data, title=data['display_name'])
                return self.async_create_entry(title=data['display_name'], data=data)

        def field(name, required=True, fallback=vol.UNDEFINED):
            kind = vol.Required if required else vol.Optional
            # Never return the existing intercom secret in a reconfigure form.
            value = defaults.get(name, fallback) if name != 'key' else fallback
            if not required and value is not vol.UNDEFINED and value != '':
                return kind(name, description={'suggested_value': value})
            return kind(name, default=value if required else vol.UNDEFINED)

        fields = {
            field('display_name', fallback='Front Door'): vol.All(str, vol.Length(min=1, max=50)),
            field('go2rtc_url'): selector.TextSelector(),
            field('call_sensor'): selector.EntitySelector(selector.EntitySelectorConfig(domain='binary_sensor')),
            field('door_sensor', False): selector.EntitySelector(selector.EntitySelectorConfig(domain=['binary_sensor', 'lock'])),
            field('ring_targets', fallback=list): selector.SelectSelector(selector.SelectSelectorConfig(
                options=[{'value': peer_id, 'label': f'{name} ({peer_id})' if name != peer_id else name}
                         for peer_id, name in sorted(targets.items(), key=lambda pair: pair[1].casefold())],
                multiple=True, custom_value=True, mode=selector.SelectSelectorMode.DROPDOWN)),
            field('key', entry is None): selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)),
            field('tls', fallback=False): selector.BooleanSelector(),
        }
        if len(networks) > 1:
            fields[vol.Required('network', default=defaults.get('network', vol.UNDEFINED))] = self._network_selector(networks)
        return self.async_show_form(step_id=step, errors=errors, data_schema=vol.Schema(fields))

    @staticmethod
    def _network_selector(networks):
        return selector.SelectSelector(selector.SelectSelectorConfig(
            options=[{'value': key, 'label': value['label']} for key, value in networks.items()],
            mode=selector.SelectSelectorMode.DROPDOWN))

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
        if entry.data.get('kind') == 'go2rtc':
            return await self.async_step_reconfigure_go2rtc(user_input)
        try:
            networks = await async_available_networks(self.hass)
        except HomeAssistantError:
            networks = {}
        errors = {}
        if not networks:
            errors['base'] = 'network_unavailable'
        elif user_input is not None:
            if user_input.get('network') not in networks:
                errors['base'] = 'invalid_network'
            stt = accepted_stt_entity(self.hass, user_input.get(STT_ENTITY))
            if stt is None:
                errors[STT_ENTITY] = 'invalid_stt'
            if not errors:
                updates = {'network': user_input['network']}
                # Home Assistant omits an optional entity picker when it is cleared.
                if stt or STT_ENTITY in entry.data:
                    updates[STT_ENTITY] = stt
                return self.async_update_reload_and_abort(entry, data_updates=updates)
        field = vol.Required('network', default=entry.data['network']) if entry.data.get('network') in networks else vol.Required('network')
        stt_field = vol.Optional(STT_ENTITY, description={'suggested_value': entry.data.get(STT_ENTITY, '')})
        return self.async_show_form(step_id='reconfigure', errors=errors,
                                    data_schema=vol.Schema({field: self._network_selector(networks),
                                                            stt_field: _stt_selector()}))


def _lan_rtsp_url(value):
    """Accept a LAN go2rtc restream, not an arbitrary RTSP destination."""
    if not isinstance(value, str) or len(value) > 512 or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        return None
    try:
        parts = urlsplit(value)
        address = ipaddress.IPv4Address(parts.hostname or '')
        if (parts.scheme != 'rtsp' or not any(address in network for network in LAN_NETWORKS)
                or parts.username is not None or parts.fragment or parts.port == 0
                or not re.fullmatch(r'/[A-Za-z0-9_-][A-Za-z0-9_.~-]{0,127}', parts.path)
                or parts.query not in {'', 'audio&backchannel=1'}):
            return None
    except ValueError:
        return None
    return urlunsplit(parts._replace(query=''))


def _present_entity(hass, entity_id, domains):
    return entity_id.partition('.')[0] in domains and hass.states.get(entity_id) is not None


def _stt_selector():
    return selector.EntitySelector(selector.EntitySelectorConfig(domain='stt'))


def accepted_stt_entity(hass, entity_id):
    """Return a speech-to-text entity id, '' when unset, or None when it is not one."""
    if not entity_id:
        return ''
    if not isinstance(entity_id, str) or not entity_id.startswith('stt.'):
        return None
    states = getattr(hass, 'states', None)
    if states is not None and states.get(entity_id) is None:
        return None
    return entity_id
