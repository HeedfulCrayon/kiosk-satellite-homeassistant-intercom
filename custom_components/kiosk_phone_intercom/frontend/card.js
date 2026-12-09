// Keep live audio bounded while allowing several network round trips in flight.
const MAX_AUDIO_IN_FLIGHT = 6;
const MAX_AUDIO_QUEUED = 6;
const PLAYBACK_AHEAD_SECONDS = 0.18;
const MAX_PLAYBACK_AHEAD_SECONDS = 0.75;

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
    this._audibleAnnouncements = false;
    this._onBlur = () => { if (this._mode === 'ptt') this._setTalking(false); };
    this._onVisibility = () => {
      if (!document.hidden && this._state === 'listening') this._ensurePlayback(true);
      // Hiding a conversation hangs up. An announcement keeps its socket so
      // locking the phone does not stop Announce to all for every kiosk.
      if (document.hidden && (this._audio || this._drainingAudio || this._savedReplay) && this._state !== 'listening') {
        if (this._state === 'idle') { this._closeAudio(); this._render(); }
        else this._hangup();
      }
    };
    this._render();
  }
  setConfig(config) { this._entryId = config.entry_id; }
  _target() {
    return this._entryId ? {entry_id: this._entryId} : {dashboard_path: window.location.pathname};
  }
  getCardSize() { return 3; }
  _playbackUnavailable() {
    if (!window.isSecureContext) return 'Announcement audio requires a secure HTTPS connection.';
    if (typeof AudioContext !== 'function') return 'This browser does not support announcement audio.';
    return '';
  }
  set hass(value) { this._hass = value; this._subscribe(); }
  connectedCallback() { document.addEventListener('visibilitychange', this._onVisibility); window.addEventListener('blur', this._onBlur); this._subscribe(); }
  disconnectedCallback() {
    document.removeEventListener('visibilitychange', this._onVisibility);
    window.removeEventListener('blur', this._onBlur);
    this._setTalking(false);
    this._closeAudio();
    if (this._sub) { this._sub(); this._sub = null; }
  }
  async _subscribe() {
    if (!this.isConnected || !this._hass || this._sub || this._subscribing) return;
    this._subscribing = true;
    try {
      const unsub = await this._hass.connection.subscribeMessage(event => this._event(event), {type:'kiosk_phone_intercom/subscribe', ...this._target()});
      if (!this.isConnected) unsub(); else this._sub = unsub;
    } catch(e) { this._error = `Intercom unavailable: ${e.message || e}`; this._render(); }
    finally { this._subscribing = false; }
  }
  _event(e) {
    if (e.type === 'audio') { if (this._live !== false) this._play(e.pcm); return; }
    if (e.type === 'state') {
      const previous = this._state, previousCaller = this._caller, previousCall = this._callId;
      const previousInviteStatus = this._inviteStatus, previousKind = this._kind;

      this._state = e.state; this._caller = e.caller; this._callId = e.call_id || '';
      if (previousCall !== this._callId) this._dismissedAnnouncement = null;
      this._inviteStatus = e.invite_status || '';
      this._kind = e.kind || 'call'; this._callerId = e.caller_id || '';
      this._live = e.live !== false;
      this._audibleAnnouncements = e.audible_announcements !== false;
      this._announcements = Array.isArray(e.announcements) ? e.announcements : [];
      this._kiosks = Array.isArray(e.kiosks) ? e.kiosks : []; this._reason = e.reason || '';
      // Reply replaces the announcement with an outgoing call. The idle
      // event in between must not drop the microphone just acquired.
      if (e.state === 'idle' && previous !== 'idle' && !this._replying) {
        this._closeAudio(previous === 'listening' && this._reason === 'Announcement ended');
      }
      if (previous === 'idle' && e.state !== 'idle' && this._savedReplay) this._closeAudio();
      if (!['idle', 'listening'].includes(e.state)) this._stopDrainingAudio();
      if (e.state === 'in_call' && previous !== 'in_call' && this._mode === 'handsfree') this._setTalking(true);
      // Roster and transcript updates are only shown in idle. Neither should
      // replace a held push-to-talk button during a call.
      if (e.state === 'idle' || previous !== e.state || previousCaller !== e.caller ||
          previousCall !== this._callId || previousInviteStatus !== this._inviteStatus ||
          previousKind !== this._kind) this._render();
      if (this._state === 'listening' && this._live !== false) this._ensurePlayback();
    }
  }
  _render() {
    const card = document.createElement('ha-card');
    card.innerHTML = `<style>.box{padding:20px} h2{margin:0 0 12px;font-size:1.2em} .status{margin:10px 0} .kiosk{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:8px 0}.kiosk small{display:block;opacity:.75} button{font:inherit;border:0;border-radius:8px;padding:10px 16px;margin:4px 8px 4px 0;background:var(--primary-color);color:var(--text-primary-color)} button.end{background:var(--error-color,#b3261e);color:white} button:disabled{opacity:.5} button.ptt{touch-action:none;user-select:none;-webkit-user-select:none;min-height:55px} button.ptt.active{background:var(--success-color,#16764a);color:white} .error{color:var(--error-color,#b3261e)}</style><div class="box"><h2>Phone intercom</h2><div class="status"></div><div class="buttons"></div><div class="error"></div></div>`;
    const styles = document.createElement('style');
    styles.textContent = `
      .saved-transcript{margin:0 0 12px;color:var(--secondary-text-color);overflow-wrap:anywhere;white-space:pre-wrap}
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
    `;
    card.append(styles);
    const status = card.querySelector('.status');
    status.textContent = ({idle:'Waiting for a kiosk call.', ringing:`${this._caller || 'Kiosk'} is calling.`, calling:`Calling ${this._caller || 'kiosk'}\u2026`, connecting:'Connecting audio\u2026', in_call:'Call connected.'})[this._state] || this._state;
    const replayError = this._state === 'idle' && this._savedReplay?.error;
    card.querySelector('.error').textContent = replayError || this._error || this._reason || '';
    const box = card.querySelector('.box');
    const buttons = card.querySelector('.buttons');
    if (this._state === 'calling' && this._inviteStatus === 'ringing') {
      status.textContent = `${this._caller || 'Kiosk'} is ringing. Answer on the kiosk. On a supported Echo Dot, press the Action button.`;
    } else if (this._state === 'calling' && this._inviteStatus === 'auto') {
      status.textContent = `${this._caller || 'Kiosk'} will answer automatically after its countdown.`;
    } else if (this._state === 'listening') {
      status.textContent = this._live === false
        ? `${this._caller || 'Kiosk'} is announcing. This one is being saved.`
        : `${this._caller || 'Kiosk'} is announcing.`;
    }
    if (this._state === 'ringing' || this._state === 'in_call' || this._state === 'listening') {
      card.classList.add('call-focus');
      const heading = box.querySelector('h2');
      const hero = document.createElement('div'); hero.className = 'call-hero';
      const icon = document.createElement('ha-icon'); icon.setAttribute('icon', this._state === 'listening' ? 'mdi:bullhorn' : this._state === 'ringing' ? 'mdi:phone-incoming' : 'mdi:phone');
      const iconWrap = document.createElement('div'); iconWrap.className = 'call-icon'; iconWrap.append(icon);
      const label = document.createElement('div'); label.className = 'call-label';
      label.textContent = this._state === 'listening' ? 'Announcement' : this._state === 'ringing' ? 'Incoming call' : 'Connected';
      const caller = document.createElement('h2'); caller.textContent = this._caller || 'Kiosk';
      hero.append(iconWrap, label, caller, status);
      heading.replaceWith(hero);
    }
    const add = (label, fn, cls='') => { let b = document.createElement('button'); b.textContent = label; b.className = cls; b.disabled = this._busy; b.onclick = fn; buttons.append(b); };
    const playbackUnavailable = this._playbackUnavailable();
    if (this._state === 'idle') {
      const replayLoading = !!this._savedReplay?.pending;
      if (this._audibleAnnouncements && !playbackUnavailable && !this._drainingAudio &&
          this._audio?.ctx?.state !== 'running' && !replayLoading) {
        add('Enable announcement audio', () => this._ensurePlayback(true), 'enable-audio');
      }
      const roster = document.createElement('div');
      const heading = document.createElement('h3'); heading.textContent = 'Kiosks'; roster.append(heading);
      if (!this._kiosks.length) { const empty = document.createElement('p'); empty.textContent = 'Looking for kiosks on the local network\u2026'; roster.append(empty); }
      const labels = {ready:'Ready', checking:'Checking\u2026', off:'Intercom off', key:'Different intercom key', tls:'Encryption mismatch', dnd:'Do not disturb', unreachable:'Unreachable'};
      for (const kiosk of this._kiosks) {
        const row = document.createElement('div'); row.className = 'kiosk';
        const title = document.createElement('div'); title.textContent = kiosk.name || kiosk.id;
        const status = document.createElement('small'); status.textContent = labels[kiosk.status] || kiosk.status || 'Unavailable'; title.append(status);
        const call = document.createElement('button'); call.textContent = 'Call'; call.disabled = this._busy || kiosk.status !== 'ready';
        call.onclick = () => this._startCall(kiosk.id); row.append(title,call); roster.append(row);
      }
      box.insertBefore(roster, card.querySelector('.error'));
      if (this._announcements.length) {
        const saved = document.createElement('div'); saved.className = 'saved';
        const savedHeading = document.createElement('h3'); savedHeading.textContent = 'Saved announcements'; saved.append(savedHeading);
        for (const item of this._announcements) {
          const recording = document.createElement('div');
          const row = document.createElement('div'); row.className = 'kiosk';
          const title = document.createElement('div'); title.textContent = `${item.name || 'Kiosk'} · ${item.seconds}s`;
          const play = document.createElement('button'); play.textContent = 'Play'; play.disabled = this._busy || replayLoading;
          play.onclick = () => this._playSaved(item.id);
          row.append(title, play); recording.append(row);
          if (item.text) {
            const transcript = document.createElement('p'); transcript.className = 'saved-transcript';
            transcript.textContent = item.text;
            recording.append(transcript);
          }
          saved.append(recording);
        }
        box.insertBefore(saved, card.querySelector('.error'));
      }
    }
    if (this._state === 'ringing') { add('Answer', () => this._answer()); add('Decline', () => this._act('decline'), 'end'); }
    if (this._state === 'listening') {
      const note = document.createElement('p'); note.className = 'call-reminder';
      note.textContent = this._live === false
        ? 'Live playback is off. Play it here when the announcement ends.'
        : playbackUnavailable || (this._audio?.ctx?.state === 'running'
          ? 'You can hear the kiosk. Your microphone stays off.'
          : 'Tap Enable announcement audio if you cannot hear the kiosk. Your microphone stays off.');
      buttons.append(note);
      if (this._live && !playbackUnavailable && this._audio?.ctx?.state !== 'running') {
        add('Enable announcement audio', () => this._ensurePlayback(true), 'enable-audio');
      }
      add('Dismiss', () => this._hangup(), 'end');
      add('Reply', () => this._reply());
    }
    if (this._state === 'in_call') {
      add(this._mode === 'ptt' ? 'Switch to hands-free' : 'Switch to push-to-talk', () => {
        this._setTalking(false);
        this._mode = this._mode === 'ptt' ? 'handsfree' : 'ptt';
        if (this._mode === 'handsfree') this._setTalking(true);
        this._render();
      }, 'mode');
      if (this._mode === 'ptt') {
        const ptt = document.createElement('button');
        ptt.className = 'ptt' + (this._talking ? ' active' : '');
        ptt.textContent = this._talking ? 'Talking\u2026 release to listen' : 'Hold to talk';
        ptt.setAttribute('aria-label', 'Hold to talk, release to listen');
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
    if (this._state === 'calling' || this._state === 'connecting' || this._state === 'in_call') add(this._state === 'calling' ? 'Cancel' : 'Hang up', () => this._hangup(), 'end');
    if (this._state === 'in_call') {
      const reminder = document.createElement('p'); reminder.className = 'call-reminder'; reminder.textContent = 'Keep this screen open during the call.';
      buttons.querySelector('button.ptt') ? buttons.insertBefore(reminder, buttons.children[1]) : buttons.insertBefore(reminder, buttons.firstChild);
      const details = document.createElement('details');
      const summary = document.createElement('summary'); summary.textContent = 'Audio diagnostics';
      const report = document.createElement('p'); report.className = 'diagnostics';
      details.append(summary, report); box.append(details);
    }
    this.shadowRoot.replaceChildren(card);
    this._updateDiagnostics(true);
  }
  _setTalking(on) {
    on = !!on && this._state === 'in_call';
    if (this._talking === on) return;
    this._talking = on;
    this._talkEpoch++;
    const epoch = this._talkEpoch;
    this._talkReady = false;
    if (!on) this._audioQueue.length = 0;
    const button = this.shadowRoot.querySelector('button.ptt');
    if (button) { button.classList.toggle('active', on); button.textContent = on ? 'Talking\u2026 release to listen' : 'Hold to talk'; }
    const callId = this._callId;
    this._talkQueue = this._talkQueue.catch(() => {}).then(() => {
      if (this._state === 'in_call' && this._callId === callId)
        return this._hass.callWS({type:'kiosk_phone_intercom/talk', ...this._target(), on, segment:epoch}).then(() => {
          if (on && this._talking && this._talkEpoch === epoch && this._state === 'in_call' && this._callId === callId) {
            this._talkReady = true;
            this._flushAudio();
          }
        });
    }).catch(e => {
      if (this._state === 'in_call' && this._callId === callId && this._talkEpoch === epoch) {
        this._talkReady = false;
        this._error = `Unable to change microphone mode: ${e.message || e}`;
        const error = this.shadowRoot.querySelector('.error');
        if (error) error.textContent = this._error;
      }
    });
  }
  async _act(action) {
    const callId = this._callId;
    this._busy = true; this._error = ''; this._render();
    try { await this._hass.callWS({type:'kiosk_phone_intercom/action', ...this._target(), action, call_id:callId}); }
    catch(e) { this._error = e.message || String(e); }
    finally { this._busy = false; this._render(); }
  }
  async _reply() {
    const callId = this._callId;
    this._replying = true;
    this._busy = true; this._error = ''; this._render();
    try {
      await this._prepareAudio('listening', callId);
      await this._hass.callWS({type:'kiosk_phone_intercom/action', ...this._target(), action:'reply', call_id:callId});
    } catch(e) { this._error = e.message || String(e); this._closeAudio(); }
    finally { this._replying = false; this._busy = false; this._render(); }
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
        if (this._savedReplay === replay) replay.error = e.message || String(e);
        return;
      }
      this._error = e.message || String(e);
      const error = this.shadowRoot?.querySelector('.error');
      if (error) error.textContent = this._error;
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
      await this._prepareAudio('ringing', callId);
      await this._hass.callWS({type:'kiosk_phone_intercom/action', ...this._target(), action:'answer', call_id:callId});
    } catch(e) { this._error = e.message || String(e); this._closeAudio(); }
    finally { this._busy = false; this._render(); }
  }
  async _prepareAudio(expectedState, callId = this._callId) {
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) throw new Error('Microphone requires a secure HTTPS connection.');
    this._closeAudio();
    const generation = ++this._audioGeneration;
    const stillCurrent = () => this.isConnected && this._state === expectedState &&
      this._callId === callId && this._audioGeneration === generation;
    const stream = await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true, noiseSuppression:true, autoGainControl:true}});
    if (!stillCurrent()) { stream.getTracks().forEach(t => t.stop()); throw new Error('Call state changed. Please try again.'); }
    this._audio = {stream};
    const ctx = new AudioContext();
    this._audio.ctx = ctx;
    this._inflight = 0; this._audioQueue = [];
    this._metrics = {rtt: null, micDrops: 0, playbackRestarts: 0, playbackDrops: 0}; this._lastMetricUpdate = 0;
    await ctx.resume();
    if (!stillCurrent()) throw new Error('Call state changed. Please try again.');
    const source = ctx.createMediaStreamSource(stream);
    const processor = ctx.createScriptProcessor(4096, 1, 1);
    const silence = ctx.createGain(); silence.gain.value = 0;
    Object.assign(this._audio, {source, processor, silence});
    source.connect(processor); processor.connect(silence); silence.connect(ctx.destination);
    this._sourcePos = 0;
    processor.onaudioprocess = e => this._capture(e.inputBuffer.getChannelData(0), ctx.sampleRate);
  }
  async _startCall(kioskId) {
    this._busy = true; this._error = ''; this._render();
    try {
      await this._prepareAudio('idle');
      await this._hass.callWS({type:'kiosk_phone_intercom/call', ...this._target(), kiosk_id:kioskId});
    } catch(e) { this._error = e.message || String(e); this._closeAudio(); }
    finally { this._busy = false; this._render(); }
  }
  _capture(samples, rate) {
    if (this._state !== 'in_call' || !this._talking || !this._audio) return;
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
    if (this._state !== 'in_call' || !this._talking || !this._talkReady || !this._audio) return;
    while (this._audioQueue.length && this._inflight < MAX_AUDIO_IN_FLIGHT) {
      const {pcm, segment} = this._audioQueue.shift();
      const generation = this._audioGeneration, callId = this._callId, started = performance.now();
      this._inflight++;
      let request;
      try { request = this._hass.callWS({type:'kiosk_phone_intercom/audio', ...this._target(), pcm, segment}); }
      catch (error) { request = Promise.reject(error); }
      Promise.resolve(request).then(() => {
        if (generation !== this._audioGeneration || callId !== this._callId) return;
        const rtt = performance.now() - started;
        this._metrics.rtt = this._metrics.rtt === null ? rtt : .8 * this._metrics.rtt + .2 * rtt;
        this._updateDiagnostics();
      }).catch(e => {
        if (generation !== this._audioGeneration || callId !== this._callId || this._state !== 'in_call') return;
        this._error = `Audio stopped: ${e.message || e}`;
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
    const rtt = m.rtt === null ? 'not measured' : `about ${Math.round(m.rtt)} ms`;
    node.textContent = `Audio acknowledgement: ${rtt}. Microphone chunks dropped: ${m.micDrops}. Playback restarts: ${m.playbackRestarts}; chunks dropped: ${m.playbackDrops}. Restarts can include normal pauses.`;
  }
  async _playSaved(id) {
    if (this._savedReplay) this._closeAudio();
    const request = this._savedReplay = {pending:true};
    this._error = ''; this._render();
    try {
      this._stopDrainingAudio();
      await this._ensurePlayback(true, request);
      if (this._savedReplay !== request || this._state !== 'idle' || this._audio?.ctx?.state !== 'running') return;
      const result = await this._hass.callWS({type:'kiosk_phone_intercom/announcement', ...this._target(), announcement_id:id});
      if (this._savedReplay !== request || this._state !== 'idle') return;
      const binary = atob(result.pcm);
      for (let offset = 0; offset < binary.length; offset += 8192) this._play(btoa(binary.slice(offset, offset + 8192)), true);
    } catch(e) {
      if (this._savedReplay === request) request.error = e.message || String(e);
    } finally {
      if (this._savedReplay === request) { request.pending = false; this._render(); }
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
    } catch(e) {
      const message = `Playback error: ${e.message || e}`;
      if (saved && this._savedReplay) this._savedReplay.error = message;
      else this._error = message;
      this._render();
    }
  }
  async _hangup() {
    if (this._state === 'listening') this._dismissedAnnouncement = this._callId;
    this._closeAudio();
    await this._act('hangup');
    if (this._error) this._dismissedAnnouncement = null;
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
    if (a.ctx) a.ctx.onstatechange = null;
    if (a.processor) { a.processor.onaudioprocess = null; a.processor.disconnect(); }
    a.source?.disconnect(); a.silence?.disconnect(); a.stream.getTracks().forEach(t=>t.stop());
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
}
customElements.define('kiosk-phone-intercom-card', KioskPhoneIntercomCard);
window.customCards = window.customCards || [];
window.customCards.push({type:'kiosk-phone-intercom-card', name:'Kiosk Satellite HomeAssistant Intercom', description:'Foreground audio call from a kiosk'});
