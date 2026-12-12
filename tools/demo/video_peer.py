"""A protocol-level kiosk simulator for the local video walkthrough."""
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import re
import secrets
import struct

from aiohttp import ClientSession, TCPConnector, WSMsgType, web


class VideoPeer:
    def __init__(self, key, kiosk_id, name, ip, port):
        from custom_components.kiosk_phone_intercom.auth import TokenVerifier

        self.key, self.id, self.name, self.ip, self.port = key, kiosk_id, name, ip, port
        self.verify = TokenVerifier(key).verify
        self.answer = asyncio.Event()
        self.hung_up = asyncio.Event()
        self.video_open = asyncio.Event()
        self.voice_pcm = asyncio.Event()
        self.frames = []
        self.camera = False
        self.call = None
        self.phone = None
        self.outgoing_socket = None
        self.pattern = ()

    def routes(self, app):
        app.router.add_post('/api/intercom/call', self.invite)
        app.router.add_post('/api/intercom/call/{call}', self.signal)
        app.router.add_get('/api/intercom/audio/{call}', self.audio)
        app.router.add_get('/api/intercom/video/{call}', self.video)

    def token(self):
        from custom_components.kiosk_phone_intercom.auth import issue

        return issue(self.key, self.call, self.id, secrets.token_urlsafe(12))

    def headers(self):
        return {'Authorization': 'Bearer ' + self.token()}

    def check(self, request, call, phone, *, socket=False):
        token = request.query.get('token', '') if socket else request.headers.get('Authorization', '').removeprefix('Bearer ')
        if not self.verify(token, call, phone):
            raise web.HTTPForbidden()

    def reset(self, call, phone, address):
        self.call, self.phone = call, phone
        self.answer.clear()
        self.hung_up.clear()
        self.video_open.clear()
        self.voice_pcm.clear()
        self.frames.clear()
        self.camera = False
        self.url = 'http://' + address + '/api/intercom'

    def client(self):
        # Both endpoints are in the same local namespace. Select the simulated
        # kiosk source address so the bridge does its real peer-IP check.
        return ClientSession(connector=TCPConnector(local_addr=(self.ip, 0)))

    async def invite(self, request):
        body = await request.json()
        incoming = body['from']
        self.check(request, body['call'], incoming['id'])
        assert body['kind'] == 'call' and body['video'] == {'camera': False}
        self.reset(body['call'], incoming['id'], f'{incoming["address"]}:{incoming["port"]}')
        return web.json_response({'status': 'ringing', 'video': True})

    async def signal(self, request):
        self.check_current(request)
        action = (await request.json())['action']
        if action == 'answer':
            self.answer.set()
        elif action in {'hangup', 'cancel', 'decline', 'missed'}:
            self.hung_up.set()
        return web.json_response({'ok': True})

    def check_current(self, request, *, socket=False):
        if not self.call or request.match_info['call'] != self.call:
            raise web.HTTPForbidden()
        self.check(request, self.call, self.phone, socket=socket)

    async def audio(self, request):
        self.check_current(request, socket=True)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            if message.type == WSMsgType.BINARY and any(message.data):
                self.voice_pcm.set()
        return ws

    async def video(self, request):
        self.check_current(request, socket=True)
        ws = web.WebSocketResponse(max_msg_size=256 * 1024)
        await ws.prepare(request)
        self.outgoing_socket = ws
        try:
            await self.exchange(ws)
        finally:
            if self.outgoing_socket is ws:
                self.outgoing_socket = None
        return ws

    @asynccontextmanager
    async def outgoing_camera(self):
        ws = self.outgoing_socket
        assert ws is not None
        await ws.send_json({'type': 'camera', 'on': True})
        pattern = asyncio.create_task(self.show_pattern(ws))
        try:
            yield
        finally:
            pattern.cancel()
            with suppress(asyncio.CancelledError):
                await pattern
            if not ws.closed:
                await ws.send_json({'type': 'camera', 'on': False})

    async def exchange(self, ws):
        self.video_open.set()
        count = 0
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                if len(self.frames) < 90:
                    self.frames.append(msg.data)
                count += 1
                await ws.send_json({'type': 'ack', 'n': count})
            elif msg.type == WSMsgType.TEXT:
                event = json.loads(msg.data)
                if event.get('type') == 'camera':
                    self.camera = event['on']

    async def answer_outgoing(self):
        async with self.client() as client, client.post(self.url + '/call/' + self.call,
                headers=self.headers(), json={'action': 'answer'}) as response:
            assert response.status == 200

    @asynccontextmanager
    async def ring_phone(self, bridge):
        self.reset('demo-' + secrets.token_hex(8), bridge.virtual_id, f'{bridge.local_ip}:{bridge.port}')
        async with self.client() as client:
            async with client.post(self.url + '/call', headers=self.headers(), json={
                'call': self.call, 'kind': 'call', 'video': {'camera': True},
                'from': {'id': self.id, 'name': self.name, 'port': self.port},
            }) as response:
                assert response.status == 200 and await response.json() == {'status': 'ringing', 'video': True}
            async with client.ws_connect(self.url + '/video/' + self.call, params={'token': self.token()}) as video:
                await video.send_json({'type': 'camera', 'on': True})
                async with asyncio.TaskGroup() as tasks:
                    receiver = tasks.create_task(self.exchange(video))
                    picture = tasks.create_task(self.show_pattern(video))
                    try:
                        yield client
                    finally:
                        picture.cancel()
                        receiver.cancel()

    @asynccontextmanager
    async def connect_incoming_audio(self, client):
        await asyncio.wait_for(self.answer.wait(), 7)
        async with client.ws_connect(self.url + '/audio/' + self.call, params={'token': self.token()}) as audio:
            assert await asyncio.wait_for(audio.receive_json(), 4) == {'type': 'talk', 'on': False}
            yield audio

    async def show_pattern(self, ws):
        from itertools import cycle

        assert self.pattern, 'generate the synthetic H.264 picture before dialing'
        for index, (key, data) in enumerate(cycle(self.pattern)):
            await ws.send_bytes(struct.pack('>BHHI', key, 480, 270, index * 100) + data)
            await asyncio.sleep(.1)

    async def make_pattern(self):
        coded = await self.ffmpeg('-f', 'lavfi', '-i', 'testsrc2=size=480x270:rate=10',
            '-frames:v', '20', '-c:v', 'libx264', '-profile:v', 'baseline', '-tune', 'zerolatency',
            '-x264-params', 'aud=1:keyint=10:scenecut=0', '-f', 'h264', 'pipe:1')
        offsets = [match.start() for match in re.finditer(rb'\x00\x00\x00\x01\x09', coded)] + [len(coded)]
        assert len(offsets) == 21
        self.pattern = tuple((bool(re.search(rb'\x00\x00\x01\x67', data)), data)
                             for a, b in zip(offsets, offsets[1:]) if (data := coded[a:b]))
        assert self.pattern[0][0] and self.pattern[10][0]

    async def verify_phone_frame(self):
        async with asyncio.timeout(9):
            while not any(packet[0] & 1 for packet in self.frames):
                await asyncio.sleep(.05)
        frame = next(frame for frame in self.frames if frame[0] & 1)
        _, width, height, _ = struct.unpack('>BHHI', frame[:9])
        pixels = await self.ffmpeg('-f', 'h264', '-i', 'pipe:0', '-frames:v', '1', '-pix_fmt', 'rgb24',
                                   '-f', 'rawvideo', 'pipe:1', data=frame[9:])
        assert len(pixels) == width * height * 3 and len(set(pixels)) > 16, 'expected a nonempty Chromium camera picture'

    @staticmethod
    async def ffmpeg(*args, data=None):
        process = await asyncio.create_subprocess_exec('ffmpeg', '-v', 'error', *args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            output, errors = await asyncio.wait_for(process.communicate(data), 10)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode == 0, errors.decode()
        return output
