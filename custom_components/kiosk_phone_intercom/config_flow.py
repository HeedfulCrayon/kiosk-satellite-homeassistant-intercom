"""Configure one shared-key phone endpoint."""
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector
from homeassistant.exceptions import HomeAssistantError
from .const import DOMAIN, STT_ENTITY
from .network import async_available_networks
from .notifications import mobile_notify_target

# The key's fingerprint is published for discovery, so a short key is
# offline-dictionary-attackable. Require a real passphrase-length secret.
MIN_KEY_LENGTH = 16


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = 2

    async def async_step_user(self, user_input=None):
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
        return self.async_show_form(step_id='user', errors=errors, data_schema=vol.Schema(fields))

    @staticmethod
    def _network_selector(networks):
        return selector.SelectSelector(selector.SelectSelectorConfig(
            options=[{'value': key, 'label': value['label']} for key, value in networks.items()],
            mode=selector.SelectSelectorMode.DROPDOWN))

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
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
