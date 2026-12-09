"""Local process cleanup and display isolation regression checks."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from harness import Instance, screen


class LifecycleTests(unittest.TestCase):
    def test_stalled_process_is_killed_and_reaped(self):
        from harness import stop_process

        proc = subprocess.Popen([sys.executable, '-u', '-c',
                                 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                                 'print("ready"); time.sleep(30)'], stdout=subprocess.PIPE, text=True)
        assert proc.stdout is not None
        try:
            self.assertEqual(proc.stdout.readline().strip(), 'ready')
            stop_process(proc, signal.SIGTERM, .1)
            self.assertEqual(proc.returncode, -signal.SIGKILL)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()

    @unittest.skipUnless(all(shutil.which(cmd) for cmd in ('Xvfb', 'xauth', 'xdpyinfo')),
                         'requires Xvfb, xauth, and xdpyinfo')
    def test_only_authenticated_clients_can_connect_to_demo_display(self):
        with TemporaryDirectory() as folder, screen(Path(folder)) as handle:
            self.assertIsInstance(handle, tuple, 'the display has no per-run authority file')
            display, auth = handle
            args = ['xdpyinfo', '-display', display]
            rejected = subprocess.run(args, env=dict(os.environ, XAUTHORITY=str(Path(folder) / 'missing')),
                                      capture_output=True, timeout=5)
            accepted = subprocess.run(args, env=dict(os.environ, XAUTHORITY=str(auth)),
                                      capture_output=True, timeout=5)
            self.assertNotEqual(rejected.returncode, 0, 'unauthenticated client connected')
            self.assertEqual(accepted.returncode, 0, accepted.stderr)


class InstanceCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_resources_close_even_if_announcer_stop_fails(self):
        instance = Instance(Path('unused'), Path('unused'))
        instance.announcer = SimpleNamespace(stop=AsyncMock(side_effect=RuntimeError('announcer failed')))
        instance.hass = SimpleNamespace(async_stop=AsyncMock())
        instance.kiosk_runner = SimpleNamespace(cleanup=AsyncMock())
        with self.assertRaisesRegex(RuntimeError, 'announcer failed'):
            await instance.stop()
        instance.hass.async_stop.assert_awaited_once_with(force=True)
        instance.kiosk_runner.cleanup.assert_awaited_once()


@unittest.skipUnless(shutil.which('pulseaudio') and shutil.which('pactl'), 'requires PulseAudio tools')
class AudioIsolationTests(unittest.TestCase):
    def test_two_demo_servers_do_not_share_playback_or_sink_state(self):
        from harness import audio_server

        with TemporaryDirectory() as folder:
            first_logs = Path(folder) / 'first'
            second_logs = Path(folder) / 'second'
            first_logs.mkdir()
            second_logs.mkdir()
            with audio_server(first_logs) as (first, sink), audio_server(second_logs) as (second, _):
                self.assertNotEqual(first, second)
                self.assertEqual(Path(first.removeprefix('unix:')).parent.stat().st_mode & 0o777, 0o700)
                subprocess.run(['pactl', '-s', first, 'set-sink-volume', sink, '45%'], check=True, timeout=5)

                def volume(server):
                    data = subprocess.check_output(['pactl', '-s', server, '-f', 'json', 'list', 'sinks'], timeout=5)
                    return json.loads(data)[0]['volume']['front-left']['value_percent']

                self.assertEqual(volume(first), '45%')
                self.assertEqual(volume(second), '100%')
            self.assertFalse(Path(first.removeprefix('unix:')).exists())
            self.assertFalse(Path(second.removeprefix('unix:')).exists())

    @unittest.skipUnless(shutil.which('pacat'), 'requires pacat')
    def test_starting_demo_audio_does_not_move_an_existing_stream(self):
        from harness import audio_server, stop_process

        def inputs(server):
            return subprocess.check_output(['pactl', '-s', server, 'list', 'short', 'sink-inputs'], timeout=5).strip()

        with TemporaryDirectory() as folder:
            first_logs, second_logs = (Path(folder) / name for name in ('first', 'second'))
            first_logs.mkdir()
            second_logs.mkdir()
            with audio_server(first_logs) as (first, sink):
                player = subprocess.Popen(['pacat', '--playback', '--raw', f'--server={first}',
                                           f'--device={sink}', '/dev/zero'], stderr=subprocess.DEVNULL)
                try:
                    for _ in range(30):
                        if original := inputs(first):
                            break
                        time.sleep(.1)
                    else:
                        self.fail('test stream did not start')
                    with audio_server(second_logs) as (second, _):
                        self.assertEqual(inputs(first), original)
                        self.assertEqual(inputs(second), b'')
                finally:
                    stop_process(player, signal.SIGTERM, 5)


if __name__ == '__main__':
    unittest.main()
