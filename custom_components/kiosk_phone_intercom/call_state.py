"""Call-state tracking for automation entities.

The Bridge publishes a state snapshot on every transition; entities derive
their state (and lifecycle events) from snapshot diffs instead of polling.
Only phone state is exposed here: kiosk state already lives in the ESPHome
sensors/events upstream provides, so it is not mirrored.
"""
from datetime import datetime, timezone

from homeassistant.core import callback
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .notification_settings import device_info

CALL_STATES = ['idle', 'ringing', 'calling', 'connecting', 'in_call',
               'listening', 'ending']
EVENT_TYPES = ['ringing', 'answered', 'connected', 'declined', 'missed',
               'ended', 'announcement_started', 'announcement_ended']


def _attrs(snapshot):
    return {'caller': snapshot.get('caller', ''),
            'caller_id': snapshot.get('caller_id', ''),
            'kind': snapshot.get('kind', 'call'),
            'direction': snapshot.get('direction', 'incoming')}


class CallStateTracker:
    """Derive entity state and lifecycle events from Bridge snapshots."""

    def __init__(self, snapshot=None):
        self.snapshot = snapshot or {'state': 'idle'}
        self.last_caller = ''
        self.last_caller_id = ''
        self.last_reason = ''
        self.last_ended_at = None

    @property
    def state(self):
        return self.snapshot.get('state', 'idle')

    def attributes(self):
        attrs = _attrs(self.snapshot) if self.state != 'idle' else {
            'caller': '', 'caller_id': '', 'kind': None, 'direction': None}
        attrs.update(last_caller=self.last_caller,
                     last_caller_id=self.last_caller_id,
                     last_reason=self.last_reason,
                     last_ended_at=self.last_ended_at)
        return attrs

    def update(self, snapshot, now=None):
        """Apply a snapshot; return [(event_type, attributes), ...]."""
        previous, self.snapshot = self.snapshot, snapshot
        before, after = previous.get('state', 'idle'), self.state
        if before == after and previous.get('call_id') == snapshot.get('call_id'):
            return []
        events = []
        if after == 'ringing':
            events.append(('ringing', _attrs(snapshot)))
        elif after == 'listening':
            events.append(('announcement_started', _attrs(snapshot)))
        elif after == 'calling' and snapshot.get('kind') == 'broadcast':
            events.append(('announcement_started', _attrs(snapshot)))
        elif after in ('connecting', 'in_call') and before == 'ringing':
            events.append(('answered', _attrs(snapshot)))
        elif after == 'in_call' and snapshot.get('direction') == 'outgoing':
            if snapshot.get('kind') != 'broadcast':
                events.append(('connected', _attrs(snapshot)))
        if after == 'idle' and before != 'idle':
            attrs = _attrs(previous)
            reason = snapshot.get('reason', '')
            self.last_caller = previous.get('caller', '')
            self.last_caller_id = previous.get('caller_id', '')
            self.last_reason = reason
            self.last_ended_at = (now or datetime.now(timezone.utc)).isoformat()
            attrs['reason'] = reason
            if previous.get('kind') == 'broadcast':
                events.append(('announcement_ended', attrs))
            elif before == 'ringing' and reason == 'Call declined':
                events.append(('declined', attrs))
            elif before == 'ringing' and reason == 'No answer':
                events.append(('missed', attrs))
            else:
                events.append(('ended', attrs))
        return events


class CallStateEntity(Entity):
    """Base for read-only phone call-state entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _key = ''

    def __init__(self, entry):
        self.entry = entry
        self._attr_unique_id = f'{entry.entry_id}_{self._key}'
        self._attr_translation_key = self._key
        self._attr_device_info = device_info(entry)
        self.tracker = CallStateTracker()

    @callback
    def _handle_snapshot(self, snapshot):
        self.tracker.update(snapshot)
        self.async_write_ha_state()

    async def async_added_to_hass(self):
        active = self.hass.data.get(DOMAIN, {}).get('entries', {}).get(self.entry.entry_id)
        if active:
            # Reflect current state without firing lifecycle events for it.
            self.tracker = CallStateTracker(active['bridge'].snapshot())
            active.setdefault('state_listeners', set()).add(self._handle_snapshot)

    async def async_will_remove_from_hass(self):
        active = self.hass.data.get(DOMAIN, {}).get('entries', {}).get(self.entry.entry_id)
        if active:
            active.get('state_listeners', set()).discard(self._handle_snapshot)
