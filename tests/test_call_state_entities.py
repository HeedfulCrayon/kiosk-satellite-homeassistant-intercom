"""Call-state entities derive state/events from Bridge snapshots (#35)."""
from types import SimpleNamespace
from unittest.mock import Mock

from custom_components.kiosk_phone_intercom.binary_sensor import (
    InCallBinarySensor, RingingBinarySensor)
from custom_components.kiosk_phone_intercom.call_state import CallStateTracker
from custom_components.kiosk_phone_intercom.event import CallEventEntity
from custom_components.kiosk_phone_intercom.sensor import CallStateSensor


def snap(state, **kw):
    base = {'state': state, 'caller': 'Kitchen', 'caller_id': 'kiosk123',
            'call_id': 'call1', 'kind': 'call', 'direction': 'incoming',
            'reason': '', 'outcome': ''}
    base.update(kw)
    return base


def idle(outcome='ended', reason='Call ended'):
    return {'state': 'idle', 'caller': '', 'caller_id': '', 'call_id': '',
            'reason': reason, 'outcome': outcome}


IDLE = idle(outcome='', reason='')


def entity_for(cls):
    entry = SimpleNamespace(entry_id='phone-one', title='Phone',
                            data={'user_id': 'owner'}, options={})
    entity = cls(entry)
    entity.hass = SimpleNamespace(data={})
    entity.async_write_ha_state = Mock()
    return entity


def feed(entity, *snapshots):
    for snapshot in snapshots:
        entity._handle_snapshot(snapshot)


def test_incoming_ring_answer_end():
    tracker = CallStateTracker(IDLE)
    assert [e for e, _ in tracker.update(snap('ringing'))] == ['ringing']
    assert [e for e, _ in tracker.update(snap('connecting'))] == ['answered']
    assert tracker.update(snap('in_call')) == []
    events = tracker.update(idle())
    assert [e for e, _ in events] == ['ended']
    # Caller identity is never published on the entities.
    assert 'caller' not in events[0][1] and 'caller_id' not in events[0][1]
    attrs = tracker.attributes()
    assert not any('caller' in key for key in attrs)
    assert attrs['last_outcome'] == 'ended'
    assert attrs['last_ended_at'] is not None


def test_declined_and_missed_use_structured_outcome():
    tracker = CallStateTracker(IDLE)
    tracker.update(snap('ringing'))
    events = tracker.update(idle('declined', 'Call declined'))
    assert [e for e, _ in events] == ['declined']
    tracker.update(snap('ringing', call_id='call2'))
    events = tracker.update(idle('missed', 'No answer'))
    assert [e for e, _ in events] == ['missed']
    assert tracker.attributes()['last_reason'] == 'No answer'
    assert tracker.attributes()['last_outcome'] == 'missed'


def test_outgoing_declined_and_missed_from_calling():
    # Refusal/no-answer while dialing must not collapse to generic ended.
    tracker = CallStateTracker(IDLE)
    assert tracker.update(snap('calling', direction='outgoing')) == []
    events = tracker.update(idle('declined', 'Call declined'))
    assert [e for e, _ in events] == ['declined']
    tracker.update(snap('calling', direction='outgoing', call_id='call2'))
    events = tracker.update(idle('missed', 'No answer'))
    assert [e for e, _ in events] == ['missed']


def test_outgoing_call_and_broadcast():
    tracker = CallStateTracker(IDLE)
    assert tracker.update(snap('calling', direction='outgoing', caller='')) == []
    events = tracker.update(snap('in_call', direction='outgoing'))
    assert [e for e, _ in events] == ['connected']
    tracker.update(idle())
    # Incoming announcement: started only once the audio socket connects.
    assert tracker.update(snap('listening', kind='broadcast')) == []
    events = tracker.update(snap('listening', kind='broadcast',
                                 announcement_started=True))
    assert [e for e, _ in events] == ['announcement_started']
    events = tracker.update(idle('announcement_ended', 'Announcement ended'))
    assert [e for e, _ in events] == ['announcement_ended']


def test_outgoing_announcement_without_listeners_emits_nothing():
    tracker = CallStateTracker(IDLE)
    assert tracker.update(snap('calling', kind='broadcast',
                               direction='outgoing')) == []
    assert tracker.update(snap('connecting', kind='broadcast',
                               direction='outgoing')) == []
    events = tracker.update(idle('announcement_not_connected',
                                 'No devices accepted the announcement'))
    assert events == []
    assert tracker.attributes()['last_outcome'] == 'announcement_not_connected'


def test_outgoing_announcement_starts_on_first_listener():
    tracker = CallStateTracker(IDLE)
    assert tracker.update(snap('calling', kind='broadcast',
                               direction='outgoing')) == []
    events = tracker.update(snap('in_call', kind='broadcast',
                                 direction='outgoing',
                                 announcement_started=True))
    assert [e for e, _ in events] == ['announcement_started']
    # Recipients dropping/rejoining does not re-fire started.
    assert tracker.update(snap('connecting', kind='broadcast',
                               direction='outgoing',
                               announcement_started=True)) == []
    events = tracker.update(snap('ending', kind='broadcast',
                                 direction='outgoing',
                                 announcement_started=True))
    assert events == []
    events = tracker.update(idle('announcement_ended', 'Announcement ended'))
    assert [e for e, _ in events] == ['announcement_ended']


def test_dnd_refusal_never_rings():
    # A DND-refused invite never enters ringing; the bridge stays idle, so
    # no snapshot transition and no event.
    tracker = CallStateTracker(IDLE)
    assert tracker.update(dict(IDLE)) == []
    assert tracker.state == 'idle'


def test_binary_sensors_and_sensor_follow_snapshots():
    ringing, in_call, sensor = (entity_for(RingingBinarySensor),
                                entity_for(InCallBinarySensor),
                                entity_for(CallStateSensor))
    for entity in (ringing, in_call, sensor):
        feed(entity, snap('ringing'))
    assert ringing.is_on and not in_call.is_on
    assert sensor.native_value == 'ringing'
    for entity in (ringing, in_call, sensor):
        attrs = entity.extra_state_attributes
        assert not any('caller' in key for key in attrs), attrs
    assert sensor.extra_state_attributes['direction'] == 'incoming'
    for entity in (ringing, in_call, sensor):
        feed(entity, snap('in_call'))
    assert not ringing.is_on and in_call.is_on
    assert sensor.native_value == 'in_call'
    for entity in (ringing, in_call, sensor):
        feed(entity, idle())
    assert not ringing.is_on and not in_call.is_on
    assert sensor.native_value == 'idle'
    assert sensor.extra_state_attributes['last_outcome'] == 'ended'


def test_event_entity_fires_lifecycle():
    entity = entity_for(CallEventEntity)
    fired = []
    entity._trigger_event = lambda event_type, attrs=None: fired.append((event_type, attrs))
    feed(entity, snap('ringing'), snap('connecting'), snap('in_call'), idle())
    assert [event for event, _ in fired] == ['ringing', 'answered', 'ended']
    assert all('caller' not in attrs and 'caller_id' not in attrs
               for _, attrs in fired)


def test_unique_ids_and_device():
    entities = [entity_for(cls) for cls in
                (RingingBinarySensor, InCallBinarySensor, CallStateSensor, CallEventEntity)]
    assert len({e.unique_id for e in entities}) == 4
    assert all(e.device_info['identifiers'] == {('kiosk_phone_intercom', 'phone-one')}
               for e in entities)
