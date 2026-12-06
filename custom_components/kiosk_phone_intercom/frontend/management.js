/** Home Assistant management view for the virtual intercom. */
class KioskPhoneManagement extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: 'open'});
    const stylesheet = document.createElement('link');
    stylesheet.rel = 'stylesheet';
    stylesheet.href = '/kiosk_phone_intercom/management.css';
    this.shadowRoot.append(stylesheet);
    this._hass = null;
    this._data = null;
    this._error = '';
    this._loading = false;
    this._timer = null;
    try { this._theme = localStorage.getItem('kiosk_phone_intercom_theme') || 'light'; }
    catch (_) { this._theme = 'light'; }
    if (!['light','dark','auto'].includes(this._theme)) this._theme = 'light';
    this._media = typeof matchMedia === 'function' ? matchMedia('(prefers-color-scheme: dark)') : null;
    this._themeChange = () => this._applyTheme();
  }
  set hass(value) {
    const first = !this._hass;
    this._hass = value;
    this._setLanguage(value);
    if (first && this.isConnected) this._load();
  }
  _t(text, values = {}) {
    const template = this._translations?.[text] || text;
    return template.replace(/\{(\w+)\}/g, (match, key) => values[key] ?? match);
  }
  _setLanguage(hass) {
    const language = (hass?.language || 'en').toLowerCase().split(/[-_]/)[0];
    if (language === this._language) return;
    this._language = language;
    this._translations = null;
    if (language !== 'fr' || typeof fetch !== 'function') {
      if (this.isConnected) this._render();
      return;
    }
    fetch('/kiosk_phone_intercom/frontend-translations/fr.json')
      .then(response => { if (!response.ok) throw new Error('Translation unavailable'); return response.json(); })
      .then(strings => {
        if (this._language !== language) return;
        this._translations = strings;
        if (this.isConnected) this._render();
      }).catch(() => {});
  }
  connectedCallback() {
    this._render();
    this._media?.addEventListener?.('change', this._themeChange);
    this._load();
    this._timer = setInterval(() => this._load(), 10000);
  }
  disconnectedCallback() {
    this._media?.removeEventListener?.('change', this._themeChange);
    clearInterval(this._timer);
    this._timer = null;
  }
  async _load() {
    if (!this.isConnected || !this._hass || this._loading) return;
    this._loading = true;
    try {
      const entryId = new URLSearchParams(window.location.search).get('entry_id');
      const data = await this._hass.callWS({type:'kiosk_phone_intercom/management', ...(entryId ? {entry_id:entryId} : {})});
      if (!this.isConnected) return;
      this._data = data;
      this._error = '';
    } catch (error) {
      if (!this.isConnected) return;
      this._data = null;
      this._error = error.message || String(error);
    } finally {
      this._loading = false;
      if (this.isConnected) this._render();
    }
  }
  _render() {
    const open = this.shadowRoot.querySelector('details.switcher')?.open || false;
    const root = document.createElement('div');
    root.className = 'management-view';
    root.innerHTML = `<div class="shell">
      <aside class="sidebar">
        <header class="brand">
          <img class="mark" src="/kiosk_phone_intercom/icon.png" alt="">
          <div class="brand-text">
            <div class="brand-title">${this._t('Phone Intercom')} <span class="dot" aria-hidden="true"></span></div>
            <details class="switcher"><summary aria-label="${this._t('Switch kiosk')}"><span class="current">${this._t('Loading\u2026')}</span><svg class="chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M3 6l5 5 5-5"/></svg></summary>
              <div class="menu"><h2>${this._t('Switch kiosk')}</h2><p class="menu-note">${this._t('Select a kiosk to open its management page.')}</p><div class="device-list"></div></div>
            </details>
          </div>
        </header>
        <nav class="nav" aria-label="${this._t('Management')}">
          <div class="nav-item" aria-current="page"><svg class="nav-icon" viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M5 7h22v15H15l-6 4v-4H5z"/><circle cx="12" cy="14.5" r="1" fill="currentColor"/><circle cx="20" cy="14.5" r="1" fill="currentColor"/></svg><div><div class="nav-name">${this._t('Overview')}</div><div class="nav-desc">${this._t('Virtual intercom')}</div></div></div>
          <p class="side-note">${this._t('This virtual kiosk connects your phone to your intercom.')}</p>
        </nav>
        <div class="side-foot"><button type="button" class="theme-button" aria-label="${this._t('Change theme')}"></button></div>
      </aside>
      <main><div class="main-inner">
        <p class="eyebrow">${this._t('PHONE INTERCOM')}</p><h1 class="page-title">${this._t('Virtual kiosk overview')}</h1>
        <p class="intro">${this._t('Manage your virtual kiosk and intercom connection.')}</p>
        <div class="error" role="status"></div>
        <div class="grid">
          <section class="card"><div class="card-row"><div><h2>${this._t('Intercom')}</h2><div class="hint">${this._t('Calls connect through Home Assistant.')}</div></div><div class="value"><span class="call-state-indicator" aria-hidden="true"></span><span class="call-state">${this._t('Loading\u2026')}</span></div></div>
            <div class="card-row"><div><h2>${this._t('Phone Intercom dashboard')}</h2><div class="hint">${this._t('Open the dashboard to place and answer calls.')}</div></div><a class="link dashboard-link">${this._t('Open dashboard')}</a></div>
          </section>
          <section class="card"><div class="card-row"><div><h2>${this._t('Other kiosks')}</h2><div class="hint">${this._t('Use the device menu to switch management pages.')}</div></div><div class="value count">\u2014</div></div></section>
        </div>
      </div></main>
    </div>`;
    const picker = root.querySelector('details.switcher');
    picker.open = open;
    const error = root.querySelector('.error');
    error.textContent = this._error ? this._t('Unable to load management details: {error}', {error:this._t(this._error)}) : '';
    const grid = root.querySelector('.grid');
    if (!this._data) {
      grid.remove();
      root.querySelector('.current').textContent = this._error ? this._t('Unavailable') : this._t('Loading\u2026');
      this._replaceView(root);
      this._wireTheme();
      return;
    }
    const d = this._data;
    root.querySelector('.dot').classList.add('online');
    root.querySelector('.current').textContent = d.name || this._t('Phone');
    const states = {idle:this._t('Ready'), ringing:this._t('Incoming call'), calling:this._t('Calling'), connecting:this._t('Connecting'), in_call:this._t('In a call')};
    root.querySelector('.call-state').textContent = states[d.state] || this._t('Unavailable');
    const kiosks = Array.isArray(d.kiosks) ? d.kiosks : [];
    root.querySelector('.count').textContent = this._t('{count} discovered', {count:kiosks.length});
    const dashboard = root.querySelector('.dashboard-link');
    if (typeof d.dashboard_path === 'string' && d.dashboard_path.startsWith('/') && !d.dashboard_path.startsWith('//')) {
      dashboard.href = d.dashboard_path;
    } else { dashboard.removeAttribute('href'); }
    const list = root.querySelector('.device-list');
    const self = document.createElement('div'); self.className = 'device self';
    const selfName = document.createElement('div'); selfName.className='name'; selfName.textContent = d.name || this._t('Phone');
    const selfDesc = document.createElement('div'); selfDesc.className='description'; selfDesc.textContent = this._t('This device \u00b7 Virtual kiosk');
    self.append(selfName, selfDesc); list.append(self);
    for (const kiosk of kiosks) {
      const origin = this._safeOrigin(kiosk.origin);
      if (!origin) continue;
      const row = document.createElement('a'); row.className='device'; row.href = `${origin}/#dashboard`;
      const name = document.createElement('div'); name.className='name'; name.textContent = kiosk.name || kiosk.id || this._t('Kiosk');
      const desc = document.createElement('div'); desc.className='description';
      const host = new URL(origin).host;
      desc.textContent = host + (kiosk.version ? ` \u00b7 ${kiosk.version}` : '');
      row.append(name, desc); list.append(row);
    }
    if (!kiosks.length) {
      const empty = document.createElement('div'); empty.className='empty'; empty.textContent=this._t('No other kiosks discovered yet.'); list.append(empty);
    }
    this._replaceView(root);
    this._wireTheme();
  }
  _replaceView(root) {
    const previous = this.shadowRoot.querySelector('.management-view');
    if (previous) previous.replaceWith(root);
    else this.shadowRoot.append(root);
  }
  _wireTheme() {
    const button = this.shadowRoot.querySelector('.theme-button');
    if (!button) return;
    button.addEventListener('click', () => {
      const order = ['light', 'dark', 'auto'];
      this._theme = order[(order.indexOf(this._theme) + 1) % order.length];
      try { localStorage.setItem('kiosk_phone_intercom_theme', this._theme); } catch (_) {}
      this._applyTheme();
    });
    this._applyTheme();
  }
  _applyTheme() {
    const dark = this._theme === 'dark' || (this._theme === 'auto' && !!this._media?.matches);
    this.dataset.theme = dark ? 'dark' : 'light';
    const button = this.shadowRoot.querySelector('.theme-button');
    if (!button) return;
    const label = this._t('Theme: {theme}. Click to change.', {theme:this._t(this._theme[0].toUpperCase() + this._theme.slice(1))});
    button.title = label;
    button.setAttribute('aria-label', label);
    const icons = {
      light: '<circle cx="12" cy="12" r="4"/><path d="M12 2v3m0 14v3M2 12h3m14 0h3M4.9 4.9 7 7m10 10 2.1 2.1M19.1 4.9 17 7M7 17l-2.1 2.1"/>',
      dark: '<path d="M19.5 15.7A8.5 8.5 0 0 1 8.3 4.5a8.5 8.5 0 1 0 11.2 11.2Z"/>',
      auto: '<circle cx="12" cy="12" r="8"/><path d="M12 4v16a8 8 0 0 0 0-16Z" fill="currentColor" stroke="none"/>',
    };
    button.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icons[this._theme]}</svg>`;
  }
  _safeOrigin(value) {
    try {
      const u = new URL(value);
      if (!['http:', 'https:'].includes(u.protocol) || u.username || u.password || u.pathname !== '/' || u.search || u.hash) return '';
      return u.origin;
    } catch (_) { return ''; }
  }
}
customElements.define('kiosk-phone-management', KioskPhoneManagement);
