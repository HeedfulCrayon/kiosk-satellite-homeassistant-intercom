"""Lifecycle of the periodic virtual-phone multicast announcement."""
import asyncio
from unittest.mock import Mock, call, patch

from custom_components.kiosk_phone_intercom import mdns


async def test_announcements_resume_after_temporary_network_error(monkeypatch):
    announcer = mdns.Announcer('127.0.0.1', b'hello', b'goodbye')
    monkeypatch.setattr(mdns, 'ANNOUNCE_INTERVAL', 0.01)
    recovered = asyncio.Event()
    sock = Mock()

    def sendto(packet, group):
        if sock.sendto.call_count == 1:
            raise OSError('Network is unreachable')
        if packet == b'hello':
            recovered.set()

    sock.sendto.side_effect = sendto
    with patch.object(mdns.socket, 'socket', return_value=sock):
        await announcer.start()
    try:
        await asyncio.wait_for(recovered.wait(), 1)
    finally:
        await announcer.stop()
    assert sock.sendto.call_args_list[:2] == [call(b'hello', mdns.GROUP)] * 2
    assert sock.sendto.call_args == call(b'goodbye', mdns.GROUP)
    sock.close.assert_called_once_with()


async def test_stop_releases_socket_after_announcer_task_failure():
    announcer = mdns.Announcer('127.0.0.1', b'hello', b'goodbye')
    sock = Mock()
    sock.sendto.side_effect = [RuntimeError('unexpected task failure'), OSError('Network is down')]
    with patch.object(mdns.socket, 'socket', return_value=sock):
        await announcer.start()
    await asyncio.sleep(0)
    assert announcer.task.done()
    await announcer.stop()
    assert sock.sendto.call_args == call(b'goodbye', mdns.GROUP)
    sock.close.assert_called_once_with()
