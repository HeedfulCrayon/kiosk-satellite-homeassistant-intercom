"""Call-state tracking for automation entities.

The Bridge publishes a state snapshot on every transition; entities derive
their state (and lifecycle events) from snapshot diffs instead of polling.
Only phone state is exposed here: kiosk state already lives in the ESPHome
sensors/events upstream provides, so it is not mirrored.

Caller identity is deliberately not exposed: phone subscriptions are
restricted to the assigned user, but standard entities are readable by
every Home Assistant user who can read entities (including the built-in
Users and Read only groups) and are retained by Recorder. The entities
therefore carry only activity state, kind, direction, and the structured
termination outcome/reason.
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
    return {'kind': snapshot.get('kind', 'call'),
            'direction': snapshot.get('direction', 'incoming')}


class CallStateTracker:
    """Derive entity state and lifecycle events from Bridge snapshots."""

    def __init__(self, snapshot=None):
        self.snapshot = snapshot or {'state': 'idle'}
        self.last_reason = ''
        self.last_outcome = ''
        self.last_ended_at = None
        # Call ID whose announcement actually started (a listener
        # connected); announcement_ended only fires for that call.
        self._announcement_started_for = (
            self.snapshot.get('call_id')
            if self.snapshot.get('announcement_started') else None)

    @property
    def state(self):
        return self.snapshot.get('state', 'idle')

    def attributes(self):
        attrs = _attrs(self.snapshot) if self.state != 'idle' else {
            'kind': None, 'direction': None}
        attrs.update(last_reason=self.last_reason,
                     last_outcome=self.last_outcome,
                     last_ended_at=self.last_ended_at)
        return attrs

    def update(self, snapshot, now=None):
        """Apply a snapshot; return [(event_type, attributes), ...]."""
        previous, self.snapshot = self.snapshot, snapshot
        before, after = previous.get('state', 'idle'), self.state
        same_call = previous.get('call_id') == snapshot.get('call_id')
        if (before == after and same_call
                and bool(previous.get('announcement_started'))
                == bool(snapshot.get('announcement_started'))):
            return []
        events = []
        if after == 'ringing' and before != 'ringing':
            events.append(('ringing', _attrs(snapshot)))
        elif after in ('connecting', 'in_call') and before == 'ringing':
            events.append(('answered', _attrs(snapshot)))
        elif (after == 'in_call' and before != 'in_call'
                and snapshot.get('direction') == 'outgoing'
                and snapshot.get('kind') != 'broadcast'):
            events.append(('connected', _attrs(snapshot)))
        if (snapshot.get('kind') == 'broadcast'
                and snapshot.get('announcement_started')
                and self._announcement_started_for != snapshot.get('call_id')):
            # First listener connected; dialing alone does not start an
            # announcement, and a no-listener attempt emits nothing.
            self._announcement_started_for = snapshot.get('call_id')
            events.append(('announcement_started', _attrs(snapshot)))
        if after == 'idle' and before != 'idle':
            attrs = _attrs(previous)
            outcome = snapshot.get('outcome', '')
            self.last_reason = snapshot.get('reason', '')
            self.last_outcome = outcome
            self.last_ended_at = (now or datetime.now(timezone.utc)).isoformat()
            attrs['reason'] = self.last_reason
            attrs['outcome'] = outcome
            if previous.get('kind') == 'broadcast':
                if self._announcement_started_for == previous.get('call_id'):
                    events.append(('announcement_ended', attrs))
                self._announcement_started_for = None
            elif outcome in ('declined', 'missed', 'ended'):
                events.append((outcome, attrs))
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
