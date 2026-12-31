"""Call-scoped RTSP/G.711 backchannel transport for go2rtc.

It accepts already encoded, paced G.711 packets; it does not capture audio.
"""
import asyncio
import re
import secrets
import struct
from urllib.parse import urlsplit, urlunsplit

IDLE_KEEPALIVE = 25  # go2rtc closes passive RTSP sockets after 60 seconds of no input.


class BackchannelError(Exception):
    """A backchannel could not be established or used."""


def _speaker_track(sdp):
    for section in re.split(r'(?=^m=)', sdp, flags=re.M):
        lines = section.splitlines()
        if not lines or not lines[0].startswith('m=audio ') or 'a=sendonly' not in lines:
            continue
        payloads = lines[0].split()[3:]
        control = next((line[10:] for line in lines if line.startswith('a=control:')), None)
        for line in lines:
            match = re.fullmatch(r'a=rtpmap:(\d+) (PCMA|PCMU)/8000(?:/1)?', line, re.I)
            if match and match[1] in payloads and 0 <= int(match[1]) <= 127 and control:
                return control, int(match[1]), match[2].upper()
    raise BackchannelError('No supported send-only G.711 speaker track')


class Backchannel:
    """Explicitly started and closed speaker socket; no I/O during construction."""

    def __init__(self, url):
        parts = urlsplit(url)
        if (parts.scheme != 'rtsp' or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.fragment or not parts.path
                or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
            raise ValueError('Expected an RTSP URL without credentials or control characters')
        try:
            port = parts.port or 554
        except ValueError as err:
            raise ValueError('Invalid RTSP port') from err
        if not 1 <= port <= 65535:
            raise ValueError('Invalid RTSP port')
        self._parts = parts
        self._port = port
        self._url = url
        self._aggregate = urlunsplit((parts.scheme, parts.netloc, parts.path, '', ''))
        self._reader = self._writer = None
        self._cseq = 0
        self._sequence = secrets.randbits(16)
        self._timestamp = secrets.randbits(32)
        self._ssrc = secrets.randbits(32)
        self._lock = asyncio.Lock()
        self._generation = 0
        self._starting = False
        self.codec = None
        self._payload = self._channel = None
        self._session = None
        self._last_write = 0.0
        self._keepalive_interval = IDLE_KEEPALIVE

    async def _write_request(self, method, target, headers=''):
        writer = self._writer
        if writer is None:
            raise BackchannelError('Backchannel is not active')
        self._cseq += 1
        writer.write((f'{method} {target} RTSP/1.0\r\nCSeq: {self._cseq}\r\n'
                      f'Require: www.onvif.org/ver20/backchannel\r\n{headers}\r\n').encode())
        await writer.drain()
        self._last_write = asyncio.get_running_loop().time()

    async def _request(self, method, target, headers=''):
        reader = self._reader
        if reader is None:
            raise BackchannelError('Backchannel is not active')
        await self._write_request(method, target, headers)
        raw = await reader.readuntil(b'\r\n\r\n')
        if len(raw) > 16384:
            raise BackchannelError('RTSP response headers too large')
        lines = raw.decode('ascii').split('\r\n')
        if not re.fullmatch(r'RTSP/1\.0 200(?: .*)?', lines[0]):
            raise BackchannelError(f'{method} failed')
        fields = {}
        for line in lines[1:]:
            if not line:
                continue
            name, sep, value = line.partition(':')
            if not sep:
                raise BackchannelError('Invalid RTSP response')
            fields[name.lower()] = value.strip()
        if fields.get('cseq') != str(self._cseq):
            raise BackchannelError('Unexpected RTSP response sequence')
        length = int(fields.get('content-length', '0'))
        if not 0 <= length <= 65536:
            raise BackchannelError('Invalid RTSP response length')
        return fields, await reader.readexactly(length)

    async def start(self):
        """Open only after call acceptance. Failure always closes the socket."""
        if self._writer is not None or self._starting:
            raise BackchannelError('Backchannel already started')
        self._starting = True
        generation = self._generation
        try:
            async with asyncio.timeout(5):
                self._reader, self._writer = await asyncio.open_connection(self._parts.hostname, self._port, limit=16384)
                if generation != self._generation:
                    raise BackchannelError('Backchannel closed during connection')
                headers, body = await self._request('DESCRIBE', self._url, 'Accept: application/sdp\r\n')
                track, self._payload, self.codec = _speaker_track(body.decode('utf-8'))
                base = headers.get('content-base', self._aggregate).rstrip('/')
                base_parts = urlsplit(base)
                if (base_parts.scheme != 'rtsp' or base_parts.hostname != self._parts.hostname
                        or (base_parts.port or 554) != self._port or base_parts.username is not None
                        or any(ord(c) <= 32 or ord(c) == 127 for c in base)):
                    raise BackchannelError('Unsafe RTSP content base')
                if not re.fullmatch(r'[A-Za-z0-9_.~=%-]+', track):
                    raise BackchannelError('Unsupported RTSP track address')
                headers, _ = await self._request('SETUP', base + '/' + track,
                    'Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n')
                session_header = headers.get('session', '')
                session = session_header.split(';', 1)[0]
                match = re.search(r'(?:^|;)\s*interleaved=(\d+)-(\d+)(?:;|$)', headers.get('transport', ''), re.I)
                if not re.fullmatch(r'[A-Za-z0-9_.-]+', session) or not match or int(match[1]) > 255 or int(match[2]) > 255:
                    raise BackchannelError('Invalid RTSP session or transport')
                channel = int(match[1])
                await self._request('PLAY', self._aggregate, f'Session: {session}\r\n')
                timeout = re.search(r';\s*timeout\s*=\s*([0-9]{1,4})\s*(?:;|$)', session_header, re.I)
                seconds = int(timeout[1]) if timeout else 0
                self._keepalive_interval = min(IDLE_KEEPALIVE, seconds / 2) if seconds else IDLE_KEEPALIVE
                self._session = session
                self._channel = channel
        except BaseException:
            await self.close()
            raise
        finally:
            self._starting = False

    async def send_g711(self, samples):
        """Send one 20 ms packet of encoded 8 kHz mono PCMA or PCMU."""
        if len(samples) != 160:
            raise ValueError('Expected exactly 160 G.711 samples')
        async with self._lock:
            if self._writer is None or self._channel is None:
                raise BackchannelError('Backchannel is not active')
            rtp = struct.pack('!BBHII', 0x80, self._payload, self._sequence, self._timestamp, self._ssrc) + samples
            self._writer.write(struct.pack('!BBH', 36, self._channel, len(rtp)) + rtp)
            async with asyncio.timeout(5):
                await self._writer.drain()
            self._last_write = asyncio.get_running_loop().time()
            self._sequence = (self._sequence + 1) & 0xffff
            self._timestamp = (self._timestamp + 160) & 0xffffffff

    async def wait_disconnected(self):
        """Keep the playing RTSP session alive while consuming control data."""
        reader = self._reader
        if reader is None or self._session is None:
            return
        loop = asyncio.get_running_loop()
        while self._reader is reader:
            deadline = self._last_write + self._keepalive_interval
            if loop.time() < deadline:
                try:
                    async with asyncio.timeout_at(deadline):
                        if not await reader.read(4096):  # RTCP and OPTIONS replies share this socket.
                            return
                except TimeoutError:
                    pass
                continue
            async with self._lock:
                if self._reader is not reader or self._session is None:
                    return
                if loop.time() >= self._last_write + self._keepalive_interval:
                    # go2rtc handles OPTIONS after PLAY. Keep the control and
                    # RTP writes serialized, but don't start another reader.
                    async with asyncio.timeout(5):
                        await self._write_request('OPTIONS', self._aggregate, f'Session: {self._session}\r\n')

    async def close(self):
        """Close immediately; go2rtc need not respond to TEARDOWN after PLAY."""
        self._generation += 1
        writer, self._writer = self._writer, None
        self._reader = None
        self._channel = None
        self._session = None
        if writer is not None:
            writer.close()
            try:
                async with asyncio.timeout(2):
                    await writer.wait_closed()
            except (TimeoutError, ConnectionError):
                pass
