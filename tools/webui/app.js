'use strict';
// CR100 Bridge settings page. Plain DOM, no build step: views render into <main>, and each
// view puts its actions on the CR100-style soft-key bar at the bottom.

const $ = (selector, root = document) => root.querySelector(selector);
const uiVersion = document.documentElement.dataset.uiVersion;
const asset = path => `${path}?v=${uiVersion}`;

const glyph = (shape) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${shape}</svg>`;
const ICONS = {
  speaker: glyph('<rect x="5" y="2" width="14" height="20" rx="3"/><circle cx="12" cy="14" r="4"/><circle cx="12" cy="6.5" r=".8"/>'),
  controller: glyph('<rect x="1.5" y="5" width="21" height="14" rx="3"/><rect x="5" y="8.5" width="8" height="6" rx="1"/><circle cx="17.6" cy="12" r="2"/>'),
  note: glyph('<circle cx="12" cy="12" r="10"/><path d="M5.8 9q7-2.2 12.4.9M7 12.5q5-1.9 10 .7M8 15.7q4-1.3 8 .5"/>'),
  music: glyph('<path d="M9 17V5l12-3v12M9 9l12-3"/><ellipse cx="5.5" cy="17.5" rx="3.5" ry="3"/><ellipse cx="17.5" cy="14.5" rx="3.5" ry="3"/>'),
  search: glyph('<circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/>'),
  house: glyph('<path d="M3 5h6m6 0h6M3 12h12m6 0h0M3 19h2m6 0h10"/><circle cx="12" cy="5" r="2.5"/><circle cx="18" cy="12" r="2.5"/><circle cx="8" cy="19" r="2.5"/>'),
  key: glyph('<rect x="2" y="6" width="20" height="12" rx="3"/><path d="M6 12h.1m4 0h.1m5 0h3"/>'),
  radio: glyph('<path d="m4 8 14-6"/><rect x="2" y="8" width="20" height="13" rx="2"/><circle cx="8.5" cy="14.5" r="3"/><path d="M15 13h4m-4 3h2"/>'),
  clock: glyph('<path d="m2 6 4-4m12 0 4 4M12 9v4l3 1M5 21l1-1m12 0 1 1"/><circle cx="12" cy="13" r="8"/>'),
  refresh: glyph('<path d="M20 11a8 8 0 1 0-2 6M20 5v6h-6"/>'),
  undo: glyph('<path d="M9 5 3 11l6 6M4 11h10q7 0 7 8"/>'),
  tick: `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8.5l3.2 3L13 4.5" fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`,
  // Small line glyphs for the round mini buttons; they take the text colour.
  pencil: `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 13l1-3.5 7-7 2.5 2.5-7 7z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/></svg>`,
  trash: `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.6 8.5h5.8l.6-8.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`,
  up: `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 13V3.5M4 7.5 8 3.5l4 4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`,
  down: `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3v9.5M4 8.5l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`,
  lock: `<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3.5" y="7" width="9" height="6.5" rx="1.5" fill="currentColor"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>`,
  unlock: `<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3.5" y="7" width="9" height="6.5" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M5.5 7V5a2.5 2.5 0 0 1 4.8-1" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>`,
  plus: `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3.5v9M3.5 8h9" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>`,
  pin: `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 14s4.5-4.3 4.5-7.5a4.5 4.5 0 0 0-9 0C3.5 9.7 8 14 8 14z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><circle cx="8" cy="6.5" r="1.6" fill="currentColor"/></svg>`,
  copy: `<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="5.5" y="5.5" width="7.5" height="7.5" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M10.5 3.5V3H3v7.5h.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/></svg>`,
  folder: `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 4.5V12a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V6a1 1 0 0 0-1-1H8L6.5 3.5H3a1 1 0 0 0-1 1z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/></svg>`,
};

// The orange level bar from the CR100's volume popup: every quantity on the page uses it.
const levelBar = (lit, total, label) => `<span class="level" role="img" aria-label="${escapeHtml(label)}">${
  Array.from({ length: total }, (_, i) => `<i class="${i < lit ? 'on' : ''}"></i>`).join('')}</span>`;
const ARROW = '<svg class="arrow" viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8h9M8.5 4.5 12 8l-3.5 3.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const CHEVRON = '<svg class="chevron" viewBox="0 0 16 16" aria-hidden="true"><path d="M6 3.5 10.5 8 6 12.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';
// A round icon button; the label is for screen readers and the tooltip.
const mini = (icon, label, extra = '', attrs = '') =>
  `<button type="button" class="mini ${extra}" title="${escapeHtml(label)}" aria-label="${escapeHtml(label)}" ${attrs}>${ICONS[icon]}</button>`;

// Edit a name in place: the text node becomes a field; Enter or leaving saves, Escape cancels.
// onDone receives the trimmed new value ('' when cleared), or null when cancelled or unchanged.
function editInPlace(target, { value, label, maxlength = 80, className = '' }, onDone) {
  const input = document.createElement('input');
  input.type = 'text';
  input.className = `rename-input ${className}`.trim();
  input.maxLength = maxlength;
  input.value = value;
  input.setAttribute('aria-label', label);
  target.replaceWith(input);
  input.focus(); input.select();
  let done = false;
  const finish = (keep) => {
    if (done) return;
    done = true;
    const next = input.value.trim();
    onDone(keep && next !== value ? next : null);
  };
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { event.preventDefault(); finish(true); }
    if (event.key === 'Escape') { event.preventDefault(); finish(false); }
  });
  // A forced sign-in also blurs the field. It must never submit a partial rename.
  input.addEventListener('blur', () => { if (!$('#app').hidden) finish(true); });
  return input;
}

// Signal bars are shared by the header and the virtual controller.
function bars(lit, colour = '#a6d84a', unlit = 'rgba(255,255,255,.25)') {
  const heights = [5, 8, 11, 14];
  return `<svg viewBox="0 0 30 15" aria-hidden="true">${heights.map((h, i) =>
    `<rect x="${3 + i * 7}" y="${15 - h}" width="5" height="${h}" rx="1" fill="${i < lit ? colour : unlit}"/>`).join('')}</svg>`;
}
// --- small helpers --------------------------------------------------------------------------
const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function el(html) {
  const template = document.createElement('template');
  template.innerHTML = html.trim();
  return template.content.firstElementChild;
}

// Save a value as a JSON file. The link must belong to this document (not an el() template,
// whose inert document has no window and ignores clicks), and the URL outlives the click.
function downloadJson(filename, value) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2) + '\n'], { type: 'application/json' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.hidden = true;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

let closeModal;
function openModal(overlay, trigger, initialFocus, onClose) {
  closeModal?.({ restoreFocus: false });
  const close = ({ restoreFocus = true } = {}) => {
    if (!overlay.isConnected) return;
    closeModal = null;
    $('#app').inert = false;
    overlay.remove();
    document.removeEventListener('keydown', onKey, true);
    overlay.removeEventListener('click', onClick);
    onClose?.();
    if (restoreFocus && trigger?.isConnected) trigger.focus();
  };
  const onKey = (event) => {
    if (event.key === 'Escape' && !event.target.closest?.('.virtual .cr100-device')) { event.preventDefault(); close(); }
    if (event.key === 'Tab') {
      const controls = [...overlay.querySelectorAll('button, input, select, textarea, a[href], [tabindex]')]
        .filter((item) => !item.disabled && item.tabIndex >= 0 && !item.closest('[hidden]') && item.getClientRects().length);
      if (!controls.length) { event.preventDefault(); return; }
      const at = controls.indexOf(document.activeElement);
      if (event.shiftKey && at <= 0) { event.preventDefault(); controls[controls.length - 1].focus(); }
      else if (!event.shiftKey && (at === -1 || at === controls.length - 1)) { event.preventDefault(); controls[0].focus(); }
    }
  };
  const onClick = (event) => {
    if (event.target === overlay || event.target.closest('[data-close]')) close();
  };
  overlay.addEventListener('click', onClick);
  document.addEventListener('keydown', onKey, true);
  closeModal = close;
  $('#app').inert = true;
  document.body.append(overlay);
  initialFocus?.focus();
  return { close, overlay };
}

function ago(seconds) {
  if (seconds == null) return 'never';
  if (seconds < 10) return 'just now';
  if (seconds < 90) return `${Math.round(seconds)} seconds ago`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} minutes ago`;
  return `${Math.round(seconds / 3600)} hours ago`;
}

function duration(seconds) {
  if (seconds == null) return '';
  const days = Math.floor(seconds / 86400), hours = Math.floor(seconds % 86400 / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  if (days) return `${days} day${days > 1 ? 's' : ''}, ${hours} hour${hours === 1 ? '' : 's'}`;
  if (hours) return `${hours} hour${hours > 1 ? 's' : ''}, ${minutes} min`;
  return `${minutes} min`;
}

const clock = (epoch) => new Date(epoch * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });

class ApiError extends Error {
  constructor(message, status = 0) {
    super(message);
    this.status = status;
  }
}

// An open tab survives a bridge restart. Follow the installer automatically,
// but let people working in other tabs decide when to reload.
$('#ui-update button').addEventListener('click', () => location.reload());
function checkUiVersion(response) {
  const version = response.headers.get('X-Bridge-UI');
  if (!version || version === uiVersion) return;
  if (!dirty && !loginDraft && (response.status === 401 || $('.bridge-software[data-updating]'))) {
    location.reload();
  } else {
    $('#ui-update').hidden = false;
  }
}

async function api(method, path, body) {
  const session = sessionGeneration;
  const options = { method, headers: { 'X-Bridge': '1' }, credentials: 'same-origin' };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new ApiError('Cannot reach the bridge. Check that the Pi is on and on your network.');
  }
  const data = await response.json().catch(() => ({}));
  if (session !== sessionGeneration) throw new ApiError('Sign in again to continue.', 401);
  checkUiVersion(response);
  if (response.status === 401 && !path.startsWith('/api/login') && !path.startsWith('/api/session')) {
    showGate(false, true);
    throw new ApiError('Sign in again to continue.', 401);
  }
  if (!response.ok) throw new ApiError(data.error || `The bridge answered ${response.status}.`, response.status);
  return data;
}

function uploadControllerFirmware(mac, file, onProgress) {
  return uploadFirmware(`/api/controllers/${mac}/firmware`, file, onProgress);
}

async function uploadStockBootstrap(mac, file, publicKey, onProgress) {
  let encodedKey;
  if (publicKey) {
    const session = sessionGeneration;
    if (publicKey.size > 4096 || publicKey.size === 0) throw new ApiError('The public key must be 1–4096 bytes.');
    const bytes = new Uint8Array(await publicKey.arrayBuffer());
    if (session !== sessionGeneration) throw new ApiError('Sign in again to continue.', 401);
    let binary = '';
    for (const byte of bytes) binary += String.fromCharCode(byte);
    encodedKey = btoa(binary);
  }
  return uploadFirmware(`/api/controllers/${mac}/bootstrap`, file, onProgress, encodedKey);
}

function uploadFirmware(path, file, onProgress, encodedKey) {
  const session = sessionGeneration;
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open('POST', path);
    request.setRequestHeader('X-Bridge', '1');
    request.setRequestHeader('Content-Type', 'application/octet-stream');
    request.setRequestHeader('X-Firmware-Name', encodeURIComponent(file.name));
    if (encodedKey) request.setRequestHeader('X-Public-Key', encodedKey);
    request.upload.addEventListener('progress', (event) => {
      if (event.lengthComputable && event.total > 0) onProgress(Math.round(event.loaded / event.total * 100));
    });
    request.addEventListener('load', () => {
      let data;
      try { data = JSON.parse(request.responseText); } catch { data = {}; }
      if (request.status === 401 || session !== sessionGeneration) {
        if (session === sessionGeneration) showGate(false, true);
        reject(new ApiError('Sign in again to continue.', 401));
      } else if (request.status < 200 || request.status >= 300) {
        reject(new ApiError(data.error || `The bridge answered ${request.status}.`, request.status));
      } else resolve(data);
    });
    request.addEventListener('error', () => reject(new ApiError('Cannot reach the bridge. Upload the firmware again when it reconnects.')));
    request.addEventListener('timeout', () => reject(new ApiError('The upload timed out. Upload the firmware again.')));
    request.timeout = 120000;
    request.send(file);
  });
}

function setUploadProgress(progress, percent) {
  const bar = $('.level', progress);
  bar.setAttribute('aria-valuenow', String(percent));
  bar.querySelectorAll('i').forEach((segment, i) => segment.classList.toggle('on', i < Math.round(percent / 10)));
}

let toastTimer;
function toast(title, text, bad = false) {
  if ($('#app').hidden) return;
  const box = $('#toast');
  $('#toast-title').textContent = title;
  $('#toast-text').textContent = text || '';
  box.classList.toggle('bad', bad);
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, bad ? 7000 : 3500);
}

// --- soft-key bar ---------------------------------------------------------------------------
// Three slots like the CR100: [left, middle, right]; each { label, run, disabled } or null.
function softkeys(keys) {
  softkeyActions = keys;
  $('#softkeys').hidden = !keys.some(Boolean);
  document.querySelectorAll('#softkeys button').forEach((button, slot) => {
    const key = keys[slot];
    button.hidden = !key;
    const icon = key && (/^Refresh/.test(key.label) ? ICONS.refresh : /^Undo/.test(key.label) ? ICONS.undo :
      /^Save/.test(key.label) ? ICONS.tick : /^Add/.test(key.label) ? ICONS.plus : '');
    button.innerHTML = key ? icon + escapeHtml(key.label) : '';
    button.disabled = !key || !!key.disabled;
    button.setAttribute('aria-hidden', key ? 'false' : 'true');
    button.tabIndex = key ? 0 : -1;
  });
}

document.querySelectorAll('#softkeys button').forEach((button, slot) => {
  button.addEventListener('click', async () => {
    const key = softkeyActions[slot];
    if (!key || key.disabled) return;
    button.disabled = true;
    try { await key.run(); } catch (error) { toast('Not done', error.message, true); }
    finally { if (softkeyActions[slot] === key) button.disabled = !!key.disabled; }
  });
});

// --- sign-in gate ---------------------------------------------------------------------------
let gateMode = 'login';
let sessionGeneration = 0;
let softkeyActions = [null, null, null];
let readDraft = null, loginDraft = null;

// Only explicitly selected values survive a forced sign-in, in this tab's memory.
// Never retain forms, passwords, tokens, callback URLs or file inputs in a draft.
function trackDraft(scope, read) {
  readDraft = () => {
    const values = read();
    return values && { view: current, scope: JSON.stringify(scope(values)), values };
  };
  if (!loginDraft || loginDraft.view !== current) return;
  const saved = loginDraft;
  loginDraft = null;
  if (saved.scope !== JSON.stringify(scope(saved.values))) {
    toast('Settings changed', 'The saved configuration changed while you were signed out. Your earlier draft was not applied.', true);
    return;
  }
  if (confirm('Restore the changes you made before signing in again? Passwords and access tokens are excluded.')) return saved.values;
}

function showGate(setup, expired = false) {
  gateMode = setup ? 'setup' : 'login';
  $('#app').hidden = true;
  ++sessionGeneration;
  if (expired && dirty && current) loginDraft = readDraft?.();
  if (!expired) {
    loginDraft = null;
    setDirty(false);
  }
  readDraft = null;
  softkeyActions = [null, null, null];
  closeModal?.({ restoreFocus: false });
  clearInterval(pollTimer);
  clearInterval(statusTimer);
  $('#view').replaceChildren();
  current = null;
  $('#status').hidden = true;
  $('#toast').hidden = true;
  $('#gate').hidden = false;
  $('#title').textContent = 'Bridge';
  $('#gate-title').textContent = setup ? 'Set a password' : 'Sign in';
  document.title = `${$('#gate-title').textContent} – CR100 Bridge`;
  $('#gate-password').minLength = setup ? 8 : 0;
  $('#gate-text').textContent = setup
    ? 'Use at least 8 characters to protect your bridge settings on this network.'
    : 'Enter your password to manage this bridge.';
  $('#gate-confirm-row').hidden = !setup;
  $('#gate-confirm').required = setup;
  $('#gate-password').autocomplete = setup ? 'new-password' : 'current-password';
  $('#gate-error').textContent = '';
  $('#no-password').hidden = !setup;
  $('#gate-submit').textContent = setup ? 'Set password' : 'Sign in';
  $('#gate-password').focus();
}

async function disablePasswordOnSetup() {
  if (!confirm('Continue without a bridge password? Anyone on your network will be able to open and change bridge settings without signing in.')) {
    return;
  }
  try {
    await api('POST', '/api/setup', { disable_password: true });
    $('#gate-password').value = $('#gate-confirm').value = '';
    $('#gate').hidden = true;
    start();
  } catch (error) {
    $('#gate-error').textContent = error.message;
  }
}

async function submitGate() {
  const password = $('#gate-password').value;
  if (gateMode === 'setup' && password !== $('#gate-confirm').value) {
    $('#gate-error').textContent = 'The two passwords are different.';
    return;
  }
  try {
    const session = await api('POST', gateMode === 'setup' ? '/api/setup' : '/api/login', { password });
    if (session.password_disabled || gateMode === 'setup') loginDraft = null;
    $('#gate-password').value = $('#gate-confirm').value = '';
    $('#gate').hidden = true;
    start();
  } catch (error) {
    $('#gate-error').textContent = error.message;
  }
}
async function gateAction(action) {
  const submit = $('#gate-submit'), skip = $('#no-password');
  if (submit.disabled) return;
  submit.disabled = skip.disabled = true;
  try { await action(); }
  finally { submit.disabled = skip.disabled = false; }
}
$('#no-password').addEventListener('click', () => gateAction(disablePasswordOnSetup));
$('#gate-form').addEventListener('submit', (event) => { event.preventDefault(); gateAction(submitGate); });

// --- views ----------------------------------------------------------------------------------
const views = {};
let current = null;
let dirty = false;
let pollTimer = null;
let viewToken = 0;

function setDirty(value) {
  dirty = value;
  $('#changes').textContent = dirty ? 'Unsaved changes' : '';
}
const changedFields = (submitted, saved) => Object.fromEntries(
  Object.entries(submitted).filter(([key, value]) => JSON.stringify(value) !== JSON.stringify(saved[key])));

window.addEventListener('beforeunload', (event) => {
  if (loginDraft || (dirty && current)) { event.preventDefault(); event.returnValue = ''; }
});

async function show(name, fresh = false) {
  if (name === 'home-assistant') name = 'source';   // the page's earlier name
  if (name === 'password') name = 'bridge';
  if (!Object.hasOwn(views, name)) name = 'speakers';
  if ($('#app').hidden) return;
  if (dirty && current && current !== name && !confirm('Leave without saving your changes?')) {
    history.replaceState(null, '', '#' + current);
    return;
  }
  if (loginDraft && loginDraft.view !== name) loginDraft = null;
  readDraft = null;
  setDirty(false);
  closeModal?.({ restoreFocus: false });
  if (current !== name) {
    window.scrollTo(0, 0);
    $('#toast').hidden = true;
  }
  const token = ++viewToken;
  clearInterval(pollTimer);
  pollTimer = null;
  current = name;
  const view = views[name];
  $('#title').textContent = view.title;
  document.title = `${view.title} – CR100 Bridge`;
  document.querySelectorAll('.menu a').forEach((a) => {
    if (a.dataset.view === name) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  });
  const main = $('#view');
  const stage = el('<div class="view-stage"><p class="loading" role="status">Loading…</p></div>');
  main.replaceChildren(stage);
  softkeys([null, null, null]);
  try {
    await view.open(stage, fresh);
  } catch (error) {
    if (token !== viewToken || !stage.isConnected) return;
    if (!$('#gate').hidden) return;   // signed out: the sign-in screen owns the soft keys
    stage.innerHTML = `<div class="popup notice" role="alert"><h3>Could not load this page</h3><p>${escapeHtml(error.message)}</p></div>`;
    softkeys([{ label: 'Try again', run: () => show(name) }, null, null]);
  }
}

// Speakers ---------------------------------------------------------------------------------
views.speakers = {
  title: 'Speakers',
  async open(main) {
    let data = await api('GET', '/api/speakers');
    if (!main.isConnected) return;
    const rows = data.speakers.map((s) => ({ ...s, airplay: Boolean(s.airplay) }));
    const libraryChoice = info => info.preferred_library || info.library || '';
    let library = libraryChoice(data);
    const airplayDefaults = (info) => ({
      enabled: !info || !info.settings || info.settings.enabled !== false,
      format: (info && info.settings && info.settings.format) || 'wav',
      volume_sync: !info || !info.settings || info.settings.volume_sync !== false,
      max_volume: (info && info.settings && info.settings.max_volume) || 100,
    });
    let airplaySettings = airplayDefaults(data.airplay);
    let maxVolumeRaw = String(airplaySettings.max_volume);
    const parseMaxVolume = (raw) => {
      const trimmed = String(raw ?? '').trim();
      if (!/^\d+$/.test(trimmed)) return null;
      const val = parseInt(trimmed, 10);
      return val >= 1 && val <= 100 ? val : null;
    };
    const saved = () => JSON.stringify({
      rows: rows.filter((r) => r.shown).map((r) => [r.key, r.custom_name, r.custom_icon, Boolean(r.airplay)]).sort(),
      library,
      airplaySettings,
      maxVolumeRaw: String(maxVolumeRaw).trim(),
    });
    // Rooms without a chosen icon follow their name, as the bridge does (room_icons.guess).
    const guesses = data.icon_guesses.map(([pattern, icon]) => [new RegExp(pattern), icon]);
    const guessIcon = (name) => (guesses.find(([pattern]) => pattern.test(name.toLowerCase())) || [null, data.default_icon])[1];
    const labels = Object.fromEntries(data.icons.map((i) => [i.name, i.label]));
    const iconSrc = (name) => asset(`/static/room-icons/${encodeURIComponent(name)}.png`);
    // The CR100 sorts rooms by name itself (MainUI compareZPObjsByTitle), so the list does too.
    const byName = (a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' });
    let baseline = saved(), saving = false, saveGeneration = 0;
    let filter = 'all', query = '';
    const renderRooms = (shown) => {
      const filters = [['all', 'All rooms', rows.length], ['shown', 'Shown', shown.length], ['hidden', 'Hidden', rows.length - shown.length]];
      const group = el(`<section class="rooms" aria-label="Rooms">
        <div class="room-toolbar">
          <div role="group" aria-label="Filter rooms">${filters.map(([name, label, count]) =>
            `<button type="button" data-filter="${name}" aria-pressed="${filter === name}">${label} <span>${count}</span></button>`).join('')}</div>
          <label class="room-search">${ICONS.search}<input type="search" aria-label="Search rooms" placeholder="Search rooms" value="${escapeHtml(query)}"></label>
        </div>
        <div class="room-head" aria-hidden="true"><span>Room</span><span>Status</span><span>AirPlay 2</span><span>Show on CR100</span></div>
        <div class="room-list"></div>
        <p class="empty" role="status" hidden></p>
      </section>`);
      const list = $('.room-list', group);
      const sorted = [...rows].sort(byName);
      list.append(...sorted.map(line));
      const updateList = () => {
        const term = query.trim().toLowerCase();
        let visible = 0;
        sorted.forEach((row, i) => {
          const matches = (filter === 'all' || row.shown === (filter === 'shown')) &&
            [row.name, row.source_name, row.sub].some(value => value?.toLowerCase().includes(term));
          list.children[i].hidden = !matches;
          if (matches) visible++;
        });
        for (const button of group.querySelectorAll('[data-filter]')) {
          button.setAttribute('aria-pressed', button.dataset.filter === filter);
        }
        const empty = $('.empty', group);
        empty.hidden = visible > 0;
        empty.textContent = term ? 'No matching rooms.' : filter === 'shown' ? 'No rooms shown. Choose All rooms to add one.' : 'No hidden rooms.';
      };
      group.addEventListener('click', event => {
        const button = event.target.closest('[data-filter]');
        if (button) { filter = button.dataset.filter; updateList(); }
      });
      $('input[type="search"]', group).addEventListener('input', event => { query = event.target.value; updateList(); });
      updateList();
      main.append(group);
    };

    const render = () => {
      const shown = rows.filter((r) => r.shown).sort(byName);
      main.innerHTML = '';
      if (rows.length) main.append(el('<p class="lede">Choose which rooms appear on the CR100. Set up individual room lists in <a href="#controllers">Controllers</a>.</p>'));
      if (!rows.length) {
        const message = data.source_connected ? 'Check the speaker source, then refresh this list.'
          : data.source === 'sonos' ? 'Connect a Sonos speaker to your network or choose Home Assistant as your source.'
          : 'Connect Home Assistant or choose Sonos as your speaker source.';
        main.append(el(`<section class="popup speaker-empty">${ICONS.speaker}
          <h2>No speakers found</h2><p>${message}</p>
          <a class="inline-button" href="#source">Choose speaker source ${ARROW}</a></section>`));
      } else if (!data.source_connected) {
        const problem = data.source === 'sonos' ? 'The Sonos speakers are not answering' : 'Home Assistant is not connected';
        main.append(el(`<div class="popup notice"><h3>${problem}</h3><p>The list may be out of date. <a href="#source">Check speaker source</a></p></div>`));
      } else if (data.speaker_health && !data.speaker_health.healthy && data.speaker_health.selected?.length) {
        main.append(el(`<div class="popup notice" role="status"><p>${escapeHtml(data.speaker_health.message)}</p></div>`));
      }
      if (rows.length) renderRooms(shown);

      const sonos = shown.filter((r) => r.sonos);
      const panel = el(`<div class="popup library-setting">
        <label for="library"><strong>Music menu</strong>
          <span class="hint">Source for Favorites, playlists and the music library${data.source === 'sonos' ? '.' : '. Select a Sonos speaker to share these with other rooms.'}</span></label>
        <select id="library"></select></div>`);
      const select = $('#library', panel);
      select.append(new Option('Each speaker’s own library', ''));
      sonos.forEach((r) => select.append(new Option(r.name, r.key)));
      if (library && !sonos.some(r => r.key === library)) {
        const name = rows.find(r => r.key === library)?.name || library;
        select.append(new Option(`${name} (unavailable)`, library));
      }
      select.value = library;
      select.addEventListener('change', () => { library = select.value; changed(); });
      if (rows.length || library) main.append(panel);

      main.append(el('<h2 class="group-title">AirPlay 2</h2>'));
      const anyAirplay = shown.some((r) => r.airplay);
      const airplayProbe = data.airplay && data.airplay.probe;
      if (!airplaySettings.enabled) {
        main.append(el(`<div class="popup notice" role="status"><h3>AirPlay 2 is disabled</h3>
          <p>Turn on receivers in the AirPlay 2 settings below, then save your changes.</p></div>`));
      } else if (anyAirplay && airplayProbe && !airplayProbe.available) {
        main.append(el(`<div class="popup notice" role="status"><h3>AirPlay 2 needs setup on the bridge</h3>
          <p>${escapeHtml(airplayProbe.reason || 'AirPlay 2 binaries are not installed yet.')}</p>
          <p>Run <code>sudo /opt/cr100-bridge/current/scripts/install-airplay2.sh</code> on the Raspberry Pi, then restart the bridge.</p></div>`));
      }
      const maxVolValid = parseMaxVolume(maxVolumeRaw) !== null;
      const apPanel = el(`<div class="popup airplay-settings">
        <div>
          <label class="check"><input type="checkbox" id="airplay-enabled" ${airplaySettings.enabled ? 'checked' : ''}><span class="box"></span><span>Enable AirPlay 2 receivers</span></label>
          <label class="field"><span>Stream format</span><select id="airplay-format">
            <option value="wav">Lossless WAV (recommended for S1)</option>
            <option value="mp3">MP3 (320 kbps)</option>
          </select><span class="hint">Only rooms shown on the CR100 can receive AirPlay. Use MP3 if a speaker cannot play live WAV.</span></label>
        </div>
        <div>
          <label class="check"><input type="checkbox" id="airplay-volume-sync" ${airplaySettings.volume_sync ? 'checked' : ''}><span class="box"></span><span>Sync AirPlay volume with the speaker</span></label>
          <label class="field flush"><span>Maximum AirPlay volume (%)</span><input type="number" id="airplay-max-volume" required min="1" max="100" value="${escapeHtml(maxVolumeRaw)}">
            <span class="hint" id="airplay-max-volume-hint">${maxVolValid ? 'Limit the volume an AirPlay device can set (1–100).' : 'Enter a whole number between 1 and 100.'}</span></label>
        </div>
      </div>`);
      const apEnabled = $('#airplay-enabled', apPanel);
      apEnabled.addEventListener('change', () => { airplaySettings.enabled = apEnabled.checked; render(); $('#airplay-enabled', main).focus({ preventScroll: true }); });
      const apFmt = $('#airplay-format', apPanel);
      apFmt.value = airplaySettings.format;
      apFmt.addEventListener('change', () => { airplaySettings.format = apFmt.value; changed(); });
      const apVol = $('#airplay-volume-sync', apPanel);
      apVol.addEventListener('change', () => { airplaySettings.volume_sync = apVol.checked; changed(); });
      const apMax = $('#airplay-max-volume', apPanel);
      const apMaxHint = $('#airplay-max-volume-hint', apPanel);
      apMax.addEventListener('input', () => {
        maxVolumeRaw = apMax.value;
        const val = parseMaxVolume(maxVolumeRaw);
        if (val !== null) {
          airplaySettings.max_volume = val;
          apMaxHint.textContent = 'Limit the volume an AirPlay device can set (1–100).';
        } else {
          apMaxHint.textContent = 'Enter a whole number between 1 and 100.';
        }
        changed();
      });
      main.append(apPanel);
      changed();
    };

    const describe = (row) => {
      if (row.missing) return { main: `Not found in ${data.source === 'sonos' ? 'your Sonos system' : data.source_label}`, sub: row.sub };
      if (row.simulated) return { main: 'Simulated room', sub: 'Not connected to a speaker' };
      const state = { playing: 'Playing', paused: 'Paused', idle: 'Idle', off: 'Off', unavailable: 'Unavailable',
        on: 'On', standby: 'Standby', buffering: 'Buffering' }[row.state] || (row.state || 'Unknown');
      return { main: row.playing && row.state === 'playing' ? `${state}: ${row.playing}` : state, sub: row.sub };
    };

    const line = (row) => {
      const text = describe(row);
      const source = data.source === 'ha' && row.platform && !row.sonos ? '<span class="chip">Home Assistant</span>' : '';
      const apChip = row.airplay_session
        ? `<span class="chip">AirPlay · ${escapeHtml(row.airplay_session.client_name || 'Active')}</span>`
        : (row.shown && row.airplay && !row.airplay_running && row.airplay_error
          ? `<span class="chip">AirPlay error: ${escapeHtml(row.airplay_error)}</span>`
          : (row.shown && row.airplay_running ? '<span class="chip">AirPlay 2</span>' : ''));
      const name = escapeHtml(row.name);
      const node = el(`<div class="line${row.shown ? '' : ' hidden-room'}">
        <div class="tile">${row.shown
          ? `<button type="button" class="room-icon" title="Change icon" aria-label="Icon for ${name}: ${escapeHtml(labels[row.icon] || row.icon)}. Change it"><img src="${iconSrc(row.icon)}" alt=""></button>`
          : `<span class="room-icon"><img src="${iconSrc(row.icon)}" alt=""></span>`}
          <div class="room-info"><div class="room-name"><span class="name">${name}</span><div class="tools"></div></div>
            <span class="room-address">${escapeHtml(text.sub)}</span></div>
        </div>
        <div class="room-state">${escapeHtml(text.main)}${source}${apChip}</div>
        <label class="check" ${row.shown ? '' : 'title="Show this room on the CR100 to enable AirPlay"'}><input type="checkbox" class="airplay-toggle" aria-label="AirPlay 2 for ${name}" ${row.shown ? (row.airplay ? 'checked' : '') : 'disabled'}><span class="box"></span><span>AirPlay 2</span></label>
        <label class="check"><input type="checkbox" class="avail-toggle" aria-label="${name} available to controllers" ${row.shown ? 'checked' : ''}><span class="box"></span><span>Show on CR100</span></label>
      </div>`);
      const tools = $('.tools', node);
      node.classList.toggle('playing', row.state === 'playing');
      $('button.room-icon', node)?.addEventListener('click', (event) => pickIcon(row, event.currentTarget));
      if (row.shown) {
        const rename = el(mini('pencil', `Rename ${row.name}`));
        rename.addEventListener('click', () => startRename(node, row));
        tools.append(rename);
      }
      $('.airplay-toggle', node).addEventListener('change', (event) => {
        row.airplay = event.target.checked;
        render();
        focusRow(row, '.airplay-toggle');
      });
      $('.avail-toggle', node).addEventListener('change', (event) => {
        row.shown = event.target.checked;
        if (!row.shown && row.key === library) library = '';
        render();
        focusRow(row, '.avail-toggle');
      });
      node.dataset.key = row.key;
      return node;
    };

    const focusRow = (row, selector) => {
      const node = [...main.querySelectorAll('.line')].find((n) => n.dataset.key === row.key);
      if (node && !node.hidden) $(selector, node)?.focus();
      else $('[data-filter][aria-pressed="true"]', main)?.focus();
    };

    // Show the room glyphs on the same slate backing as the controller.
    const pickIcon = (row, trigger) => {
      const overlay = el(`<div class="picker" role="dialog" aria-modal="true" aria-labelledby="picker-title">
        <div class="popup"><h2 id="picker-title">Icon for ${escapeHtml(row.name)}</h2>
          <p>This is the picture next to the room on the controller.</p>
          <div class="icon-grid">${data.icons.map((i) => `<button type="button" class="icon-choice" data-icon="${i.name}"
            aria-pressed="${i.name === row.icon}"><span class="swatch"><img src="${iconSrc(i.name)}" alt=""></span><span>${escapeHtml(i.label)}</span></button>`).join('')}</div>
          <div class="picker-actions">
            ${row.custom_icon ? '<button type="button" class="inline-button quiet" data-icon="">Match the room name</button>' : ''}
            <button type="button" class="inline-button quiet" data-close>Cancel</button></div>
        </div></div>`);
      overlay.addEventListener('click', (event) => {
        const choice = event.target.closest('[data-icon]');
        if (!choice) return;
        const icon = choice.dataset.icon;
        row.custom_icon = icon && icon !== guessIcon(row.name) ? icon : '';
        row.icon = icon || guessIcon(row.name);
        modal.close({ restoreFocus: false });
        render();
        focusRow(row, 'button.room-icon');
      });
      const modal = openModal(overlay, trigger,
        overlay.querySelector('[aria-pressed="true"]') || overlay.querySelector('.icon-choice'));
    };

    const startRename = (node, row) => {
      const original = row.custom_name;
      const alias = name => !name || name === row.source_name ? '' : name;
      const input = editInPlace($('.tile .name', node), { value: row.name, label: `Room name for ${row.source_name || row.name}`, maxlength: 30 }, (name) => {
        row.custom_name = name === null ? original : alias(name);
        if (name !== null) {
          row.name = row.custom_name || row.source_name || row.name;
          if (!row.custom_icon) row.icon = guessIcon(row.name);
        }
        render();
        focusRow(row, '[aria-label^="Rename"]');
      });
      input.addEventListener('input', () => { row.custom_name = alias(input.value.trim()); changed(); });
    };

    const changed = () => {
      if (!main.isConnected) return;
      const isDirty = saved() !== baseline;
      setDirty(isDirty);
      softkeys([
        isDirty ? { label: 'Undo changes', disabled: saving, run: async () => { setDirty(false); await show('speakers'); } } : null,
        isDirty ? null : { label: 'Refresh', disabled: saving, run: () => show('speakers') },
        { label: 'Save changes', disabled: saving || !isDirty, run: save },
      ]);
    };

    const save = async () => {
      if (saving) return;
      const parsedMax = parseMaxVolume(maxVolumeRaw);
      if (parsedMax === null) {
        toast('Check AirPlay settings', 'Maximum AirPlay volume must be a whole number between 1 and 100.', true);
        $('#airplay-max-volume', main)?.focus();
        return;
      }
      airplaySettings.max_volume = parsedMax;
      maxVolumeRaw = String(parsedMax);
      $('#airplay-max-volume', main).value = maxVolumeRaw;
      const submitted = saved();
      const before = JSON.parse(baseline), after = JSON.parse(submitted);
      const roomChange = before.library !== library || JSON.stringify(before.rows) !== JSON.stringify(after.rows);
      const airplay = changedFields(airplaySettings, before.airplaySettings);
      if (!roomChange && !Object.keys(airplay).length) { changed(); return; }
      if (roomChange && !data.revision) {
        toast('Refresh speakers', 'Reload the room list before changing which rooms are shown.', true);
        return;
      }
      ++saveGeneration;
      saving = true;
      changed();
      try {
        const result = roomChange ? await api('PUT', '/api/speakers', {
          source: data.source, revision: data.revision,
          rooms: rows.filter(r => r.shown).sort(byName).map(r =>
            ({ key: r.key, name: r.custom_name, icon: r.custom_icon, airplay: Boolean(r.airplay) })),
          ...(before.library !== library ? { library: library || null } : {}),
          ...(Object.keys(airplay).length ? { airplay_settings: airplay } : {}),
        }) : await api('PUT', '/api/airplay', airplay);
        if (!main.isConnected) return;
        if (roomChange) data.revision = result.revision;
        baseline = submitted;
        refreshStatus();
        toast('Saved', result.message);
      } finally {
        saving = false;
        changed();
      }
    };

    const draft = trackDraft(() => [data.source, data.revision, baseline], () => JSON.parse(saved()));
    if (draft) {
      const selected = new Map(draft.rows.map(([key, ...fields]) => [key, fields]));
      for (const row of rows) {
        row.shown = selected.has(row.key);
        if (!row.shown) continue;
        [row.custom_name, row.custom_icon, row.airplay] = selected.get(row.key);
        row.name = row.custom_name || row.source_name || row.name;
        row.icon = row.custom_icon || guessIcon(row.name);
      }
      ({ library, airplaySettings, maxVolumeRaw } = draft);
    }
    render();
    if (!main.isConnected) return;
    let refreshing = false;
    pollTimer = setInterval(async () => {
      if (refreshing || saving || document.hidden || current !== 'speakers' || !main.isConnected || dirty || main.contains(document.activeElement)) return;
      const generation = saveGeneration;
      refreshing = true;
      try {
        const fresh = await api('GET', '/api/speakers');
        if (generation !== saveGeneration || current !== 'speakers' || !main.isConnected || dirty ||
            main.contains(document.activeElement) || JSON.stringify(fresh) === JSON.stringify(data)) return;
        data = fresh;
        rows.splice(0, rows.length, ...data.speakers.map((speaker) => ({ ...speaker, airplay: Boolean(speaker.airplay) })));
        library = libraryChoice(data);
        airplaySettings = airplayDefaults(data.airplay);
        maxVolumeRaw = String(airplaySettings.max_volume);
        baseline = saved();
        render();
      } catch { /* retain the current list while the bridge changes networks */ }
      finally { refreshing = false; }
    }, 10000);
  },
};

// Controllers ------------------------------------------------------------------------------
const EVENT_TEXT = {
  associated: 'Connected to the bridge',
  resumed: 'Reconnected after the bridge restarted',
  'cr100-searching': 'Stopped hearing the bridge; the bridge is calling it back',
  'link-heard': 'Heard from it again',
  'link-silent': 'Quiet for 30 seconds (normal while idle)',
  'radio-lost': 'The bridge radio stopped; restarting it',
  'radio-reopened': 'The bridge radio is back',
  disassoc: 'Disconnected',
  deauth: 'Disconnected',
  'controller-added': 'Paired with the bridge',
  'controller-rekeyed': 'Paired again with a new key',
  'controller-key-confirmed': 'Using its new key',
  'controller-previous-key': 'Still using its old key; pair it again if this persists',
};
// The colour each link event takes on the timeline: the same dots as the status line.
const EVENT_TONE = {
  associated: 'good', resumed: 'good', 'link-heard': 'good', 'radio-reopened': 'good',
  'link-silent': 'idle', 'cr100-searching': 'wait', 'radio-lost': 'alert', disassoc: 'bad', deauth: 'bad',
  'controller-added': 'good', 'controller-rekeyed': 'good',
  'controller-key-confirmed': 'good', 'controller-previous-key': 'wait',
};

const shortDuration = (seconds) => {
  if (seconds == null) return 'Not known yet';
  const days = Math.floor(seconds / 86400), hours = Math.floor(seconds % 86400 / 3600), minutes = Math.floor(seconds % 3600 / 60);
  if (days) return `${days} d ${hours} h`;
  if (hours) return `${hours} h ${minutes} min`;
  return `${minutes} min`;
};
const shortClock = (epoch) => new Date(epoch * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

views.controllers = {
  title: 'Controllers',
  async open(main) {
    const firmwarePanels = new Map();
    const bootstrapPanels = new Map();
    const openLogs = new Set();
    let roster, maxNameLength;
    let renaming = false, renameDraft = null, roomsDraft = null, roomsScope = null;
    let importing = false;
    let reconnectPending = 0;
    let controllerDialogOpen = false;

    const remoteStatus = (ready, identity) => ready ? 'Controller is responding'
      : identity?.classification === 'custom' ? 'No recent remote response'
      : 'Requires RE100 firmware with remote control';

    const updateDevicesStatus = (data) => {
      const node = $('.smart-device-status', main);
      if (!node) return;
      const status = data.smart_devices;
      node.hidden = !status;
      if (!status) { node.replaceChildren(); return; }
      const live = status.connected && status.enabled !== false;
      const meta = [`${status.areas || 0} areas`, `${status.devices || 0} devices`];
      if (status.enabled === false) meta.push('Turned off');
      else if (!status.connected) meta.push('Not connected');
      node.innerHTML = `<div class="strip-head"><span class="dot ${live ? 'good' : 'bad'}"></span>
          <span class="strip-title">Home Assistant devices</span><span class="meta">${escapeHtml(meta.join(' · '))}</span></div>
        ${(status.rooms || []).length ? `<ul class="area-map" aria-label="Room to area">${status.rooms.map((room) =>
          `<li><span>${escapeHtml(room.room)}</span>${ARROW}<span class="${room.area ? '' : 'muted'}">${escapeHtml(room.area || 'No area')}</span></li>`).join('')}</ul>` : ''}`;
    };

    const render = (data) => {
      roster = data;
      main.innerHTML = '';
      main.append(el('<section class="panel smart-device-status" hidden></section>'));
      updateDevicesStatus(data);
      if (!data.radio_running) {
        main.append(el(`<div class="popup notice"><h3>Bridge radio is off</h3><p>Start the bridge on the Pi to connect controllers.</p></div>`));
      }
      if (data.speaker_health && !data.speaker_health.healthy) {
        main.append(el(`<div class="popup notice" role="status"><p>${escapeHtml(data.speaker_health.message)} <a href="#speakers">Check speakers</a></p></div>`));
      }
      const pairingRunning = Boolean(data.pairing?.running);
      const last = data.controllers.length === 1;
      const pairing = data.pairing || {};
      const pairState = pairing.running ? ['wait', 'Waiting up to 3 minutes. Leave the CR100 on “Connect to a Sonos Component”.']
        : !pairing.available ? ['bad', 'Pairing requires the installed bridge services on the Pi.']
        : pairing.failed ? ['alert', 'Pairing failed. Check the Pi’s service logs, then try again.']
        : !data.controllers.length ? ['idle', 'On a factory-reset CR100, press OK until you see “Connect to a Sonos Component”. Then select Pair controller.']
        : data.channel !== 1
          ? ['idle', 'While pairing, the bridge also listens on channel 1, which may cause some slowness.']
          : null;
      const channelChoices = [1, 6, 11].map((value) => `<option value="${value}" ${data.channel === value ? 'selected' : ''}>Channel ${value}${value === 1 ? ' (recommended)' : ''}</option>`).join('');
      main.append(el(`<div class="pair-start">
        <p>${data.controllers.length ? `${data.controllers.length} paired controller${last ? '' : 's'}` : 'No controllers paired yet'}</p>
        <button type="button" class="inline-button" id="pair-controller" ${!pairing.available || pairing.running ? 'disabled' : ''}>${pairing.running ? 'Pairing…' : ICONS.plus + (data.controllers.length ? 'Add controller' : 'Pair controller')}</button>
      </div>`));
      if (pairState) main.append(el(`<p role="status" class="pair-status ${pairState[0]}">${pairState[1]}</p>`));
      maxNameLength = data.max_name_length;
      data.controllers.forEach((c) => main.append(card(c, { pairingRunning, last })));

      main.append(el(`<h2 class="group-title">Pairing settings</h2>`), el(`<section class="popup pairing">
        <div class="pair-row"><h3>Household</h3><span class="pair-value">${escapeHtml(data.household || 'Not paired')}</span></div>
        <div class="pair-row"><h3 id="wireless-channel-title">Wireless channel</h3>
          ${data.household ? `<div class="radio-actions"><select id="radio-channel" aria-labelledby="wireless-channel-title" ${!pairing.available || pairing.running ? 'disabled' : ''}>
            ${data.channel == null ? '<option value="" selected disabled>Unknown</option>' : ''}${channelChoices}</select>
            <button type="button" class="inline-button quiet" id="radio-channel-save" disabled>Change channel</button></div>` : '<span class="pair-value">Unavailable</span>'}
        </div>
        <div class="pair-row">
          <div class="radio-actions">
            <button type="button" class="inline-button quiet" id="pairing-export" ${!data.controllers.length || pairing.running ? 'disabled' : ''}>Export pairing</button>
            <span class="file-pick"><label><input type="file" id="pairing-import" accept="application/json,.json" ${pairing.running ? 'disabled' : ''}><span class="inline-button quiet">Import pairing…</span></label></span>
          </div></div>
      </section>`));
      $('#pair-controller', main).addEventListener('click', async (event) => {
        event.currentTarget.disabled = true;
        try {
          await api('POST', '/api/controllers/pair', {});
          toast('Pairing started', 'Leave the CR100 on “Connect to a Sonos Component”.');
        } catch (error) {
          toast('Pairing could not start', error.message, true);
        }
        await refresh();
      });
      const channelSelect = $('#radio-channel', main), channelSave = $('#radio-channel-save', main);
      channelSelect?.addEventListener('change', () => { channelSave.disabled = Number(channelSelect.value) === data.channel; });
      channelSave?.addEventListener('click', async () => {
        const channel = Number(channelSelect.value);
        if (!confirm(`Move the bridge to channel ${channel}? The radio restarts, and each controller reconnects on the new channel. A sleeping controller reconnects when you wake it.`)) return;
        channelSave.disabled = true;
        try {
          const result = await api('PUT', '/api/controllers/channel', { channel });
          toast(result.changed ? 'Channel changed' : 'Channel unchanged', result.message);
        } catch (error) {
          toast('Channel not changed', error.message, true);
        }
        await refresh();
      });
      $('#pairing-export', main).addEventListener('click', async () => {
        try {
          downloadJson('cr100-pairing.json', await api('POST', '/api/controllers/pairing/export', {}));
        } catch (error) {
          toast('Export failed', error.message, true);
        }
      });
      $('#pairing-import', main).addEventListener('change', async (event) => {
        const input = event.currentTarget;
        const file = input.files[0];
        input.value = '';
        if (!file) return;
        let parsed;
        try {
          parsed = JSON.parse(await file.text());
        } catch {
          toast('Import failed', 'Choose a valid JSON pairing file.', true);
          return;
        }
        const incoming = parsed && typeof parsed === 'object' && typeof parsed.household === 'string' ? parsed.household : null;
        const message = !data.household
          ? `Import pairing${incoming ? ` for ${incoming}` : ''} onto this bridge?`
          : incoming && incoming === data.household
            ? `Import pairing for ${incoming}? Its controllers are merged into this household.`
            : `Replace this bridge’s pairing (${data.household}) with ${incoming || 'the imported household'}? Your speakers and room settings stay untouched.`;
        if (!confirm(message)) return;
        importing = true;
        try {
          const result = await api('POST', '/api/controllers/pairing/import', { data: parsed });
          toast('Pairing imported', result.message);
          await refresh();
        } catch (error) {
          toast('Import failed', error.message, true);
        } finally {
          importing = false;
        }
      });
    };

    // A strip of the controller's recent link events, oldest on the left and now on the right.
    const linkStrip = (c) => {
      const events = (c.events || []).filter((e) => Number.isFinite(e.time));
      if (!events.length) return null;
      const now = Date.now() / 1000;
      const start = Math.min(...events.map((e) => e.time));
      const span = Math.max(60, now - start);
      const latest = events[events.length - 1];
      const text = (e) => EVENT_TEXT[e.event] || e.event;
      const node = el(`<figure class="link-strip">
        <figcaption><span class="strip-title">Link</span><span class="meta">Latest ${escapeHtml(shortClock(latest.time))}: ${escapeHtml(text(latest))}</span></figcaption>
        <div class="track" role="img" aria-label="${events.length} link events since ${escapeHtml(shortClock(start))}. Latest: ${escapeHtml(text(latest))}"></div>
        <div class="ticks" aria-hidden="true"><span>${escapeHtml(shortClock(start))}</span><span>Now</span></div>
        <details class="event-log"${openLogs.has(c.mac) ? ' open' : ''}><summary>${CHEVRON}All ${events.length} events</summary>
          <ul class="timeline">${events.slice().reverse().map((e) =>
            `<li><span class="dot ${EVENT_TONE[e.event] || 'bad'}"></span><time>${clock(e.time)}</time><span>${escapeHtml(text(e))}</span></li>`).join('')}</ul></details>
      </figure>`);
      $('.track', node).innerHTML = `<svg class="rail" aria-hidden="true">${events.map(e => {
        const position = Math.min(100, Math.max(0, (e.time - start) / span * 100));
        return `<circle class="mark ${EVENT_TONE[e.event] || 'bad'}" cx="${position}%" cy="50%" r="6"><title>${escapeHtml(clock(e.time) + ' · ' + text(e))}</title></circle>`;
      }).join('')}</svg>`;
      $('.event-log', node).addEventListener('toggle', (event) => {
        if (event.currentTarget.open) openLogs.add(c.mac); else openLogs.delete(c.mac);
      });
      return node;
    };

    const card = (c, { pairingRunning = false, last = false } = {}) => {
      const dot = { connected: 'good', dozing: 'idle', searching: 'wait' }[c.status] || 'bad';
      const awake = ['connected', 'dozing'].includes(c.status);
      const signal = c.signal != null && awake
        ? levelBar(c.signal, 4, `Signal ${c.signal} of 4`)
        : '<span class="value muted">–</span>';
      const node = el(`<section class="controller">
        <div class="line">
          <div class="tile">${ICONS.controller}<span class="name">${escapeHtml(c.name)}</span></div>
          <div class="row"><div class="what"><div class="main"><span class="dot ${dot}"></span>${escapeHtml(c.status_label)}</div>
            <div class="sub">${c.last_heard_s == null ? 'No contact yet' : 'Last heard ' + escapeHtml(ago(c.last_heard_s))}${c.status === 'dozing' ? ' · The controller sleeps while idle' : ''}</div></div>
            <div class="tools"><button type="button" class="mini rename-controller" title="Rename" aria-label="Rename ${escapeHtml(c.name)}">${ICONS.pencil}</button></div></div>
        </div>
        <div class="popup controller-body">
          <div class="vitals">
            <div class="vital"><span class="label">Signal</span>${signal}</div>
            <div class="vital"><span class="label">Drops, last hour</span><span class="value">${escapeHtml(c.drops_last_hour ?? '–')}</span></div>
            <div class="vital"><span class="label">Running for</span><span class="value">${escapeHtml(c.uptime_s != null ? shortDuration(c.uptime_s) : '–')}</span></div>
          </div>
          <dl class="meta-grid">
            <div><dt>Address</dt><dd>${escapeHtml(c.ip || 'Not known yet')}</dd></div>
            <div><dt>Wi‑Fi address</dt><dd>${escapeHtml(c.mac)}</dd></div>
            <div><dt>Battery</dt><dd>${Number.isFinite(c.battery_percent) ? escapeHtml(c.battery_percent) + '%' : 'Not reported'}</dd></div>
            <div><dt>Details from</dt><dd>${c.details_at ? escapeHtml(clock(c.details_at)) : 'Once connected'}</dd></div>
          </dl>
          <div class="settings-list">
            <div class="setting"><span class="what"><span class="main">Remote control</span>
              <span class="sub">${remoteStatus(c.remote_ready, c.firmware_identity)}</span></span>
              <button type="button" class="inline-button quiet remote-controller">Open</button></div>
            <div class="setting"><span class="what"><span class="main">Rooms shown</span>
              <span class="sub">${c.visible_components == null ? 'All available rooms' : 'Custom selection'}</span></span>
              <button type="button" class="inline-button quiet choose-rooms" aria-label="Choose rooms for ${escapeHtml(c.name)}">Choose rooms</button></div>
            <label class="setting check"><span class="what"><span class="main">Reconnect automatically</span>
              <span class="sub">Retry when this controller loses its radio link.</span></span>
              <input type="checkbox" class="reconnect" ${c.auto_reconnect !== false ? 'checked' : ''} aria-label="Reconnect ${escapeHtml(c.name)} automatically"><span class="box"></span></label>
            <div class="setting"><span class="what"><span class="main">Forget this controller</span>
              <span class="sub">Removes it and its settings from the bridge. Pair it again to bring it back.</span></span>
              <button type="button" class="inline-button quiet danger forget-controller" ${pairingRunning ? 'disabled' : ''}>Forget</button></div>
          </div>
        </div></section>`);
      node.dataset.mac = c.mac;
      const strip = linkStrip(c);
      if (strip) $('.vitals', node).after(strip);

      $('.rename-controller', node).addEventListener('click', () => startRename(node, c));
      $('.remote-controller', node).addEventListener('click', async (event) => {
        const trigger = event.currentTarget;
        trigger.disabled = true;
        try {
          const data = await api('GET', `/api/controllers/${c.mac}/remote`);
          if (main.isConnected) openRemote(data, trigger);
        }
        catch (error) { toast('Remote control unavailable', error.message, true); }
        finally { trigger.disabled = false; }
      });
      $('.choose-rooms', node).addEventListener('click', async (event) => {
        if (controllerDialogOpen) return;
        const trigger = event.currentTarget;
        trigger.disabled = true;
        controllerDialogOpen = true;
        try {
          const data = await api('GET', `/api/controllers/${c.mac}/components`);
          if (data.controller.mac !== c.mac) throw new Error('The controller changed. Choose it again.');
          if (trigger.isConnected) chooseRooms(data, trigger);
        } catch (error) {
          controllerDialogOpen = false;
          toast('Room selection unavailable', error.message, true);
        }
        finally { trigger.disabled = false; }
      });
      $('.reconnect', node).addEventListener('change', async ({ currentTarget: input }) => {
        reconnectPending++;
        input.disabled = true;
        try {
          const result = await api('PUT', `/api/controllers/${c.mac}/reconnect`, { enabled: input.checked });
          input.checked = result.auto_reconnect;
          toast('Reconnect settings saved', result.message);
        } catch (error) {
          input.checked = !input.checked;
          toast('Reconnect setting unchanged', error.message, true);
        } finally {
          reconnectPending--;
          input.disabled = false;
        }
      });
      $('.forget-controller', node).addEventListener('click', async (event) => {
        const effect = last
          ? 'This is the last controller: the bridge goes back to having none paired, as when it was installed.'
          : 'The other controllers are not affected.';
        if (!confirm(`Forget ${c.name}? The bridge stops answering it within a few seconds and removes its settings. ${effect} To use it again, pair it again.`)) return;
        event.currentTarget.disabled = true;
        try {
          const result = await api('POST', `/api/controllers/${c.mac}/forget`, {});
          firmwarePanels.delete(c.mac);
          bootstrapPanels.delete(c.mac);
          toast('Controller forgotten', result.message);
        } catch (error) {
          toast('Not forgotten', error.message, true);
        }
        await refresh();
      });
      // One Firmware row: upload an update, or start the guided custom install on a stock CR100.
      if (!bootstrapPanels.has(c.mac)) bootstrapPanels.set(c.mac, bootstrapPanel(c));
      const bootstrap = bootstrapPanels.get(c.mac);
      if (!firmwarePanels.has(c.mac)) firmwarePanels.set(c.mac, firmwarePanel(c, bootstrap));
      const firmware = firmwarePanels.get(c.mac);
      $('.forget-controller', node).closest('.setting').before(firmware.node);
      bootstrap.update(c.bootstrap, c.bootstrap_error, c.firmware_identity, c.default_cfw);
      firmware.update(c.update, c.firmware, c.firmware_identity, c.update_prompt_ready, c.default_cfw);
      return node;
    };

    // Rename in place, as the Speakers page does, instead of a browser prompt.
    const startRename = (node, c) => {
      if (renaming) return;
      renaming = true;
      const options = { value: c.name, label: `Name for ${c.name}`, maxlength: 30 };
      if (maxNameLength) options.maxlength = maxNameLength;
      const input = editInPlace($('.tile .name', node), options, async (value) => {
        if (value) {
          input.disabled = true;
          try { await api('PUT', `/api/controllers/${c.mac}`, { name: value }); toast('Renamed', `This controller is now ${value}.`); }
          catch (error) { toast('Not renamed', error.message, true); }
        }
        if (!main.isConnected) return;
        renaming = false;
        renameDraft = null;
        setDirty(!!roomsDraft);
        await refresh();
        main.querySelector(`.controller[data-mac="${c.mac}"] .rename-controller`)?.focus();
      });
      if (renameDraft) input.value = renameDraft.name;
      input.addEventListener('input', () => {
        renameDraft = input.value === c.name ? null : { mac: c.mac, name: input.value };
        setDirty(!!renameDraft);
      });
    };

    // Choosing a .upd file uploads it and offers it to the controller in one go; the CR100
    // asks for confirmation itself in Online Updates. Unsigned firmware asks here first.
    const FIRMWARE_ACTIVE = ['armed', 'downloading', 'installing', 'started'];
    const firmwarePanel = (controller, bootstrap) => {
      const node = el(`<div class="firmware-entry">
        <div class="setting"><span class="what"><span class="main">Firmware</span><span class="sub firmware-summary"></span></span>
          <span class="firmware-tools">
            <button type="button" class="inline-button firmware-latest" hidden>Update firmware</button>
            <button type="button" class="inline-button quiet firmware-bridge-package" hidden>Use firmware on bridge</button>
            <span class="file-pick"><label><input type="file" class="firmware-file" accept=".upd,application/octet-stream" aria-label="Upload a controller firmware .upd file"><span class="inline-button quiet">Upload .upd</span></label></span>
          </span></div>
        <div class="firmware-state" hidden>
          <div class="firmware-progress" hidden><span class="level" role="progressbar" aria-label="Firmware upload progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">${'<i></i>'.repeat(10)}</span></div>
          <p class="firmware-status" role="status" aria-live="polite"></p>
          <p class="withdrawal-warning" role="alert"></p>
          <p class="firmware-error error" role="alert"></p>
          <div class="firmware-actions"><button type="button" class="inline-button firmware-offer" hidden>Offer to controller</button>
            <button type="button" class="inline-button firmware-prompt" hidden>Show update prompt</button>
            <button type="button" class="inline-button quiet firmware-cancel" hidden>Cancel update</button></div>
        </div></div>`);
      $('.firmware-tools', node).append(bootstrap.node);
      const input = $('.firmware-file', node), latestButton = $('.firmware-latest', node), bridgePackage = $('.firmware-bridge-package', node);
      const offerButton = $('.firmware-offer', node), cancel = $('.firmware-cancel', node);
      const showPrompt = $('.firmware-prompt', node);
      const progress = $('.firmware-progress', node), status = $('.firmware-status', node), error = $('.firmware-error', node);
      let firmware = {}, currentVersion = controller.firmware, currentIdentity = controller.firmware_identity;
      let latestCatalog = controller.default_cfw || { available: false };
      let busy = false, notice = '', failure = '';
      let promptReady = controller.update_prompt_ready;
      const endpoint = `/api/controllers/${controller.mac}/firmware`;
      const kindOf = (f) => ['official', 'custom', 'unverified'].includes(f.firmware_kind) ? f.firmware_kind :
        f.signature_valid === true ? 'official' : f.cfw_build_id ? 'custom' : f.signature_valid === false ? 'unverified' : null;
      const labelOf = (f) => {
        const kind = kindOf(f);
        if (kind === 'custom') return `${f.cfw_release || 'Custom firmware'} (${f.version})`;
        if (kind === 'official') return `Sonos ${f.version}`;
        if (kind === 'unverified') return `Unsigned firmware ${f.version}`;
        return f.version || 'The firmware';
      };
      const update = function (fresh, current, identity, canPrompt, freshCatalog) {
        if (arguments.length > 3) promptReady = canPrompt;
        if (arguments.length > 4 && freshCatalog) latestCatalog = freshCatalog;
        if (fresh) {
          if (['selection_id', 'sha256', 'version', 'status', 'phase'].some(key => fresh[key] !== firmware[key])) {
            notice = failure = '';
          }
          firmware = fresh;
        }
        if (arguments.length > 1) currentVersion = current || '';
        if (arguments.length > 2) currentIdentity = identity;
        const state = firmware.status || 'none';
        const label = labelOf(firmware);
        const active = FIRMWARE_ACTIVE.includes(state);
        const inProgress = active && state !== 'armed';

        // What the CR100 runs now, then whatever is under way.
        const customLabel = currentIdentity?.release || 'Custom firmware';
        const installed = currentIdentity?.classification === 'custom'
          ? (currentIdentity.fresh === false ? `Last seen running ${customLabel}` : customLabel)
          : currentIdentity?.classification === 'stock' ? 'Stock assumed' : '';
        const underWay = { armed: 'Update offered', downloading: 'Downloading update', installing: 'Installing update',
          started: 'Installing update', staged: 'Update uploaded', ready: 'Update uploaded' }[state] || bootstrap.summary();
        $('.firmware-summary', node).textContent =
          [currentIdentity?.version || currentVersion || 'Version not known yet', installed, underWay].filter(Boolean).join(' · ');

        const normalized = { '4.3': '24.1-75101', '4.3.2': '25.2-50130' }[currentVersion] || currentVersion;
        const sameVersion = Boolean(firmware.version) && normalized === firmware.version;
        const message = {
          staged: `${label} is uploaded but not offered to the controller yet.`,
          ready: `${label} is uploaded but not offered to the controller yet.`,
          armed: `${label} is ready. ${promptReady
            ? 'Show the update prompt, then confirm on the CR100.'
            : 'On the CR100, open System Settings → Online Updates to install it.'}${sameVersion
            ? ' The controller already runs this version, so its updater may skip it.' : ''}`,
          downloading: `Installing ${label}. Keep the controller docked and follow its screen.`,
          installing: `Installing ${label}. Keep the controller docked and follow its screen.`,
          started: `Installing ${label}. Keep the controller docked and follow its screen.`,
          completed: `Updated to ${label}.`, complete: `Updated to ${label}.`,
          cancelled: firmware.download_started_at != null
            ? 'Update tracking cancelled. Keep the controller docked if it is still updating.' : '',
          failed: 'The update did not finish. Upload the firmware again to retry.',
          expired: `The offer for ${label} expired. Upload it again to retry.`,
        }[state] || '';
        if (!busy) status.textContent = notice || message;
        error.textContent = failure || (state === 'failed' ? firmware.last_error || '' : '');

        const withdrawn = firmware.withdrawal_warning && ['staged', 'ready', 'armed'].includes(state);
        $('.withdrawal-warning', node).textContent = withdrawn ? firmware.withdrawal_warning : '';
        offerButton.textContent = withdrawn ? 'Offer anyway' : 'Offer to controller';
        input.disabled = busy || inProgress;
        const canInstallLatest = Boolean(latestCatalog?.available) && currentIdentity?.classification === 'custom' && !active;
        const latestRelease = latestCatalog?.cfw_release || 'latest';
        const onLatest = Boolean(latestCatalog?.cfw_release) && currentIdentity?.release === latestCatalog.cfw_release;
        latestButton.hidden = !canInstallLatest;
        latestButton.disabled = busy || inProgress;
        latestButton.classList.toggle('quiet', onLatest);
        latestButton.textContent = onLatest ? `Reinstall ${latestRelease}` : `Update to ${latestRelease}`;
        bridgePackage.hidden = !controller.bridge_firmware_available;
        bridgePackage.disabled = busy || inProgress;
        offerButton.hidden = firmware.requires_upload || !['staged', 'ready'].includes(state);
        const needsReview = !firmware.selection_id || !firmware.sha256;
        offerButton.disabled = busy || needsReview;
        showPrompt.hidden = state !== 'armed' || !promptReady;
        showPrompt.disabled = busy || needsReview;
        cancel.hidden = !['staged', 'ready', 'armed', 'downloading'].includes(state);
        cancel.disabled = busy || needsReview;
        cancel.textContent = { armed: 'Cancel update', downloading: 'Cancel tracking' }[state] || 'Discard';
        bootstrap.node.hidden = bootstrap.hidden() || (active && bootstrap.idle());
        $('.firmware-state', node).hidden = !(busy || status.textContent || error.textContent);
      };
      const perform = async (message, operation) => {
        if (busy) return;
        refresh.pending = null;
        busy = true; notice = ''; failure = ''; status.textContent = message; update();
        try {
          const result = await operation();
          if (!main.isConnected) return;
          update(result.firmware, result.current_version, result.firmware_identity, result.update_prompt_ready, result.default_cfw);
          return result.firmware;
        } catch (problem) {
          failure = problem.message;
        } finally {
          busy = false; progress.hidden = true; update();
        }
      };
      const selection = ({ selection_id, sha256 }) => ({ selection_id, sha256 });
      // Offer what was just uploaded. Unsigned firmware, or custom firmware for a CR100 that
      // still looks stock, asks first; declining discards the upload.
      const offer = async (reviewed) => {
        if (busy || !reviewed?.selection_id || !reviewed.sha256 || !['staged', 'ready'].includes(reviewed.status)) return;
        const target = selection(reviewed);
        const reasons = [];
        if (reviewed.signature_valid === false) reasons.push(reviewed.signature_warning ||
          'The bridge cannot verify this file as Sonos firmware or a known custom release.');
        if (kindOf(reviewed) === 'custom' && currentIdentity?.classification === 'stock') reasons.push(
          'This CR100 looks like stock firmware, which only accepts Sonos-signed updates. For a first custom install, use Install custom firmware instead.');
        if (reasons.length && !confirm(`${reasons.join('\n\n')}\n\nOffer ${labelOf(reviewed)} to ${controller.name} anyway?`)) {
          const discarded = await perform('Discarding the upload…', () => api('POST', endpoint + '/cancel', target));
          if (discarded?.status === 'cancelled') {
            notice = 'Not offered. The upload was discarded.'; update();
          }
          return;
        }
        await perform('Offering the update to the controller…', () => api('POST', endpoint + '/install',
          { ...target, force: false, allow_unverified: reviewed.signature_valid === false }));
      };
      input.addEventListener('change', async () => {
        const file = input.files[0];
        input.value = '';
        if (!file || busy) return;
        if (file.size > 16 * 1024 * 1024) { notice = ''; failure = 'Firmware files must be at most 16 MiB.'; update(); return; }
        progress.hidden = false; setUploadProgress(progress, 0);
        const uploaded = await perform('Uploading firmware…', () => uploadControllerFirmware(controller.mac, file, (percent) => {
          setUploadProgress(progress, percent);
          status.textContent = percent === 100 ? 'Checking the firmware signature and version…' : `Uploading firmware… ${percent}%`;
        }));
        if (uploaded && !uploaded.withdrawal_warning) await offer(uploaded);
      });
      latestButton.addEventListener('click', async () => {
        const label = latestCatalog?.cfw_release || 'latest firmware';
        const verb = latestCatalog?.cached ? `Staging ${label}…` : `Downloading and verifying ${label}…`;
        const staged = await perform(verb, () => api('POST', endpoint + '/latest', {}));
        if (staged && !staged.withdrawal_warning) await offer(staged);
      });
      bridgePackage.addEventListener('click', async () => {
        const staged = await perform('Checking the firmware on the bridge…', () => api('POST', endpoint + '/bridge-package', {}));
        if (staged && !staged.withdrawal_warning) await offer(staged);
      });
      offerButton.addEventListener('click', () => offer(firmware));
      showPrompt.addEventListener('click', async () => {
        const target = selection(firmware);
        const result = await perform('Opening the update prompt…', () => api('POST', endpoint + '/prompt', target));
        if (result?.status === 'armed' && result.selection_id === target.selection_id && result.sha256 === target.sha256) {
          notice = 'Update prompt opened on the CR100.'; update();
        }
      });
      cancel.addEventListener('click', () => {
        const target = selection(firmware);
        return perform('Cancelling…', () => api('POST', endpoint + '/cancel', target));
      });
      return { node, update, isBusy: () => busy };
    };

    const BOOTSTRAP_LABELS = {
      none: 'No custom firmware staged', staged: 'Package uploaded', preparing: 'Preparing the controller',
      await_now_playing: 'Waiting for Now Playing confirmation', triggering: 'Processing album art',
      root_ready: 'Controller access established', preflight: 'Checking the flash destination',
      await_flash_confirmation: 'Ready for flash confirmation', installing: 'Installing custom firmware',
      verifying: 'Checking the installation', completed: 'Installation complete',
      failed: 'Installation stopped', cancelled: 'Installation cancelled', uncertain: 'Installation outcome uncertain',
    };

    const IDLE_BOOTSTRAP = ['none', 'staged', 'failed', 'cancelled', 'completed'];
    const bootstrapPanel = (controller) => {
      const node = el(`<button type="button" class="inline-button install-open" aria-haspopup="dialog">Install custom firmware</button>`);
      const overlay = el(`<div class="picker install-overlay" role="dialog" aria-modal="true" aria-labelledby="install-title" aria-describedby="install-intro">
        <section class="popup install-dialog">
          <header class="install-header"><div><p class="install-eyebrow">CR100 setup</p><h2 id="install-title">Install custom firmware</h2>
            <p id="install-intro">For a stock CR100 on firmware 4.3.2.</p></div>
            <button type="button" class="install-close" aria-label="Close installation guide" data-close>×</button></header>
          <div class="install-meter"><span class="install-step-count"></span><ol aria-label="Installation steps">
            <li>Package</li><li>Controller</li><li>Install</li></ol></div>
          <div class="install-content"><div class="install-copy"><h3 class="install-stage-title" tabindex="-1"></h3>
            <p class="install-instruction"></p>
            <div class="install-default-package" hidden><span>Latest stable release</span><strong class="install-default-name"></strong><span class="install-default-size"></span></div>
            <div class="install-file-section" hidden><div class="bootstrap-pick file-pick"><label><input type="file" class="bootstrap-package" accept=".upd,application/octet-stream"><span class="inline-button quiet">Choose .upd package</span></label><span class="bootstrap-package-name file-name">No package chosen</span></div>
              <details class="install-key-options"><summary>Use a different public key</summary><div class="bootstrap-pick file-pick"><label><input type="file" class="bootstrap-key" accept=".pub,application/octet-stream"><span class="inline-button quiet">Choose .pub key</span></label><span class="bootstrap-key-name file-name">Bundled development key</span></div></details>
              <div class="bootstrap-progress" hidden><span class="level" role="progressbar" aria-label="Custom firmware upload progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">${'<i></i>'.repeat(10)}</span></div></div>
            <button type="button" class="install-change-package" hidden>Use another .upd package</button>
            <div class="bootstrap-identity" hidden><dl class="meta-grid"><div><dt>Package</dt><dd class="bootstrap-filename"></dd></div><div class="bootstrap-version-row" hidden><dt>Firmware version</dt><dd class="bootstrap-version"></dd></div><div><dt>SHA-256</dt><dd class="bootstrap-sha hash"></dd></div><div class="bootstrap-key-row" hidden><dt>Public key SHA-256</dt><dd class="bootstrap-key-sha hash"></dd></div></dl></div>
            <div class="bootstrap-destination" hidden><p>Flash destination</p><dl class="meta-grid"><div><dt>Controller</dt><dd class="bootstrap-controller"></dd></div><div><dt>Firmware bank</dt><dd class="bootstrap-bank"></dd></div><div><dt>Generation</dt><dd class="bootstrap-generation"></dd></div></dl></div>
            <label class="check install-review" hidden><input type="checkbox" class="bootstrap-reviewed"><span class="box"></span><span>I checked this package and flash destination.</span></label>
            <p class="withdrawal-warning" role="alert"></p>
            <p class="bootstrap-error error" role="alert"></p></div>
            <figure class="install-figure"><div class="install-device"><div class="install-screen"><img class="install-image" alt=""><span class="install-image-fallback" hidden>Controller screen example unavailable</span></div><div class="install-device-controls" aria-hidden="true"><i></i><i></i><i></i></div></div><figcaption class="install-caption"></figcaption></figure></div>
          <footer class="install-footer"><p class="bootstrap-status" role="status" aria-live="polite"></p>
            <div class="install-actions"><button type="button" class="inline-button quiet bootstrap-cancel" hidden>Cancel installation</button>
              <button type="button" class="inline-button bootstrap-default" hidden>Use latest firmware</button>
              <button type="button" class="inline-button bootstrap-upload" hidden>Upload package</button>
              <button type="button" class="inline-button bootstrap-start" hidden>Prepare controller</button>
              <button type="button" class="inline-button bootstrap-screen" hidden>I am on Now Playing</button>
              <button type="button" class="inline-button bootstrap-flash" hidden>Confirm flash</button>
              <button type="button" class="inline-button install-done" hidden>Done</button></div></footer>
        </section></div>`);
      const packageInput = $('.bootstrap-package', overlay), keyInput = $('.bootstrap-key', overlay);
      const stageDefault = $('.bootstrap-default', overlay), upload = $('.bootstrap-upload', overlay);
      const start = $('.bootstrap-start', overlay);
      const screen = $('.bootstrap-screen', overlay), flash = $('.bootstrap-flash', overlay);
      const cancel = $('.bootstrap-cancel', overlay), done = $('.install-done', overlay);
      const progress = $('.bootstrap-progress', overlay), status = $('.bootstrap-status', overlay);
      const error = $('.bootstrap-error', overlay), reviewed = $('.bootstrap-reviewed', overlay);
      const changePackage = $('.install-change-package', overlay), fileSection = $('.install-file-section', overlay);
      const defaultCard = $('.install-default-package', overlay);
      const image = $('.install-image', overlay), imageFallback = $('.install-image-fallback', overlay);
      const endpoint = `/api/controllers/${controller.mac}/bootstrap`;
      let snapshot = { status: 'none' }, identity, defaultCandidate = { available: false };
      let busy = false, notice = '', replacing = false, summary = '', customAlready = false;
      let screenConfirmed = false, flashConfirmed = false, reviewedDestination = '', shownImage = '';
      let modal;

      const stageView = (state) => {
        if (identity?.classification === 'custom' && ['none', 'staged', 'failed', 'cancelled', 'completed'].includes(state))
          return { step: 3, title: 'Custom firmware is installed',
            text: `The bridge detected ${identity.release || 'custom firmware'} on this controller. Upload later releases from the Firmware row, or use Online Updates on the CR100.`,
            art: null, caption: '' };
        if (snapshot.recovery_required) return { step: 2, title: 'Controller recovery needed',
          text: 'The bridge needs the controller to recover before another attempt. Check the status below.',
          art: 'rooms', caption: 'CR100 Rooms screen' };
        switch (state) {
          case 'none': case 'cancelled': return { step: 0, title: 'Choose a firmware package',
            text: defaultCandidate.available ? 'Use the latest release from the signed firmware catalog or choose your own .upd file.' :
              'Select a custom firmware .upd package for this controller. A different public key is optional.',
            art: 'rooms', caption: 'The installation room will appear after preparation' };
          case 'staged': return { step: 1, title: 'Prepare the controller',
            text: 'Keep the CR100 awake. The bridge will temporarily show only the Install firmware room.',
            art: 'rooms', caption: 'On your CR100 · Rooms' };
          case 'preparing': return { step: 1, title: 'Preparing the controller',
            text: 'Wait for Install firmware to appear in the Rooms list.',
            art: 'rooms', caption: 'On your CR100 · Rooms' };
          case 'await_now_playing': return { step: 1, title: 'Open Now Playing',
            text: 'On the CR100, open Install firmware from Rooms and enter its Now Playing screen. Confirm here only after that screen is open.',
            art: 'now-playing', caption: 'On your CR100 · Now Playing' };
          case 'triggering': case 'root_ready': case 'preflight': return { step: 2, title: 'Checking the controller',
            text: 'The bridge has sent the album art and is checking temporary controller access. The CR100 screen may pause briefly.',
            art: 'now-playing', caption: 'The Now Playing screen may pause during this step' };
          case 'await_flash_confirmation': return { step: 2, title: 'Review and confirm',
            text: 'Check the package and flash destination below. Confirming runs the controller upgrade; the controller may restart.',
            art: null, caption: '' };
          case 'installing': case 'verifying': return { step: 2, title: 'Installing custom firmware',
            text: 'Leave the controller powered on while the bridge checks the result. Its screen may go blank or restart.',
            art: 'now-playing', caption: 'The screen may pause, go blank, or restart' };
          case 'completed': return { step: 0, title: 'Previous install recorded',
            text: 'The bridge assumes stock when it has no fresh custom firmware report. If custom firmware still runs, use Online Updates on the CR100. If you restored original stock 4.3.2, you can install custom firmware here.',
            art: 'rooms', caption: 'The installation room will appear after preparation' };
          case 'failed': return snapshot.sha256 ? { step: 1, title: 'Installation stopped',
            text: 'The temporary room did not become ready. If this controller already runs custom firmware, use Online Updates on the CR100. Retry this setup only on original stock 4.3.2.',
            art: 'rooms', caption: 'On your CR100 · Rooms' } : { step: 0, title: 'Choose a firmware package',
            text: 'The previous attempt stopped. Choose a package to try again.',
            art: 'rooms', caption: 'On your CR100 · Rooms' };
          case 'uncertain': return { step: 2, title: 'Check the controller',
            text: 'The bridge could not confirm the installation result. Check the controller screen and firmware information.',
            art: null, caption: '' };
          default: return { step: 0, title: 'Install custom firmware', text: 'Check the status below.',
            art: 'rooms', caption: 'On your CR100 · Rooms' };
        }
      };
      const update = (fresh, fetchError, freshIdentity, freshDefault) => {
        if (fresh) {
          if (fresh.status !== snapshot.status) notice = '';
          snapshot = fresh;
        }
        if (freshIdentity) identity = freshIdentity;
        if (freshDefault) defaultCandidate = freshDefault;
        const state = snapshot.status || 'none';
        customAlready = identity?.classification === 'custom' &&
          ['none', 'staged', 'failed', 'cancelled', 'completed'].includes(state);
        node.textContent = IDLE_BOOTSTRAP.includes(state) ? 'Install custom firmware' : 'Continue custom install';
        $('#install-intro', overlay).textContent = customAlready
          ? `${identity.release || 'Custom firmware'} detected on this controller.` : 'For a stock CR100 on firmware 4.3.2.';
        if (state !== 'await_now_playing') screenConfirmed = false;
        if (state !== 'await_flash_confirmation') flashConfirmed = false;
        summary = ['none', 'cancelled', 'completed'].includes(state) ? ''
          : state === 'staged' ? 'Custom install ready to prepare'
          : state === 'failed' ? 'Custom install stopped' : BOOTSTRAP_LABELS[state] || state;
        const selectedFile = packageInput.files[0];
        const canStage = !customAlready && !snapshot.recovery_required && ['none', 'staged', 'failed', 'cancelled', 'completed'].includes(state);
        const needsPackage = ['none', 'cancelled', 'completed'].includes(state) || (state === 'failed' && !snapshot.sha256);
        const showPicker = canStage && (replacing || !!selectedFile || (needsPackage && !defaultCandidate.available));
        fileSection.hidden = !showPicker;
        defaultCard.hidden = !canStage || !defaultCandidate.available || !needsPackage || showPicker;
        $('.install-default-name', overlay).textContent = defaultCandidate.cfw_release
          ? `${defaultCandidate.cfw_release} custom firmware`
          : defaultCandidate.filename || 'Latest RE100 firmware';
        $('.install-default-size', overlay).textContent = defaultCandidate.bytes ?
          `${(defaultCandidate.bytes / 1024 / 1024).toFixed(1)} MiB` : '';
        changePackage.hidden = !canStage || showPicker;
        $('.bootstrap-package-name', overlay).textContent = selectedFile?.name || 'No package chosen';
        $('.bootstrap-key-name', overlay).textContent = keyInput.files[0]?.name || 'Bundled development key';
        packageInput.disabled = keyInput.disabled = busy || !canStage;
        stageDefault.hidden = defaultCard.hidden;
        stageDefault.textContent = defaultCandidate.cached
          ? `Use ${defaultCandidate.cfw_release || 'latest firmware'}`
          : `Download & use ${defaultCandidate.cfw_release || 'latest'}`;
        stageDefault.disabled = busy;
        upload.hidden = !showPicker;
        upload.disabled = busy || !selectedFile;
        start.hidden = customAlready || !['staged', 'failed'].includes(state) || !snapshot.sha256 || showPicker;
        start.disabled = busy || !!snapshot.recovery_required || !!snapshot.requires_upload;
        start.textContent = state === 'failed' ? 'Try preparation again' : 'Prepare controller';
        screen.hidden = state !== 'await_now_playing'; screen.disabled = busy || screenConfirmed;
        screen.textContent = screenConfirmed ? 'Now Playing confirmed' : 'I am on Now Playing';
        const hasDestination = Number.isInteger(snapshot.destination_bank) && Number.isInteger(snapshot.destination_generation);
        const destinationId = `${snapshot.sha256}:${snapshot.destination_bank}:${snapshot.destination_generation}`;
        if (state !== 'await_flash_confirmation') { reviewed.checked = false; reviewedDestination = ''; }
        else if (reviewedDestination !== destinationId) { reviewed.checked = false; reviewedDestination = destinationId; }
        $('.install-review', overlay).hidden = state !== 'await_flash_confirmation' || !hasDestination || !snapshot.sha256;
        flash.hidden = state !== 'await_flash_confirmation';
        flash.disabled = busy || flashConfirmed || !!snapshot.requires_upload || !hasDestination || !snapshot.sha256 || !reviewed.checked;
        flash.textContent = flashConfirmed ? 'Flash confirmed' : 'Confirm flash';
        cancel.hidden = !snapshot.can_cancel; cancel.disabled = busy;
        done.hidden = !customAlready; done.disabled = busy;
        $('.bootstrap-identity', overlay).hidden = !['staged', 'failed', 'await_flash_confirmation'].includes(state) || !snapshot.sha256 || showPicker;
        $('.withdrawal-warning', overlay).textContent = !showPicker && ['staged', 'failed', 'await_flash_confirmation'].includes(state)
          ? snapshot.withdrawal_warning || '' : '';
        $('.bootstrap-filename', overlay).textContent = snapshot.filename || 'Uploaded package';
        $('.bootstrap-version-row', overlay).hidden = !snapshot.version;
        $('.bootstrap-version', overlay).textContent = [snapshot.cfw_release, snapshot.version].filter(Boolean).join(' · ');
        $('.bootstrap-sha', overlay).textContent = snapshot.sha256 || '';
        $('.bootstrap-key-row', overlay).hidden = !snapshot.key_sha256;
        $('.bootstrap-key-sha', overlay).textContent = snapshot.key_sha256 || '';
        $('.bootstrap-destination', overlay).hidden = state !== 'await_flash_confirmation';
        $('.bootstrap-controller', overlay).textContent = `${controller.name} (${controller.mac})${snapshot.controller_ip ? ` · ${snapshot.controller_ip}` : ''}`;
        $('.bootstrap-bank', overlay).textContent = hasDestination ? String(snapshot.destination_bank) : 'Checking…';
        $('.bootstrap-generation', overlay).textContent = hasDestination ? String(snapshot.destination_generation) : 'Checking…';
        const view = showPicker && !['none', 'cancelled'].includes(state) ? {
          step: 0, title: 'Choose a firmware package',
          text: 'Select a different custom firmware .upd package. A different public key is optional.',
          art: 'rooms', caption: 'On your CR100 · Rooms',
        } : stageView(state);
        $('.install-stage-title', overlay).textContent = view.title;
        $('.install-instruction', overlay).textContent = view.text;
        $('.install-caption', overlay).textContent = view.caption;
        $('.install-step-count', overlay).textContent = view.step === 3 ? 'Complete' : `Step ${view.step + 1} of 3`;
        overlay.querySelectorAll('.install-meter li').forEach((item, i) => {
          item.className = i < view.step ? 'done' : i === view.step ? 'now' : '';
          if (i === view.step) item.setAttribute('aria-current', 'step'); else item.removeAttribute('aria-current');
        });
        $('.install-figure', overlay).hidden = !view.art;
        $('.install-content', overlay).classList.toggle('without-image', !view.art);
        const nextImage = view.art ? asset(`/static/install/${view.art}.png`) : '';
        if (nextImage && shownImage !== nextImage) {
          shownImage = nextImage; image.hidden = false; imageFallback.hidden = true;
          image.alt = view.art === 'rooms' ? 'CR100 Rooms screen with Install firmware room' :
            view.art === 'now-playing' ? 'CR100 Now Playing screen for Install firmware' :
              'CR100 screen after custom firmware installation';
          image.src = nextImage;
        }
        $('.install-dialog', overlay).setAttribute('aria-busy', String(busy));
        if (!busy) status.textContent = fetchError || notice || (customAlready ? 'Confirmed from a recent controller heartbeat.' :
          state === 'completed' ? 'Previous installation completed; stock is assumed without a fresh report.' : snapshot.message) ||
          BOOTSTRAP_LABELS[state] || '';
      };
      const perform = async (message, operation) => {
        refresh.pending = null;
        busy = true; notice = ''; error.textContent = ''; status.textContent = message; update();
        try {
          const result = await operation();
          snapshot = result.bootstrap;
          return true;
        } catch (failure) {
          error.textContent = failure.message;
          if (failure.message === 'Sign in again to continue.') modal?.close({ restoreFocus: false });
          return false;
        } finally {
          busy = false; progress.hidden = true; update();
        }
      };
      image.addEventListener('error', () => { image.hidden = true; imageFallback.hidden = false; });
      node.addEventListener('click', (event) => {
        if (modal?.overlay.isConnected) return;
        update();
        modal = openModal(overlay, event.currentTarget, $('.install-stage-title', overlay), () => { modal = null; });
      });
      done.addEventListener('click', () => modal?.close());
      changePackage.addEventListener('click', () => { replacing = true; error.textContent = ''; update(); packageInput.focus(); });
      packageInput.addEventListener('change', () => { error.textContent = ''; update(); });
      keyInput.addEventListener('change', () => { error.textContent = ''; update(); });
      reviewed.addEventListener('change', () => update());
      stageDefault.addEventListener('click', async () => {
        if (busy || !defaultCandidate.available || identity?.classification === 'custom') return;
        const label = defaultCandidate.cfw_release || 'the latest release';
        const msg = defaultCandidate.cached ? `Staging ${label}…` : `Downloading and verifying ${label}…`;
        if (await perform(msg, () => api('POST', endpoint + '/stage-default', {}))) {
          notice = `${snapshot.cfw_release || 'The firmware'} is ready. Prepare the controller when it is awake.`; update();
        }
      });
      upload.addEventListener('click', async () => {
        const file = packageInput.files[0], publicKey = keyInput.files[0];
        if (!file || busy) return;
        if (!file.name.toLowerCase().endsWith('.upd') || !file.size || file.size > 16 * 1024 * 1024) {
          error.textContent = 'Choose a nonempty .upd file of at most 16 MiB.'; return;
        }
        if (publicKey && (!publicKey.name.toLowerCase().endsWith('.pub') || !publicKey.size || publicKey.size > 4096)) {
          error.textContent = 'Choose a nonempty .pub public key of at most 4096 bytes.'; return;
        }
        progress.hidden = false; setUploadProgress(progress, 0);
        const ok = await perform('Uploading custom firmware…', () => uploadStockBootstrap(controller.mac, file, publicKey, (percent) => {
          setUploadProgress(progress, percent); status.textContent = `Uploading custom firmware… ${percent}%`;
        }));
        if (ok) {
          packageInput.value = ''; keyInput.value = ''; replacing = false;
          notice = 'Package uploaded. Prepare the controller when it is awake.'; update();
        }
      });
      start.addEventListener('click', () => {
        if (!busy && ['staged', 'failed'].includes(snapshot.status) && snapshot.sha256)
          perform('Preparing Install firmware room…', () => api('POST', endpoint + '/start', {}));
      });
      screen.addEventListener('click', async () => {
        if (busy || snapshot.status !== 'await_now_playing') return;
        if (await perform('Sending album art to Now Playing…', () => api('POST', endpoint + '/confirm-screen', {}))) {
          if (snapshot.status === 'await_now_playing') {
            screenConfirmed = true; notice = 'Now Playing confirmed. The bridge is sending album art.';
          }
          update();
        }
      });
      flash.addEventListener('click', async () => {
        if (busy || snapshot.status !== 'await_flash_confirmation' || !reviewed.checked) return;
        const sha256 = snapshot.sha256;
        if (!sha256 || !Number.isInteger(snapshot.destination_bank) || !Number.isInteger(snapshot.destination_generation)) return;
        if (await perform('Launching the controller upgrade…', () => api('POST', endpoint + '/confirm-flash', { sha256 }))) {
          if (snapshot.status === 'await_flash_confirmation') {
            flashConfirmed = true; notice = 'Flash confirmed. Waiting for the controller upgrade to start.';
          }
          update();
        }
      });
      cancel.addEventListener('click', () => {
        if (!busy && snapshot.can_cancel) perform('Cancelling installation and restoring rooms…', () => api('POST', endpoint + '/cancel', {}));
      });
      update();
      return { node, update, isBusy: () => busy, isOpen: () => !!modal?.overlay.isConnected,
        summary: () => summary, hidden: () => customAlready,
        idle: () => IDLE_BOOTSTRAP.includes(snapshot.status || 'none') && !snapshot.recovery_required };
    };

    const openRemote = (data, trigger) => {
      const overlay = el(`<div class="picker" role="dialog" aria-modal="true" aria-labelledby="remote-title">
        <div class="popup controller-component-picker">
          <h2 id="remote-title" tabindex="-1">Remote control for ${escapeHtml(data.controller.name)}</h2>
          <p class="hint">${remoteStatus(data.ready, data.firmware_identity)}</p>
          <div class="setting firmware-tools">
            <button type="button" class="inline-button" data-action="wake">Wake screen</button>
            <button type="button" class="inline-button" data-action="find">Find controller</button>
          </div>
          <div class="remote-settings">
            <div class="setting"><label class="main" for="remote-menu">Menu</label>
              <div class="radio-actions"><select id="remote-menu" class="remote-menu">${Object.entries(data.menus).map(([id, name]) =>
                `<option value="${escapeHtml(id)}">${escapeHtml(name)}</option>`).join('')}</select>
                <button type="button" class="inline-button" data-action="menu">Open menu</button></div></div>
            <div class="setting"><label class="main" for="remote-room">Room</label>
              <div class="radio-actions"><select id="remote-room" class="remote-room">${data.rooms.length ? data.rooms.map(({id, name}) =>
                `<option value="${escapeHtml(id)}">${escapeHtml(name)}</option>`).join('')
                : '<option value="">No rooms available</option>'}</select>
                <button type="button" class="inline-button" data-action="now_playing">Open Now Playing</button></div></div>
          </div>
          <p class="remote-status" role="status"></p>
          <button type="button" class="inline-button quiet remote-close">Close</button>
        </div></div>`);
      controllerDialogOpen = true;
      const modal = openModal(overlay, trigger, $('#remote-title', overlay), () => { controllerDialogOpen = false; });
      const controls = [...overlay.querySelectorAll('[data-action]')];
      const status = $('.remote-status', overlay);
      const room = $('.remote-room', overlay);
      const disable = (busy) => controls.forEach((button) => {
        button.disabled = busy || (button.dataset.action === 'now_playing' && !room.value);
      });
      for (const button of controls) button.addEventListener('click', async () => {
        const action = button.dataset.action === 'menu' ? $('.remote-menu', overlay).value : button.dataset.action;
        disable(true);
        status.classList.remove('error');
        status.textContent = 'Waiting for the controller…';
        try {
          const result = await api('POST', `/api/controllers/${data.controller.mac}/remote`,
            action === 'now_playing' ? { action, room: room.value } : { action });
          status.textContent = result.message;
        } catch (error) {
          status.classList.add('error');
          status.textContent = error.message;
        } finally {
          disable(false);
        }
      });
      disable(false);
      $('.remote-close', overlay).addEventListener('click', () => modal.close());
    };

    const selectionKey = selection => JSON.stringify(selection == null ? null : [...selection].sort());
    const roomConfig = (data, selection) => [
      data.controller.mac, selectionKey(selection), data.components.map(item => [item.key, item.enabled]).sort(),
    ];
    const chooseRooms = (data, trigger, draft = null) => {
      const mac = data.controller.mac;
      let baseline = selectionKey(data.visible_components);
      roomsScope = roomConfig(data, data.visible_components);
      let inherit = draft ? draft.inherit : data.visible_components == null;
      const selected = new Set(draft?.selected ?? data.visible_components ?? data.components.filter((item) => item.enabled).map((item) => item.key));
      const selection = () => inherit ? null : [...selected];
      const overlay = el(`<div class="picker" role="dialog" aria-modal="true" aria-labelledby="rooms-shown-title">
        <form class="popup controller-component-picker"><h2 id="rooms-shown-title">Rooms shown on ${escapeHtml(data.controller.name)}</h2>
          <p><a href="#speakers">Manage available speakers</a></p>
          <fieldset class="room-visibility-modes">
            <legend class="visually-hidden">Rooms shown</legend>
            <label><input type="radio" name="room-visibility" value="all" ${inherit ? 'checked' : ''}>Show all available rooms</label>
            <label><input type="radio" name="room-visibility" value="custom" ${!inherit ? 'checked' : ''}>Choose rooms for this CR100</label>
          </fieldset>
          <div class="controller-component-list" role="group" aria-label="Rooms"></div>
          <details class="controller-component-about"><summary tabindex="0">About My Sonos System</summary><div class="controller-about-list"></div></details>
          <p class="component-save-status" role="status"></p>
          <div class="picker-actions"><button type="button" class="inline-button quiet" data-close>Cancel</button>
            <button type="submit" class="inline-button">Save selection</button></div>
        </form></div>`);
      const form = $('form', overlay), list = $('.controller-component-list', overlay);
      const about = $('.controller-about-list', overlay);
      const status = $('.component-save-status', overlay);
      const inputs = [];
      for (const item of data.components) {
        if (!item.enabled && !selected.has(item.key)) continue;
        const detail = !item.enabled ? 'Currently unavailable to controllers'
          : item.parent_names?.length ? `Shown with ${item.parent_names.join(' or ')}` : '';
        const row = el(`<label class="check controller-component-option"><input type="checkbox"><span class="box"></span>
          <span><strong>${escapeHtml(item.name)}</strong>${detail ? `<span class="sub">${escapeHtml(detail)}</span>` : ''}</span></label>`);
        const input = $('input', row);
        input.addEventListener('change', () => {
          if (input.checked) selected.add(item.key); else selected.delete(item.key);
          update();
        });
        inputs.push([input, item]);
        (item.kind === 'room' ? list : about).append(row);
      }
      if (!list.childElementCount) list.append(el('<p class="empty">No rooms are available.</p>'));
      $('.controller-component-about', overlay).hidden = !about.childElementCount;
      const update = () => {
        for (const [input, item] of inputs) {
          input.checked = inherit ? item.enabled : selected.has(item.key);
          input.disabled = inherit || (!item.enabled && !selected.has(item.key));
        }
        roomsDraft = selectionKey(selection()) === baseline ? null : { mac, inherit, selected: [...selected] };
        setDirty(!!roomsDraft || !!renameDraft);
      };
      $('.room-visibility-modes', overlay).addEventListener('change', (event) => { inherit = event.target.value === 'all'; update(); });
      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        const save = $('button[type="submit"]', form);
        if (save.disabled) return;
        const submitted = selection();
        save.disabled = true; status.textContent = 'Saving…';
        try {
          const result = await api('PUT', `/api/controllers/${mac}/components`, { visible_components: submitted });
          if (!overlay.isConnected) return;
          if (result.controller && result.controller.mac !== mac) throw new Error('The controller changed. Review the rooms again.');
          baseline = selectionKey(submitted);
          roomsScope = roomConfig(data, submitted);
          update();
          if (roomsDraft) {
            status.textContent = 'Selection saved. Save again to apply your newer changes.';
            save.disabled = false;
            return;
          }
          modal.close(); toast('Room selection saved', result.message); await refresh();
        } catch (error) { status.textContent = error.message; save.disabled = false; }
      });
      update();
      controllerDialogOpen = true;
      const modal = openModal(overlay, trigger, $('input[name="room-visibility"]:checked', overlay), () => {
        controllerDialogOpen = false;
        roomsDraft = null;
        setDirty(!!renameDraft);
      });
      $('a[href="#speakers"]', overlay).addEventListener('click', (event) => {
        if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) modal.close({ restoreFocus: false });
      });
    };

    const refresh = async (passive = false) => {
      // Manual refreshes supersede polls. A firmware operation also invalidates any older read.
      if ((passive && refresh.pending) || [...firmwarePanels.values(), ...bootstrapPanels.values()].some(panel => panel.isBusy())) return;
      const request = refresh.pending = {};
      const stale = () => refresh.pending !== request || !main.isConnected || current !== 'controllers';
      try {
        const data = await api('GET', '/api/controllers');
        if (stale()) return;
        const updates = data.controllers.length ? await api('GET', '/api/updates').catch(() => undefined) : undefined;
        if (stale()) return;
        for (const controller of data.controllers) controller.update = updates
          ? updates.controllers?.[controller.mac] || { status: 'none' } : undefined;
        await Promise.all(data.controllers.map(async (controller) => {
          try {
            const result = await api('GET', `/api/controllers/${controller.mac}/bootstrap`);
            controller.bootstrap = result.bootstrap;
            controller.default_cfw = result.default_cfw;
            controller.firmware_identity = result.firmware_identity || controller.firmware_identity;
          }
          catch (error) { controller.bootstrap_error = error.message; }
        }));
        if (stale()) return;
        const interacting = passive && (reconnectPending || main.querySelector(':focus-visible') || importing ||
          document.activeElement?.id === 'pairing-import' || document.activeElement?.id === 'radio-channel' ||
          document.activeElement?.closest('.firmware-entry') || [...bootstrapPanels.values()].some(panel => panel.isOpen()));
        if (interacting || renaming || controllerDialogOpen) {
          for (const controller of data.controllers) {
            bootstrapPanels.get(controller.mac)?.update(controller.bootstrap, controller.bootstrap_error, controller.firmware_identity, controller.default_cfw);
            firmwarePanels.get(controller.mac)?.update(controller.update, controller.firmware, controller.firmware_identity, controller.update_prompt_ready, controller.default_cfw);
          }
          updateDevicesStatus(data);
          return;
        }
        render(data);
      } finally {
        if (refresh.pending === request) refresh.pending = null;
      }
    };
    await refresh();
    if (!main.isConnected) return;
    const pending = loginDraft?.view === 'controllers' ? loginDraft.values : null;
    const controller = roster.controllers.find(c => c.mac === pending?.mac);
    let components;
    if (controller && pending.selected) {
      main.inert = true;
      try { components = await api('GET', `/api/controllers/${controller.mac}/components`); }
      finally { main.inert = false; }
      if (!main.isConnected) return;
      roomsScope = roomConfig(components, components.visible_components);
    }
    const draft = trackDraft(({ mac, selected }) => [
      roster.household, roster.controllers.find(c => c.mac === mac)?.name, selected ? roomsScope : maxNameLength,
    ], () => roomsDraft || renameDraft);
    if (draft && controller) {
      const node = main.querySelector(`.controller[data-mac="${controller.mac}"]`);
      if (draft.selected) chooseRooms(components, $('.choose-rooms', node), draft);
      else {
        renameDraft = draft;
        startRename(node, controller);
        setDirty(true);
      }
    }
    softkeys([{ label: 'Refresh', run: refresh }, null, null]);
    pollTimer = setInterval(() => { if (!document.hidden && current === 'controllers' && main.isConnected) refresh(true).catch(() => {}); }, 3000);
  },
};

// Spotify ----------------------------------------------------------------------------------
// A drawing of the CR100's 320x240 browse screen, as the controller shows a service's root:
// grey status bar with the room, the service title over a rule, bold rows with a pale bar on
// the highlighted one, and the soft keys (blank / Add to Queue for playable items / View Queue).
function cr100Screen() {
  const node = el(`<figure class="cr100-preview">
    <div class="cr100-device">
      <div class="cr100-screen" aria-hidden="true">
        <div class="cr100-status"><span class="cr100-room"></span>${bars(4)}</div>
        <div class="cr100-title"><span class="cr100-play"></span><span class="cr100-service"></span></div>
        <ul class="cr100-list"></ul>
        <div class="cr100-keys"><span></span><span class="cr100-middle"></span><span>View Queue</span></div>
      </div>
      <div class="cr100-wheel">
        <button type="button" data-step="-1" aria-label="Previous menu entry">${ICONS.up}</button>
        <button type="button" data-jump aria-label="Go to selected menu entry">OK</button>
        <button type="button" data-step="1" aria-label="Next menu entry">${ICONS.down}</button>
      </div>
    </div>
    <figcaption class="hint">Use the arrows to preview an entry. Press OK to edit it.</figcaption>
  </figure>`);
  const list = $('.cr100-list', node);
  const update = ({ room, service, items, selected }) => {
    $('.cr100-room', node).textContent = room || 'Controller';
    $('.cr100-service', node).textContent = service || 'Spotify';
    list.replaceChildren();
    items.forEach((item, index) => {
      const playable = item.kind === 'spotify';
      const track = playable && /(:|\/)track(:|\/)/.test(item.target || '');
      const row = el(`<li class="${index === selected ? 'is-selected' : ''}">${track ? '<span class="cr100-note">♪</span>' : ''}<span></span>${item.locked ? ICONS.lock : ''}</li>`);
      row.children[track ? 1 : 0].textContent = item.label || 'Untitled';
      list.append(row);
    });
    const current = items[selected];
    $('.cr100-middle', node).textContent = current?.kind === 'spotify' ? 'Add to Queue' : '';
    // Scroll the little screen only; scrollIntoView would move the whole page.
    const row = list.querySelector('.is-selected');
    if (row && row.offsetTop < list.scrollTop) list.scrollTop = row.offsetTop;
    else if (row && row.offsetTop + row.offsetHeight > list.scrollTop + list.clientHeight) list.scrollTop = row.offsetTop + row.offsetHeight - list.clientHeight;
  };
  const describe = (items) => `Preview: ${items.map((item) => `${item.label}${item.locked ? ' (locked)' : ''}`).join(', ')}`;
  return { node, update, describe };
}

const RUFFLE_PATH = '/static/vendor/ruffle/';
let rufflePlayer;
function loadRuffle() {
  if (!rufflePlayer) rufflePlayer = new Promise((resolve, reject) => {
    window.RufflePlayer = window.RufflePlayer || {};
    window.RufflePlayer.config = { publicPath: RUFFLE_PATH, polyfills: false, autoplay: 'on', unmuteOverlay: 'hidden',
      splashScreen: true, contextMenu: 'off', letterbox: 'off', logLevel: 'error', allowScriptAccess: false,
      openUrlMode: 'deny', showSwfDownload: false, warnOnUnsupportedContent: false };
    const script = document.createElement('script');
    script.src = asset(RUFFLE_PATH + 'ruffle.js');
    script.addEventListener('load', () => resolve(window.RufflePlayer.newest()));
    script.addEventListener('error', () => { rufflePlayer = null; reject(new ApiError('The preview player did not load.')); });
    document.head.append(script);
  });
  return rufflePlayer;
}

// One player per visible screen. Removing the custom element disconnects its WASM runtime.
let previewFetchPromises = new Map();
function fetchPreviewFirmware(mac) {
  const pending = previewFetchPromises;
  if (!pending.has(mac)) {
    const request = api('POST', '/api/spotify/preview/' + encodeURIComponent(mac) + '/fetch', {})
      .finally(() => pending.delete(mac));
    pending.set(mac, request);
  }
  return pending.get(mac);
}

function controllerPreview(drawing, virtual = false) {
  const { node } = drawing, screen = $('.cr100-screen', node), wheel = $('.cr100-wheel', node);
  const caption = $('figcaption', node), draftHint = caption.textContent;
  const display = el('<div class="cr100-display"></div>');
  const live = el('<div class="cr100-live" hidden></div>');
  const status = el('<div class="preview-status" role="status"></div>');
  screen.before(display);
  display.append(screen, live, status);
  const mode = el('<select class="preview-mode" aria-label="Preview mode" hidden><option value="live">Saved menu</option><option value="draft">Draft menu</option></select>');
  const restart = el('<button type="button" class="inline-button quiet small" hidden>Restart</button>');
  const download = el('<button type="button" class="inline-button quiet small" hidden>Retry download</button>');
  if (virtual) {
    $('.virtual-head [data-close]', node.parentElement).before(download, restart);
  } else {
    node.prepend(mode);
    node.append(download, restart);
  }
  function loading(message) {
    status.hidden = false;
    status.textContent = message;
    caption.textContent = '';
    download.hidden = true;
  }
  let request = 0, run = 0, info, player, activeMac = '';
  function stop() {
    run++;
    player?.remove();
    player = null;
    live.hidden = true;
    screen.hidden = false;
    wheel.hidden = false;
    restart.hidden = true;
    download.hidden = true;
  }
  function draw(offline = false) {
    stop();
    status.textContent = '';
    caption.textContent = virtual ? '' : (offline ? 'Offline preview · ' : '') + draftHint;
    download.hidden = !(offline && !info?.available && info?.can_fetch && activeMac);
    if (virtual && activeMac && !info?.available && download.hidden) {
      caption.append(el('<a href="#controllers" data-close>Stage firmware in Controllers</a>'));
    }
    drawing.redraw?.();
    if (virtual && document.activeElement === document.body) screen.focus({ preventScroll: true });
  }
  async function start() {
    stop();
    const version = run;
    loading('Loading preview player…');
    try {
      const ruffle = await loadRuffle();
      if (run !== version || !node.isConnected) return;
      player = ruffle.createPlayer();
      player.className = 'cr100-player';
      player.tabIndex = 0;
      player.setAttribute('aria-label', 'Live CR100 controller screen');
      screen.hidden = true;
      wheel.hidden = !virtual;
      live.hidden = false;
      live.replaceChildren(player);
      // Ruffle shows its own download progress while it loads WebAssembly.
      status.hidden = true;
      const instance = player.ruffle ? player.ruffle(1) : player;
      await instance.load({ url: info.movie, fontSources: info.fonts,
        parameters: { smapiUrl: info.smapi_url, serviceName: info.service_name } });
      if (version !== run || !node.isConnected) return;
      restart.hidden = false;
      status.textContent = '';
      if (!virtual) caption.textContent = 'After saving, reopen the service to see changes.';
      if (virtual && (document.activeElement === document.body || node.contains(document.activeElement)
          || [download, restart].includes(document.activeElement))) player.focus({ preventScroll: true });
    } catch (error) {
      if (version !== run) return;
      mode.value = 'draft';
      draw(true);
      restart.hidden = false;
    }
  }
  async function pullFromSonos(mac, version) {
    loading('Downloading controller display…');
    try {
      const fetched = await fetchPreviewFirmware(mac);
      if (version !== request || !node.isConnected) return null;
      info = fetched;
      if (info.available) {
        mode.hidden = virtual;
        await start();
        return info;
      }
      draw(true);
      return info;
    } catch (error) {
      if (version !== request || !node.isConnected) return null;
      draw(true);
      return info;
    }
  }
  async function load(mac) {
    const version = ++request;
    activeMac = mac || '';
    stop();
    mode.hidden = true;
    mode.value = 'live';
    loading('Preparing controller preview…');
    let result;
    try {
      result = mac ? await api('GET', '/api/spotify/preview/' + encodeURIComponent(mac)) : {};
    } catch {
      result = {};
    }
    if (version !== request || !node.isConnected) return;
    info = result;
    if (!info.available && info.can_fetch && mac) {
      return await pullFromSonos(mac, version);
    }
    if (!info.available) { draw(true); return info; }
    mode.hidden = virtual;
    await start();
    return info;
  }
  mode.addEventListener('change', () => mode.value === 'live' ? start() : draw());
  restart.addEventListener('click', () => { mode.value = 'live'; start(); });
  download.addEventListener('click', () => { if (activeMac) pullFromSonos(activeMac, request); });
  return { load, dispose() { request++; stop(); }, get player() { return player; } };
}

async function openControllerPreview() {
  const trigger = menuButton.offsetWidth ? menuButton : $('.hardware');
  menuOpen(false);
  const overlay = el(`<div class="picker">
    <section class="popup virtual" role="dialog" aria-modal="true" aria-labelledby="virtual-title">
      <div class="virtual-head">
        <h2 id="virtual-title">Virtual CR100</h2>
        <select aria-label="Controller" disabled><option>Loading…</option></select>
        <button type="button" class="inline-button quiet small" data-close>Close</button>
      </div>
    </section></div>`);
  const select = $('select', overlay), drawing = cr100Screen(), { node } = drawing;
  $('.virtual', overlay).append(node);
  const device = $('.cr100-device', node), screen = $('.cr100-screen', node);
  screen.removeAttribute('aria-hidden');
  screen.tabIndex = 0;
  screen.setAttribute('aria-live', 'polite');
  $('figcaption', node).after(el(`<div class="shortcuts">
    <span><kbd>↑</kbd> <kbd>↓</kbd> Browse</span><span><kbd>Enter</kbd> Select</span>
    <span><kbd>Esc</kbd> Back</span><span><kbd>1–3</kbd> Soft keys</span>
  </div>`));
  device.prepend(el(`<div class="volume-keys" aria-hidden="true">
    <span class="pearl"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
      <path d="M4 8h5l8-5v18l-8-5H4zM3 2l18 20"/>
    </svg></span>
    <span class="pearl rocker"><span>+</span>vol<span>−</span></span>
  </div>`));
  $('.cr100-wheel', node).innerHTML = `
    <div class="deck-row">
      <span class="pearl" aria-hidden="true">zones</span>
      <button class="pearl return-key" data-key="Escape" aria-label="Back">
        <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <path d="M1 8l8-6v4.5h6a7 7 0 0 1 0 14H4v-3h11a4 4 0 0 0 0-8H9V14z"/>
        </svg>
      </button>
      <span class="pearl" aria-hidden="true">music</span>
    </div>
    <div class="dial">
      <button data-key="ArrowUp" aria-label="Scroll up"></button>
      <button class="pearl" data-key="Enter" aria-label="Select"></button>
      <button data-key="ArrowDown" aria-label="Scroll down"></button>
    </div>
    <div class="deck-row transport" aria-hidden="true">
      <span class="pearl"><svg viewBox="0 0 24 24"><path d="M1 6h3v12H1zM4 12l9-6v12zm9 0 9-6v12z"/></svg></span>
      <span class="pearl"><svg viewBox="0 0 24 24"><path d="M2 6v12l10-6zm12 0h3v12h-3zm6 0h3v12h-3z"/></svg></span>
      <span class="pearl"><svg viewBox="0 0 24 24"><path d="M23 6h-3v12h3zM20 12l-9-6v12zm-9 0L2 6v12z"/></svg></span>
    </div>`;
  device.append(el('<div class="physical-keys"><button data-key="1" aria-label="Soft key 1"></button><button data-key="2" aria-label="Soft key 2"></button><button data-key="3" aria-label="Soft key 3"></button></div>'));
  const preview = controllerPreview(drawing, true);
  $('.preview-status', node).textContent = 'Preparing controller preview…';
  let generation = 0, items = [], selected = 0, details = false, service;
  function render() {
    const entry = items[selected];
    drawing.update({ room: 'Offline preview', service, items, selected });
    if (details && entry) {
      const detail = el('<li class="entry-detail"></li>');
      detail.textContent = entry.label + (entry.locked ? ' · Locked by administrator' : ' · ' + (entry.target || 'Saved menu entry'));
      $('.cr100-list', node).replaceChildren(detail);
    }
    const keys = $('.cr100-keys', node).children;
    keys[0].textContent = 'First';
    keys[1].textContent = details ? 'Back' : 'Details';
    keys[2].textContent = 'Last';
  }
  function navigate(key) {
    if (!items.length) return;
    if (key === 'Enter' || key === '2') details = !details;
    else {
      details = false;
      if (key === 'ArrowUp') selected = (selected + items.length - 1) % items.length;
      if (key === 'ArrowDown') selected = (selected + 1) % items.length;
      if (key === '1') selected = 0;
      if (key === '3') selected = items.length - 1;
    }
    render();
  }
  const codes = { ArrowUp: 38, ArrowDown: 40, Enter: 13, Escape: 27, 1: 49, 2: 50, 3: 51 };
  function press(key) {
    if ($('.preview-status', device).textContent) return;
    const player = preview.player;
    if (!player) { screen.focus(); navigate(key); return; }
    player.focus({ preventScroll: true });
    for (const type of ['keydown', 'keyup']) {
      player.dispatchEvent(new KeyboardEvent(type, { key, code: key.length === 1 ? 'Digit' + key : key,
        keyCode: codes[key], which: codes[key], bubbles: true, composed: true, cancelable: true }));
    }
  }
  let lastStep = -Infinity;
  $('.dial', device).addEventListener('wheel', event => {
    if (event.ctrlKey || !event.deltaY || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
    event.preventDefault();
    if (event.timeStamp - lastStep < 110) return;
    lastStep = event.timeStamp;
    press(event.deltaY < 0 ? 'ArrowUp' : 'ArrowDown');
  }, { passive: false });
  device.addEventListener('click', event => {
    const key = event.target.closest('[data-key]')?.dataset.key;
    if (key) press(key);
  });
  device.addEventListener('keydown', event => {
    // Let the player handle its own events, including those sent by press().
    if (event.target.closest('.cr100-live') || !Object.hasOwn(codes, event.key) || event.altKey || event.metaKey || event.ctrlKey) return;
    if (event.key === 'Enter' && event.target.closest('button')) return;
    event.preventDefault();
    press(event.key);
  });
  async function choose() {
    const version = ++generation, mac = select.value;
    items = []; selected = 0; details = false; service = 'Spotify';
    render();
    // Restart can also fall back after a successful first load.
    drawing.redraw = async () => {
      if (items.length) return render();
      try {
        const menu = mac ? await api('GET', '/api/spotify/menu/' + encodeURIComponent(mac)) :
          { items: ['Search', 'Playlists', 'Albums', 'Artists'].map(label => ({ label })) };
        if (version !== generation) return;
        items = menu.items;
        if (!items.length) items = [{ label: 'No saved entries' }];
      } catch (error) {
        if (version !== generation) return;
        items = [{ label: 'Saved menu unavailable' }];
      }
      render();
    };
    const loading = preview.load(mac);
    screen.focus({ preventScroll: true });
    const info = await loading;
    if (version !== generation || !overlay.isConnected) return;
    service = info?.service_name;
    if (!preview.player) render();
  }
  select.addEventListener('change', choose);
  openModal(overlay, trigger, screen, () => { generation++; preview.dispose(); });
  try {
    const { controllers } = await api('GET', '/api/controllers');
    if (!overlay.isConnected) return;
    select.replaceChildren(...controllers.map(c => new Option(c.name || c.mac, c.mac)));
    select.disabled = controllers.length < 2;
    if (!controllers.length) select.append(new Option('Sample controller', ''));
    await choose();
  } catch (error) {
    select.replaceChildren(new Option('Controllers unavailable', ''));
    await choose();
  }
}

async function spotifyMenuEditor(main, onDirty, onConnectionStatus = () => {}, serviceName = () => 'Spotify', draft = null) {
  const box = el(`<section class="popup spotify-menu-editor">
    <label class="field"><span>Controller</span><select class="sp-controller" aria-label="Controller to edit"></select></label>
    <p class="hint">Each controller has its own menu. A locked entry stays visible and shows an administrator message when opened; the lock covers everything inside it.</p>
    <div class="menu-workbench">
      <div class="menu-column">
        <ol class="sp-menu-list" aria-label="Spotify menu entries"></ol>
        <div class="spotify-menu-actions"><button type="button" class="inline-button sp-menu-save" disabled>Save this menu</button><span class="sp-menu-status" role="status"></span></div>
        <div class="sp-add-controls"><h3>Add a shortcut</h3>
          <div class="inline-field"><label class="field"><span>Playlist</span><select class="sp-playlist" aria-label="Playlist to pin"><option value="">Loading playlists…</option></select></label>
            <button type="button" class="inline-button quiet sp-add-playlist">${ICONS.plus}Add</button></div>
          <div class="inline-field"><label class="field"><span>Or a Spotify link</span><input class="sp-link" type="text" placeholder="https://open.spotify.com/album/…" autocomplete="off" spellcheck="false"></label>
            <button type="button" class="inline-button quiet sp-add-link">Look up</button></div>
          <p class="hint">Playlists, albums, singles and tracks. Singles use Spotify’s album links.</p>
          <p class="error sp-add-error" role="alert"></p>
        </div>
      </div>
    </div>
    <p class="hint">Saved changes block new requests at once. A controller may show lists it already cached until it refreshes.</p>
  </section>`);
  const preview = cr100Screen();
  $('.menu-workbench', box).append(preview.node);
  const livePreview = controllerPreview(preview);
  const folders = el(`<section class="popup spotify-folder-panel">
    <div class="strip-head"><span class="dot sp-folder-dot"></span><span class="sp-folder-status" role="status">Loading folder status…</span></div>
    <p class="hint">Pin a Spotify folder to mirror its playlists and subfolders on this controller. What is inside follows Spotify and refreshes by itself; if Spotify is unavailable, the last complete tree is kept.</p>
    <div class="spotify-menu-actions"><button type="button" class="inline-button sp-connect-folders">Connect Spotify folders</button><button type="button" class="inline-button quiet sp-refresh-folders">Refresh folders</button></div>
    <div class="sp-folder-tree" aria-label="Spotify folder tree"></div>
    <div class="sp-folder-signin" hidden><h3>Finish connecting folders and playback</h3>
      <p class="hint">Use the same Spotify account as above. This connection uses Spotify’s “streaming” permission for folders and for Autoplay; it does not change Spotify’s own Autoplay setting.</p>
      <ol class="howto"><li>Approve access on the Spotify page that opened.</li><li>Spotify then opens an address starting with <strong>127.0.0.1:8898/login</strong> that shows an error. That is expected.</li><li>Copy that whole address and paste it here.</li></ol>
      <div class="inline-field"><label class="field"><span>Address after approving</span><input class="sp-folder-address" type="url" autocomplete="off" placeholder="http://127.0.0.1:8898/login?code=…"></label>
        <button type="button" class="inline-button sp-folder-finish">Finish</button></div>
    </div><p class="error sp-folder-error" role="alert"></p></section>`);
  main.append(el('<h2 class="group-title">Controller menus</h2>'), box, el('<h2 class="group-title">Spotify folders</h2>'), folders);
  const select = $('.sp-controller', box), list = $('.sp-menu-list', box), saveButton = $('.sp-menu-save', box);
  const addControls = $('.sp-add-controls', box), menuStatus = $('.sp-menu-status', box);
  let items = [], baseline = '[]', activeMac = '', generation = 0, library = { folders: [], playlists: [] };
  let loading = false, saving = false;
  const ready = () => !loading && activeMac && activeMac === select.value && box.isConnected;
  let folderTreeSignature = null, folderRequest = 0, folderAction = false, selected = 0;
  const editorItems = rows => {
    const search = rows.find(item => item.id === 'search');
    return [{ ...search, label: 'Search' }, ...rows.filter(item => item.id !== 'search')];
  };
  const showPreview = () => {
    selected = Math.min(selected, Math.max(0, items.length - 1));
    preview.update({ room: select.selectedOptions[0]?.textContent, service: serviceName(), items, selected });
    preview.node.setAttribute('aria-label', preview.describe(items));
    preview.node.querySelectorAll('.cr100-wheel button').forEach(button => { button.disabled = !items.length; });
    $('[data-jump]', preview.node).setAttribute('aria-label', 'Edit ' + (items[selected]?.label || 'selected entry'));
    [...list.children].forEach((entry, index) => entry.classList.toggle('selected', index === selected));
  };
  preview.redraw = showPreview;
  $('.cr100-wheel', preview.node).addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || !items.length) return;
    if (button.hasAttribute('data-jump')) {
      list.children[selected]?.querySelector('.entry-label:enabled, .lock-toggle')?.focus();
    } else {
      selected = (selected + Number(button.dataset.step) + items.length) % items.length;
      showPreview();
    }
  });
  const changed = () => {
    const serialized = JSON.stringify(items);
    const edited = serialized !== baseline;
    saveButton.disabled = !ready() || saving || !edited;
    addControls.hidden = !ready();
    $('.sp-folder-tree', folders).inert = !ready();
    preview.node.hidden = loading;
    menuStatus.textContent = loading ? 'Loading menu…' : saving ? 'Saving menu…' : edited ? 'Unsaved changes' : '';
    if (!loading) showPreview();
    if (box.isConnected) onDirty(edited ? { mac: activeMac, baseline, items: serialized } : null, loading || saving);
  };
  const add = (kind, target, name) => {
    if (!ready()) return;
    if (items.length >= 64) { $('.sp-add-error', box).textContent = 'Keep this menu to 64 entries.'; return; }
    items.push({ id: `entry_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`,
      kind, target, label: String(name || 'Spotify item').slice(0, 80), locked: false });
    selected = items.length - 1;
    renderItems(); changed();
    menuStatus.textContent = 'Shortcut added. Save this menu to apply it.';
  };
  const kindLabel = (item) => item.id === 'search' ? 'Search · Name and position fixed by the controller'
    : item.kind === 'builtin' ? `Built-in · ${item.target}`
    : item.kind === 'folder' ? `Mirrored folder · ${item.target}` : `Shortcut · ${item.target}`;
  const renderItems = (focus) => {
    list.replaceChildren();
    items.forEach((item, index) => {
      const nativeSearch = item.id === 'search';
      const entry = el(`<li class="menu-entry ${item.locked ? 'is-locked' : ''}">
        <span class="menu-pos" aria-hidden="true">${index + 1}</span>
        <span class="what"><input type="text" class="entry-label" maxlength="80" aria-label="Label for menu entry ${index + 1}" ${nativeSearch ? 'disabled' : ''}>
          <span class="sub"></span></span>
        <span class="entry-tools">
          ${mini(item.locked ? 'lock' : 'unlock', `${item.locked ? 'Unlock' : 'Lock'} ${item.label}`, 'lock-toggle', `aria-pressed="${item.locked}"`)}
          ${mini('up', `Move ${item.label} up`, 'sp-up', index <= 1 || nativeSearch ? 'disabled' : '')}
          ${mini('down', `Move ${item.label} down`, 'sp-down', nativeSearch || index === items.length - 1 ? 'disabled' : '')}
          ${item.kind === 'builtin' ? '<span class="mini-spacer"></span>' : mini('trash', `Remove ${item.label}`, 'sp-remove')}
        </span></li>`);
      const label = $('.entry-label', entry);
      label.value = item.label;
      $('.sub', entry).textContent = kindLabel(item);
      label.addEventListener('input', () => { item.label = label.value; changed(); });
      entry.addEventListener('focusin', () => { if (selected !== index) { selected = index; showPreview(); } });
      $('.lock-toggle', entry).addEventListener('click', () => { item.locked = !item.locked; renderItems(['.lock-toggle', index]); changed(); });
      const move = delta => {
        if (nativeSearch || index + delta <= 0 || index + delta >= items.length) return;
        [items[index], items[index + delta]] = [items[index + delta], items[index]];
        selected = index + delta;
        const target = delta < 0 ? (index + delta <= 1 ? '.sp-down' : '.sp-up') : (index + delta === items.length - 1 ? '.sp-up' : '.sp-down');
        renderItems([target, index + delta]); changed();
      };
      $('.sp-up', entry).addEventListener('click', () => move(-1));
      $('.sp-down', entry).addEventListener('click', () => move(1));
      $('.sp-remove', entry)?.addEventListener('click', () => {
        items.splice(index, 1); selected = Math.max(0, index - 1); renderItems(['.entry-label', selected]); changed();
      });
      list.append(entry);
    });
    if (focus) list.children[focus[1]]?.querySelector(focus[0])?.focus();
  };
  const loadController = async mac => {
    const version = ++generation;
    loading = true;
    list.replaceChildren();
    $('.sp-add-link', box).disabled = false;
    $('.sp-add-error', box).textContent = '';
    changed();
    try {
      const result = await api('GET', '/api/spotify/menu/' + encodeURIComponent(mac));
      if (version !== generation || !box.isConnected || select.value !== mac) return;
      if (result.controller && result.controller.mac !== mac) throw new Error('The controller changed. Choose it again.');
      activeMac = mac; items = editorItems(result.items); baseline = JSON.stringify(items); selected = 0;
      if (draft) {
        if (draft.mac === mac && draft.baseline === baseline) items = JSON.parse(draft.items);
        else toast('Menu changed', 'The earlier menu draft no longer matches this controller.', true);
        draft = null;
      }
      livePreview.load(mac);
    } catch (error) {
      if (version !== generation || !box.isConnected) return;
      select.value = activeMac;
      toast('Menu not loaded', error.message, true);
    } finally {
      if (version === generation && box.isConnected) {
        loading = false;
        renderItems(); changed();
      }
    }
  };
  select.addEventListener('change', async () => {
    const mac = select.value;
    if (saving || (!loading && JSON.stringify(items) !== baseline && !confirm('Discard this controller’s unsaved menu changes?'))) {
      select.value = activeMac; return;
    }
    await loadController(mac);
  });
  const save = async () => {
    if (!ready() || saving || JSON.stringify(items) === baseline) return null;
    const version = generation, mac = activeMac, submitted = JSON.stringify(items);
    const currentDraft = () => version === generation && activeMac === mac && ready();
    saving = select.disabled = true;
    changed();
    try {
      const result = await api('PUT', '/api/spotify/menu/' + encodeURIComponent(mac), { items: JSON.parse(submitted) });
      if (!currentDraft()) return null;
      if (result.controller && result.controller.mac !== mac) throw new Error('The controller changed. Review the menu again.');
      const stored = editorItems(result.items);
      baseline = JSON.stringify(stored);
      if (JSON.stringify(items) === submitted) { items = stored; renderItems(); }
      return result;
    } catch (error) {
      if (currentDraft()) throw error;
      return null;
    } finally {
      saving = select.disabled = false;
      if (currentDraft()) changed();
    }
  };
  saveButton.addEventListener('click', async () => {
    try { const result = await save(); if (result) toast('Menu saved', result.message); }
    catch (error) { toast('Menu not saved', error.message, true); }
  });
  $('.sp-add-playlist', box).addEventListener('click', () => {
    const choice = $('.sp-playlist', box).value, item = library.playlists.find(p => p.uri === choice);
    if (item) add('spotify', item.uri, item.name);
  });
  $('.sp-add-link', box).addEventListener('click', async event => {
    if (!ready()) return;
    const button = event.currentTarget; button.disabled = true; $('.sp-add-error', box).textContent = '';
    const version = generation;
    try {
      const result = await api('POST', '/api/spotify/resolve', { uri: $('.sp-link', box).value.trim() });
      if (version !== generation || !box.isConnected) return;
      add('spotify', result.uri, result.name); $('.sp-link', box).value = '';
    } catch (error) { if (version === generation && box.isConnected) $('.sp-add-error', box).textContent = error.message; }
    finally { if (version === generation) button.disabled = false; }
  });
  $('.sp-link', box).addEventListener('keydown', (event) => { if (event.key === 'Enter') { event.preventDefault(); $('.sp-add-link', box).click(); } });
  const renderFolders = () => {
    const status = library.folder_status || {}, tree = $('.sp-folder-tree', folders);
    onConnectionStatus(status);
    const age = status.updated_at ? ago(Math.max(0, Date.now() / 1000 - status.updated_at)) : 'not yet';
    $('.sp-folder-dot', folders).className = `dot sp-folder-dot ${status.connected ? (status.error || status.stale ? 'wait' : 'good') : 'bad'}`;
    $('.sp-folder-status', folders).textContent = status.connected
      ? [`Connected · refreshed ${age}`, status.refreshing ? 'refreshing…' : '', status.stale ? 'showing the saved tree' : '', status.error || ''].filter(Boolean).join(' · ')
      : 'Not connected. Connect folder access to browse your Spotify folders.';
    $('.sp-connect-folders', folders).textContent = status.connected ? 'Reconnect folder access' : 'Connect Spotify folders';
    $('.sp-connect-folders', folders).classList.toggle('quiet', !!status.connected);
    $('.sp-refresh-folders', folders).disabled = !status.connected;
    const signature = JSON.stringify(library.folders || []);
    if (signature === folderTreeSignature) return;
    folderTreeSignature = signature;
    tree.replaceChildren();
    const addButton = (label) => `<button type="button" class="inline-button quiet small" aria-label="${escapeHtml(label)}">${ICONS.plus}Add</button>`;
    const draw = (nodes, destination, depth = 0) => {
      for (const node of nodes || []) {
        if (node.kind !== 'folder' || depth > 32) continue;
        const name = node.name || 'Spotify folder';
        const branch = el(`<details ${depth === 0 ? 'open' : ''}><summary>${CHEVRON}${ICONS.folder}<span class="folder-name"></span>${addButton(`Add folder ${name}`)}</summary><div class="spotify-folder-children"></div></details>`);
        $('.folder-name', branch).textContent = name;
        $('summary button', branch).addEventListener('click', event => { event.preventDefault(); add('folder', node.id, node.name); });
        const children = $('.spotify-folder-children', branch);
        for (const child of node.children || []) {
          if (child.kind === 'folder') draw([child], children, depth + 1);
          else if (child.uri) {
            const label = child.name || child.uri;
            const row = el(`<div class="spotify-folder-leaf"><span></span>${addButton(`Add shortcut ${label}`)}</div>`);
            row.firstElementChild.textContent = label;
            $('button', row).addEventListener('click', () => add('spotify', child.uri, child.name)); children.append(row);
          }
        }
        destination.append(branch);
      }
    };
    draw(library.folders, tree);
    if (!tree.childElementCount) tree.append(el('<p class="hint">No folders in the saved Spotify library yet.</p>'));
  };
  const renderLibrary = () => {
    const options = $('.sp-playlist', box); options.replaceChildren(el('<option value="">Choose a playlist…</option>'));
    for (const item of library.playlists || []) { const option = document.createElement('option'); option.value = item.uri; option.textContent = item.name; options.append(option); }
    $('.sp-add-playlist', box).disabled = !library.playlists?.length;
    if (library.playlist_error) $('.sp-add-error', box).textContent = library.playlist_error;
    renderFolders();
  };
  $('.sp-refresh-folders', folders).addEventListener('click', async event => {
    ++folderRequest; folderAction = true;
    const button = event.currentTarget; button.disabled = true; $('.sp-folder-error', folders).textContent = '';
    try { const result = await api('POST', '/api/spotify/folders/refresh'); Object.assign(library, result); renderFolders(); if (!result.refreshed) $('.sp-folder-error', folders).textContent = result.message; }
    catch (error) { $('.sp-folder-error', folders).textContent = error.message; }
    finally { folderAction = false; button.disabled = !library.folder_status?.connected; }
  });
  $('.sp-connect-folders', folders).addEventListener('click', async () => {
    $('.sp-folder-error', folders).textContent = ''; const tab = window.open('about:blank', '_blank');
    try {
      const result = await api('POST', '/api/spotify/folders/sign-in');
      if (tab) { tab.opener = null; tab.location = result.url; } else location.assign(result.url);
      $('.sp-folder-signin', folders).hidden = false; $('.sp-folder-address', folders).focus();
    } catch (error) { if (tab) tab.close(); $('.sp-folder-error', folders).textContent = error.message; }
  });
  $('.sp-folder-finish', folders).addEventListener('click', async event => {
    ++folderRequest; folderAction = true;
    const button = event.currentTarget; button.disabled = true; $('.sp-folder-error', folders).textContent = '';
    try {
      const result = await api('POST', '/api/spotify/folders/finish', { address: $('.sp-folder-address', folders).value });
      Object.assign(library, result); $('.sp-folder-signin', folders).hidden = true; $('.sp-folder-address', folders).value = ''; renderFolders(); toast('Folder access connected', result.message);
    } catch (error) { $('.sp-folder-error', folders).textContent = error.message; }
    finally { folderAction = false; button.disabled = false; }
  });
  addControls.hidden = true;
  try {
    const data = await api('GET', '/api/controllers');
    for (const controller of data.controllers || []) { const option = document.createElement('option'); option.value = controller.mac; option.textContent = controller.name; select.append(option); }
    if (draft && data.controllers.some(c => c.mac === draft.mac)) select.value = draft.mac;
    if (select.options.length) await loadController(select.value);
    else { select.disabled = true; menuStatus.textContent = 'Pair a controller before editing its menu.'; showPreview(); }
  } catch (error) { menuStatus.textContent = error.message; }
  try { library = await api('GET', '/api/spotify/library'); renderLibrary(); }
  catch (error) { $('.sp-folder-status', folders).textContent = error.message; $('.sp-playlist', box).replaceChildren(el('<option value="">Playlists unavailable</option>')); }
  if (box.isConnected && current === 'spotify') {
    let polling = false;
    pollTimer = setInterval(async () => {
      if (polling || folderAction || document.hidden || current !== 'spotify' || !box.isConnected || !$('#gate').hidden) return;
      const version = folderRequest;
      polling = true;
      try {
        const snapshot = await api('GET', '/api/spotify/folders');
        if (version === folderRequest && box.isConnected && current === 'spotify') {
          Object.assign(library, snapshot); renderFolders();
        }
      } catch { /* the last complete tree stays visible; the next poll retries */ }
      finally { polling = false; }
    }, 30000);
  }
  return { save, connectPlayback: () => $('.sp-connect-folders', folders).click(), refreshPreview: showPreview };
}

views.spotify = {
  title: 'Spotify',
  async open(main) {
    const data = await api('GET', '/api/spotify');
    if (!main.isConnected) return;
    let menuDraft = null, menuBusy = false, menuEditor = null, playbackConnected = !!data.autoplay_connected;
    let selectedMode = data.mode === 'sonos' ? 'sonos' : 'bridge';
    main.innerHTML = '';
    main.append(el('<p class="lede">Spotify Premium is required. Choose whether the bridge manages Spotify directly or forwards it from your Sonos household.</p>'));

    const modeBox = el(`<div class="popup"><div class="settings-list flush">
      <label class="setting check"><span class="what"><span class="main">Bridge-managed</span>
        <span class="sub">Sign in through the bridge for custom menus, playlist folders, Autoplay and non-Sonos speakers.</span></span>
        <input type="radio" name="sp-mode" value="bridge" ${selectedMode === 'bridge' ? 'checked' : ''}><span class="box"></span></label>
      <label class="setting check"><span class="what"><span class="main">Sonos-managed</span>
        <span class="sub">Use the account linked in the Sonos app. No Spotify developer ID needed for Sonos rooms.</span></span>
        <input type="radio" name="sp-mode" value="sonos" ${selectedMode === 'sonos' ? 'checked' : ''}><span class="box"></span></label>
    </div></div>`);
    main.append(el('<h2 class="group-title">Management mode</h2>'), modeBox);

    const sonosInfo = el(`<div class="popup">
      <div class="row"><div class="what"><div class="main"><span class="dot good"></span>Managed by Sonos household</div>
        <div class="sub">Sonos speakers use the account configured in your Sonos app. Non-Sonos rooms still need the bridge Spotify account and playback sign-ins. Set those up in Bridge-managed mode first. Manage other forwarded Sonos services under <a href="#music-services">Music Services</a>.</div></div></div>
    </div>`);
    main.append(sonosInfo);

    const accountHeading = el('<h2 class="group-title">Account</h2>');
    const account = data.authorized
      ? el(`<div class="line"><div class="tile">${ICONS.note}<span class="name">${escapeHtml(data.account?.name || 'Spotify')}</span></div>
          <div class="row"><div class="what"><div class="main"><span class="dot good"></span>Signed in to Spotify</div><div class="sub">${escapeHtml(data.account?.plan ? `${data.account.plan.charAt(0).toUpperCase()}${data.account.plan.slice(1)} plan` : 'Account details appear after the next sign-in')}</div></div></div></div>`)
      : el(`<div class="line"><div class="tile off">${ICONS.note}<span class="name">Spotify</span></div>
          <div class="row"><div class="what"><div class="main"><span class="dot bad"></span>Not signed in</div><div class="sub">${data.client_id ? 'Choose Sign in to Spotify below.' : 'Add your Client ID first.'}</div></div></div></div>`);
    main.append(accountHeading, account);

    const accountSettings = el(`<div class="popup">
      <label class="field"><span>Client ID</span><input type="text" id="sp-client" maxlength="32" spellcheck="false" autocomplete="off" value="${escapeHtml(data.client_id)}">
        <span class="hint">From your app’s settings at developer.spotify.com.</span></label>
      <div class="field flush"><span id="sp-redirect-label">Redirect URI</span>
        <div class="copy-field"><input type="text" readonly value="${escapeHtml(data.redirect_uri)}" aria-labelledby="sp-redirect-label">${mini('copy', 'Copy redirect URI', 'copy-uri')}</div>
        <span class="hint">Add this address to the same Spotify app.</span></div>
    </div>`);
    main.append(accountSettings);

    const signIn = el(`<div class="popup" hidden><h3>Finish signing in</h3>
      <ol class="howto">
        <li>Approve access on the Spotify page that just opened.</li>
        <li>Spotify then opens an address starting with <strong>127.0.0.1</strong> that shows an error. That is expected.</li>
        <li>Copy that whole address from the address bar and paste it here.</li>
      </ol>
      <div class="inline-field"><label class="field"><span>Address after approving</span><input type="url" id="sp-address" placeholder="http://127.0.0.1:8888/callback?code=…" autocomplete="off"></label>
        <button type="button" class="inline-button" id="sp-finish">Finish</button></div>
      <p class="error" id="sp-error" role="alert"></p></div>`);
    main.append(signIn);
    $('#sp-finish', signIn).addEventListener('click', async () => {
      try {
        const result = await api('POST', '/api/spotify/finish', { address: $('#sp-address', signIn).value });
        toast('Signed in', result.message);
        if (main.isConnected && !dirty) show('spotify');
      } catch (error) { $('#sp-error', signIn).textContent = error.message; }
    });

    const form = el(`<div class="popup">
      <div class="settings-list flush">
        <label class="setting check"><span class="what"><span class="main">Show Spotify on the controller</span></span>
          <input type="checkbox" id="sp-enabled" ${data.enabled ? 'checked' : ''}><span class="box"></span></label>
      </div>
      <label class="field gap-above"><span>Name on the controller</span><input type="text" id="sp-name" maxlength="24" value="${escapeHtml(data.name)}"></label>
    </div>`);
    main.append(el('<h2 class="group-title">On the controller</h2>'), form);
    const clientId = $('#sp-client', accountSettings);
    const uri = $('.copy-field input', accountSettings);
    uri.addEventListener('focus', () => uri.select());
    $('.copy-uri', accountSettings).addEventListener('click', async () => {
      uri.select();
      // The bridge is served over plain HTTP, where the async Clipboard API is unavailable.
      let copied = false;
      try { await navigator.clipboard.writeText(uri.value); copied = true; }
      catch { try { copied = document.execCommand('copy'); } catch { copied = false; } }
      toast(copied ? 'Copied' : 'Select and copy', copied ? 'The redirect URI is on the clipboard.' : 'The address is selected; copy it with your keyboard.', !copied);
    });

    const autoplayHeading = el('<h2 class="group-title">Autoplay</h2>');
    const playback = el(`<section class="popup">
      <div class="settings-list flush">
        <label class="setting check"><span class="what"><span class="main">Autoplay similar music</span>
          <span class="sub">When music started from this bridge ends, keep playing related tracks outside the Sonos queue. Music you queue comes first. Turning it off lets the current track finish; Spotify’s own Autoplay setting is unchanged.</span></span>
          <input type="checkbox" id="sp-autoplay" ${data.autoplay ? 'checked' : ''}><span class="box"></span></label>
      </div>
      <div class="strip-head gap-above"><span class="dot sp-playback-dot"></span><span class="sp-playback-status" role="status"></span>
        <button type="button" class="inline-button quiet sp-connect-playback" disabled>Connect playback</button></div>
    </section>`);
    const renderPlaybackConnection = (status) => {
      if (status) playbackConnected = !!status.connected;
      $('.sp-playback-dot', playback).className = `dot sp-playback-dot ${playbackConnected ? 'good' : 'wait'}`;
      $('.sp-playback-status', playback).textContent = playbackConnected
        ? 'Playback connection saved, shared with Spotify folders'
        : 'Autoplay needs a playback connection with the same account';
      const button = $('.sp-connect-playback', playback);
      button.textContent = playbackConnected ? 'Reconnect' : 'Connect playback';
      button.disabled = !menuEditor;
    };
    $('.sp-connect-playback', playback).addEventListener('click', () => menuEditor?.connectPlayback());
    main.append(autoplayHeading, playback);
    renderPlaybackConnection();

    const menuHost = el('<div></div>');
    main.append(menuHost);

    const syncModeVisibility = () => {
      const sonosManaged = selectedMode === 'sonos';
      sonosInfo.hidden = !sonosManaged;
      accountHeading.hidden = sonosManaged;
      account.hidden = sonosManaged;
      accountSettings.hidden = sonosManaged;
      autoplayHeading.hidden = sonosManaged;
      playback.hidden = sonosManaged;
      menuHost.hidden = sonosManaged;
      if (sonosManaged) signIn.hidden = true;
    };
    syncModeVisibility();

    const values = () => ({ mode: selectedMode, enabled: $('#sp-enabled', form).checked,
      name: $('#sp-name', form).value.trim(), client_id: clientId.value.trim(),
      autoplay: $('#sp-autoplay', playback).checked });
    let baseline = values(), saving = false;
    const hasMenuChanges = () => selectedMode === 'bridge' && !!menuDraft;
    const settingsDirty = () => Object.keys(changedFields(values(), baseline)).length > 0;
    const publicSettings = ({ mode, enabled, name, autoplay }) => ({ mode, enabled, name, autoplay });
    const draft = trackDraft(() => [data.account_revision, data.authorized, publicSettings(baseline)], () => {
      if (data.authorized && !data.account_revision) return null;
      const settings = publicSettings(values());
      const menu = hasMenuChanges() ? menuDraft : null;
      return menu || Object.keys(changedFields(settings, baseline)).length ? { settings, menu } : null;
    });
    if (draft) {
      selectedMode = draft.settings.mode;
      $(`input[value="${selectedMode}"]`, modeBox).checked = true;
      $('#sp-enabled', form).checked = draft.settings.enabled;
      $('#sp-name', form).value = draft.settings.name;
      $('#sp-autoplay', playback).checked = draft.settings.autoplay;
      syncModeVisibility();
    }
    const save = async () => {
      if (saving || menuBusy || (hasMenuChanges() && !menuEditor)) return;
      // Capture both parts before the menu request. The settings stay editable while it saves.
      const submitted = values(), changes = changedFields(submitted, baseline);
      const saveMenu = hasMenuChanges();
      saving = true;
      update();
      try {
        let result = saveMenu ? await menuEditor.save() : null;
        if (!main.isConnected || (saveMenu && !result)) return;
        if (Object.keys(changes).length) {
          result = await api('PUT', '/api/spotify', changes);
          if (!main.isConnected) return;
          baseline = submitted;
        }
        toast('Saved', result?.message);
        if (!settingsDirty() && !hasMenuChanges() && !menuBusy) show('spotify');
      } finally {
        saving = false;
        update();
      }
    };
    const update = () => {
      if (!main.isConnected) return;
      const isDirty = settingsDirty();
      const effMenuDirty = hasMenuChanges();
      setDirty(isDirty || effMenuDirty);
      const leftKey = selectedMode === 'sonos' ? null : (
        data.authorized
          ? { label: 'Sign out', disabled: saving || menuBusy || isDirty || effMenuDirty, run: async () => {
              if (!confirm('Sign the bridge out of Spotify? Spotify disappears from the controller until you sign in again.')) return;
              const result = await api('POST', '/api/spotify/sign-out'); toast('Signed out', result.message); if (main.isConnected && !dirty) show('spotify'); } }
          : { label: 'Sign in to Spotify', disabled: !data.client_id || isDirty || saving || menuBusy, run: async () => {
              const tab = window.open('about:blank', '_blank');
              const { url } = await api('POST', '/api/spotify/sign-in');
              if (tab) { tab.opener = null; tab.location = url; } else { location.assign(url); }
              signIn.hidden = false; $('#sp-address', signIn).focus(); } }
      );
      softkeys([
        leftKey,
        null,
        { label: 'Save changes', disabled: saving || menuBusy || (!isDirty && !effMenuDirty) || (effMenuDirty && !menuEditor), run: save },
      ]);
    };
    let loadingMenu = false;
    const loadMenu = async () => {
      if (selectedMode !== 'bridge' || menuEditor || loadingMenu) return;
      loadingMenu = true;
      try {
        menuEditor = await spotifyMenuEditor(menuHost, (value, busy) => {
          if (current === 'spotify' && form.isConnected) { menuDraft = value; menuBusy = busy; update(); }
        }, renderPlaybackConnection, () => $('#sp-name', form).value.trim() || 'Spotify', draft?.menu);
        if (form.isConnected) { renderPlaybackConnection(); update(); }
      } finally { loadingMenu = false; }
    };
    modeBox.addEventListener('change', async (event) => {
      if (event.target.name === 'sp-mode') {
        if (menuDraft && event.target.value === 'sonos' && !confirm('Discard unsaved menu edits if you save Sonos-managed mode?')) {
          $('input[value="bridge"]', modeBox).checked = true;
          return;
        }
        selectedMode = event.target.value;
        syncModeVisibility();
        update();
        await loadMenu();
      }
    });
    form.addEventListener('input', () => { update(); menuEditor?.refreshPreview(); });
    form.addEventListener('change', update);
    clientId.addEventListener('input', update);
    clientId.addEventListener('change', update);
    playback.addEventListener('change', update);
    update();
    await loadMenu();
  },
};

views['music-services'] = {
  title: 'Music Services',
  async open(main, fresh = false) {
    const data = await api('GET', fresh ? '/api/music-services?fresh=1' : '/api/music-services');
    if (!main.isConnected) return;
    main.innerHTML = '';
    const haNote = data.backend === 'ha'
      ? ' In Home Assistant mode, Sonos speakers are detected automatically from Home Assistant; Sonos-only services play on Sonos rooms, while non-Sonos rooms need both bridge Spotify sign-ins for playback.'
      : '';
    main.append(el(`<p class="lede">Choose which services from your Sonos account appear in the CR100 Music menu.${haNote}</p>`));

    const sourceLabels = {
      configured: 'configured host',
      'sonos-backend': 'Sonos household',
      'home-assistant': 'Home Assistant Sonos registry',
      'sonos-hosts': 'Sonos host list',
      ssdp: 'local network discovery',
    };
    const speakerDot = data.error ? 'bad' : (data.speaker_ip ? 'good' : 'wait');
    const speakerTitle = data.speaker_ip
      ? `${data.speaker_name ? `${data.speaker_name} (${data.speaker_ip})` : data.speaker_ip}`
      : 'No Sonos speaker detected';
    const speakerSub = data.error
      ? 'Check the speaker IP and network connection, then refresh.'
      : (data.speaker_ip
          ? `Discovered via ${sourceLabels[data.speaker_source] || data.speaker_source}`
          : 'Enter a Sonos speaker IP below or make sure a Sonos speaker is reachable on the network.');
    const statusCard = el(`<div class="line"><div class="tile ${data.speaker_ip && !data.error ? '' : 'off'}">${ICONS.speaker}<span class="name">Sonos</span></div>
      <div class="row"><div class="what"><div class="main"><span class="dot ${speakerDot}"></span>${escapeHtml(speakerTitle)}${data.error && data.speaker_ip ? ' · Connection failed' : ''}</div>
        <div class="sub">${escapeHtml(speakerSub)}</div>
        ${data.error ? `<details class="service-error"><summary>${CHEVRON}Connection error details</summary><p>${escapeHtml(data.error)}</p></details>` : ''}
      </div></div></div>`);
    main.append(el('<h2 class="group-title">Sonos household source</h2>'), statusCard);

    const settingsBox = el(`<div class="popup">
      <div class="settings-list flush">
        <label class="setting check"><span class="what"><span class="main">Forward Sonos music services to the CR100</span>
          <span class="sub">Expose active household services (such as Plex, Apple Music, Sonos Radio) in the CR100 Music menu.</span></span>
          <input type="checkbox" id="ms-enabled" ${data.enabled ? 'checked' : ''}><span class="box"></span></label>
      </div>
      <label class="field gap-above"><span>Sonos speaker IP (optional)</span>
        <input type="text" id="ms-host" spellcheck="false" autocomplete="off" placeholder="Automatic" value="${escapeHtml(data.host || '')}">
        <span class="hint">Leave blank to auto-detect from your Sonos household or Home Assistant.</span></label>
    </div>`);
    main.append(el('<h2 class="group-title">Forwarding</h2>'), settingsBox);

    const disabledSet = new Set((data.disabled_services || []).map(Number));
    const listBox = el('<div class="popup"><div class="settings-list flush" id="ms-list"></div></div>');
    const listEl = $('#ms-list', listBox);
    if (!data.services || !data.services.length) {
      listEl.append(el('<div class="row"><div class="what"><div class="sub">No configured Sonos music services found yet. Use Refresh after connecting a Sonos speaker.</div></div></div>'));
    } else {
      for (const svc of data.services) {
        if (svc.is_spotify) {
          const modeText = data.spotify_mode === 'sonos'
            ? (svc.needs_reauth || !svc.active ? 'Reauthorize Spotify in the Sonos app'
              : data.spotify_enabled ? 'Sonos-managed (shown on CR100)' : 'Sonos-managed (hidden)')
            : (data.spotify_enabled ? 'Bridge-managed (custom menus & Autoplay)' : 'Bridge-managed (hidden)');
          listEl.append(el(`<div class="row"><div class="what"><div class="main">${escapeHtml(svc.name)}</div>
            <div class="sub">${escapeHtml(modeText)} — <a href="#spotify">Change in Spotify settings</a></div></div></div>`));
        } else if (svc.needs_reauth || !svc.active) {
          listEl.append(el(`<div class="row"><div class="what"><div class="main"><span class="dot wait"></span>${escapeHtml(svc.name)}</div>
            <div class="sub">Needs re-authorization in the official Sonos app before it can be browsed.</div></div></div>`));
        } else {
          listEl.append(el(`<label class="setting check"><span class="what"><span class="main">${escapeHtml(svc.name)}</span>
            <span class="sub">${escapeHtml(svc.auth_type || 'SMAPI')} · ID ${svc.id}</span></span>
            <input type="checkbox" class="ms-service-toggle" data-sid="${svc.id}" ${disabledSet.has(svc.id) ? '' : 'checked'}><span class="box"></span></label>`));
        }
      }
    }
    main.append(el('<h2 class="group-title">Configured household services</h2>'), listBox);

    const values = () => {
      const nextDisabled = new Set(disabledSet);
      for (const input of listBox.querySelectorAll('.ms-service-toggle')) {
        const sid = Number(input.dataset.sid);
        if (input.checked) nextDisabled.delete(sid);
        else nextDisabled.add(sid);
      }
      return {
        enabled: $('#ms-enabled', settingsBox).checked,
        host: $('#ms-host', settingsBox).value.trim(),
        disabled_services: [...nextDisabled].sort((a, b) => a - b),
      };
    };
    const baseline = JSON.stringify(values());
    let saved = baseline, saving = false;
    const update = () => {
      if (!main.isConnected) return;
      const isDirty = JSON.stringify(values()) !== saved;
      setDirty(isDirty);
      softkeys([
        { label: 'Refresh', disabled: saving, run: async () => {
          if (!dirty || confirm('Discard your unsaved Music Services changes?')) await show('music-services', true);
        } },
        null,
        { label: 'Save changes', disabled: saving || !isDirty, run: async () => {
            if (saving) return;
            const submitted = values(), before = JSON.parse(saved);
            const changes = {};
            if (submitted.enabled !== before.enabled) changes.enabled = submitted.enabled;
            if (submitted.host !== before.host) changes.host = submitted.host;
            const wasDisabled = new Set(before.disabled_services), disabled = new Set(submitted.disabled_services);
            const serviceChanges = {};
            for (const id of new Set([...wasDisabled, ...disabled])) {
              if (wasDisabled.has(id) !== disabled.has(id)) serviceChanges[id] = !disabled.has(id);
            }
            if (Object.keys(serviceChanges).length) changes.service_changes = serviceChanges;
            saving = true;
            update();
            try {
              const result = await api('PUT', '/api/music-services', changes);
              if (!main.isConnected) return;
              saved = JSON.stringify(submitted);
              toast('Saved', result?.message);
              if (JSON.stringify(values()) === saved) show('music-services');
            } finally {
              saving = false;
              update();
            }
          } },
      ]);
    };
    settingsBox.addEventListener('input', update);
    settingsBox.addEventListener('change', update);
    listBox.addEventListener('change', update);
    const publicServices = ({ enabled, host, disabled_services }) => ({
      enabled, disabled_services, ...(/^[\w.:[\]-]*$/.test(host) ? { host } : {}),
    });
    const serviceIds = [...listBox.querySelectorAll('.ms-service-toggle')].map(input => input.dataset.sid).sort();
    const savedServices = () => publicServices(JSON.parse(saved));
    const draft = trackDraft(() => [data.backend, savedServices(), serviceIds], () => {
      const edits = changedFields(publicServices(values()), savedServices());
      return Object.keys(edits).length ? edits : null;
    });
    if (draft) {
      if (draft.enabled !== undefined) $('#ms-enabled', settingsBox).checked = draft.enabled;
      if (draft.host !== undefined) $('#ms-host', settingsBox).value = draft.host;
      if (draft.disabled_services) {
        for (const input of listBox.querySelectorAll('.ms-service-toggle')) input.checked = !draft.disabled_services.includes(Number(input.dataset.sid));
      }
    }
    update();
  },
};

// Speaker source ---------------------------------------------------------------------------
views.source = {
  title: 'Speaker source',
  async open(main) {
    const data = await api('GET', '/api/source');
    if (!main.isConnected) return;
    const labels = Object.fromEntries(data.sources.map((s) => [s.name, s.label]));
    let chosen = data.source;
    main.innerHTML = '';
    const choices = el(`<div class="popup" role="radiogroup" aria-labelledby="title">
      <label class="choice"><input type="radio" name="source" value="ha"><span class="what">
        <span class="main">${escapeHtml(labels.ha)}<span class="chip" data-source="ha">In use</span></span>
        <span class="sub">Use Sonos and other media players from Home Assistant.</span></span></label>
      <label class="choice"><input type="radio" name="source" value="sonos"><span class="what">
        <span class="main">${escapeHtml(labels.sonos)}<span class="chip" data-source="sonos">In use</span></span>
        <span class="sub">Discover Sonos speakers directly on your network.</span></span></label>
      </div>`);
    const settings = el('<div></div>');
    main.append(choices, settings);

    const ha = data.home_assistant, sonos = data.sonos;
    const haForm = el(`<div class="popup"><h3>${escapeHtml(labels.ha)}</h3>
      <label class="field"><span>Address</span><input type="url" id="ha-url" value="${escapeHtml(ha.url)}" placeholder="http://homeassistant.local:8123" spellcheck="false"></label>
      <label class="field"><span>Long-lived access token</span><input type="password" id="ha-token" autocomplete="off" placeholder="${ha.token_saved ? 'Saved. Paste a new token to replace it.' : 'Paste a token'}">
        <div class="hint">In Home Assistant: your profile › Security › Long-lived access tokens. A saved token is never shown.</div></label></div>`);
    const sonosForm = el(`<div class="popup"><h3>${escapeHtml(labels.sonos)}</h3>
      <label class="field"><span>Speaker addresses</span><input type="text" id="sonos-hosts" value="${escapeHtml(sonos.hosts.join(', '))}" placeholder="Found automatically" spellcheck="false" autocomplete="off">
        <div class="hint">Leave empty to find speakers automatically. For speakers on another part of the network, enter one or more addresses, like 192.168.1.30.</div></label></div>`);
    const haValues = () => ({ url: $('#ha-url', haForm).value.trim(), token: $('#ha-token', haForm).value.trim() });
    const sonosValues = () => ({ hosts: $('#sonos-hosts', sonosForm).value.trim() });
    let savedUrl = haValues().url, savedHosts = sonosValues().hosts;
    let live = data, saving = false, saveGeneration = 0;
    const haChanged = () => haValues().url !== savedUrl || !!haValues().token;
    const sonosChanged = () => sonosValues().hosts !== savedHosts;
    const status = (name) => {
      const { sonos, home_assistant: ha } = live;
      if (name === 'sonos') {
        if (!sonos.connected) return { dot: 'bad', text: escapeHtml(sonos.error || 'The Sonos speakers are not answering.') };
        const count = sonos.speakers.length;
        return { dot: 'good', text: `${count} Sonos speaker${count === 1 ? '' : 's'} found on this network`, rooms: sonos.speakers };
      }
      if (ha.connected) return { dot: 'good', text: `Connected${ha.version ? ` to Home Assistant ${escapeHtml(ha.version)}` : ''} · ${ha.media_players} media players` };
      if (live.source !== 'ha') return { dot: 'bad', text: 'Not in use. The bridge connects once you choose Home Assistant.' };
      return { dot: 'bad', text: escapeHtml(ha.error || 'Not connected.') };
    };

    const statusPanel = () => {
      const state = status(chosen);
      const health = chosen === live.source ? live.speaker_health : null;
      const chips = (names) => `<ul class="area-map">${names.length ? names.map((name) => `<li>${escapeHtml(name)}</li>`).join('') : '<li class="muted">None</li>'}</ul>`;
      return el(`<div class="popup source-status" role="status"><div class="state-line"><span class="dot ${state.dot}"></span><span>${state.text}</span></div>
        ${state.rooms ? chips(state.rooms) : ''}
        ${health ? `<div class="selected-rooms"><span class="meta">Available to controllers</span>${chips(health.selected)}
          <p class="hint">${escapeHtml(health.message)} <a href="#speakers">Change on Speakers</a></p></div>` : ''}</div>`);
    };
    const render = () => {
      choices.querySelector(`input[value="${chosen}"]`).checked = true;
      settings.replaceChildren(statusPanel(), chosen === 'sonos' ? sonosForm : haForm);
      update();
    };

    const update = () => {
      if (!main.isConnected) return;
      choices.querySelectorAll('[data-source]').forEach(chip => { chip.hidden = chip.dataset.source !== live.source; });
      const isDirty = chosen !== live.source || haChanged() || sonosChanged();
      setDirty(isDirty);
      softkeys([
        { label: 'Test connection', run: async () => {
            const result = chosen === 'sonos' ? await api('POST', '/api/sonos/test', sonosValues())
              : await api('POST', '/api/home-assistant/test', haValues());
            toast(result.ok ? 'Connection works' : 'Connection failed', result.message, !result.ok); } },
        null,
        { label: chosen !== live.source ? `Use ${labels[chosen]}` : 'Save changes', disabled: saving || !isDirty, run: save },
      ]);
    };

    const save = async () => {
      if (saving) return;
      const target = chosen, previous = live.source;
      const haNow = haValues(), sonosNow = sonosValues();
      if (target !== previous && !confirm(`Take the controller's rooms from ${labels[target]}? Your ${labels[previous]} rooms are kept for when you switch back.`)) return;
      ++saveGeneration;
      saving = true;
      update();
      try {
        let result;
        if (haNow.url !== savedUrl || haNow.token) {
          result = await api('PUT', '/api/home-assistant', haNow);
          savedUrl = haNow.url;
          if (haNow.token && haValues().token === haNow.token) $('#ha-token', haForm).value = '';
        }
        if (sonosNow.hosts !== savedHosts) {
          result = await api('PUT', '/api/sonos', sonosNow);
          savedHosts = sonosNow.hosts;
        }
        if (target !== previous) {
          result = await api('PUT', '/api/source', { source: target });
          live.source = target;
        }
        if (!main.isConnected) return;
        refreshStatus();
        toast('Saved', result?.message);
        setTimeout(() => { if (main.isConnected && !dirty && !saving) show('source'); }, 1500);
      } finally {
        saving = false;
        update();
      }
    };

    choices.addEventListener('change', (event) => { chosen = event.target.value; render(); });
    haForm.addEventListener('input', update);
    sonosForm.addEventListener('input', update);
    const publicSource = (source, url, hosts) => {
      const result = { source };
      if (!url || /^https?:\/\/[\w.:[\]-]+\/?$/i.test(url)) result.url = url;
      if (/^[\w.,:\s-]*$/.test(hosts)) result.hosts = hosts;
      return result;
    };
    const savedSource = () => publicSource(live.source, savedUrl, savedHosts);
    const draft = trackDraft(savedSource, () => {
      const edits = changedFields(publicSource(chosen, haValues().url, sonosValues().hosts), savedSource());
      return Object.keys(edits).length ? edits : null;
    });
    if (draft) {
      chosen = draft.source ?? chosen;
      if (draft.url !== undefined) $('#ha-url', haForm).value = draft.url;
      if (draft.hosts !== undefined) $('#sonos-hosts', sonosForm).value = draft.hosts;
    }
    render();
    let polling = false;
    pollTimer = setInterval(async () => {
      if (polling || saving || document.hidden || !main.isConnected) return;
      const generation = saveGeneration;
      polling = true;
      try {
        const fresh = await api('GET', '/api/source');
        if (!main.isConnected || generation !== saveGeneration) return;
        const followSwitch = chosen === live.source && fresh.source !== live.source;
        if (!haChanged()) savedUrl = $('#ha-url', haForm).value = fresh.home_assistant.url;
        if (!sonosChanged()) savedHosts = $('#sonos-hosts', sonosForm).value = fresh.sonos.hosts.join(', ');
        live = fresh;
        if (followSwitch) { chosen = live.source; render(); return; }
        update();
        const old = $('.source-status', settings), next = statusPanel();
        if (!old.contains(document.activeElement) && !old.isEqualNode(next)) old.replaceWith(next);
      } catch { /* Keep the last reading until the next poll. */ }
      finally { polling = false; }
    }, 15000);
  },
};

// Radio ------------------------------------------------------------------------------------
// One settings row: a CR100 check box, or a select on the right.
const settingCheck = (name, label, checked, sub = '') => `<label class="setting check"><span class="what"><span class="main">${label}</span>${
  sub ? `<span class="sub">${sub}</span>` : ''}</span><input type="checkbox" name="${name}" ${checked ? 'checked' : ''}><span class="box"></span></label>`;
const settingSelect = (name, label, options, sub = '') => `<label class="setting"><span class="what"><span class="main">${label}</span>${
  sub ? `<span class="sub">${sub}</span>` : ''}</span><select name="${name}">${options.map(([value, text]) => `<option value="${escapeHtml(value)}">${escapeHtml(text)}</option>`).join('')}</select></label>`;

views.radio = {
  title: 'Radio',
  async open(main) {
    const data = await api('GET', '/api/radio');
    if (!main.isConnected) return;
    const s = data.settings;
    const place = s.location?.label || s.location?.name || '';
    main.innerHTML = `<div class="radio-page">
      <p class="lede">Customize TuneIn stations, podcasts and favorites in the CR100 Radio menu.</p>
      <form id="radio-settings" class="radio-preferences">
        <section class="radio-section"><h2 class="group-title">Browsing</h2>
        <div class="popup"><div class="settings-list flush">
          ${settingSelect('station_order', 'Station order', [['popular', 'Most popular'], ['name', 'By name'], ['provider', 'Directory order']])}
          ${settingSelect('preferred_language', 'Preferred language', [['', 'All languages']], '<span id="radio-language-status" role="status">Loading languages…</span>')}
          ${settingCheck('language_filter', 'Only show the preferred language', s.language_filter)}
          ${settingCheck('show_podcasts', 'Show Podcasts in Radio', s.show_podcasts)}
          ${settingCheck('show_language', 'Show By Language in Radio', s.show_language)}
        </div></div></section>
        <section class="radio-section"><h2 class="group-title">Listening</h2>
        <div class="popup"><div class="settings-list flush">
          ${settingSelect('quality', 'Stream quality', [['auto', 'Automatic'], ['best', 'Best available'], ['low', 'Low bandwidth']])}
          ${settingCheck('automatic_reconnect', 'Reconnect automatically', s.automatic_reconnect)}
          ${settingCheck('episode_resume', 'Resume podcast episodes', s.episode_resume)}
          ${settingCheck('cover_lookup', 'Find missing album covers', s.cover_lookup, 'Album art is always on. When a song cannot be identified, the station or show image is shown.')}
          ${settingCheck('history', 'Keep recently played and recent searches', s.history)}
        </div><p class="error" role="alert"></p></div></section>
        <button type="submit" hidden>Save</button>
      </form>
      <section class="radio-section"><h2 class="group-title">Local Radio</h2>
        <div class="popup">
          <div class="strip-head location-head">${ICONS.pin}<span class="strip-title">${escapeHtml(place || 'Location detected automatically')}</span></div>
          <form id="radio-location" class="location-form">
            <div class="inline-field location-zip">
              <label class="field"><span>U.S. ZIP code</span><input name="zip" inputmode="numeric" pattern="[0-9]{5}" maxlength="5" required></label>
              <button class="inline-button quiet" type="submit">Set</button>
            </div>
            <button class="inline-button quiet" type="button" id="radio-city">Browse places</button>
          </form>
        </div></section>
      <section class="radio-section"><h2 class="group-title">Favorites</h2>
        <div class="popup"><ul class="item-list" id="radio-favorites"></ul></div></section>
      <section class="radio-section"><h2 class="group-title">Custom stations</h2>
        <div class="popup radio-custom-panel"><ul class="item-list" id="radio-custom"></ul>
          <button type="button" class="inline-button quiet" id="radio-add">${ICONS.plus}Add station</button></div></section>
      <section class="radio-section"><h2 class="group-title">Radio data</h2>
        <div class="popup radio-data-actions">
          <div class="radio-actions">
            <button type="button" class="inline-button quiet" id="radio-export">Export data</button>
            <span class="file-pick"><label><input type="file" id="radio-import" accept="application/json,.json"><span class="inline-button quiet">Import data…</span></label></span>
          </div>
          <div class="radio-actions">
            <button type="button" class="inline-button quiet danger" data-radio-action="history-clear">Clear history</button>
            <button type="button" class="inline-button quiet danger" data-radio-action="reset">Reset preferences</button>
          </div>
        </div></section>
    </div>`;
    const form = $('#radio-settings', main);
    const language = form.elements.preferred_language;
    const fields = [...form.elements].filter(f => f.name);
    const snapshot = () => JSON.stringify(fields.map(f => f.type === 'checkbox'
      ? { name: f.name, checked: f.checked } : { name: f.name, value: f.value }));
    const applyFields = entries => {
      for (const { name, value, checked } of entries) {
        const input = form.elements[name];
        if (input === language && value && ![...language.options].some(o => o.value === value)) {
          language.append(new Option('Saved language', value));
        }
        if (input.type === 'checkbox') input.checked = checked;
        else input.value = value;
      }
    };
    const loadSettings = settings => {
      const quality = { best_available: 'best', low_bandwidth: 'low' }[settings.quality] || settings.quality;
      applyFields(fields.map(({ name, type }) => type === 'checkbox' ? { name, checked: settings[name] }
        : { name, value: name === 'quality' ? quality : settings[name] || '' }));
    };
    loadSettings(s);
    let baseline = snapshot();
    api('POST', '/api/radio/language-options', {}).then((result) => {
      if (!language.isConnected) return;
      const selected = language.value;
      language.replaceChildren(new Option('All languages', ''));
      for (const choice of result.languages) language.append(new Option(choice.label, choice.id));
      if (selected && !result.languages.some((choice) => choice.id === selected)) language.append(new Option('Saved language (unavailable now)', selected));
      language.value = selected;
      $('#radio-language-status', main).textContent = '';
    }).catch(() => {
      if (language.isConnected) $('#radio-language-status', main).textContent = 'The language list is unavailable. Your choice is kept; Refresh Radio tries again.';
    });
    const save = async () => {
      const settings = {};
      if (form.ariaBusy === 'true') return;
      const submitted = snapshot();
      const previous = new Map(JSON.parse(baseline).map(f => [f.name, f.checked ?? f.value]));
      for (const field of JSON.parse(submitted)) {
        const value = field.checked ?? field.value;
        if (value !== previous.get(field.name)) settings[field.name] = value;
      }
      if (!Object.keys(settings).length) return;
      form.ariaBusy = 'true'; changed();
      try {
        await api('PUT', '/api/radio', { settings });
        if (!main.isConnected) return;
        baseline = submitted;
        toast('Saved', 'Radio preferences updated.');
      } finally {
        form.ariaBusy = 'false'; changed();
      }
    };
    const reload = () => main.isConnected && show('radio');
    const displayed = {};
    let sequence = 0;
    const newer = (part, revision) => {
      if (revision < displayed[part]) return false;
      displayed[part] = revision;
      return true;
    };
    const act = async (command, body) => {
      const replacing = ['refresh', 'reset', 'import'].includes(command);
      if (replacing && (form.ariaBusy === 'true' || (dirty && !confirm('Discard your unsaved Radio preferences?')))) return;
      const before = replacing ? snapshot() : null;
      const request = ++sequence;
      if (replacing) { form.ariaBusy = 'true'; keys(); }
      try {
        const result = await api('POST', '/api/radio/' + command, body);
        if (!main.isConnected) return;
        if (replacing && snapshot() === before) return reload();
        if (replacing && result.settings) {
          // Keep edits made after confirming the refresh, reset or import.
          const previous = JSON.parse(before);
          const edits = JSON.parse(snapshot()).filter((field, i) => JSON.stringify(field) !== JSON.stringify(previous[i]));
          loadSettings(result.settings);
          baseline = snapshot();
          applyFields(edits); changed();
        }
        // Requests can commit in either order. Each list follows its newest server snapshot.
        const revision = result.revision ?? request;
        const stations = replacing || command === 'custom';
        if ((stations || command.startsWith('favorite-')) && result.favorites && newer('favorites', revision)) renderFavorites(result.favorites);
        if (stations && result.custom_stations && newer('stations', revision)) renderStations(result.custom_stations);
        if ((replacing || command.startsWith('location')) && result.settings && newer('location', revision)) {
          const location = result.settings.location;
          $('.location-head .strip-title', main).textContent = location?.label || location?.name || 'Location detected automatically';
        }
      } finally {
        if (replacing) { form.ariaBusy = 'false'; keys(); }
      }
    };
    let renameDraft = null;
    const preferencesChanged = () => snapshot() !== baseline;
    const keys = () => {
      if (!main.isConnected) return;
      const saving = form.ariaBusy === 'true';
      softkeys([{ label: 'Refresh Radio', disabled: saving, run: () => act('refresh', {}) }, null,
        { label: 'Save changes', disabled: saving || !preferencesChanged(), run: save }]);
    };
    const changed = () => { if (main.isConnected) { setDirty(!!renameDraft || preferencesChanged()); keys(); } };
    form.addEventListener('input', changed);
    form.addEventListener('change', changed);
    form.addEventListener('submit', (event) => { event.preventDefault(); save().catch((e) => toast('Not saved', e.message, true)); });
    const draft = trackDraft(({ rename }) => [baseline, rename && data.favorites.find(item => item.id === rename.id)?.title],
      () => ({ settings: JSON.parse(snapshot()), rename: renameDraft }));
    if (draft) { applyFields(draft.settings); renameDraft = draft.rename; }
    changed();

    $('#radio-location', main).addEventListener('submit', async (event) => {
      event.preventDefault();
      try { await act('location', { zip: event.target.elements.zip.value }); toast('Location updated'); }
      catch (e) { toast('Location not changed', e.message, true); }
    });

    // Browse places: a breadcrumb trail and a list where choosing a place opens it.
    $('#radio-city', main).addEventListener('click', (event) => {
      const overlay = el(`<div class="picker" role="dialog" aria-modal="true" aria-labelledby="radio-city-title"><div class="popup">
        <h2 id="radio-city-title">Choose a place</h2>
        <nav class="crumbs" aria-label="Path"></nav>
        <ul class="place-list"></ul>
        <p class="hint" role="status" data-status></p><p class="error" role="alert"></p>
        <div class="picker-actions"><button type="button" class="inline-button quiet" data-close>Cancel</button>
          <button type="button" class="inline-button" data-use disabled>Use this place</button></div></div></div>`);
      const crumbs = $('.crumbs', overlay), places = $('.place-list', overlay), use = $('[data-use]', overlay);
      const modal = openModal(overlay, event.currentTarget, $('[data-close]', overlay));
      const trail = [{ id: 'r0', label: 'World' }];
      let page = null, generation = 0;
      const load = async () => {
        const token = ++generation, here = trail[trail.length - 1];
        use.disabled = true; use.textContent = 'Use this place';
        crumbs.replaceChildren(...trail.map((step, index) => {
          if (index === trail.length - 1) { const last = el('<span aria-current="location"></span>'); last.textContent = step.label; return last; }
          const crumb = el('<button type="button" class="crumb"></button>');
          crumb.textContent = step.label;
          crumb.addEventListener('click', () => { trail.length = index + 1; load(); });
          return crumb;
        }));
        places.replaceChildren();
        $('[data-status]', overlay).textContent = 'Loading places…'; $('.error', overlay).textContent = '';
        try {
          const result = await api('POST', '/api/radio/location-browse', { id: here.id, ancestors: trail.slice(0, -1).map((step) => step.id) });
          if (token !== generation || !overlay.isConnected) return;
          page = result;
          for (const option of page.locations) {
            const row = el(`<li><button type="button" class="place"><span></span>${CHEVRON}</button></li>`);
            $('span', row).textContent = option.label;
            $('button', row).addEventListener('click', () => { trail.push(option); load(); });
            places.append(row);
          }
          use.disabled = !page.selectable;
          if (page.selectable) use.textContent = `Use ${here.label}`;
          $('[data-status]', overlay).textContent = page.selectable ? 'This place has local stations.' : page.locations.length ? 'Choose a place to open it.' : 'No local stations are listed here.';
          (places.querySelector('button') || (page.selectable ? use : $('[data-close]', overlay))).focus();
        } catch (e) {
          if (token === generation && overlay.isConnected) { $('[data-status]', overlay).textContent = ''; $('.error', overlay).textContent = e.message; }
        }
      };
      use.addEventListener('click', async () => {
        if (!page?.selectable) return;
        use.disabled = true;
        try {
          const here = trail[trail.length - 1];
          await act('location-select', { id: here.id, label: here.label, ancestors: trail.slice(0, -1).map((step) => step.id) });
          modal.close(); toast('Location updated');
        } catch (e) { if (overlay.isConnected) { $('.error', overlay).textContent = e.message; use.disabled = false; } }
      });
      load();
    });

    const favorites = $('#radio-favorites', main);
    let pendingFavorites;
    const renameFavorite = (row, item) => {
      const label = $('.main', row);
      if (!label) return;
      const input = editInPlace(label, { value: item.title, label: `Name for ${item.title}`, maxlength: 250 }, async (title) => {
        const submitted = renameDraft;
        input.replaceWith(label);
        if (pendingFavorites) renderFavorites(pendingFavorites);
        if (title) {
          try { await act('favorite-edit', { id: item.id, title }); } catch (e) { toast('Not renamed', e.message, true); }
        }
        if (renameDraft === submitted) { renameDraft = null; changed(); }
      });
      if (renameDraft?.id === item.id) input.value = renameDraft.title;
      input.addEventListener('input', () => {
        renameDraft = input.value === item.title ? null : { id: item.id, title: input.value };
        changed();
      });
    };
    const favoriteRow = (item, index) => {
      const row = el(`<li class="item"><span class="what"><span class="main"></span><span class="sub"></span></span>
        <span class="tools">${mini('up', `Move ${item.title} up`, '', index ? 'data-action="up"' : 'data-action="up" disabled')}${mini('pencil', `Rename ${item.title}`, '', 'data-action="rename"')}${mini('trash', `Remove ${item.title}`, '', 'data-action="remove"')}</span></li>`);
      $('.main', row).textContent = item.title;
      $('.sub', row).textContent = item.kind;
      row.addEventListener('click', async (event) => {
        const action = event.target.closest('[data-action]')?.dataset.action;
        if (!action) return;
        try {
          if (action === 'remove' && confirm(`Remove ${item.title} from favorites?`)) await act('favorite-remove', { id: item.id });
          if (action === 'up') await act('favorite-edit', { id: item.id, index: index - 1 });
          if (action === 'rename') renameFavorite(row, item);
        } catch (e) { toast('Not changed', e.message, true); }
      });
      return row;
    };
    const renderFavorites = items => {
      if (favorites.querySelector('.rename-input')) { pendingFavorites = items; return; }
      pendingFavorites = null;
      data.favorites = items;
      favorites.replaceChildren(...items.map(favoriteRow));
      if (!items.length) favorites.append(el('<li class="hint">Add stations and shows with Add to Favorites on the controller.</li>'));
    };
    renderFavorites(data.favorites);
    if (renameDraft) {
      const index = data.favorites.findIndex(item => item.id === renameDraft.id);
      if (index >= 0) renameFavorite(favorites.children[index], data.favorites[index]);
    }

    const editStation = (item = null, trigger = $('#radio-add', main)) => {
      const overlay = el(`<div class="picker" role="dialog" aria-modal="true" aria-labelledby="radio-editor-title"><form class="popup">
        <h2 id="radio-editor-title">${item ? 'Edit' : 'Add'} station</h2>
        <label class="field"><span>Name</span><input name="name" required maxlength="250" value="${escapeHtml(item?.title || '')}"></label>
        <div class="inline-field"><label class="field"><span>Stream or playlist URL</span><input name="url" type="url" required value="${escapeHtml(item?.url || '')}"></label>
          <button type="button" class="inline-button quiet" data-test>Test</button></div>
        <p class="hint" data-test-result role="status"></p>
        <label class="field"><span>Station logo URL</span><input name="logo" type="url" value="${escapeHtml(item?.logo || item?.image || '')}"><span class="hint">Optional</span></label>
        <p class="error" role="alert"></p><div class="picker-actions">
        <button type="button" class="inline-button quiet" data-close>Cancel</button><button class="inline-button" type="submit">Save station</button></div></form></div>`);
      const editor = $('form', overlay), modal = openModal(overlay, trigger, editor.elements.name);
      const result = $('[data-test-result]', editor);
      result.hidden = true;
      $('[data-test]', editor).addEventListener('click', async () => {
        $('.error', editor).textContent = ''; result.hidden = false; result.textContent = 'Testing…';
        try { const test = await api('POST', '/api/radio/test-url', { url: editor.elements.url.value }); result.textContent = `Works: ${test.streams.length} stream option${test.streams.length === 1 ? '' : 's'} found. Nothing was played.`; }
        catch (e) { result.hidden = true; $('.error', editor).textContent = e.message; }
      });
      editor.addEventListener('submit', async (event) => {
        event.preventDefault();
        try {
          await act('custom', { operation: item ? 'edit' : 'add', id: item?.id,
            name: editor.elements.name.value, url: editor.elements.url.value, logo: editor.elements.logo.value });
          modal.close();
        } catch (e) { $('.error', editor).textContent = e.message; }
      });
    };
    $('#radio-add', main).addEventListener('click', (event) => editStation(null, event.currentTarget));
    const custom = $('#radio-custom', main);
    const stationRow = item => {
      const row = el(`<li class="item"><span class="what"><span class="main"></span><span class="sub"></span></span>
        <span class="tools">${mini('pencil', `Edit ${item.title}`, 'edit')}${mini('trash', `Delete ${item.title}`, 'delete')}</span></li>`);
      $('.main', row).textContent = item.title;
      $('.sub', row).textContent = item.url;
      $('.edit', row).addEventListener('click', (event) => editStation(item, event.currentTarget));
      $('.delete', row).addEventListener('click', async () => {
        if (!confirm(`Delete ${item.title}?`)) return;
        try {
          await act('custom', { operation: 'delete', id: item.id });
        } catch (e) {
          if (e instanceof ApiError && (e.status === 400 || e.status === 409) && /alarm/i.test(e.message)) {
            if (!confirm(`${e.message}\n\nDisable its alarms and delete ${item.title}?`)) return;
            try { await act('custom', { operation: 'delete', id: item.id, disable_alarms: true }); }
            catch (e2) { toast('Not deleted', e2.message, true); }
            return;
          }
          toast('Not deleted', e.message, true);
        }
      });
      return row;
    };
    const renderStations = items => {
      custom.replaceChildren(...items.map(stationRow));
      if (!items.length) custom.append(el('<li class="hint">Add a stream address to play it from the controller’s Radio menu.</li>'));
    };
    renderStations(data.custom_stations);
    main.querySelectorAll('[data-radio-action]').forEach((button) => button.addEventListener('click', async () => {
      if (!confirm(button.dataset.radioAction === 'reset' ? 'Reset Radio preferences? Favorites and custom stations are kept.' : 'Clear Radio listening and search history?')) return;
      try { await act(button.dataset.radioAction, {}); } catch (e) { toast('Not changed', e.message, true); }
    }));
    $('#radio-export', main).addEventListener('click', async () => {
      try {
        downloadJson('cr100-radio.json', await api('POST', '/api/radio/export', {}));
      } catch (e) { toast('Export failed', e.message, true); }
    });
    $('#radio-import', main).addEventListener('change', async (event) => {
      const file = event.target.files[0]; if (!file || !confirm('Merge this file into your Radio favorites and settings?')) { event.target.value = ''; return; }
      try { await act('import', { data: JSON.parse(await file.text()), merge: true }); } catch (e) { toast('Import failed', e.message, true); }
    });
  },
};

// Alarms -----------------------------------------------------------------------------------
// Days in the CR100's order, Monday first; Sonos numbers them from Sunday = 0.
const ALARM_DAYS = [[1, 'M', 'Monday'], [2, 'T', 'Tuesday'], [3, 'W', 'Wednesday'], [4, 'T', 'Thursday'], [5, 'F', 'Friday'], [6, 'S', 'Saturday'], [0, 'S', 'Sunday']];
const RECURRENCE = { DAILY: 'Every day', WEEKDAYS: 'Weekdays', WEEKENDS: 'Weekends', ONCE: 'Once' };
function alarmDays(recurrence) {
  if (recurrence === 'DAILY') return [0, 1, 2, 3, 4, 5, 6];
  if (recurrence === 'WEEKDAYS') return [1, 2, 3, 4, 5];
  if (recurrence === 'WEEKENDS') return [0, 6];
  const custom = /^ON_(\d+)$/.exec(recurrence || '');
  return custom ? [...custom[1]].map(Number) : [];
}
function alarmDuration(seconds) {
  if (seconds == null) return 'Until stopped';
  const h = Math.floor(seconds / 3600), m = Math.floor(seconds / 60) % 60, s = seconds % 60;
  return [h && `${h} h`, m && `${m} min`, s && `${s} s`].filter(Boolean).join(' ');
}

views.alarms = {
  title: 'Alarms',
  async open(main) {
    const data = await api('GET', '/api/alarms');
    if (!main.isConnected) return;
    const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const roomName = (key) => data.rooms.find((room) => room.key === key || room.udn === key)?.name || 'Unavailable room';
    main.innerHTML = `<div class="alarm-list" id="alarm-list"></div>
      <p class="hint clock-tip">For Snooze and Stop, edit the alarm on each CR100. Save it with this setting enabled.
        <span class="menu-path"><kbd>Advanced</kbd>${CHEVRON}<kbd>Show Clock on this controller</kbd>${CHEVRON}<kbd>Yes</kbd></span></p>`;
    const list = $('#alarm-list', main);
    const refresh = () => main.isConnected && !closeModal && show('alarms');
    const addKey = () => document.querySelector('#softkeys button[data-slot="2"]');
    let alarmDraft = null;
    const restored = trackDraft(({ id }) => {
      const alarm = data.alarms.find(a => a.id === id);
      return [alarm?.revision, alarm?.completed, data.rooms.map(room => [room.key, room.udn]),
        data.sources.map(source => source.media_ref)];
    }, () => alarmDraft);

    const editor = (alarm = null, trigger = addKey(), draft = null) => {
      const sources = data.sources.filter((source) => source.media_ref);
      const selected = alarm?.media_ref || { provider: 'chime', content_id: 'default', account_ref: null };
      const roomOptions = [...data.rooms];
      const selectedRoom = alarm && roomOptions.find((room) => room.key === alarm.room || room.udn === alarm.room);
      if (alarm && !selectedRoom) roomOptions.push({ key: alarm.room, name: `Unavailable room (${alarm.room})`, shown: true });
      const sourceOptions = [{ title: 'Chime', media_ref: { provider: 'chime', content_id: 'default', account_ref: null } }, ...sources];
      if (!sourceOptions.some((source) => JSON.stringify(source.media_ref) === JSON.stringify(selected))) sourceOptions.push({ title: alarm.title, media_ref: selected });
      const recurrence = alarm?.recurrence || 'DAILY';
      const repeats = [...Object.entries(RECURRENCE), ['custom', 'Custom']];
      const repeatMode = RECURRENCE[recurrence] ? recurrence : 'custom';
      const seconds = alarm ? alarm.duration : 3600;
      const lengths = [15, 30, 45, 60, 90, 120, 180, 240].map(minutes => minutes * 60);
      if (seconds != null && !lengths.includes(seconds)) { lengths.push(seconds); lengths.sort((a, b) => a - b); }
      lengths.push(null);
      const zones = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [];
      const volume = alarm?.volume ?? 20;
      const overlay = el(`<div class="picker" role="dialog" aria-modal="true" aria-labelledby="alarm-editor-title"><form class="popup alarm-editor">
        <h2 id="alarm-editor-title">${alarm ? 'Edit' : 'Add'} alarm</h2>
        <label class="field"><span>Time</span><input name="time" type="time" step="1" class="time-input" required value="${escapeHtml(alarm?.time || '07:00:00')}"></label>
        <fieldset class="field segmented"><legend>Repeat</legend><div class="segments">${repeats.map(([value, label]) =>
          `<label><input type="radio" name="recurrence" value="${escapeHtml(value)}" ${value === repeatMode ? 'checked' : ''}><span>${escapeHtml(label)}</span></label>`).join('')}</div></fieldset>
        <fieldset class="field segmented custom-days"><legend>Repeat on</legend>
          <div class="segments">${ALARM_DAYS.map(([day, letter, name]) =>
            `<label><input type="checkbox" name="day" value="${day}" aria-label="${name}" ${alarmDays(recurrence).includes(day) ? 'checked' : ''}><span>${letter}</span></label>`).join('')}</div>
        </fieldset>
        <div class="field-pair">
          <label class="field"><span>Room</span><select name="room" required>${roomOptions.map((r) => `<option value="${escapeHtml(r.key)}">${escapeHtml(r.name)}</option>`).join('')}</select></label>
          <label class="field"><span>Play</span><select name="source">${sourceOptions.map((source, i) => `<option value="${i}">${escapeHtml(source.title)}</option>`).join('')}</select></label>
        </div>
        <label class="field"><span>Volume <output class="volume-value">${volume}</output></span><input name="volume" type="range" min="0" max="100" step="1" value="${volume}" class="level-range"></label>
        <div class="field-pair">
          <label class="field"><span>Plays for</span><select name="duration">${lengths.map(s => `<option value="${s ?? 'unlimited'}" ${s === seconds ? 'selected' : ''}>${alarmDuration(s)}</option>`).join('')}</select></label>
          <label class="field"><span>Timezone</span><input name="timezone" required list="alarm-zones" autocomplete="off" spellcheck="false" value="${escapeHtml(alarm?.timezone || localZone)}">
            <datalist id="alarm-zones">${zones.map((zone) => `<option value="${escapeHtml(zone)}"></option>`).join('')}</datalist></label>
        </div>
        <div class="settings-list">
          ${settingCheck('enabled', 'Alarm on', alarm?.enabled !== false && !alarm?.completed)}
          ${settingCheck('include_linked', 'Include linked rooms', alarm?.include_linked, 'Rooms grouped with this one when the alarm goes off')}
        </div>
        <p class="error" role="alert"></p><div class="picker-actions"><button type="button" class="inline-button quiet" data-close>Cancel</button><button class="inline-button" type="submit">Save alarm</button></div></form></div>`);
      const form = $('form', overlay), modal = openModal(overlay, trigger, form.elements.time, () => {
        alarmDraft = null; setDirty(false);
      });
      if (alarm) form.elements.room.value = selectedRoom?.key || alarm.room;
      form.elements.source.value = String(sourceOptions.findIndex((source) => JSON.stringify(source.media_ref) === JSON.stringify(selected)));
      const fields = ['time', 'timezone', 'room', 'source', 'recurrence', 'volume', 'duration'];
      const snapshot = () => ({
        id: alarm?.id,
        values: Object.fromEntries(fields.map(name => [name, form.elements[name].value])),
        days: [...form.querySelectorAll('[name=day]:checked')].map(day => day.value),
        enabled: form.elements.enabled.checked, include_linked: form.elements.include_linked.checked,
      });
      const baseline = JSON.stringify(snapshot());
      const changed = () => {
        const next = snapshot();
        alarmDraft = JSON.stringify(next) === baseline ? null : next;
        setDirty(!!alarmDraft);
      };
      form.addEventListener('input', changed);
      if (draft) {
        for (const name of fields) form.elements[name].value = draft.values[name];
        for (const day of form.querySelectorAll('[name=day]')) day.checked = draft.days.includes(day.value);
        form.elements.enabled.checked = draft.enabled;
        form.elements.include_linked.checked = draft.include_linked;
        changed();
      }
      const range = form.elements.volume;
      const updateDays = () => { $('.custom-days', form).hidden = form.elements.recurrence.value !== 'custom'; };
      form.addEventListener('change', updateDays);
      updateDays();
      const paint = () => { $('.volume-value', form).textContent = range.value; };
      range.addEventListener('input', paint); paint();
      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        let repeat = form.elements.recurrence.value;
        if (repeat === 'custom') {
          const days = new FormData(form).getAll('day').sort();
          if (!days.length) {
            $('.error', form).textContent = 'Choose at least one day.';
            $('input[name="day"]', form).focus();
            return;
          }
          repeat = 'ON_' + days.join('');
        }
        const submit = $('button[type="submit"]', form);
        form.inert = submit.disabled = true;
        try {
          const length = form.elements.duration.value, room = form.elements.room.value;
          const time = form.elements.time.value, enabled = form.elements.enabled.checked;
          // An explicit enable can rearm a one-time alarm that fired while the editor was open.
          const setEnabled = !alarm || alarm.completed || enabled !== alarm.enabled;
          await api('PUT', '/api/alarms', { ...(alarm ? { id: alarm.id, revision: alarm.revision } : {}),
            time: time.length === 5 ? time + ':00' : time, timezone: form.elements.timezone.value.trim(),
            recurrence: repeat, room: alarm && selectedRoom?.key === room ? alarm.room : room, volume: Number(range.value),
            duration: length === 'unlimited' ? null : Number(length), ...(setEnabled ? { enabled } : {}),
            include_linked: form.elements.include_linked.checked, media_ref: sourceOptions[Number(form.elements.source.value)].media_ref });
          modal.close(); await refresh();
        } catch (e) { $('.error', form).textContent = e.message; form.inert = submit.disabled = false; }
      });
    };

    if (!data.alarms.length) {
      const empty = el(`<div class="popup alarm-empty">${ICONS.clock}<h2>No alarms yet</h2>
        <p>Wake up to a chime or a station from your Radio favorites.</p>
        <button class="inline-button" type="button">Add alarm</button></div>`);
      $('button', empty).addEventListener('click', event => editor(null, event.currentTarget));
      list.append(empty);
    }
    for (const alarm of data.alarms) {
      const days = alarmDays(alarm.recurrence);
      const repeat = RECURRENCE[alarm.recurrence] || ALARM_DAYS.filter(([day]) => days.includes(day)).map(([, , name]) => name).join(', ');
      const enabled = alarm.enabled && !alarm.completed;
      const time = alarm.time.length === 8 && alarm.time.endsWith(':00') ? alarm.time.slice(0, 5) : alarm.time;
      const run = alarm.active_run;
      const active = run?.id && run.room && alarm.run_id === run.id &&
        (run.alarm_id == null || run.alarm_id === alarm.id) && ['playing', 'snoozed', 'uncertain'].includes(run.status);
      const meta = [roomName(alarm.room), alarmDuration(alarm.duration)];
      if (alarm.timezone && alarm.timezone !== localZone) meta.push(alarm.timezone.replace(/_/g, ' '));
      if (active) meta.push(`${{ playing: 'Playing', snoozed: 'Snoozed', uncertain: 'Playback uncertain' }[run.status]} in ${roomName(run.room)}`);
      else if (alarm.last_run) meta.push(`Last run ${alarm.last_run.status}`);
      const card = el(`<article class="popup alarm ${enabled ? '' : 'off'}">
        <div class="alarm-clock">
          <span class="alarm-time">${escapeHtml(time)}</span>
          ${alarm.recurrence === 'ONCE' ? `<span class="alarm-once">${alarm.completed ? 'Once · Completed' : 'Once'}</span>`
            : `<span class="alarm-days" role="img" aria-label="${escapeHtml(repeat)}">${ALARM_DAYS.map(([day, letter]) => `<i class="${days.includes(day) ? 'on' : ''}">${letter}</i>`).join('')}</span>`}
        </div>
        <div class="alarm-what"><div class="main"></div>
          <div class="sub">${escapeHtml(meta.join(' · '))}</div>
          <div class="alarm-volume">${levelBar(Math.round((alarm.volume ?? 0) / 10), 10, `Volume ${alarm.volume}`)}<span class="meta">${escapeHtml(alarm.volume ?? '')}</span></div></div>
        <div class="alarm-tools">
          <label class="check" title="${enabled ? 'Turn off' : 'Turn on'}"><input type="checkbox" class="alarm-enabled" ${enabled ? 'checked' : ''} aria-label="Alarm at ${escapeHtml(time)} on"><span class="box"></span></label>
          ${mini('pencil', 'Edit alarm', 'edit')}${mini('trash', 'Delete alarm', 'delete')}
        </div>
        <div class="alarm-now"><button type="button" class="inline-button quiet small" data-test>Test alarm</button>
          <button type="button" class="inline-button quiet small" data-snooze ${active && run.status === 'playing' ? '' : 'disabled'}>Snooze</button>
          <button type="button" class="inline-button quiet small" data-stop ${active ? '' : 'disabled'}>Stop</button></div>
      </article>`);
      $('.alarm-what .main', card).textContent = alarm.title;
      const reviewed = { id: alarm.id, revision: alarm.revision };
      if (!alarm.id || !alarm.revision) card.querySelectorAll('input, button').forEach(control => { control.disabled = true; });
      $('.edit', card).addEventListener('click', (event) => editor(alarm, event.currentTarget));
      $('.alarm-enabled', card).addEventListener('change', async (event) => {
        const input = event.currentTarget;
        input.disabled = true;
        try { await api('PUT', '/api/alarms', { ...reviewed, enabled: input.checked }); await refresh(); }
        catch (e) { input.checked = !input.checked; input.disabled = false; toast('Alarm not changed', e.message, true); }
      });
      for (const [selector, action] of [['[data-test]', 'test'], ['[data-snooze]', 'snooze'], ['[data-stop]', 'stop'], ['.delete', 'delete']]) $(selector, card).addEventListener('click', async ({ currentTarget: button }) => {
        if (action === 'test' && !confirm(`Play this alarm in ${roomName(alarm.room)} now at ${alarm.volume}% volume?`)) return;
        if (action === 'delete' && !confirm(`Delete the ${time} alarm in ${roomName(alarm.room)}?`)) return;
        const controlRun = action === 'snooze' || action === 'stop';
        if (controlRun && !active) return;
        button.disabled = true;
        try {
          await api('POST', '/api/alarms/' + action, {
            ...reviewed, ...(controlRun ? { run_id: run.id, room: run.room } : { room: alarm.room }),
          });
          if (action === 'test') toast('Alarm test requested', 'Refresh to check playback and stop the alarm.');
          await refresh();
        }
        catch (e) { button.disabled = false; toast('Alarm not changed', e.message, true); }
      });
      list.append(card);
    }
    if (main.isConnected) softkeys([{ label: 'Refresh', run: refresh }, null, data.alarms.length ? { label: 'Add alarm', run: () => editor() } : null]);
    if (restored) editor(data.alarms.find(alarm => alarm.id === restored.id) || null, addKey(), restored);
  },
};

// Bridge -----------------------------------------------------------------------------------
views.bridge = {
  title: 'Bridge',
  async open(main) {
    main.innerHTML = '';
    const software = el(`<section class="popup bridge-software">
      <h3>Software</h3>
      <dl class="meta-grid">
        <div><dt>Installed version</dt><dd data-bridge-version>Loading…</dd></div>
        <div><dt>Commit</dt><dd><code data-bridge-commit>–</code></dd></div>
        <div><dt>Update source</dt><dd data-bridge-source>–</dd></div>
      </dl>
      <label class="field"><span>Update channel</span>
        <select data-bridge-channel disabled>
          <option value="release">Release</option><option value="dev">Dev</option>
        </select>
      </label>
      <div data-bridge-pending hidden>
        <p class="hint">Dev updates continue until the Dev build reaches Release.</p>
        <button type="button" class="inline-button quiet small" data-stay-on-dev>Stay on Dev</button>
      </div>
      <div class="picker-actions"><button type="button" class="inline-button" disabled data-bridge-update>Check for updates</button></div>
      <p class="hint bridge-update-result" role="status"></p><p class="error bridge-update-result" role="alert"></p>
      <dialog class="popup bridge-channel-dialog" aria-labelledby="bridge-channel-title">
        <form method="dialog">
          <h3 id="bridge-channel-title">Switch to Release</h3>
          <p>Keep getting Dev updates until the Dev build reaches Release, or install the current Release build now.</p>
          <div class="picker-actions">
            <button class="inline-button quiet" value="cancel" autofocus>Cancel</button>
            <button class="inline-button" value="now">Go back now</button>
            <button class="inline-button" value="after-merge">Switch after merge</button>
          </div>
        </form>
      </dialog>
    </section>`);
    main.append(software);
    const updateButton = $('[data-bridge-update]', software);
    const channelSelect = $('[data-bridge-channel]', software);
    const stayOnDev = $('[data-stay-on-dev]', software);
    const channelDialog = $('dialog', software);
    const updateMessage = $('[role="status"]', software);
    const updateError = $('[role="alert"]', software);
    const phases = { downloading: 'Downloading bridge update', installing: 'Installing bridge update', restarting: 'Bridge restarting' };
    let bridge = null, offer = null, busy = false, bridgeRequest = 0;
    const renderUpdate = () => {
      const status = bridge?.update?.status;
      const phase = phases[status];
      software.toggleAttribute('data-updating', !!phase);
      channelSelect.disabled = stayOnDev.disabled = updateButton.disabled = busy || !!phase || !bridge?.updates_enabled;
      channelSelect.value = bridge?.channel || 'release';
      $('[data-bridge-pending]', software).hidden = !bridge?.return_to_release;
      $('[data-bridge-source]', software).textContent = bridge ? bridge.repo + ' · ' + bridge.branch : '–';
      updateButton.textContent = offer?.available ? 'Install update' : 'Check for updates';
      updateMessage.textContent = phase ? `${phase} · ${bridge.update.percent ?? 0}%`
        : offer?.available ? `Update available · ${offer.target_short}${offer.summary ? ` · ${offer.summary}` : ''}`
        : offer && !offer.error ? 'No update available on ' + (bridge.channel === 'dev' ? 'Dev.' : 'Release.')
        : bridge && !bridge.updates_enabled ? 'Updates are available from the installed bridge service.' : '';
      if (status === 'failed') updateError.textContent = bridge.update.error || 'Bridge update failed.';
    };
    const refreshBridge = async () => {
      const version = ++bridgeRequest;
      const data = await api('GET', '/api/bridge');
      if (version !== bridgeRequest || !software.isConnected) return;
      bridge = data;
      $('[data-bridge-version]', software).textContent = data.build.version || 'Unknown';
      $('[data-bridge-commit]', software).textContent = data.build.commit || 'Unknown';
      renderUpdate();
    };
    const installUpdate = async () => {
      const { target_commit, repo, branch } = offer;
      updateMessage.textContent = 'Starting bridge update…';
      bridge.update = await api('POST', '/api/bridge/install-update', { target_commit, repo, branch });
      offer = null;
    };
    const confirmInstall = () => {
      const name = bridge.channel === 'dev' ? 'Dev' : 'Release';
      return confirm(`Install ${name} build ${offer.target_short}? The bridge will restart.`);
    };
    const applyOffer = (result) => {
      offer = result;
      const { channel, return_to_release, repo, branch } = result;
      Object.assign(bridge, { channel, return_to_release, repo, branch });
      if (offer.error) updateError.textContent = 'Could not check for bridge updates. ' + offer.error;
    };
    const runUpdateAction = async (action) => {
      ++bridgeRequest;
      busy = true; updateError.textContent = '';
      if (bridge?.update?.status === 'failed') bridge.update = {};
      renderUpdate();
      try {
        await action();
      } catch (error) {
        offer = null;
        updateError.textContent = error.message;
        await refreshBridge().catch(() => {});
      } finally {
        busy = false;
        renderUpdate();
      }
    };
    const changeChannel = (channel, after_merge = false) => runUpdateAction(async () => {
      offer = null;
      updateMessage.textContent = 'Checking for updates…';
      applyOffer(await api('PUT', '/api/bridge/update-channel', { channel, after_merge }));
      renderUpdate();
      if (software.isConnected && offer.available && confirmInstall()) await installUpdate();
    });
    channelSelect.addEventListener('change', () => {
      if (channelSelect.value === 'release') {
        renderUpdate();
        channelDialog.returnValue = 'cancel';
        channelDialog.showModal();
      } else {
        changeChannel('dev');
      }
    });
    channelDialog.addEventListener('close', () => {
      if (channelDialog.returnValue !== 'cancel') {
        changeChannel('release', channelDialog.returnValue === 'after-merge');
      }
    });
    stayOnDev.addEventListener('click', () => changeChannel('dev'));
    updateButton.addEventListener('click', () => {
      if (offer?.available && !confirmInstall()) return;
      runUpdateAction(async () => {
        if (offer?.available) {
          await installUpdate();
        } else {
          updateMessage.textContent = 'Checking for updates…';
          applyOffer(await api('POST', '/api/bridge/check-update', {}));
        }
      });
    });
    refreshBridge().catch((error) => { updateError.textContent = error.message; });
    if (main.isConnected) {
      pollTimer = setInterval(() => {
        if (!document.hidden && $('#gate').hidden && current === 'bridge' && main.isConnected && !busy && phases[bridge?.update?.status]) {
          refreshBridge().catch(() => {});
        }
      }, 2000);
    }

    const passwordSection = el('<div id="pw-section"></div>');
    main.append(passwordSection);
    let passwordDisabled = false;
    const renderPassword = () => {
      if (!main.isConnected) return;
      passwordSection.replaceChildren();
      if (passwordDisabled) {
        const form = el(`<form class="popup"><h3>Bridge password</h3>
          <p>The bridge password is disabled. Anyone on your network can open this page without signing in.</p>
          <label class="field"><span>New password</span><input type="password" id="pw-new" autocomplete="new-password" minlength="8" required><span class="hint">At least 8 characters</span></label>
          <label class="field"><span>Confirm password</span><input type="password" id="pw-confirm" autocomplete="new-password" required></label>
          <p class="error" id="pw-error" role="alert"></p><div class="picker-actions"><button type="submit" class="inline-button">Set password</button></div></form>`);
        passwordSection.append(form);
        const enable = async () => {
          const error = $('#pw-error', form);
          if ($('#pw-new', form).value !== $('#pw-confirm', form).value) { error.textContent = 'The two new passwords are different.'; return; }
          try {
            const result = await api('POST', '/api/password', { password: $('#pw-new', form).value });
            passwordDisabled = Boolean(result.password_disabled);
            toast('Password enabled', result.message);
            renderPassword();
          } catch (e) { error.textContent = e.message; }
        };
        form.addEventListener('submit', (event) => { event.preventDefault(); enable(); });
        return;
      }
      const form = el(`<form class="popup"><div class="password-head"><h3>Bridge password</h3>
        <button type="button" class="inline-button quiet" id="sign-out">Sign out</button></div>
        <p>Changing your password signs out other browsers.</p>
        <label class="field"><span>Current password</span><input type="password" id="pw-current" autocomplete="current-password" required></label>
        <label class="field"><span>New password</span><input type="password" id="pw-new" autocomplete="new-password" minlength="8" required><span class="hint">At least 8 characters</span></label>
        <label class="field"><span>Confirm password</span><input type="password" id="pw-confirm" autocomplete="new-password" required></label>
        <p class="error" id="pw-error" role="alert"></p>
        <div class="picker-actions"><button type="button" class="inline-button quiet danger" id="pw-disable">Disable password</button>
          <button type="submit" class="inline-button">Change password</button></div></form>`);
      passwordSection.append(form);
      const change = async () => {
        const error = $('#pw-error', form);
        if ($('#pw-new', form).value !== $('#pw-confirm', form).value) { error.textContent = 'The two new passwords are different.'; return; }
        try {
          const result = await api('POST', '/api/password', { current: $('#pw-current', form).value, password: $('#pw-new', form).value });
          form.reset(); error.textContent = ''; toast('Password changed', result.message);
        } catch (e) { error.textContent = e.message; }
      };
      const disable = async () => {
        const error = $('#pw-error', form);
        const currentInput = $('#pw-current', form);
        if (!currentInput.value) {
          error.textContent = 'Enter your current password to disable it.';
          currentInput.focus();
          return;
        }
        if (!confirm('Disable the bridge password? Anyone on your network will be able to open and change bridge settings without signing in.')) {
          return;
        }
        error.textContent = '';
        try {
          const result = await api('POST', '/api/password', { current: currentInput.value, disable: true });
          passwordDisabled = Boolean(result.password_disabled);
          toast('Password disabled', result.message);
          renderPassword();
        } catch (e) { error.textContent = e.message; }
      };
      form.addEventListener('submit', (event) => { event.preventDefault(); change(); });
      $('#pw-disable', form).addEventListener('click', disable);
      $('#sign-out', form).addEventListener('click', async () => {
        try { await api('POST', '/api/logout'); showGate(false); }
        catch (error) { toast('Could not sign out', error.message, true); }
      });
    };
    const session = await api('GET', '/api/session').catch(() => ({ password_disabled: false }));
    if (!main.isConnected) return;
    passwordDisabled = Boolean(session.password_disabled);
    renderPassword();

    const tokens = el(`<section class="popup">
      <h3>Controller API tokens</h3>
      <p>Each token can control any paired CR100. <a href="/swagger/" target="_blank" rel="noopener">Docs</a></p>
      <form class="inline-field">
        <label class="field"><span>Token name</span><input name="name" required maxlength="64" placeholder="Home Assistant"></label>
        <button type="submit" class="inline-button">Create token</button>
      </form>
      <label class="field new-controller-token" hidden><span>Copy this token now. It is shown once.</span>
        <input type="text" readonly spellcheck="false" autocomplete="off"></label>
      <p class="error token-error" role="alert"></p>
      <div class="settings-list token-list"></div></section>`);
    main.append(tokens);
    const tokenForm = $('form', tokens);
    const tokenList = $('.token-list', tokens);
    const tokenError = $('.token-error', tokens);
    const created = $('.new-controller-token', tokens);
    const secret = $('input', created);
    const refreshTokens = async () => {
      const data = await api('GET', '/api/controller-api-tokens');
      tokenList.replaceChildren();
      if (!data.tokens.length) tokenList.append(el('<p class="hint">No controller API tokens.</p>'));
      for (const token of data.tokens) {
        const row = el(`<div class="setting"><span class="what"><span class="main"></span></span>
          <button type="button" class="inline-button quiet">Revoke</button></div>`);
        $('.main', row).textContent = token.name;
        const revoke = $('button', row);
        revoke.setAttribute('aria-label', `Revoke ${token.name}`);
        revoke.addEventListener('click', async () => {
          if (!confirm(`Revoke the API token “${token.name}”?`)) return;
          tokenError.textContent = '';
          revoke.disabled = true;
          try {
            await api('POST', `/api/controller-api-tokens/${token.id}/revoke`, {});
            if (created.dataset.id === token.id) {
              created.hidden = true;
              secret.value = '';
            }
            await refreshTokens();
          } catch (error) {
            tokenError.textContent = error.message;
            revoke.disabled = false;
          }
        });
        tokenList.append(row);
      }
    };
    tokenForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const create = $('button', tokenForm);
      create.disabled = true;
      tokenError.textContent = '';
      try {
        const { id, token } = await api('POST', '/api/controller-api-tokens', { name: tokenForm.elements.name.value });
        tokenForm.reset();
        created.dataset.id = id;
        created.hidden = false;
        secret.value = token;
        secret.focus();
        secret.select();
        await refreshTokens();
      } catch (error) {
        tokenError.textContent = error.message;
      } finally {
        create.disabled = false;
      }
    });
    await refreshTokens().catch((error) => { tokenError.textContent = error.message; });
  },
};

// --- status badges --------------------------------------------------------------------------
let statusRequest = 0;
async function refreshStatus() {
  const request = ++statusRequest, session = sessionGeneration;
  const stale = () => request !== statusRequest || session !== sessionGeneration || $('#app').hidden;
  try {
    if ($('#app').hidden) return;
    const o = await api('GET', '/api/overview');
    if (stale()) return;
    const lit = { connected: 4, dozing: 3, searching: 1 }[o.controller] ?? 0;
    const controllerText = { connected: 'Controller radio connected', dozing: 'Controller radio connected, idle',
      searching: 'Controller reconnecting', away: 'Controller asleep or out of range',
      'radio-off': 'Bridge radio is not running', none: 'No controller paired' }[o.controller];
    const badge = $('#badge-controller');
    const state = { connected: 'online', dozing: 'idle', searching: 'searching', away: 'away',
      'radio-off': 'radio off', none: 'unpaired' }[o.controller] || 'unknown';
    badge.innerHTML = `${bars(lit, lit > 1 ? '#076246' : '#874700', '#476380')}<span>CR100 ${state}</span>`;
    badge.setAttribute('aria-label', controllerText); badge.title = controllerText;
    const source = $('#badge-source');
    const healthy = o.source_connected && o.speaker_health?.healthy !== false;
    source.innerHTML = `<span class="dot ${healthy ? 'good' : 'wait'}"></span><span>${escapeHtml(o.source)}${healthy ? '' : o.source_connected ? ' · Check rooms' : ' offline'}</span>`;
    source.href = o.source_connected && !healthy ? '#speakers' : '#source';
    const sourceText = (o.source_connected && o.speaker_health?.message) || (o.source === 'Sonos' ? (o.source_connected ? 'Sonos speakers answering' : 'Sonos speakers not answering')
      : (o.source_connected ? 'Home Assistant connected' : 'Home Assistant not connected'));
    source.setAttribute('aria-label', sourceText); source.title = sourceText;
    $('#status').hidden = false;
  } catch {
    if (!stale()) {
      $('#status').hidden = false;
      for (const link of $('#status').children) {
        link.textContent = link.id === 'badge-source' ? 'Source unknown' : 'Radio unknown';
        link.removeAttribute('aria-label');
        link.title = 'Cannot reach bridge';
      }
    }
  }
}

// --- start ----------------------------------------------------------------------------------
document.querySelectorAll('.menu .icon').forEach((span) => { span.innerHTML = ICONS[span.dataset.icon]; });
const menuButton = $('#menu-toggle');
$('.hardware').addEventListener('click', openControllerPreview);
function menuOpen(open) {
  menuButton.setAttribute('aria-expanded', String(open));
  menuButton.textContent = open ? 'Close' : 'Menu';
}
menuButton.addEventListener('click', () => menuOpen(menuButton.getAttribute('aria-expanded') !== 'true'));
$('.skip').addEventListener('click', () => $('#view').focus());
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && menuButton.getAttribute('aria-expanded') === 'true') {
    menuOpen(false);
    menuButton.focus();
  }
});
$('.menu').addEventListener('click', event => {
  if (!event.target.closest('a')) return;
  menuOpen(false);
  if (menuButton.offsetWidth) $('#view').focus({ preventScroll: true });
});
window.addEventListener('hashchange', () => {
  if ($('#app').hidden) return;
  const route = location.hash.slice(1);
  const target = { 'home-assistant': 'source', password: 'bridge' }[route] || route;
  if (target !== current) show(route);
});

let statusTimer = null;
function start() {
  ++sessionGeneration;
  previewFetchPromises = new Map();  // Preview URLs belong to this signed-in session.
  menuOpen(false);
  $('#app').hidden = false;
  // Discovery can populate the source cache. Read the overview after that first lookup.
  show(location.hash.slice(1) || 'speakers').then(refreshStatus);
  clearInterval(statusTimer);
  statusTimer = setInterval(() => { if (!document.hidden) refreshStatus(); }, 15000);
}

(async () => {
  try {
    const session = await api('GET', '/api/session');
    if (session.authenticated) start(); else showGate(!session.password_set);
  } catch (error) {
    showGate(false);
    $('#gate-error').textContent = error.message;
  }
})();
