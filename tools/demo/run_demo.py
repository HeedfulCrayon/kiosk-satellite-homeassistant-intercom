"""Child process started by record.py inside the demo network namespace."""
import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from playwright.async_api import async_playwright

from harness import CURSOR, HA, HEIGHT, WIDTH, Instance, audio_server, drive, gather_ui, screen
from scenarios import SCENARIOS


async def record(folder, archive, scenario, revision):
    with TemporaryDirectory(prefix='ha-config-', dir=folder) as config:
        instance = Instance(Path(config), archive, video=scenario == 'video-calls')
        try:
            await instance.start()
            with screen(folder) as (display, auth), audio_server(folder) as (server, audio):
                async with async_playwright() as pw:
                    env = dict(os.environ, DISPLAY=display, XAUTHORITY=str(auth), PULSE_SERVER=server, PULSE_SINK=audio)
                    env.pop('WAYLAND_DISPLAY', None)
                    env.pop('DBUS_SESSION_BUS_ADDRESS', None)
                    media_args = ['--use-fake-device-for-media-stream'] if scenario in ('phone-announcement', 'video-calls') else []
                    browser = await pw.chromium.launch(
                        headless=False, env=env, ignore_default_args=['--mute-audio'],
                        args=['--ozone-platform=x11', '--kiosk', '--window-position=0,0',
                              f'--window-size={WIDTH},{HEIGHT}', '--disable-background-networking',
                              '--autoplay-policy=no-user-gesture-required', *media_args],
                    )
                    try:
                        context = await browser.new_context(no_viewport=True, color_scheme='light')
                        if media_args:
                            permissions = ['microphone', 'camera'] if scenario == 'video-calls' else ['microphone']
                            await context.grant_permissions(permissions, origin=HA)
                        tokens = json.dumps(json.dumps(instance.tokens))
                        await context.add_init_script(f'''if (location.origin === {json.dumps(HA)}) {{
                          localStorage.setItem('hassTokens', {tokens});
                          localStorage.setItem('selectedLanguage', '"en"');
                          ({CURSOR})();
                        }}''')
                        page = await context.new_page()
                        page.set_default_timeout(7000)
                        try:
                            title = f'Kiosk Intercom · {revision[:12]}'
                            await drive(SCENARIOS[scenario], title, page, instance, folder, display, auth, server, audio)
                        except Exception:
                            with contextlib.suppress(Exception):
                                await gather_ui(page, folder)
                            raise
                    finally:
                        await browser.close()
        finally:
            await instance.stop()


if __name__ == '__main__':
    if not __debug__:
        sys.exit('Run the demo with assertions enabled (no Python -O or PYTHONOPTIMIZE).')
    logging.basicConfig(level=logging.ERROR)
    output, archive, scenario, revision = sys.argv[1:]
    asyncio.run(record(Path(output), Path(archive), scenario, revision))
