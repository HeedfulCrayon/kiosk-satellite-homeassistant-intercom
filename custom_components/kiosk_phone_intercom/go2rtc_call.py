"""Outgoing-only door intercom using the existing signed kiosk protocol."""

import asyncio
from dataclasses import dataclass, field
import logging
import secrets

from aiohttp import ClientError, TCPConnector, web

from .auth import fingerprint, issue
from .bridge import AUDIO_IO_TIMEOUT, Bridge, Call, PHONE_VERSION, read_kiosk_json
from .go2rtc_backchannel import BackchannelError
from .go2rtc_media import Go2rtcMedia

_LOGGER = logging.getLogger(__name__)
RING_TIMEOUT = 30
CONNECT_TIMEOUT = 12
CALL_TIMEOUT = 600


@dataclass
class _Offer:
    call_id: str
    caller_id: str
    address: str = ''
    port: int = 0
    phase: str = 'probing'
    withdrawn: bool = False
    kind = 'call'
    video_available = False


@dataclass
class _DoorCall(Call):
    offers: dict[str, _Offer] = field(default_factory=dict)
    winner: _Offer | None = None
    media_task: asyncio.Task | None = None


class Go2rtcBridge(Bridge):
    """Ring the selected LAN peers; assign exactly one answer to the camera."""

    def __init__(self, key, local_ip, virtual_id, name, rtsp_url, ring_targets,
                 *, tls=False, ssl_context=None, media_factory=None):
        super().__init__(key, local_ip, 0, virtual_id, name, lambda *_: None, None,
                         tls=tls, ssl_context=ssl_context)
        self.call: _DoorCall | None = None
        self.ring_targets = tuple(dict.fromkeys(ring_targets))
        self.media_factory = media_factory or (lambda: Go2rtcMedia(rtsp_url))
        self._stopping = False
        self._invite_tasks = set()
        self._media_tasks = set()
        self._camera_lock = asyncio.Lock()

    def _outbound_connector(self):
        # Receivers send signed answers to the invite's observed TCP source.
        return TCPConnector(local_addr=(self.local_ip, 0))

    def app(self):
        # The caller opens the receiver's WebSocket. This door never accepts
        # incoming calls, audio, management or video sessions.
        app = web.Application(client_max_size=16384)
        app.router.add_get('/api/intercom/identity', self.identity)
        app.router.add_post('/api/intercom/call', self.incoming)
        app.router.add_post('/api/intercom/call/{call_id}', self.signal)
        return app

    async def identity(self, request):
        if not self._is_lan(request):
            raise web.HTTPForbidden()
        return web.json_response({'id': self.virtual_id, 'name': self.display_name, 'version': PHONE_VERSION,
                                  'enabled': True, 'endpoint': {'port': self.intercom_port, 'tls': self.tls},
                                  'key': fingerprint(self.key), 'dnd': False, 'video': False})

    async def incoming(self, request):
        raise web.HTTPForbidden()

    def ring(self):
        """Start only signaling; deliberately make no camera connection here."""
        if self._stopping or not self.discovery or self.session is None or self.call:
            return False
        offers = [_Offer(secrets.token_urlsafe(18), peer_id) for peer_id in self.ring_targets
                  if peer_id in self.discovery.peers]
        if not offers:
            return False
        self.last_reason = self.last_outcome = ''
        call = _DoorCall(secrets.token_urlsafe(18), '', '', 0, self.display_name, '',
                         state='calling', outgoing=True, offers={o.call_id: o for o in offers})
        self.call = call
        call.timer = self._spawn(self._deadline(call, RING_TIMEOUT, 'No answer', 'missed'))
        for offer in offers:
            task = self._spawn(self._invite(call, offer))
            self._invite_tasks.add(task)
            task.add_done_callback(self._invite_tasks.discard)
        self._publish_state()
        return True

    async def _deadline(self, call, delay, reason, outcome='ended'):
        await asyncio.sleep(delay)
        self._finish(call, reason, outcome=outcome)

    def _maybe_missed(self, call):
        if (self.call is call and call.winner is None
                and all(o.phase == 'done' for o in call.offers.values())):
            self._finish(call, 'No recipient answered', outcome='missed')

    async def _invite(self, call, offer):
        discovery, session = self.discovery, self.session
        assert discovery is not None and session is not None  # ring() requires both.
        peer = discovery.peers.get(offer.caller_id)
        if peer is not None:
            await discovery.probe(peer)
        if (self.call is not call or offer.withdrawn or peer is None or peer.status != 'ready'
                or discovery.peers.get(peer.kiosk_id) is not peer):
            offer.phase = 'done'
            self._maybe_missed(call)
            return
        offer.address, offer.port = peer.address, peer.intercom_port
        offer.phase = 'inviting'
        signed = issue(self.key, offer.call_id, self.virtual_id, secrets.token_urlsafe(12))
        scheme = 'https' if self.tls else 'http'
        url = f'{scheme}://{offer.address}:{offer.port}/api/intercom/call'
        unclear = False
        accepted = False
        try:
            async with session.post(url, json=self._invite_payload(offer),
                    headers={'Authorization': 'Bearer ' + signed}, allow_redirects=False,
                    ssl=False if self.tls else True) as response:
                if response.status == 200:
                    data = await read_kiosk_json(response)
                    accepted = isinstance(data, dict) and data.get('status') in {'ringing', 'auto'}
        except (ClientError, OSError, ValueError, TypeError, TimeoutError):
            # A timed out or malformed response may still have left a ring.
            unclear = True
        if call.winner is offer or offer.phase == 'done':
            return
        if accepted and self.call is call and not offer.withdrawn:
            offer.phase = 'ringing'
            return
        offer.phase = 'done'
        self._maybe_missed(call)
        if accepted or unclear:
            await self._send_signal(offer, 'cancel')

    def _withdraw(self, offer):
        offer.withdrawn = True
        if offer.phase == 'ringing':
            offer.phase = 'done'
            self._spawn(self._send_signal(offer, 'cancel'))
        # An in-flight POST must finish before cancellation so its eventual
        # ring cannot overtake the cancel. Explicit refusals need no signal.

    async def signal(self, request):
        if self.tls and not request.secure:
            return web.json_response({'status': 'tls'}, status=426)
        if not self._is_lan(request):
            raise web.HTTPForbidden()
        call_id = request.match_info['call_id']
        try:
            body = await asyncio.wait_for(request.json(), 3)
            action = body.get('action') if isinstance(body, dict) else None
        except (ValueError, TypeError, TimeoutError):
            raise web.HTTPBadRequest() from None
        call = self.call
        if call is None:
            raise web.HTTPForbidden()
        offer = call.offers.get(call_id)
        if (not offer or request.remote != offer.address or offer.withdrawn
                or offer.phase not in ('inviting', 'ringing', 'accepted')
                or action not in ('answer', 'decline', 'cancel', 'hangup', 'missed')
                or not self.verifier.verify(self._bearer(request), call_id, offer.caller_id)):
            raise web.HTTPForbidden()

        # No await between checking the current round and assigning its winner.
        if action == 'answer':
            if call.winner is not None:
                raise web.HTTPForbidden()
            call.winner, offer.phase = offer, 'accepted'
            call.caller_id, call.address, call.port = offer.caller_id, offer.address, offer.port
            call.state = 'connecting'
            self._arm(call, CONNECT_TIMEOUT, 'Unable to connect audio')
            for other in call.offers.values():
                if other is not offer:
                    self._withdraw(other)
            call.media_task = self._spawn(self._connect(call, offer))
            self._media_tasks.add(call.media_task)
            call.media_task.add_done_callback(self._media_tasks.discard)
            self._publish_state()
        elif call.winner is offer:
            self._finish(call, 'Call ended', notify_peer=False)
        else:
            offer.phase = 'done'
            self._maybe_missed(call)
        return web.json_response({'ok': True})

    def _arm(self, call, timeout, reason):
        call.timer.cancel()
        call.timer = self._spawn(self._deadline(call, timeout, reason))

    async def _connect(self, call, offer):
        ws = None

        def connected():
            if self.call is call:
                call.state = 'in_call'
                self._arm(call, CALL_TIMEOUT, 'Call timed out')
                self._publish_state()

        try:
            # A second accepted ring may arrive while the old call's FFmpeg
            # process and RTSP socket are still closing. Do not overlap them.
            async with self._camera_lock:
                ws = await self._open_outgoing_audio(offer.call_id, f'{offer.address}:{offer.port}')
                if self.call is call:
                    await self.media_factory().run(ws, connected)
        except (ClientError, OSError, ValueError, TimeoutError, BackchannelError) as exc:
            _LOGGER.debug('Door intercom media stopped: %s', type(exc).__name__)
        finally:
            reason = 'Unable to connect audio' if call.state == 'connecting' else 'Audio connection ended'
            self._finish(call, reason)
            if ws is not None:
                try:
                    async with asyncio.timeout(AUDIO_IO_TIMEOUT):
                        await ws.close()
                except (ClientError, OSError, TimeoutError):
                    pass

    def cancel(self, reason='Call cancelled'):
        """Withdraw a ring or terminate the camera session immediately."""
        if self.call is not None:
            self._finish(self.call, reason)

    def _finish(self, call, reason, *, notify_peer=True, outcome='ended'):
        if self.call is not call:
            return
        self.call = None
        self.last_reason, self.last_outcome = reason, outcome
        current = asyncio.current_task()
        for task in (call.timer, call.media_task):
            if task is not None and task is not current:
                task.cancel()
        for offer in call.offers.values():
            if offer is call.winner:
                if notify_peer:
                    self._spawn(self._send_signal(offer, 'hangup'))
            else:
                self._withdraw(offer)
        self._publish_state()

    async def end(self, notify_peer=True, action=None, owner=None, expected=None, call_id=None, outcome=None):
        call = self._call_for_action(call_id)
        if call is not None and (expected is None or expected is call):
            self._finish(call, 'Call ended', notify_peer=notify_peer, outcome=outcome or 'ended')

    def begin_shutdown(self):
        self._stopping = True
        self.cancel()

    async def stop(self):
        self.begin_shutdown()
        # Let outstanding signed POSTs settle and send any late cancels before
        # the shared session closes. Camera teardown does not wait for them.
        if tasks := self._invite_tasks | self._media_tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await super().stop()
