// Keep live audio bounded while allowing several network round trips in flight.
const MAX_AUDIO_IN_FLIGHT = 6;
const MAX_AUDIO_QUEUED = 6;
const PLAYBACK_AHEAD_SECONDS = 0.18;
const MAX_PLAYBACK_AHEAD_SECONDS = 0.75;
const ANNOUNCEMENT_ENDED = 'Announcement ended';
const MAX_VIDEO_BYTES = 256 * 1024;
const VIDEO_HEADER_BYTES = 9;
const VIDEO_SEQUENCE_BYTES = 4;
const VIDEO_FPS = 15;
const MAX_ENCODER_QUEUE = 4;
const MAX_VIDEO_BUFFERED = MAX_VIDEO_BYTES * 2;
const VIDEO_STABLE_MS = 10000;
const KIOSK_STATUS_LABELS = {
  ready:'Ready', checking:'Checking\u2026', off:'Intercom off', key:'Different intercom key',
  tls:'Encryption mismatch', dnd:'Do not disturb', unreachable:'Unreachable',
};

// Optional video must never rebuild the audio controls or interrupt held PTT.
class IntercomVideo {
  constructor(card) {
    this.card = card;
    this.remote = document.createElement('canvas');
    this.remote.className = 'intercom-remote';
    this.remote.setAttribute('role', 'img');
    this.remote.hidden = true;
    this.preview = document.createElement('video');
    this.preview.className = 'intercom-self';
    this.preview.muted = true;
    this.preview.autoplay = true;
    this.preview.playsInline = true;
    this.preview.hidden = true;
    this._onVisibility = () => {
      const s = this.session;
      if (document.hidden) {
        // Stop capture while hidden without hanging up; intent is
        // preserved so returning to the tab resumes the camera.
        if (s) {
          s.wasCapturing = s.wasCapturing || !!s.capture;
          this.stopCamera(s, true, false);
        }
        return;
      }
      if (s?.reconnecting && !s.media && !s.opening) {
        clearTimeout(s.retryTimer); s.retryTimer = null;
        this.openMedia(s);
      } else if (s?.wasCapturing && s.ready && !s.capture) {
        this.startCamera();
      }
    };
  }

  // The document listener is paired with the card lifecycle so a
  // removed card (and this video helper) is not retained forever.
  connect() { document.addEventListener('visibilitychange', this._onVisibility); }
  disconnect() { document.removeEventListener('visibilitychange', this._onVisibility); }

  canReceive() {
    return window.isSecureContext && !!window.crypto?.subtle &&
      typeof VideoDecoder === 'function' && typeof EncodedVideoChunk === 'function';
  }

  canSend() {
    return window.isSecureContext && !!window.crypto?.subtle && typeof navigator.mediaDevices?.getUserMedia === 'function' &&
      typeof VideoEncoder === 'function' && typeof VideoFrame === 'function';
  }

  sync(call, state, direction, owner, video) {
    const accepted = state === 'in_call' || (state === 'connecting' && direction !== 'outgoing');
    const active = owner && accepted && video?.available && (video.connected || video.reconnecting) && !video.failed && video.stream > 0;
    // Camera intent is scoped to the owned call: it survives a new
    // kiosk stream ID, but not ownership loss, hangup, or explicit off.
    const cameraIntent = active && this.session?.call === call &&
      !!(this.session.capture || this.session.wasCapturing);
    if (this.session && (!active || this.session.call !== call || this.session.stream !== video.stream)) this.close();
    if (active) {
      if (!this.session) {
        this.session = {call, stream:video.stream, lastKeyRequest:-Infinity, lastFrame:0, wasCapturing:cameraIntent};
        if (this.canReceive() || this.canSend()) this.openMedia(this.session);
      }
      const s = this.session;
      if (!video.remote_camera) this.resetDecoder(s);
      s.remoteCamera = video.remote_camera;
    }
    this.paint();
  }

  mount(panel) {
    this.panel = panel;
    panel.append(this.remote, this.preview);
    this.notice = document.createElement('p');
    this.notice.setAttribute('role', 'status');
    panel.append(this.notice);
    this.cameraButton = document.createElement('button');
    this.cameraButton.className = 'intercom-camera';
    this.cameraButton.type = 'button';
    this.cameraButton.onclick = () => {
      const s = this.session;
      if (s?.capture) this.stopCamera(s, true);
      else this.startCamera();
    };
    panel.append(this.cameraButton);
    this.paint();
  }

  paint() {
    if (!this.panel) return;
    const {card, session} = this;
    const link = card._videoState;
    const active = card._videoOwner && (link?.available || link?.failed);
    this.panel.hidden = !active;
    this.remote.setAttribute('aria-label', card._t('Video from {caller}', {caller:card._caller || card._t('Kiosk')}));
    this.preview.setAttribute('aria-label', card._t('Your camera preview'));
    this.cameraButton.hidden = card._state !== 'in_call' || !session?.ready || !this.canSend();
    const cameraLabel = card._t(session?.capture ? 'Turn camera off' : 'Turn camera on');
    if (this.cameraButton.textContent !== cameraLabel) this.cameraButton.textContent = cameraLabel;
    this.cameraButton.setAttribute('aria-pressed', String(!!session?.capture));
    const disconnected = link?.failed || session?.failed || (!link?.connected && !link?.reconnecting && link?.stream > 0);
    const reconnecting = !disconnected && (link?.reconnecting || session?.reconnecting);
    const status = !active || card._state === 'calling' ? ''
      : !this.canReceive() ? 'Video is not supported here. You can still talk.'
      : disconnected ? 'Video connection lost. You can still talk.'
      : reconnecting ? 'Reconnecting video\u2026'
      : !session?.ready ? 'Connecting video\u2026'
      : session.cameraError ? 'Could not start camera. You can still talk.'
      : session.remoteCamera && this.remote.hidden ? 'Waiting for kiosk video\u2026' : '';
    const text = card._t(status);
    if (this.notice.textContent !== text) this.notice.textContent = text;
    this.notice.hidden = !text;
  }

  async command(session, action, fields = {}) {
    return this.card._hass.callWS({type:'kiosk_phone_intercom/video', ...this.card._target(),
      call_id:session.call, stream:session.stream, action, ...fields});
  }

  async openMedia(s) {
    // Each open gets its own attempt ID: a timeout retry supersedes
    // the previous attempt on the same session, and late digest,
    // ticket, timer, or error continuations from a superseded
    // attempt must not close or overwrite the working socket.
    // A second open while one is already in flight coalesces.
    if (s.opening && !s.openSupersede) return;
    const attempt = s.openAttempt = (s.openAttempt || 0) + 1;
    s.opening = attempt;
    s.openSupersede = false;
    const current = () => this.session === s && s.openAttempt === attempt && !s.failed;
    s.openTimer = setTimeout(() => { if (current()) this.mediaFailed(s, attempt); }, 6500);
    try {
      // A JSON debug log only sees the digest, not the one-use media secret.
      const secret = crypto.getRandomValues(new Uint8Array(32));
      const hex = bytes => Array.from(bytes, byte => byte.toString(16).padStart(2,'0')).join('');
      const digest = hex(new Uint8Array(await crypto.subtle.digest('SHA-256', secret)));
      if (!current()) return;
      await this.command(s, 'open', {ticket_digest:digest});
      if (!current()) return;
      const url = new URL('/api/kiosk_phone_intercom/video', window.location.href);
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = s.media = new WebSocket(url, ['kiosk-intercom-video', hex(secret)]);
      ws.binaryType = 'arraybuffer';
      ws.addEventListener('message', ({data}) => {
        if (this.session !== s || s.media !== ws) return;
        if (typeof data === 'string') {
          let type;
          try { type = JSON.parse(data)?.type; } catch (_) { return; }
          if (type === 'ready' && !s.ready) {
            clearTimeout(s.openTimer);
            s.ready = true;
            s.readyAt = performance.now();
            s.reconnecting = false;
            this.paint();
            this.card._startRequestedVideo();
            if (s.wasCapturing) this.startCamera();  // Intent clears once capture runs.
          } else if (type === 'key' && s.capture) {
            s.capture.waitForKey = s.capture.forceKey = true;
          }
        } else if (s.ready && data instanceof ArrayBuffer) {
          this.receive(s, data);
        }
      });
      const failed = () => { if (s.media === ws && s.openAttempt === attempt) this.mediaFailed(s, attempt); };
      ws.addEventListener('error', failed);
      ws.addEventListener('close', failed);
    } catch (_) { if (current()) this.mediaFailed(s, attempt); }
    finally { if (s.opening === attempt) s.opening = 0; }
  }

  mediaFailed(s, attempt = s.openAttempt) {
    if (this.session !== s || s.retryTimer || attempt !== s.openAttempt) return;
    // Invalidate the failed attempt so its late continuations are
    // inert; the retry below is allowed to supersede it.
    s.openAttempt = (s.openAttempt || 0) + 1;
    s.opening = 0;
    // A dropped browser socket or tab refresh rejoins with a fresh
    // one-use ticket; only bounded retries make the failure terminal.
    // A ready handshake alone doesn't prove the socket is stable. A
    // sustained connection refills retries even with both cameras off.
    if (s.ready && performance.now() - s.readyAt >= VIDEO_STABLE_MS) s.attempts = 0;
    s.wasCapturing = s.wasCapturing || !!s.capture;
    this.closeMedia(s);
    this.stopCamera(s, false);
    this.resetDecoder(s);
    s.lastFrame = 0;
    s.attempts = (s.attempts || 0) + 1;
    if (s.attempts > 6) {
      s.failed = true;
      s.reconnecting = false;
      this.paint();
      return;
    }
    s.reconnecting = true;
    this.paint();
    const delay = Math.min(8000, 1000 * 2 ** (s.attempts - 1));
    s.retryTimer = setTimeout(() => {
      s.retryTimer = null;
      if (this.session === s) { s.openSupersede = true; this.openMedia(s); }
    }, delay);
  }

  closeMedia(s) {
    clearTimeout(s.openTimer);
    const ws = s.media;
    s.media = null;
    s.ready = false;
    ws?.close();
  }

  key(session) {
    const now = performance.now();
    if (now - session.lastKeyRequest < 750) return;
    session.lastKeyRequest = now;
    this.command(session, 'key').catch(() => {});
  }

  receive(s, packet) {
    if (packet.byteLength <= VIDEO_SEQUENCE_BYTES + VIDEO_HEADER_BYTES || packet.byteLength > VIDEO_SEQUENCE_BYTES + MAX_VIDEO_BYTES) return;
    const n = new DataView(packet).getUint32(0);
    if (n <= s.lastFrame) {
      // A rejoined stream restarts sequencing; reset decoder state.
      if (n !== 1) return;
      this.resetDecoder(s);
      s.lastFrame = 0;
    }
    s.lastFrame = n;
    this.command(s, 'ack', {n}).catch(() => {});
    if (!s.remoteCamera || !this.canReceive()) return;
    try {
      const header = new DataView(packet, VIDEO_SEQUENCE_BYTES, VIDEO_HEADER_BYTES);
      const width = header.getUint16(1), height = header.getUint16(3);
      if (!width || !height || width > 1920 || height > 1920 || width * height > 1920 * 1080) return;
      const key = (header.getUint8(0) & 1) !== 0;
      const data = new Uint8Array(packet, VIDEO_SEQUENCE_BYTES + VIDEO_HEADER_BYTES);
      // Annex B key frames carry SPS/PPS. Rotation/profile changes restart decoding.
      const codec = key && this.codec(data);
      const format = `${width}x${height}/${codec}`;
      if (key && !codec) { this.resetDecoder(s); this.key(s); return; }
      if (key && s.format !== format) this.resetDecoder(s);
      if (s.decoder?.decodeQueueSize >= 6) this.resetDecoder(s);
      if (!s.decoder) {
        if (!key) { this.key(s); return; }
        const decoder = new VideoDecoder({
          output: image => {
            try {
              if (this.session !== s || s.decoder !== decoder || !s.remoteCamera) return;
              if (this.remote.width !== width) this.remote.width = width;
              if (this.remote.height !== height) this.remote.height = height;
              this.remote.getContext('2d').drawImage(image, 0, 0, width, height);
              if (this.remote.hidden) { this.remote.hidden = false; this.paint(); }
            } finally { image.close(); }
          },
          error: () => {
            if (this.session === s && s.decoder === decoder) {
              this.resetDecoder(s); this.key(s); this.paint();
            }
          },
        });
        s.decoder = decoder;
        s.format = format;
        decoder.configure({codec, codedWidth:width, codedHeight:height, optimizeForLatency:true});
      }
      s.decoder.decode(new EncodedVideoChunk({type:key ? 'key' : 'delta', timestamp:header.getUint32(5) * 1000, data}));
    } catch (_) { this.resetDecoder(s); this.key(s); this.paint(); }
  }

  codec(data) {
    let codec = '', pps = false;
    for (let i = 0; i + 3 < data.length; i++) {
      if (data[i] !== 0 || data[i+1] !== 0 || data[i+2] !== 1) continue;
      const nal = data[i+3] & 31;
      if (nal === 7 && i + 6 < data.length) {
        codec = 'avc1.' + Array.from(data.subarray(i + 4, i + 7), byte => byte.toString(16).padStart(2, '0')).join('');
      } else if (nal === 8) pps = true;
      if (codec && pps) return codec;
    }
    return '';
  }

  resetDecoder(session) {
    const decoder = session.decoder;
    session.decoder = null;
    session.format = '';
    if (decoder && decoder.state !== 'closed') decoder.close();
    if (!this.remote.hidden) this.remote.width = 0;
    this.remote.hidden = true;
  }

  requestEncoderKey(event) {
    const s = this.session;
    if (s?.call === event.call_id && s.stream === event.stream && s.capture) s.capture.forceKey = true;
  }

  async startCamera() {
    const s = this.session;
    if (this.card._state !== 'in_call' || !s?.ready || s.capture ||
        !this.canSend() || !this.card.isConnected || document.hidden) return;
    const capture = {forceKey:true, lastKeyAt:-Infinity, waitForKey:false};
    s.capture = capture;
    s.cameraError = false;
    this.paint();
    const current = () => this.session === s && s.capture === capture;
    try {
      const media = await navigator.mediaDevices.getUserMedia({audio:false, video:{
        facingMode:'user', width:{ideal:640, max:1280}, height:{ideal:480, max:1280}, frameRate:{ideal:VIDEO_FPS, max:VIDEO_FPS},
      }});
      if (!current() || document.hidden) {
        // A grant that resolves after hiding/transport loss must not
        // leave the camera hardware live; intent resumes on return.
        media.getTracks().forEach(track => track.stop());
        if (current()) { s.wasCapturing = true; this.stopCamera(s, true, false); }
        return;
      }
      capture.media = media;
      capture.deadline = setTimeout(() => this.cameraFailed(s, capture), 7000);
      for (const track of media.getTracks()) track.addEventListener('ended', () => this.cameraFailed(s, capture), {once:true});
      this.preview.srcObject = media;
      this.preview.hidden = false;
      await this.preview.play();
      if (!current()) return;
      if (document.hidden) { s.wasCapturing = true; this.stopCamera(s, true, false); return; }
      const width = this.preview.videoWidth, height = this.preview.videoHeight;
      if (!width || !height) throw new Error('No camera picture');
      const scale = Math.min(1, 640 / Math.max(width, height));
      const canvas = document.createElement('canvas');
      canvas.width = Math.max(2, Math.floor(width * scale / 2) * 2);
      canvas.height = Math.max(2, Math.floor(height * scale / 2) * 2);
      capture.canvas = canvas;
      capture.context = canvas.getContext('2d');
      const config = {codec:'avc1.42001f', width:canvas.width, height:canvas.height,
        bitrate:600000, framerate:VIDEO_FPS, latencyMode:'realtime', avc:{format:'annexb'}};
      if (!(await VideoEncoder.isConfigSupported(config)).supported) throw new Error('No H.264 encoder');
      if (!current()) return;
      if (document.hidden) { s.wasCapturing = true; this.stopCamera(s, true, false); return; }
      capture.encoder = new VideoEncoder({
        output: chunk => this.sendChunk(s, capture, chunk),
        error: () => this.cameraFailed(s, capture),
      });
      capture.encoder.configure(config);
      s.media.send(JSON.stringify({type:'camera',on:true}));
      capture.sentCameraOn = true;
      s.wasCapturing = false;
      clearTimeout(capture.deadline);
      capture.timer = setInterval(() => this.encode(s, capture), 1000 / VIDEO_FPS);
      this.encode(s, capture);
    } catch (_) { this.cameraFailed(s, capture); }
  }

  encode(s, capture) {
    if (this.session !== s || s.capture !== capture || document.hidden ||
        capture.encoder.encodeQueueSize >= MAX_ENCODER_QUEUE || s.media?.bufferedAmount >= MAX_VIDEO_BUFFERED) return;
    const now = performance.now();
    const keyFrame = capture.forceKey || now - capture.lastKeyAt >= 2000;
    const {canvas, context} = capture;
    try {
      context.drawImage(this.preview, 0, 0, canvas.width, canvas.height);
      const frame = new VideoFrame(canvas, {timestamp:Math.round(now * 1000)});
      capture.forceKey = false;
      if (keyFrame) capture.lastKeyAt = now;
      try { capture.encoder.encode(frame, {keyFrame}); }
      finally { frame.close(); }
    } catch (_) { this.cameraFailed(s, capture); }
  }

  sendChunk(s, capture, chunk) {
    if (this.session !== s || s.capture !== capture || s.media?.readyState !== WebSocket.OPEN || document.hidden) return;
    const key = chunk.type === 'key';
    if (s.media.bufferedAmount + chunk.byteLength + VIDEO_HEADER_BYTES > MAX_VIDEO_BUFFERED ||
        chunk.byteLength + VIDEO_HEADER_BYTES > MAX_VIDEO_BYTES) {
      capture.waitForKey = capture.forceKey = true;
      return;
    }
    if (capture.waitForKey && !key) return;
    capture.waitForKey = false;
    const bytes = new Uint8Array(chunk.byteLength + VIDEO_HEADER_BYTES);
    const header = new DataView(bytes.buffer);
    header.setUint8(0, key ? 1 : 0);
    header.setUint16(1, capture.canvas.width);
    header.setUint16(3, capture.canvas.height);
    header.setUint32(5, Math.floor(chunk.timestamp / 1000));
    chunk.copyTo(bytes.subarray(VIDEO_HEADER_BYTES));
    try { s.media.send(bytes); }
    catch (_) { this.mediaFailed(s); }
  }

  cameraFailed(s, capture) {
    if (this.session !== s || s.capture !== capture) return;
    s.cameraError = true;
    this.stopCamera(s, true);
  }

  stopCamera(s, notify, clearIntent = notify) {
    if (clearIntent) s.wasCapturing = false;  // Explicit off / camera failure.
    const capture = s.capture;
    if (!capture) return;
    s.capture = null;
    clearInterval(capture.timer);
    clearTimeout(capture.deadline);
    if (capture.encoder && capture.encoder.state !== 'closed') capture.encoder.close();
    capture.media?.getTracks().forEach(track => track.stop());
    this.preview.srcObject = null;
    this.preview.hidden = true;
    if (notify && capture.sentCameraOn && s.media?.readyState === WebSocket.OPEN) {
      try { s.media.send(JSON.stringify({type:'camera',on:false})); }
      catch (_) { this.mediaFailed(s); }
    }
    this.paint();
  }

  close() {
    const s = this.session;
    this.session = null;
    if (s) { s.openAttempt = (s.openAttempt || 0) + 1; s.opening = 0; }
    if (s) { clearTimeout(s.retryTimer); this.closeMedia(s); this.stopCamera(s, false); this.resetDecoder(s); }
    this.paint();
  }
}

class KioskPhoneIntercomCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode:'open'});
    this._state = 'idle'; this._kiosks = []; this._reason = ''; this._busy = false; this._sub = null; this._subscribing = false;
    this._audio = null; this._inflight = 0; this._audioQueue = []; this._audioGeneration = 0;
    this._nextPlay = 0; this._sourcePos = 0; this._talkEpoch = 0;
    this._metrics = {rtt: null, micDrops: 0, playbackRestarts: 0, playbackDrops: 0}; this._lastMetricUpdate = 0;
    this._mode = 'ptt'; this._talking = false; this._talkReady = false; this._talkQueue = Promise.resolve(); this._callId = '';
    this._inviteStatus = ''; this._kind = 'call'; this._callerId = ''; this._replying = false; this._live = true; this._announcements = [];
    this._pendingPlayback = []; this._drainingAudio = null; this._dismissedAnnouncement = null; this._savedReplay = null;
    this._announcementDelete = null;
    this._audibleAnnouncements = false;
    this._sendingAnnouncement = false; this._announcementOwner = false; this._startingAnnouncement = null;
    this._announcementHold = null; this._announcementRecipients = 0;
    this._video = new IntercomVideo(this);
    this._videoState = null; this._videoOwner = false; this._videoDial = null;
    this._closedVideoCall = '';
    this._listenAfterFailedHangup = '';
    this._cameraIntentCall = '';
    this._audioResume = null;
    this._audioResumeFailedFor = '';
    this._audioResumeNeeded = '';
    this._seenSnapshot = false;
    this._onTransportDisconnect = () => {
      // Temporary transport loss is not a hangup: close the media
      // session and stop capture, but let the reconnect snapshot for
      // the same call reopen video and audio (ownership handoff).
      this._clearVideo();
      const starting = this._startingAnnouncement;
      this._startingAnnouncement = null;
      this._setTalking(false);
      this._suspendMicrophone();
      if (this._sendingAnnouncement) this._announcementRecipients = 0;
      if (starting || this._sendingAnnouncement) this._render();
    };
    this._onBlur = () => { if (this._pttMode()) this._setTalking(false); };
    // The card DOM is rebuilt on every render, so the live region is a
    // persistent sibling appended once here; renders replace only the card
    // element, never removing/reinserting the region, or screen readers
    // may miss the change.
    this._card = null;
    this._liveRegion = document.createElement('div');
    this._liveRegion.className = 'intercom-live-region';
    this._liveRegion.setAttribute('aria-live', 'polite');
    this._liveRegion.setAttribute('aria-atomic', 'true');
    this._liveRegion.style.cssText = 'position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap';
    this.shadowRoot.append(this._liveRegion);
    this._onVisibility = () => {
      if (document.hidden) {
        // Hiding the tab (including the hide before a reload) stops
        // microphone/camera capture for privacy but keeps the call;
        // ownership handoff reclaims it after a refresh. Camera
        // suspension itself is handled by IntercomVideo.
        if (this._sendingAnnouncement) { this._setTalking(false); return; }
        if (this._state === 'idle') {
          if (this._audio || this._drainingAudio || this._savedReplay) { this._closeAudio(); this._render(); }
          return;
        }
        if (this._state !== 'listening') {
          this._setTalking(false);
          this._suspendMicrophone();
        }
        return;
      }
      this._audioResumeFailedFor = '';
      if (this._state === 'listening') this._ensurePlayback(true);
      this._ensureCallAudio();
      this._startRequestedVideo();
    };
    this._render();
  }
  setConfig(config) { this._entryId = config.entry_id; }
  _target() {
    return this._entryId ? {entry_id: this._entryId} : {dashboard_path: window.location.pathname};
  }
  getCardSize() { return 3; }
  set hass(value) { this._hass = value; this._setLanguage(value); this._subscribe(); }
  _t(text, values = {}) {
    const template = this._translations?.[text] || text;
    return template.replace(/\{(\w+)\}/g, (match, key) => values[key] ?? match);
  }
  _kioskStatus(status) {
    return Object.hasOwn(KIOSK_STATUS_LABELS, status) ? this._t(KIOSK_STATUS_LABELS[status]) : status || this._t('Unavailable');
  }
  _setError(error, template) {
    this._error = {message:error.message || String(error), template};
  }
  _errorText(details = this._error) {
    // A normal completion still drives audio draining, but is not a footer message.
    if (!details) return this._reason === ANNOUNCEMENT_ENDED ? '' : this._t(this._reason || '');
    const {message, template} = details;
    // The WebSocket API supplies readiness failures as a message plus a status code.
    const status = /^Kiosk is not ready: (.+)$/.exec(message)?.[1];
    const error = status ? this._t('Kiosk is not ready: {status}', {status:this._kioskStatus(status)}) : this._t(message);
    return template ? this._t(template, {error}) : error;
  }
  _setLanguage(hass) {
    const language = (hass?.language || 'en').toLowerCase().split(/[-_]/)[0];
    if (language === this._language) return;
    this._language = language;
    this._translations = null;
    if (language !== 'fr' || typeof fetch !== 'function') {
      this._refreshLanguage();
      return;
    }
    fetch('/kiosk_phone_intercom/frontend-translations/fr.json')
      .then(response => { if (!response.ok) throw new Error('Translation unavailable'); return response.json(); })
      .then(strings => {
        if (this._language !== language) return;
        this._translations = strings;
        // Never replace a held push-to-talk button.
        this._refreshLanguage();
      }).catch(() => {});
  }

  _refreshLanguage() {
    if (!this.isConnected) return;
    if (this._pttMode() && this._talking) {
      this._languagePending = true;
      return;
    }
    this._languagePending = false;
    this._render();
  }
  _playbackUnavailable() {
    if (!window.isSecureContext) return 'Announcement audio requires a secure HTTPS connection.';
    if (typeof AudioContext !== 'function') return 'This browser does not support announcement audio.';
    return '';
  }
  connectedCallback() { document.addEventListener('visibilitychange', this._onVisibility); this._video.connect(); window.addEventListener('blur', this._onBlur); this._subscribe(); }
  disconnectedCallback() {
    if (this._audio && this._callId) this._audioResumeNeeded = this._callId;
    this._seenSnapshot = false;
    this._clearVideo();
    document.removeEventListener('visibilitychange', this._onVisibility);
    this._video.disconnect();
    window.removeEventListener('blur', this._onBlur);
    this._subscriptionConnection?.removeEventListener?.('disconnected', this._onTransportDisconnect);
    this._subscriptionConnection = null;
    this._startingAnnouncement = null;
    this._setTalking(false);
    this._announcementRecipients = 0;
    this._closeAudio();
    this._announcementDelete = null;
    if (this._sub) { this._sub(); this._sub = null; }
  }
  async _subscribe() {
    if (!this.isConnected || !this._hass || this._sub || this._subscribing) return;
    this._subscribing = true;
    try {
      const {connection} = this._hass;
      if (this._subscriptionConnection !== connection) {
        this._subscriptionConnection?.removeEventListener?.('disconnected', this._onTransportDisconnect);
        this._subscriptionConnection = connection;
        connection.addEventListener?.('disconnected', this._onTransportDisconnect);
      }
      const unsub = await connection.subscribeMessage(event => this._event(event), {type:'kiosk_phone_intercom/subscribe', ...this._target()});
      if (!this.isConnected) unsub(); else this._sub = unsub;
    } catch(e) { this._setError(e, 'Intercom unavailable: {error}'); this._render(); }
    finally { this._subscribing = false; }
  }
  _event(e) {
    if (e.type === 'audio') { if (!this._sendingAnnouncement && this._live !== false) this._play(e.pcm); return; }
    if (e.type === 'video_key') { this._video.requestEncoderKey(e); return; }
    if (e.type === 'state') {
      if (!this._seenSnapshot) {
        this._seenSnapshot = true;
        // First snapshot already owning a call means this card
        // reclaimed it after a reload; reacquire its audio.
        if (e.owner === true && e.kind !== 'broadcast' &&
            ['calling', 'connecting', 'in_call'].includes(e.state)) this._audioResumeNeeded = e.call_id || '';
      }
      const previous = this._state, previousCaller = this._caller, previousCall = this._callId;
      const previousInviteStatus = this._inviteStatus, previousKind = this._kind;
      const previousAnnouncementOwner = this._announcementOwner;
      const previouslyHadListeners = this._announcementRecipients > 0;
      const sendingAnnouncement = e.kind === 'broadcast' && e.direction === 'outgoing';
      if (this._announcementHold && (!sendingAnnouncement || e.owner !== true ||
          e.state !== 'in_call' || !(e.recipients > 0) || e.call_id !== previousCall)) this._setTalking(false);

      this._state = e.state; this._caller = e.caller; this._callId = e.call_id || '';
      if (this._callId !== this._closedVideoCall) this._closedVideoCall = '';
      if (this._callId !== this._listenAfterFailedHangup) this._listenAfterFailedHangup = '';
      this._callVideo = e.kind !== 'broadcast' && this._callId ? e.video : null;
      this._callDirection = e.direction;
      this._videoOwner = e.owner === true;
      // Dial and Reply create playback before the outgoing call has an ID.
      if (this._videoOwner && e.kind !== 'broadcast' && this._audio?.callId !== undefined &&
          ['calling', 'connecting', 'in_call'].includes(e.state) && (previous === 'idle' || this._replying)) {
        this._audio.callId = this._callId;
      }
      this._syncCallVideo();
      if (this._cameraIntentCall && this._cameraIntentCall !== this._callId) this._cameraIntentCall = '';
      if (this._cameraIntentCall && this._video.session?.call === this._callId) {
        // Camera was on when transport/card was lost; restore intent
        // for the reopened session (ready handler or visibility
        // return starts capture; explicit off still clears it).
        this._video.session.wasCapturing = this._video.session.wasCapturing || !this._video.session.capture;
        this._cameraIntentCall = '';
        if (this._video.session.ready) this._video.startCamera();
      }
      const videoDial = this._videoDial;
      if (videoDial && e.kind !== 'broadcast' && this._videoOwner && this._callId &&
          (!videoDial.call || videoDial.call === this._callId)) {
        videoDial.call = this._callId;
        this._startRequestedVideo();
      } else if (videoDial && (e.state !== 'idle' || videoDial.call)) this._videoDial = null;
      if (previousCall !== this._callId) this._dismissedAnnouncement = null;
      this._inviteStatus = e.invite_status || '';
      this._kind = e.kind || 'call'; this._callerId = e.caller_id || '';
      this._sendingAnnouncement = sendingAnnouncement;
      this._announcementOwner = this._sendingAnnouncement && e.owner === true;
      this._announcementRecipients = e.recipients ?? 0;
      this._live = e.live !== false;
      this._audibleAnnouncements = e.audible_announcements !== false;
      this._announcements = Array.isArray(e.announcements) ? e.announcements : [];
      const isSaved = id => this._announcements.some(item => item.id === id);
      if (this._announcementDelete && (e.state !== 'idle' || !isSaved(this._announcementDelete.id))) {
        this._announcementDelete = null;
      }
      this._kiosks = Array.isArray(e.kiosks) ? e.kiosks : []; this._reason = e.reason || '';
      if (e.state === 'idle') this._audioResumeNeeded = '';
      this._ensureCallAudio();
      // Once the bridge publishes our call ID, only that call belongs to this
      // pending start. An unrelated call supersedes it without waiting for a reply.
      const starting = this._startingAnnouncement;
      if (starting) {
        if (this._announcementOwner && (!starting.callId || starting.callId === this._callId)) {
          starting.callId = this._callId;
        } else if (e.state !== 'idle' || starting.callId) {
          this._startingAnnouncement = null;
        }
      }

      // Reply replaces the announcement with an outgoing call. The idle
      // event in between must not drop the microphone just acquired.
      if (e.state === 'idle' && previous !== 'idle' && !this._replying) {
        this._closeAudio(previous === 'listening' && this._reason === ANNOUNCEMENT_ENDED);
      }
      if (this._savedReplay && (e.state !== 'idle' || !isSaved(this._savedReplay.id))) this._closeAudio();
      if (!['idle', 'listening'].includes(e.state)) this._stopDrainingAudio();
      if (e.state === 'in_call' && !this._pttMode() && !this._talking &&
          this._audio && !this._audio.micStopped) this._setTalking(true);
      // Roster and transcript updates are only shown in idle. Neither should
      // replace a held push-to-talk button during a call.
      if (e.state === 'idle' || previous !== e.state || previousCaller !== e.caller ||
          previousCall !== this._callId || previousInviteStatus !== this._inviteStatus ||
          previousKind !== this._kind || previousAnnouncementOwner !== this._announcementOwner ||
          (this._sendingAnnouncement && previouslyHadListeners !== (this._announcementRecipients > 0))) this._render();
      if (this._state === 'listening' && this._live !== false) this._ensurePlayback();
    }
  }
  _startRequestedVideo() {
    if (document.hidden) return;  // Keep the dial intent for visibility return.
    if (this._videoDial?.call !== this._callId || this._state !== 'in_call' || !this._video.session?.ready) return;
    this._videoDial = null;
    this._video.startCamera();
  }
  _syncCallVideo() {
    this._videoState = this._closedVideoCall ? null : this._callVideo;
    this._video.sync(this._callId, this._state, this._callDirection, this._videoOwner, this._videoState);
  }
  _clearVideo(suppress = false) {
    // Only an explicit hangup suppresses video for this call ID.
    // Transport loss / card removal preserves camera and dial intent
    // so the same call can reopen video after handoff/reconnect.
    // Intent lives on this card element only: if Lovelace replaces
    // the element during a same-page reconnect, the replacement card
    // starts with a clean camera-off state and the user taps
    // "Turn camera on" to restart it (documented in the README).
    if (suppress) {
      this._closedVideoCall = this._callId;
      this._cameraIntentCall = '';
      this._videoDial = null;
    } else if (this._callId && (this._video.session?.capture || this._video.session?.wasCapturing)) {
      this._cameraIntentCall = this._callId;
    }
    this._videoState = null;
    if (!suppress) this._videoOwner = false;
    this._video.close();
  }
  _suspendMicrophone() {
    const audio = this._audio;
    if (audio && this._announcementHold?.audio === audio) return;
    // Invalidate any pending microphone grant: hiding or losing
    // transport while getUserMedia is deferred must release the
    // late track instead of installing live capture.
    this._audioGeneration++;
    this._inflight = 0;
    if (this._callId) this._audioResumeNeeded = this._callId;
    if (!audio || audio.micStopped) return;
    audio.micStopped = true;
    audio.stream?.getTracks().forEach(track => track.stop());
    if (audio.processor) { audio.processor.onaudioprocess = null; audio.processor.disconnect(); audio.processor = null; }
    audio.source?.disconnect(); audio.source = null;
    audio.silence?.disconnect(); audio.silence = null;
    this._audioQueue.length = 0;
  }
  _ensureCallAudio() {
    // Reacquire call audio after a reload/reconnect reclaim or a
    // hidden-tab suspension. Only the owning connection may do this;
    // announcements keep their hold-to-talk microphone lifecycle.
    if (document.hidden || this._sendingAnnouncement || this._kind === 'broadcast') return;
    if (!['calling', 'connecting', 'in_call'].includes(this._state) || !this._callId || !this._videoOwner) return;
    if (this._closedVideoCall === this._callId) return;  // Explicit hangup.
    if (this._listenAfterFailedHangup === this._callId) {
      if (!this._audio && window.isSecureContext && typeof AudioContext === 'function') {
        try { this._resumeCallPlayback(this._makeCallAudio(this._callId).ctx); }
        catch (_) { /* Preserve the Hang up error if playback is unavailable. */ }
      }
      return;
    }
    if ((this._audio && !this._audio.micStopped) || this._audioResume ||
        this._audioResumeFailedFor === this._callId) return;
    // Only reacquire when capture was suspended, the call was
    // reclaimed on first snapshot, or the user asked to talk; an
    // owner snapshot alone must not grab the microphone.
    if (!this._audio?.micStopped && this._audioResumeNeeded !== this._callId) return;
    const callId = this._callId;
    let retryAfterInvalidation = false;
    this._audioResume = this._prepareAudio(this._state, callId, true).then(() => {
      if (this._audioResumeNeeded === callId) this._audioResumeNeeded = '';
      if (this._state === 'in_call' && this._callId === callId && !this._pttMode()) this._setTalking(true);
      this._render();
    }).catch(error => {
      // A grant invalidated by hiding/transport loss is not a
      // denial, even if the user returns before it settles: keep
      // playback, don't mark the call failed, and start one fresh
      // capture attempt once the canceled request clears (below).
      if (error.invalidated) {
        if (this._callId === callId) {
          this._audioResumeNeeded = callId;
          retryAfterInvalidation = !document.hidden;
        }
        return;
      }
      if (document.hidden) { this._audioResumeNeeded = callId; return; }
      if (this._callId === callId && ['calling', 'connecting', 'in_call'].includes(this._state)) {
        this._audioResumeFailedFor = callId;
        this._showError(error, 'Could not resume microphone: {error}');
        if (!this._talking) this._render();
      }
    }).finally(() => {
      this._audioResume = null;
      if (retryAfterInvalidation) this._ensureCallAudio();
    });
  }
  _render(focus = this.shadowRoot.activeElement?.dataset) {
    // Never replace the held push-to-talk button: removing the
    // element that captured the pointer loses the outside release
    // and leaves Talk transmitting. Defer until release; the
    // button label/state still updates in place.
    if (this._pttMode() && this._talking) {
      this._renderPending = true;
      this._updateTalkingButton();
      return;
    }
    this._renderPending = false;
    if (this._savedReplay) this._savedReplay.button = null;
    const card = document.createElement('ha-card');
    card.innerHTML = `<style>.box{padding:20px} h2{margin:0 0 12px;font-size:1.2em} .status{margin:10px 0} .kiosk{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:8px 0}.kiosk small{display:block;opacity:.75} button{font:inherit;border:0;border-radius:8px;padding:10px 16px;margin:4px 8px 4px 0;background:var(--primary-color);color:var(--text-primary-color)} button.end{background:var(--error-color,#b3261e);color:white} button:disabled{opacity:.5} button.ptt{touch-action:none;user-select:none;-webkit-user-select:none;min-height:55px} button.ptt.active{background:var(--success-color,#16764a);color:white} .error{color:var(--error-color,#b3261e)}</style><div class="box"><h2></h2><div class="status"></div><div class="buttons"></div><div class="error"></div></div>`;
    const callStyles = document.createElement('style');
    callStyles.textContent = `
      .saved-transcript{margin:0 0 12px;color:var(--secondary-text-color);overflow-wrap:anywhere;white-space:pre-wrap}
      .roster-actions button,button.saved-play,button[data-announcement-action=delete]{display:inline-grid;place-items:center;min-width:44px;min-height:44px;padding:8px;flex-shrink:0}
      .saved .kiosk{flex-wrap:wrap}
      .saved-actions{display:flex;flex-wrap:wrap;gap:8px}
      .saved-actions button{margin:0}
      .saved-actions button.secondary{color:var(--primary-text-color);background:var(--secondary-background-color,#e9edef)}
      .saved-actions button[aria-disabled=true]{opacity:.5}
      button.announce-all{display:inline-flex;align-items:center;gap:8px;min-height:44px}
      button.enable-audio{font-size:.9em;padding:6px 10px;color:var(--primary-text-color);background:var(--secondary-background-color,#e9edef)}
      .call-focus .box{padding:0 0 20px}
      .call-focus .call-hero{padding:24px 20px 18px;text-align:center;background:color-mix(in srgb,var(--primary-color,#03a9f4) 12%,var(--ha-card-background,var(--card-background-color,#fff)))}
      .call-focus .call-icon{display:flex;align-items:center;justify-content:center;width:52px;height:52px;margin:0 auto 12px;border-radius:50%;background:color-mix(in srgb,var(--primary-color,#03a9f4) 18%,var(--ha-card-background,var(--card-background-color,#fff)));color:var(--primary-color,#03a9f4)}
      .call-focus .call-label{font-size:12px;font-weight:500;letter-spacing:.06em;text-transform:uppercase;color:var(--secondary-text-color)}
      .call-focus h2{margin:3px 0;font-size:1.5em}
      .call-focus .status{margin:0;color:var(--secondary-text-color)}
      .call-focus .buttons{display:flex;flex-wrap:wrap;gap:10px;padding:18px 20px 0}
      .call-focus button{min-height:44px;margin:0;flex:1 1 120px}
      .call-focus button.ptt{flex:1 0 100%;min-height:60px}
      .call-focus button.mode{background:var(--secondary-background-color,#e9edef);color:var(--primary-text-color)}
      .call-focus .call-reminder{flex:1 0 100%;margin:0 0 6px;color:var(--secondary-text-color);font-size:.85em}
      .call-focus details,.call-focus .error{margin:16px 20px 0}
      .call-focus .error:empty{display:none}
      .intercom-video{padding:12px 20px 0}
      .intercom-video[hidden]{display:none}
      .intercom-video p{margin:4px 0;color:var(--secondary-text-color)}
      .intercom-remote{display:block;width:100%;max-height:65vh;object-fit:contain;border-radius:12px;background:#151515}
      .intercom-remote[hidden]{display:none}
      .intercom-self{display:block;width:28%;min-width:96px;max-width:180px;margin-top:8px;border-radius:8px;transform:scaleX(-1)}
      .intercom-self[hidden],.intercom-camera[hidden]{display:none}
      .roster-actions{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:8px}
      .roster-actions button{margin:0}
    `;
    card.append(callStyles);
    card.querySelector('h2').textContent = this._t('Phone intercom');
    const status = card.querySelector('.status');
    status.textContent = ({idle:() => this._t('Waiting for a kiosk call.'), ringing:() => this._t('{caller} is calling.', {caller:this._caller || this._t('Kiosk')}), calling:() => this._t('Calling {caller}\u2026', {caller:this._caller || this._t('kiosk')}), connecting:() => this._t('Connecting audio\u2026'), in_call:() => this._t('Call connected.')})[this._state]?.() || this._state;
    const replayError = this._state === 'idle' && this._savedReplay?.error;
    card.querySelector('.error').textContent = this._errorText(replayError || this._error);
    const box = card.querySelector('.box');
    const buttons = card.querySelector('.buttons');
    const videoPanel = document.createElement('section'); videoPanel.className = 'intercom-video';
    box.insertBefore(videoPanel, buttons); this._video.mount(videoPanel);
    if (this._sendingAnnouncement) {
      status.textContent = this._t(this._state === 'in_call' ? 'Announcement connected.'
        : this._state === 'ending' ? 'Ending announcement\u2026' : 'Starting announcement\u2026');
    } else if (this._state === 'calling' && this._inviteStatus === 'ringing') {
      status.textContent = this._t('{caller} is ringing. Answer on the kiosk. On a supported Echo Dot, press the Action button.', {caller:this._caller || this._t('Kiosk')});
    } else if (this._state === 'calling' && this._inviteStatus === 'auto') {
      status.textContent = this._t('{caller} will answer automatically after its countdown.', {caller:this._caller || this._t('Kiosk')});
    } else if (this._state === 'listening') {
      const caller = this._caller || this._t('Kiosk');
      status.textContent = this._live === false
        ? this._t('{caller} is announcing. This one is being saved.', {caller})
        : this._t('{caller} is announcing.', {caller});
    }
    if (this._sendingAnnouncement || ['ringing', 'in_call', 'listening'].includes(this._state)) {
      card.classList.add('call-focus');
      const heading = box.querySelector('h2');
      const hero = document.createElement('div'); hero.className = 'call-hero';
      const announcement = this._sendingAnnouncement || this._state === 'listening';
      const icon = document.createElement('ha-icon'); icon.setAttribute('icon', announcement ? 'mdi:bullhorn' : this._state === 'ringing' ? 'mdi:phone-incoming' : 'mdi:phone');
      const iconWrap = document.createElement('div'); iconWrap.className = 'call-icon'; iconWrap.append(icon);
      const label = document.createElement('div'); label.className = 'call-label';
      label.textContent = this._t(announcement ? 'Announcement' : this._state === 'ringing'
        ? (this._videoState?.remote_camera ? 'Incoming video call' : 'Incoming call') : 'Connected');
      const caller = document.createElement('h2'); caller.textContent = this._sendingAnnouncement ? this._t('Announce to all') : this._caller || this._t('Kiosk');
      hero.append(iconWrap, label, caller, status);
      heading.replaceWith(hero);
    }
    const add = (label, fn, cls='') => { let b = document.createElement('button'); b.textContent = label; b.className = cls; b.disabled = this._busy; b.onclick = fn; buttons.append(b); };
    const playbackUnavailable = this._playbackUnavailable();
    if (this._state === 'idle') {
      const starting = this._busy || !!this._startingAnnouncement;
      const announce = document.createElement('button'); announce.className = 'announce-all';
      const bullhorn = document.createElement('ha-icon'); bullhorn.setAttribute('icon', 'mdi:bullhorn'); bullhorn.setAttribute('aria-hidden', 'true');
      announce.append(bullhorn, this._t('Announce to all'));
      announce.disabled = starting || !this._kiosks.some(kiosk => kiosk.announce ?? kiosk.status === 'ready');
      announce.onclick = () => this._startAnnouncement(); buttons.append(announce);
      const replayLoading = !!this._savedReplay?.pending;
      if (!this._startingAnnouncement && this._audibleAnnouncements && !playbackUnavailable && !this._drainingAudio &&
          this._audio?.ctx?.state !== 'running' && !replayLoading) {
        add(this._t('Enable announcement audio'), () => this._ensurePlayback(true), 'enable-audio');
      }
      const roster = document.createElement('div');
      const heading = document.createElement('h3'); heading.textContent = this._t('Kiosks'); roster.append(heading);
      if (!this._kiosks.length) { const empty = document.createElement('p'); empty.textContent = this._t('Looking for kiosks on the local network\u2026'); roster.append(empty); }

      for (const kiosk of this._kiosks) {
        const row = document.createElement('div'); row.className = 'kiosk';
        const title = document.createElement('div'); title.textContent = kiosk.name || kiosk.id;
        const status = document.createElement('small'); status.textContent = this._kioskStatus(kiosk.status); title.append(status);
        const actions = document.createElement('div'); actions.className = 'roster-actions';
        const addCall = (label, symbol, disabled, video = false) => {
          const button = document.createElement('button');
          button.type = 'button';
          button.title = this._t(label);
          button.setAttribute('aria-label', button.title);
          const icon = document.createElement('ha-icon');
          icon.setAttribute('icon', symbol);
          icon.setAttribute('aria-hidden', 'true');
          button.append(icon);
          button.disabled = disabled;
          button.onclick = () => this._startCall(kiosk.id, video);
          actions.append(button);
        };
        addCall('Call', 'mdi:phone', starting || kiosk.status !== 'ready');
        if (kiosk.status === 'ready' && kiosk.video === true && this._video.canReceive()) {
          addCall('Video call', 'mdi:video', starting, true);
        }
        row.append(title,actions); roster.append(row);
      }
      box.insertBefore(roster, card.querySelector('.error'));
      if (this._announcements.length) {
        const saved = document.createElement('div'); saved.className = 'saved';
        const savedHeading = document.createElement('h3'); savedHeading.textContent = this._t('Saved announcements'); saved.append(savedHeading);
        savedHeading.tabIndex = -1;
        for (const item of this._announcements) {
          const recording = document.createElement('div');
          const row = document.createElement('div'); row.className = 'kiosk';
          const title = document.createElement('div');
          title.textContent = this._t('{caller} \u00b7 {seconds}s', {caller:item.name || this._t('Kiosk'), seconds:item.seconds});
          const deletion = this._announcementDelete?.id === item.id ? this._announcementDelete : null;
          const actions = document.createElement('div'); actions.className = 'saved-actions';
          const action = (key, text, fn, cls = '') => {
            const button = document.createElement('button');
            button.type = 'button'; button.textContent = this._t(text); button.className = cls;
            button.dataset.announcementId = item.id; button.dataset.announcementAction = key;
            button.onclick = fn; actions.append(button);
            return button;
          };
          const focusAction = announcementAction => ({announcementId:item.id, announcementAction});
          const replay = this._savedReplay?.id === item.id ? this._savedReplay : null;
          const play = action('play', 'Play', null, 'saved-play');
          if (replay) replay.button = play;
          this._updateSavedReplayButton(play, item.id, replay);
          if (deletion && !deletion.error) {
            const prompt = document.createElement('small');
            prompt.textContent = this._t('Delete this saved announcement?'); title.append(prompt);
            const cancel = action('cancel', 'Cancel', () => {
              this._announcementDelete = null;
              this._render(focusAction('delete'));
            }, 'secondary');
            cancel.disabled = !!this._startingAnnouncement || !!deletion.pending;
            const confirm = action('confirm', 'Delete permanently', () => this._deleteSaved(deletion), 'end');
            confirm.disabled = !!this._startingAnnouncement;
            if (deletion.pending) confirm.setAttribute('aria-disabled', 'true');
          } else {
            const remove = action('delete', 'Delete', () => {
              this._announcementDelete = {id:item.id};
              this._render(focusAction('cancel'));
            }, 'end');
            const icon = document.createElement('ha-icon');
            icon.setAttribute('icon', 'mdi:delete');
            icon.setAttribute('aria-hidden', 'true');
            remove.title = remove.textContent;
            remove.setAttribute('aria-label', remove.title);
            remove.replaceChildren(icon);
            remove.disabled = !!this._startingAnnouncement || !!this._announcementDelete?.pending;
          }
          row.append(title, actions); recording.append(row);
          if (item.text) {
            const transcript = document.createElement('p'); transcript.className = 'saved-transcript';
            transcript.textContent = item.text;
            recording.append(transcript);
          }
          if (deletion?.error) {
            const error = document.createElement('p'); error.className = 'error'; error.setAttribute('role', 'alert');
            error.textContent = this._errorText(deletion.error); recording.append(error);
          }
          saved.append(recording);
        }
        box.insertBefore(saved, card.querySelector('.error'));
      }
    }
    if (this._state === 'ringing') { add(this._t('Answer'), () => this._answer()); add(this._t('Decline'), () => this._act('decline'), 'end'); }
    if (this._state === 'listening') {
      const note = document.createElement('p'); note.className = 'call-reminder';
      note.textContent = this._live === false
        ? this._t('Live playback is off. Play it here when the announcement ends.')
        : this._t(playbackUnavailable) || (this._audio?.ctx?.state === 'running'
          ? this._t('You can hear the kiosk. Your microphone stays off.')
          : this._t('Tap Enable announcement audio if you cannot hear the kiosk. Your microphone stays off.'));
      buttons.append(note);
      if (this._live && !playbackUnavailable && this._audio?.ctx?.state !== 'running') {
        add(this._t('Enable announcement audio'), () => this._ensurePlayback(true), 'enable-audio');
      }
      add(this._t('Dismiss'), () => this._hangup(), 'end');
      add(this._t('Reply'), () => this._reply());
    }
    const canControlCall = !this._sendingAnnouncement || this._announcementOwner;
    if (this._state === 'in_call' && canControlCall && !this._sendingAnnouncement &&
        this._audio?.ctx && this._audio.ctx.state !== 'running') {
      // Playback-only unlock after a reclaim/reload where autoplay
      // blocked the context; does not touch the microphone.
      add(this._t('Enable call audio'), () => this._resumeCallPlayback(), 'enable-audio');
    }
    if (this._state === 'in_call' && canControlCall) {
      if (!this._sendingAnnouncement) add(this._mode === 'ptt' ? this._t('Switch to hands-free') : this._t('Switch to push-to-talk'), () => {
        this._setTalking(false);
        this._mode = this._mode === 'ptt' ? 'handsfree' : 'ptt';
        if (this._mode === 'handsfree') this._setTalking(true);
        this._render();
      }, 'mode');
      if (this._pttMode()) {
        const ptt = document.createElement('button');
        ptt.className = 'ptt' + (this._talking && (!this._sendingAnnouncement || this._talkReady) ? ' active' : '');
        ptt.textContent = this._pttText();
        ptt.disabled = this._sendingAnnouncement && (this._busy || !this._announcementRecipients);
        ptt.setAttribute('aria-label', this._t(this._sendingAnnouncement ? 'Hold to talk, release to mute' : 'Hold to talk, release to listen'));
        ptt.onpointerdown = e => { if (e.button !== 0) return; e.preventDefault(); try { ptt.setPointerCapture(e.pointerId); } catch (_) {} this._setTalking(true); };
        ptt.onpointerup = e => { e.preventDefault(); this._setTalking(false); };
        ptt.onpointercancel = () => this._setTalking(false);
        ptt.onlostpointercapture = () => this._setTalking(false);
        ptt.oncontextmenu = e => e.preventDefault();
        ptt.onkeydown = e => { if ((e.key === ' ' || e.key === 'Enter') && !e.repeat) { e.preventDefault(); this._setTalking(true); } };
        ptt.onkeyup = e => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); this._setTalking(false); } };
        ptt.onblur = () => this._setTalking(false);
        buttons.insertBefore(ptt, buttons.firstChild);
      }
    }
    if (canControlCall && ['calling', 'connecting', 'in_call'].includes(this._state)) {
      const end = this._state !== 'in_call' && (this._state === 'calling' || this._sendingAnnouncement) ? 'Cancel'
        : this._sendingAnnouncement ? 'End announcement' : 'Hang up';
      add(this._t(end), () => this._hangup(), 'end');
    }
    if (this._sendingAnnouncement && !canControlCall) {
      const note = document.createElement('p'); note.className = 'call-reminder';
      note.textContent = this._t('This announcement was started on another screen.'); buttons.append(note);
    } else if (this._state === 'in_call') {
      const reminder = document.createElement('p'); reminder.className = 'call-reminder'; reminder.textContent = this._t('Microphone and camera pause while this screen is hidden.');
      buttons.querySelector('button.ptt') ? buttons.insertBefore(reminder, buttons.children[1]) : buttons.insertBefore(reminder, buttons.firstChild);
      const details = document.createElement('details');
      const summary = document.createElement('summary'); summary.textContent = this._t('Audio diagnostics');
      const report = document.createElement('p'); report.className = 'diagnostics';
      details.append(summary, report); box.append(details);
    }
    const announcement = [this._state === 'idle' ? '' : card.querySelector('.status')?.textContent,
      card.querySelector('.error')?.textContent].filter(Boolean).join(' ');
    this._announce(announcement);
    if (this._card) this._card.replaceWith(card);
    else this.shadowRoot.insertBefore(card, this._liveRegion);
    this._card = card;
    if (focus?.announcementId && this._state === 'idle') {
      const buttons = [...card.querySelectorAll('.saved-actions button:not(:disabled)')];
      const matching = buttons.find(b => b.dataset.announcementId === focus.announcementId &&
        b.dataset.announcementAction === focus.announcementAction);
      (matching || buttons.find(b => b.dataset.announcementAction === 'delete') || card.querySelector('.saved h3'))?.focus();
    }
    this._updateDiagnostics(true);
  }
  _pttMode() { return this._sendingAnnouncement || this._mode === 'ptt'; }
  _pttText() {
    return this._t(!this._talking ? 'Hold to talk'
      : !this._sendingAnnouncement ? 'Talking\u2026 release to listen'
      : this._talkReady ? 'Announcing\u2026 release to mute' : 'Opening microphone\u2026');
  }
  _updateTalkingButton() {
    const button = this.shadowRoot.querySelector('button.ptt');
    if (button) {
      button.classList.toggle('active', this._talking && (!this._sendingAnnouncement || this._talkReady));
      button.textContent = this._pttText();
    }
  }
  _setTalking(on) {
    const sendingAnnouncement = this._sendingAnnouncement;
    if (on && this._closedVideoCall && this._closedVideoCall === this._callId) return;
    if (on && !sendingAnnouncement) {
      this._listenAfterFailedHangup = '';
      this._resumeCallPlayback();
      this._audioResumeFailedFor = '';
      if (this._callId) this._audioResumeNeeded = this._callId;
      this._ensureCallAudio();
    }
    on = !!on && !document.hidden && this._state === 'in_call' && (!sendingAnnouncement ||
      (this._announcementOwner && this._announcementRecipients > 0 && !this._busy && this.isConnected));
    if (this._talking === on) return;
    this._talking = on;
    this._talkEpoch++;
    const epoch = this._talkEpoch;
    this._talkReady = false;
    if (!on) this._audioQueue.length = 0;
    this._updateTalkingButton();
    if (!on && this._languagePending) queueMicrotask(() => this._refreshLanguage());
    if (!on && this._renderPending) queueMicrotask(() => { if (this._renderPending) this._render(); });
    const callId = this._callId;
    if (sendingAnnouncement) {
      if (on) {
        const hold = {callId, epoch, sent:false, audio:null};
        this._announcementHold = hold;
        this._openAnnouncementMicrophone(hold);
      } else {
        const hold = this._announcementHold;
        this._announcementHold = null;
        if (hold?.audio) {
          this._audio = null;
          this._audioGeneration++;
          this._inflight = 0;
          this._disconnectAudio(hold.audio);
          hold.audio.ctx?.close().catch(()=>{});
        }
        if (hold?.sent) this._queueTalk(false, epoch, hold.callId, hold);
      }
    } else {
      this._queueTalk(on, epoch, callId);
    }
  }
  _queueTalk(on, epoch, callId, hold = null) {
    const currentCall = () => this._state === 'in_call' && this._callId === callId &&
      (!hold || (this.isConnected && this._announcementOwner && this._announcementRecipients > 0));
    this._talkQueue = this._talkQueue.catch(() => {}).then(() => {
      if (epoch < this._talkEpoch) return;  // Superseded; final epoch wins.
      if (!currentCall() || (hold && on && this._announcementHold !== hold)) return;
      if (hold && on) hold.sent = true;
      return this._hass.callWS({type:'kiosk_phone_intercom/talk', ...this._target(), on, segment:epoch, call_id:callId}).then(() => {
        if (on && this._talking && this._talkEpoch === epoch && currentCall()) {
          this._talkReady = true;
          if (hold) this._updateTalkingButton();
          this._flushAudio();
        }
      });
    }).catch(e => {
      if (this._hass?.connection?.connected === false) return;
      if (currentCall() && this._talkEpoch === epoch) {
        this._talkReady = false;
        if (hold && on) this._setTalking(false);
        this._showError(e, 'Unable to change microphone mode: {error}');
      }
    });
  }
  _announce(text) {
    if (this._liveRegion && this._liveRegion.textContent !== text) this._liveRegion.textContent = text;
  }
  _showError(e, template) {
    this._setError(e, template);
    const error = this.shadowRoot.querySelector('.error');
    if (error) error.textContent = this._errorText();
    this._announce(this._errorText());
  }
  async _act(action) {
    const callId = this._callId;
    this._busy = true; this._error = ''; this._render();
    try {
      await this._hass.callWS({type:'kiosk_phone_intercom/action', ...this._target(), action, call_id:callId});
      return true;
    } catch(e) {
      if (this._callId === callId) this._setError(e);
      return false;
    }
    finally { this._busy = false; this._render(); }
  }
  async _reply() {
    const callId = this._callId;
    this._replying = true;
    this._busy = true; this._error = ''; this._render();
    try {
      const micError = await this._prepareListenOnly('listening', callId);
      await this._hass.callWS({type:'kiosk_phone_intercom/action', ...this._target(), action:'reply', call_id:callId});
      if (micError) this._setError(micError, 'Microphone unavailable, you can still listen: {error}');
    } catch(e) { this._setError(e); this._closeAudio(); }
    finally { this._replying = false; this._busy = false; this._render(); }
  }
  async _prepareListenOnly(expectedState, callId) {
    // Microphone denial must not block answering/listening: the
    // playback context is already running, so proceed listen-only
    // and let push-to-talk retry the microphone later.
    try { await this._prepareAudio(expectedState, callId); return null; }
    catch (error) {
      if (!error.playbackReady) throw error;
      this._audioResumeFailedFor = callId;
      return error;
    }
  }
  async _ensurePlayback(gesture = false, replay = null) {
    if (!(this._state === 'listening' && this._live) && !(gesture && this._state === 'idle' && !this._drainingAudio)) return;
    if (this._replying || this._dismissedAnnouncement === this._callId) return;
    if (this._audio?.ctx && !gesture) return;
    let ctx;
    try {
      const unavailable = this._playbackUnavailable();
      if (unavailable) throw new Error(unavailable);
      if (!this._audio?.ctx) {
        if (this._state === 'listening' && this._drainingAudio?.ctx.state === 'running') {
          const tail = this._drainingAudio;
          clearTimeout(tail.timer);
          this._drainingAudio = null;
          ctx = tail.ctx;
          this._nextPlay = tail.end;
        } else {
          this._stopDrainingAudio();
          ctx = new AudioContext();
          this._nextPlay = 0;
        }
        this._audio = {ctx, stream:{getTracks() { return []; }}};
        ctx.onstatechange = () => this._syncPlayback(ctx);
      }
      ctx = this._audio.ctx;
      await ctx.resume();
      this._syncPlayback(ctx);
    } catch(e) {
      if (ctx && this._audio?.ctx !== ctx) return;
      if (replay) {
        if (this._savedReplay === replay) replay.error = {message:e.message || String(e)};
        return;
      }
      this._setError(e);
      const error = this.shadowRoot?.querySelector('.error');
      if (error) error.textContent = this._errorText();
    }
  }
  _syncPlayback(ctx) {
    if (this._audio?.ctx !== ctx || !['idle', 'listening'].includes(this._state)) return;
    if (ctx.state === 'running') this._flushPendingPlayback();
    this._render();
  }
  _flushPendingPlayback() {
    const pending = this._pendingPlayback;
    this._pendingPlayback = [];
    for (const frame of pending) this._play(frame);
  }
  async _answer() {
    const callId = this._callId;
    this._busy = true; this._error = ''; this._render();
    try {
      const micError = await this._prepareListenOnly('ringing', callId);
      await this._hass.callWS({type:'kiosk_phone_intercom/action', ...this._target(), action:'answer', call_id:callId});
      if (micError) this._setError(micError, 'Microphone unavailable, you can still listen: {error}');
    } catch(e) { this._setError(e); this._closeAudio(); }
    finally { this._busy = false; this._render(); }
  }
  _makeCallAudio(callId) {
    const ctx = new AudioContext();
    const audio = {ctx, callId, stream:{getTracks() { return []; }}, micStopped:true};
    this._audio = audio;
    this._metrics = {rtt: null, micDrops: 0, playbackRestarts: 0, playbackDrops: 0}; this._lastMetricUpdate = 0;
    ctx.onstatechange = () => this._syncCallPlayback(ctx);
    return audio;
  }
  _syncCallPlayback(ctx) {
    if (this._audio?.ctx !== ctx || this._state !== 'in_call') return;
    if (ctx.state === 'running') this._flushPendingPlayback();
    this._render();
  }
  _resumeCallPlayback(ctx = this._audio?.ctx) {
    if (ctx && ctx.state !== 'running') ctx.resume().then(() => this._syncCallPlayback(ctx)).catch(() => {});
  }
  async _prepareAudio(expectedState, callId = this._callId, resume = false) {
    // Capture still requires a secure context. A missing microphone API
    // in a secure context is handled below, once playback exists.
    if (!window.isSecureContext) throw new Error('Microphone requires a secure HTTPS connection.');
    if (typeof AudioContext !== 'function') throw new Error('This browser does not support microphone capture.');
    // A capture retry must not discard buffered receive audio or release
    // an active Talk hold. Reuse only the playback owned by this call.
    let audio = this._audio;
    if (!resume || !audio || audio.callId !== callId || audio.ctx.state === 'closed') {
      this._closeAudio();
      audio = this._makeCallAudio(callId);
    }
    const ctx = audio.ctx;
    const generation = ++this._audioGeneration;
    const stillCurrent = () => this.isConnected && this._callId === callId &&
      this._audioGeneration === generation && !document.hidden && (resume
        ? this._kind !== 'broadcast' && this._videoOwner && ['calling', 'connecting', 'in_call'].includes(this._state)
        : this._state === expectedState);
    // Resume before awaiting permission so a tap's autoplay gesture applies.
    this._resumeCallPlayback(ctx);
    const abandon = () => {
      if (this._audio === audio) { this._audio = null; ctx.onstatechange = null; ctx.close().catch(() => {}); }
    };
    // Invalidation (hide/transport loss while the grant was pending)
    // is distinct from denial: playback for the same still-owned
    // call stays up, and the caller may retry capture once this
    // request settles. Only a call that ended or was replaced
    // abandons the playback context.
    const sameCall = () => this._audio === audio && this.isConnected &&
      this._callId === callId && this._state !== 'idle';
    const invalidated = () => {
      const error = new Error('Call state changed. Please try again.');
      error.invalidated = true;
      // Listen-only continuation is only safe for the same call;
      // a replaced/ended call must not be answered on its behalf.
      error.playbackReady = sameCall();
      return error;
    };
    let stream;
    try {
      if (typeof navigator.mediaDevices?.getUserMedia !== 'function') {
        throw new Error('This browser does not support microphone capture.');
      }
      stream = await this._getMicrophone();
    } catch (error) {
      if (!stillCurrent()) { if (!sameCall()) abandon(); throw invalidated(); }
      error.playbackReady = true;  // Listen-only; caller surfaces this.
      throw error;
    }
    if (!stillCurrent()) {
      // Hidden, disconnected, or superseded while the grant was
      // pending: release the late track, never install live capture.
      stream.getTracks().forEach(t => t.stop());
      if (!sameCall()) abandon();
      throw invalidated();
    }
    audio.stream = stream;
    audio.micStopped = false;
    this._connectMicrophone(audio);
  }
  _getMicrophone() {
    return navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true, noiseSuppression:true, autoGainControl:true}});
  }
  _checkAnnouncementMicrophone() {
    if (!window.isSecureContext) throw new Error('Microphone requires a secure HTTPS connection.');
    if (typeof navigator.mediaDevices?.getUserMedia !== 'function' || typeof AudioContext !== 'function') {
      throw new Error('This browser does not support microphone capture.');
    }
  }
  async _openAnnouncementMicrophone(hold) {
    try {
      this._checkAnnouncementMicrophone();
      const stream = await this._getMicrophone();
      if (this._announcementHold !== hold || document.hidden) { stream.getTracks().forEach(track => track.stop()); return; }
      const audio = {stream};
      hold.audio = this._audio = audio;
      audio.ctx = new AudioContext();
      await audio.ctx.resume();
      if (this._announcementHold !== hold) return;
      if (document.hidden) { this._setTalking(false); return; }
      this._connectMicrophone(audio);
      this._error = '';
      this.shadowRoot.querySelector('.error').textContent = this._errorText();
      this._queueTalk(true, hold.epoch, hold.callId, hold);
    } catch(e) {
      if (this._announcementHold !== hold) return;
      this._setTalking(false);
      this._showError(e, 'Could not open microphone: {error}');
    }
  }
  _connectMicrophone(audio) {
    const {ctx, stream} = audio;
    const source = ctx.createMediaStreamSource(stream);
    audio.source = source;
    const processor = ctx.createScriptProcessor(4096, 1, 1);
    audio.processor = processor;
    const silence = ctx.createGain(); silence.gain.value = 0;
    audio.silence = silence;
    source.connect(processor); processor.connect(silence); silence.connect(ctx.destination);
    this._sourcePos = 0;
    processor.onaudioprocess = e => {
      if (this._audio === audio) this._capture(e.inputBuffer.getChannelData(0), ctx.sampleRate);
    };
  }
  async _startCall(kioskId, video = false) {
    this._busy = true; this._error = ''; this._render();
    const dial = video ? {} : null;
    try {
      await this._prepareAudio('idle');
      this._videoDial = dial;
      await this._hass.callWS({type:'kiosk_phone_intercom/call', ...this._target(), kiosk_id:kioskId, ...(video && {video:true})});
    } catch(e) {
      if (this._videoDial === dial) this._videoDial = null;
      this._setError(e); this._closeAudio();
    }
    finally { this._busy = false; this._render(); }
  }
  async _startAnnouncement() {
    if (!this.isConnected || this._state !== 'idle' || this._busy || this._startingAnnouncement) return;
    const request = {callId:null};
    this._startingAnnouncement = request;
    this._error = '';
    try {
      this._checkAnnouncementMicrophone();
      this._closeAudio();
      this._metrics = {rtt: null, micDrops: 0, playbackRestarts: 0, playbackDrops: 0}; this._lastMetricUpdate = 0;
      this._render();
      await this._hass.callWS({type:'kiosk_phone_intercom/broadcast', ...this._target()});
    } catch(e) {
      if (this._startingAnnouncement === request) this._showError(e);
    } finally {
      if (this._startingAnnouncement === request) {
        this._startingAnnouncement = null;
        if (this._state === 'idle') this._render();
      }
    }
  }
  _capture(samples, rate) {
    if (document.hidden || this._state !== 'in_call' || !this._talking || !this._audio || this._audio.micStopped) return;
    const ratio = rate / 16000; const output = [];
    while (this._sourcePos < samples.length) {
      const x = Math.max(-1, Math.min(1, samples[Math.floor(this._sourcePos)]));
      output.push(x < 0 ? x * 32768 : x * 32767);
      this._sourcePos += ratio;
    }
    this._sourcePos -= samples.length;
    if (!output.length) return;
    const bytes = new Uint8Array(output.length * 2); const view = new DataView(bytes.buffer);
    output.forEach((n,i) => view.setInt16(i*2, n, true));
    let binary = ''; for (const b of bytes) binary += String.fromCharCode(b);
    if (this._audioQueue.length >= MAX_AUDIO_QUEUED) {
      this._audioQueue.shift();
      this._metrics.micDrops++;
    }
    this._audioQueue.push({pcm:btoa(binary), segment:this._talkEpoch});
    this._updateDiagnostics();
    this._flushAudio();
  }
  _flushAudio() {
    if (document.hidden || this._state !== 'in_call' || !this._talking || !this._talkReady || !this._audio || this._audio.micStopped) return;
    while (this._audioQueue.length && this._inflight < MAX_AUDIO_IN_FLIGHT) {
      const {pcm, segment} = this._audioQueue.shift();
      const generation = this._audioGeneration, callId = this._callId, started = performance.now();
      this._inflight++;
      let request;
      try { request = this._hass.callWS({type:'kiosk_phone_intercom/audio', ...this._target(), pcm, segment, call_id:callId}); }
      catch (error) { request = Promise.reject(error); }
      Promise.resolve(request).then(() => {
        if (generation !== this._audioGeneration || callId !== this._callId) return;
        const rtt = performance.now() - started;
        this._metrics.rtt = this._metrics.rtt === null ? rtt : .8 * this._metrics.rtt + .2 * rtt;
        this._updateDiagnostics();
      }).catch(e => {
        if (this._hass?.connection?.connected === false) return;  // Transport loss recovers via handoff.
        if (generation !== this._audioGeneration || callId !== this._callId || this._state !== 'in_call') return;
        if (this._sendingAnnouncement && segment !== this._talkEpoch) return;
        this._setError(e, 'Audio stopped: {error}');
        this._hangup();
      }).finally(() => {
        if (generation !== this._audioGeneration || callId !== this._callId) return;
        this._inflight = Math.max(0, this._inflight - 1);
        this._flushAudio();
      });
    }
  }
  _updateDiagnostics(force = false) {
    const node = this.shadowRoot.querySelector('.diagnostics');
    if (!node) return;
    const now = performance.now();
    if (!force && now - this._lastMetricUpdate < 1000) return;
    this._lastMetricUpdate = now;
    const m = this._metrics;
    const rtt = m.rtt === null ? this._t('not measured') : this._t('about {rtt} ms', {rtt:Math.round(m.rtt)});
    node.textContent = this._t('Audio acknowledgement: {rtt}. Microphone chunks dropped: {mic}. Playback restarts: {restarts}; chunks dropped: {drops}. Restarts can include normal pauses.', {rtt, mic:m.micDrops, restarts:m.playbackRestarts, drops:m.playbackDrops});
  }
  _isSavedReplayPlaying(replay) {
    return !!replay?.playing && this._audio?.ctx?.state === 'running';
  }
  _updateSavedReplayButton(button, id, replay) {
    const playing = this._isSavedReplayPlaying(replay);
    const label = this._t(replay?.pending ? 'Loading\u2026' : playing ? 'Stop' : 'Play');
    const icon = document.createElement('ha-icon');
    icon.setAttribute('icon', replay?.pending ? 'mdi:progress-clock' : playing ? 'mdi:stop' : 'mdi:play');
    icon.setAttribute('aria-hidden', 'true');
    button.replaceChildren(icon);
    button.setAttribute('aria-label', label);
    button.title = label;
    button.disabled = this._busy || this._startingAnnouncement || !!replay?.pending || this._isSavedDeletionPending(id);
    // Honor the displayed action even if the audio state changes before the next update.
    button.onclick = playing ? () => this._stopSaved(replay) : () => this._playSaved(id);
  }
  _stopSaved(request) {
    if (this._state !== 'idle' || this._busy || this._savedReplay !== request) return;
    this._closeAudio();
    this._render();
  }
  _isSavedDeletionPending(id) {
    return this._announcementDelete?.id === id && !!this._announcementDelete.pending;
  }
  async _playSaved(id) {
    if (this._state !== 'idle' || this._busy || this._startingAnnouncement || this._isSavedDeletionPending(id)) return;
    const current = this._savedReplay;
    if (current?.id === id && current.pending) return;
    if (current) this._closeAudio();
    const request = this._savedReplay = {id, pending:true};
    this._error = ''; this._render();
    try {
      this._stopDrainingAudio();
      await this._ensurePlayback(true, request);
      if (this._savedReplay !== request || this._state !== 'idle' || this._audio?.ctx?.state !== 'running') return;
      const result = await this._hass.callWS({type:'kiosk_phone_intercom/announcement', ...this._target(), announcement_id:id});
      if (this._savedReplay !== request || this._state !== 'idle') return;
      const binary = atob(result.pcm);
      let lastSource;
      for (let offset = 0; offset < binary.length; offset += 8192) {
        lastSource = this._play(btoa(binary.slice(offset, offset + 8192)), true) || lastSource;
      }
      if (lastSource) {
        request.playing = true;
        lastSource.onended = () => {
          if (this._savedReplay !== request) return;
          request.playing = false;
          if (request.button) this._updateSavedReplayButton(request.button, request.id, request);
        };
      }
    } catch(e) {
      if (this._savedReplay === request) request.error = {message:e.message || String(e)};
    } finally {
      if (this._savedReplay === request) { request.pending = false; this._render(); }
    }
  }
  async _deleteSaved(request) {
    if (this._state !== 'idle' || this._startingAnnouncement || this._announcementDelete !== request || request.pending) return;
    request.pending = true;
    this._render({announcementId:request.id, announcementAction:'confirm'});
    try {
      await this._hass.callWS({type:'kiosk_phone_intercom/delete_announcement', ...this._target(), announcement_id:request.id});
      // The bridge publishes the updated list to all open cards.
    } catch (e) {
      if (this._announcementDelete !== request) return;
      request.pending = false;
      request.error = {message:e.message || String(e), template:'Could not delete the announcement: {error}'};
      this._render({announcementId:request.id, announcementAction:'delete'});
    }
  }
  _play(encoded, saved = false) {
    if (!saved && this._state === 'listening' &&
        (!this._live || this._replying || this._dismissedAnnouncement === this._callId)) return;
    if (this._state === 'listening' && this._live !== false && this._audio?.ctx?.state !== 'running') {
      if (this._pendingPlayback.length === 8) this._pendingPlayback.shift();
      this._pendingPlayback.push(encoded);
      this._ensurePlayback();
      return;
    }
    if (!saved && this._state === 'in_call' && this._audio?.ctx && this._audio.ctx.state !== 'running') {
      // Autoplay-blocked playback after a reclaim: keep the latest
      // frames for the Enable call audio gesture instead of
      // scheduling them into a suspended context.
      if (this._pendingPlayback.length === 8) this._pendingPlayback.shift();
      this._pendingPlayback.push(encoded);
      return;
    }
    const ctx = this._audio?.ctx;
    if (!ctx || (!saved && this._state !== 'in_call' && this._state !== 'listening')) return;
    if (this._pendingPlayback.length) this._flushPendingPlayback();
    try {
      const binary = atob(encoded); const n = Math.floor(binary.length/2);
      if (!n || n > 4096) return;
      const buffer = ctx.createBuffer(1,n,16000), out = buffer.getChannelData(0);
      for (let i=0;i<n;i++) { let v = binary.charCodeAt(i*2) | (binary.charCodeAt(i*2+1)<<8); if (v & 0x8000) v -= 65536; out[i] = v/32768; }
      // A small lead absorbs packet jitter. Never overlap already scheduled
      // buffers; discard excess instead of allowing latency to grow without bound.
      if (!this._nextPlay || this._nextPlay < ctx.currentTime) {
        if (this._nextPlay) this._metrics.playbackRestarts++;
        this._nextPlay = ctx.currentTime + PLAYBACK_AHEAD_SECONDS;
      }
      if (!saved && this._nextPlay - ctx.currentTime > MAX_PLAYBACK_AHEAD_SECONDS) {
        this._metrics.playbackDrops++;
        this._updateDiagnostics();
        return;
      }
      const source = ctx.createBufferSource(); source.buffer = buffer; source.connect(ctx.destination);
      source.start(this._nextPlay); this._nextPlay += buffer.duration;
      this._updateDiagnostics();
      return source;
    } catch(e) {
      const error = {message:e.message || String(e), template:'Playback error: {error}'};
      if (saved && this._savedReplay) this._savedReplay.error = error;
      else this._error = error;
      this._render();
    }
  }
  async _hangup() {
    const callId = this._callId;
    this._audioResumeNeeded = '';
    if (this._state === 'listening') this._dismissedAnnouncement = this._callId;
    this._closeAudio();
    this._clearVideo(true);
    if (await this._act('hangup') || this._callId !== callId) return;
    this._dismissedAnnouncement = null;
    this._closedVideoCall = '';
    if (this._kind !== 'broadcast') {
      // The bridge may still have this call. Restore incoming media when
      // we own it, but leave the microphone and camera off until asked.
      this._listenAfterFailedHangup = callId;
      this._mode = 'ptt';
      this._syncCallVideo();
      this._ensureCallAudio();
    } else if (this._state === 'listening') this._ensurePlayback();
    this._render();
  }
  _stopDrainingAudio() {
    if (!this._drainingAudio) return;
    const {ctx, timer} = this._drainingAudio;
    this._drainingAudio = null;
    clearTimeout(timer);
    ctx.close().catch(()=>{});
  }
  _closeAudio(drain = false) {
    this._stopDrainingAudio();
    this._setTalking(false);
    this._audioGeneration++;
    this._savedReplay = null;
    this._audioQueue.length = 0; this._pendingPlayback = []; this._inflight = 0; this._talkQueue = Promise.resolve();
    const a = this._audio, end = this._nextPlay; this._audio = null; this._nextPlay = 0;
    if (!a) return;
    this._disconnectAudio(a);
    if (drain && a.ctx?.state === 'running' && end > a.ctx.currentTime) {
      const timer = setTimeout(() => {
        this._stopDrainingAudio();
        if (this._state === 'idle') this._render();
      }, (end - a.ctx.currentTime) * 1000 + 25);
      this._drainingAudio = {ctx:a.ctx, end, timer};
    } else {
      a.ctx?.close().catch(()=>{});
    }
  }
  _disconnectAudio(audio) {
    audio.stream.getTracks().forEach(track => track.stop());
    if (audio.ctx) audio.ctx.onstatechange = null;
    if (audio.processor) { audio.processor.onaudioprocess = null; audio.processor.disconnect(); }
    audio.source?.disconnect(); audio.silence?.disconnect();
  }
}
customElements.define('kiosk-phone-intercom-card', KioskPhoneIntercomCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type:'kiosk-phone-intercom-card',
  name:'Kiosk Satellite HomeAssistant Intercom',
  // Lovelace reads this metadata synchronously, before a card gets hass.
  get description() {
    const language = document.documentElement.lang.toLowerCase().split(/[-_]/)[0];
    return language === 'fr' ? 'Appels interphone avec des kiosques, au premier plan' : 'Foreground intercom calls to and from kiosks';
  }
});
