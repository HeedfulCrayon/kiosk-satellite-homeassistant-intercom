"""Real FFmpeg and RTP over loopback; no camera or household Home Assistant."""
import asyncio
import secrets
import shutil
import struct
from contextlib import suppress

from aiohttp import ClientSession, web
import pytest

from custom_components.kiosk_phone_intercom.go2rtc_media import Go2rtcMedia


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='FFmpeg not installed')
@pytest.mark.parametrize('disconnects', ['peer', 'speaker'])
@pytest.mark.parametrize(('codec', 'silence', 'speech'), [('PCMA', 0xD5, 0xFA), ('PCMU', 0xFF, 0xCE)])
async def test_audio_relay_decodes_camera_mic_and_paces_speaker_rtp(disconnects, codec, silence, speech):
    uid = secrets.token_hex(4)
    loop = asyncio.get_running_loop()
    heard = loop.create_future()
    speaker_frames = asyncio.Queue()
    closed = {key: asyncio.Event() for key in ('mic', 'speaker')}
    connected = asyncio.Event()
    speaker_done = asyncio.Event()
    disconnect_speaker = asyncio.Event()

    async def rtsp(reader, writer):
        mode = None
        transmit = None
        try:
            while line := await reader.readuntil(b'\r\n\r\n'):
                lines = line.decode().split('\r\n')
                method, url, _ = lines[0].split()
                headers = dict(field.split(': ', 1) for field in lines[1:] if field)
                body = b''
                extra = ''
                if method == 'OPTIONS':
                    extra = 'Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n'
                if method == 'DESCRIBE':
                    mode = 'speaker' if '?audio&backchannel=1' in url else 'mic'
                    host = f'rtsp://127.0.0.1:{writer.get_extra_info("sockname")[1]}/{uid}'
                    extra = f'Content-Type: application/sdp\r\nContent-Base: {host}/\r\n'
                    direction = 'sendonly' if mode == 'speaker' else 'recvonly'
                    payload, encoding = (0, codec) if mode == 'speaker' else (8, 'PCMA')
                    body = (f'v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Loopback\r\n'
                            f't=0 0\r\na=control:*\r\nm=audio 0 RTP/AVP {payload}\r\n'
                            f'a={direction}\r\na=rtpmap:{payload} {encoding}/8000\r\na=control:trackID=0\r\n').encode()
                if method == 'SETUP':
                    extra = ('Session: 123456\r\n'
                             'Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n')
                if method == 'PLAY':
                    extra = 'Session: 123456\r\n'
                writer.write((f'RTSP/1.0 200 OK\r\nCSeq: {headers["CSeq"]}\r\n{extra}'
                              f'Content-Length: {len(body)}\r\n\r\n').encode() + body)
                await writer.drain()
                if method == 'PLAY':
                    break
            if mode == 'mic':
                async def send():
                    for i in range(400):
                        packet = struct.pack('!BBHII', 0x80, 8, i, i * 160, 1) + b'\x9a' * 160
                        writer.write(struct.pack('!BBH', 36, 0, len(packet)) + packet)
                        await writer.drain()
                        await asyncio.sleep(0.02)

                transmit = asyncio.create_task(send())
                await reader.read()
            else:
                while True:
                    marker, channel, size = struct.unpack('!BBH', await reader.readexactly(4))
                    assert (marker, channel) == (36, 0)
                    speaker_frames.put_nowait((loop.time(), await reader.readexactly(size)))
                    if speaker_frames.qsize() == 3:
                        speaker_done.set()
                        if disconnects == 'speaker':
                            await disconnect_speaker.wait()
                            break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if transmit:
                transmit.cancel()
                await asyncio.gather(transmit, return_exceptions=True)
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            if mode:
                closed[mode].set()

    async def peer(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        # PTT PCM can arrive in chunks that do not align to the 20 ms RTP frame.
        pcm = struct.pack('<960h', *([1000, -1000] * 160 + [1000] * 640))
        await ws.send_bytes(pcm[:318])
        await ws.send_bytes(pcm[318:])
        async for message in ws:
            if isinstance(message.data, bytes) and not heard.done():
                heard.set_result(message.data)
                await speaker_done.wait()
                if disconnects == 'peer':
                    break
                disconnect_speaker.set()
        await ws.close()
        return ws

    listener = await asyncio.start_server(rtsp, '127.0.0.1', 0)
    app = web.Application()
    app.router.add_get('/', peer)
    runner = web.AppRunner(app)
    await runner.setup()
    server = web.TCPSite(runner, '127.0.0.1', 0)
    await server.start()
    try:
        media = Go2rtcMedia(f'rtsp://127.0.0.1:{listener.sockets[0].getsockname()[1]}/{uid}')
        async with ClientSession() as client:
            async with client.ws_connect(f'http://127.0.0.1:{server._server.sockets[0].getsockname()[1]}') as ws:
                async with asyncio.timeout(2):
                    await media.run(ws, connected.set)
                    samples = struct.unpack('<1280h', await heard)
                    assert connected.is_set() and max(samples) > 1000
                    first, second, third = [await speaker_frames.get() for _ in range(3)]
                    assert first[1][1] == 0 and first[1][12:] == bytes([silence]) * 160
                    assert second[1][12:] == third[1][12:] == bytes([speech]) * 160
                    assert (int.from_bytes(third[1][4:8], 'big')
                            - int.from_bytes(second[1][4:8], 'big')) % 2**32 == 160
                    assert third[0] - first[0] >= 0.03
                    await asyncio.gather(*(event.wait() for event in closed.values()))
    finally:
        listener.close()
        await listener.wait_closed()
        await runner.cleanup()
