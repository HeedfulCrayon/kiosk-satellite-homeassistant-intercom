const assert = require('node:assert/strict');
const fs = require('node:fs');
const {JSDOM} = require('jsdom');
const wait = () => new Promise(r=>setTimeout(r,0));

(async () => {
  const dom = new JSDOM('<!doctype html><body></body>', {url:'https://ha.example/',runScripts:'outside-only'});
  const w = dom.window;
  Object.defineProperty(w.document, 'hidden', {value:false, configurable:true});
  w.eval(fs.readFileSync('custom_components/kiosk_phone_intercom/frontend/card.js','utf8'));
  const scheduled=[];
  const ctx = {sampleRate:48000,currentTime:10,destination:{},state:'running',close:()=>Promise.resolve(),
    createBuffer:(ch,n,rate)=>({duration:n/rate,getChannelData:()=>new Float32Array(n)}),
    createBufferSource:()=>({connect(){},start(t){scheduled.push(t);}})};
  let talkAcks=[], audioAcks=[], messages=[];
  const hass = {connection:{subscribeMessage:async ()=>()=>{}},callWS:msg=>{
    messages.push(msg);
    if (msg.type==='kiosk_phone_intercom/talk') return new Promise((resolve,reject)=>talkAcks.push({msg,resolve,reject}));
    if (msg.type==='kiosk_phone_intercom/audio') return new Promise((resolve,reject)=>audioAcks.push({msg,resolve,reject}));
    return Promise.resolve();
  }};
  const card=w.document.createElement('kiosk-phone-intercom-card');
  w.document.body.appendChild(card);card.hass=hass;
  await wait(); card._state='in_call';card._callId='first';card._audio={ctx,stream:{getTracks:()=>[]}};card._render();
  const capture = n => card._capture(new Float32Array(4096).fill(n/100),48000);

  // Speech captured after pressing but before the talk acknowledgement is held.
  card._setTalking(true); await wait();
  assert.equal(talkAcks.length,1);
  capture(1); capture(2); capture(3);
  assert.equal(audioAcks.length,0);assert.equal(card._audioQueue.length,3);
  talkAcks[0].resolve(); await wait();
  assert.equal(audioAcks.length,3);assert.equal(card._audioQueue.length,0);
  assert(audioAcks.every(a=>a.msg.segment===1));
  for (const item of audioAcks) item.resolve(); await wait();
  audioAcks=[];

  // Acknowledgements can be delayed: six frames are sent without waiting;
  // at most six more wait locally, and old queued frames are dropped on overflow.
  for (let i=1;i<=20;i++) capture(i);
  assert.equal(audioAcks.length,6);
  assert.equal(card._inflight,6);assert.equal(card._audioQueue.length,6);assert.equal(card._metrics.micDrops,8);
  audioAcks[0].resolve();audioAcks[1].resolve();await wait();
  assert.equal(audioAcks.length,8);assert.equal(card._inflight,6);assert.equal(card._audioQueue.length,4);
  const sentValues=audioAcks.map(x=>Buffer.from(x.msg.pcm,'base64').readInt16LE(0));
  assert(sentValues[6]>sentValues[5], 'queued frames retain chronological order');
  card._setTalking(false);await wait();
  assert.equal(card._audioQueue.length,0, 'release clears unsent microphone audio');
  for (const item of audioAcks) item.resolve();await wait();
  assert.equal(audioAcks.length,8, 'no queued speech is sent after release');

  // Release before the PTT acknowledgement must not transmit buffered speech.
  talkAcks[talkAcks.length-1].resolve();await wait(); // release acknowledgement
  card._setTalking(true);await wait();
  const deferredPress=talkAcks[talkAcks.length-1];
  capture(10);assert.equal(card._audioQueue.length,1);
  card._setTalking(false);
  deferredPress.resolve();await wait();
  assert.equal(card._audioQueue.length,0);assert.equal(audioAcks.length,8);
  talkAcks[talkAcks.length-1].resolve();await wait();

  // Playback starts with a jitter buffer, keeps chunks ordered, and drops
  // excess rather than rescheduling on top of already queued audio.
  const pcm=Buffer.alloc(640).toString('base64');
  card._play(pcm);card._play(pcm);card._play(pcm);
  assert(Math.abs(scheduled[0]-10.18)<1e-9);
  assert(Math.abs(scheduled[1]-10.20)<1e-9);
  assert(Math.abs(scheduled[2]-10.22)<1e-9);
  for(let i=0;i<100;i++) card._play(pcm);
  assert(card._metrics.playbackDrops>0);
  for(let i=1;i<scheduled.length;i++) assert(scheduled[i]>=scheduled[i-1]);
  ctx.currentTime=12;card._play(pcm);
  assert(Math.abs(scheduled.at(-1)-12.18)<1e-9);
  assert.equal(card._metrics.playbackRestarts,1);

  // An old in-flight failure must not hang up a subsequent call.
  card._setTalking(true);await wait();talkAcks[talkAcks.length-1].resolve();await wait();
  audioAcks=[];capture(12);assert.equal(audioAcks.length,1);
  const old=audioAcks[0];card._closeAudio();
  card._state='in_call';card._callId='second';card._audio={ctx,stream:{getTracks:()=>[]}};
  let hungUp=false;card._hangup=async()=>{hungUp=true;};
  old.reject(new Error('late error'));await wait();
  assert.equal(hungUp,false);assert.equal(card._inflight,0);
  card.remove();dom.window.close();
  console.log('Latency simulation passed: delayed ACKs, bounded queues, PTT, playback and stale failures');
})().catch(e=>{console.error(e);process.exitCode=1;});
