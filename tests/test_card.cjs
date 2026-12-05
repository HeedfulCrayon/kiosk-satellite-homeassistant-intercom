const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

(async () => {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', {url:'https://ha.example/',runScripts:'outside-only'});
  const w = dom.window;
  Object.defineProperty(w, 'isSecureContext', {value:true});
  let stopped = false, captured, delivered, stoppedContext = false;
  const track = {stop: () => {stopped = true;}};
  Object.defineProperty(w.navigator, 'mediaDevices', {value:{getUserMedia: async () => ({getTracks:()=>[track]})}});
  class FakeAudioContext {
    constructor(){this.sampleRate=48000;this.currentTime=10;this.destination={};}
    resume(){return Promise.resolve();} close(){stoppedContext=true;return Promise.resolve();}
    createMediaStreamSource(){return {connect(){},disconnect(){}};}
    createScriptProcessor(){captured={connect(){},disconnect(){}};return captured;}
    createGain(){return {gain:{value:1},connect(){},disconnect(){}};}
    createBuffer(channels,n,rate){return {duration:n/rate,getChannelData:()=>new Float32Array(n)};}
    createBufferSource(){return {connect(){},start(t){delivered=t;}};}
  }
  w.AudioContext = FakeAudioContext;
  // Exercise the card even if the script is decoded using a legacy charset.
  w.eval(fs.readFileSync('custom_components/kiosk_phone_intercom/frontend/card.js','latin1'));
  let onEvent, subscription; const messages=[];
  const hass = {
    connection:{subscribeMessage: async (cb, msg) => {subscription=msg; onEvent=cb; return ()=>{};}},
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
    assert.equal(stoppedContext, stage === 'resume', 'close any audio context created for the first call');
    assert.equal(card._audio, null);
    assert.match(card.shadowRoot.textContent, /Bedroom is calling/);
  }
  w.navigator.mediaDevices.getUserMedia = normalMicrophone;
  FakeAudioContext.prototype.resume = normalResume;
  stoppedContext = false;
  onEvent({type:'state',state:'ringing',caller:'Kitchen',call_id:'call1'});
  assert.match(card.shadowRoot.textContent,/Kitchen is calling/);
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
  assert.deepEqual([...card.shadowRoot.querySelectorAll('.buttons button')].map(b=>b.textContent), ['Hold to talk','Switch to hands-free','Hang up']);
  assert.match(card.shadowRoot.querySelector('.call-reminder').textContent, /Keep this screen open/);
  const ptt=card.shadowRoot.querySelector('button.ptt');
  assert(ptt && /Hold to talk/.test(ptt.textContent));
  ptt.dispatchEvent(new w.MouseEvent('pointerdown',{button:0,bubbles:true,cancelable:true}));
  await new Promise(r=>setTimeout(r,0));
  onEvent({type:'state',state:'in_call',caller:'Kitchen',call_id:'call1',kiosks:[{id:'k',name:'Kitchen',status:'ready'}]});
  assert.equal(card.shadowRoot.querySelector('button.ptt'),ptt, 'discovery update must not replace a held button');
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
  dom.window.close();
  console.log('Card simulation passed: roster, outgoing call, PTT hold/release/cancel/keyboard, hands-free and cleanup');
})().catch(e=>{console.error(e);process.exitCode=1;});
