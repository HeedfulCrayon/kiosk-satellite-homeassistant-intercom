const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createHash, webcrypto} = require('node:crypto');
const { JSDOM } = require('jsdom');

(async () => {
  const dom = new JSDOM('<!doctype html><body></body>', {url:'https://ha.example/',runScripts:'outside-only',pretendToBeVisual:true});
  const w = dom.window;
  Object.defineProperty(w, 'isSecureContext', {value:true, configurable:true});
  Object.defineProperty(w.crypto, 'subtle', {value:webcrypto.subtle});
  const calls = [], decoders = [], drawn = [];
  const sockets = [];
  class MediaSocket extends w.EventTarget {
    static OPEN = 1;
    constructor(url, protocols) {
      super(); this.url = String(url); this.protocols = [...protocols]; this.readyState = 1;
      this.bufferedAmount = 0; this.sent = []; sockets.push(this);
    }
    deliver(data) { this.dispatchEvent(new w.MessageEvent('message', {data})); }
    send(data) { this.sent.push(data); }
    close() { this.readyState = 3; this.dispatchEvent(new w.Event('close')); }
  }
  w.WebSocket = MediaSocket;
  let event;
  w.EncodedVideoChunk = class { constructor(data) { Object.assign(this, data); } };
  w.VideoDecoder = class {
    constructor(callbacks) { this.callbacks = callbacks; this.state = 'unconfigured'; this.decodeQueueSize = 0; this.chunks = []; decoders.push(this); }
    configure(config) { this.config = config; this.state = 'configured'; }
    decode(chunk) { this.chunks.push(chunk); }
    close() { this.state = 'closed'; }
  };
  w.HTMLCanvasElement.prototype.getContext = function() {
    return {drawImage:frame => { if (this.classList.contains('intercom-remote')) drawn.push(frame); }};
  };
  w.HTMLMediaElement.prototype.play = async () => {};
  Object.defineProperty(w.HTMLVideoElement.prototype, 'videoWidth', {get:()=>640});
  Object.defineProperty(w.HTMLVideoElement.prototype, 'videoHeight', {get:()=>480});
  const encoders = [];
  w.VideoFrame = class { constructor(_, {timestamp}) { this.timestamp = timestamp; } close() {} };
  w.VideoEncoder = class {
    static async isConfigSupported() { return {supported:true}; }
    constructor(callbacks) { this.callbacks = callbacks; this.state = 'unconfigured'; this.encodeQueueSize = 0; this.keys = []; encoders.push(this); }
    configure(config) { this.state = 'configured'; this.config = config; }
    encode(frame, {keyFrame}) {
      this.keys.push(keyFrame);
      const data = Uint8Array.from([0,0,1,keyFrame ? 0x65 : 0x41,0xf1]);
      this.callbacks.output({type:keyFrame ? 'key' : 'delta', timestamp:frame.timestamp,
        byteLength:data.length, copyTo:out => out.set(data)});
    }
    close() { this.state = 'closed'; }
  };
  const streams = [];
  const camera = async () => {
    const track = Object.assign(new w.EventTarget(), {stop(){this.stopped = true;}});
    streams.push(track);
    return {getTracks:()=>[track]};
  };
  Object.defineProperty(w.navigator, 'mediaDevices', {value:{getUserMedia:camera}});
  w.eval(fs.readFileSync('custom_components/kiosk_phone_intercom/frontend/card.js', 'latin1'));
  const connection = Object.assign(new w.EventTarget(), {connected:true,
    subscribeMessage: async callback => { event = callback; return () => {}; }});
  const card = w.document.createElement('kiosk-phone-intercom-card');
  w.document.body.appendChild(card);
  card.hass = {connection, callWS: async msg => { calls.push(msg); }};
  const send = (state, attrs = {}) => event({type:'state',state,call_id:'vid1',caller:'Kitchen',...attrs});
  const video = {...{available:true, connected:true, remote_camera:true, local_camera:false}, stream:17};
  const buttons = () => [...card.shadowRoot.querySelectorAll('button')];
  const click = label => {
    const button = buttons().find(b => (b.getAttribute('aria-label') || b.textContent) === label);
    assert(button && !button.disabled, `expected enabled ${label}`);
    button.click();
  };
  const packet = (key = true, n = 1) => {
    const h264 = key ? [0,0,0,1,0x67,0x42,0xc0,0x1f,0,0,1,0x68,1,0,0,1,0x65,1] : [0,0,1,0x41,1];
    const frame = Buffer.alloc(9); frame[0] = Number(key); frame.writeUInt16BE(320, 1); frame.writeUInt16BE(240, 3);
    const seq = Buffer.alloc(4); seq.writeUInt32BE(n);
    return w.Uint8Array.from(Buffer.concat([seq,frame,Buffer.from(h264)])).buffer;
  };
  const tick = () => new Promise(resolve=>setImmediate(resolve));
  const until = async (condition) => {
    const deadline = Date.now() + 3000;
    while (!condition() && Date.now() < deadline) await tick();
    assert(condition(),'expected asynchronous media socket setup');
  };

  const kiosks = [{id:'a',name:'Kitchen',status:'ready',video:true}, {id:'b',name:'Bedroom',status:'ready'},
    {id:'c',name:'Garage',status:'dnd',video:true}];
  event({type:'state',state:'idle',kiosks});
  const roster = [...card.shadowRoot.querySelectorAll('.kiosk')];
  assert.deepEqual(roster.map(row => [...row.querySelectorAll('button')].map(button => {
    const label = button.getAttribute('aria-label');
    const icon = button.querySelector('ha-icon');
    assert.equal(button.textContent, '', 'roster actions display only icons');
    assert.equal(button.title, label, 'the tooltip matches the accessible name');
    assert.equal(icon?.getAttribute('aria-hidden'), 'true');
    return [label, icon.getAttribute('icon'), button.disabled];
  })), [
    [['Call', 'mdi:phone', false], ['Video call', 'mdi:video', false]],
    [['Call', 'mdi:phone', false]],
    [['Call', 'mdi:phone', true]],
  ]);
  const dial = [];
  card._prepareAudio = async () => {};
  const original = card._hass.callWS;
  card._hass.callWS = async msg => { dial.push(msg); return original(msg); };
  roster[1].querySelector('button').click();
  await tick();
  click('Video call');
  await tick();
  assert.deepEqual(dial.map(msg => [msg.type, msg.kiosk_id, msg.video]), [
    ['kiosk_phone_intercom/call', 'b', undefined],
    ['kiosk_phone_intercom/call', 'a', true],
  ]);
  event({type:'state',state:'idle',kiosks});
  const before = calls.length;

  send('ringing', {video});
  assert.match(card.shadowRoot.textContent,/Incoming video call/);
  event({type:'video',call_id:'vid1',stream:17,n:1,frame:'unused'});
  assert.equal(decoders.length, 0, 'never show a picture before a card owns the call');
  assert.equal(calls.length, before);
  send('connecting', {video, owner:true});
  await until(()=>sockets.length === 1);
  assert.equal(sockets.length,1);
  const inbound = sockets.at(-1);
  assert.equal(inbound.url,'wss://ha.example/api/kiosk_phone_intercom/video');
  assert.equal(inbound.protocols[0],'kiosk-intercom-video');
  const ticket = inbound.protocols[1];
  assert.match(ticket,/^[0-9a-f]{64}$/);
  assert.equal(calls.find(msg=>msg.action === 'open').ticket_digest,createHash('sha256').update(Buffer.from(ticket,'hex')).digest('hex'));
  assert(!JSON.stringify(calls).includes(ticket),'the WebSocket log must not receive the ticket secret');
  assert.equal(inbound.binaryType,'arraybuffer');
  inbound.deliver(packet());
  assert.equal(decoders.length,0,'ignore media before the server validates the ticket and call');
  inbound.deliver('{"type":"ready"}');
  inbound.deliver(packet(false));
  assert.equal(decoders.length, 0, 'do not feed delta frames before a key');
  inbound.deliver(packet(true,2));
  assert.equal(decoders.length, 1);
  assert.equal(decoders[0].config.codec, 'avc1.42c01f');
  assert.deepEqual(calls.filter(m => m.action === 'ack').map(m => m.n),[1,2]);
  const image = {displayWidth:320, displayHeight:240, close(){this.closed = true;}};
  decoders[0].callbacks.output(image);
  assert.equal(drawn[0], image);
  assert.equal(image.closed, true);
  assert.equal(card.shadowRoot.querySelector('canvas.intercom-remote').hidden,false);

  send('in_call', {video,owner:true});
  const ptt = card.shadowRoot.querySelector('button.ptt');
  send('in_call', {video:{...video,remote_camera:false}, owner:true});
  assert.equal(card.shadowRoot.querySelector('button.ptt'),ptt, 'video state must not replace push-to-talk');
  assert.equal(card.shadowRoot.querySelector('canvas.intercom-remote').hidden,true);
  assert.equal(decoders[0].state,'closed');
  decoders[0].callbacks.output(image);
  assert.equal(drawn.length,1, 'late decoder output must not repaint the screen');
  send('in_call', {video:{...video,connected:false}, owner:true});
  assert.match(card.shadowRoot.textContent,/Video connection lost/);
  assert.equal(card.shadowRoot.querySelector('button.ptt'),ptt);
  assert.equal(inbound.readyState,3);
  inbound.deliver(packet(true,3));
  assert.equal(decoders.length,1,'ignore late frames from the previous media socket');
  event({type:'state',state:'idle',kiosks});
  assert.equal(card.shadowRoot.querySelector('.intercom-video').hidden,true);

  assert.equal(streams.length,0, 'incoming calls do not start the phone camera');
  send('in_call',{video,owner:true});
  await until(()=>sockets.length === 2);
  sockets.at(-1).deliver('{"type":"ready"}');
  let resolveCamera;
  w.navigator.mediaDevices.getUserMedia = () => new Promise(resolve => { resolveCamera = resolve; });
  click('Turn camera on');
  click('Turn camera off');
  resolveCamera(await camera()); await tick();
  assert.equal(streams[0].stopped,true,'turning off while permission is pending releases the late track');
  assert.equal(sockets.at(-1).sent.length,0);

  w.navigator.mediaDevices.getUserMedia = async () => { throw new Error('permission denied'); };
  click('Turn camera on'); await tick();
  assert.match(card.shadowRoot.textContent,/Could not start camera.*still talk/);
  assert(buttons().some(b=>b.textContent === 'Hang up'));

  w.navigator.mediaDevices.getUserMedia = camera;
  event({type:'state',state:'idle',kiosks});
  click('Video call'); await tick();
  const socketsBeforeRinging = sockets.length;
  send('calling',{video:{...video,remote_camera:false},owner:true}); await tick();
  assert.equal(sockets.length,socketsBeforeRinging,'outbound camera cannot connect before a signed answer');
  assert.equal(streams.length,1,'no camera request while the kiosk is ringing');
  send('connecting',{direction:'outgoing',video:{...video,remote_camera:false},owner:true});
  assert.equal(sockets.length,socketsBeforeRinging);
  send('in_call',{video:{...video,remote_camera:false},owner:true});
  await until(()=>sockets.length === socketsBeforeRinging+1);
  const outgoing = sockets.at(-1);
  assert.equal(sockets.length,socketsBeforeRinging+1);
  outgoing.deliver('{"type":"ready"}'); await tick();
  assert.equal(outgoing.sent[0],JSON.stringify({type:'camera',on:true}));
  assert.equal(card.shadowRoot.querySelector('video.intercom-self').hidden, false);
  const encoder = encoders.at(-1);
  assert.equal(encoder.config.avc.format,'annexb');
  assert(!calls.some(msg=>msg.action === 'frame' || 'frame' in msg), 'no pixels on the Home Assistant JSON channel');
  const bytes = Buffer.from(outgoing.sent[1]);
  assert.equal(bytes[0],1,'first outgoing frame must be a key');
  assert.equal(bytes.readUInt16BE(1),640);
  assert.equal(bytes.readUInt16BE(3),480);
  outgoing.deliver('{"type":"key"}');
  await new Promise(resolve=>setTimeout(resolve,100));
  assert.deepEqual(encoder.keys.slice(0,2),[true,true]);
  click('Turn camera off'); await tick();
  assert.equal(outgoing.sent.at(-1),JSON.stringify({type:'camera',on:false}));
  assert.equal(streams[1].stopped,true);
  assert.equal(encoder.state,'closed');
  assert.equal(card.shadowRoot.querySelector('video.intercom-self').hidden, true);
  click('Turn camera on'); await tick();
  connection.dispatchEvent(new w.Event('disconnected'));
  assert.equal(streams[2].stopped,true,'transport loss closes the hardware camera');
  // Same-page HA reconnect: the handoff snapshot reuses the call ID and
  // must reopen video with a fresh ticket, exactly once.
  const socketsBeforeReconnect = sockets.length;
  send('in_call',{video,owner:true});
  send('in_call',{video,owner:true});
  await until(()=>sockets.length === socketsBeforeReconnect+1);
  await tick();
  assert.equal(sockets.length,socketsBeforeReconnect+1,'reconnect opens exactly one media socket');
  const reconnected = sockets.at(-1);
  assert.notEqual(reconnected.protocols[1], outgoing.protocols[1], 'reconnect uses a fresh one-use ticket');
  reconnected.deliver('{"type":"ready"}'); await tick(); await tick();
  assert.equal(streams.length,4,'camera intent survives transport loss and restarts');
  // Explicit hangup still suppresses video for that call ID.
  click('Hang up'); await tick(); await tick();
  const socketsAfterHangup = sockets.length;
  send('in_call',{video,owner:true}); await tick(); await tick();
  assert.equal(sockets.length,socketsAfterHangup,'explicit hangup suppresses video reopening');
  event({type:'state',state:'idle',kiosks});

  let lateTicket;
  card._hass.callWS = msg => msg.action === 'open' && msg.call_id === 'replaced'
    ? new Promise(resolve => { lateTicket = resolve; }) : original(msg);
  send('in_call',{call_id:'replaced', video, owner:true}); await until(()=>!!lateTicket);
  const previousSockets = sockets.length;
  send('in_call',{call_id:'current', video:{...video,stream:18}, owner:true});
  await until(()=>sockets.length === previousSockets+1);
  lateTicket(); await tick();
  assert.equal(sockets.length,previousSockets+1,'a late media ticket cannot connect for a replaced call');
  const current = sockets.at(-1);
  current.deliver('{"type":"ready"}');
  click('Turn camera on'); await tick();
  current.close();
  assert.equal(streams[4].stopped,true,'raw media loss stops capture without ending the call');
  assert(buttons().some(button => button.textContent === 'Hang up'));
  assert.match(card.shadowRoot.textContent,/Reconnecting video/,'browser drop shows reconnecting, not terminal failure');
  // Bounded reopen with a fresh ticket rejoins the same call.
  await until(()=>sockets.length === previousSockets+2);
  const rejoined = sockets.at(-1);
  assert.notEqual(rejoined.protocols[1], current.protocols[1], 'rejoin uses a fresh one-use ticket');
  rejoined.deliver('{"type":"ready"}'); await tick();
  assert.doesNotMatch(card.shadowRoot.textContent,/Reconnecting video|Video connection lost/);
  // Sequence restart after rejoin resets the decoder instead of dropping frames.
  rejoined.deliver(packet(true,1)); await tick();
  assert(decoders.length >= 2, 'sequence reset creates a fresh decoder');
  // Camera intent survives a rejected first reopen.
  const streamsAfterRejoin = streams.length;
  assert(streamsAfterRejoin > 4, 'camera auto-restarts after rejoin');
  const now = w.performance.now.bind(w.performance);
  w.performance.now = () => now() + 10000;
  rejoined.close();
  assert.equal(card._video.session.attempts, 1, 'a stable socket refills retries before its next drop');
  w.performance.now = now;
  await until(()=>sockets.length === previousSockets+3);
  sockets.at(-1).close();  // Rejected reopen: intent must not be lost.
  await until(()=>sockets.length === previousSockets+4);
  sockets.at(-1).deliver('{"type":"ready"}'); await tick(); await tick();
  assert(streams.length > streamsAfterRejoin, 'camera restarts after rejected reopen');
  // Explicit camera-off stays off across a new kiosk stream ID.
  click('Turn camera off'); await tick();
  const streamsOff = streams.length;
  send('in_call',{call_id:'current', video:{...video,stream:19}, owner:true});
  await until(()=>sockets.length === previousSockets+5);
  sockets.at(-1).deliver('{"type":"ready"}'); await tick(); await tick();
  assert.equal(streams.length, streamsOff, 'explicit camera-off stays off on new stream');
  // Camera-on intent carries across a new kiosk stream ID.
  click('Turn camera on'); await tick();
  const streamsOn = streams.length;
  send('in_call',{call_id:'current', video:{...video,stream:20}, owner:true});
  await until(()=>sockets.length === previousSockets+6);
  sockets.at(-1).deliver('{"type":"ready"}'); await tick(); await tick();
  assert(streams.length > streamsOn, 'camera intent carries to new stream ID');
  // Hiding the tab stops camera capture without hanging up; returning
  // resumes it. Explicit camera-off stays off across hide/show.
  let hidden = false;
  Object.defineProperty(w.document, 'hidden', {configurable:true, get:() => hidden});
  const hideSocket = sockets.at(-1);
  const streamsBeforeHide = streams.length;
  hidden = true;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick();
  assert.equal(streams.at(-1).stopped,true,'hiding stops the camera track');
  assert.equal(hideSocket.sent.at(-1),JSON.stringify({type:'camera',on:false}),'hiding notifies camera-off');
  assert(!calls.some(msg => msg.action === 'hangup' && msg.call_id === 'current'),'hiding does not hang up');
  hidden = false;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick(); await tick();
  assert(streams.length > streamsBeforeHide,'returning resumes the camera');
  assert.equal(hideSocket.sent.filter(data => data === JSON.stringify({type:'camera',on:true})).length >= 1,true,
    'returning notifies camera-on');
  click('Turn camera off'); await tick();
  const streamsExplicitOff = streams.length;
  hidden = true;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  hidden = false;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick(); await tick();
  assert.equal(streams.length,streamsExplicitOff,'explicit camera-off stays off across hide/show');
  // A camera grant deferred until after hiding is released, and
  // returning resumes capture from the preserved intent.
  let resolveLateCamera;
  w.navigator.mediaDevices.getUserMedia = () => new Promise(resolve => { resolveLateCamera = resolve; });
  click('Turn camera on');
  hidden = true;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  const lateStream = await camera();
  resolveLateCamera(lateStream); await tick(); await tick();
  assert.equal(lateStream.getTracks()[0].stopped,true,'late camera grant is released while hidden');
  assert.equal(card._video.session.capture, null, 'no live camera capture while hidden');
  w.navigator.mediaDevices.getUserMedia = camera;
  const streamsBeforeReturn = streams.length;
  hidden = false;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick(); await tick();
  assert(streams.length > streamsBeforeReturn,'returning resumes camera after late grant');
  click('Turn camera off'); await tick();
  event({type:'state',state:'idle',kiosks});

  // Overlapping media opens: a timeout retry supersedes the pending
  // attempt; its late rejection/resolution must not close or
  // overwrite the working socket, and a visibility return while a
  // retry awaits its ticket must not start a second open.
  const opens = [];
  card._hass.callWS = msg => {
    if (msg.action === 'open' && msg.call_id === 'attempts') {
      return new Promise((resolve, reject) => opens.push({resolve, reject}));
    }
    return original(msg);
  };
  const socketsBeforeAttempts = sockets.length;
  send('in_call',{call_id:'attempts', video:{...video,stream:21}, owner:true});
  await until(()=>opens.length === 1);
  const attemptSession = card._video.session;
  attemptSession.reconnecting = true;
  hidden = true;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  hidden = false;
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await tick(); await tick();
  assert.equal(opens.length, 1, 'visibility return coalesces with the in-flight open');
  card._video.mediaFailed(attemptSession);  // Open timeout: retry supersedes attempt 1.
  await until(()=>opens.length === 2);
  opens[1].resolve();
  await until(()=>sockets.length === socketsBeforeAttempts+1);
  const working = sockets.at(-1);
  working.deliver('{"type":"ready"}'); await tick();
  opens[0].reject(new Error('late ticket failure')); await tick(); await tick();
  assert.equal(working.readyState, 1, 'late rejection does not close the working socket');
  assert.equal(card._video.session.media, working, 'late rejection does not clear the working socket');
  assert.equal(card._video.session.ready, true, 'session stays ready after late rejection');
  // Late success: close, defer the retry ticket, supersede it, then
  // resolve the stale attempt after the new socket is working.
  working.close();
  await until(()=>opens.length === 3);
  attemptSession.attempts = 0;
  card._video.mediaFailed(attemptSession);
  await until(()=>opens.length === 4);
  opens[3].resolve();
  await until(()=>sockets.length === socketsBeforeAttempts+2);
  const working2 = sockets.at(-1);
  working2.deliver('{"type":"ready"}'); await tick();
  opens[2].resolve(); await tick(); await tick();
  assert.equal(sockets.length, socketsBeforeAttempts+2, 'late success creates no extra socket');
  assert.equal(card._video.session.media, working2, 'late success does not overwrite the working socket');
  assert.equal(working2.readyState, 1, 'working socket stays open after late success');
  card._hass.callWS = original;
  event({type:'state',state:'idle',kiosks});

  // A succession of sockets that only send ready and then close must
  // exhaust the browser's retry budget instead of resetting that budget.
  let socketCount = sockets.length;
  send('in_call',{call_id:'flapping', video:{...video,stream:22}, owner:true});
  for (let i = 0; i < 7; i++) {
    await until(() => sockets.length === socketCount + 1);
    socketCount++;
    sockets.at(-1).deliver('{"type":"ready"}');
    sockets.at(-1).close();
    // Skip the retry delay the same way returning to a tab does.
    w.document.dispatchEvent(new w.Event('visibilitychange'));
  }
  assert.equal(card._video.session.failed, true, 'ready followed by immediate close does not refill retries');
  assert.equal(card._video.session.retryTimer, null);
  event({type:'state',state:'idle',kiosks});

  // A transport failure can reject Hang up even though the same call stays
  // active on the bridge. Exercise both orderings of error and owner snapshot.
  w.AudioContext = class {
    constructor() { this.state = 'suspended'; }
    async resume() { this.state = 'running'; }
    async close() { this.state = 'closed'; }
  };
  for (const snapshotFirst of [true, false]) {
    const callId = `hangup-${snapshotFirst}`;
    let rejectHangup;
    card._hass.callWS = msg => msg.action === 'hangup' && msg.call_id === callId
      ? new Promise((resolve, reject) => { rejectHangup = reject; }) : original(msg);
    send('in_call',{call_id:callId, video, owner:true});
    await until(() => sockets.length > socketCount);
    const hangingUp = card._hangup();
    assert.equal(card._video.session, null, 'stop video immediately on Hang up');
    card._onTransportDisconnect();
    const reconnect = () => send('in_call',{call_id:callId, video:{...video,stream:25}, owner:true});
    if (snapshotFirst) reconnect();
    assert.equal(card._video.session, null, 'do not reopen media while Hang up is pending');
    rejectHangup(new Error('connection lost'));
    await hangingUp;
    if (!snapshotFirst) reconnect();
    assert.equal(card._video.session?.stream, 25, 'the owned call can reopen video on the current stream');
    assert.equal(card._audio?.ctx.state, 'running', 'the owned call can listen again');
    assert.equal(card._audio.micStopped, true, 'a failed hangup does not start the microphone');
    assert.equal(card._video.session.wasCapturing, false, 'a failed hangup does not start the camera');
    event({type:'state',state:'idle',kiosks});
    socketCount = sockets.length;
  }
  card._hass.callWS = original;

  // Card create/attach/remove cycles must not leak document
  // visibility listeners (card + video helper are paired).
  let visibilityAdds = 0, visibilityRemoves = 0;
  const addListener = w.document.addEventListener.bind(w.document);
  const removeListener = w.document.removeEventListener.bind(w.document);
  w.document.addEventListener = (type, ...rest) => {
    if (type === 'visibilitychange') visibilityAdds++;
    return addListener(type, ...rest);
  };
  w.document.removeEventListener = (type, ...rest) => {
    if (type === 'visibilitychange') visibilityRemoves++;
    return removeListener(type, ...rest);
  };
  for (let i = 0; i < 3; i++) {
    const extra = w.document.createElement('kiosk-phone-intercom-card');
    w.document.body.appendChild(extra);
    extra.remove();
  }
  w.document.addEventListener = addListener;
  w.document.removeEventListener = removeListener;
  assert(visibilityAdds > 0, 'visibility listeners are registered on connect');
  assert.equal(visibilityRemoves, visibilityAdds, 'every visibility listener is removed on disconnect');
  card.remove();
  w.close();
  console.log('Video card simulation passed: roster, incoming privacy, H.264 decode/encode, PTT, permissions and camera cleanup');
})().catch(error => { console.error(error); process.exitCode = 1; });
