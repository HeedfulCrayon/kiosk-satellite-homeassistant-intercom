"""Provision a shared storage dashboard and a view for each phone."""
import asyncio
from copy import deepcopy
import inspect
import re
from urllib.parse import urlsplit
from uuid import uuid4

from homeassistant.components import frontend
from homeassistant.components.lovelace.const import ConfigNotFound, LOVELACE_DATA
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN

RESOURCE = '/kiosk_phone_intercom/card.js'
DASHBOARD_OWNER = 'kiosk_phone_intercom_owner'
DASHBOARD_SETTINGS = {'title': 'Phone Intercom', 'icon': 'mdi:phone-in-talk',
                      'show_in_sidebar': True, 'require_admin': False, 'mode': 'storage'}


def dashboard_lock(hass):
    return hass.data.setdefault(DOMAIN, {}).setdefault('dashboard_lock', asyncio.Lock())


def phone_view(entry, path):
    return {'title': entry.data['display_name'], 'path': path,
            'visible': [{'user': entry.data['user_id']}],
            'cards': [{'type': 'custom:kiosk-phone-intercom-card', 'entry_id': entry.entry_id}]}


def has_phone_card(view, entry_id):
    return isinstance(view, dict) and any(
        isinstance(card, dict) and card.get('type') == 'custom:kiosk-phone-intercom-card'
        and card.get('entry_id') == entry_id for card in view.get('cards', []))


async def ensure_resource(hass):
    resources = hass.data[LOVELACE_DATA].resources
    # async_get_info initializes the storage collection before inspecting it.
    await resources.async_get_info()
    for item in resources.async_items():
        if urlsplit(item.get('url', '')).path == RESOURCE:
            if item.get('type') != 'module':
                raise HomeAssistantError('Existing intercom resource is not a JavaScript module')
            return
    if not hasattr(resources, 'async_create_item'):
        raise HomeAssistantError('Lovelace resources use YAML; add the card resource manually')
    await resources.async_create_item({'res_type': 'module', 'url': RESOURCE})


def dashboards_collection(hass):
    """Locate Core's live storage collection via its registered dashboard command.

    Core does not expose the collection on LovelaceData. This uses the registered
    handler's bound collection, so failures are reported rather than editing the
    underlying storage file or replacing a user dashboard.
    """
    handler, _schema = hass.data['websocket_api']['lovelace/dashboards/create']
    bound = inspect.unwrap(handler)
    owner = getattr(bound, '__self__', None)
    collection = getattr(owner, 'storage_collection', None)
    if collection is None:
        raise HomeAssistantError('Cannot access the live Lovelace dashboard collection')
    return collection


async def ensure_dashboard(hass, entry, *, title=None):
    """Reuse a managed dashboard and append a view without replacing user edits."""
    async with dashboard_lock(hass):
        await ensure_resource(hass)
        collection = dashboards_collection(hass)
        dashboards = hass.data[LOVELACE_DATA].dashboards
        entries = hass.config_entries.async_entries(DOMAIN)
        # Entries are returned in stable creation order. Only reuse a dashboard
        # recorded by this integration, never an unrelated same-named dashboard.
        recorded = [e.data.get('managed_dashboard') for e in entries if e.data.get('managed_dashboard')]
        path = next((name for name in recorded if name in dashboards), None)
        if not path and recorded:
            raise HomeAssistantError('The managed Phone Intercom dashboard is missing; restore it or configure a dashboard manually')
        created = None
        if not path:
            base = 'kiosk-phone-intercom'
            path = base
            used = {item['url_path'] for item in collection.async_items()}
            suffix = 2
            while path in used or frontend.async_panel_exists(hass, path):
                path = f'{base}-{suffix}'
                suffix += 1
            created = await collection.async_create_item({
                'url_path': path, **DASHBOARD_SETTINGS, 'title': title or DASHBOARD_SETTINGS['title'],
            })
        dashboard = dashboards[path]
        try:
            if created:
                owner = uuid4().hex
                initial_title = created['title']
                config = {DASHBOARD_OWNER: owner, 'views': []}
            else:
                config = deepcopy(await dashboard.async_load(False))
                if dashboards.get(path) is not dashboard:
                    raise HomeAssistantError('The managed Phone Intercom dashboard has been replaced')
                owner = next((e.data['dashboard_owner'] for e in entries
                              if e.data.get('managed_dashboard') == path and e.data.get('dashboard_owner')), None)
                initial_title = next((e.data['dashboard_title'] for e in entries
                                      if e.data.get('managed_dashboard') == path and e.data.get('dashboard_title')),
                                     DASHBOARD_SETTINGS['title'])
            views = config.setdefault('views', [])
            current_path = entry.data.get('dashboard_path', '')
            if entry.data.get('managed_dashboard') == path and current_path.startswith(f'/{path}/'):
                # Preserve an existing (possibly edited or deliberately deleted) view.
                return
            if config.get(DASHBOARD_OWNER) != owner:
                # Raw dashboard edits can drop our marker. Allow another phone
                # if a recorded view still contains its original phone card,
                # but leave the marker absent so removal stays conservative.
                if DASHBOARD_OWNER in config or not any(
                    has_phone_card(view, e.entry_id)
                    and e.data.get('dashboard_path') == f'/{path}/{view.get("path")}'
                    for e in entries if e.data.get('managed_dashboard') == path for view in views
                ):
                    raise HomeAssistantError('The managed Phone Intercom dashboard has been replaced')
            # A previous save may have succeeded before entry metadata was stored.
            existing = next((view for view in views if has_phone_card(view, entry.entry_id)), None)
            if existing and isinstance(existing.get('path'), str) and existing['path']:
                view_path = existing['path']
            else:
                base = 'phone-' + entry.entry_id.lower()
                used_paths = {view.get('path') for view in views}
                view_path = base
                suffix = 2
                while view_path in used_paths:
                    view_path = f'{base}-{suffix}'
                    suffix += 1
                views.append(phone_view(entry, view_path))
                await dashboard.async_save(config)
            hass.config_entries.async_update_entry(entry, data={**entry.data, 'managed_dashboard': path,
                                                                 'dashboard_owner': owner,
                                                                 'dashboard_title': initial_title,
                                                                 'dashboard_path': f'/{path}/{view_path}'})
        except Exception:
            if created and dashboards.get(path) is dashboard:
                await collection.async_delete_item(created['id'])
            raise


async def remove_dashboard_view(hass, entry):
    """Remove the generated view when the user permanently removes a phone."""
    path = entry.data.get('managed_dashboard')
    full_path = entry.data.get('dashboard_path', '')
    if not path or not full_path.startswith(f'/{path}/') or LOVELACE_DATA not in hass.data:
        return
    view_path = full_path[len(path) + 2:]
    base = 'phone-' + entry.entry_id.lower()
    if not re.fullmatch(rf'{re.escape(base)}(?:-(?:[2-9]|[1-9][0-9]+))?', view_path):
        return
    async with dashboard_lock(hass):
        dashboard = hass.data[LOVELACE_DATA].dashboards.get(path)
        if dashboard is None or dashboard.mode != 'storage':
            return
        try:
            config = await dashboard.async_load(False)
        except ConfigNotFound:
            return
        if hass.data[LOVELACE_DATA].dashboards.get(path) is not dashboard:
            return
        collection = dashboards_collection(hass)
        item = next((item for item in collection.async_items() if item['url_path'] == path), None)
        if item is None:
            return
        owner = entry.data.get('dashboard_owner')
        if not isinstance(config, dict) or config.get(DASHBOARD_OWNER) != owner:
            return
        views = config.get('views')
        if not isinstance(views, list):
            return
        matches = [view for view in views if isinstance(view, dict) and view.get('path') == view_path]
        if matches == [phone_view(entry, view_path)]:
            config = {**config, 'views': [view for view in views if view is not matches[0]]}
        elif views or not owner:
            return
        # Legacy dashboards have no creation token. Their exact generated phone
        # view is identifiable, but their URL alone cannot identify the dashboard.
        initial_title = entry.data.get('dashboard_title', DASHBOARD_SETTINGS['title'])
        if (owner and config == {DASHBOARD_OWNER: owner, 'views': []}
                and item == {'id': item['id'], 'url_path': path, **DASHBOARD_SETTINGS, 'title': initial_title}
                and not any(other.entry_id != entry.entry_id and other.data.get('managed_dashboard') == path
                            for other in hass.config_entries.async_entries(DOMAIN))):
            await collection.async_delete_item(item['id'])
        elif matches:
            await dashboard.async_save(config)
