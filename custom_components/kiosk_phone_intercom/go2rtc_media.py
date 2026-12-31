"""Call-scoped duplex audio: go2rtc RTSP and the kiosk PCM WebSocket."""

import asyncio
from contextlib import suppress
import json
import struct

from aiohttp import WSMsgType

from .bridge import AUDIO_IO_TIMEOUT, MAX_PCM, AudioBudget
from .go2rtc_backchannel import Backchannel

PCM_FRAME = 640  # 20 ms of little-endian 16 kHz mono signed PCM.
KIOSK_FRAME = PCM_FRAME * 4  # The kiosk's usual 80 ms audio frame.
FRAME_SECONDS = 0.020
MAX_QUEUED = 10  # Bound speaker latency when a peer sends a burst.
_PCM = struct.Struct('<320h')


def _alaw(sample):
    positive = sample >= 0
    magnitude = sample if positive else -sample - 1
    if magnitude < 256:
        code = magnitude >> 4
    else:
        exponent = magnitude.bit_length() - 8
        code = (exponent << 4) | ((magnitude >> (exponent + 3)) & 15)
    return code ^ (0xD5 if positive else 0x55)


def _mulaw(sample):
    biased = min(abs(sample), 32635) + 132
    exponent = biased.bit_length() - 8
    code = (exponent << 4) | ((biased >> (exponent + 3)) & 15)
    return code ^ (0xFF if sample >= 0 else 0x7F)


def _speaker_frame(pcm, codec):
    samples = _PCM.unpack(pcm)
    encode = _alaw if codec == 'PCMA' else _mulaw
    # A two-tap box filter before decimating from 16 kHz to 8 kHz.
    return bytes(encode((a + b) // 2) for a, b in zip(samples[::2], samples[1::2]))


class Go2rtcMedia:
    """One media scope; owns the speaker socket and a microphone decoder."""

    def __init__(self, url, *, ffmpeg='ffmpeg'):
        self.url = url
        self.ffmpeg = ffmpeg
        self.speaker = Backchannel(url + '?audio&backchannel=1')
        self.queue = asyncio.Queue(maxsize=MAX_QUEUED)

    async def run(self, ws, connected):
        # Start observing the kiosk disconnect immediately, including whilst
        # RTSP or FFmpeg startup is waiting. Every exit cancels both directions.
        tasks = [asyncio.create_task(self._read_peer(ws)),
                 asyncio.create_task(self._relay(ws, connected))]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, self.speaker.close(), return_exceptions=True)

    async def _read_peer(self, ws):
        buffer = bytearray()
        budget = AudioBudget()
        async for message in ws:
            if message.type == WSMsgType.BINARY:
                pcm = message.data
                if not 0 < len(pcm) <= MAX_PCM or len(pcm) % 2 or not budget.allow(len(pcm)):
                    raise ValueError('Invalid or excessive intercom PCM')
                buffer.extend(pcm)
                complete = len(buffer) // PCM_FRAME * PCM_FRAME
                for offset in range(0, complete, PCM_FRAME):
                    if self.queue.full():
                        self.queue.get_nowait()  # Prefer current speech over stale queued data.
                    self.queue.put_nowait(bytes(buffer[offset:offset + PCM_FRAME]))
                del buffer[:complete]
            elif message.type == WSMsgType.TEXT:
                try:
                    control = json.loads(message.data)
                except ValueError:
                    continue
                if isinstance(control, dict) and control.get('type') == 'end':
                    return
            elif message.type == WSMsgType.ERROR:
                raise ConnectionError('Kiosk audio socket disconnected')

    async def _relay(self, ws, connected):
        await self.speaker.start()
        tasks = [asyncio.create_task(self._play_speaker()),
                 asyncio.create_task(self._read_microphone(ws, connected)),
                 asyncio.create_task(self.speaker.wait_disconnected())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _play_speaker(self):
        loop = asyncio.get_running_loop()
        deadline = loop.time()
        while True:
            pcm = await self.queue.get()
            if (delay := deadline - loop.time()) > 0:
                await asyncio.sleep(delay)
            deadline = loop.time() + FRAME_SECONDS
            await self.speaker.send_g711(_speaker_frame(pcm, self.speaker.codec))

    async def _read_microphone(self, ws, connected):
        # Argument vector only. Read just the audio track over TCP and do not
        # request an ONVIF backchannel on this second RTSP connection.
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            self.ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-protocol_whitelist', 'rtsp,tcp', '-rtsp_transport', 'tcp',
            '-allowed_media_types', 'audio', '-timeout', '5000000',
            '-analyzeduration', '100000', '-probesize', '8192', '-i', self.url,
            '-map', '0:a:0', '-vn', '-sn', '-dn', '-ac', '1', '-ar', '16000',
            '-c:a', 'pcm_s16le', '-f', 's16le', '-flush_packets', '1', 'pipe:1',
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        ))
        try:
            process = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            # Reap a process launched just as the call closed.
            with suppress(OSError):
                await _stop_decoder(await spawn)
            raise
        try:
            first_frame = True
            stdout = process.stdout
            assert stdout is not None  # Created with stdout=PIPE above.
            while True:
                async with asyncio.timeout(8):
                    pcm = await stdout.readexactly(KIOSK_FRAME)
                async with asyncio.timeout(AUDIO_IO_TIMEOUT):
                    if first_frame:
                        await ws.send_json({'type': 'talk', 'on': True})
                        connected()
                        first_frame = False
                    await ws.send_bytes(pcm)
        except asyncio.IncompleteReadError:
            return
        finally:
            await _stop_decoder(process)


async def _stop_decoder(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
    # Drain the redirected output before waiting, or a full pipe can delay
    # asyncio's subprocess transport shutdown even after the signal landed.
    try:
        async with asyncio.timeout(0.4):
            await process.communicate()
    except TimeoutError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
