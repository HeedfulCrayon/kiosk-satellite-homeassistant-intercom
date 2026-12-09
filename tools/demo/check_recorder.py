"""Fast local recorder checks: python -m unittest discover -s tools/demo -p 'check_*.py'."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import record
from record import COMPONENT, DemoError, build_archive, resolve_checkout

SCRIPT = Path(__file__).with_name('record.py')


class RecorderTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / 'fixture checkout'
        self.repo.mkdir()
        self.component = self.repo / COMPONENT
        (self.component / 'frontend').mkdir(parents=True)
        (self.component / 'manifest.json').write_text(json.dumps({'domain': COMPONENT.name, 'version': '1.2.3'}))
        (self.component / 'frontend/card.js').write_text('export const message = "original";\n')
        (self.repo / 'outside.txt').write_text('Not part of the package')
        self.git('init', '--quiet')
        self.commit()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.repo, *args], text=True).strip()

    def commit(self):
        self.git('add', '-A')
        self.git('-c', 'user.name=Demo', '-c', 'user.email=demo@example.invalid', 'commit', '-qm', 'Fixture')

    def test_package_uses_the_requested_commit_and_only_integration_files(self):
        root, first_sha = resolve_checkout(self.repo)
        (self.component / 'frontend/card.js').write_text('export const message = "new";\n')
        self.commit()
        archive = self.root / 'build.zip'
        build_archive(root, first_sha, archive)
        with ZipFile(archive) as package:
            paths = {item.filename for item in package.infolist() if not item.is_dir()}
            self.assertEqual(paths, {str(COMPONENT / 'manifest.json'), str(COMPONENT / 'frontend/card.js')})
            self.assertIn(b'original', package.read(str(COMPONENT / 'frontend/card.js')))

    def test_tracked_integration_changes_are_rejected(self):
        (self.component / 'frontend/card.js').write_text('dirty')
        with self.assertRaisesRegex(DemoError, 'tracked changes'):
            resolve_checkout(self.repo)

    def test_committed_symlink_is_not_installed(self):
        (self.component / 'outside-link').symlink_to(self.repo / 'outside.txt')
        self.commit()
        root, revision = resolve_checkout(self.repo)
        with self.assertRaisesRegex(DemoError, 'regular.*file'):
            build_archive(root, revision, self.root / 'build.zip')

    def test_demo_child_receives_only_runtime_environment(self):
        child_home = self.root / 'fixture home'
        cache = child_home / 'browser cache'
        launch_env = {
            'HOME': str(child_home), 'XDG_CACHE_HOME': str(cache), 'PATH': '/tools/bin:/usr/bin',
            'DEMO_XVFB_FONT_PATH': '/demo/fonts', 'GITHUB_TOKEN': 'fixture-token',
            'AWS_SECRET_ACCESS_KEY': 'fixture-secret', 'OPENAI_API_KEY': 'fixture-key',
            'SSH_AUTH_SOCK': '/fixture/agent.sock', 'UNRELATED_SETTING': 'fixture-value',
        }
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch.dict(os.environ, launch_env, clear=True),
            patch.object(sys, 'argv', [str(SCRIPT), '--checkout', str(self.repo),
                                       '--output-dir', str(self.root / 'runs')]),
            patch.object(record, 'check_prerequisites'),
            patch.object(record, 'build_archive'),
            patch.object(record, 'resolve_checkout', return_value=(self.repo, 'a' * 40)),
            patch.object(record.subprocess, 'run') as launch,
        ):
            def finish_capture(args, *, cwd, **kwargs):
                (cwd / 'capture.mp4').touch()
                return subprocess.CompletedProcess(args, 0)

            launch.side_effect = finish_capture
            with patch.object(record, 'verify_video'):
                record.main()
        launch.assert_called_once()
        args, kwargs = launch.call_args
        self.assertEqual(args[0][0], 'unshare')
        self.assertEqual(kwargs['env'], {
            'HOME': str(kwargs['cwd']), 'PATH': '/tools/bin:/usr/bin', 'UV_OFFLINE': 'true',
            'DEMO_XVFB_FONT_PATH': '/demo/fonts', 'PLAYWRIGHT_BROWSERS_PATH': str(cache / 'ms-playwright'),
        })

    def test_unknown_scenario_fails_without_starting_a_demo(self):
        result = subprocess.run([sys.executable, SCRIPT, '--scenario', 'does-not-exist'], text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('invalid choice', result.stderr)
        self.assertNotIn('Run:', result.stdout)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg and ffprobe')
class RecorderAudioTests(unittest.TestCase):
    windows = {'live': [0.25, 1.25], 'replay': [1.75, 2.75]}

    def setUp(self):
        directory = TemporaryDirectory(prefix='recorder audio ')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def make_movie(self, movie, audio='anullsrc=r=48000:cl=stereo'):
        subprocess.run([
            'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-f', 'lavfi', '-i', 'color=s=64x64:r=10',
            '-f', 'lavfi', '-i', audio, '-t', '3', '-c:v', 'libx264', '-c:a', 'aac', movie,
        ], check=True, capture_output=True)

    def tone(self, *spans):
        active = '+'.join(f'between(t,{start},{end})' for start, end in spans)
        return f"aevalsrc=exprs='0.15*sin(2*PI*440*t)*({active})':s=48000"

    def run_cli(self, scenario, windows_json=None, **movie_options):
        run_process = subprocess.run

        def finish_capture(args, **kwargs):
            if args[0] != 'unshare':
                return run_process(args, **kwargs)
            folder = kwargs['cwd']
            self.make_movie(folder / 'capture.mp4', **movie_options)
            if windows_json is not None:
                (folder / 'audio-windows.json').write_text(windows_json, encoding='utf-8')
            return subprocess.CompletedProcess(args, 0)

        with (
            patch.object(sys, 'argv', [str(SCRIPT), '--checkout', str(self.root), '--output-dir',
                                       str(self.root), '--scenario', scenario]),
            patch.object(record, 'check_prerequisites'),
            patch.object(record, 'resolve_checkout', return_value=(self.root, 'a' * 40)),
            patch.object(record, 'build_archive'),
            patch.object(record.subprocess, 'run', side_effect=finish_capture),
        ):
            record.main()

    def test_announcements_cli_rejects_silent_aac_without_reporting_recording(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as error:
                self.run_cli('announcements', json.dumps(self.windows))
        self.assertEqual(error.exception.code, 1)
        self.assertIn('No audible live announcement', stderr.getvalue())
        self.assertNotIn('Recording:', stdout.getvalue())

    def test_announcements_cli_reports_recording_when_both_windows_are_audible(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.run_cli('announcements', json.dumps(self.windows), audio=self.tone((0.4, 1), (1.9, 2.5)))
        self.assertIn('Recording:', stdout.getvalue())

    def test_setup_cli_still_accepts_silent_aac_without_audio_windows(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.run_cli('setup')
        self.assertIn('Recording:', stdout.getvalue())

    def test_announcements_cli_rejects_missing_or_corrupt_audio_windows_json(self):
        for windows_json in (None, '{"live":'):
            with self.subTest(windows_json=windows_json):
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as error:
                        self.run_cli('announcements', windows_json)
                self.assertEqual(error.exception.code, 1)
                self.assertIn('audio-windows.json', stderr.getvalue())
                self.assertNotIn('Recording:', stdout.getvalue())

    def test_rejects_a_silent_window_even_when_other_parts_of_the_movie_are_audible(self):
        for silent, audible_span in (('live', (1.9, 2.5)), ('replay', (0.4, 1))):
            with self.subTest(silent=silent):
                movie = self.root / f'silent {silent}.mp4'
                self.make_movie(movie, self.tone(audible_span, (1.4, 1.6)))
                with self.assertRaisesRegex(DemoError, rf'No audible {silent} announcement'):
                    record.verify_audio_windows(movie, self.windows)

    def test_rejects_replay_window_extending_past_recorded_audio(self):
        movie = self.root / 'truncated replay.mp4'
        self.make_movie(movie, self.tone((0.4, 1), (1.9, 2.5)))
        with self.assertRaisesRegex(DemoError, 'replay audio window.*outside'):
            record.verify_audio_windows(movie, self.windows | {'replay': [1.75, 3.5]})

    def test_rejects_invalid_window_metadata_before_decoding(self):
        invalid = (
            None, [], {}, {'live': [0, 1]},
            *(self.windows | {'live': window} for window in (
                '0,1', [0], [0, 1, 2], [False, 1], ['0', 1], [None, 1],
                [-1, 1], [1, 1], [1, 0], [float('nan'), 1], [0, float('inf')],
                [0, 10**400], [0, 2], [3, 4],
            )),
        )
        for windows in invalid:
            with self.subTest(windows=windows), self.assertRaises(DemoError):
                record.verify_audio_windows(self.root / 'not opened.mp4', windows)


if __name__ == '__main__':
    unittest.main()
