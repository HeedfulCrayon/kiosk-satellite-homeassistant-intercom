"""Backchannel connection lifecycle races."""
import asyncio
from unittest.mock import patch

from custom_components.kiosk_phone_intercom.go2rtc_backchannel import Backchannel, BackchannelError


async def test_close_during_connect_never_leaves_late_socket_open():
    started = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    class Writer:
        def close(self):
            closed.set()
        async def wait_closed(self):
            pass
        def write(self, data):
            pass
        async def drain(self):
            pass

    async def connect(*args, **kwargs):
        started.set()
        await release.wait()
        return asyncio.StreamReader(), Writer()

    with patch('asyncio.open_connection', connect):
        channel = Backchannel('rtsp://127.0.0.1/doorbell?audio&backchannel=1')
        task = asyncio.create_task(channel.start())
        await started.wait()
        await channel.close()
        release.set()
        await asyncio.wait_for(closed.wait(), 0.5)
        try:
            await asyncio.wait_for(task, 0.5)
        except (BackchannelError, ConnectionError, asyncio.CancelledError):
            pass
        assert task.done()
