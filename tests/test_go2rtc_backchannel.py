"""Loopback tests for a call-scoped go2rtc speaker connection."""
import asyncio
import struct

import pytest

from custom_components.kiosk_phone_intercom.go2rtc_backchannel import Backchannel, BackchannelError


async def test_speaker_is_opened_only_on_start_and_closed_without_teardown():
    requests = []
    packet = asyncio.get_running_loop().create_future()
    closed = asyncio.Event()

    async def server(reader, writer):
        try:
            for expected in ('DESCRIBE', 'SETUP', 'PLAY'):
                raw = await reader.readuntil(b'\r\n\r\n')
                lines = raw.decode().split('\r\n')
                method = lines[0].split()[0]
                requests.append(method)
                assert method == expected
                cseq = next(line for line in lines if line.startswith('CSeq:'))
                body = b''
                extra = ''
                if method == 'DESCRIBE':
                    body = (b'v=0\r\nm=audio 0 RTP/AVP 97\r\na=recvonly\r\na=rtpmap:97 MPEG4-GENERIC/8000/1\r\na=control:trackID=0\r\n'
                            b'm=audio 0 RTP/AVP 0\r\na=sendonly\r\na=rtpmap:0 PCMA/8000\r\na=control:trackID=1\r\n')
                if method == 'SETUP':
                    assert 'trackID=1' in lines[0]
                    extra = 'Session: abc;timeout=60\r\nTransport: RTP/AVP/TCP;unicast;interleaved=4-5\r\n'
                if method == 'PLAY':
                    assert 'Session: abc' in lines
                writer.write((f'RTSP/1.0 200 OK\r\n{cseq}\r\n{extra}Content-Length: {len(body)}\r\n\r\n').encode() + body)
                await writer.drain()
            header = await reader.readexactly(4)
            marker, channel, length = struct.unpack('!BBH', header)
            assert marker == 36 and channel == 4
            packet.set_result(await reader.readexactly(length))
            assert await reader.read() == b''
            closed.set()
        finally:
            writer.close()
            await writer.wait_closed()

    listener = await asyncio.start_server(server, '127.0.0.1', 0)
    port = listener.sockets[0].getsockname()[1]
    speaker = Backchannel(f'rtsp://127.0.0.1:{port}/doorbell?audio&backchannel=1')
    assert requests == []
    try:
        await speaker.start()
        await speaker.send_g711(b'\xd5' * 160)
        data = await asyncio.wait_for(packet, 1)
        assert len(data) == 172 and data[1] == 0 and data[12:] == b'\xd5' * 160
        await speaker.close()
        await asyncio.wait_for(closed.wait(), 1)
        assert requests == ['DESCRIBE', 'SETUP', 'PLAY']
    finally:
        await speaker.close()
        listener.close()
        await listener.wait_closed()


async def test_cannot_send_before_play_is_acknowledged():
    play_received = asyncio.Event()
    release = asyncio.Event()

    async def server(reader, writer):
        try:
            for method in ('DESCRIBE', 'SETUP', 'PLAY'):
                request = await reader.readuntil(b'\r\n\r\n')
                cseq = next(line for line in request.decode().split('\r\n') if line.startswith('CSeq:'))
                body = b'm=audio 0 RTP/AVP 8\r\na=sendonly\r\na=rtpmap:8 PCMA/8000\r\na=control:trackID=1\r\n' if method == 'DESCRIBE' else b''
                extra = 'Session: abc\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n' if method == 'SETUP' else ''
                if method == 'PLAY':
                    play_received.set()
                    await release.wait()
                writer.write((f'RTSP/1.0 200 OK\r\n{cseq}\r\n{extra}Content-Length: {len(body)}\r\n\r\n').encode() + body)
                await writer.drain()
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()

    listener = await asyncio.start_server(server, '127.0.0.1', 0)
    channel = Backchannel(f'rtsp://127.0.0.1:{listener.sockets[0].getsockname()[1]}/doorbell')
    task = asyncio.create_task(channel.start())
    try:
        await asyncio.wait_for(play_received.wait(), 1)
        with pytest.raises(BackchannelError):
            await channel.send_g711(b'\xd5' * 160)
    finally:
        release.set()
        await task
        await channel.close()
        listener.close()
        await listener.wait_closed()


async def test_idle_options_preserve_negotiated_speaker_session_and_rtp_sequence():
    incoming = asyncio.Queue()
    closed = asyncio.Event()
    connections = []

    async def server(reader, writer):
        connections.append(writer)
        try:
            while True:
                # Mirror go2rtc's read deadline for each RTSP message or RTP packet.
                async with asyncio.timeout(1):
                    first = await reader.readexactly(4)
                    if first[0] == 36:
                        _, channel, length = struct.unpack('!BBH', first)
                        incoming.put_nowait((channel, await reader.readexactly(length)))
                        continue
                    request = first + await reader.readuntil(b'\r\n\r\n')
                line, *lines = request.decode().split('\r\n')
                method = line.split()[0]
                cseq = next(line for line in lines if line.startswith('CSeq:'))
                body = b''
                extra = ''
                if method == 'DESCRIBE':
                    body = b'm=audio 0 RTP/AVP 8\r\na=sendonly\r\na=rtpmap:8 PCMA/8000\r\na=control:trackID=1\r\n'
                if method == 'SETUP':
                    extra = 'Session: abc;timeout=1\r\nTransport: RTP/AVP/TCP;unicast;interleaved=4-5\r\n'
                if method == 'OPTIONS':
                    assert 'Session: abc' in lines
                    incoming.put_nowait((method, cseq))
                writer.write((f'RTSP/1.0 200 OK\r\n{cseq}\r\n{extra}Content-Length: {len(body)}\r\n\r\n').encode() + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, TimeoutError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            closed.set()

    listener = await asyncio.start_server(server, '127.0.0.1', 0)
    port = listener.sockets[0].getsockname()[1]
    speaker = Backchannel(f'rtsp://127.0.0.1:{port}/doorbell?audio&backchannel=1')
    watcher = None
    try:
        await speaker.start()
        watcher = asyncio.create_task(speaker.wait_disconnected())
        await speaker.send_g711(b'\xfa' * 160)
        channel, before = await asyncio.wait_for(incoming.get(), 1)
        assert channel == 4 and before[12:] == b'\xfa' * 160
        # Two idle keepalives plus elapsed time beyond the one-second deadline.
        start = asyncio.get_running_loop().time()
        assert await asyncio.wait_for(incoming.get(), 0.9) == ('OPTIONS', 'CSeq: 4')
        assert await asyncio.wait_for(incoming.get(), 0.9) == ('OPTIONS', 'CSeq: 5')
        await asyncio.sleep(max(0, start + 1.1 - asyncio.get_running_loop().time()))
        assert not watcher.done() and not closed.is_set()
        await speaker.send_g711(b'\x7a' * 160)
        channel, after = await asyncio.wait_for(incoming.get(), 0.3)
        assert channel == 4 and after[12:] == b'\x7a' * 160
        assert (int.from_bytes(after[2:4], 'big') - int.from_bytes(before[2:4], 'big')) % 65536 == 1
        assert before[8:12] == after[8:12] and len(connections) == 1
        await speaker.close()
        await asyncio.wait_for(watcher, 1)
        await asyncio.wait_for(closed.wait(), 1)
        assert incoming.empty()
    finally:
        await speaker.close()
        if watcher:
            await asyncio.gather(watcher, return_exceptions=True)
        listener.close()
        await listener.wait_closed()
