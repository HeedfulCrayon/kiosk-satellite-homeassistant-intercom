const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

(async () => {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', {url:'https://ha.example/kiosk-phone-intercom-manage?entry_id=phone-two', runScripts:'outside-only'});
  const w = dom.window;
  const listeners = new Set();
  const media = {matches:false, addEventListener:(_,fn)=>listeners.add(fn), removeEventListener:(_,fn)=>listeners.delete(fn)};
  w.matchMedia = () => media;
  // Simulate a browser decoding a script without an explicit UTF-8 charset.
  w.eval(fs.readFileSync('custom_components/kiosk_phone_intercom/frontend/management.js','latin1'));
  let response = {
    name:'Nate phone', state:'idle', dashboard_path:'/phone-intercom',
    kiosks:[
      {id:'kitchen', name:'Kitchen', origin:'http://192.168.1.20:8080', version:'1.0'},
      {id:'hall', name:'<img src=x onerror=alert(1)>', origin:'https://hall.local:8443'},
      {id:'bad', name:'Unsafe', origin:'javascript:alert(1)'}
    ]
  };
  const messages=[];
  const panel=w.document.createElement('kiosk-phone-management');
  panel.hass={callWS:async msg=>{messages.push(msg); if (response instanceof Error) throw response; return response;}};
  w.document.body.appendChild(panel);
  await new Promise(r=>setTimeout(r,0));
  assert.equal(messages[0].type,'kiosk_phone_intercom/management');
  assert.equal(messages[0].entry_id,'phone-two');
  assert.equal(panel.dataset.theme,'light');
  assert.ok(panel.shadowRoot.querySelector('.nav-icon path'));
  assert.ok(panel.shadowRoot.querySelector('.chevron path'));
  assert.ok(panel.shadowRoot.querySelector('.theme-button svg circle'));
  panel.shadowRoot.querySelector('.theme-button').click();
  assert.equal(panel.dataset.theme,'dark');
  assert.ok(panel.shadowRoot.querySelector('.theme-button svg path'));
  assert.equal(w.localStorage.getItem('kiosk_phone_intercom_theme'),'dark');
  panel.shadowRoot.querySelector('.theme-button').click();
  assert.equal(panel.dataset.theme,'light','auto follows the light system');
  assert.ok(panel.shadowRoot.querySelector('.theme-button svg circle'));
  media.matches=true; for(const listener of listeners) listener();
  assert.equal(panel.dataset.theme,'dark','auto follows a system theme change');
  panel.shadowRoot.querySelector('.theme-button').click();
  assert.equal(panel.dataset.theme,'light');
  assert.match(panel.shadowRoot.querySelector('.mark').getAttribute('src'),/\/kiosk_phone_intercom\/icon\.png$/);
  assert.match(panel.shadowRoot.textContent,/Nate phone/);
  assert.match(panel.shadowRoot.textContent,/Ready/);
  response = {...response, state:'listening'};
  await panel._load();
  assert.match(panel.shadowRoot.textContent, /Announcement/);
  response = {...response, state:'idle'};
  await panel._load();
  assert.match(panel.shadowRoot.querySelector('.self .description').textContent,/This device · Virtual kiosk/);
  const rows=panel.shadowRoot.querySelectorAll('a.device');
  assert.equal(rows.length,2);
  assert.equal(rows[0].href,'http://192.168.1.20:8080/#dashboard');
  assert.equal(rows[1].href,'https://hall.local:8443/#dashboard');
  assert.match(rows[1].textContent,/<img src=x onerror=alert\(1\)>/);
  assert.equal(rows[1].querySelector('img'),null);
  assert.equal(panel.shadowRoot.querySelector('.dashboard-link').href,'https://ha.example/phone-intercom');
  for (const url of ['javascript:alert(1)','https://user:pass@host/','https://host/path','https://host/?x=1','//host']) assert.equal(panel._safeOrigin(url),'');
  panel.shadowRoot.querySelector('details').open=true;
  const stylesheet=panel.shadowRoot.querySelector('link[rel=stylesheet]');
  assert.equal(stylesheet.getAttribute('href'),'/kiosk_phone_intercom/management.css');
  await panel._load();
  assert.equal(panel.shadowRoot.querySelector('link[rel=stylesheet]'),stylesheet,'refresh preserves the loaded stylesheet');
  assert.equal(panel.shadowRoot.querySelector('details').open,true,'refresh preserves open switcher');
  response=new Error('Unauthorized');
  await panel._load();
  assert.match(panel.shadowRoot.textContent,/Unauthorized/);
  assert.equal(panel.shadowRoot.querySelector('.grid'),null);
  assert.equal(panel.shadowRoot.querySelector('a.device'),null);
  panel.remove();
  assert.equal(panel._timer,null);
  assert.equal(listeners.size,0,'theme listener is cleaned up');
  w.localStorage.setItem('kiosk_phone_intercom_theme','dark');
  const restored=w.document.createElement('kiosk-phone-management');
  w.document.body.appendChild(restored);
  assert.equal(restored.dataset.theme,'dark','theme survives page reload');
  restored.remove();
  dom.window.close();
  console.log('Management simulation passed: kiosk switching, safe URLs, theme switching and persistence, access error, refresh and cleanup');
})().catch(error => {console.error(error); process.exitCode=1;});
