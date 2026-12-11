// Keep live audio bounded while allowing several network round trips in flight.
const MAX_AUDIO_IN_FLIGHT = 6;
const MAX_AUDIO_QUEUED = 6;
const PLAYBACK_AHEAD_SECONDS = 0.18;
const MAX_PLAYBACK_AHEAD_SECONDS = 0.75;
const ANNOUNCEMENT_ENDED = 'Announcement ended';
const KIOSK_STATUS_LABELS = {
  ready:'Ready', checking:'Checking\u2026', off:'Intercom off', key:'Different intercom key',
  tls:'Encryption mismatch', dnd:'Do not disturb', unreachable:'Unreachable',
};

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
    this._onTransportDisconnect = () => {
      const starting = this._startingAnnouncement;
      this._startingAnnouncement = null;
      if (this._sendingAnnouncement) {
        this._setTalking(false);
        this._announcementRecipients = 0;
      }
      if (starting || this._sendingAnnouncement) this._render();
    };
    this._onBlur = () => { if (this._pttMode()) this._setTalking(false); };
    this._onVisibility = () => {
      if (!document.hidden && this._state === 'listening') this._ensurePlayback(true);
      // Hiding a conversation hangs up. An announcement only drops its microphone.
      if (document.hidden && this._sendingAnnouncement) { this._setTalking(false); return; }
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
  connectedCallback() { document.addEventListener('visibilitychange', this._onVisibility); window.addEventListener('blur', this._onBlur); this._subscribe(); }
  disconnectedCallback() {
    document.removeEventListener('visibilitychange', this._onVisibility);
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
    if (e.type === 'state') {
      const previous = this._state, previousCaller = this._caller, previousCall = this._callId;
      const previousInviteStatus = this._inviteStatus, previousKind = this._kind;
      const previousAnnouncementOwner = this._announcementOwner;
      const previouslyHadListeners = this._announcementRecipients > 0;
      const sendingAnnouncement = e.kind === 'broadcast' && e.direction === 'outgoing';
      if (this._announcementHold && (!sendingAnnouncement || e.owner !== true ||
          e.state !== 'in_call' || !(e.recipients > 0) || e.call_id !== previousCall)) this._setTalking(false);

      this._state = e.state; this._caller = e.caller; this._callId = e.call_id || '';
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
      if (e.state === 'in_call' && previous !== 'in_call' && !this._pttMode()) this._setTalking(true);
      // Roster and transcript updates are only shown in idle. Neither should
      // replace a held push-to-talk button during a call.
      if (e.state === 'idle' || previous !== e.state || previousCaller !== e.caller ||
          previousCall !== this._callId || previousInviteStatus !== this._inviteStatus ||
          previousKind !== this._kind || previousAnnouncementOwner !== this._announcementOwner ||
          (this._sendingAnnouncement && previouslyHadListeners !== (this._announcementRecipients > 0))) this._render();
      if (this._state === 'listening' && this._live !== false) this._ensurePlayback();
    }
  }
  _render(focus = this.shadowRoot.activeElement?.dataset) {
    if (this._savedReplay) this._savedReplay.button = null;
    const card = document.createElement('ha-card');
    card.innerHTML = `<style>.box{padding:20px} h2{margin:0 0 12px;font-size:1.2em} .status{margin:10px 0} .kiosk{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:8px 0}.kiosk small{display:block;opacity:.75} button{font:inherit;border:0;border-radius:8px;padding:10px 16px;margin:4px 8px 4px 0;background:var(--primary-color);color:var(--text-primary-color)} button.end{background:var(--error-color,#b3261e);color:white} button:disabled{opacity:.5} button.ptt{touch-action:none;user-select:none;-webkit-user-select:none;min-height:55px} button.ptt.active{background:var(--success-color,#16764a);color:white} .error{color:var(--error-color,#b3261e)}</style><div class="box"><h2></h2><div class="status"></div><div class="buttons"></div><div class="error"></div></div>`;
    const callStyles = document.createElement('style');
    callStyles.textContent = `
      .saved-transcript{margin:0 0 12px;color:var(--secondary-text-color);overflow-wrap:anywhere;white-space:pre-wrap}
      button.saved-play,button[data-announcement-action=delete]{display:inline-grid;place-items:center;min-width:44px;min-height:44px;padding:8px;flex-shrink:0}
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
    `;
    card.append(callStyles);
    card.querySelector('h2').textContent = this._t('Phone intercom');
    const status = card.querySelector('.status');
    status.textContent = ({idle:() => this._t('Waiting for a kiosk call.'), ringing:() => this._t('{caller} is calling.', {caller:this._caller || this._t('Kiosk')}), calling:() => this._t('Calling {caller}\u2026', {caller:this._caller || this._t('kiosk')}), connecting:() => this._t('Connecting audio\u2026'), in_call:() => this._t('Call connected.')})[this._state]?.() || this._state;
    const replayError = this._state === 'idle' && this._savedReplay?.error;
    card.querySelector('.error').textContent = this._errorText(replayError || this._error);
    const box = card.querySelector('.box');
    const buttons = card.querySelector('.buttons');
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
      label.textContent = this._t(announcement ? 'Announcement' : this._state === 'ringing' ? 'Incoming call' : 'Connected');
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
      announce.disabled = starting || !this._kiosks.some(kiosk => kiosk.status === 'ready');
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
        const call = document.createElement('button'); call.textContent = this._t('Call'); call.disabled = starting || kiosk.status !== 'ready';
        call.onclick = () => this._startCall(kiosk.id); row.append(title,call); roster.append(row);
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
      const reminder = document.createElement('p'); reminder.className = 'call-reminder'; reminder.textContent = this._t('Keep this screen open during the call.');
      buttons.querySelector('button.ptt') ? buttons.insertBefore(reminder, buttons.children[1]) : buttons.insertBefore(reminder, buttons.firstChild);
      const details = document.createElement('details');
      const summary = document.createElement('summary'); summary.textContent = this._t('Audio diagnostics');
      const report = document.createElement('p'); report.className = 'diagnostics';
      details.append(summary, report); box.append(details);
    }
    this.shadowRoot.replaceChildren(card);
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
    on = !!on && this._state === 'in_call' && (!sendingAnnouncement ||
      (this._announcementOwner && this._announcementRecipients > 0 && !this._busy && this.isConnected && !document.hidden));
    if (this._talking === on) return;
    this._talking = on;
    this._talkEpoch++;
    const epoch = this._talkEpoch;
    this._talkReady = false;
    if (!on) this._audioQueue.length = 0;
    this._updateTalkingButton();
    if (!on && this._languagePending) queueMicrotask(() => this._refreshLanguage());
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
      if (currentCall() && this._talkEpoch === epoch) {
        this._talkReady = false;
        if (hold && on) this._setTalking(false);
        this._showError(e, 'Unable to change microphone mode: {error}');
      }
    });
  }
  _showError(e, template) {
    this._setError(e, template);
    const error = this.shadowRoot.querySelector('.error');
    if (error) error.textContent = this._errorText();
  }
  async _act(action) {
    const callId = this._callId;
    this._busy = true; this._error = ''; this._render();
    try { await this._hass.callWS({type:'kiosk_phone_intercom/action', ...this._target(), action, call_id:callId}); }
    catch(e) { this._setError(e); }
    finally { this._busy = false; this._render(); }
  }
  async _reply() {
    const callId = this._callId;
    this._replying = true;
    this._busy = true; this._error = ''; this._render();
    try {
      await this._prepareAudio('listening', callId);
      await this._hass.callWS({type:'kiosk_phone_intercom/action', ...this._target(), action:'reply', call_id:callId});
    } catch(e) { this._setError(e); this._closeAudio(); }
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
      await this._prepareAudio('ringing', callId);
      await this._hass.callWS({type:'kiosk_phone_intercom/action', ...this._target(), action:'answer', call_id:callId});
    } catch(e) { this._setError(e); this._closeAudio(); }
    finally { this._busy = false; this._render(); }
  }
  async _prepareAudio(expectedState, callId = this._callId) {
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) throw new Error('Microphone requires a secure HTTPS connection.');
    this._closeAudio();
    const generation = ++this._audioGeneration;
    const stillCurrent = () => this.isConnected && this._state === expectedState &&
      this._callId === callId && this._audioGeneration === generation;
    const stream = await this._getMicrophone();
    if (!stillCurrent()) { stream.getTracks().forEach(t => t.stop()); throw new Error('Call state changed. Please try again.'); }
    this._audio = {stream};
    const ctx = new AudioContext();
    this._audio.ctx = ctx;
    this._inflight = 0; this._audioQueue = [];
    this._metrics = {rtt: null, micDrops: 0, playbackRestarts: 0, playbackDrops: 0}; this._lastMetricUpdate = 0;
    await ctx.resume();
    if (!stillCurrent()) throw new Error('Call state changed. Please try again.');
    this._connectMicrophone(this._audio);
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
      if (this._announcementHold !== hold) { stream.getTracks().forEach(track => track.stop()); return; }
      const audio = {stream};
      hold.audio = this._audio = audio;
      audio.ctx = new AudioContext();
      await audio.ctx.resume();
      if (this._announcementHold !== hold) return;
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
  async _startCall(kioskId) {
    this._busy = true; this._error = ''; this._render();
    try {
      await this._prepareAudio('idle');
      await this._hass.callWS({type:'kiosk_phone_intercom/call', ...this._target(), kiosk_id:kioskId});
    } catch(e) { this._setError(e); this._closeAudio(); }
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
      try { request = this._hass.callWS({type:'kiosk_phone_intercom/audio', ...this._target(), pcm, segment, call_id:callId}); }
      catch (error) { request = Promise.reject(error); }
      Promise.resolve(request).then(() => {
        if (generation !== this._audioGeneration || callId !== this._callId) return;
        const rtt = performance.now() - started;
        this._metrics.rtt = this._metrics.rtt === null ? rtt : .8 * this._metrics.rtt + .2 * rtt;
        this._updateDiagnostics();
      }).catch(e => {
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
    return language === 'fr' ? 'Appel audio depuis un kiosque, au premier plan' : 'Foreground audio call from a kiosk';
  }
});
