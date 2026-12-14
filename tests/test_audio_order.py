"""Verify concurrent phone audio keeps order and respects PTT segments."""
import asyncio
import base64
from types import SimpleNamespace

from custom_components.kiosk_phone_intercom.bridge import AudioBudget, Bridge, Call


class SlowSocket:
    def __init__(self):
        self.frames = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def send_bytes(self, pcm):
        if not self.entered.is_set():
            self.entered.set()
            await self.release.wait()
        self.frames.append(pcm)

    async def send_json(self, obj):
        pass


async def test_concurrent_audio_is_sent_in_order():
    bridge = Bridge('secret', '127.0.0.1', 1234, 'phone', 'Phone', lambda *_: None, lambda *_: None)
    owner, socket = object(), SlowSocket()
    call = Call('id', 'kiosk', '127.0.0.1', 1234, 'Kiosk', '', state='in_call', owner=owner, socket=socket)
    call.outgoing_budget = AudioBudget();bridge.call = call
    await bridge.set_talk(owner, True, 11)
    tasks = [asyncio.create_task(bridge.send_pcm(owner, base64.b64encode(bytes([n, 0])).decode(), 11)) for n in range(6)]
    await socket.entered.wait();await asyncio.sleep(0)
    socket.release.set();await asyncio.gather(*tasks)
    assert socket.frames == [bytes([n, 0]) for n in range(6)]


async def test_release_and_next_segment_drop_old_waiting_audio():
    bridge = Bridge('secret', '127.0.0.1', 1234, 'phone', 'Phone', lambda *_: None, lambda *_: None)
    owner, socket = object(), SlowSocket()
    call = Call('id', 'kiosk', '127.0.0.1', 1234, 'Kiosk', '', state='in_call', owner=owner, socket=socket)
    call.outgoing_budget = AudioBudget();bridge.call = call
    await bridge.set_talk(owner, True, 1)
    first = asyncio.create_task(bridge.send_pcm(owner, 'AQA=', 1))
    await socket.entered.wait()
    delayed = asyncio.create_task(bridge.send_pcm(owner, 'AgA=', 1))
    await asyncio.sleep(0)
    release = asyncio.create_task(bridge.set_talk(owner, False, 2))
    await asyncio.sleep(0)
    socket.release.set()
    await asyncio.gather(first, delayed, release)
    await bridge.set_talk(owner, True, 3)
    await bridge.send_pcm(owner, 'AwA=', 1)
    await bridge.send_pcm(owner, 'BAA=', 3)
    assert socket.frames == [b'\x01\x00', b'\x04\x00']


async def test_server_limits_outstanding_audio():
    import pytest
    bridge = Bridge('secret', '127.0.0.1', 1234, 'phone', 'Phone', lambda *_: None, lambda *_: None)
    owner, socket = object(), SlowSocket()
    call = Call('id', 'kiosk', '127.0.0.1', 1234, 'Kiosk', '', state='in_call', owner=owner, socket=socket)
    call.outgoing_budget = AudioBudget();bridge.call = call
    await bridge.set_talk(owner, True, 1)
    tasks = [asyncio.create_task(bridge.send_pcm(owner, 'AQA=', 1)) for _ in range(12)]
    await socket.entered.wait();await asyncio.sleep(0)
    assert call.send_waiters == 12
    with pytest.raises(ValueError, match='queue is full'):
        await bridge.send_pcm(owner, 'AQA=', 1)
    socket.release.set();await asyncio.gather(*tasks)
    assert call.send_waiters == 0 and len(socket.frames) == 12


class HangingSocket:
    def __init__(self):
        self.closed = False

    async def send_bytes(self, pcm):
        await asyncio.Event().wait()

    async def send_json(self, obj):
        await asyncio.Event().wait()

    async def close(self):
        self.closed = True


async def test_audio_send_timeout_ends_call_instead_of_wedging_ptt(monkeypatch):
    from custom_components.kiosk_phone_intercom import bridge as bridge_module
    monkeypatch.setattr(bridge_module, 'AUDIO_IO_TIMEOUT', 0.05)
    bridge = Bridge('secret', '127.0.0.1', 1234, 'phone', 'Phone', lambda *_: None, lambda *_: None)
    owner, socket = object(), HangingSocket()
    call = Call('id', 'kiosk', '127.0.0.1', 1234, 'Kiosk', '', state='in_call', owner=owner, socket=socket)
    call.outgoing_budget = AudioBudget(); bridge.call = call
    call.talking = True
    import pytest
    with pytest.raises(ValueError, match='Audio connection lost'):
        await bridge.send_pcm(owner, 'AQA=', 0)
    for _ in range(100):
        if bridge.call is None:
            break
        await asyncio.sleep(.001)
    assert bridge.call is None and socket.closed
    assert bridge.snapshot()['reason'] == 'Audio connection lost'


async def test_talk_send_timeout_ends_call(monkeypatch):
    from custom_components.kiosk_phone_intercom import bridge as bridge_module
    monkeypatch.setattr(bridge_module, 'AUDIO_IO_TIMEOUT', 0.05)
    bridge = Bridge('secret', '127.0.0.1', 1234, 'phone', 'Phone', lambda *_: None, lambda *_: None)
    owner, socket = object(), HangingSocket()
    call = Call('id', 'kiosk', '127.0.0.1', 1234, 'Kiosk', '', state='in_call', owner=owner, socket=socket)
    call.outgoing_budget = AudioBudget(); bridge.call = call
    import pytest
    with pytest.raises(ValueError, match='Audio connection lost'):
        await bridge.set_talk(owner, False, 1)
    for _ in range(100):
        if bridge.call is None:
            break
        await asyncio.sleep(.001)
    assert bridge.call is None and socket.closed


async def test_stop_cancels_background_tasks(monkeypatch):
    from custom_components.kiosk_phone_intercom import bridge as bridge_module
    monkeypatch.setattr(bridge_module, 'AUDIO_IO_TIMEOUT', 0.05)
    bridge = Bridge('secret', '127.0.0.1', 1234, 'phone', 'Phone', lambda *_: None, lambda *_: None)
    delivered = []

    async def announce():
        await asyncio.sleep(60)
        delivered.append(True)

    task = bridge._spawn(announce())
    await bridge.stop()
    assert task.cancelled() and delivered == [] and bridge.background_tasks == set()
