"""Private display, mock kiosk, and Home Assistant setup used by each recording."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import secrets
import select
import signal
import subprocess
from tempfile import TemporaryDirectory
import time
import uuid
import zipfile

from aiohttp import ClientSession, web
from playwright.async_api import expect

HA = 'http://127.0.0.1:18124'
KIOSK_IP = '192.168.88.11'
KIOSK_PORT = 18977
KIOSK_ID = 'demo-kitchen'
KIOSK_NAME = 'Kitchen Kiosk'
COMPONENT = 'kiosk_phone_intercom'
WIDTH, HEIGHT = 1280, 800

CURSOR = '''() => {
  const install = () => {
    const cursor = document.createElement('div');
    cursor.id = 'demo-cursor';
    cursor.style.cssText = 'position:fixed;z-index:2147483647;width:15px;height:15px;border:2px solid #00b7f0;border-radius:100%;box-shadow:0 0 0 2px #0b1529b0;pointer-events:none;display:none;transform:translate(-50%,-50%)';
    document.body.append(cursor);
    addEventListener('pointermove', e => {
      cursor.style.left=e.clientX+'px';cursor.style.top=e.clientY+'px';cursor.style.display='block';
    }, {capture:true,passive:true});
    addEventListener('pointerdown', () => {
      cursor.animate([{scale:1},{scale:2.1,opacity:.20},{scale:1}],{duration:390});
    }, {capture:true,passive:true});
    const cap = document.createElement('div');
    cap.id = 'demo-caption';
    cap.style.cssText = 'position:fixed;z-index:2147483646;pointer-events:none;bottom:23px;left:50%;transform:translateX(-50%);background:#0d213a;color:#fff;border:1px solid #52c4f6;border-radius:14px;box-shadow:0 6px 18px #0005;padding:12px 20px;font:600 19px/1.32 system-ui,sans-serif;text-align:center;display:none;white-space:nowrap';
    document.body.append(cap);
  };
  if(document.body) install(); else addEventListener('DOMContentLoaded', install, {once:true});
}'''


def cmd(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def stop_process(process, sig, timeout):
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            process.send_signal(sig)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        process.wait()


def add_display_cookie(auth, display, cookie):
    # Pass the cookie on stdin, not in a command line visible to other users.
    cmd('xauth', '-f', auth, input=f'add {display} MIT-MAGIC-COOKIE-1 {cookie}\n', timeout=5)


@contextlib.contextmanager
def screen(folder):
    with TemporaryDirectory(prefix='x11-', dir=folder) as scratch, (folder / 'xvfb.log').open('w') as log:
        auth = Path(scratch) / 'authority'
        auth.touch(mode=0o600)
        cookie = secrets.token_hex(16)
        # Xvfb loads the cookie regardless of the entry's display number.
        # Add the real number for its clients once -displayfd reports it.
        add_display_cookie(auth, ':0', cookie)
        read, write = os.pipe()
        argv = [
            'Xvfb', '-displayfd', str(write), '-screen', '0',
            f'{WIDTH}x{HEIGHT}x24', '-dpi', '96', '-nolisten', 'tcp', '-noreset', '-auth', str(auth),
        ]
        if fonts := os.environ.get('DEMO_XVFB_FONT_PATH'):
            argv.extend(['-fp', fonts])
        try:
            xvfb = subprocess.Popen(argv, pass_fds=(write,), stdout=log, stderr=log)
        except OSError:
            os.close(read)
            raise
        finally:
            os.close(write)
        try:
            with os.fdopen(read) as ready:
                if not select.select([ready], [], [], 10)[0]:
                    raise RuntimeError('Xvfb did not start; see xvfb.log')
                display = ready.readline().strip()
            if not display.isdigit():
                raise RuntimeError('Xvfb failed; see xvfb.log')
            display = ':' + display
            if display != ':0':
                add_display_cookie(auth, display, cookie)
            yield display, auth
        finally:
            stop_process(xvfb, signal.SIGTERM, 10)


@contextlib.contextmanager
def audio_server(folder):
    # A sink on the host server can become its default and capture unrelated audio.
    # Start a daemon with no physical devices and one socket in a 0700 directory.
    with TemporaryDirectory(prefix='kiosk-audio-') as scratch, (folder / 'pulseaudio.log').open('w') as log:
        socket_path = Path(scratch) / 'native'
        if len(os.fsencode(socket_path)) > 107:
            raise RuntimeError('Temporary directory path is too long for the audio socket; set a shorter TMPDIR')
        server = f'unix:{socket_path}'
        name = 'kiosk_demo'
        config = Path(scratch) / 'demo.pa'
        config.write_text(f'load-module module-native-protocol-unix socket={json.dumps(str(socket_path))} auth-anonymous=true\n'
                          f'load-module module-null-sink sink_name={name} rate=48000 channels=2\n'
                          f'set-default-sink {name}\n', encoding='utf-8')
        unused_bus = f'unix:path={Path(scratch) / "no-dbus"}'
        env = dict(os.environ, HOME=scratch, XDG_RUNTIME_DIR=scratch, XDG_CONFIG_HOME=scratch,
                   PULSE_RUNTIME_PATH=scratch, PULSE_STATE_PATH=scratch,
                   DBUS_SESSION_BUS_ADDRESS=unused_bus, DBUS_SYSTEM_BUS_ADDRESS=unused_bus)
        for key in ('PULSE_SERVER', 'PULSE_CLIENTCONFIG'):
            env.pop(key, None)
        daemon = subprocess.Popen([
            'pulseaudio', '-n', '-F', config, '--daemonize=no', '--use-pid-file=no', '--exit-idle-time=-1',
            '--disable-shm=yes', '--disallow-module-loading', '--disallow-exit', '--log-target=stderr',
        ], stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env)
        try:
            deadline = time.monotonic() + 8
            while daemon.poll() is None and time.monotonic() < deadline:
                if socket_path.exists():
                    try:
                        if cmd('pactl', '-s', server, 'get-default-sink',
                               capture_output=True, timeout=1).stdout.strip() == name:
                            break
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                        pass
                time.sleep(.1)
            else:
                raise RuntimeError('Private audio server did not start; see pulseaudio.log')
            yield server, name
        finally:
            stop_process(daemon, signal.SIGTERM, 5)


@contextlib.contextmanager
def capture(folder, display, auth, audio_server_address, audio):
    file = folder / 'capture.mp4'
    with (folder / 'ffmpeg.log').open('w') as log:
        record = subprocess.Popen([
            'ffmpeg', '-hide_banner', '-loglevel', 'info', '-y',
            '-thread_queue_size', '512', '-f', 'x11grab', '-draw_mouse', '0',
            '-framerate', '24', '-video_size', f'{WIDTH}x{HEIGHT}', '-i', display + '.0',
            '-thread_queue_size', '1024', '-f', 'pulse', '-i', audio + '.monitor',
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '21', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-b:a', '128k', '-af', 'aresample=async=1',
            '-movflags', '+faststart', str(file),
        ], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
           env=dict(os.environ, XAUTHORITY=str(auth), PULSE_SERVER=audio_server_address))
        try:
            yield record
        finally:
            stop_process(record, signal.SIGINT, 25)
    if record.returncode not in (0, 255) or not file.is_file() or file.stat().st_size < 10000:
        raise RuntimeError('ffmpeg did not produce a usable MP4; see ffmpeg.log')


class Instance:
    def __init__(self, config, archive, *, video=False):
        self.config = config
        self.archive = archive
        self.intercom_key = secrets.token_urlsafe(18)
        self.push = []
        self.kiosk_runner = None
        self.announcer = None
        self.hass = None
        self.video = video
        self.video_peer = None

    async def start(self):
        from homeassistant import bootstrap, loader
        from homeassistant.auth.const import GROUP_ID_ADMIN
        from homeassistant.components.onboarding import OnboardingStorage, STORAGE_KEY, STORAGE_VERSION
        from homeassistant.components.onboarding.const import STEPS
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import entity_registry as er
        from homeassistant.setup import async_setup_component

        config = self.config
        with zipfile.ZipFile(self.archive) as archive:
            assert archive.testzip() is None
            archive.extractall(config)
        manifest = config / 'custom_components' / COMPONENT / 'manifest.json'
        assert json.loads(manifest.read_text())['domain'] == COMPONENT
        self.hass = hass = HomeAssistant(str(config))
        loader.async_setup(hass)
        await OnboardingStorage(hass, STORAGE_VERSION, STORAGE_KEY, private=True).async_save({'done': STEPS})
        cfg = {'homeassistant': {'name': 'Intercom Demo', 'unit_system': 'metric', 'time_zone': 'UTC',
                                'latitude': 0, 'longitude': 0, 'currency': 'USD', 'internal_url': HA},
               'http': {'server_host': '127.0.0.1', 'server_port': 18124},
               'api': {}, 'frontend': {}, 'config': {}, 'lovelace': {}, 'mobile_app': {}, 'network': {},
               'person': {}, 'webhook': {}}
        if await bootstrap.async_from_config_dict(cfg, hass) is None:
            raise RuntimeError('Home Assistant failed to initialize; check requirements.txt and the log above')
        if not {'frontend', 'mobile_app'} <= hass.config.components:
            raise RuntimeError('Home Assistant frontend or Mobile App failed to initialize')
        if not await async_setup_component(hass, COMPONENT, {}):
            raise RuntimeError('Kiosk intercom failed to load on the demo instance')
        user = await hass.auth.async_create_user('Demo Admin', group_ids=[GROUP_ID_ADMIN], local_only=True)
        refresh = await hass.auth.async_create_refresh_token(user, client_id=HA + '/')
        access = hass.auth.async_create_access_token(refresh)
        self.tokens = {'hassUrl': HA, 'clientId': HA + '/', 'access_token': access,
                       'refresh_token': refresh.token, 'expires': int(time.time() * 1000) + 1500000,
                       'expires_in': 1800, 'token_type': 'Bearer'}
        await hass.async_start()
        await self.kiosk_start()
        async with ClientSession(headers={'Authorization': 'Bearer ' + access}) as session:
            async with session.post(HA + '/api/mobile_app/registrations', json={
                'app_id': 'io.homeassistant.companion.android', 'app_name': 'Home Assistant', 'app_version': 'Demo',
                'device_id': 'local-demo-android', 'device_name': 'Demo Android', 'manufacturer': 'Demo',
                'model': 'Simulated phone', 'os_name': 'Android', 'os_version': '16', 'supports_encryption': False,
                'app_data': {'push_url': f'http://{KIOSK_IP}:{KIOSK_PORT}/push', 'push_token': secrets.token_urlsafe(16)},
            }) as response:
                if response.status != 201:
                    raise RuntimeError(f'Mobile App registration failed: {response.status} {await response.text()}')
        await hass.async_block_till_done()
        from custom_components.kiosk_phone_intercom.notifications import mobile_notify_target
        reg = er.async_get(hass)
        notify = [e for e in reg.entities.values() if e.platform == 'mobile_app' and e.domain == 'notify']
        assert len(notify) == 1 and mobile_notify_target(hass, notify[0].entity_id)
        from custom_components.kiosk_phone_intercom.network import async_available_networks
        networks = await async_available_networks(hass)
        assert len(networks) == 1, networks
        print(f'HA ready, companion target {notify[0].entity_id}, network {networks}', flush=True)
        async with ClientSession() as session, session.get(HA + '/kiosk_phone_intercom/card.js') as response:
            assert response.status == 200
            assert await response.read() == (manifest.parent / 'frontend/card.js').read_bytes()

    async def kiosk_start(self):
        from custom_components.kiosk_phone_intercom.auth import fingerprint
        from custom_components.kiosk_phone_intercom.mdns import Announcer, announcement
        if self.video:
            from video_peer import VideoPeer
            self.video_peer = VideoPeer(self.intercom_key, KIOSK_ID, KIOSK_NAME, KIOSK_IP, KIOSK_PORT)
            await self.video_peer.make_pattern()

        async def identity(request):
            return web.json_response({'id': KIOSK_ID, 'name': KIOSK_NAME, 'enabled': True,
                                      'key': fingerprint(self.intercom_key), 'dnd': False, 'video': self.video,
                                      'endpoint': {'port': KIOSK_PORT, 'tls': False}})

        async def push(request):
            self.push.append(await request.json())
            return web.json_response({})

        app = web.Application()
        app.router.add_get('/api/intercom/identity', identity)
        app.router.add_post('/push', push)
        if self.video_peer:
            self.video_peer.routes(app)
        self.kiosk_runner = web.AppRunner(app)
        await self.kiosk_runner.setup()
        await web.TCPSite(self.kiosk_runner, KIOSK_IP, KIOSK_PORT).start()
        self.announcer = Announcer(KIOSK_IP, announcement(KIOSK_ID, KIOSK_NAME, KIOSK_IP, KIOSK_PORT),
                                  announcement(KIOSK_ID, KIOSK_NAME, KIOSK_IP, KIOSK_PORT, 0))
        await self.announcer.start()

    def entry(self):
        entries = self.hass.config_entries.async_entries(COMPONENT)
        assert len(entries) == 1 and entries[0].state.value == 'loaded', entries
        return entries[0]

    async def broadcast(self, pcm=b'', *, dismiss=False, check_saved=False):
        from custom_components.kiosk_phone_intercom.auth import issue
        from aiohttp import WSMsgType
        port = self.entry().data['port']
        bridge = self.hass.data[COMPONENT]['entries'][self.entry().entry_id]['bridge']
        host = bridge.local_ip
        ident = 'demo-' + uuid.uuid4().hex[:10]
        token = lambda: issue(self.intercom_key, ident, KIOSK_ID, uuid.uuid4().hex)
        url = f'http://{host}:{port}/api/intercom'
        async with ClientSession() as session:
            async with session.post(url + '/call', headers={'Authorization': 'Bearer ' + token()},
                                    json={'kind': 'broadcast', 'call': ident, 'from': {
                                        'id': KIOSK_ID, 'name': KIOSK_NAME, 'port': KIOSK_PORT}}) as response:
                data = await response.json()
                assert response.status == 200 and data['status'] == 'listening', data
            async with session.ws_connect(url + '/audio/' + ident, params={'token': token()}) as ws:
                assert await asyncio.wait_for(ws.receive_json(), 3) == {'type': 'talk', 'on': False}
                await asyncio.sleep(.7)
                if dismiss:
                    msg = await asyncio.wait_for(ws.receive(), 8)
                    assert msg.type == WSMsgType.TEXT and json.loads(msg.data) == {'type': 'end'}, msg
                    return
                for n in range(0, len(pcm), 1024):
                    chunk = pcm[n:n + 1024]
                    await ws.send_bytes(chunk)
                    await asyncio.sleep(len(chunk) / 32000)
                await asyncio.sleep(.65)
                await ws.send_json({'type': 'end'})
                await asyncio.wait_for(ws.receive(), 4)
        assert bridge.call is None
        if check_saved:
            saved = bridge.snapshot()['announcements']
            assert saved and saved[-1]['name'] == KIOSK_NAME
            assert bridge.announcement_pcm(saved[-1]['id']) == pcm

    async def stop(self):
        async with contextlib.AsyncExitStack() as cleanup:
            if self.kiosk_runner:
                cleanup.push_async_callback(self.kiosk_runner.cleanup)
            if self.hass:
                cleanup.push_async_callback(self.hass.async_stop, force=True)
            if self.announcer:
                cleanup.push_async_callback(self.announcer.stop)


async def caption(page, text, delay=.65, *, side=False):
    await page.evaluate('''([text,side]) => {
      const node=document.querySelector('#demo-caption');
      node.textContent=text;
      Object.assign(node.style, side
        ? {left:'auto',right:'20px',top:'154px',bottom:'auto',width:'270px',transform:'none',whiteSpace:'normal'}
        : {left:'50%',right:'auto',top:'auto',bottom:'23px',width:'auto',transform:'translateX(-50%)',whiteSpace:'nowrap'});
      node.style.display=text ? 'block' : 'none';
    }''', [text, side])
    await asyncio.sleep(delay)


async def gather_ui(page, folder):
    await page.screenshot(path=folder / 'screen.png', timeout=5000)
    info = await page.evaluate('''() => {
      const rows=[];
      const walk=(root, trail=[])=>{
        for(const e of root.children ?? []){
          if(e.getBoundingClientRect().width && e.getBoundingClientRect().height && (
            e.matches('button, input, select, a, [role=button], [role=combobox], [role=option], ha-button, ha-list-item, ha-combo-box, ha-select, ha-selector, ha-switch, ha-dialog, h1, h2, h3') || e.tagName.includes('DIALOG')
          )) {rows.push([e.tagName, e.getAttribute('label'),e.getAttribute('aria-label'),e.getAttribute('placeholder'),e.textContent.trim().slice(0,130),trail.slice(-6).join('/')]);}
          walk(e,trail); if(e.shadowRoot) walk(e.shadowRoot,[...trail,e.tagName]);
        }
      }; walk(document); return rows.slice(-200);
    }''')
    print('UI', page.url, json.dumps(info, ensure_ascii=False), flush=True)


async def drive(scenario, title, page, instance, folder, display, auth, audio_server_address, audio):
    await page.goto(HA + '/config/integrations/dashboard', timeout=15000, wait_until='domcontentloaded')
    await page.get_by_role('button', name='Add integration', exact=False).first.wait_for(timeout=14000)
    pending = page.get_by_role('dialog', name='Confirm new HTTP server configuration')
    if await pending.is_visible():
        await page.locator('dialog-http-pending-config ha-button').filter(has_text='Confirm').click()
        await pending.wait_for(state='hidden')
    started = time.monotonic()
    audio_windows = {}

    def mark_audio(name, begin):
        # Allow for the short delay from process start to the first captured frame.
        audio_windows[name] = [max(0, begin - started - .75), time.monotonic() - started + .75]

    with capture(folder, display, auth, audio_server_address, audio) as ff:
        await asyncio.sleep(1.5)
        entry, dash, card = await setup(page, instance, title)
        await scenario(page, instance, entry, dash, card, mark_audio)
        assert ff.poll() is None, 'ffmpeg stopped before the end of the demo'
    if audio_windows:
        (folder / 'audio-windows.json').write_text(json.dumps(audio_windows))


async def setup(page, instance, title):
    await caption(page, title, 2.3)
    await caption(page, '1. PR build installed in custom_components · add the integration', 1.6)
    await page.get_by_role('button', name='Add integration', exact=False).first.click()
    search = page.get_by_placeholder('Search for a brand name')
    await search.press_sequentially('Kiosk Satellite', delay=45)
    await asyncio.sleep(.9)
    await page.get_by_role('button', name='Kiosk Satellite HomeAssistant Intercom', exact=False).click()
    flow = page.locator('dialog-data-entry-flow')
    phone_choice = flow.get_by_text('Phone intercom', exact=True)
    await flow.get_by_role('button', name='Authorized Home Assistant user', exact=False).or_(phone_choice).first.wait_for()
    if await phone_choice.is_visible():
        await phone_choice.click()
    await expect(flow.get_by_role('button', name='Authorized Home Assistant user', exact=False)).to_be_visible()
    await caption(page, 'Choose your Home Assistant user and use the kiosk’s shared key', .9, side=True)
    await flow.locator('input[type=password]').press_sequentially(instance.intercom_key, delay=40)
    await flow.locator('ha-selector-entity ha-picker-field button').first.click()
    await flow.locator('ha-list-item-option').filter(has_text='Demo Android').click()
    await asyncio.sleep(.65)
    phone = flow.locator('ha-form-string input')
    await phone.fill('Demo Phone')
    targets = flow.locator('ha-selector-entity ha-picker-field button')
    if await targets.count() > 1:
        await targets.last.scroll_into_view_if_needed()
        await caption(page, 'Use the Companion app notify entity. Speech-to-text is optional.', 2.1, side=True)
    else:
        await caption(page, 'Use the Companion app notify entity and name this phone', 2.1, side=True)
    await flow.locator('ha-button').filter(has_text='Submit').click()
    finish = flow.get_by_role('button', name='Skip and finish', exact=True)
    await expect(finish).to_be_visible(timeout=12000)
    await caption(page, 'Home Assistant created the virtual phone and its dashboard', 1.35, side=True)
    await finish.click()

    entry = instance.entry()
    print('UI setup complete: ' + entry.title, flush=True)
    assert entry.title == 'Demo Phone'
    dash = HA + entry.data['dashboard_path']
    await page.goto(dash, wait_until='domcontentloaded')
    card = page.locator('kiosk-phone-intercom-card')
    await expect(card.locator('.kiosk').filter(has_text=KIOSK_NAME).get_by_role('button', name='Call', exact=True)).to_be_enabled(timeout=20000)
    await caption(page, '2. Open Phone Intercom · the simulated Kitchen Kiosk is ready', 2.0)
    print('Verified setup: demo entry loaded and kiosk discovered', flush=True)
    return entry, dash, card
