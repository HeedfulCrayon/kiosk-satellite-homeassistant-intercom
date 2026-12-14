const assert = require('node:assert/strict');
const fs = require('node:fs');
const {JSDOM} = require('jsdom');

(async () => {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', {url:'https://ha.example/', runScripts:'outside-only'});
  const w = dom.window;
  Object.defineProperty(w.document, 'hidden', {value:false, configurable:true});
  w.isSecureContext = true;
  Object.defineProperty(w.navigator, 'mediaDevices', {value:{getUserMedia:async () => ({getTracks:() => []})}});
  const audioNode = () => ({connect() {}, disconnect() {}});
  let autoplayAllowed = false;
  let lastSource;
  w.AudioContext = class {
    state = 'suspended';
    async resume() { if (autoplayAllowed) this.state = 'running'; }
    async close() { this.state = 'closed'; }
    createMediaStreamSource() { return audioNode(); }
    createScriptProcessor() { return audioNode(); }
    createGain() { return {...audioNode(), gain:{}}; }
    createBuffer(_, length, rate) { return {duration:length/rate, getChannelData:() => new Float32Array(length)}; }
    createBufferSource() { return lastSource = {...audioNode(), start() {}}; }
  };
  const french = JSON.parse(fs.readFileSync('custom_components/kiosk_phone_intercom/frontend/translations/fr.json', 'utf8'));
  let requested = 0;
  w.fetch = async url => {
    assert.equal(url, '/kiosk_phone_intercom/frontend-translations/fr.json');
    requested++;
    return {ok:true, json:async () => french};
  };
  const flush = () => new Promise(resolve => setTimeout(resolve, 0));
  w.eval(fs.readFileSync('custom_components/kiosk_phone_intercom/frontend/card.js', 'utf8'));
  w.eval(fs.readFileSync('custom_components/kiosk_phone_intercom/frontend/management.js', 'utf8'));
  const pickerEntry = w.customCards.find(item => item.type === 'kiosk-phone-intercom-card');
  w.document.documentElement.lang = 'fr-CA';
  assert.equal(pickerEntry.description, 'Appels interphone avec des kiosques, au premier plan');
  w.document.documentElement.lang = 'de';
  assert.equal(pickerEntry.description, 'Foreground intercom calls to and from kiosks');
  let onEvent;
  let panelState = 'idle';
  const hass = {language:'fr-CA', connection:{subscribeMessage:async cb => {onEvent = cb; return () => {}; }},
    callWS:async msg => {
      if (msg.type.endsWith('/management')) return {name:'Téléphone',state:panelState,kiosks:[],dashboard_path:'/phone'};
      if (msg.type.endsWith('/announcement')) throw new Error('That announcement is no longer saved');
      if (msg.type.endsWith('/delete_announcement')) throw new Error('That announcement is no longer saved');
      if (msg.action === 'reply') throw new Error('Kiosk is not ready: dnd');
      return {};
    }};
  const card = w.document.createElement('kiosk-phone-intercom-card');
  card.setConfig({entry_id:'phone'});
  w.document.body.append(card); card.hass = hass;
  const panel = w.document.createElement('kiosk-phone-management');
  panel.hass = hass; w.document.body.append(panel);
  await flush();
  assert.equal(requested, 2);
  assert.match(card.shadowRoot.textContent, /En attente d’un appel/);
  assert.match(panel.shadowRoot.textContent, /Vue d’ensemble du kiosque virtuel/);
  assert.equal(panel.shadowRoot.querySelector('.count').textContent, '0 détecté(s)');
  onEvent({type:'state', state:'ringing', caller:'Cuisine', call_id:'1'});
  assert.match(card.shadowRoot.textContent, /Cuisine vous appelle/);
  assert.deepEqual([...card.shadowRoot.querySelectorAll('.buttons button')].map(b=>b.textContent), ['Répondre','Refuser']);
  onEvent({type:'state', state:'ringing', caller:'Cuisine', call_id:'video',
    video:{available:true,remote_camera:true,stream:0}});
  assert.equal(card.shadowRoot.querySelector('.call-label').textContent, 'Appel vidéo entrant');
  onEvent({type:'state', state:'connecting', caller:'Cuisine', call_id:'video', owner:true,
    video:{available:true,remote_camera:true,stream:0}});
  assert.match(card.shadowRoot.textContent, /La vidéo n’est pas disponible ici/);
  onEvent({type:'state', state:'idle', reason:'Call declined'});
  assert.match(card.shadowRoot.textContent, /Appel refusé/);
  const cardText = selector => card.shadowRoot.querySelector(selector).textContent;
  assert.equal(cardText('.enable-audio'), 'Activer le son des annonces');
  assert.ok([...card.shadowRoot.querySelectorAll('.buttons button')].some(b => b.textContent === 'Annoncer à tous'));
  onEvent({type:'state', state:'calling', kind:'broadcast', direction:'outgoing', call_id:'out', owner:true});
  assert.equal(cardText('.status'), 'Démarrage de l’annonce…');
  onEvent({type:'state', state:'in_call', kind:'broadcast', direction:'outgoing', call_id:'out', owner:true});
  assert.equal(cardText('.call-hero h2'), 'Annoncer à tous');
  assert.equal(cardText('.buttons .end'), 'Terminer l’annonce');
  onEvent({type:'state', state:'ending', kind:'broadcast', direction:'outgoing', call_id:'out', owner:true});
  assert.equal(cardText('.status'), 'Fin de l’annonce…');
  onEvent({type:'state', state:'idle'});
  onEvent({type:'state', state:'listening', kind:'broadcast', caller:'Cuisine', call_id:'live', live:true});
  assert.equal(cardText('.call-label'), 'Annonce');
  assert.equal(cardText('.status'), 'Cuisine diffuse une annonce.');
  assert.equal(cardText('.call-reminder'), 'Si vous n’entendez pas le kiosque, appuyez sur « Activer le son des annonces ». Votre microphone reste désactivé.');
  assert.equal(cardText('.enable-audio'), 'Activer le son des annonces');
  autoplayAllowed = true;
  card.shadowRoot.querySelector('.enable-audio').click();
  await flush();
  assert.equal(card.shadowRoot.querySelector('.enable-audio'), null);
  assert.equal(cardText('.call-reminder'), 'Vous entendez le kiosque. Votre microphone reste désactivé.');
  assert.deepEqual([...card.shadowRoot.querySelectorAll('.buttons button')].map(b=>b.textContent), ['Quitter','Répondre']);
  onEvent({type:'state', state:'listening', kind:'broadcast', caller:'Cuisine', call_id:'recording', live:false});
  assert.equal(cardText('.status'), 'Cuisine diffuse une annonce. Elle est en cours d’enregistrement.');
  assert.equal(cardText('.call-reminder'), 'La lecture en direct est désactivée. Vous pourrez écouter cette annonce ici une fois terminée.');
  assert.equal(card.shadowRoot.querySelector('.enable-audio'), null);
  panelState = 'listening';
  await panel._load();
  assert.equal(panel.shadowRoot.querySelector('.call-state').textContent, 'Annonce');
  onEvent({type:'state', state:'idle', reason:'Announcement ended', announcements:[{id:'saved', name:'Cuisine', seconds:5, text:'Dinner is ready'}]});
  assert.equal(cardText('.error'), '', 'normal completion is also hidden in French');
  assert.equal(cardText('.saved h3'), 'Annonces enregistrées');
  assert.equal(card.shadowRoot.querySelector('.saved .kiosk div').firstChild.textContent, 'Cuisine · 5\u00a0s');
  assert.equal(cardText('.saved-transcript'), 'Dinner is ready');
  const savedLabel = () => card.shadowRoot.querySelector('.saved button').getAttribute('aria-label');
  assert.equal(savedLabel(), 'Écouter');
  const normalCallWS = hass.callWS;
  let reply;
  hass.callWS = () => new Promise(resolve => { reply = resolve; });
  const replay = card.shadowRoot.querySelector('.saved button').onclick();
  assert.equal(savedLabel(), 'Chargement…');
  await flush();
  reply({pcm:'AQA='});
  await replay;
  assert.equal(savedLabel(), 'Arrêter');
  lastSource.onended();
  assert.equal(savedLabel(), 'Écouter');
  hass.callWS = normalCallWS;
  card.shadowRoot.querySelector('.saved button').click();
  await flush();
  assert.equal(cardText('.error'), 'Cette annonce n’est plus enregistrée');
  const savedButton = name => [...card.shadowRoot.querySelectorAll('.saved button')].find(b => (b.getAttribute('aria-label') || b.textContent) === name);
  assert.ok(savedButton('Supprimer'));
  savedButton('Supprimer').click();
  assert.match(card.shadowRoot.textContent, /Supprimer cette annonce enregistrée \?/);
  await savedButton('Supprimer définitivement').onclick();
  assert.equal(cardText('.saved [role=alert]'), 'Impossible de supprimer l’annonce : Cette annonce n’est plus enregistrée');
  onEvent({type:'state', state:'in_call', caller:'Cuisine', call_id:'1'});
  const button = card.shadowRoot.querySelector('button.ptt');
  button.dispatchEvent(new w.MouseEvent('pointerdown', {button:0,bubbles:true,cancelable:true}));
  card.hass = {...hass, language:'en'};
  assert.equal(card.shadowRoot.querySelector('button.ptt'), button, 'language change preserves held talk button');
  button.dispatchEvent(new w.MouseEvent('pointerup', {button:0,bubbles:true,cancelable:true}));
  await flush();
  assert.equal(card.shadowRoot.querySelector('button.ptt').textContent, 'Hold to talk');
  card.hass = {...hass, language:'de'};
  panel.hass = {...hass, language:'de'};
  await flush();
  assert.equal(card.shadowRoot.querySelector('button.ptt').textContent, 'Hold to talk');
  assert.equal(cardText('.error'), '', 'saved replay errors do not leak into live calls');
  assert.match(panel.shadowRoot.textContent, /Virtual kiosk overview/);
  assert.equal(panel.shadowRoot.querySelector('.call-state').textContent, 'Announcement');
  // Playback starts before fetching the French catalog finishes.
  w.isSecureContext = false;
  card.hass = hass;
  onEvent({type:'state', state:'listening', kind:'broadcast', caller:'Cuisine', call_id:'insecure', live:true});
  assert.equal(cardText('.error'), 'Announcement audio requires a secure HTTPS connection.');
  await flush();
  assert.equal(cardText('.error'), 'L’audio des annonces nécessite une connexion HTTPS sécurisée.');
  assert.equal(cardText('.call-reminder'), 'L’audio des annonces nécessite une connexion HTTPS sécurisée.');
  const AudioContext = w.AudioContext;
  w.isSecureContext = true;
  w.AudioContext = undefined;
  onEvent({type:'state', state:'listening', kind:'broadcast', caller:'Cuisine', call_id:'unsupported', live:true});
  assert.equal(cardText('.call-reminder'), 'Ce navigateur ne prend pas en charge le son des annonces.');
  assert.equal(cardText('.error'), 'Ce navigateur ne prend pas en charge le son des annonces.');
  w.AudioContext = AudioContext;
  card.shadowRoot.querySelector('.buttons button:not(.end)').click();
  await flush();
  assert.equal(cardText('.error'), 'Le kiosque n’est pas prêt : Ne pas déranger');
  panel.remove(); card.remove(); dom.window.close();
  console.log('Localization simulation passed: French calls and announcements, language changes, fallback and held talk button');
})().catch(error => {console.error(error);process.exit(1);});
