"""LAN-side kiosk protocol and one call state. Independent of HA for testing."""
import asyncio
import base64
import ipaddress
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from hashlib import sha256

from aiohttp import ClientError, ClientSession, ClientTimeout, TraceConfig, WSMsgType, web
from .auth import TokenVerifier, fingerprint, issue

_LOGGER = logging.getLogger(__name__)
MAX_PCM = 8192
MAX_VIDEO = 256 * 1024
MAX_KIOSK_JSON = 16384
MAX_ANNOUNCEMENT_PCM = 16000 * 2 * 120
MAX_SAVED_ANNOUNCEMENTS = 5
BROADCAST_DURATION = 600
BROADCAST_QUEUE_SIZE = 12
BROADCAST_IO_TIMEOUT = 2
BROADCAST_DRAIN_TIMEOUT = 2
AUDIO_IO_TIMEOUT = 2
VIDEO_RECONNECT_DELAYS = (1, 2, 4, 8, 15)  # Bounded redial backoff, seconds.
VIDEO_STALL_SECONDS = 5  # No frames with camera on: request key, then reconnect.
VIDEO_INCOMING_REJOIN_SECONDS = 15  # Wait for upstream caller redial before failing.
PHONE_VERSION = 'bridge-0.5'  # Virtual phones from this integration advertise this version.
LAN_NETWORKS = tuple(ipaddress.IPv4Network(cidr) for cidr in
                     ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.0/8', '169.254.0.0/16'))


async def read_kiosk_json(response):
    """Read a complete kiosk response within the signaling payload limit."""
    if response.content_length is not None and response.content_length > MAX_KIOSK_JSON:
        raise ValueError('Kiosk response too large')
    body = bytearray()
    while chunk := await response.content.read(MAX_KIOSK_JSON + 1 - len(body)):
        body.extend(chunk)
        if len(body) > MAX_KIOSK_JSON:
            raise ValueError('Kiosk response too large')
    return json.loads(body)


class VideoBudget:
    """Limit sustained compressed video to 1 MiB/s with a 1 MiB burst."""
    def __init__(self):
        self.tokens = 1048576.0
        self.last = time.monotonic()

    def allow(self, size):
        now = time.monotonic()
        self.tokens = min(1048576.0, self.tokens + (now - self.last) * 1048576)
        self.last = now
        if size > self.tokens:
            return False
        self.tokens -= size
        return True


def valid_video_frame(frame):
    """Check the kiosk envelope without decoding or retaining video."""
    if not 12 < len(frame) <= MAX_VIDEO:
        return False
    width = int.from_bytes(frame[1:3], 'big')
    height = int.from_bytes(frame[3:5], 'big')
    return (0 < width <= 1920 and 0 < height <= 1920 and width * height <= 1920 * 1080
            and (frame[9:12] == b'\x00\x00\x01'
                 or (len(frame) > 13 and frame[9:13] == b'\x00\x00\x00\x01')))


@dataclass
class VideoRelay:
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=24))
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    in_budget: VideoBudget = field(default_factory=VideoBudget)
    out_budget: VideoBudget = field(default_factory=VideoBudget)
    sent: int = 0
    acked: int = 0
    published: int = 0
    consumed: int = 0
    received: int = 0
    ack_sent: int = 0
    camera_epoch: int = 0
    key_pending: bool = False
    in_key: bool = True
    out_key: bool = True
    closing: bool = False
    ticket_digest: str | None = None
    ticket_expires: float = 0
    ticket_subscription: object = None
    browser_socket: object = None
    browser_claimed: bool = False
    browser_ready: bool = False
    browser_camera_tokens: float = 12
    browser_camera_time: float = field(default_factory=time.monotonic)
    browser_queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=6))
    browser_key_pending: bool = False
    browser_key_time: float = 0
    browser_key_timer: object = None
    browser_wake: asyncio.Event = field(default_factory=asyncio.Event)
    last_key_request: float = 0
    key_timer: object = None
    control_tokens: float = 60
    control_time: float = field(default_factory=time.monotonic)
    last_peer_key: float = 0
    last_frame_at: float = field(default_factory=time.monotonic)
    stall_key_at: float = 0


class AudioBudget:
    """Bound peer traffic to limit audio queues."""
    def __init__(self):
        self.tokens = 192000.0
        self.last = time.monotonic()

    def allow(self, size):
        now = time.monotonic()
        self.tokens = min(192000.0, self.tokens + (now - self.last) * 96000)
        self.last = now
        if size > self.tokens:
            return False
        self.tokens -= size
        return True


@dataclass
class Broadcast:
    started: asyncio.Future[str | None]
    pending: int
    eligible: bool = False
    recipients: dict[str, tuple[asyncio.Queue, asyncio.Task]] = field(default_factory=dict)
    invited_workers: set[asyncio.Task] = field(default_factory=set)
    notify_peer: bool = True
    closing: asyncio.Task | None = None


@dataclass
class Call:
    call_id: str
    caller_id: str
    address: str
    port: int
    name: str
    action: str
    state: str = "ringing"
    owner: object = None
    socket: object = None
    timer: object = None
    incoming_budget: object = None
    outgoing_budget: object = None
    talking: bool = False
    talk_segment: int = 0
    send_lock: object = field(default_factory=asyncio.Lock)
    send_waiters: int = 0
    outgoing: bool = False
    invite_status: str | None = None
    # A broadcast sends audio in one direction only.
    kind: str = 'call'
    audible: bool = True
    recorded: bytearray = field(default_factory=bytearray)
    broadcast: Broadcast | None = None  # Outgoing fan-out only.
    announcement_started: bool = False  # A listener actually connected.
    video_available: bool = False
    video_failed: bool = False
    video_reconnecting: bool = False
    video_frames_seen: bool = False
    video_socket: object = None
    video_stream: int = 0
    remote_camera: bool = False
    local_camera: bool = False
    video_data: VideoRelay | None = None
    video_rejoin_generation: int = 0


@dataclass
class SavedAnnouncement:
    announcement_id: str
    caller_id: str
    name: str
    pcm: bytes
    audible: bool = True
    text: str = ''
    deleted: bool = False  # Explicit removal only; cache eviction does not cancel delivery.

    @property
    def seconds(self):
        return max(1, (len(self.pcm) + 31999) // 32000)


class Bridge:
    def __init__(self, key, local_ip, port, virtual_id, display_name, publish, notify, management_url=None,
                 call_ended=None, tls=False, ssl_context=None, do_not_disturb=None,
                 play_announcements_live=None, on_announcement=None):
        self.key = key
        self.tls = tls
        self.ssl_context = ssl_context
        self.intercom_port = port
        self.local_ip = str(ipaddress.IPv4Address(local_ip))
        self.port = port
        self.virtual_id = virtual_id
        self.display_name = display_name
        self.publish = publish
        self.notify = notify
        self.call_ended = call_ended
        self.do_not_disturb = do_not_disturb or (lambda: False)
        self.play_announcements_live = play_announcements_live or (lambda: True)
        self.on_announcement = on_announcement
        self.saved_announcements = []
        self.management_url = management_url
        self.verifier = TokenVerifier(key)
        self.call = None
        self.runner = None
        self.session = None
        self.lock = asyncio.Lock()
        self.discovery = None
        self.last_reason = ''
        self.last_outcome = ''
        self.broadcast_tasks = set()
        self.background_tasks = set()
        self.video_generation = 0

    def snapshot(self):
        c = self.call
        state = {"state": c.state if c else "idle", "caller": c.name if c else "", "call_id": c.call_id if c else "",
                 "reason": self.last_reason if not c else "",
                 "outcome": self.last_outcome if not c else "",
                 "kiosks": self.discovery.snapshot() if self.discovery else [],
                 "audible_announcements": bool(self.play_announcements_live())}
        if c:
            state["kind"] = c.kind
            state["caller_id"] = c.caller_id
            state["direction"] = 'outgoing' if c.outgoing else 'incoming'
            if c.video_available or c.video_failed:
                state['video'] = {'available': c.video_available, 'connected': c.video_socket is not None,
                                  'remote_camera': c.remote_camera, 'local_camera': c.local_camera,
                                  'stream': c.video_stream, 'failed': c.video_failed,
                                  'reconnecting': c.video_reconnecting}
                if c.outgoing:
                    state['direction'] = 'outgoing'
            if c.broadcast is not None:
                state.update(direction='outgoing', talk=c.talking, recipients=len(c.broadcast.recipients))
            elif c.kind == "broadcast":
                state["caller_id"] = c.caller_id
                state["live"] = c.audible
            if c.kind == "broadcast":
                state["announcement_started"] = c.announcement_started
        if c and c.state == "calling" and c.invite_status:
            state["invite_status"] = c.invite_status
        state["announcements"] = [
            {"id": item.announcement_id, "name": item.name, "seconds": item.seconds, "text": item.text}
            for item in self.saved_announcements
        ]
        return state

    def _publish_state(self):
        self.publish({"type": "state", **self.snapshot()}, None)

    def app(self):
        app = web.Application(client_max_size=16384)
        app.router.add_get('/', self.management_landing)
        app.router.add_get('/api/intercom/identity', self.identity)
        app.router.add_post('/api/intercom/call', self.incoming)
        app.router.add_post('/api/intercom/call/{call_id}', self.signal)
        app.router.add_get('/api/intercom/audio/{call_id}', self.audio)
        app.router.add_get('/api/intercom/video/{call_id}', self.video)
        return app

    async def start(self):
        async def reject_redirect(_session, _context, _params):
            # aiohttp WebSocket handshakes follow redirects by default.
            # Never follow one with an intercom token in the URL.
            raise ClientError('Intercom redirects are not allowed')
        trace = TraceConfig()
        trace.on_request_redirect.append(reject_redirect)
        self.session = ClientSession(timeout=ClientTimeout(total=4), trace_configs=[trace])
        self.runner = web.AppRunner(self.app(), access_log=None)
        await self.runner.setup()
        try:
            if self.tls and self.ssl_context is None:
                raise ValueError('TLS requires a server certificate')
            admin_site = web.TCPSite(self.runner, self.local_ip, self.port)
            await admin_site.start()
            self.port = admin_site._server.sockets[0].getsockname()[1]
            self.intercom_port = self.port
            if self.tls:
                site = web.TCPSite(self.runner, self.local_ip, 0, ssl_context=self.ssl_context)
                await site.start()
                self.intercom_port = site._server.sockets[0].getsockname()[1]
        except Exception:
            await self.runner.cleanup()
            await self.session.close()
            raise

    def _spawn(self, coro):
        """Run background work that stop() can still cancel on unload."""
        task = asyncio.create_task(coro)
        self.background_tasks.add(task)

        def done(finished):
            self.background_tasks.discard(finished)
            error = None if finished.cancelled() else finished.exception()
            if error is not None:
                _LOGGER.error('Intercom background task failed',
                              exc_info=(type(error), error, error.__traceback__))

        task.add_done_callback(done)
        return task

    async def stop(self):
        await self.end(notify_peer=True)
        if self.broadcast_tasks:
            await asyncio.gather(*self.broadcast_tasks, return_exceptions=True)
        # Give notifications and socket closes a moment to finish, then
        # cancel the rest so nothing fires after the entry is unloaded.
        # Ending a call can spawn follow-up work, so re-check the set.
        for _ in range(3):
            if not self.background_tasks:
                break
            _, pending = await asyncio.wait(self.background_tasks, timeout=AUDIO_IO_TIMEOUT)
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                break
        if self.runner:
            await self.runner.cleanup()
        if self.session:
            await self.session.close()

    @staticmethod
    def _is_lan(request):
        # Bind only to an explicit local interface; never trust proxy headers.
        # Shared-key holders on RFC1918 networks and loopback may call.
        try:
            address = ipaddress.IPv4Address(request.remote)
            return any(address in network for network in LAN_NETWORKS)
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _bearer(request):
        h = request.headers.get('Authorization', '')
        return h[7:] if h.startswith('Bearer ') else ''

    async def management_landing(self, request):
        if not self._is_lan(request):
            raise web.HTTPForbidden()
        target = self.management_url() if self.management_url else None
        if not target:
            return web.Response(status=503, text='Virtual kiosk management is unavailable. Set the Home Assistant local URL and check the integration logs.',
                                headers={'Cache-Control': 'no-store'})
        # Use a fixed fragment so the switcher's #dashboard/#intercom fragment
        # is not inherited when the browser follows the redirect.
        return web.Response(status=302, headers={'Location': target + '#virtual-kiosk', 'Cache-Control': 'no-store'})

    async def identity(self, request):
        if not self._is_lan(request):
            raise web.HTTPForbidden()
        # No 'resume'/'reconnects' advertisement: upstream would ping the
        # audio link and hold the call for an audio-socket resume this
        # integration does not yet honor. Video recovery is independent.
        return web.json_response({'id': self.virtual_id, 'name': self.display_name, 'version': PHONE_VERSION,
                                  'enabled': True, 'endpoint': {'port': self.intercom_port, 'tls': self.tls},
                                  'key': fingerprint(self.key), 'dnd': self.do_not_disturb(), 'video': True})

    async def incoming(self, request):
        if self.tls and not request.secure:
            return web.json_response({'status': 'tls'}, status=426)
        if not self._is_lan(request):
            raise web.HTTPForbidden()
        try:
            body = await asyncio.wait_for(request.json(), 3)
            caller = body['from']
            call_id = body['call']
            sender = caller['id']
            port = caller['port']
            name = caller.get('name', sender)
            kind = body.get('kind')
            if (kind not in {'call', 'broadcast'} or not isinstance(call_id, str) or not 0 < len(call_id) <= 128
                or not all(ch.isascii() and (ch.isalnum() or ch in '-_') for ch in call_id)
                or not isinstance(sender, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,48}', sender) or type(port) is not int or not 1 <= port <= 65535
                or not isinstance(name, str) or len(name) > 128 or type(caller.get('tls', False)) is not bool):
                raise ValueError('invalid invite')
        except (ValueError, TypeError, KeyError, asyncio.TimeoutError):
            raise web.HTTPBadRequest()
        if caller.get('tls', False) != self.tls:
            return web.json_response({'status': 'tls'}, status=409)
        if not self.verifier.verify(self._bearer(request), call_id, sender):
            raise web.HTTPForbidden()
        async with self.lock:
            listening = kind == 'broadcast'
            # Do not disturb refuses calls, but announcements are still
            # accepted and saved for later playback instead of played live.
            quiet = self.do_not_disturb()
            if quiet and not listening:
                return web.json_response({'status': 'dnd'})
            if self.call:
                return web.json_response({'status': 'busy'})
            self.last_reason = ''
            self.last_outcome = ''
            c = Call(call_id, sender, request.remote, port, name, 'KPI_DECLINE_' + secrets.token_urlsafe(24),
                     state='listening' if listening else 'ringing', kind=kind,
                     audible=bool(self.play_announcements_live()) and not quiet if listening else True)
            c.video_available = not listening and isinstance(body.get('video'), dict)
            c.remote_camera = c.video_available and body['video'].get('camera') is True
            c.incoming_budget = AudioBudget()
            c.outgoing_budget = AudioBudget()
            self.call = c
            # A kiosk gives up on an announcement if audio is not connected
            # within 10 seconds. A call still rings for 35.
            c.timer = asyncio.create_task(self._expire(c, 10 if listening else 35, 'hangup' if listening else 'missed'))
            self._publish_state()
            self._spawn(self._notify_safely(c))
        return web.json_response({'status': 'listening' if kind == 'broadcast' else 'ringing', 'video': c.video_available})

    async def _notify_safely(self, c):
        try:
            await self.notify(c)
        except Exception:
            _LOGGER.exception('Failed to send incoming call notification')

    async def _clear_notification_safely(self, c):
        try:
            await self.call_ended(c)
        except Exception:
            _LOGGER.exception('Failed to clear incoming call notification')

    async def _expire(self, c, seconds, action):
        try:
            await asyncio.sleep(seconds)
            if self.call is c:
                outcome = None
                if c.broadcast is not None:
                    self.last_reason = 'Announcement ended'
                elif c.state == 'calling':
                    self.last_reason = 'No answer'
                    outcome = 'missed'
                elif c.state == 'connecting':
                    self.last_reason = 'Unable to connect audio'
                elif c.kind == 'broadcast' and c.socket is None:
                    self.last_reason = 'The announcement did not connect'
                elif c.kind == 'broadcast':
                    self.last_reason = 'Announcement ended'
                await self.end(notify_peer=True, action=action, expected=c, outcome=outcome)
        except asyncio.CancelledError:
            pass

    async def signal(self, request):
        if self.tls and not request.secure:
            return web.json_response({'status': 'tls'}, status=426)
        if not self._is_lan(request):
            raise web.HTTPForbidden()
        call_id = request.match_info['call_id']
        try:
            body = await asyncio.wait_for(request.json(), 3)
            action = body.get('action')
        except (ValueError, TypeError, asyncio.TimeoutError):
            raise web.HTTPBadRequest()
        c = self.call
        if (not c or request.remote != c.address or c.call_id != call_id
            or action not in {'answer', 'decline', 'cancel', 'hangup', 'missed'}
            or not self.verifier.verify(self._bearer(request), call_id, c.caller_id)):
            raise web.HTTPForbidden()
        if action == 'answer':
            async with self.lock:
                if self.call is not c or not c.outgoing or c.state != 'calling':
                    raise web.HTTPForbidden()
                c.timer.cancel()
                c.state = 'connecting'
                c.timer = asyncio.create_task(self._expire(c, 10, 'hangup'))
                self._publish_state()
                if c.video_socket is not None:
                    self._video_queue(c, {'type': 'key'})
                self._spawn(self._connect_outgoing(c))
        else:
            if c.kind == 'broadcast':
                self.last_reason = ('Announcement ended' if c.announcement_started
                                    else 'The announcement did not connect')
            else:
                self.last_reason = {'decline':'Call declined', 'missed':'No answer',
                                    'cancel':'Call cancelled', 'hangup':'Call ended'}[action]
            outcome = {'decline': 'declined', 'missed': 'missed'}.get(action, 'ended')
            await self.end(notify_peer=False, expected=c, outcome=outcome)
        return web.json_response({'ok': True})

    async def _send_signal(self, c, action, *, endpoint=None):
        token = issue(self.key, c.call_id, self.virtual_id, secrets.token_urlsafe(12))
        address, port = endpoint or (c.address, c.port)
        url = f'{"https" if self.tls else "http"}://{address}:{port}/api/intercom/call/{c.call_id}'
        try:
            async with self.session.post(url, json={'action': action}, headers={'Authorization': 'Bearer ' + token}, allow_redirects=False, ssl=False if self.tls else True) as response:
                return response.status == 200
        except Exception as err:
            _LOGGER.warning('Kiosk signal failed: %s', type(err).__name__)
            return False

    def _invite_payload(self, c):
        payload = {'call': c.call_id, 'kind': c.kind,
                   'from': {'id': self.virtual_id, 'name': self.display_name,
                            'address': self.local_ip, 'port': self.intercom_port, 'version': PHONE_VERSION, 'tls': self.tls}}
        if c.kind == 'broadcast' or c.video_available:
            payload['video'] = {'camera': False}
        return payload

    async def place_call(self, owner, kiosk_id, *, still_subscribed=None, video=False):
        if not self.discovery:
            raise ValueError('Kiosk discovery is unavailable')
        peer = self.discovery.peers.get(kiosk_id)
        if peer is None:
            raise ValueError('Kiosk is no longer discovered')
        await self.discovery.probe(peer)
        if self.discovery.peers.get(kiosk_id) is not peer or peer.status != 'ready':
            raise ValueError(f'Kiosk is not ready: {peer.status}')
        async with self.lock:
            if still_subscribed is not None and not still_subscribed():
                raise ValueError('The intercom card was closed before the call started')
            if self.call:
                raise ValueError('Another call is already active')
            self.last_reason = ''
            self.last_outcome = ''
            call_id = secrets.token_urlsafe(18)
            c = Call(call_id, peer.kiosk_id, peer.address, peer.intercom_port, peer.name, '',
                     state='calling', owner=owner, outgoing=True)
            c.video_available = video is True and peer.video is True
            c.video_failed = video is True and not c.video_available
            c.incoming_budget = AudioBudget()
            c.outgoing_budget = AudioBudget()
            self.call = c
            c.timer = asyncio.create_task(self._expire(c, 40, 'cancel'))
            self._publish_state()
        signed = issue(self.key, c.call_id, self.virtual_id, secrets.token_urlsafe(12))
        try:
            async with self.session.post(f'{"https" if self.tls else "http"}://{c.address}:{c.port}/api/intercom/call',
                json=self._invite_payload(c), headers={'Authorization': 'Bearer ' + signed}, allow_redirects=False, ssl=False if self.tls else True) as response:
                if response.status != 200:
                    raise ValueError('Kiosk refused the call')
                data = await read_kiosk_json(response)
                status = data.get('status') if isinstance(data, dict) else None
                if status not in {'ringing', 'auto'}:
                    raise ValueError(f'Kiosk could not ring: {status or "unknown"}')
        except (ClientError, OSError, ValueError, TypeError, asyncio.TimeoutError) as exc:
            if self.call is c:
                self.last_reason = 'Could not start call'
            await self.end(notify_peer=False, expected=c)
            raise ValueError('Could not start the kiosk call') from exc
        if self.call is not c:
            # A disconnect may have raced the invite; cancel after it was accepted.
            await self._send_signal(c, 'cancel')
            raise ValueError('Call ended before the kiosk responded')
        if c.video_available and data.get('video') is True:
            self._spawn(self._connect_video(c))
        elif c.video_available:
            c.video_available = False
            c.video_failed = True
            self._publish_state()
        if c.state == 'calling':
            c.invite_status = status
            self._publish_state()

    async def place_broadcast(self, owner, *, still_subscribed=None):
        """Start on the first listener; do not wait for every device to respond."""
        async with self.lock:
            if still_subscribed is not None and not still_subscribed():
                raise ValueError('The intercom card was closed before the call started')
            if self.call:
                raise ValueError('Another call is already active')
            discovery = self.discovery
            peers = ([peer for peer in discovery.peers.values() if peer.kiosk_id != self.virtual_id]
                     if discovery and not discovery.closed else [])
            if not peers:
                raise ValueError('No devices are ready to receive announcements')
            self.last_reason = ''
            self.last_outcome = ''
            b = Broadcast(asyncio.get_running_loop().create_future(), len(peers))
            c = Call(secrets.token_urlsafe(18), self.virtual_id, '', 0, '', '', state='calling',
                     owner=owner, outgoing=True, kind='broadcast', broadcast=b)
            c.outgoing_budget = AudioBudget()
            self.call = c
            c.timer = asyncio.create_task(self._expire(c, BROADCAST_DURATION, 'hangup'))
            self._publish_state()
            for peer in peers:
                task = asyncio.create_task(self._broadcast_to(c, discovery, peer, still_subscribed))
                self.broadcast_tasks.add(task)
                task.add_done_callback(self.broadcast_tasks.discard)
        try:
            error = await asyncio.shield(b.started)
        except asyncio.CancelledError:
            await self.end(expected=c)
            raise
        if error:
            raise ValueError(error)

    async def _broadcast_to(self, c, discovery, peer, still_subscribed):
        b = c.broadcast
        endpoint = ws = None
        pending = True
        invited = False
        stream_tasks = ()
        notify = True

        def active():
            return self.call is c and c.state != 'ending' and (still_subscribed is None or still_subscribed())

        try:
            await asyncio.wait_for(discovery.probe(peer), 8)
            session = self.session
            # Do not disturb kiosks are skipped, but a phone in this
            # integration still accepts the announcement and saves the
            # audio for later playback, so it stays invited.
            if (not active() or not session or discovery.closed
                    or discovery.peers.get(peer.kiosk_id) is not peer
                    or not peer.can_receive_announcement):
                return
            b.eligible = True
            endpoint = peer.address, peer.intercom_port
            host = f'{peer.address}:{peer.intercom_port}'
            signed = issue(self.key, c.call_id, self.virtual_id, secrets.token_urlsafe(12))
            # An unanswered HTTP response may still have admitted this call.
            # If so, send a hangup after the invite returns or times out.
            invited = True
            worker = asyncio.current_task()
            assert worker is not None  # _broadcast_to is spawned as a task.
            b.invited_workers.add(worker)
            worker.add_done_callback(b.invited_workers.discard)
            async with session.post(f'{"https" if self.tls else "http"}://{host}/api/intercom/call',
                    json=self._invite_payload(c), headers={'Authorization': 'Bearer ' + signed}, allow_redirects=False,
                    ssl=False if self.tls else True) as response:
                if response.status != 200:
                    invited = False
                    return
                data = await read_kiosk_json(response)
                if not isinstance(data, dict) or not isinstance(data.get('status'), str):
                    raise ValueError('Invalid kiosk response')
                if data['status'] != 'listening':
                    invited = False
                    return
            if not active():
                return
            if c.state == 'calling':
                c.state = 'connecting'
                self._publish_state()
            ws = await self._open_outgoing_audio(c.call_id, host)
            if not active():
                return
            # Keep a slot for the end marker even when the media queue is full.
            queue = asyncio.Queue(maxsize=BROADCAST_QUEUE_SIZE + 1)
            queue.put_nowait(c.talking)
            b.recipients[peer.kiosk_id] = queue, asyncio.current_task()
            b.pending -= 1
            pending = False
            c.announcement_started = True
            c.state = 'in_call'
            self._publish_state()
            if not b.started.done():
                b.started.set_result(None)
            reader = asyncio.create_task(self._read_broadcast_peer(ws))
            writer = asyncio.create_task(self._write_broadcast_peer(c, ws, queue))
            stream_tasks = (reader, writer)
            done, _ = await asyncio.wait(stream_tasks, return_when=asyncio.FIRST_COMPLETED)
            notify = reader not in done and not (writer in done and writer.result())
            for task in done:
                task.result()
        except (ClientError, OSError, ValueError, TypeError, RuntimeError, asyncio.TimeoutError):
            _LOGGER.debug('Announcement peer %s did not connect or disconnected', peer.kiosk_id, exc_info=True)
        finally:
            if pending:
                b.pending -= 1
            else:
                b.recipients.pop(peer.kiosk_id, None)
            if self.call is c and c.state != 'ending':
                if not b.recipients and not b.pending:
                    if b.started.done():
                        self.last_reason = 'Announcement ended'
                    else:
                        self.last_reason = ('No devices accepted the announcement' if b.eligible
                                            else 'No devices are ready to receive announcements')
                        b.started.set_result(self.last_reason)
                    await self.end(expected=c)
                elif not pending:
                    if not b.recipients:
                        c.state = 'connecting'
                        c.talking = False
                    self._publish_state()
            for task in stream_tasks:
                task.cancel()
            if stream_tasks:
                await asyncio.gather(*stream_tasks, return_exceptions=True)
            sent_end = False
            if ws is not None:
                if notify and (b.notify_peer or pending):
                    try:
                        await asyncio.wait_for(ws.send_json({'type': 'end'}), BROADCAST_IO_TIMEOUT)
                        sent_end = True
                    except (ClientError, OSError, RuntimeError, asyncio.TimeoutError):
                        pass
                try:
                    await asyncio.wait_for(ws.close(), BROADCAST_IO_TIMEOUT)
                except (ClientError, OSError, RuntimeError, asyncio.TimeoutError):
                    pass
            if invited and notify and not sent_end and (b.notify_peer or pending):
                await self._send_signal(c, 'hangup', endpoint=endpoint)

    @staticmethod
    async def _read_broadcast_peer(ws):
        # Recipients do not send audio to the phone. Read only to service the
        # WebSocket and detect the peer leaving, without ending other streams.
        async for msg in ws:
            if msg.type == WSMsgType.ERROR or (msg.type == WSMsgType.TEXT and '"end"' in msg.data):
                return

    async def _write_broadcast_peer(self, c, ws, queue):
        while self.call is c:
            frame = await queue.get()
            if frame is None:
                await asyncio.wait_for(ws.send_json({'type': 'end'}), BROADCAST_IO_TIMEOUT)
                return True
            if isinstance(frame, bool):
                await asyncio.wait_for(ws.send_json({'type': 'talk', 'on': frame}), BROADCAST_IO_TIMEOUT)
            else:
                # Authorized at enqueue time. Preserve PCM already accepted
                # during the hold, ahead of the queued talk-off frame.
                await asyncio.wait_for(ws.send_bytes(frame), BROADCAST_IO_TIMEOUT)

    @staticmethod
    def _queue_broadcast(c, frame):
        for queue, task in c.broadcast.recipients.values():
            if queue.qsize() < BROADCAST_QUEUE_SIZE:
                queue.put_nowait(frame)
            else:
                # Never queue unbounded audio or let a slow socket hold up its peers.
                if not task.cancelling():
                    task.cancel()

    async def _open_outgoing_audio(self, call_id, host):
        if self.session is None:
            raise ConnectionError('Intercom listener is not running')
        token = issue(self.key, call_id, self.virtual_id, secrets.token_urlsafe(12))
        # The session rejects redirects. Kiosk peers use self-signed TLS on
        # the discovered LAN endpoint, under the same trust model as calls.
        return await asyncio.wait_for(self.session.ws_connect(
            f'{"wss" if self.tls else "ws"}://{host}/api/intercom/audio/{call_id}',
            params={'token': token}, max_msg_size=MAX_PCM, heartbeat=20, ssl=False if self.tls else True), 5)

    async def _connect_video(self, c):
        """Outgoing video link with bounded redial while the call lives.

        Upstream accepts a replacement video socket mid-call and forces a
        keyframe, so a dropped link is retried with a fresh single-use
        token instead of failing video for the rest of the call.
        """
        attempt = 0
        while self.call is c and c.video_available and self.session is not None:
            ws = None
            relayed = False
            try:
                token = issue(self.key, c.call_id, self.virtual_id, secrets.token_urlsafe(12))
                ws = await asyncio.wait_for(self.session.ws_connect(
                    f'{"wss" if self.tls else "ws"}://{c.address}:{c.port}/api/intercom/video/{c.call_id}',
                    params={'token': token}, max_msg_size=MAX_VIDEO + 1, heartbeat=20, ssl=False if self.tls else True), 5)
                if self.call is c:
                    relayed = True
                    await self._relay_video(c, ws)
            except (ClientError, OSError, ValueError, asyncio.TimeoutError):
                pass
            finally:
                if ws is not None:
                    await ws.close()
            if self.call is not c or not c.video_available:
                return
            # A relay that delivered frames resets the backoff ladder.
            if relayed and c.video_data is None and c.video_frames_seen:
                attempt = 0
            if attempt >= len(VIDEO_RECONNECT_DELAYS):
                c.video_reconnecting = False
                c.video_failed = True
                self._publish_state()  # Video is optional; never disturb audio.
                return
            c.video_reconnecting = True
            c.video_failed = False
            self._publish_state()
            await asyncio.sleep(VIDEO_RECONNECT_DELAYS[attempt])
            attempt += 1

    async def _connect_outgoing(self, c):
        try:
            ws = await self._open_outgoing_audio(c.call_id, f'{c.address}:{c.port}')
            if self.call is not c or c.state != 'connecting':
                await ws.close()
                return
            await self._relay_audio(c, ws)
        except (ClientError, OSError, ValueError, asyncio.TimeoutError):
            if self.call is c:
                self.last_reason = 'Unable to connect audio'
                await self.end(notify_peer=True, expected=c)

    def _call_for_action(self, call_id):
        c = self.call
        if call_id is not None and (c is None or c.call_id != call_id):
            raise ValueError('This call has ended')
        return c

    async def answer(self, owner, call_id=None):
        async with self.lock:
            c = self._call_for_action(call_id)
            if not c or c.state != 'ringing':
                raise ValueError('No call is ringing')
            c.owner = owner
            c.state = 'connecting'
            c.timer.cancel()
            c.timer = asyncio.create_task(self._expire(c, 10, 'hangup'))
            self._publish_state()
            if c.video_socket is not None:
                self._video_queue(c, {'type': 'key'})
        if not await self._send_signal(c, 'answer'):
            await self.end(notify_peer=False, expected=c)
            raise ValueError('The kiosk did not accept the answer')

    async def end(self, notify_peer=True, action=None, owner=None, expected=None, call_id=None, outcome=None):
        async with self.lock:
            c = self._call_for_action(call_id)
            if not c or (expected is not None and c is not expected):
                return
            if owner is not None and c.owner is not None and c.owner is not owner:
                raise ValueError('Call belongs to another connection')
            # Structured termination outcome for the automation entities;
            # never inferred from the display reason. A local end while an
            # incoming call is still ringing is a decline (dashboard and
            # Companion Decline both land here); peer cancel/timeout pass
            # their outcome explicitly above. Announcements always report
            # their announcement-specific outcome, whatever the teardown
            # source: a peer HTTP hangup cleaning up an accepted invite
            # (phone-to-phone announcements do this when audio cannot
            # open) must not downgrade it to a generic call outcome.
            if c.kind == 'broadcast':
                outcome = ('announcement_ended' if c.announcement_started
                           else 'announcement_not_connected')
            elif outcome is None:
                if action in ('decline', 'missed'):
                    outcome = 'declined' if action == 'decline' else 'missed'
                elif c.state == 'ringing' and not c.outgoing:
                    outcome = 'declined'
                else:
                    outcome = 'ended'
            self.last_outcome = outcome
            if c.timer and c.timer is not asyncio.current_task():
                c.timer.cancel()
            b = c.broadcast
            closing = b.closing if b is not None else None
            # Cancel during initial dialing still returns immediately. Once a
            # listener has connected, also wait for outstanding invites: a peer
            # may already be listening even if its HTTP reply hasn't arrived.
            workers = set()
            if closing is None and b is not None and notify_peer and b.started.done() and b.started.result() is None:
                workers = b.invited_workers - {asyncio.current_task()}
            if closing is None and workers:
                c.state = 'ending'
                c.talking = False
                recipients = tuple(b.recipients.values())
                for queue, _ in recipients:
                    queue.put_nowait(None)
                streaming = {task for _, task in recipients} & workers
                closing = b.closing = asyncio.create_task(self._finish_broadcast(c, workers, streaming))
                self._publish_state()
            elif closing is None:
                self.call = None
                self._publish_state()
        if closing is not None:
            # An interrupted card request must not cancel the shared cleanup.
            await asyncio.shield(closing)
            return
        if c.broadcast is not None:
            c.broadcast.notify_peer = notify_peer
            if not c.broadcast.started.done():
                c.broadcast.started.set_result('Announcement ended')
            for _, task in c.broadcast.recipients.values():
                if not task.cancelling():
                    task.cancel()
            return
        if self.call_ended and not c.outgoing:
            self._spawn(self._clear_notification_safely(c))
        if c.video_socket is not None:
            self._spawn(c.video_socket.close())
        if c.video_data and c.video_data.browser_socket is not None:
            self._spawn(c.video_data.browser_socket.close())
        if c.kind == 'broadcast':
            # Announce to all fans one invite out to every kiosk. An HTTP
            # hangup is the signal that ends that whole announcement, so
            # leaving it has to be the audio socket's end frame instead.
            if notify_peer and c.socket is not None:
                try:
                    await c.socket.send_json({'type': 'end'})
                except (ClientError, OSError, ConnectionError, RuntimeError):
                    _LOGGER.debug('Could not tell the announcing kiosk this phone left')
            self._keep_announcement(c)
            if c.socket is not None:
                try:
                    await c.socket.close()
                except (ClientError, OSError, ConnectionError, RuntimeError):
                    _LOGGER.debug('Announcement audio socket was already closed')
            return
        if notify_peer:
            await self._send_signal(c, action or ('cancel' if c.outgoing and c.state == 'calling' else
                                                   'decline' if c.state == 'ringing' else 'hangup'))
        if c.socket:
            await c.socket.close()

    async def _finish_broadcast(self, c, workers, streaming):
        if streaming:
            _, pending = await asyncio.wait(streaming, timeout=BROADCAST_DRAIN_TIMEOUT)
            # A worker removes itself from recipients before it closes the socket.
            # Do not interrupt that cleanup if the audio deadline expires then.
            for _, task in c.broadcast.recipients.values():
                if task in pending and not task.cancelling():
                    task.cancel()
        # Invites, socket handshakes, and each worker's cleanup have their own timeouts.
        await asyncio.gather(*workers, return_exceptions=True)
        async with self.lock:
            if self.call is c:
                self.call = None
                self._publish_state()

    async def video(self, request):
        if self.tls and not request.secure:
            return web.json_response({'status': 'tls'}, status=426)
        c = self.call
        if (not self._is_lan(request) or not c or c.outgoing or not c.video_available
                or request.remote != c.address
                or c.call_id != request.match_info['call_id']
                or not self.verifier.verify(request.query.get('token', ''), c.call_id, c.caller_id)):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(max_msg_size=MAX_VIDEO + 1, heartbeat=20)
        await ws.prepare(request)
        if self.call is not c:
            await ws.close()
            return ws
        # Upstream caller redials video after a drop; like upstream, a
        # fresh authenticated socket replaces the old one mid-call.
        old = c.video_socket
        if old is not None and old is not ws:
            self._spawn(old.close())
        await self._relay_video(c, ws)
        return ws

    async def _relay_video(self, c, ws):
        replacing = c.video_stream != 0
        self.video_generation += 1
        c.video_stream = self.video_generation
        c.video_socket = ws
        c.video_failed = False
        v = c.video_data = VideoRelay()
        c.video_reconnecting = False
        c.video_rejoin_generation += 1
        c.video_frames_seen = False
        # Keep the incoming invite's camera advertisement on the first
        # link. A replacement must announce its own state, and the phone
        # must be able to send a fresh camera-on to that link.
        c.local_camera = False
        if replacing:
            c.remote_camera = False
        self._publish_state()
        if c.owner is not None and c.state in ('connecting', 'in_call'):
            self._video_queue(c, {'type': 'key'})
        writer = asyncio.create_task(self._video_writer(c, ws, v))
        watchdog = asyncio.create_task(self._video_watchdog(c, ws, v))
        try:
            async for msg in ws:
                if self.call is not c or c.video_socket is not ws:
                    break
                if msg.type == WSMsgType.BINARY:
                    # ACK discarded frames too. A single cumulative ACK slot
                    # can't fill up or get stranded behind media/control traffic.
                    v.received += 1
                    v.last_frame_at = time.monotonic()
                    v.stall_key_at = 0
                    c.video_frames_seen = True
                    v.wake.set()
                    frame = msg.data
                    valid = v.in_budget.allow(len(frame)) and valid_video_frame(frame)
                    ready = (c.owner is not None and c.state in ('connecting', 'in_call') and c.remote_camera
                             and v.browser_ready and v.browser_socket is not None)
                    if not valid or not ready or v.published - v.consumed >= 6:
                        v.in_key = True
                        if ready and v.published - v.consumed < 6:
                            self._request_video_key(c, v)
                        continue
                    if v.in_key and not frame[0] & 1:
                        self._request_video_key(c, v)
                        continue
                    try:
                        v.browser_queue.put_nowait((v.published + 1).to_bytes(4, 'big') + frame)
                    except asyncio.QueueFull:
                        v.in_key = True
                        self._request_video_key(c, v)
                        continue
                    v.browser_wake.set()
                    v.in_key = False
                    v.published += 1
                elif msg.type == WSMsgType.TEXT:
                    now = time.monotonic()
                    v.control_tokens = min(60, v.control_tokens + (now - v.control_time) * 30)
                    v.control_time = now
                    if v.control_tokens < 1:
                        break  # Close only video on an abusive peer.
                    v.control_tokens -= 1
                    try:
                        data = json.loads(msg.data)
                        if isinstance(data, dict) and data.get('type') == 'camera' and type(data.get('on')) is bool:
                            if c.remote_camera != data['on']:
                                c.remote_camera = data['on']
                                if not c.remote_camera:
                                    v.in_key = True
                                self._publish_state()
                        elif isinstance(data, dict) and data.get('type') == 'ack':
                            n = data.get('n')
                            if type(n) is int and v.acked < n <= v.sent:
                                v.acked = n
                        elif (isinstance(data, dict) and data.get('type') == 'key' and c.owner is not None
                              and now - v.last_peer_key >= .5):
                            v.last_peer_key = now
                            self.publish({'type': 'video_key', 'call_id': c.call_id, 'stream': c.video_stream}, c.owner)
                    except ValueError:
                        pass
        finally:
            if v.key_timer is not None:
                v.key_timer.cancel()
            watchdog.cancel()
            writer.cancel()
            await asyncio.gather(writer, watchdog, return_exceptions=True)
            if v.browser_socket is not None:
                self._spawn(v.browser_socket.close())
            if c.video_socket is ws:
                c.video_socket = None
                c.video_data = None
                c.local_camera = False
                c.remote_camera = False
                if self.call is c and c.video_available:
                    # Not terminal: outgoing redials with backoff, incoming
                    # waits for the upstream caller's redial.
                    c.video_reconnecting = True
                    c.video_failed = False
                    if not c.outgoing:
                        c.video_rejoin_generation += 1
                        self._spawn(self._video_rejoin_timeout(c, c.video_rejoin_generation))
                if self.call is c:
                    self._publish_state()

    async def _video_watchdog(self, c, ws, v):
        """Stalled kiosk video: request a keyframe, then reconnect."""
        try:
            while self.call is c and c.video_socket is ws:
                await asyncio.sleep(1)
                if (self.call is not c or c.video_socket is not ws or not c.remote_camera
                        or c.owner is None or c.state not in ('connecting', 'in_call')):
                    continue
                now = time.monotonic()
                if now - v.last_frame_at < VIDEO_STALL_SECONDS:
                    continue
                if not v.stall_key_at:
                    v.stall_key_at = now
                    self._request_video_key(c, v)
                elif now - v.stall_key_at >= VIDEO_STALL_SECONDS:
                    await ws.close()  # Relay cleanup starts reconnect.
                    return
        except asyncio.CancelledError:
            pass

    async def _video_rejoin_timeout(self, c, generation):
        await asyncio.sleep(VIDEO_INCOMING_REJOIN_SECONDS)
        # Only the latest disconnect's timer may fail the video; an
        # earlier timer must not cut a second rejoin window short.
        if (self.call is c and c.video_rejoin_generation == generation
                and c.video_socket is None and c.video_reconnecting):
            c.video_reconnecting = False
            c.video_failed = True
            self._publish_state()

    def _request_video_key(self, c, v):
        now = time.monotonic()
        delay = .5 - (now - v.last_key_request)
        if delay <= 0:
            v.last_key_request = now
            self._video_queue(c, {'type': 'key'})
        elif v.key_timer is None:
            def retry():
                v.key_timer = None
                if (self.call is c and c.video_data is v and v.in_key and v.browser_ready
                        and v.published - v.consumed < 6):
                    self._request_video_key(c, v)
            v.key_timer = asyncio.get_running_loop().call_later(delay, retry)

    def claim_video_ticket(self, ticket):
        if not re.fullmatch(r'[0-9a-f]{64}', ticket):
            return None
        digest = sha256(bytes.fromhex(ticket)).hexdigest()
        c = self.call
        v = c.video_data if c else None
        if (not v or not v.ticket_digest or not secrets.compare_digest(v.ticket_digest, digest)
                or v.ticket_expires < time.monotonic() or v.browser_claimed
                or not v.ticket_subscription() or c.owner is None or c.video_socket is None
                or (c.state != 'in_call' if c.outgoing else c.state not in ('connecting', 'in_call'))):
            return None
        v.ticket_digest = None
        v.browser_claimed = True
        return c, v

    def _release_browser_claim(self, c, v, ws):
        """Release a browser claim synchronously; safe under cancellation."""
        if v.browser_socket not in (None, ws):
            return  # A newer browser socket already owns the claim.
        v.browser_ready = False
        v.browser_socket = None
        if v.browser_key_timer is not None:
            v.browser_key_timer.cancel()
            v.browser_key_timer = None
        if self.call is c and c.video_data is v:
            # Browser drop/tab refresh is recoverable: release the claim
            # so a fresh ticket can rejoin the same stream. Kiosk link
            # stays up; camera state resyncs on rejoin.
            v.browser_claimed = False
            v.ticket_digest = None
            v.in_key = True
            v.consumed = v.published
            while not v.browser_queue.empty():
                v.browser_queue.get_nowait()
            if c.local_camera:
                c.local_camera = False
                v.camera_epoch += 1
                v.out_key = True
                self._video_queue(c, {'type': 'camera', 'on': False})
            self._publish_state()
        else:
            v.browser_claimed = False

    async def browser_video(self, request, c, v):
        ws = web.WebSocketResponse(protocols=('kiosk-intercom-video',), max_msg_size=MAX_VIDEO + 1, heartbeat=20)
        writer = None
        try:
            await ws.prepare(request)
            if (self.call is not c or c.video_data is not v or not v.ticket_subscription()
                    or c.video_socket is None or (c.state != 'in_call' if c.outgoing else c.state not in ('connecting', 'in_call'))):
                await ws.close()
                return ws
            v.browser_socket = ws
            await asyncio.wait_for(ws.send_json({'type': 'ready'}), 2)
            v.browser_ready = True
            self._request_video_key(c, v)
            writer = asyncio.create_task(self._browser_video_writer(c, v, ws))
            async for msg in ws:
                if self.call is not c or c.video_data is not v or not v.ticket_subscription():
                    break
                if msg.type == WSMsgType.BINARY:
                    if not valid_video_frame(msg.data):
                        break
                    if not c.local_camera:
                        continue  # Ignore late media without stopping incoming playback.
                    if self._send_video_frame(c, v, msg.data):
                        self._request_browser_key(c, v)
                elif msg.type == WSMsgType.TEXT:
                    now = time.monotonic()
                    v.browser_camera_tokens = min(12, v.browser_camera_tokens + (now - v.browser_camera_time) * 6)
                    v.browser_camera_time = now
                    if v.browser_camera_tokens < 1 or len(msg.data) > 64:
                        break
                    v.browser_camera_tokens -= 1
                    camera = json.loads(msg.data)
                    if not isinstance(camera, dict) or camera.get('type') != 'camera' or type(camera.get('on')) is not bool:
                        break
                    # Order camera-off and camera-on with the binary packets on this same socket.
                    self._set_video_camera(c, v, camera['on'])
        except (ClientError, OSError, RuntimeError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            # Synchronous release first: HA cancelling this media handler
            # must not latch the claim or strand queued frames.
            self._release_browser_claim(c, v, ws)
            if writer:
                writer.cancel()
                # Shield cleanup so a cancelled handler still reaps the
                # writer; cancellation then propagates to the caller.
                await asyncio.shield(asyncio.gather(writer, return_exceptions=True))
        return ws

    async def _browser_video_writer(self, c, v, ws):
        try:
            while self.call is c and c.video_data is v and v.browser_socket is ws:
                await v.browser_wake.wait()
                if (self.call is not c or c.video_data is not v or v.browser_socket is not ws
                        or not v.ticket_subscription()):
                    return
                if v.browser_key_pending:
                    v.browser_key_pending = False
                    await asyncio.wait_for(ws.send_json({'type': 'key'}), 2)
                if self.call is not c or c.video_data is not v or not v.ticket_subscription():
                    return
                try:
                    frame = v.browser_queue.get_nowait()
                except asyncio.QueueEmpty:
                    if not v.browser_key_pending:
                        v.browser_wake.clear()
                    continue
                await asyncio.wait_for(ws.send_bytes(frame), 2)
        except (ClientError, OSError, RuntimeError, asyncio.TimeoutError):
            await ws.close()

    def _request_browser_key(self, c, v):
        delay = .5 - (time.monotonic() - v.browser_key_time)
        if delay <= 0:
            v.browser_key_time = time.monotonic()
            v.browser_key_pending = True
            v.browser_wake.set()
        elif v.browser_key_timer is None:
            def retry():
                v.browser_key_timer = None
                if self.call is c and c.video_data is v and v.browser_ready and v.out_key:
                    self._request_browser_key(c, v)
            v.browser_key_timer = asyncio.get_running_loop().call_later(delay, retry)

    def _send_video_frame(self, c, v, data):
        if (not v.out_budget.allow(len(data)) or v.sent - v.acked + v.queue.qsize() >= 6
                or (v.out_key and not data[0] & 1) or not self._video_queue(c, (v.camera_epoch, data))):
            v.out_key = True
            return True
        v.out_key = False
        return False

    def _video_queue(self, c, item):
        v = c.video_data
        if v is None or v.closing:
            return False
        if isinstance(item, dict) and item['type'] == 'key':
            v.key_pending = True
            v.wake.set()
            return True
        try:
            v.queue.put_nowait(item)
            v.wake.set()
            return True
        except asyncio.QueueFull:
            return False

    async def _video_writer(self, c, ws, v):
        try:
            while self.call is c and c.video_socket is ws:
                await v.wake.wait()
                if self.call is not c or c.video_socket is not ws:
                    return
                if v.closing:
                    break
                if v.received > v.ack_sent:
                    v.ack_sent = v.received
                    await asyncio.wait_for(ws.send_json({'type': 'ack', 'n': v.ack_sent}), 2)
                if v.key_pending and not v.closing and self.call is c and c.video_socket is ws:
                    v.key_pending = False
                    await asyncio.wait_for(ws.send_json({'type': 'key'}), 2)
                if self.call is not c or c.video_socket is not ws or v.closing:
                    continue
                try:
                    item = v.queue.get_nowait()
                except asyncio.QueueEmpty:
                    if v.received == v.ack_sent and not v.key_pending:
                        v.wake.clear()
                    continue
                if isinstance(item, tuple):
                    epoch, frame = item
                    if not c.local_camera or epoch != v.camera_epoch:
                        continue
                    v.sent += 1
                    await asyncio.wait_for(ws.send_bytes(frame), 2)
                else:
                    await asyncio.wait_for(ws.send_json(item), 2)
            else:
                return
        except (ClientError, asyncio.TimeoutError, ConnectionError, OSError, RuntimeError):
            pass
        await ws.close()

    async def video_command(self, owner, call_id, stream, action, *, on=None, n=None, ticket_digest=None, still_subscribed=None):
        c = self._call_for_action(call_id)
        if (not c or c.kind != 'call' or c.owner is not owner
                or (c.state != 'in_call' if c.outgoing else c.state not in ('connecting', 'in_call'))
                or c.video_socket is None or type(stream) is not int or stream != c.video_stream):
            raise ValueError('No active video for this connection')
        v = c.video_data
        if v is None or v.closing:
            raise ValueError('Video link is closing')
        if action == 'open':
            if (v.browser_claimed or still_subscribed is None or not still_subscribed()
                    or not isinstance(ticket_digest, str) or not re.fullmatch(r'[0-9a-f]{64}', ticket_digest)):
                raise ValueError('Video connection unavailable')
            # HA may log both the request and its response under DEBUG. Only
            # store the hash here; the random preimage is sent once on upgrade.
            v.ticket_digest = ticket_digest
            v.ticket_expires = time.monotonic() + 15
            v.ticket_subscription = still_subscribed
        elif action == 'ack':
            if type(n) is not int or n <= v.consumed or n > v.published:
                raise ValueError('Invalid video acknowledgement')
            v.consumed = n
            if v.in_key:
                self._request_video_key(c, v)
        elif action == 'key':
            self._request_video_key(c, v)
        elif action == 'camera' and type(on) is bool:
            self._set_video_camera(c, v, on)
        else:
            raise ValueError('Invalid video action')

    def _set_video_camera(self, c, v, on):
        if c.local_camera == on:
            return
        c.local_camera = on
        v.camera_epoch += 1
        v.out_key = True
        if not self._video_queue(c, {'type': 'camera', 'on': on}):
            # A lost camera-off would leave a stale picture on the kiosk.
            # Close just the video link rather than claiming it was sent.
            v.closing = True
            v.wake.set()
            raise ValueError('Video queue full')
        self._publish_state()

    async def audio(self, request):
        if self.tls and not request.secure:
            return web.json_response({'status': 'tls'}, status=426)
        c = self.call
        expected_state = 'listening' if c and c.kind == 'broadcast' else 'connecting'
        if (not self._is_lan(request) or not c or request.remote != c.address or c.call_id != request.match_info['call_id']
            or c.state != expected_state or c.socket is not None
            or not self.verifier.verify(request.query.get('token', ''), c.call_id, c.caller_id)):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(max_msg_size=MAX_PCM, heartbeat=20)
        await ws.prepare(request)
        if self.call is not c or c.state != expected_state or c.socket is not None:
            await ws.close()
            return ws
        await self._relay_audio(c, ws)
        return ws

    async def _relay_audio(self, c, ws):
        if c.socket is not None:
            # A second audio socket must not replace the live one.
            await ws.close()
            return
        c.socket = ws
        # An announcement stays listen-only. A call becomes a conversation.
        if c.kind == 'broadcast':
            c.announcement_started = True
        else:
            c.state = 'in_call'
        c.timer.cancel()
        c.timer = asyncio.create_task(self._expire(c, 600, 'hangup'))
        self._publish_state()
        connection_lost = False
        try:
            await ws.send_json({'type': 'talk', 'on': False})
            async for msg in ws:
                if self.call is not c:
                    break
                if msg.type == WSMsgType.BINARY and 0 < len(msg.data) <= MAX_PCM and len(msg.data) % 2 == 0:
                    if not c.incoming_budget.allow(len(msg.data)):
                        _LOGGER.warning('Kiosk exceeded audio rate limit')
                        break
                    if c.kind == 'broadcast':
                        self._record_announcement(c, msg.data)
                    if c.kind != 'broadcast' or c.audible:
                        self.publish({'type': 'audio', 'pcm': base64.b64encode(msg.data).decode()}, c.owner)
                elif msg.type == WSMsgType.TEXT and '"end"' in msg.data:
                    break
                elif msg.type == WSMsgType.ERROR:
                    connection_lost = True
                    break
        except (ClientError, OSError):
            connection_lost = True
        finally:
            if self.call is c:
                if c.kind == 'broadcast':
                    self.last_reason = 'Audio connection lost' if connection_lost else 'Announcement ended'
                    # The kiosk already finished, or the socket is gone.
                    # Closing it is enough; an HTTP hangup would stop every listener.
                    await self.end(notify_peer=False, expected=c)
                else:
                    if connection_lost:
                        self.last_reason = 'Audio connection lost'
                    await self.end(notify_peer=connection_lost, expected=c)

    def _record_announcement(self, call, pcm):
        room = MAX_ANNOUNCEMENT_PCM - len(call.recorded)
        if room > 0:
            call.recorded.extend(pcm[:room])

    def _keep_announcement(self, call):
        if not call.recorded:
            return None
        saved = SavedAnnouncement(secrets.token_urlsafe(9), call.caller_id, call.name, bytes(call.recorded),
                                  audible=call.audible)
        self.saved_announcements.append(saved)
        while len(self.saved_announcements) > MAX_SAVED_ANNOUNCEMENTS:
            self.saved_announcements.pop(0)
        self._publish_state()
        if self.on_announcement:
            self._spawn(self._deliver_announcement(saved))
        return saved

    async def _deliver_announcement(self, saved):
        try:
            await self.on_announcement(saved)
        except Exception:
            _LOGGER.exception('Failed to deliver a saved announcement')

    def announcement_pcm(self, announcement_id):
        for item in self.saved_announcements:
            if item.announcement_id == announcement_id:
                return item.pcm
        return None

    def delete_announcement(self, announcement_id):
        for index, item in enumerate(self.saved_announcements):
            if item.announcement_id == announcement_id:
                item.deleted = True
                del self.saved_announcements[index]
                self._publish_state()
                return True
        return False

    def set_transcript(self, announcement_id, text):
        for item in self.saved_announcements:
            if item.announcement_id == announcement_id:
                item.text = text
                self._publish_state()
                return item
        return None

    async def reply(self, owner, call_id=None, *, still_subscribed=None):
        """Leave an announcement and call the kiosk that sent it."""
        c = self.call
        if c is None or c.kind != 'broadcast' or c.outgoing or (call_id is not None and c.call_id != call_id):
            raise ValueError('No announcement to reply to')
        kiosk_id = c.caller_id
        await self.end(notify_peer=True, expected=c)
        if self.call is not None:
            raise ValueError('No announcement to reply to')
        await self.place_call(owner, kiosk_id, still_subscribed=still_subscribed)

    async def send_pcm(self, owner, data, segment=0, *, call_id=None):
        c = self._call_for_action(call_id)
        if not c or c.owner is not owner or c.state != 'in_call' or not (c.socket or c.broadcast):
            raise ValueError('No active call for this connection')
        if not isinstance(data, str) or len(data) > 11000:
            raise ValueError('Invalid audio')
        try:
            pcm = base64.b64decode(data, validate=True)
        except (ValueError, TypeError):
            raise ValueError('Invalid audio') from None
        if not 0 < len(pcm) <= MAX_PCM or len(pcm) % 2:
            raise ValueError('Invalid audio')
        if c.broadcast is not None:
            if c.talking and c.talk_segment == segment:
                if not c.outgoing_budget.allow(len(pcm)):
                    raise ValueError('Audio rate limit exceeded')
                self._queue_broadcast(c, pcm)
            return
        # Bound server-side work even if a custom client ignores the card's
        # own in-flight limit. Recheck PTT after waiting for the FIFO lock.
        if c.send_waiters >= 12:
            raise ValueError('Audio queue is full')
        c.send_waiters += 1
        try:
            async with c.send_lock:
                if (self.call is not c or c.state != 'in_call' or not c.talking
                        or c.talk_segment != segment):
                    return
                if not c.outgoing_budget.allow(len(pcm)):
                    raise ValueError('Audio rate limit exceeded')
                try:
                    await asyncio.wait_for(c.socket.send_bytes(pcm), AUDIO_IO_TIMEOUT)
                except TimeoutError:
                    self._audio_send_timed_out(c)
                    raise ValueError('Audio connection lost') from None
        finally:
            c.send_waiters -= 1

    async def set_talk(self, owner, on, segment=0, *, call_id=None):
        c = self._call_for_action(call_id)
        if not c or c.owner is not owner or c.state != 'in_call' or not (c.socket or c.broadcast):
            raise ValueError('No active call for this connection')
        c.talking = on
        c.talk_segment = segment
        if c.broadcast is not None:
            self._queue_broadcast(c, on)
            self._publish_state()
            return
        async with c.send_lock:
            if self.call is c and c.state == 'in_call' and c.talking == on and c.talk_segment == segment:
                try:
                    await asyncio.wait_for(c.socket.send_json({'type': 'talk', 'on': on}), AUDIO_IO_TIMEOUT)
                except TimeoutError:
                    self._audio_send_timed_out(c)
                    raise ValueError('Audio connection lost') from None

    def _audio_send_timed_out(self, c):
        # A kiosk that stops reading would otherwise wedge push-to-talk
        # behind the send lock until the in-call cap expires.
        _LOGGER.warning('Kiosk audio send timed out; ending the call')
        if self.call is c:
            self.last_reason = 'Audio connection lost'
            self._spawn(self.end(notify_peer=True, expected=c))
