const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

(async () => {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', {url:'https://ha.example/',runScripts:'outside-only',pretendToBeVisual:true});
  const w = dom.window;
  Object.defineProperty(w, 'isSecureContext', {value:true, configurable:true});
  let stopped = false, captured, delivered, stoppedContext = false, playbacks = 0, autoplayBlocked = false;
  const track = {stop: () => {stopped = true;}};
  Object.defineProperty(w.navigator, 'mediaDevices', {value:{getUserMedia: async () => ({getTracks:()=>[track]})}});
  const sources = [];
  class FakeAudioContext {
    constructor(){this.sampleRate=48000;this.currentTime=10;this.destination={};this.state='suspended';}
    resume(){if (autoplayBlocked) return new Promise(() => {}); this.state='running'; return Promise.resolve();}
    close(){stoppedContext=true;this.state='closed';return Promise.resolve();}
    createMediaStreamSource(){return {connect(){},disconnect(){}};}
    createScriptProcessor(){captured={connect(){},disconnect(){}};return captured;}
    createGain(){return {gain:{value:1},connect(){},disconnect(){}};}
    createBuffer(channels,n,rate){return {duration:n/rate,getChannelData:()=>new Float32Array(n)};}
    createBufferSource(){const source = {connect(){},start(t){delivered=t; playbacks++;}}; sources.push(source); return source;}
  }
  w.AudioContext = FakeAudioContext;
  // Exercise the card even if the script is decoded using a legacy charset.
  w.eval(fs.readFileSync('custom_components/kiosk_phone_intercom/frontend/card.js','latin1'));
  let onEvent, subscription; const messages=[];
  const hass = {
    connection:Object.assign(new w.EventTarget(), {
      connected:true,
      subscribeMessage: async (cb, msg) => {subscription=msg; onEvent=cb; return ()=>{};},
    }),
    callWS: async msg => {messages.push(msg);}
  };
  const card=w.document.createElement('kiosk-phone-intercom-card');
  card.setConfig({entry_id:'phone-entry'});
  w.document.body.appendChild(card); card.hass=hass;
  await new Promise(r=>setTimeout(r,0));
  assert.equal(subscription.entry_id, 'phone-entry');
  const normalMicrophone = w.navigator.mediaDevices.getUserMedia;
  const normalResume = FakeAudioContext.prototype.resume;
  for (const stage of ['permission', 'resume']) {
    let reached, release, stops = 0;
    const waiting = new Promise(resolve => { reached = resolve; });
    const delay = new Promise(resolve => { release = resolve; });
    w.navigator.mediaDevices.getUserMedia = async () => {
      if (stage === 'permission') { reached(); await delay; }
      return {getTracks: () => [{stop: () => { stops++; }}]};
    };
    FakeAudioContext.prototype.resume = async () => {
      if (stage === 'resume') { reached(); await delay; }
    };
    onEvent({type:'state',state:'ringing',caller:'Kitchen',call_id:'first'});
    const answering = card._answer();
    await waiting;
    onEvent({type:'state',state:'idle'});
    onEvent({type:'state',state:'ringing',caller:'Bedroom',call_id:'second'});
    release();
    await answering;
    assert.equal(messages.length, 0, 'a replacement call must wait for its own Answer');
    assert.equal(stops, 1, 'release the microphone acquired for the first call');
    assert.equal(stoppedContext, true, 'close any audio context created for the first call');
    assert.equal(card._audio, null);
    assert.match(card.shadowRoot.textContent, /Bedroom is calling/);
  }
  w.navigator.mediaDevices.getUserMedia = normalMicrophone;
  FakeAudioContext.prototype.resume = normalResume;
  stoppedContext = false;
  onEvent({type:'state',state:'ringing',caller:'Kitchen',call_id:'call1'});
  assert.match(card.shadowRoot.textContent,/Kitchen is calling/);
  const liveRegion = card.shadowRoot.querySelector('[aria-live="polite"]');
  assert(liveRegion, 'card has an aria-live region');
  const liveRegionRemovals = [];
  const liveRegionObserver = new w.MutationObserver(records => {
    for (const record of records) {
      for (const node of record.removedNodes) {
        if (node === liveRegion) liveRegionRemovals.push(node);
      }
    }
  });
  liveRegionObserver.observe(card.shadowRoot, {childList:true});
  assert.match(liveRegion.textContent, /^Kitchen is calling\./);
  assert.equal(card.shadowRoot.querySelector('.call-hero h2').textContent, 'Kitchen');
  assert.deepEqual([...card.shadowRoot.querySelectorAll('.buttons button')].map(b=>b.textContent), ['Answer','Decline']);
  await card._answer();
  assert.equal(messages[0].action,'answer');
  assert.equal(messages[0].entry_id,'phone-entry');
  assert.equal(messages[0].call_id,'call1');
  onEvent({type:'state',state:'in_call',caller:'Kitchen',call_id:'call1'});
  const audioEvent = {inputBuffer:{getChannelData:()=>new Float32Array(4096).fill(.5)}};
  captured.onaudioprocess(audioEvent);
  await new Promise(r=>setTimeout(r,0));
  assert.equal(messages.filter(x=>x.type==='kiosk_phone_intercom/audio').length, 0, 'PTT starts muted');
  assert.equal(card.shadowRoot.querySelector('.call-label').textContent, 'Connected');
  assert.equal(card.shadowRoot.querySelector('[aria-live="polite"]'), liveRegion,
    'live region node survives re-renders');
  assert.equal(liveRegion.textContent, 'Call connected.');
  assert.deepEqual([...card.shadowRoot.querySelectorAll('.buttons button')].map(b=>b.textContent), ['Hold to talk','Switch to hands-free','Hang up']);
  assert.match(card.shadowRoot.querySelector('.call-reminder').textContent, /Microphone and camera pause while this screen is hidden/);
  const ptt=card.shadowRoot.querySelector('button.ptt');
  assert(ptt && /Hold to talk/.test(ptt.textContent));
  ptt.dispatchEvent(new w.MouseEvent('pointerdown',{button:0,bubbles:true,cancelable:true}));
  await new Promise(r=>setTimeout(r,0));
  onEvent({type:'state',state:'in_call',caller:'Kitchen',call_id:'call1',kiosks:[{id:'k',name:'Kitchen',status:'ready'}]});
  assert.equal(card.shadowRoot.querySelector('button.ptt'),ptt, 'discovery update must not replace a held button');
  onEvent({type:'state',state:'in_call',caller:'Kitchen',call_id:'call1',
    announcements:[{id:'previous',name:'Kitchen',seconds:1,text:'A late transcript'}]});
  assert.equal(card.shadowRoot.querySelector('button.ptt'),ptt, 'a late transcript must not replace a held button');
  assert.equal(card._talking,true);
  captured.onaudioprocess(audioEvent);
  await new Promise(r=>setTimeout(r,0));
  let packet=messages.find(x=>x.type==='kiosk_phone_intercom/audio');
  assert(packet); const bytes=Buffer.from(packet.pcm,'base64');
  assert.equal(bytes.readInt16LE(0),16383); assert(bytes.length > 2700 && bytes.length < 2800);
  ptt.dispatchEvent(new w.MouseEvent('pointerup',{button:0,bubbles:true,cancelable:true}));
  captured.onaudioprocess(audioEvent);
  await new Promise(r=>setTimeout(r,0));
  assert.equal(messages.filter(x=>x.type==='kiosk_phone_intercom/audio').length, 1, 'release stops sending');
  assert.deepEqual(messages.filter(x=>x.type==='kiosk_phone_intercom/talk').map(x=>x.on), [true,false]);
  ptt.dispatchEvent(new w.KeyboardEvent('keydown',{key:' ',bubbles:true,cancelable:true}));
  assert.equal(card._talking,true);
  ptt.dispatchEvent(new w.KeyboardEvent('keyup',{key:' ',bubbles:true,cancelable:true}));
  assert.equal(card._talking,false);
  ptt.dispatchEvent(new w.MouseEvent('pointerdown',{button:0,bubbles:true,cancelable:true}));
  ptt.dispatchEvent(new w.Event('pointercancel',{bubbles:true}));
  assert.equal(card._talking,false, 'pointer cancellation releases PTT');
  const switchButton=[...card.shadowRoot.querySelectorAll('button')].find(b=>b.textContent==='Switch to hands-free');
  switchButton.click();
  assert.equal(card._talking,true);
  await new Promise(r=>setTimeout(r,0));
  captured.onaudioprocess(audioEvent);
  await new Promise(r=>setTimeout(r,0));
  assert.equal(messages.filter(x=>x.type==='kiosk_phone_intercom/audio').length, 2, 'hands-free sends without holding');
  onEvent({type:'audio',pcm:Buffer.from([0,0,0,0]).toString('base64')});
  assert(delivered >= 10);
  onEvent({type:'state',state:'idle',caller:''});
  assert(stopped && stoppedContext);
  onEvent({type:'state',state:'idle',caller:'',kiosks:[
    {id:'kitchen',name:'Kitchen',status:'ready'}, {id:'office',name:'Office',status:'key'}]});
  await new Promise(r=>setTimeout(r,0));
  liveRegionObserver.disconnect();
  assert.equal(liveRegionRemovals.length, 0,
    'live region is never removed from the shadow DOM during transitions');
  assert.equal(card.shadowRoot.querySelector('[aria-live="polite"]'), liveRegion);
  assert.match(card.shadowRoot.textContent,/Kitchen/);
  const rows = card.shadowRoot.querySelectorAll('.kiosk');
  assert.equal(rows.length,2);
  assert.equal(rows[0].querySelector('button').disabled,false);
  assert.equal(rows[1].querySelector('button').disabled,true);
  await card._startCall('kitchen');
  assert(messages.some(x=>x.type==='kiosk_phone_intercom/call' && x.kiosk_id==='kitchen'));
  onEvent({type:'state',state:'calling',caller:'Kitchen',call_id:'outgoing'});
  assert.match(card.shadowRoot.textContent,/Calling Kitchen/);
  onEvent({type:'state',state:'calling',caller:'Kitchen',call_id:'outgoing',invite_status:'ringing'});
  assert.match(card.shadowRoot.querySelector('.status').textContent, /Kitchen is ringing.*Action button/);
  onEvent({type:'state',state:'calling',caller:'Kitchen',call_id:'outgoing',invite_status:'auto'});
  assert.match(card.shadowRoot.querySelector('.status').textContent, /Kitchen will answer automatically/);
  assert.doesNotMatch(card.shadowRoot.querySelector('.status').textContent, /Action button/);
  const cancel = [...card.shadowRoot.querySelectorAll('button')].find(b=>b.textContent==='Cancel');
  await cancel.onclick();
  assert.equal(messages.at(-1).action, 'hangup');
  assert.equal(messages.at(-1).call_id, 'outgoing');
  onEvent({type:'state',state:'idle',caller:'',reason:'Call declined'});
  assert.match(card.shadowRoot.textContent,/Call declined/);

  const announceButton = () => [...card.shadowRoot.querySelectorAll('.buttons button')].find(b => b.textContent === 'Announce to all');
  assert.ok(announceButton()?.disabled, 'Announce to all is visible but disabled without ready devices');
  // A lone Do-not-disturb kiosk cannot receive an announcement...
  onEvent({type:'state', state:'idle', kiosks:[{id:'kitchen',name:'Kitchen',status:'dnd',announce:false}]});
  assert.ok(announceButton()?.disabled, 'Announce to all stays disabled for only a DND kiosk');
  // ...but a lone Do-not-disturb phone can (it saves the audio), while a
  // 1:1 call to it stays disabled.
  onEvent({type:'state', state:'idle', kiosks:[{id:'phone',name:'Bedroom phone',status:'dnd',announce:true}]});
  assert.equal(announceButton()?.disabled, false, 'Announce to all is enabled for only a DND phone');
  const dndCall = card.shadowRoot.querySelector('.kiosk button[aria-label="Call"]');
  assert.ok(dndCall?.disabled, '1:1 call stays disabled for a DND phone');
  const announcementRoster = {type:'state', state:'idle', kiosks:[{id:'kitchen',name:'Kitchen',status:'ready',announce:true}]};
  const normalCallWS = hass.callWS;
  const outgoingAnnouncement = {type:'state', kind:'broadcast', direction:'outgoing', call_id:'live-out', owner:true, recipients:1};
  const connectedAnnouncement = {...outgoingAnnouncement, state:'in_call'};
  onEvent({...outgoingAnnouncement, state:'in_call', owner:false});
  assert.equal(card.shadowRoot.querySelectorAll('.buttons button').length, 0, 'an observer cannot control another card’s announcement');
  onEvent(announcementRoster);
  let releaseBroadcast;
  hass.callWS = async msg => {
    messages.push(msg);
    if (msg.type === 'kiosk_phone_intercom/broadcast') {
      onEvent({...outgoingAnnouncement, state:'calling'});
      await new Promise(resolve => { releaseBroadcast = resolve; });
    }
    if (msg.action === 'hangup') onEvent(announcementRoster);
  };
  let announcementMicAsks = 0, announcementTracksStopped = 0;
  w.navigator.mediaDevices.getUserMedia = async () => {
    announcementMicAsks++;
    return {getTracks: () => [{stop: () => { announcementTracksStopped++; }}]};
  };
  const starting = announceButton().onclick();
  assert.equal(announcementMicAsks, 0, 'starting a broadcast does not request microphone permission');
  assert.deepEqual({...messages.at(-1)}, {type:'kiosk_phone_intercom/broadcast',entry_id:'phone-entry'});
  assert.equal(card.shadowRoot.querySelector('.status').textContent, 'Starting announcement\u2026');
  assert.equal([...card.shadowRoot.querySelectorAll('.buttons button')].find(b => b.textContent === 'Cancel').disabled, false,
    'the announcement can be canceled while devices are connecting');
  releaseBroadcast();
  await starting;
  const audioCount = () => messages.filter(m => m.type === 'kiosk_phone_intercom/audio').length;
  const beforeAudio = audioCount();
  const beforePlayback = playbacks;
  onEvent(connectedAnnouncement);
  assert.equal(card.shadowRoot.querySelector('.call-hero h2').textContent, 'Announce to all');
  assert.equal(card.shadowRoot.querySelector('.call-icon ha-icon').getAttribute('icon'), 'mdi:bullhorn');
  assert.deepEqual([...card.shadowRoot.querySelectorAll('.buttons button')].map(b => b.textContent), ['Hold to talk', 'End announcement']);
  onEvent({type:'audio', pcm:'AQA='});
  await new Promise(r => setTimeout(r, 0));
  assert.equal(announcementMicAsks, 0, 'connecting to recipients does not acquire the microphone');
  assert.equal(audioCount(), beforeAudio, 'announcement starts muted even with hands-free selected for calls');
  assert.equal(playbacks, beforePlayback, 'a sent announcement is one-way');
  const announceTalk = card.shadowRoot.querySelector('button.ptt');
  announceTalk.dispatchEvent(new w.MouseEvent('pointerdown', {button:0,bubbles:true,cancelable:true}));
  await new Promise(r => setTimeout(r, 0));
  assert.equal(announcementMicAsks, 1);
  assert.equal(announceTalk.textContent, 'Announcing\u2026 release to mute');
  captured.onaudioprocess(audioEvent);
  await new Promise(r => setTimeout(r, 0));
  assert.equal(audioCount(), beforeAudio + 1);
  assert.equal(messages.at(-1).call_id, 'live-out', 'microphone frames are bound to this announcement');
  assert.equal(messages.findLast(m => m.type === 'kiosk_phone_intercom/talk').call_id, 'live-out');
  const announcementContext = card._audio.ctx;
  const lateAudioCallback = captured.onaudioprocess;
  announceTalk.dispatchEvent(new w.MouseEvent('pointerup', {button:0,bubbles:true,cancelable:true}));
  assert.equal(announcementTracksStopped, 1, 'release stops the microphone track immediately');
  assert.equal(announcementContext.state, 'closed', 'release closes the microphone context immediately');
  lateAudioCallback(audioEvent);
  await new Promise(r => setTimeout(r, 0));
  assert.equal(audioCount(), beforeAudio + 1, 'release stops phone announcement audio');
  assert.deepEqual(messages.filter(m => m.type === 'kiosk_phone_intercom/talk' && m.call_id === 'live-out').map(m => m.on), [true, false]);

  const tick = () => new Promise(r => setTimeout(r, 0));
  const holdAnnouncement = () => card.shadowRoot.querySelector('button.ptt').dispatchEvent(
    new w.MouseEvent('pointerdown', {button:0,bubbles:true,cancelable:true}));
  const askAnnouncementMic = w.navigator.mediaDevices.getUserMedia;
  let grantMicrophone;
  w.navigator.mediaDevices.getUserMedia = () => new Promise(resolve => {
    grantMicrophone = () => resolve({getTracks: () => [{stop: () => { announcementTracksStopped++; }}]});
  });
  holdAnnouncement();
  assert.equal(announceTalk.textContent, 'Opening microphone\u2026');
  const beforePromptRelease = messages.length;
  w.dispatchEvent(new w.Event('blur'));
  assert.equal(announceTalk.textContent, 'Hold to talk');
  grantMicrophone();
  await tick();
  assert.equal(announcementTracksStopped, 2, 'a permission grant after blur immediately stops its track');
  assert.equal(messages.length, beforePromptRelease, 'the canceled hold sends neither talk nor audio');
  assert.equal(card._audio, null);
  w.navigator.mediaDevices.getUserMedia = askAnnouncementMic;
  holdAnnouncement();
  await tick();
  assert.equal(announceTalk.textContent, 'Announcing\u2026 release to mute', 'a fresh hold after permission can talk');
  captured.onaudioprocess(audioEvent);
  await tick();
  assert.equal(audioCount(), beforeAudio + 2);
  w.dispatchEvent(new w.Event('blur'));
  await tick();

  let finishResume;
  FakeAudioContext.prototype.resume = () => new Promise(resolve => { finishResume = resolve; });
  holdAnnouncement();
  await tick();
  const suspendedMic = card._audio.ctx;
  const beforeResumeRelease = {tracks:announcementTracksStopped, messages:messages.length};
  announceTalk.dispatchEvent(new w.MouseEvent('pointerup', {button:0,bubbles:true,cancelable:true}));
  assert.equal(announcementTracksStopped, beforeResumeRelease.tracks + 1, 'release also stops tracks while Web Audio resumes');
  assert.equal(suspendedMic.state, 'closed');
  finishResume();
  await tick();
  assert.equal(messages.length, beforeResumeRelease.messages, 'a stale context resume cannot start transmitting');
  FakeAudioContext.prototype.resume = normalResume;

  const releaseTriggers = [
    ['window blur', () => w.dispatchEvent(new w.Event('blur'))],
    ['tab hide', () => {
      Object.defineProperty(w.document, 'hidden', {value:true, configurable:true});
      w.document.dispatchEvent(new w.Event('visibilitychange'));
      delete w.document.hidden;
    }],
    ['last recipient leaving', () => onEvent({...outgoingAnnouncement, state:'connecting', recipients:0})],
    ['announcement ended by bridge', () => onEvent({...announcementRoster, reason:'Announcement ended'})],
    ['WebSocket disconnect', () => {
      hass.connection.connected = false;
      hass.connection.dispatchEvent(new w.Event('disconnected'));
    }],
    ['card disconnect', () => card.remove()],
  ];
  for (const [label, release] of releaseTriggers) {
    holdAnnouncement();
    await tick();
    const ctx = card._audio.ctx;
    const stoppedBefore = announcementTracksStopped;
    release();
    assert.equal(announcementTracksStopped, stoppedBefore + 1, `${label} releases the microphone`);
    assert.equal(ctx.state, 'closed', `${label} closes the context`);
    await tick();
    assert.ok(!messages.some(m => m.action === 'hangup' && m.call_id === 'live-out'), `${label} does not send a hangup`);
    if (!card.isConnected) { w.document.body.appendChild(card); await tick(); }
    hass.connection.connected = true;
    onEvent(connectedAnnouncement);
    assert.equal(card.shadowRoot.querySelector('button.ptt').textContent, 'Hold to talk', 'a listener never inherits an earlier hold');
  }

  const existingCallWS = hass.callWS;
  let finishEnd;
  hass.callWS = msg => {
    if (msg.action !== 'hangup') return existingCallWS(msg);
    messages.push(msg);
    onEvent({...connectedAnnouncement, state:'ending'});
    return new Promise(resolve => { finishEnd = () => { onEvent(announcementRoster); resolve(); }; });
  };
  holdAnnouncement();
  await tick();
  const contextAtEnd = card._audio.ctx;
  const stoppedBeforeEnd = announcementTracksStopped;
  const endAnnouncement = card.shadowRoot.querySelector('.buttons .end').onclick();
  assert.equal(announcementTracksStopped, stoppedBeforeEnd + 1, 'End announcement releases the microphone immediately');
  assert.equal(contextAtEnd.state, 'closed');
  assert.equal(card.shadowRoot.querySelector('.status').textContent, 'Ending announcement…');
  assert.equal(card.shadowRoot.querySelector('.buttons button'), null, 'no controls are available during teardown');
  finishEnd();
  await endAnnouncement;
  assert.equal(messages.at(-1).action, 'hangup');
  assert.equal(messages.at(-1).call_id, 'live-out');
  assert.ok(announceButton() && !announceButton().disabled, 'the card returns to idle');

  // Leaving idle for an unrelated call retires the startup request, even if
  // it has not yet received a WebSocket result.
  const deferredStarts = [];
  hass.callWS = msg => {
    messages.push(msg);
    return new Promise((resolve, reject) => deferredStarts.push({resolve, reject}));
  };
  onEvent({...announcementRoster, announcements:[{id:'earlier',name:'Kitchen',seconds:1}]});
  const supersededStart = announceButton().onclick();
  assert.ok(announceButton().disabled, 'a pending start prevents duplicates');
  assert.ok(card.shadowRoot.querySelector('.saved button.saved-play').disabled);
  onEvent({type:'state', state:'ringing', caller:'Office', call_id:'new-incoming'});
  assert.match(card.shadowRoot.querySelector('.status').textContent, /Office is calling/);
  onEvent(announcementRoster);
  assert.equal(announceButton().disabled, false, 'idle is available even while the superseded request is pending');
  const replacementStart = announceButton().onclick();
  deferredStarts[0].reject(new Error('An obsolete startup error'));
  await supersededStart;
  assert.ok(announceButton().disabled, 'the obsolete reply must not clear the replacement start guard');
  assert.equal(card.shadowRoot.querySelector('.error').textContent, '');
  deferredStarts[1].resolve();
  await replacementStart;
  assert.equal(announceButton().disabled, false);

  for (const [secure, api, error] of [
    [false, w.navigator.mediaDevices.getUserMedia, /requires a secure HTTPS connection/],
    [true, undefined, /does not support microphone capture/],
  ]) {
    const microphoneAPI = w.navigator.mediaDevices.getUserMedia;
    Object.defineProperty(w, 'isSecureContext', {value:secure, configurable:true});
    w.navigator.mediaDevices.getUserMedia = api;
    await announceButton().onclick();
    assert.equal(deferredStarts.length, 2, 'unsupported browsers must not alert recipients');
    assert.match(card.shadowRoot.querySelector('.error').textContent, error);
    w.navigator.mediaDevices.getUserMedia = microphoneAPI;
  }
  hass.callWS = async () => { throw new Error('No devices accepted the announcement'); };
  await announceButton().onclick();
  assert.equal(card.shadowRoot.querySelector('.error').textContent, 'No devices accepted the announcement');
  assert.equal(card._audio, null);
  hass.callWS = normalCallWS;
  w.navigator.mediaDevices.getUserMedia = normalMicrophone;

  let micAsks = 0;
  const askMicrophone = w.navigator.mediaDevices.getUserMedia;
  w.navigator.mediaDevices.getUserMedia = async () => { micAsks++; return askMicrophone(); };
  const heard = playbacks;
  onEvent({type:'state', state:'listening', caller:'Kitchen', call_id:'announcement', kind:'broadcast', caller_id:'kitchen'});
  await new Promise(r => setTimeout(r, 0));
  assert.equal(micAsks, 0, 'an announcement does not open the microphone');
  assert.match(card.shadowRoot.textContent, /Kitchen is announcing/);
  assert.equal(card.shadowRoot.querySelector('.call-label').textContent, 'Announcement');
  assert.match(card.shadowRoot.textContent, /Your microphone stays off/);
  assert.deepEqual([...card.shadowRoot.querySelectorAll('.buttons button')].map(b => b.textContent), ['Dismiss', 'Reply']);
  onEvent({type:'audio', pcm:Buffer.from([0, 0, 0, 0]).toString('base64')});
  await new Promise(r => setTimeout(r, 0));
  assert.equal(playbacks, heard + 1, 'announcement audio plays through the page');
  let hidden = false;
  Object.defineProperty(w.document, 'hidden', {configurable:true, get:() => hidden});
  hidden = true;
  card._onVisibility();
  assert.equal(messages.filter(x => x.action === 'hangup' && x.call_id === 'announcement').length, 0, 'hiding the page leaves the announcement up');
  const dismiss = [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Dismiss');
  await dismiss.onclick();
  assert.equal(messages.at(-1).action, 'hangup');
  assert.equal(messages.at(-1).call_id, 'announcement');
  onEvent({type:'state', state:'idle', caller:'', reason:'Announcement ended'});
  assert.equal(card.shadowRoot.querySelector('.error').textContent, '', 'a normal announcement end does not show a footer');
  onEvent({type:'state', state:'idle', caller:'', reason:'Audio connection lost'});
  assert.equal(card.shadowRoot.querySelector('.error').textContent, 'Audio connection lost', 'connection failures are still visible');

  autoplayBlocked = true;
  stoppedContext = false;
  onEvent({type:'state', state:'listening', caller:'Kitchen', call_id:'autoplay', kind:'broadcast'});
  const pendingHeard = playbacks;
  onEvent({type:'audio', pcm:Buffer.from([0, 0, 0, 0]).toString('base64')});
  assert.equal(playbacks, pendingHeard);
  const enable = [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Enable announcement audio');
  assert.ok(enable, 'a blocked browser offers a manual way to start audio');
  autoplayBlocked = false;
  await enable.onclick();
  assert.equal(playbacks, pendingHeard + 1, 'unlocking audio plays the queued frame');
  onEvent({type:'state', state:'idle', caller:'', reason:'Announcement ended'});
  assert.equal(stoppedContext, false, 'normal end lets the queued final audio play');
  await new Promise(r => setTimeout(r, 280));
  assert.equal(stoppedContext, true, 'the playback context closes after the queue drains');

  hidden = false;
  onEvent({type:'state', state:'listening', caller:'Kitchen', call_id:'announcement-2', kind:'broadcast', caller_id:'kitchen'});
  await new Promise(r => setTimeout(r, 0));
  const previousCall = hass.callWS;
  hass.callWS = async msg => {
    messages.push(msg);
    if (msg.action === 'reply') {
      onEvent({type:'state', state:'idle', caller:'', call_id:''});
      onEvent({type:'state', state:'calling', caller:'Kitchen', call_id:'callback', kind:'call'});
    }
  };
  const reply = [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Reply');
  await reply.onclick();
  hass.callWS = previousCall;
  assert.equal(micAsks, 1, 'calling back asks for the microphone');
  assert.equal(messages.at(-1).action, 'reply');
  assert.equal(messages.at(-1).call_id, 'announcement-2');
  assert.ok(card._audio, 'the callback keeps the microphone opened for the outgoing call');
  assert.match(card.shadowRoot.textContent, /Calling Kitchen/);
  const announcements = [
    {id:'saved-1', name:'Kitchen', seconds:1, text:''},
    {id:'saved-2', name:'Office', seconds:2, text:''},
  ];
  const idle = {type:'state', state:'idle', caller:'', call_id:'', kiosks:[{id:'k1', name:'Kitchen', status:'ready'}]};
  const savedButtons = () => [...card.shadowRoot.querySelectorAll('.saved button.saved-play')];
  const replayState = () => savedButtons().map(b => [b.getAttribute('aria-label'), b.disabled]);
  onEvent({...idle, audible_announcements:false, announcements:[announcements[0]]});
  const replayIds = [];
  hass.callWS = async message => {
    replayIds.push(message.announcement_id);
    return {pcm: Buffer.alloc(8196).toString('base64')};
  };
  await savedButtons()[0].onclick();
  assert.deepEqual(replayState(), [['Stop', false]]);
  for (const stoppedState of ['interrupted', 'suspended']) {
    const pausedContext = card._audio.ctx;
    pausedContext.state = stoppedState;
    pausedContext.onstatechange();
    assert.doesNotMatch(card.shadowRoot.textContent, /Enable announcement audio/, 'text-only mode has no audio unlock button');
    assert.deepEqual(replayState(), [['Play', false]], `the single recording can be retried when audio is ${stoppedState}`);
    const beforeRetry = playbacks;
    savedButtons()[0].click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(pausedContext.state, 'closed', 'retry stops the old replay');
    assert.equal(playbacks, beforeRetry + 2, 'retry schedules every chunk from the beginning');
    assert.deepEqual(replayState(), [['Stop', false]]);
  }
  assert.deepEqual(replayIds, ['saved-1', 'saved-1', 'saved-1'], 'each retry fetches the same recording again');
  sources.at(-1).onended();
  onEvent({...idle, announcements});
  assert.match(card.shadowRoot.textContent, /Saved announcements/);
  assert.deepEqual([...card.shadowRoot.querySelectorAll('.saved button')].map(b => b.getAttribute('aria-label') || b.textContent),
    ['Play', 'Delete', 'Play', 'Delete']);
  const deleteButtons = card.shadowRoot.querySelectorAll('[data-announcement-action="delete"]');
  assert.equal(deleteButtons.length, announcements.length, 'each saved recording has its own Delete button');
  for (const button of deleteButtons) {
    assert.ok(button.matches('.end'), 'Delete uses the red destructive action style');
    assert.equal(button.textContent, '', 'Delete is shown as an icon, not visible text');
    assert.equal(button.getAttribute('aria-label'), 'Delete');
    assert.equal(button.querySelector('ha-icon')?.getAttribute('icon'), 'mdi:delete');
    assert.equal(button.querySelector('ha-icon')?.getAttribute('aria-hidden'), 'true');
  }
  assert.equal(card.shadowRoot.querySelector('.saved p'), null, 'playback is available before transcription');

  const spoken = 'Dinner is ready. <b>Come downstairs!</b>';
  onEvent({...idle, announcements:[{...announcements[0], text:spoken}, announcements[1]]});
  const [, transcribed, audioOnly] = card.shadowRoot.querySelector('.saved').children;
  const play = transcribed.querySelector('button');
  const transcript = transcribed.querySelector('p');
  assert.equal(play.textContent, '', 'Play is shown as an icon, not visible text');
  assert.equal(play.querySelector('ha-icon')?.getAttribute('icon'), 'mdi:play');
  assert.equal(play.querySelector('ha-icon')?.getAttribute('aria-hidden'), 'true');
  assert.equal(transcript?.textContent, spoken, 'show the completed transcript as plain text');
  assert.ok(play.compareDocumentPosition(transcript) & w.Node.DOCUMENT_POSITION_FOLLOWING,
    'the transcript follows its own Play button');
  assert.equal(transcript.querySelector('b'), null, 'transcribed words are not interpreted as HTML');
  assert.equal(audioOnly.querySelector('p'), null, 'a different recording has no transcript');
  const pendingReplay = new Map();
  hass.callWS = message => {
    assert.equal(message.type, 'kiosk_phone_intercom/announcement');
    return new Promise(resolve => pendingReplay.set(message.announcement_id, resolve));
  };
  const firstReplay = play.onclick();
  assert.deepEqual(replayState(), [['Loading…', true], ['Play', false]], 'only the clicked row shows loading');
  await new Promise(resolve => setImmediate(resolve));
  const secondReplay = savedButtons()[1].onclick();
  assert.deepEqual(replayState(), [['Play', false], ['Loading…', true]], 'another row can take over while loading');
  const savedHeard = playbacks;
  pendingReplay.get('saved-1')({pcm: Buffer.alloc(4).toString('base64')});
  await firstReplay;
  assert.equal(playbacks, savedHeard, 'the superseded reply cannot start playing');
  assert.deepEqual(replayState(), [['Play', false], ['Loading…', true]], 'a stale reply cannot reset another row');
  pendingReplay.get('saved-2')({pcm: Buffer.alloc(8196).toString('base64')});
  await secondReplay;
  assert.equal(playbacks, savedHeard + 2, 'playing a saved announcement schedules its audio');
  assert.deepEqual(replayState(), [['Play', false], ['Stop', false]]);
  assert.equal(savedButtons()[1].querySelector('ha-icon')?.getAttribute('icon'), 'mdi:stop');
  sources.at(-2).onended?.();
  assert.deepEqual(replayState(), [['Play', false], ['Stop', false]], 'intermediate audio chunks do not reset the row');
  sources.at(-1).onended?.();
  assert.deepEqual(replayState(), [['Play', false], ['Play', false]], 'the row resets when its audio finishes');

  hass.callWS = async () => ({pcm: Buffer.alloc(4).toString('base64')});
  await savedButtons()[0].onclick();
  onEvent({...idle, announcements}); // A snapshot can replace the buttons during playback.
  const [playingButton, focusedPlay] = savedButtons();
  focusedPlay.focus();
  assert.ok(card.shadowRoot.activeElement === focusedPlay, 'the second Play button is focused before the first finishes');
  sources.at(-1).onended();
  assert.ok(card.shadowRoot.activeElement === focusedPlay, 'the second Play button stays focused after the first finishes');
  assert.ok(savedButtons()[0] === playingButton, 'the finished button is updated in place');
  assert.deepEqual(replayState(), [['Play', false], ['Play', false]], 'the current first button resets after the snapshot');

  await savedButtons()[0].onclick();
  const stoppedReplay = card._audio.ctx;
  const stoppedSource = sources.at(-1);
  const stop = savedButtons()[0];
  stop.focus();
  // WebAudio can suspend before delivering statechange, while the button still says Stop.
  stoppedReplay.state = 'suspended';
  assert.deepEqual(replayState(), [['Stop', false], ['Play', false]]);
  let stopRequests = 0;
  hass.callWS = async () => {
    stopRequests++;
    return {pcm: Buffer.alloc(4).toString('base64')};
  };
  stop.click();
  assert.equal(stoppedReplay.state, 'closed', 'clicking Stop stops the saved audio');
  assert.deepEqual(replayState(), [['Play', false], ['Play', false]], 'displayed Stop must not restart suspended audio');
  assert.equal(card.shadowRoot.activeElement, savedButtons()[0], 'focus stays on the same row after stopping');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(stopRequests, 0, 'Stop does not request another replay');
  stoppedSource.onended?.();
  assert.deepEqual(replayState(), [['Play', false], ['Play', false]], 'a stopped source cannot restore Stop');

  // A long replay must not block or get mistaken for a new live broadcast.
  hass.callWS = async () => ({pcm: Buffer.alloc(160000).toString('base64')});
  await savedButtons()[0].onclick();
  const supersededContext = card._audio.ctx;
  const supersededSource = sources.at(-1);
  stop.click();
  assert.equal(supersededContext.state, 'running', 'stale Stop cannot stop a new replay of the same recording');
  await savedButtons()[1].onclick();
  assert.equal(supersededContext.state, 'closed', 'switching recordings stops the previous replay');
  supersededSource.onended?.();
  assert.deepEqual(replayState(), [['Play', false], ['Stop', false]], 'a stale end cannot reset the current row');
  const liveStaleStop = savedButtons()[1];
  const replayContext = card._audio.ctx;
  const beforeLive = playbacks;
  const firstLive = {type:'state', state:'listening', caller:'Kitchen', call_id:'first-live', kind:'broadcast'};
  const frame = {type:'audio', pcm:Buffer.alloc(4).toString('base64')};
  onEvent(firstLive);
  await Promise.resolve();
  onEvent(frame);
  assert.equal(replayContext.state, 'closed', 'new live audio stops saved replay');
  assert.equal(playbacks, beforeLive + 1, 'new live audio does not share the replay queue');

  const liveContext = card._audio.ctx;
  liveStaleStop.click();
  assert.equal(liveContext.state, 'running', 'stale Stop cannot stop live audio');
  liveContext.state = 'interrupted';
  liveContext.onstatechange?.();
  assert.match(card.shadowRoot.textContent, /Enable announcement audio/);
  const beforeResume = playbacks;
  onEvent(frame);
  assert.equal(playbacks, beforeResume);
  liveContext.state = 'running';
  liveContext.onstatechange?.();
  assert.equal(playbacks, beforeResume + 1, 'resuming flushes queued live audio');

  onEvent({...idle, reason:'Announcement ended'});
  assert.ok(![...card.shadowRoot.querySelectorAll('button')].some(b => b.textContent === 'Enable announcement audio'),
    'the idle audio control cannot cut off a draining tail');
  const tailEnd = card._drainingAudio.end;
  onEvent({...firstLive, call_id:'second-live'});
  await Promise.resolve();
  assert.equal(liveContext.state, 'running', 'a consecutive broadcast does not cut off the previous tail');
  assert.equal(card._audio.ctx, liveContext);
  onEvent(frame);
  assert.equal(delivered, tailEnd, 'the next frame starts after the previous tail');
  assert.equal(playbacks, beforeResume + 2, 'the second broadcast is also heard');

  onEvent({...idle, announcements, reason:'Announcement ended'});
  let replayReject, replayStarted;
  const replayRequested = new Promise(resolve => { replayStarted = resolve; });
  hass.callWS = () => {
    replayStarted();
    return new Promise((_, reject) => { replayReject = reject; });
  };
  const replayPending = card.shadowRoot.querySelector('.saved button').onclick();
  await replayRequested;
  onEvent({...firstLive, call_id:'during-fetch'});
  const liveActions = [...card.shadowRoot.querySelectorAll('.buttons button')];
  assert.ok(liveActions.length >= 2 && liveActions.every(button => !button.disabled),
    'cancelling replay releases live controls without waiting for its response');
  replayReject(new Error('Stale replay error'));
  await replayPending;
  assert.doesNotMatch(card.shadowRoot.textContent, /Stale replay error/);
  onEvent({...idle, announcements, reason:'Announcement ended'});
  hass.callWS = async () => { throw new Error('Saved recording expired'); };
  await card.shadowRoot.querySelector('.saved button').onclick();
  assert.match(card.shadowRoot.textContent, /Saved recording expired/);
  onEvent({...firstLive, call_id:'after-error'});
  await Promise.resolve();
  assert.doesNotMatch(card.shadowRoot.textContent, /Saved recording expired/);
  onEvent({...idle, announcements});
  let finishHidden, hiddenStarted;
  const hiddenRequested = new Promise(resolve => { hiddenStarted = resolve; });
  hass.callWS = () => {
    hiddenStarted();
    return new Promise(resolve => { finishHidden = resolve; });
  };
  const hiddenReplay = card.shadowRoot.querySelector('.saved button').onclick();
  await hiddenRequested;
  hidden = true;
  card._onVisibility();
  hidden = false;
  card._onVisibility();
  assert.equal(card.shadowRoot.querySelector('.saved button').disabled, false, 'backgrounding releases replay controls');
  const playbacksAfterCancel = playbacks;
  finishHidden({pcm: frame.pcm});
  await hiddenReplay;
  assert.equal(playbacks, playbacksAfterCancel, 'a cancelled replay cannot start from its stale response');

  const savedButton = label => [...card.shadowRoot.querySelectorAll('.saved button')].find(b => (b.getAttribute('aria-label') || b.textContent) === label);
  const deletions = [];
  const withTranscript = [{...announcements[0], text:spoken}, announcements[1]];
  hass.callWS = async message => {
    if (message.type === 'kiosk_phone_intercom/announcement') return {pcm: frame.pcm};
    deletions.push({...message});
    throw new Error('Try again later');
  };
  onEvent({...idle, announcements:withTranscript});
  savedButton('Delete').click();
  assert.match(card.shadowRoot.textContent, /Delete this saved announcement\?/);
  assert.equal(card.shadowRoot.activeElement, savedButton('Cancel'));
  savedButton('Cancel').click();
  assert.equal(card.shadowRoot.activeElement, savedButton('Delete'));
  assert.equal(deletions.length, 0, 'cancel does not send a delete command');
  assert.equal(card.shadowRoot.querySelector('.saved-transcript').textContent, spoken);
  savedButton('Delete').click();
  // A transcript arriving during confirmation does not change the selection.
  onEvent({...idle, announcements:withTranscript});
  await savedButton('Delete permanently').onclick();
  assert.deepEqual(deletions, [{type:'kiosk_phone_intercom/delete_announcement', entry_id:'phone-entry', announcement_id:'saved-1'}]);
  assert.match(card.shadowRoot.textContent, /Could not delete the announcement: Try again later/);
  assert.equal(card.shadowRoot.querySelector('.saved-transcript').textContent, spoken);

  hass.callWS = async message => {
    if (message.type === 'kiosk_phone_intercom/announcement') return {pcm: frame.pcm};
    assert.equal(message.announcement_id, 'saved-1');
    onEvent({...idle, announcements:[announcements[1]]});
  };
  await savedButtons()[0].onclick();
  const deletedContext = card._audio.ctx;
  savedButton('Delete').click();
  await savedButton('Delete permanently').onclick();
  assert.equal(deletedContext.state, 'closed', 'deleting the playing recording stops its audio');
  assert.equal(card.shadowRoot.querySelector('.saved-transcript'), null);
  assert.equal(card.shadowRoot.querySelectorAll('.saved .kiosk').length, 1);
  assert.match(card.shadowRoot.querySelector('.saved').textContent, /Office/);
  assert.deepEqual(replayState(), [['Play', false]], 'another recording can still be played');

  onEvent({...idle, announcements});
  let finishDeletion;
  hass.callWS = async message => {
    if (message.type === 'kiosk_phone_intercom/announcement') return {pcm: frame.pcm};
    assert.equal(message.announcement_id, 'saved-1');
    await new Promise(resolve => { finishDeletion = resolve; });
    onEvent({...idle, announcements:[announcements[1]]});
  };
  await savedButtons()[0].onclick();
  savedButton('Delete').click();
  const pendingFirst = savedButton('Delete permanently').onclick();
  assert.deepEqual(replayState(), [['Stop', true], ['Play', false]]);
  sources.at(-1).onended();
  assert.deepEqual(replayState(), [['Play', true], ['Play', false]], 'audio ending does not re-enable a pending deletion');
  await savedButtons()[1].onclick();
  const retainedContext = card._audio.ctx;
  finishDeletion();
  await pendingFirst;
  assert.equal(retainedContext.state, 'running', 'deleting a different recording leaves playback running');
  assert.deepEqual(replayState(), [['Stop', false]]);
  await savedButtons()[0].onclick();

  let rejectDeletion;
  hass.callWS = () => new Promise((_, reject) => { rejectDeletion = reject; });
  savedButton('Delete').click();
  const pendingDelete = savedButton('Delete permanently').onclick();
  onEvent({type:'state', state:'in_call', caller:'Kitchen', call_id:'during-delete'});
  const talkButton = card.shadowRoot.querySelector('button.ptt');
  rejectDeletion(new Error('Late deletion error'));
  await pendingDelete;
  assert.equal(card.shadowRoot.querySelector('button.ptt'), talkButton);
  onEvent({...idle, announcements:[announcements[1]]});
  assert.doesNotMatch(card.shadowRoot.textContent, /Late deletion error/);

  // Reload reclaim + hidden-tab capture suspension: hiding stops the
  // microphone and talk without hanging up; returning reacquires the
  // mic, PTT does not stick, hands-free resumes.
  hass.callWS = normalCallWS;
  let hiddenMicAsks = 0, hiddenTracksStopped = 0;
  w.navigator.mediaDevices.getUserMedia = async () => {
    hiddenMicAsks++;
    const track = {stop() { if (!this.stopped) { this.stopped = true; hiddenTracksStopped++; } }};
    return {getTracks: () => [track]};
  };
  onEvent({...idle, announcements:[]});
  card._seenSnapshot = false;  // Simulate the refreshed card's first snapshot.
  card._mode = 'ptt';
  onEvent({type:'state', state:'in_call', caller:'Kitchen', call_id:'reclaim1', owner:true});
  await tick(); await tick();
  assert.equal(hiddenMicAsks, 1, 'reclaimed call reacquires the microphone');
  assert.ok(card._audio, 'reclaimed call has audio again');
  assert.equal(card._talking, false, 'PTT starts muted after reclaim');
  const reclaimAudio = () => messages.filter(m => m.type === 'kiosk_phone_intercom/audio' && m.call_id === 'reclaim1').length;
  const reclaimHangups = () => messages.filter(m => m.action === 'hangup' && m.call_id === 'reclaim1').length;
  let reclaimPtt = card.shadowRoot.querySelector('button.ptt');
  reclaimPtt.dispatchEvent(new w.MouseEvent('pointerdown', {button:0,bubbles:true,cancelable:true}));
  await tick();
  captured.onaudioprocess(audioEvent);
  await tick();
  assert.equal(reclaimAudio(), 1, 'held PTT sends after reclaim');
  hidden = true;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick();
  assert.equal(hiddenTracksStopped, 1, 'hiding stops the microphone track');
  assert.equal(card._talking, false, 'hiding stops talking');
  assert.equal(reclaimHangups(), 0, 'hiding does not hang up');
  assert.equal(messages.findLast(m => m.type === 'kiosk_phone_intercom/talk' && m.call_id === 'reclaim1').on, false,
    'hiding sends talk-off');
  assert.equal(captured.onaudioprocess, null, 'hiding disconnects the capture processor');
  captured.onaudioprocess?.(audioEvent);
  await tick();
  assert.equal(reclaimAudio(), 1, 'no audio leaves while hidden');
  hidden = false;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick(); await tick();
  assert.equal(hiddenMicAsks, 2, 'returning reacquires the microphone');
  assert.equal(card._talking, false, 'PTT released while hidden does not stick');
  captured.onaudioprocess(audioEvent);
  await tick();
  assert.equal(reclaimAudio(), 1, 'no audio until PTT is held again');
  reclaimPtt = card.shadowRoot.querySelector('button.ptt');
  reclaimPtt.dispatchEvent(new w.MouseEvent('pointerdown', {button:0,bubbles:true,cancelable:true}));
  await tick();
  captured.onaudioprocess(audioEvent);
  await tick();
  assert.equal(reclaimAudio(), 2, 'holding PTT again sends');
  reclaimPtt.dispatchEvent(new w.MouseEvent('pointerup', {button:0,bubbles:true,cancelable:true}));
  [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Switch to hands-free').click();
  await tick();
  assert.equal(card._talking, true, 'hands-free talks');
  hidden = true;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick();
  assert.equal(card._talking, false, 'hiding pauses hands-free');
  assert.equal(hiddenTracksStopped, 2, 'hiding stops the track again');
  assert.equal(reclaimHangups(), 0, 'hiding still does not hang up');
  hidden = false;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick(); await tick();
  assert.equal(hiddenMicAsks, 3, 'returning reacquires again');
  assert.equal(card._talking, true, 'hands-free resumes on return');
  captured.onaudioprocess(audioEvent);
  await tick();
  assert.equal(reclaimAudio(), 3, 'hands-free audio flows after return');
  [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Hang up').click();
  await tick(); await tick();
  assert.equal(reclaimHangups(), 1, 'explicit hangup still works');
  onEvent({type:'state', state:'in_call', caller:'Kitchen', call_id:'reclaim1', owner:true});
  await tick(); await tick();
  assert.equal(hiddenMicAsks, 3, 'no microphone reacquire after explicit hangup');
  card._mode = 'ptt';
  onEvent({...idle, announcements:[]});

  // A microphone grant deferred until after the page hides must be
  // released, not installed live; returning reacquires fresh.
  let grantResolve, grantAsks = 0, lateTrackStopped = false;
  w.navigator.mediaDevices.getUserMedia = () => {
    grantAsks++;
    if (grantAsks > 1) return normalMicrophone();
    return new Promise(resolve => { grantResolve = resolve; });
  };
  card._seenSnapshot = false;
  onEvent({type:'state', state:'in_call', caller:'Kitchen', call_id:'late-grant', owner:true});
  await tick();
  hidden = true;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  grantResolve({getTracks: () => [{stop() { lateTrackStopped = true; }}]});
  await tick(); await tick();
  assert.equal(lateTrackStopped, true, 'late microphone grant is released while hidden');
  assert.equal(card._audio?.micStopped, true, 'no live capture graph is installed while hidden');
  assert.equal(card._audio?.ctx?.state, 'running', 'playback stays independent of the canceled capture');
  assert.equal(messages.filter(m => m.action === 'hangup' && m.call_id === 'late-grant').length, 0,
    'hiding during a pending grant does not hang up');
  hidden = false;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick(); await tick();
  assert.equal(grantAsks, 2, 'returning reacquires the microphone fresh');
  assert.ok(card._audio && !card._audio.micStopped, 'microphone is live again after return');
  [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Hang up').click();
  await tick(); await tick();
  onEvent({...idle, announcements:[]});

  // Returning before the invalidated grant settles must not be
  // treated as a denial: the late track is stopped, playback stays,
  // and one fresh capture attempt starts once the request clears.
  let earlyGrantResolve, earlyGrantAsks = 0, earlyLateTrackStopped = false;
  w.navigator.mediaDevices.getUserMedia = () => {
    earlyGrantAsks++;
    if (earlyGrantAsks > 1) return normalMicrophone();
    return new Promise(resolve => { earlyGrantResolve = resolve; });
  };
  card._seenSnapshot = false;
  onEvent({type:'state', state:'in_call', caller:'Kitchen', call_id:'late-grant-early-return', owner:true});
  await tick();
  hidden = true;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  hidden = false;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick();
  assert.equal(earlyGrantAsks, 1, 'no second request while the canceled grant is pending');
  const heldDuringRecovery = card.shadowRoot.querySelector('button.ptt');
  heldDuringRecovery.dispatchEvent(new w.MouseEvent('pointerdown', {button:0,bubbles:true,cancelable:true}));
  await tick();
  earlyGrantResolve({getTracks: () => [{stop() { earlyLateTrackStopped = true; }}]});
  await tick(); await tick(); await tick();
  assert.equal(earlyLateTrackStopped, true, 'late grant after early return is still released');
  assert.equal(earlyGrantAsks, 2, 'one fresh capture attempt starts after the canceled request clears');
  assert.ok(card._audio && !card._audio.micStopped, 'microphone is live after early-return recovery');
  assert.equal(card._audio.ctx.state, 'running', 'playback context runs after early-return recovery');
  assert.equal(card._audioResumeFailedFor, '', 'invalidation is not recorded as a microphone failure');
  assert.equal(card.shadowRoot.querySelector('button.ptt'), heldDuringRecovery, 'recovery keeps the held control mounted');
  captured.onaudioprocess(audioEvent);
  await tick();
  assert.ok(messages.some(m => m.type === 'kiosk_phone_intercom/audio' && m.call_id === 'late-grant-early-return'),
    'the same hold transmits as soon as the fresh capture is ready');
  heldDuringRecovery.dispatchEvent(new w.MouseEvent('pointerup', {button:0,bubbles:true,cancelable:true}));
  await tick();
  assert.equal(messages.findLast(m => m.type === 'kiosk_phone_intercom/talk' && m.call_id === 'late-grant-early-return').on, false);
  assert.doesNotMatch(card.shadowRoot.querySelector('.error').textContent, /Could not resume microphone/);
  const heardEarlyReturn = playbacks;
  onEvent({type:'audio', pcm:Buffer.from([0, 0, 0, 0]).toString('base64')});
  await tick();
  assert.equal(playbacks, heardEarlyReturn + 1, 'incoming audio plays after early-return recovery');
  [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Hang up').click();
  await tick(); await tick();
  onEvent({...idle, announcements:[]});

  // Microphone denial after a reclaim still allows listening; the
  // error is surfaced and push-to-talk retries the microphone.
  let denialAsks = 0;
  w.navigator.mediaDevices.getUserMedia = async () => {
    denialAsks++;
    if (denialAsks === 1) throw new Error('Permission denied');
    return normalMicrophone();
  };
  card._seenSnapshot = false;
  onEvent({type:'state', state:'in_call', caller:'Kitchen', call_id:'listen-only', owner:true});
  await tick(); await tick();
  assert.equal(card._audio?.ctx?.state, 'running', 'playback context runs despite microphone denial');
  assert.equal(card._audio.micStopped, true, 'microphone is marked unavailable');
  assert.match(card.shadowRoot.querySelector('.error').textContent, /Could not resume microphone: Permission denied/);
  const heardBeforeDenial = playbacks;
  onEvent({type:'audio', pcm:Buffer.from([0, 0, 0, 0]).toString('base64')});
  await tick();
  assert.equal(playbacks, heardBeforeDenial + 1, 'incoming audio plays with the microphone denied');
  const listenContext = card._audio.ctx;
  listenContext.state = 'interrupted';
  listenContext.onstatechange();
  const unlock = [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Enable call audio');
  assert.ok(unlock, 'a running-to-interrupted call exposes a playback-only unlock');
  const callFrame = Buffer.from([0, 0, 0, 0]).toString('base64');
  onEvent({type:'audio', pcm:callFrame});
  unlock.click();
  await tick();
  assert.equal(denialAsks, 1, 'playback unlock does not ask for capture');
  assert.equal(playbacks, heardBeforeDenial + 2, 'playback unlock drains buffered audio');
  listenContext.state = 'suspended';
  listenContext.onstatechange();
  onEvent({type:'audio', pcm:callFrame});
  const listenPtt = card.shadowRoot.querySelector('button.ptt');
  listenPtt.dispatchEvent(new w.MouseEvent('pointerdown', {button:0,bubbles:true,cancelable:true}));
  await tick(); await tick();
  assert.equal(denialAsks, 2, 'push-to-talk retries the microphone');
  assert.equal(card._audio.ctx, listenContext, 'microphone retry reuses the receive context');
  assert.equal(playbacks, heardBeforeDenial + 3, 'microphone retry plays queued incoming audio');
  assert.equal(card._audio.micStopped, false, 'retry installs the microphone');
  assert.equal(card.shadowRoot.querySelector('button.ptt'), listenPtt,
    'mic retry success must not replace the held push-to-talk button');
  assert.equal(card._talking, true, 'still talking while the button is held');
  const audioBeforeRelease = messages.filter(m => m.type === 'kiosk_phone_intercom/audio' && m.call_id === 'listen-only').length;
  captured.onaudioprocess(audioEvent);
  await tick();
  assert.equal(messages.filter(m => m.type === 'kiosk_phone_intercom/audio' && m.call_id === 'listen-only').length,
    audioBeforeRelease + 1, 'held PTT sends after mic retry');
  // Release outside the button: pointer capture retargets the
  // release to the held element, which must still be mounted.
  listenPtt.dispatchEvent(new w.MouseEvent('pointerup', {button:0,bubbles:true,cancelable:true}));
  await tick();
  assert.equal(card._talking, false, 'outside release stops talking');
  assert.equal(messages.findLast(m => m.type === 'kiosk_phone_intercom/talk' && m.call_id === 'listen-only').on, false,
    'outside release sends talk-off');
  captured.onaudioprocess?.(audioEvent);
  await tick();
  assert.equal(messages.filter(m => m.type === 'kiosk_phone_intercom/audio' && m.call_id === 'listen-only').length,
    audioBeforeRelease + 1, 'no PCM after outside release');
  [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Hang up').click();
  await tick(); await tick();
  onEvent({...idle, announcements:[]});

  // Answering with the microphone denied answers listen-only.
  w.navigator.mediaDevices.getUserMedia = async () => { throw new Error('Permission denied'); };
  onEvent({type:'state', state:'ringing', caller:'Kitchen', call_id:'answer-denied'});
  await card._answer();
  assert.equal(messages.at(-1).action, 'answer', 'denied microphone still answers');
  assert.match(card.shadowRoot.querySelector('.error').textContent, /Microphone unavailable, you can still listen/);
  onEvent({type:'state', state:'in_call', caller:'Kitchen', call_id:'answer-denied', owner:true});
  const heardAnswerDenied = playbacks;
  onEvent({type:'audio', pcm:Buffer.from([0, 0, 0, 0]).toString('base64')});
  await tick();
  assert.equal(playbacks, heardAnswerDenied + 1, 'listen-only answer hears the kiosk');
  [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Hang up').click();
  await tick(); await tick();
  onEvent({...idle, announcements:[]});

  // Web Audio without a microphone API is listen-only on answer and
  // on reclaim, not a hard failure (secure context still required).
  w.navigator.mediaDevices.getUserMedia = undefined;
  onEvent({type:'state', state:'ringing', caller:'Kitchen', call_id:'answer-no-mic-api'});
  await card._answer();
  assert.equal(messages.at(-1).action, 'answer', 'missing microphone API still answers listen-only');
  assert.match(card.shadowRoot.querySelector('.error').textContent, /Microphone unavailable, you can still listen/);
  assert.equal(card._audio?.ctx?.state, 'running', 'playback context runs without a microphone API');
  onEvent({type:'state', state:'in_call', caller:'Kitchen', call_id:'answer-no-mic-api', owner:true});
  const heardNoMicApi = playbacks;
  onEvent({type:'audio', pcm:Buffer.from([0, 0, 0, 0]).toString('base64')});
  await tick();
  assert.equal(playbacks, heardNoMicApi + 1, 'listen-only answer without microphone API hears the kiosk');
  [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Hang up').click();
  await tick(); await tick();
  onEvent({...idle, announcements:[]});
  card._seenSnapshot = false;
  onEvent({type:'state', state:'in_call', caller:'Kitchen', call_id:'reclaim-no-mic-api', owner:true});
  await tick(); await tick();
  assert.equal(card._audio?.ctx?.state, 'running', 'reclaim without microphone API keeps playback');
  assert.equal(card._audio.micStopped, true, 'reclaim without microphone API is listen-only');
  assert.match(card.shadowRoot.querySelector('.error').textContent, /Could not resume microphone: This browser does not support microphone capture/);
  const heardReclaimNoMicApi = playbacks;
  onEvent({type:'audio', pcm:Buffer.from([0, 0, 0, 0]).toString('base64')});
  await tick();
  assert.equal(playbacks, heardReclaimNoMicApi + 1, 'reclaimed listen-only call hears the kiosk');
  [...card.shadowRoot.querySelectorAll('button')].find(b => b.textContent === 'Hang up').click();
  await tick(); await tick();
  onEvent({...idle, announcements:[]});
  w.navigator.mediaDevices.getUserMedia = normalMicrophone;

  Object.defineProperty(w, 'isSecureContext', {value:false, configurable:true});
  onEvent({...firstLive, call_id:'insecure'});
  assert.doesNotMatch(card.shadowRoot.textContent, /Enable announcement audio/);
  assert.match(card.shadowRoot.textContent, /requires a secure HTTPS connection/);
  hass.callWS = previousCall;
  dom.window.close();
  console.log('Card simulation passed: roster, outgoing call, PTT hold/release/cancel/keyboard, hands-free, announcements and cleanup');
})().catch(e=>{console.error(e);process.exitCode=1;});
