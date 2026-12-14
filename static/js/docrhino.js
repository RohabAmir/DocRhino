/* DocRhino browser core, shared by every page. Exposes window.DR.
   - icon sprite, formatting helpers, toasts, theme
   - api(): same-origin fetch with transparent session refresh
   - boot(): session + current workspace + app shell (sidebar, switcher, user menu)
   - createUploader(): browser -> signed URL -> private storage, then poll indexing
   - modal(): accessible dialogs */
window.DR = (() => {
  /* ---------------- Icons (inserted right after this script tag) ---------------- */
  const P = 'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"';
  const ICONS = {
    spark: '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/>',
    grid: '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>',
    chat: '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
    book: '<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20V3H6.5A2.5 2.5 0 0 0 4 5.5z"/><path d="M4 19.5A2.5 2.5 0 0 0 6.5 22H20v-5"/>',
    doc: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h5"/>',
    pages: '<rect x="8" y="2" width="13" height="16" rx="2"/><path d="M16 22H5a2 2 0 0 1-2-2V7"/>',
    layers: '<path d="M12 2l10 5-10 5L2 7z"/><path d="M2 17l10 5 10-5M2 12l10 5 10-5"/>',
    msg: '<path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 8.6 8.6 0 0 1-3.8-.9L3 21l1.9-5.2A8.4 8.4 0 1 1 21 11.5z"/><path d="M8 10h8M8 14h5"/>',
    api: '<path d="M16 18l6-6-6-6M8 6l-6 6 6 6"/>',
    send: '<path d="M5 12h14M13 5l7 7-7 7"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    moon: '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
    menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
    x: '<path d="M18 6L6 18M6 6l12 12"/>',
    check: '<path d="M20 6L9 17l-5-5"/>',
    minus: '<path d="M12 7v6M12 17h.01"/>',
    retry: '<path d="M1 4v6h6"/><path d="M3.5 15a9 9 0 1 0 2.1-9.4L1 10"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/>',
    upload: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M17 8l-5-5-5 5M12 3v12"/>',
    download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M7 10l5 5 5-5M12 15V3"/>',
    trash: '<path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6"/>',
    db: '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.7-4 3-9 3s-9-1.3-9-3"/><path d="M3 5v14c0 1.7 4 3 9 3s9-1.3 9-3V5"/>',
    info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/>',
    arrow: '<path d="M7 17L17 7M8 7h9v9"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    copy: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    clip: '<path d="M21.4 11.1l-9.2 9.2a6 6 0 0 1-8.5-8.5l9.2-9.2a4 4 0 0 1 5.7 5.7l-9.2 9.2a2 2 0 0 1-2.8-2.8l8.5-8.5"/>',
    chevron: '<path d="M8 9l4-4 4 4M16 15l-4 4-4-4"/>',
    down: '<path d="M6 9l6 6 6-6"/>',
    users: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.9M16 3.1a4 4 0 0 1 0 7.8"/>',
    userplus: '<path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="8.5" cy="7" r="4"/><path d="M20 8v6M23 11h-6"/>',
    key: '<circle cx="7.5" cy="15.5" r="5.5"/><path d="M21 2l-9.6 9.6M15.5 7.5l3 3L22 7l-3-3"/>',
    gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
    logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/>',
    shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M9 12l2 2 4-4"/>',
    lock: '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    activity: '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    gauge: '<path d="M12 14l4-4"/><path d="M3.3 19a10 10 0 1 1 17.4 0"/>',
    mail: '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="M22 6l-10 7L2 6"/>',
    link: '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>',
    building: '<rect x="4" y="2" width="16" height="20" rx="2"/><path d="M9 22v-4h6v4M8 6h.01M16 6h.01M12 6h.01M12 10h.01M12 14h.01M16 10h.01M16 14h.01M8 10h.01M8 14h.01"/>',
    zap: '<path d="M13 2L3 14h9l-1 8 10-12h-9z"/>',
    eye: '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8S1 12 1 12z"/><circle cx="12" cy="12" r="3"/>',
    alert: '<path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/>',
    clock: '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
    globe: '<circle cx="12" cy="12" r="10"/><path d="M2 12h20M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>',
    target: '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/>',
    quote: '<path d="M3 21c3 0 7-1 7-8V5H3v7h4c0 4-2 5-4 5zM14 21c3 0 7-1 7-8V5h-7v7h4c0 4-2 5-4 5z"/>',
    filter: '<path d="M22 3H2l8 9.5V19l4 2v-8.5z"/>',
  };
  const sprite = `<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>${Object.entries(ICONS)
    .map(([k, v]) => `<symbol id="i-${k}" ${P}>${v}</symbol>`).join('')}</defs></svg>`;
  (document.currentScript || document.body.firstChild).insertAdjacentHTML('afterend', sprite);

  /* ---------------- Helpers ---------------- */
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const extOf = (name) => (String(name).match(/\.([a-z0-9]+)$/i)?.[1] || 'file').toLowerCase().slice(0, 4);
  const fmtSize = (b) => (b < 1024 ? `${b} B` : b < 1048576 ? `${(b / 1024).toFixed(0)} KB` : b < 1073741824 ? `${(b / 1048576).toFixed(1)} MB` : `${(b / 1073741824).toFixed(2)} GB`);
  const icon = (id, size = 14) => `<svg width="${size}" height="${size}"><use href="#i-${id.replace(/^i-/, '')}"/></svg>`;
  const nf = new Intl.NumberFormat();
  const fmt = (n) => (n == null ? '—' : n >= 10000 ? new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 }).format(n) : nf.format(Math.round(n)));
  const $ = (id) => document.getElementById(id);
  function ago(iso) {
    if (!iso) return '—';
    const s = (Date.now() - new Date(iso)) / 1000;
    if (s < 45) return 'just now';
    if (s < 3600) return `${Math.max(1, Math.floor(s / 60))} min ago`;
    if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
    if (s < 86400 * 7) return `${Math.floor(s / 86400)} d ago`;
    return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: s > 86400 * 300 ? 'numeric' : undefined });
  }
  const plural = (n, w) => `${fmt(n)} ${w}${n === 1 ? '' : 's'}`;

  const TYPES = [
    { key: 'pdf', label: 'PDF', exts: ['pdf'] },
    { key: 'doc', label: 'Word', exts: ['docx', 'doc', 'odt', 'rtf'] },
    { key: 'slides', label: 'Slides', exts: ['pptx', 'ppt', 'key', 'odp'] },
    { key: 'text', label: 'Text & web', exts: ['txt', 'md', 'mark', 'html', 'htm', 'json', 'xml', 'yaml', 'yml', 'rst', 'log', 'tex'] },
    { key: 'sheet', label: 'Spreadsheets', exts: ['xlsx', 'xlsm', 'xls', 'csv', 'tsv', 'ods'] },
    { key: 'other', label: 'Other', exts: [] },
  ];
  const typeOf = (ext) => TYPES.find((t) => t.exts.includes(String(ext).toLowerCase().slice(0, 4))) || TYPES[TYPES.length - 1];
  const typeClass = (ext) => `t-${typeOf(ext).key}`;

  // Deterministic colour per person/workspace (identity, not data)
  const HUES = ['#6d5dfc', '#b100cd', '#e0457b', '#e8732c', '#1f9d74', '#2b7fd6', '#7a4fd8', '#c0367a'];
  const hueFor = (s) => { let h = 0; for (const c of String(s)) h = (h * 31 + c.charCodeAt(0)) >>> 0; return HUES[h % HUES.length]; };
  const initials = (name) => String(name || '?').replace(/@.*/, '').split(/[\s._-]+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join('').toUpperCase() || '?';
  const avatar = (name, cls = '', key) => `<span class="avatar ${cls}" style="background:${hueFor(key || name)}" title="${esc(name)}">${esc(initials(name))}</span>`;

  function toast(text, type = 'info') {
    let box = $('toasts');
    if (!box) { box = document.createElement('div'); box.id = 'toasts'; box.className = 'toasts'; document.body.appendChild(box); }
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.innerHTML = `<i></i><span>${esc(text)}</span>`;
    box.appendChild(el);
    setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 300); }, 3800);
  }

  async function copy(text, label = 'Copied to clipboard') {
    try { await navigator.clipboard.writeText(text); toast(label, 'success'); } catch { toast('Copy failed. Select the text and copy it manually.', 'error'); }
  }

  /* ---------------- Theme ---------------- */
  function applyTheme(t) {
    document.documentElement.dataset.theme = t;
    document.querySelectorAll('[data-theme-icon]').forEach((u) => u.setAttribute('href', t === 'dark' ? '#i-sun' : '#i-moon'));
    localStorage.setItem('dr.theme', t);
    window.dispatchEvent(new CustomEvent('dr:theme', { detail: t }));
  }
  const toggleTheme = () => applyTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
  function initTheme(button) {
    button?.addEventListener('click', toggleTheme);
    applyTheme(localStorage.getItem('dr.theme') || (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'));
  }

  /* ---------------- API ---------------- */
  class ApiError extends Error { constructor(msg, status) { super(msg); this.status = status; } }
  let refreshing = null;
  const refresh = () => (refreshing ||= fetch('/auth/refresh', { method: 'POST', credentials: 'same-origin' })
    .then((r) => r.ok).catch(() => false).finally(() => setTimeout(() => { refreshing = null; }, 0)));

  function toLogin() {
    const next = location.pathname + location.search + location.hash;
    location.replace(`/login?next=${encodeURIComponent(next)}`);
  }

  async function api(path, { method = 'GET', body, signal, redirectOn401 = true, raw = false } = {}) {
    const opts = { method, credentials: 'same-origin', signal, headers: {} };
    if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
    let res;
    try { res = await fetch(path, opts); } catch (e) { if (e.name === 'AbortError') throw e; throw new ApiError('Couldn\'t reach DocRhino. Check your connection.', 0); }
    if (res.status === 401 && !path.startsWith('/auth/')) {
      if (await refresh()) res = await fetch(path, opts);
      if (res.status === 401) { if (redirectOn401) toLogin(); throw new ApiError('Please sign in.', 401); }
    }
    if (raw) return res;
    const data = res.status === 204 ? null : await res.json().catch(() => null);
    if (!res.ok) throw new ApiError(data?.detail || `Request failed (${res.status})`, res.status);
    return data;
  }

  let configPromise;
  const config = () => (configPromise ||= api('/api/v1/config', { redirectOn401: false }).catch(() => null));

  /* ---------------- Session & workspace ---------------- */
  const S = { me: null, ws: null };
  const can = (perm) => !!S.ws?.permissions?.includes(perm);
  const wsPath = (p = '') => `/api/v1/workspaces/${S.ws.id}${p}`;

  function pickWorkspace(list) {
    const url = new URL(location.href);
    const wanted = url.searchParams.get('w') || localStorage.getItem('dr.ws');
    const ws = list.find((w) => w.id === wanted) || list[0];
    if (url.searchParams.has('w')) { url.searchParams.delete('w'); history.replaceState(null, '', url.pathname + url.search + url.hash); }
    localStorage.setItem('dr.ws', ws.id);
    return ws;
  }

  function switchWorkspace(id) {
    localStorage.setItem('dr.ws', id);
    location.href = location.pathname.startsWith('/app/settings') ? '/app/settings' : location.pathname;
  }

  async function signOut() {
    await fetch('/auth/logout', { method: 'POST', credentials: 'same-origin' }).catch(() => {});
    localStorage.removeItem('dr.ws');
    location.href = '/login';
  }

  /* ---------------- App shell ---------------- */
  const NAV = [
    { key: 'dashboard', href: '/app', icon: 'grid', label: 'Dashboard' },
    { key: 'chat', href: '/app/chat', icon: 'chat', label: 'Ask DocRhino' },
    { key: 'documents', href: '/app#documents', icon: 'book', label: 'Documents', count: true },
    { key: 'team', href: '/app/settings#members', icon: 'users', label: 'Team' },
    { key: 'settings', href: '/app/settings#general', icon: 'gear', label: 'Settings' },
  ];

  function renderShell(active) {
    const el = $('sidebar');
    if (!el) return;
    const u = S.me.user, ws = S.ws;
    el.innerHTML = `
      <a class="brand" href="/app" aria-label="DocRhino home">
        <span class="brand-mark"><img src="/static/brand/mark.svg" alt=""></span>
        <div><div class="brand-name">Doc<b>Rhino</b></div><div class="brand-tag">Document intelligence</div></div>
      </a>
      <div class="ws-switch">
        <button class="ws-btn" id="wsBtn" aria-haspopup="menu" aria-expanded="false">
          <span class="ws-tile" style="background:${hueFor(ws.id)}">${esc(initials(ws.name))}</span>
          <span class="meta"><span class="nm" style="display:block">${esc(ws.name)}</span><span class="sub">${esc(ws.plan)} plan · ${esc(ws.role)}</span></span>
          ${icon('chevron', 15)}
        </button>
        <div class="menu" id="wsMenu" role="menu" style="left:0;right:0;top:calc(100% + 6px)">
          <div class="mh">Workspaces</div>
          ${S.me.workspaces.map((w) => `<button class="menu-item" role="menuitem" data-ws="${esc(w.id)}">
            <span class="ws-tile" style="width:24px;height:24px;border-radius:7px;font-size:10.5px;background:${hueFor(w.id)}">${esc(initials(w.name))}</span>
            <span class="grow">${esc(w.name)}</span>${w.id === ws.id ? `<span class="check">${icon('check', 15)}</span>` : `<span class="badge">${esc(w.role)}</span>`}</button>`).join('')}
          <hr><button class="menu-item" role="menuitem" id="newWsBtn">${icon('plus', 15)}<span class="grow">Create workspace</span></button>
        </div>
      </div>
      <a class="btn-primary" href="/app/chat" style="text-decoration:none">${icon('spark', 16)}Ask your documents</a>
      <nav aria-label="Workspace">
        <div class="nav-label">Workspace</div>
        ${NAV.map((n) => `<a class="nav-item${n.key === active ? ' active' : ''}" href="${n.href}" ${n.key === active ? 'aria-current="page"' : ''} data-close>
          ${icon(n.icon, 17)}${n.label}${n.count ? '<span class="count" id="navDocCount">·</span>' : ''}</a>`).join('')}
      </nav>
      <nav aria-label="Developers">
        <div class="nav-label">Developers</div>
        <a class="nav-item" href="/docs" target="_blank" rel="noopener">${icon('api', 17)}API reference</a>
        ${can('api_keys:manage') ? `<a class="nav-item${active === 'keys' ? ' active' : ''}" href="/app/settings#api-keys" data-close>${icon('key', 17)}API keys</a>` : ''}
      </nav>
      <div style="flex:1"></div>
      <div class="user-card">
        <div class="menu" id="userMenu" role="menu" style="left:0;right:0;bottom:calc(100% + 6px)">
          <div class="mh">${esc(u.email)}</div>
          <button class="menu-item" role="menuitem" id="themeMenuBtn">${icon('moon', 15)}<span class="grow">Toggle theme</span></button>
          <a class="menu-item" role="menuitem" href="/app/settings#usage">${icon('gauge', 15)}<span class="grow">Usage & plan</span></a>
          <a class="menu-item" role="menuitem" href="/" >${icon('globe', 15)}<span class="grow">DocRhino home</span></a>
          <hr><button class="menu-item danger" role="menuitem" id="signOutBtn">${icon('logout', 15)}<span class="grow">Sign out</span></button>
        </div>
        <button class="user-btn" id="userBtn" aria-haspopup="menu" aria-expanded="false">
          ${avatar(u.full_name || u.email, '', u.id)}
          <span class="meta"><span class="nm" style="display:block">${esc(u.full_name || u.email.split('@')[0])}</span><span class="em" style="display:block">${esc(u.email)}</span></span>
          ${icon('chevron', 15)}
        </button>
      </div>`;

    const menus = [['wsBtn', 'wsMenu'], ['userBtn', 'userMenu']];
    const closeMenus = () => menus.forEach(([b, m]) => { $(m).classList.remove('open'); $(b).setAttribute('aria-expanded', 'false'); });
    menus.forEach(([b, m]) => $(b).addEventListener('click', (e) => {
      e.stopPropagation();
      const open = !$(m).classList.contains('open');
      closeMenus();
      if (open) { $(m).classList.add('open'); $(b).setAttribute('aria-expanded', 'true'); $(m).querySelector('.menu-item')?.focus(); }
    }));
    document.addEventListener('click', closeMenus);
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeMenus(); });
    el.querySelectorAll('[data-ws]').forEach((b) => b.addEventListener('click', () => { if (b.dataset.ws !== ws.id) switchWorkspace(b.dataset.ws); }));
    $('newWsBtn').addEventListener('click', createWorkspaceDialog);
    $('signOutBtn').addEventListener('click', signOut);
    $('themeMenuBtn').addEventListener('click', toggleTheme);

    // Mobile drawer
    const scrim = $('scrim');
    const close = () => { el.classList.remove('open'); scrim?.classList.remove('open'); };
    $('menuBtn')?.addEventListener('click', () => { el.classList.add('open'); scrim?.classList.add('open'); });
    scrim?.addEventListener('click', close);
    el.querySelectorAll('[data-close]').forEach((a) => a.addEventListener('click', close));
  }

  async function createWorkspaceDialog() {
    const name = await prompt({
      title: 'Create a workspace', text: 'Workspaces keep documents, people and API keys completely separate. Use one per team, client or project.',
      label: 'Workspace name', placeholder: 'e.g. Legal, Acme Corp, Q3 Research', confirm: 'Create workspace', maxlength: 80,
    });
    if (!name) return;
    try {
      const ws = await api('/api/v1/workspaces', { method: 'POST', body: { name } });
      toast(`${ws.name} created`, 'success');
      switchWorkspace(ws.id);
    } catch (e) { toast(e.message, 'error'); }
  }

  /** Load the session and render the shell. Resolves with { me, ws }. */
  async function boot({ active } = {}) {
    initTheme($('themeBtn'));
    const me = await api('/api/v1/me');
    S.me = me;
    S.ws = pickWorkspace(me.workspaces);
    document.title = `${document.title.split(' · ')[0]} · ${S.ws.name} · DocRhino`;
    renderShell(active);
    document.querySelectorAll('[data-perm]').forEach((n) => { if (!can(n.dataset.perm)) n.remove(); });
    $('bootVeil')?.classList.add('done');
    return S;
  }

  /* ---------------- Dialogs ---------------- */
  function modal({ title, text = '', body = '', actions = [], icon: ic, onOpen, dismissable = true }) {
    return new Promise((resolve) => {
      const prev = document.activeElement;
      const wrap = document.createElement('div');
      wrap.className = 'modal-wrap';
      wrap.innerHTML = `<div class="modal" role="dialog" aria-modal="true" aria-labelledby="mTitle">
        <div class="modal-head">${ic ? `<span class="kpi-ico" style="width:38px;height:38px">${icon(ic, 18)}</span>` : ''}<div><h3 id="mTitle">${esc(title)}</h3>${text ? `<p>${text}</p>` : ''}</div></div>
        ${body ? `<div class="modal-body">${body}</div>` : '<div style="height:6px"></div>'}
        <div class="modal-foot">${actions.map((a, i) => `<button type="button" class="${a.kind === 'primary' ? 'btn-primary btn-sm' : a.kind === 'danger' ? 'btn-danger btn-sm' : 'btn-ghost'}" data-i="${i}">${esc(a.label)}</button>`).join('')}</div></div>`;
      const done = (v) => { wrap.remove(); document.removeEventListener('keydown', onKey); prev?.focus?.(); resolve(v); };
      const onKey = (e) => {
        if (e.key === 'Escape' && dismissable) done(null);
        if (e.key === 'Tab') { // keep focus inside the dialog
          const f = [...wrap.querySelectorAll('button, input, select, textarea, a[href]')].filter((n) => !n.disabled);
          if (!f.length) return;
          if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
          else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
        }
      };
      wrap.addEventListener('mousedown', (e) => { if (e.target === wrap && dismissable) done(null); });
      document.addEventListener('keydown', onKey);
      wrap.querySelectorAll('.modal-foot button').forEach((b) => b.addEventListener('click', async () => {
        const a = actions[+b.dataset.i];
        if (!a.onClick) return done(a.value ?? null);
        b.disabled = true;
        try { const v = await a.onClick(wrap); if (v !== undefined) done(v); } finally { b.disabled = false; }
      }));
      document.body.appendChild(wrap);
      onOpen?.(wrap, done);
      (wrap.querySelector('input, select') || wrap.querySelector('.modal-foot button:last-child'))?.focus();
    });
  }

  function prompt({ title, text, label, placeholder = '', value = '', confirm = 'Save', maxlength = 200 }) {
    return modal({
      title, text, icon: 'plus',
      body: `<form class="field" id="pf"><label for="pIn">${esc(label)}</label><input class="input" id="pIn" maxlength="${maxlength}" placeholder="${esc(placeholder)}" value="${esc(value)}" required></form>`,
      actions: [{ label: 'Cancel', value: null }, { label: confirm, kind: 'primary', onClick: (w) => w.querySelector('#pIn').value.trim() || undefined }],
      onOpen: (w, done) => w.querySelector('#pf').addEventListener('submit', (e) => { e.preventDefault(); const v = w.querySelector('#pIn').value.trim(); if (v) done(v); }),
    });
  }

  const confirmDialog = ({ title, text, confirm = 'Confirm', danger = true }) => modal({
    title, text, icon: danger ? 'alert' : 'info',
    actions: [{ label: 'Cancel', value: false }, { label: confirm, kind: danger ? 'danger' : 'primary', value: true }],
  });

  /* ---------------- Uploads ----------------
     1. hash the file (SHA-256) so files already in the workspace are skipped
     2. POST /documents -> signed URL; PUT the file straight to private storage
     3. POST /complete -> queued; poll the document while a worker indexes it */
  const MAX_PARALLEL = 2;
  const HASH_LIMIT = 200 * 1048576;

  async function sha256(file) {
    if (!crypto?.subtle || file.size > HASH_LIMIT) return null;
    const buf = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
    return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, '0')).join('');
  }

  const STAGES = { queued: 'Queued for indexing…', starting: 'Starting…', downloading: 'Preparing document…', extracting: 'Reading text…', embedding: 'Embedding & indexing…', waiting: 'Provider busy · retrying shortly…' };

  function createUploader({ tray, onDone = () => {} }) {
    const opts = { maxUploadMb: 50 };
    config().then((c) => { if (c) opts.maxUploadMb = c.max_upload_mb || opts.maxUploadMb; });
    const queue = [];
    let active = 0;

    function enqueue(fileList) {
      if (!can('documents:write')) { toast('Your role can\'t upload documents in this workspace.', 'error'); return; }
      for (const file of [...fileList]) {
        const u = { file, state: 'queued' };
        u.el = row(u);
        tray.appendChild(u.el);
        if (!file.size) fail(u, 'This file is empty (folders can\'t be uploaded; select the files inside).');
        else if (file.size > opts.maxUploadMb * 1048576) fail(u, `Larger than the ${opts.maxUploadMb} MB limit.`);
        else queue.push(u);
      }
      pump();
    }

    function row(u) {
      const el = document.createElement('div');
      el.className = 'up';
      const ext = extOf(u.file.name);
      el.innerHTML = `<span class="ftype ${typeClass(ext)}">${esc(ext)}</span>
        <div class="info"><div class="name" title="${esc(u.file.name)}">${esc(u.file.name)}</div>
        <div class="status"><span class="mini-spin"></span><span class="st">Queued · ${fmtSize(u.file.size)}</span></div></div>
        <button class="x" aria-label="Cancel upload" title="Cancel">${icon('x', 14)}</button><div class="bar"></div>`;
      el.querySelector('.x').addEventListener('click', () => {
        if (u.state === 'uploading') { u.state = 'cancelled'; u.abort?.abort(); } else { u.state = u.state === 'done' || u.state === 'error' ? u.state : 'cancelled'; remove(u); }
      });
      return el;
    }
    const set = (u, text, pct) => { u.el.querySelector('.st').textContent = text; if (pct != null) u.el.querySelector('.bar').style.width = `${Math.min(100, pct)}%`; };
    function fail(u, msg) { u.state = 'error'; u.el.classList.add('error'); u.el.querySelector('.mini-spin')?.remove(); u.el.querySelector('.x').setAttribute('aria-label', 'Dismiss'); set(u, msg); }
    function finish(u, text) { u.state = 'done'; u.el.classList.add('done'); u.el.querySelector('.mini-spin')?.remove(); u.el.querySelector('.x').setAttribute('aria-label', 'Dismiss'); set(u, text, 100); setTimeout(() => remove(u), 6000); }
    function remove(u) { u.el.classList.add('out'); setTimeout(() => u.el.remove(), 300); }

    function pump() {
      while (active < MAX_PARALLEL) {
        const u = queue.find((x) => x.state === 'queued');
        if (!u) break;
        start(u);
      }
    }

    async function start(u) {
      active++;
      u.state = 'uploading';
      u.abort = new AbortController();
      try {
        set(u, 'Checking file…', 1);
        const hash = await sha256(u.file);
        const reg = await api(wsPath('/documents'), { method: 'POST', signal: u.abort.signal,
          body: { filename: u.file.name, size_bytes: u.file.size, sha256: hash, mime: u.file.type || null } });
        if (reg.duplicate) { finish(u, 'Already in this workspace · skipped'); onDone(reg.document); return; }
        await put(u, reg.upload_url);
        await api(wsPath(`/documents/${reg.document_id}/complete`), { method: 'POST' });
        u.state = 'indexing';
        await poll(u, reg.document_id);
      } catch (err) {
        if (u.state === 'cancelled' || err.name === 'AbortError') { u.state = 'cancelled'; remove(u); toast(`Cancelled ${u.file.name}`, 'info'); }
        else if (u.state !== 'error') fail(u, err.message || 'Upload failed.');
      } finally {
        active--;
        queue.splice(queue.indexOf(u), 1);
        pump();
      }
    }

    // XHR (not fetch) because only XHR reports upload progress
    function put(u, url) {
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        u.abort.signal.addEventListener('abort', () => xhr.abort());
        xhr.open('PUT', url);
        xhr.setRequestHeader('Content-Type', u.file.type || 'application/octet-stream');
        xhr.setRequestHeader('x-upsert', 'true');
        xhr.upload.onprogress = (e) => { if (e.lengthComputable) set(u, `Uploading… ${Math.round((100 * e.loaded) / e.total)}% of ${fmtSize(e.total)}`, 2 + (28 * e.loaded) / e.total); };
        xhr.onload = () => {
          if (xhr.status < 400) return resolve();
          let msg; try { msg = JSON.parse(xhr.responseText).message; } catch { /* not JSON */ }
          reject(new Error(xhr.status === 413 || /size|large/i.test(msg || '') ? 'File is larger than your storage plan allows.' : (msg || `Storage upload failed (${xhr.status})`)));
        };
        xhr.onerror = () => reject(new Error('Upload interrupted. Check your connection and try again.'));
        xhr.onabort = () => reject(new DOMException('aborted', 'AbortError'));
        xhr.send(u.file);
      });
    }

    async function poll(u, id) {
      for (let i = 0; ; i++) {
        const d = await api(wsPath(`/documents/${id}`));
        if (d.status === 'ready') {
          const where = d.locations ? ` · ${d.locations} ${d.location_kind}${d.locations === 1 ? '' : 's'}` : '';
          finish(u, `Indexed · ${plural(d.chunks, 'passage')}${where} · ready for questions`);
          onDone(d);
          return;
        }
        if (d.status === 'failed') { fail(u, d.error || 'Indexing failed.'); onDone(d); return; }
        set(u, d.stage === 'embedding' ? `Embedding & indexing… ${Math.round(d.progress * 100)}%` : (STAGES[d.stage] || 'Processing…'), 30 + 70 * d.progress);
        await new Promise((r) => setTimeout(r, i < 20 ? 700 : 2000));
      }
    }

    window.addEventListener('beforeunload', (e) => { if (queue.some((u) => u.state === 'uploading')) { e.preventDefault(); e.returnValue = ''; } });
    return { enqueue, busy: () => active > 0 };
  }

  function bindWindowDrop(overlay, onFiles) {
    let depth = 0;
    const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes('Files');
    window.addEventListener('dragenter', (e) => { if (!hasFiles(e) || !can('documents:write')) return; e.preventDefault(); depth++; overlay.classList.add('show'); });
    window.addEventListener('dragover', (e) => { if (!hasFiles(e)) return; e.preventDefault(); e.dataTransfer.dropEffect = can('documents:write') ? 'copy' : 'none'; });
    window.addEventListener('dragleave', (e) => { if (!hasFiles(e)) return; depth = Math.max(0, depth - 1); if (!depth) overlay.classList.remove('show'); });
    window.addEventListener('drop', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault(); depth = 0; overlay.classList.remove('show');
      onFiles(e.dataTransfer.files);
    });
  }

  return {
    $, esc, extOf, fmtSize, fmt, plural, ago, icon, avatar, initials, hueFor, TYPES, typeOf, typeClass,
    toast, copy, initTheme, applyTheme, toggleTheme, api, ApiError, config, boot, can, wsPath, signOut,
    get me() { return S.me; }, get ws() { return S.ws; },
    modal, prompt, confirm: confirmDialog, createUploader, bindWindowDrop,
  };
})();
