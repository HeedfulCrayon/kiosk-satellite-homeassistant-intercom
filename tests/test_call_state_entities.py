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
            'reason': ''}
    base.update(kw)
    return base


IDLE = {'state': 'idle', 'caller': '', 'caller_id': '', 'call_id': '', 'reason': ''}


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
    events = tracker.update({**IDLE, 'reason': 'Call ended'})
    assert [e for e, _ in events] == ['ended']
    assert events[0][1]['caller'] == 'Kitchen'
    assert tracker.attributes()['last_caller'] == 'Kitchen'
    assert tracker.attributes()['last_ended_at'] is not None


def test_declined_and_missed():
    tracker = CallStateTracker(IDLE)
    tracker.update(snap('ringing'))
    assert [e for e, _ in tracker.update({**IDLE, 'reason': 'Call declined'})] == ['declined']
    tracker.update(snap('ringing', call_id='call2'))
    assert [e for e, _ in tracker.update({**IDLE, 'reason': 'No answer'})] == ['missed']
    assert tracker.attributes()['last_reason'] == 'No answer'


def test_outgoing_call_and_broadcast():
    tracker = CallStateTracker(IDLE)
    assert tracker.update(snap('calling', direction='outgoing', caller='')) == []
    events = tracker.update(snap('in_call', direction='outgoing'))
    assert [e for e, _ in events] == ['connected']
    tracker.update(IDLE)
    events = tracker.update(snap('listening', kind='broadcast'))
    assert [e for e, _ in events] == ['announcement_started']
    events = tracker.update({**IDLE, 'reason': 'Announcement ended'})
    assert [e for e, _ in events] == ['announcement_ended']
    events = tracker.update(snap('calling', kind='broadcast', direction='outgoing'))
    assert [e for e, _ in events] == ['announcement_started']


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
    assert sensor.extra_state_attributes['caller'] == 'Kitchen'
    for entity in (ringing, in_call, sensor):
        feed(entity, snap('in_call'))
    assert not ringing.is_on and in_call.is_on
    assert sensor.native_value == 'in_call'
    for entity in (ringing, in_call, sensor):
        feed(entity, {**IDLE, 'reason': 'Call ended'})
    assert not ringing.is_on and not in_call.is_on
    assert sensor.native_value == 'idle'
    assert sensor.extra_state_attributes['last_caller'] == 'Kitchen'


def test_event_entity_fires_lifecycle():
    entity = entity_for(CallEventEntity)
    fired = []
    entity._trigger_event = lambda event_type, attrs=None: fired.append((event_type, attrs))
    feed(entity, snap('ringing'), snap('connecting'), snap('in_call'),
         {**IDLE, 'reason': 'Call ended'})
    assert [event for event, _ in fired] == ['ringing', 'answered', 'ended']
    assert fired[0][1]['caller_id'] == 'kiosk123'


def test_unique_ids_and_device():
    entities = [entity_for(cls) for cls in
                (RingingBinarySensor, InCallBinarySensor, CallStateSensor, CallEventEntity)]
    assert len({e.unique_id for e in entities}) == 4
    assert all(e.device_info['identifiers'] == {('kiosk_phone_intercom', 'phone-one')}
               for e in entities)
