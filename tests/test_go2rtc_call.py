"""Loopback tests for a doorbell calling existing virtual phone endpoints."""
import asyncio
from contextlib import AsyncExitStack

import pytest

from custom_components.kiosk_phone_intercom.bridge import Bridge
from custom_components.kiosk_phone_intercom.discovery import KioskDiscovery, Peer
from custom_components.kiosk_phone_intercom import go2rtc_call
from custom_components.kiosk_phone_intercom.go2rtc_call import Go2rtcBridge

KEY = 'test-go2rtc-loopback-key'


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.005)


class GateMedia:
    def __init__(self):
        self.started = asyncio.Event()
        self.closed = asyncio.Event()

    async def run(self, ws, connected):
        try:
            self.started.set()
            await asyncio.Future()
        finally:
            self.closed.set()


async def start_bridge(stack, bridge):
    await bridge.start()
    stack.push_async_callback(bridge.stop)
    return bridge


async def phone(stack, name, notifications, *, bridge_class=Bridge, **kwargs):
    async def notify(call):
        notifications.put_nowait((name, call))

    return await start_bridge(stack, bridge_class(KEY, '127.0.0.1', 0, name, name,
                                                  lambda *_: None, notify, **kwargs))


async def doorbell(stack, phones, media, targets=None, *, local_ip='127.0.0.1'):
    door = await start_bridge(stack, Go2rtcBridge(
        KEY, local_ip, 'go2rtc-front', 'Front Door', 'rtsp://127.0.0.1/gate',
        targets or [p.virtual_id for p in phones], media_factory=lambda: media,
    ))
    door.discovery = KioskDiscovery(None, door)
    for remote in phones:
        door.discovery.peers[remote.virtual_id] = Peer(
            remote.virtual_id, remote.virtual_id, remote.display_name,
            remote.local_ip, remote.port, False,
        )
    return door


async def test_rings_both_phones_and_opens_media_only_for_first_answer():
    notifications = asyncio.Queue()
    media = GateMedia()
    async with AsyncExitStack() as stack:
        one = await phone(stack, 'phone-one', notifications)
        two = await phone(stack, 'phone-two', notifications)
        door = await doorbell(stack, [one, two], media)
        assert door.ring()
        ring = await asyncio.wait_for(asyncio.gather(notifications.get(), notifications.get()), 2)
        assert {name for name, _ in ring} == {'phone-one', 'phone-two'}
        assert all(call.name == 'Front Door' for _, call in ring)
        assert len({call.call_id for _, call in ring}) == 2
        assert not media.started.is_set()
        await one.answer(object())
        await asyncio.wait_for(media.started.wait(), 2)
        await until(lambda: two.call is None)
        assert one.call is not None
        assert door.snapshot()['state'] == 'connecting'
        await one.end()
        await asyncio.wait_for(media.closed.wait(), 2)
        assert door.call is None


@pytest.mark.parametrize('hangup_by', ['phone', 'door'])
async def test_invite_answer_audio_and_hangup_use_selected_lan_address(hangup_by):
    notifications = asyncio.Queue()
    opened = asyncio.Queue()
    signals = asyncio.Queue()
    allow_media_close = asyncio.Event()

    class DelayedClose(GateMedia):
        async def run(self, ws, connected):
            self.started.set()
            try:
                await asyncio.Future()
            finally:
                await allow_media_close.wait()
                self.closed.set()

    class RecordingPhone(Bridge):
        async def audio(self, request):
            opened.put_nowait(request.remote)
            return await super().audio(request)

        async def signal(self, request):
            response = await super().signal(request)
            signals.put_nowait((request.remote, (await request.json())['action'], response.status))
            return response

    async with AsyncExitStack() as stack:
        remote = await phone(stack, 'phone-split', notifications, bridge_class=RecordingPhone)
        media = DelayedClose()
        door = await doorbell(stack, [remote], media, local_ip='127.0.0.2')
        stack.callback(allow_media_close.set)
        assert door.ring()
        async with asyncio.timeout(2):
            _, invite = await notifications.get()
            assert invite.address == door.local_ip  # Uses actual TCP source, not request JSON.
            await remote.answer(object())
            await media.started.wait()
            assert await opened.get() == door.local_ip
            if hangup_by == 'phone':
                allow_media_close.set()
                await remote.end()
            else:
                door.cancel()
                # Don't let EOF clear the phone's call before the signed
                # HTTP hangup reaches it, or the phone legitimately rejects it.
                await until(lambda: remote.call is None)
                allow_media_close.set()
                assert await signals.get() == (door.local_ip, 'hangup', 200)
            await media.closed.wait()
            await until(lambda: door.call is None and remote.call is None)


async def test_cancel_reaches_loser_after_late_invite_response():
    notifications = asyncio.Queue()
    media = GateMedia()
    release = asyncio.Event()
    cancelled = asyncio.Event()

    class SlowPhone(Bridge):
        async def incoming(self, request):
            response = await super().incoming(request)
            await release.wait()
            return response

        async def signal(self, request):
            response = await super().signal(request)
            if (await request.json())['action'] == 'cancel':
                cancelled.set()
            return response

    async with AsyncExitStack() as stack:
        one = await phone(stack, 'phone-one', notifications)
        slow = await phone(stack, 'phone-slow', notifications, bridge_class=SlowPhone)
        door = await doorbell(stack, [one, slow], media)
        stack.callback(release.set)
        assert door.ring()
        async with asyncio.timeout(2):
            ring = [await notifications.get(), await notifications.get()]
            assert {name for name, _ in ring} == {'phone-one', 'phone-slow'}
            await one.answer(object())
            await media.started.wait()
            assert door.call.caller_id == one.virtual_id
            assert slow.call is not None and not cancelled.is_set()
            release.set()
            await cancelled.wait()
            assert slow.call is None


async def test_competing_signed_answers_return_only_one_success():
    notifications = asyncio.Queue()
    media = GateMedia()
    async with AsyncExitStack() as stack:
        one = await phone(stack, 'phone-one', notifications)
        two = await phone(stack, 'phone-two', notifications)
        door = await doorbell(stack, [one, two], media)
        assert door.ring()
        async with asyncio.timeout(2):
            await notifications.get()
            await notifications.get()
            results = await asyncio.gather(one.answer(object()), two.answer(object()), return_exceptions=True)
            await media.started.wait()
            winning = [peer for peer, result in zip((one, two), results) if result is None]
            assert len(winning) == 1
            assert door.call.caller_id == winning[0].virtual_id
            await until(lambda: sum(peer.call is not None for peer in (one, two)) == 1)


async def test_dnd_busy_and_addressable_offline_retry_do_not_block_a_ready_target():
    notifications = asyncio.Queue()
    media = GateMedia()
    async with AsyncExitStack() as stack:
        quiet = await phone(stack, 'phone-dnd', notifications, do_not_disturb=lambda: True)
        busy = await phone(stack, 'phone-busy', notifications)
        ready = await phone(stack, 'phone-ready', notifications)
        offline = await phone(stack, 'phone-offline', notifications)
        caller = await phone(stack, 'phone-caller', notifications)
        await offline.stop()
        caller.discovery = KioskDiscovery(None, caller)
        caller.discovery.peers[busy.virtual_id] = Peer(
            busy.virtual_id, busy.virtual_id, busy.display_name, busy.local_ip, busy.port, False,
        )
        await caller.place_call(object(), busy.virtual_id)
        busy_name, busy_call = await asyncio.wait_for(notifications.get(), 2)
        assert busy_name == busy.virtual_id
        door = await doorbell(stack, [quiet, busy, ready, offline], media)
        assert door.ring()
        async with asyncio.timeout(2):
            name, _ = await notifications.get()
            assert name == ready.virtual_id
            await ready.answer(object())
            await media.started.wait()
            assert quiet.call is None and offline.call is None and busy.call is busy_call
            assert notifications.empty()


@pytest.mark.parametrize('phase', ['ringing', 'connecting'])
async def test_deadline_ends_selected_phase(monkeypatch, phase):
    monkeypatch.setattr(go2rtc_call, 'RING_TIMEOUT' if phase == 'ringing' else 'CONNECT_TIMEOUT', 0.2)
    notifications = asyncio.Queue()
    media = GateMedia()
    async with AsyncExitStack() as stack:
        remote = await phone(stack, 'phone-one', notifications)
        door = await doorbell(stack, [remote], media)
        assert door.ring()
        async with asyncio.timeout(2):
            await notifications.get()
            if phase == 'connecting':
                await remote.answer(object())
                await media.started.wait()
            await until(lambda: door.call is None and remote.call is None)
            if phase == 'ringing':
                assert not media.started.is_set()
                assert door.last_outcome == 'missed'
            else:
                await media.closed.wait()
                assert door.last_reason == 'Unable to connect audio'


async def test_next_answer_waits_for_previous_camera_teardown():
    notifications = asyncio.Queue()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    class SlowCleanup(GateMedia):
        async def run(self, ws, connected):
            self.started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                self.closed.set()

    previous, replacement = SlowCleanup(), GateMedia()
    async with AsyncExitStack() as stack:
        remote = await phone(stack, 'phone-one', notifications)
        door = await doorbell(stack, [remote], previous)
        stack.callback(release.set)
        assert door.ring()
        async with asyncio.timeout(2):
            await notifications.get()
            await remote.answer(object())
            await previous.started.wait()
            door.cancel()
            await cleaning.wait()
            await until(lambda: remote.call is None)
            door.media_factory = lambda: replacement
            assert door.ring()
            await notifications.get()
            await remote.answer(object())
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(replacement.started.wait(), 0.1)
            release.set()
            await replacement.started.wait()
            assert previous.closed.is_set()
            await door.stop()
            assert replacement.closed.is_set()
            assert remote.call is None
