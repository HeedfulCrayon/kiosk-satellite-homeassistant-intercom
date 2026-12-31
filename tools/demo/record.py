"""Record a local Home Assistant demo from a trusted kiosk intercom checkout."""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import mkdtemp
from zipfile import ZipFile

COMPONENT = Path('custom_components/kiosk_phone_intercom')
TOOLS = Path(__file__).resolve().parent
SPEECH_SCENARIOS = ('announcements', 'announcement-controls', 'announcement-deletion')
SCENARIO_NAMES = ('setup', *SPEECH_SCENARIOS, 'phone-announcement', 'video-calls', 'go2rtc-doorbell')

# Isolate the demo LAN, not the filesystem. Only run trusted source code.
PRIVATE_LAN = '''
ip link set lo up
ip link add kiosk0 type dummy
ip addr add 192.168.88.10/24 dev kiosk0
ip addr add 192.168.88.11/24 dev kiosk0
ip link set kiosk0 up multicast on
ip route add 224.0.0.0/4 dev kiosk0
exec "$@"
'''


class DemoError(RuntimeError):
    pass


def git(checkout, *args):
    proc = subprocess.run(['git', '-C', checkout, *args], check=True, capture_output=True)
    return proc.stdout


def resolve_checkout(path):
    checkout = Path(os.fsdecode(git(path, 'rev-parse', '--show-toplevel').rstrip(b'\n')))
    revision = git(checkout, 'rev-parse', 'HEAD').decode().strip()
    if git(checkout, 'status', '--porcelain', '--untracked-files=no', '--', COMPONENT):
        raise DemoError('The integration has tracked changes. Check out a clean, committed revision to record.')
    return checkout, revision


def build_archive(checkout, revision, archive):
    tree = git(checkout, 'ls-tree', '-r', '-z', revision, '--', COMPONENT)
    files = set()
    for entry in filter(None, tree.split(b'\0')):
        meta, path = entry.split(b'\t', 1)
        if not meta.startswith((b'100644 blob ', b'100755 blob ')):
            raise DemoError(f'Integration entry must be a regular Git file: {os.fsdecode(path)}')
        files.add(os.fsdecode(path))
    needed = {str(COMPONENT / 'manifest.json'), str(COMPONENT / 'frontend/card.js')}
    if not needed <= files:
        raise DemoError('The selected revision does not contain the kiosk intercom integration.')
    git(checkout, 'archive', '--format=zip', f'--output={archive}', revision, str(COMPONENT))
    with ZipFile(archive) as package:
        actual = [member.filename for member in package.infolist() if not member.is_dir()]
        if len(actual) != len(files) or set(actual) != files or package.testzip() is not None:
            raise DemoError('The build archive does not contain exactly the tracked integration files.')
        if json.loads(package.read(str(COMPONENT / 'manifest.json'))).get('domain') != COMPONENT.name:
            raise DemoError('Integration manifest has the wrong domain.')


def check_prerequisites(scenario):
    if sys.platform != 'linux':
        raise DemoError('The local recorder requires Linux for Xvfb and the isolated demo network.')
    if not ((3, 14, 2) <= sys.version_info[:3] < (3, 15)) or not __debug__:
        raise DemoError('Use Python 3.14.2 or newer in the 3.14 series with assertions enabled.')
    required = ['git', 'ip', 'unshare', 'ffmpeg', 'ffprobe', 'pulseaudio', 'pactl', 'Xvfb', 'xauth']
    if scenario in SPEECH_SCENARIOS:
        required.append('espeak-ng')
    missing = [tool for tool in required if not shutil.which(tool)]
    if missing:
        raise DemoError('Missing tools on PATH: ' + ', '.join(missing) + '. See tools/demo/README.md.')
    if any(importlib.util.find_spec(pkg) is None for pkg in ('homeassistant', 'playwright')):
        raise DemoError('Install tools/demo/requirements.txt into the active Python 3.14 virtual environment.')


def verify_video(movie):
    info = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name:format=duration', '-of', 'json', movie,
    ]))
    if {stream['codec_name'] for stream in info['streams']} != {'h264', 'aac'} or float(info['format']['duration']) < 1:
        raise DemoError('Expected a non-empty H.264/AAC recording.')
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', movie, '-f', 'null', '-'], check=True)


def verify_audio_windows(movie, windows):
    """Check that both expected announcement intervals contain audible audio."""
    if not isinstance(windows, dict) or windows.keys() != {'live', 'replay'}:
        raise DemoError('Expected live and replay intervals in audio-windows.json.')
    intervals = {}
    for name in ('live', 'replay'):
        bounds = windows[name]
        if not isinstance(bounds, (tuple, list)) or len(bounds) != 2 or any(
            type(value) not in (int, float) for value in bounds
        ):
            raise DemoError(f'Invalid {name} audio window: expected two times in seconds.')
        try:
            start, end = map(float, bounds)
        except OverflowError:
            raise DemoError(f'Invalid {name} audio window: times are too large.') from None
        if not (0 <= start < end and math.isfinite(end)):
            raise DemoError(f'Invalid {name} audio window: expected finite 0 <= start < end.')
        intervals[name] = (start, end)
    if intervals['live'][1] > intervals['replay'][0]:
        raise DemoError('The live audio window must not overlap or follow the replay window.')

    sample_rate = 16000
    for name, (start, end) in intervals.items():
        # Trim before measuring: audio elsewhere in the recording must not count.
        filters = (f'atrim=start={start:.6f}:end={end:.6f},'
                   f'aformat=sample_rates={sample_rate}:channel_layouts=stereo,volumedetect')
        result = subprocess.run([
            'ffmpeg', '-nostdin', '-hide_banner', '-nostats', '-v', 'info', '-xerror',
            '-i', Path(movie).absolute(), '-map', '0:a:0', '-af', filters, '-f', 'null', '-',
        ], check=True, capture_output=True, text=True, encoding='utf-8', errors='replace')
        # FFmpeg may log a zero-sample filter during initialization; only the
        # completed measurement reports both the sample count and mean volume.
        stats = re.search(
            r'^(\[Parsed_volumedetect_\d+ @ [^\]\n]+\]) n_samples: (\d+)\n'
            r'\1 mean_volume: (-?\d+(?:\.\d+)?) dB$', result.stderr, re.MULTILINE,
        )
        # Allow small capture-timestamp differences, but not a missing or truncated interval.
        if stats is None or int(stats[2]) / (sample_rate * 2) < end - start - 0.1:
            raise DemoError(f'The {name} audio window extends outside recorded audio ({start:g}–{end:g} s).')
        # Test the window's average level rather than a peak from a codec artifact.
        if float(stats[3]) < -50:
            raise DemoError(f'No audible {name} announcement in the recording ({start:g}–{end:g} s).')


def demo_environment(run):
    # The demo integration runs as local code. Inherit only the settings
    # needed to find runtimes, not tokens, agents, or host service settings.
    runtime_keys = (
        'PATH', 'LD_LIBRARY_PATH', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TMPDIR',
        'DEMO_XVFB_FONT_PATH', 'ESPEAK_DATA_PATH',
    )
    env = {key: os.environ[key] for key in runtime_keys if key in os.environ}
    browser_path = os.environ.get('PLAYWRIGHT_BROWSERS_PATH')
    if not browser_path:
        cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
        browser_path = str(cache / 'ms-playwright')
    if browser_path != '0':  # Playwright uses 0 for package-local browsers.
        browser_path = str(Path(browser_path).absolute())
    return dict(env, HOME=str(run), UV_OFFLINE='true', PLAYWRIGHT_BROWSERS_PATH=browser_path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, default=Path.cwd(), help='local Git worktree to demo (default: cwd)')
    parser.add_argument('--scenario', default='setup', choices=SCENARIO_NAMES,
                        help='baseline setup (default), live/replay, or live/replay with icon controls or deletion')
    parser.add_argument('--output-dir', type=Path, default=TOOLS.parents[1] / '.demo-runs',
                        help='directory to hold private per-run output (default: .demo-runs in this checkout)')
    options = parser.parse_args()
    run = None
    try:
        check_prerequisites(options.scenario)
        checkout, revision = resolve_checkout(options.checkout.resolve(strict=True))
        dest = options.output_dir.resolve()
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
        run = Path(mkdtemp(prefix=f'{stamp}-{revision[:12]}-{options.scenario}-', dir=dest))
        archive = run / 'integration.zip'
        print(f'Revision: {revision}\nScenario: {options.scenario}\nRun: {run}', flush=True)
        build_archive(checkout, revision, archive)
        env = demo_environment(run)
        subprocess.run([
            'unshare', '--user', '--map-root-user', '--net', '--', 'sh', '-ec', PRIVATE_LAN, 'intercom-demo',
            sys.executable, '-u', TOOLS / 'run_demo.py', run, archive, options.scenario, revision,
        ], cwd=run, env=env, check=True)
        movie = run / 'capture.mp4'
        verify_video(movie)
        if options.scenario in SPEECH_SCENARIOS:
            windows = run / 'audio-windows.json'
            try:
                audio_windows = json.loads(windows.read_text(encoding='utf-8'))
            except (OSError, ValueError) as exc:
                raise DemoError(f'Could not read {windows}: {exc}') from exc
            verify_audio_windows(movie, audio_windows)
            print('Verified audible live and replay audio', flush=True)
        print(f'Recording: {movie}', flush=True)
        if movie.stat().st_size > 10_000_000:
            print('Video exceeds 10 MB. Trim or compress it before attaching to a GitHub Free PR.', file=sys.stderr)
    except subprocess.CalledProcessError as exc:
        detail = f': {os.fsdecode(exc.stderr).strip()}' if exc.stderr else ''
        parser.exit(1, f'Recorder failed (exit {exc.returncode}){detail}. '
                       f'{f"Logs: {run}" if run else "See tools/demo/README.md."}\n')
    except (OSError, ValueError, DemoError) as exc:
        parser.exit(1, f'Recorder failed: {exc}\n')


if __name__ == '__main__':
    main()
