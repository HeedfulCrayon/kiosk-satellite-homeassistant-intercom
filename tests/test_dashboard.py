"""Shared dashboard provisioning and migration."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.kiosk_phone_intercom.dashboard import DASHBOARD_OWNER, ensure_dashboard, remove_dashboard_view
from homeassistant.components.lovelace.const import LOVELACE_DATA


class Dashboard:
    mode = 'storage'

    def __init__(self, config=None):
        self.config = config or {'views': []}
    async def async_load(self, force): return deepcopy(self.config)
    async def async_save(self, config): self.config = deepcopy(config)


class Collection:
    def __init__(self, dashboards):
        self.dashboards = dashboards
        self.items = []
    def async_items(self): return self.items
    async def async_create_item(self, data):
        item = {'id': data['url_path'], **data}
        self.items.append(item)
        self.dashboards[item['url_path']] = Dashboard()
        return item
    async def async_delete_item(self, item_id):
        self.items = [item for item in self.items if item['id'] != item_id]
        self.dashboards.pop(item_id)


def make_env():
    dashboards = {}
    collection = Collection(dashboards)
    entries = []
    def update(entry, data): entry.data = data
    hass = SimpleNamespace(data={LOVELACE_DATA: SimpleNamespace(dashboards=dashboards)},
                           config_entries=SimpleNamespace(async_entries=lambda domain: entries, async_update_entry=update))
    return hass, collection, dashboards, entries


def entry(entry_id, user, name, **data):
    return SimpleNamespace(entry_id=entry_id, data={'user_id': user, 'display_name': name, **data})


async def test_shared_dashboard_concurrent_creation_preserves_edits():
    hass, collection, dashboards, entries = make_env()
    first = entry('ABC', 'user-a', 'Alice'); second = entry('DEF', 'user-b', 'Bob')
    entries.extend([first, second])
    with patch('custom_components.kiosk_phone_intercom.dashboard.ensure_resource', new_callable=AsyncMock), \
         patch('custom_components.kiosk_phone_intercom.dashboard.dashboards_collection', return_value=collection), \
         patch('custom_components.kiosk_phone_intercom.dashboard.frontend.async_panel_exists', return_value=False):
        await asyncio.gather(ensure_dashboard(hass, first), ensure_dashboard(hass, second))
        assert len(collection.items) == 1
        assert first.data['managed_dashboard'] == second.data['managed_dashboard']
        dashboard = dashboards[first.data['managed_dashboard']]
        views = dashboard.config['views']
        assert [view['visible'] for view in views] == [[{'user': 'user-a'}], [{'user': 'user-b'}]]
        assert views[0]['cards'][0]['entry_id'] == 'ABC' and views[1]['cards'][0]['entry_id'] == 'DEF'
        assert first.data['dashboard_path'] != second.data['dashboard_path']
        views[0]['title'] = 'Edited'
        await ensure_dashboard(hass, first)
        assert dashboard.config['views'][0]['title'] == 'Edited'
        assert len(dashboard.config['views']) == 2


async def test_migrates_separate_dashboards_without_deleting_or_modifying_original():
    hass, collection, dashboards, entries = make_env()
    dashboards['first'] = Dashboard({'views': [{'title': 'Original', 'path': 'call', 'cards': []}]})
    dashboards['second'] = Dashboard({'views': [{'title': 'My edits', 'path': 'call', 'cards': []}]})
    first = entry('one', 'a', 'First', managed_dashboard='first', dashboard_path='/first/call')
    second = entry('two', 'b', 'Second', managed_dashboard='second', dashboard_path='/second/call')
    entries.extend([first, second])
    with patch('custom_components.kiosk_phone_intercom.dashboard.ensure_resource', new_callable=AsyncMock), \
         patch('custom_components.kiosk_phone_intercom.dashboard.dashboards_collection', return_value=collection):
        await ensure_dashboard(hass, second)
    assert second.data['managed_dashboard'] == 'first'
    assert dashboards['second'].config['views'][0]['title'] == 'My edits'
    assert dashboards['first'].config['views'][0]['title'] == 'Original'
    assert dashboards['first'].config['views'][1]['visible'] == [{'user': 'b'}]


@pytest.fixture
async def managed_phone(monkeypatch, request):
    hass, collection, dashboards, entries = make_env()
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.dashboard.ensure_resource', AsyncMock())
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.dashboard.dashboards_collection', lambda hass: collection)
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.dashboard.frontend.async_panel_exists', lambda hass, path: False)
    phone = entry('ABC', 'user-a', 'Alice')
    entries.append(phone)
    await ensure_dashboard(hass, phone, title=getattr(request, 'param', None))
    return hass, phone, dashboards[phone.data['managed_dashboard']], collection


@pytest.mark.parametrize('managed_phone', [None, 'Interphone téléphonique'], indirect=True)
async def test_remove_only_phone_view_then_last_generated_dashboard(managed_phone):
    hass, first, dashboard, collection = managed_phone
    second = entry('DEF', 'user-b', 'Bob')
    entries = hass.config_entries.async_entries('kiosk_phone_intercom')
    entries.append(second)
    await ensure_dashboard(hass, second)
    entries.remove(first)
    await remove_dashboard_view(hass, first)
    assert [v['title'] for v in dashboard.config['views']] == ['Bob']
    entries.remove(second)
    await remove_dashboard_view(hass, second)
    assert not collection.items
    await remove_dashboard_view(hass, second)  # Repeated removal is harmless.


@pytest.mark.parametrize('change', ['edited_view', 'extra_view', 'config', 'settings', 'replaced', 'legacy'])
async def test_preserve_user_and_legacy_dashboards(managed_phone, change):
    hass, phone, dashboard, collection = managed_phone
    config = dashboard.config
    if change == 'edited_view':
        config['views'][0]['cards'].append({'type': 'markdown', 'content': 'My custom card'})
    elif change == 'extra_view':
        config['views'].append({'title': 'House', 'cards': []})
    elif change == 'config':
        config['title'] = 'My dashboard'
    elif change == 'settings':
        collection.items[0]['title'] = 'My sidebar title'
    elif change == 'replaced':
        # A newly created dashboard can reuse both the URL and the collection ID.
        del config[DASHBOARD_OWNER]
    elif change == 'legacy':
        del config[DASHBOARD_OWNER]
        del phone.data['dashboard_owner']
    expected = deepcopy(config)
    if change not in ('edited_view', 'replaced'):
        expected['views'].pop(0)
    await remove_dashboard_view(hass, phone)
    assert len(collection.items) == 1
    assert dashboard.config == expected


async def test_add_phone_after_dashboard_edit_removes_marker(managed_phone):
    hass, first, dashboard, _ = managed_phone
    del dashboard.config[DASHBOARD_OWNER]
    dashboard.config['views'][0]['title'] = 'My phone'
    second = entry('DEF', 'user-b', 'Bob')
    hass.config_entries.async_entries('kiosk_phone_intercom').append(second)
    await ensure_dashboard(hass, second)
    assert [view['title'] for view in dashboard.config['views']] == ['My phone', 'Bob']
    assert second.data['dashboard_owner'] == first.data['dashboard_owner']
    await remove_dashboard_view(hass, second)
    assert len(dashboard.config['views']) == 2


async def test_dashboard_replaced_while_reading_config(managed_phone, monkeypatch):
    hass, phone, dashboard, collection = managed_phone
    started, resume = asyncio.Event(), asyncio.Event()

    async def cold_load(force):
        started.set()
        await resume.wait()
        return dashboard.config

    monkeypatch.setattr(dashboard, 'async_load', cold_load)
    removal = asyncio.create_task(remove_dashboard_view(hass, phone))
    await started.wait()
    original = collection.items[0]
    await collection.async_delete_item(original['id'])
    await collection.async_create_item(original)
    resume.set()
    await removal
    assert len(collection.items) == 1
    assert collection.dashboards[original['url_path']] is not dashboard
