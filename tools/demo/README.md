# Local Home Assistant demo recorder

Record a real Home Assistant Core setup and a simulated kiosk for a trusted, committed revision. This is an optional local check, separate from the normal Python and frontend tests. It publishes nothing to GitHub on its own.

## Set up once

Use Linux with Python 3.14.2 or newer in the 3.14 series, Git, `ip`/`unshare`, Xvfb with X11 fonts and `xauth`, and FFmpeg with `x11grab`, PulseAudio input, `libx264`, and AAC. The recorder starts its own private `pulseaudio` process using `pactl` to check readiness. It doesn't use, start, or change your desktop audio service. The host must permit unprivileged Linux user/network namespaces. `espeak-ng` is used only for the announcement scenario.

For example, on Debian 13, install the system tools with:

```sh
sudo apt install git build-essential iproute2 xvfb xauth x11-utils xfonts-base ffmpeg pulseaudio pulseaudio-utils espeak-ng libturbojpeg0
```

From the repository root:

```sh
python3.14 -m venv .venv-demo
. .venv-demo/bin/activate
CC=gcc CXX=g++ LDSHARED='gcc -shared' python -m pip install -r tools/demo/requirements.txt
python -m playwright install --no-shell chromium
```

If Chromium reports missing system libraries, run `python -m playwright install-deps chromium` on a supported distro. Use a separate virtual environment; the recorder pins Home Assistant to the version in CI and preinstalls the additional components it needs to boot without internet access.

## Record a revision

```sh
python tools/demo/record.py                               # current checkout
python tools/demo/record.py --checkout ../pr-worktree       # a separate PR worktree
python tools/demo/record.py --checkout ../pr-worktree --scenario announcements
python tools/demo/record.py --checkout ../pr-worktree --scenario announcement-controls
python tools/demo/record.py --checkout ../pr-worktree --scenario announcement-deletion
python tools/demo/record.py --checkout ../pr-worktree --scenario phone-announcement
python tools/demo/record.py --checkout ../pr-worktree --scenario video-calls
python tools/demo/record.py --checkout ../pr-worktree --scenario go2rtc-doorbell
```

- **`setup`** adds the integration in the browser, sets up a demo phone, and checks that the dashboard discovers the simulated kiosk.
- **`announcements`** adds live playback, dismiss, and saved replay with synthesized speech, and checks that both playback intervals are audible in the MP4. Use a revision that implements those features. It doesn't enable Whisper or test real phones.
- **`announcement-controls`** also checks that starting playback replaces only the selected Play triangle with a Stop square, and clicking Stop returns it to Play.
- **`announcement-deletion`** also checks that cancelling keeps both recordings and confirming removes only the selected recording, including after a dashboard reload.
- **`phone-announcement`** starts an announcement from the actual dashboard and checks that two simulated receivers get non-silent PCM from Chromium’s simulated microphone while the button is held, then disconnect when the announcement ends. It does not use a physical phone or kiosk.
- **`video-calls`** checks the icon-only Call and Video call buttons, receives a synthetic kiosk picture after Answer, and initiates a call from the dashboard with Chromium's fake camera. It verifies that the simulated kiosk can decode the result and turns the camera off while keeping the voice call connected. Use a revision with the icon-only call controls; this scenario does not exercise a physical phone or kiosk. `python tools/demo/probe_video_codec.py` checks only H.264 encoding and decoding without launching Home Assistant or accessing a camera.
- **`go2rtc-doorbell`** adds a standalone go2rtc device through the Home Assistant UI, chooses a phone and simulated sensors, starts ringing with a button state change, and cancels the ring when the gate contact opens. It verifies that no media session opened while ringing; it does not test camera audio or a physical doorbell.

The recorder packages only the tracked integration files at the selected `HEAD`, rejects tracked integration edits, and prints the exact commit and verified MP4 path. The video and diagnostic logs go in a unique directory inside `.demo-runs/` by default; override with `--output-dir` if needed. On exit the recorder stops Home Assistant, Chromium, Xvfb, and its private audio server, and removes the temporary Home Assistant config. For failures, check the console, `xvfb.log`, `pulseaudio.log`, `ffmpeg.log`, and `screen.png` if present. If Xvfb is installed outside the normal system paths, `DEMO_XVFB_FONT_PATH` can point it at the X11 font directory.

The demo child starts with a fresh `HOME`, offline dependency loading, and only the environment settings needed to find runtimes and tools. It does not inherit API tokens, cloud credentials, or agent sockets.

**Only run trusted revisions locally.** The network namespace prevents the demo from contacting your LAN or Internet; neither it nor the filtered environment blocks access to host files. Use a disposable machine or VM for untrusted PR code. Do not point the recorder at a live Home Assistant installation.

Review the MP4 and attach it to the PR comment with the tested commit and scenario. Keep attachments under GitHub Free's 10 MB video limit. Share the recording, not the full run directory.

## Checks and possible CI follow-up

Run the local checks with `python -m unittest discover -s tools/demo -p 'check_*.py'`. The display-authentication check also needs `xdpyinfo` (provided by `x11-utils` on Debian). Run the recorder manually to verify the Home Assistant UI and video. To add a walkthrough, implement a coroutine in `scenarios.py` and expose it as a CLI scenario; reuse the same setup and capture code.

There is intentionally no Actions workflow. A later opt-in workflow could use a disposable standard Linux runner, after verifying namespace and display/audio support, and upload only the verified MP4 with short retention. Keep PR publishing separate from execution of PR code, and keep this out of required checks until it is reliable on hosted runners.
