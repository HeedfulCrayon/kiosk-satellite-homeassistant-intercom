# Phone video calls (#24)

The goal is to receive kiosk video calls and place video calls to a kiosk from the Home Assistant phone dashboard, while keeping voice calls and announcements working as they do today.

## Protocol and privacy

[Kiosk Satellite's intercom protocol](https://github.com/jxlarrea/kiosk-satellite/blob/bf6ba91babcbd01e11899a280922066ccd5ecfc5/docs/intercom.md#remote-api) advertises support through `identity.video`. That flag says the kiosk **can take video**, not that its camera is enabled. It's a discovery hint: the existing readiness status still applies, and the signed invite response must confirm compatibility for the particular call.

The phone dashboard's authenticated roster receives this boolean. An absent or invalid flag means voice-only. The caller opens a separate signed WebSocket carrying H.264 Annex B; audio keeps its own socket and lifecycle.

From the [demo environment](../../tools/demo/README.md), run `python tools/demo/probe_video_codec.py` to check two-way H.264 Annex B compatibility on the local Playwright Chromium build. It checks actual decoded pixels in each direction using FFmpeg and synthetic frames. This is not a kiosk interoperability test or proof of camera and codec support inside either Companion app.

An incoming kiosk may open its video socket while ringing, but the bridge relays pictures only after a dashboard connection answers and owns the call. In the other direction, the phone doesn't start its camera before the kiosk's signed answer. Only **Video call** and **Turn camera on** request the phone camera. A second subscription for the same Home Assistant user can see call state but cannot receive frames or control the camera. The browser closes codecs and tracks on call/stream replacement, hangup, or disconnection.

Video bytes travel on a separate same-origin binary WebSocket, outside Home Assistant's JSON WebSocket logs. The browser generates a random single-use secret and sends only its SHA-256 digest on the authenticated owner connection. It presents the secret in the short-lived media handshake, not in the URL. Camera controls use that same socket so an off or on request stays in order with video frames. The bridge does not persist frames.

Video frame sizes, bandwidth, and in-flight windows are capped. A dropped frame starts key-frame recovery rather than making later delta frames jump across the gap. Kiosk ACKs are cumulative and independent of the media queue. Video loss or unsupported codecs don't end the voice call, and announcements remain audio-only.

## Verification

- `python -m pytest -q`, `npm test`, and the real Home Assistant WebSocket check in `python -m tests.ha_smoke` cover ownership, congestion, camera cleanup, and call regressions.
- The [local recorder](../../tools/demo/README.md) scenario `video-calls` checks decoded pixels in Chromium for kiosk-to-phone video and in FFmpeg for phone-to-kiosk video. It verifies that disabling the phone camera stops its track while voice remains connected.
- Physical iOS and Android Companion apps with a real kiosk are a separate compatibility check, not a result of the simulation.
