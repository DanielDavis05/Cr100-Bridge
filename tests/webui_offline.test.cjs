'use strict';
// Run with Node's Playwright package and Chromium installed:
//   node --test tests/webui_offline.test.cjs
// Set CHROMIUM_EXECUTABLE_PATH to use an existing Chromium installation.
// The real page runs against intercepted routes only. No bridge or local server is needed.
const assert = require('node:assert/strict');
const path = require('node:path');
const { test, before, after } = require('node:test');
const { chromium } = require('playwright');

const root = path.resolve(__dirname, '../tools/webui');
const save = '#softkeys button[data-slot="2"]';
const refresh = '#softkeys button[data-slot="0"]';
let browser;
before(async () => { browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE_PATH }); });
after(async () => browser?.close());

function delayed() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

async function open(t, view, handlers) {
  const page = await browser.newPage({ serviceWorkers: 'block' });
  page.setDefaultTimeout(4000);
  const errors = [], writes = [], prompts = [];
  const routes = {
    'GET /api/session': { authenticated: true, password_set: true },
    'POST /api/login': { authenticated: true },
    'GET /api/overview': { source: 'Sonos', source_connected: true, controller: 'none' },
    ...handlers,
  };
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  page.on('pageerror', e => errors.push(e.message));
  page.on('dialog', async dialog => {
    prompts.push(dialog.message());
    if (routes.decline) await dialog.dismiss();
    else await dialog.accept();
  });
  // Drive each polling interval on demand so response ordering is deterministic.
  await page.addInitScript(() => {
    const timers = new Map();
    let next = 0;
    window.setInterval = (callback, ms) => { timers.set(++next, { callback, ms }); return next; };
    window.clearInterval = id => timers.delete(id);
    window.tick = ms => Promise.all([...timers.values()].filter(t => t.ms === ms).map(t => t.callback()));
  });
  await page.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== 'http://bridge.test') {
      errors.push('External request ' + url.origin);
      return route.abort();
    }
    if (url.pathname === '/') return route.fulfill({ path: path.join(root, 'index.html') });
    if (url.pathname.startsWith('/static/')) {
      const asset = url.pathname.slice('/static/'.length);
      if (['app.js', 'app.css', 'controller.svg', 'favicon.svg', 'vendor/dm-sans/dm-sans-latin-wght.woff2'].includes(asset)) {
        return route.fulfill({ path: path.join(root, asset) });
      }
      return route.fulfill({ status: 204 });
    }
    const key = request.method() + ' ' + url.pathname;
    const handler = routes[key];
    if (!handler) {
      errors.push('Unexpected request ' + key);
      return route.fulfill({ status: 404, json: {} });
    }
    const json = request.headers()['content-type'] === 'application/json' ? request.postDataJSON() : null;
    if (request.method() !== 'GET' && key !== 'POST /api/login') writes.push([key, json]);
    const result = typeof handler === 'function' ? await handler(json, request) : handler;
    return route.fulfill(result.httpStatus
      ? { status: result.httpStatus, json: { error: result.error }, headers: result.headers }
      : { json: result });
  });
  await page.goto('http://bridge.test/#' + view);
  await page.locator('#status').waitFor();
  assert.equal(await page.locator('#view .notice[role=alert]').count(), 0);
  const tick = ms => page.evaluate(ms => window.tick(ms), ms);
  const expire = async () => {
    const overview = routes['GET /api/overview'];
    routes['GET /api/overview'] = { httpStatus: 401, headers: { 'X-Bridge-UI': 'newer' } };
    await tick(15000);
    await page.locator('#gate').waitFor();
    assert.ok(await page.isHidden('#app'));
    assert.equal(await page.locator('#view > *').count(), 0);
    routes['GET /api/overview'] = overview;
  };
  const signIn = async () => {
    await page.fill('#gate-password', 'mock-password');
    await page.click('#gate-submit');
    await page.locator('#status').waitFor();
  };
  return { page, routes, writes, prompts, tick, expire, signIn };
}

function speakers() {
  return {
    source: 'sonos', source_connected: true, icons: [], icon_guesses: [], default_icon: 'room',
    library: null, preferred_library: 'sonos:offline', revision: 'rooms-1', airplay: { settings: { max_volume: 80 } },
    speakers: [{ key: 'den', name: 'Den', source_name: 'Den', custom_name: '', custom_icon: '',
      icon: 'room', sonos: true, shown: true, airplay: false }],
  };
}

test('global AirPlay edits omit rooms and room saves carry the reviewed revision and offline library', async t => {
  let revision = 1;
  const { page, writes, routes } = await open(t, 'speakers', {
    'GET /api/speakers': speakers(), 'PUT /api/airplay': {},
    'PUT /api/speakers': () => ({ revision: 'rooms-' + ++revision }),
  });
  await page.fill('#airplay-max-volume', '55');
  await page.click(save);
  await page.waitForSelector(save + ':disabled');
  assert.deepEqual(writes, [['PUT /api/airplay', { max_volume: 55 }]]);
  assert.equal(await page.inputValue('#library'), 'sonos:offline');
  assert.match(await page.textContent('#library option:checked'), /unavailable/);
  await page.locator('.airplay-toggle').check({ force: true });
  await page.click(save);
  await page.waitForSelector('#changes:empty', { state: 'attached' });
  assert.deepEqual(writes[1], ['PUT /api/speakers', { source: 'sonos', revision: 'rooms-1',
    rooms: [{ key: 'den', name: '', icon: '', airplay: true }] }]);
  routes['PUT /api/speakers'] = { httpStatus: 409, error: 'The list changed' };
  await page.locator('.avail-toggle').uncheck({ force: true });
  await page.fill('#airplay-max-volume', '45');
  await page.click(save);
  await page.locator('#toast-text').getByText('The list changed').waitFor();
  assert.deepEqual(writes[2][1], { source: 'sonos', revision: 'rooms-2', rooms: [],
    airplay_settings: { max_volume: 45 } });
  assert.ok(await page.isEnabled(save));
});

test('an offline preferred library can be explicitly cleared even with no speakers online', async t => {
  const { page, writes } = await open(t, 'speakers', {
    'GET /api/speakers': { ...speakers(), speakers: [] },
    'PUT /api/speakers': { revision: 'rooms-2' },
  });
  assert.equal(await page.inputValue('#library'), 'sonos:offline');
  await page.selectOption('#library', '');
  await page.click(save);
  await page.waitForSelector('#changes:empty', { state: 'attached' });
  assert.deepEqual(writes, [['PUT /api/speakers', { source: 'sonos', revision: 'rooms-1', rooms: [], library: null }]]);
});

test('choosing a library and then hiding that speaker makes both choices explicit', async t => {
  const { page, writes } = await open(t, 'speakers', {
    'GET /api/speakers': { ...speakers(), preferred_library: null },
    'PUT /api/speakers': { revision: 'rooms-2' },
  });
  await page.selectOption('#library', 'den');
  await page.click(save);
  await page.waitForSelector('#changes:empty', { state: 'attached' });
  assert.equal(writes[0][1].library, 'den');
  await page.locator('.avail-toggle').uncheck({ force: true });
  assert.equal(await page.inputValue('#library'), '');
  await page.click(save);
  await page.waitForSelector('#changes:empty', { state: 'attached' });
  assert.deepEqual(writes[1][1], { source: 'sonos', revision: 'rooms-2', rooms: [], library: null });
});

test('a restart offers the room draft only on matching configuration and never submits it', async t => {
  const { page, routes, expire, signIn, prompts, writes } = await open(t, 'speakers', { 'GET /api/speakers': speakers() });
  await page.fill('#airplay-max-volume', '35');
  await page.click('.rooms button[aria-label^="Rename"]');
  await page.fill('.rename-input', 'Reading room');
  await expire();
  await signIn();
  assert.match(prompts[0], /Restore/);
  assert.equal(await page.textContent('.room-name .name'), 'Reading room');
  assert.equal(await page.inputValue('#airplay-max-volume'), '35');
  assert.ok(await page.isEnabled(save));
  await expire();
  routes['GET /api/speakers'].revision = 'rooms-2';
  await signIn();
  assert.equal(prompts.length, 1);
  assert.equal(await page.textContent('.room-name .name'), 'Den');
  assert.equal(await page.inputValue('#airplay-max-volume'), '80');
  assert.deepEqual(writes, []);
});

test('superseded overview errors and expired sessions cannot replace new status or reopen sign-in', async t => {
  const { page, routes, tick, expire, signIn } = await open(t, 'speakers', { 'GET /api/speakers': speakers() });
  for (const status of [500, 401]) {
    const late = delayed(), pending = delayed();
    routes['GET /api/overview'] = () => { pending.resolve(); return late.promise; };
    const stale = tick(15000);
    await pending.promise;
    routes['GET /api/overview'] = { source: 'Sonos', source_connected: true, controller: 'connected' };
    if (status === 401) {
      await page.fill('#airplay-max-volume', '40');
      await expire();
      await signIn();
    } else await tick(15000);
    late.resolve({ httpStatus: status });
    await stale;
    assert.ok(await page.isHidden('#gate'));
    assert.match(await page.textContent('#badge-controller'), /online/);
  }
});

const source = () => ({
  source: 'ha', sources: [{ name: 'ha', label: 'Home Assistant' }, { name: 'sonos', label: 'Sonos' }],
  home_assistant: { url: 'http://ha.local:8123', token_saved: true },
  sonos: { hosts: ['den.local'], speakers: [], connected: true },
});

test('sign-in restores the address but drops the token, and a declined draft is discarded', async t => {
  const { page, routes, expire, signIn } = await open(t, 'source', { 'GET /api/source': source() });
  await page.fill('#ha-url', 'http://new.local:8123');
  await page.fill('#ha-token', 'unsaved-token');
  await expire();
  assert.doesNotMatch(await page.evaluate(() => JSON.stringify(loginDraft)), /unsaved-token/);
  await signIn();
  assert.equal(await page.inputValue('#ha-url'), 'http://new.local:8123');
  assert.equal(await page.inputValue('#ha-token'), '');
  await expire();
  routes.decline = true;
  await signIn();
  assert.equal(await page.inputValue('#ha-url'), 'http://ha.local:8123');
  assert.ok(await page.isDisabled(save));
});

test('source writes use the confirmed target and polling follows external changes without erasing local edits', async t => {
  const pending = delayed();
  const { page, writes, routes, tick } = await open(t, 'source', {
    'GET /api/source': source(), 'PUT /api/sonos': () => pending.promise, 'PUT /api/source': {},
  });
  await page.click('[name=source][value=sonos]', { force: true });
  await page.fill('#sonos-hosts', 'first.local');
  await page.click(save);
  await page.fill('#sonos-hosts', 'next.local');
  await page.click('[name=source][value=ha]', { force: true });
  pending.resolve({ message: 'Saved hosts' });
  await page.waitForSelector(save + ':enabled');
  assert.deepEqual(writes, [['PUT /api/sonos', { hosts: 'first.local' }], ['PUT /api/source', { source: 'sonos' }]]);
  assert.match(await page.textContent(save), /Use Home Assistant/);
  await page.click('[name=source][value=sonos]', { force: true });
  assert.equal(await page.inputValue('#sonos-hosts'), 'next.local');
  routes['GET /api/source'] = source();
  await tick(15000);
  assert.ok(await page.isChecked('[name=source][value=ha]'));
  assert.ok(await page.isVisible('[data-source=ha]'));
  await page.click('[name=source][value=sonos]', { force: true });
  assert.equal(await page.inputValue('#sonos-hosts'), 'next.local');
});

test('Music Services saves only its submitted changes and retains the next edit', async t => {
  const pending = delayed();
  const { page, writes, routes } = await open(t, 'music-services', {
    'GET /api/music-services': { backend: 'ha', enabled: true, host: 'old.local', disabled_services: [9],
      services: [{ id: 7, active: true, name: 'Station' }] },
    'PUT /api/music-services': () => pending.promise,
  });
  await page.fill('#ms-host', 'first.local');
  await page.click(save);
  await page.fill('#ms-host', 'later.local');
  pending.resolve({ message: 'Saved' });
  await page.waitForSelector(save + ':enabled');
  assert.equal(await page.inputValue('#ms-host'), 'later.local');
  assert.deepEqual(writes[0][1], { host: 'first.local' });
  await page.fill('#ms-host', 'first.local');
  assert.ok(await page.isDisabled(save));
  routes['PUT /api/music-services'] = {};
  await page.locator('.ms-service-toggle').uncheck({ force: true });
  await page.click(save);
  await page.waitForSelector('#changes:empty', { state: 'attached' });
  assert.deepEqual(writes[1][1], { service_changes: { 7: false } });
});

test('two Music Services tabs submit only the switches they changed', async t => {
  const disabled = new Set([8, 9]);
  const handlers = {
    'GET /api/music-services': () => ({ backend: 'sonos', enabled: true, host: '', disabled_services: [...disabled],
      services: [7, 8].map(id => ({ id, active: true, name: 'Service ' + id })) }),
    'PUT /api/music-services': ({ service_changes }) => {
      for (const [sid, enabled] of Object.entries(service_changes)) {
        if (enabled) disabled.delete(Number(sid)); else disabled.add(Number(sid));
      }
      return {};
    },
  };
  const a = await open(t, 'music-services', handlers), b = await open(t, 'music-services', handlers);
  await a.page.locator('[data-sid="7"]').uncheck({ force: true });
  await b.page.locator('[data-sid="8"]').check({ force: true });
  for (const tab of [a, b]) {
    await tab.page.click(save);
    await tab.page.waitForSelector('#changes:empty', { state: 'attached' });
  }
  assert.deepEqual(a.writes[0][1], { service_changes: { 7: false } });
  assert.deepEqual(b.writes[0][1], { service_changes: { 8: true } });
  assert.deepEqual([...disabled].sort(), [7, 9]);
});

test('Music Services login drafts exclude userinfo and require matching household services', async t => {
  const data = { backend: 'ha', enabled: true, host: 'speaker.local', disabled_services: [],
    services: [{ id: 7, active: true, name: 'Station' }] };
  const { page, expire, signIn, prompts, writes } = await open(t, 'music-services', { 'GET /api/music-services': data });
  await page.fill('#ms-host', 'user:credential@speaker.local');
  await page.locator('.ms-service-toggle').uncheck({ force: true });
  await expire();
  assert.doesNotMatch(await page.evaluate(() => JSON.stringify(loginDraft)), /credential/);
  await signIn();
  assert.equal(await page.inputValue('#ms-host'), 'speaker.local');
  assert.ok(!await page.isChecked('.ms-service-toggle'));
  await expire();
  data.services[0].id = 8;
  await signIn();
  assert.ok(await page.isChecked('.ms-service-toggle'));
  assert.equal(prompts.length, 1);
  assert.deepEqual(writes, []);
});

const menu = mac => ({ controller: { mac }, items: ['search', 'albums', 'playlists', 'tracks'].map(id =>
  ({ id, kind: 'builtin', target: id, label: mac + ' ' + id, locked: false })) });

function spotify() {
  const routes = {
    'GET /api/spotify': { name: 'Spotify', mode: 'bridge', enabled: true, autoplay: false,
      client_id: 'a'.repeat(32), account_revision: 'account-1', authorized: true },
    'GET /api/controllers': { controllers: ['A', 'B', 'C'].map(mac => ({ mac, name: 'Controller ' + mac })) },
    'GET /api/spotify/library': { playlists: [], folders: [] },
  };
  for (const mac of ['A', 'B', 'C']) {
    routes['GET /api/spotify/menu/' + mac] = menu(mac);
    routes['GET /api/spotify/preview/' + mac] = { available: false };
  }
  return routes;
}

test('a failed Spotify switch cannot put back the previous controller or save under its MAC', async t => {
  const late = delayed();
  const { page, writes } = await open(t, 'spotify', {
    ...spotify(), 'GET /api/spotify/menu/B': () => late.promise,
    'PUT /api/spotify/menu/C': body => body,
  });
  await page.fill('#sp-name', 'Renamed service');
  await page.selectOption('.sp-controller', 'B');
  assert.equal(await page.locator('.entry-label').count(), 0);
  assert.ok(await page.isDisabled('.sp-menu-save'));
  assert.ok(await page.isDisabled(save));
  await page.selectOption('.sp-controller', 'C');
  const label = page.locator('.entry-label').nth(1);
  await label.fill('For C');
  const settled = page.waitForResponse('**/api/spotify/menu/B');
  late.resolve({ httpStatus: 409, error: 'Old selection' });
  await settled;
  await page.click('.sp-menu-save');
  await page.waitForSelector('.sp-menu-save:disabled');
  assert.equal(await page.inputValue('.sp-controller'), 'C');
  assert.equal(await label.inputValue(), 'For C');
  assert.equal(writes.length, 1);
  assert.equal(writes[0][0], 'PUT /api/spotify/menu/C');
  assert.equal(writes[0][1].items[1].label, 'For C');
  assert.ok(await page.isEnabled(save));
});

test('Spotify captures menu and settings together and keeps edits during both writes', async t => {
  const saveMenu = delayed(), saveSettings = delayed();
  const { page, writes } = await open(t, 'spotify', {
    ...spotify(), 'PUT /api/spotify/menu/A': async body => { await saveMenu.promise; return body; },
    'PUT /api/spotify': () => saveSettings.promise,
  });
  const label = page.locator('.entry-label').nth(1);
  await label.fill('First menu');
  await page.fill('#sp-name', 'First name');
  await page.click(save);
  await label.fill('Later menu');
  await page.fill('#sp-name', 'Later name');
  const requested = page.waitForRequest('**/api/spotify');
  saveMenu.resolve();
  await requested;
  await page.locator('#sp-autoplay').check({ force: true });
  saveSettings.resolve({ message: 'Saved the first form' });
  await page.waitForSelector(save + ':enabled');
  assert.equal(writes[0][1].items[1].label, 'First menu');
  assert.deepEqual(writes[1], ['PUT /api/spotify', { name: 'First name' }]);
  assert.equal(await page.inputValue('#sp-name'), 'Later name');
  assert.ok(await page.isChecked('#sp-autoplay'));
  assert.equal(await label.inputValue(), 'Later menu');
  assert.ok(await page.isEnabled('.sp-menu-save'));
});

test('Spotify draft restore checks the signed-in account, saved menu and controller', async t => {
  const { page, routes, expire, signIn, prompts } = await open(t, 'spotify', spotify());
  const label = page.locator('.entry-label').nth(1);
  await page.selectOption('.sp-controller', 'B');
  await label.fill('For B');
  await page.fill('#sp-client', 'b'.repeat(32));
  await expire();
  await signIn();
  assert.equal(await page.inputValue('.sp-controller'), 'B');
  assert.equal(await label.inputValue(), 'For B');
  assert.equal(await page.inputValue('#sp-client'), 'a'.repeat(32));
  await expire();
  routes['GET /api/spotify/menu/B'].items[1].label = 'Edited elsewhere';
  await signIn();
  assert.equal(await label.inputValue(), 'Edited elsewhere');
  assert.ok(await page.isDisabled('.sp-menu-save'));
  await label.fill('New private draft');
  await expire();
  routes['GET /api/spotify'].account_revision = 'account-2';
  await signIn();
  assert.equal(prompts.length, 2);
  assert.equal(await page.inputValue('.sp-controller'), 'A');
  assert.equal(await label.inputValue(), 'A albums');
});

test('preview metadata is shared within one controller only and retries after a failed request', async t => {
  const { page, writes, routes } = await open(t, 'spotify', {
    ...spotify(), 'POST /api/spotify/preview/A/fetch': { smapi_url: 'A' },
    'POST /api/spotify/preview/B/fetch': { httpStatus: 503, error: 'Unavailable' },
  });
  const result = await page.evaluate(() => Promise.all(['A', 'A', 'B'].map(async mac => {
    try { return (await fetchPreviewFirmware(mac)).smapi_url; } catch (error) { return error.status; }
  })));
  assert.deepEqual(result, ['A', 'A', 503]);
  assert.equal(writes.length, 2);
  routes['POST /api/spotify/preview/B/fetch'] = { smapi_url: 'B' };
  assert.deepEqual(await page.evaluate(() => fetchPreviewFirmware('B')), { smapi_url: 'B' });
});

function radio() {
  return {
    settings: { quality: 'best_available', station_order: 'popular', preferred_language: '', show_podcasts: true },
    favorites: [{ id: 'station:a', title: 'First', kind: 'station' }, { id: 'station:b', title: 'Next', kind: 'station' }],
    custom_stations: [{ id: 'custom:a', title: 'Stream', url: 'https://example.invalid/test' }],
  };
}

test('Radio list edits, Escape, and location changes retain the unsaved form and omit untouched preferences', async t => {
  const data = radio();
  const { page, writes } = await open(t, 'radio', {
    'GET /api/radio': data, 'POST /api/radio/language-options': { languages: [] },
    'POST /api/radio/favorite-edit': () => { data.favorites.reverse(); return data; },
    'POST /api/radio/custom': () => { data.custom_stations = []; return data; },
    'POST /api/radio/location': () => { data.settings.location = { label: 'New location' }; return data; },
    'PUT /api/radio': {},
  });
  const quality = '#radio-settings [name=quality]';
  assert.equal(await page.inputValue(quality), 'best');
  await page.selectOption(quality, 'low');
  await page.locator('#radio-favorites [data-action=up]').nth(1).click();
  const first = page.locator('#radio-favorites li').first();
  await first.getByText('Next', { exact: true }).waitFor();
  await first.locator('[data-action=rename]').click();
  await page.fill('.rename-input', 'Discard me');
  await page.press('.rename-input', 'Escape');
  assert.equal(await first.locator('.main').textContent(), 'Next');
  await page.click('#radio-custom .delete');
  await page.waitForSelector('#radio-custom .hint');
  await page.fill('#radio-location [name=zip]', '10001');
  await page.click('#radio-location [type=submit]');
  await page.getByText('New location').waitFor();
  assert.equal(await page.inputValue(quality), 'low');
  await page.selectOption(quality, 'best');
  await page.locator('[name=show_podcasts]').uncheck({ force: true });
  await page.click(save);
  await page.waitForSelector('#changes:empty', { state: 'attached' });
  assert.deepEqual(writes.at(-1), ['PUT /api/radio', { settings: { show_podcasts: false } }]);
  assert.equal(writes.filter(([key]) => key.endsWith('favorite-edit')).length, 1);
});

test('a forced sign-in never submits a partial favorite rename and restores it beside the settings', async t => {
  const { page, expire, signIn, writes } = await open(t, 'radio', {
    'GET /api/radio': radio(), 'POST /api/radio/language-options': { languages: [] },
  });
  await page.selectOption('#radio-settings [name=quality]', 'low');
  await page.locator('#radio-favorites [data-action=rename]').first().click();
  await page.fill('.rename-input', 'In progress');
  await expire();
  await signIn();
  assert.equal(await page.inputValue('.rename-input'), 'In progress');
  await page.press('.rename-input', 'Escape');
  assert.equal(await page.locator('#radio-favorites .main').first().textContent(), 'First');
  assert.equal(await page.inputValue('#radio-settings [name=quality]'), 'low');
  assert.ok(await page.isEnabled(save));
  assert.ok(writes.every(([key]) => key.endsWith('/language-options')));
});

test('overlapping Radio removals follow commit revisions even when the first request commits last', async t => {
  const data = radio(), first = delayed();
  const { page, writes } = await open(t, 'radio', {
    'GET /api/radio': data, 'POST /api/radio/language-options': { languages: [] },
    'POST /api/radio/favorite-remove': ({ id }) => id === 'station:a' ? first.promise : { revision: 3, favorites: data.favorites.slice(0, 1) },
  });
  await page.selectOption('#radio-settings [name=quality]', 'low');
  const remove = page.locator('#radio-favorites [data-action=remove]');
  await remove.first().click();
  await remove.last().click();
  await page.waitForSelector('#radio-favorites li:only-child');
  assert.equal(await page.textContent('#radio-favorites .main'), 'First');
  first.resolve({ revision: 4, favorites: [] });
  await page.waitForSelector('#radio-favorites .hint');
  assert.equal(await page.inputValue('#radio-settings [name=quality]'), 'low');
  assert.deepEqual(writes.filter(([key]) => key.endsWith('favorite-remove')).map(([, body]) => body.id), ['station:a', 'station:b']);
});

test('a delayed station deletion updates its own list without undoing a newer favorites edit', async t => {
  const data = radio(), deletion = delayed();
  const { page } = await open(t, 'radio', {
    'GET /api/radio': data, 'POST /api/radio/language-options': { languages: [] },
    'POST /api/radio/custom': () => deletion.promise,
    'POST /api/radio/favorite-edit': { revision: 4, favorites: [...data.favorites].reverse() },
  });
  await page.selectOption('#radio-settings [name=quality]', 'low');
  await page.click('#radio-custom .delete');
  await page.locator('#radio-favorites [data-action=up]').nth(1).click();
  const first = page.locator('#radio-favorites li .main').first();
  await first.getByText('Next', { exact: true }).waitFor();
  deletion.resolve({ revision: 3, favorites: data.favorites, custom_stations: [] });
  await page.waitForSelector('#radio-custom .hint');
  assert.equal(await first.textContent(), 'Next');
  assert.equal(await page.inputValue('#radio-settings [name=quality]'), 'low');
  assert.ok(await page.isEnabled(save));
});

test('Radio normalizes low bandwidth and retains post-submit changes across login', async t => {
  const data = radio(), pending = delayed();
  data.settings.quality = 'low_bandwidth';
  const { page, writes, expire, signIn } = await open(t, 'radio', {
    'GET /api/radio': data, 'POST /api/radio/language-options': { languages: [] },
    'PUT /api/radio': async body => { Object.assign(data.settings, body.settings); await pending.promise; return data; },
  });
  const quality = '#radio-settings [name=quality]';
  assert.equal(await page.inputValue(quality), 'low');
  await page.selectOption(quality, 'auto');
  await page.click(save);
  await page.selectOption(quality, 'best');
  pending.resolve();
  await page.waitForSelector(save + ':enabled');
  assert.deepEqual(writes.at(-1)[1], { settings: { quality: 'auto' } });
  await expire();
  await signIn();
  assert.equal(await page.inputValue(quality), 'best');
  assert.ok(await page.isEnabled(save));
});

function alarms() {
  const alarm = { id: 4, revision: 5, room: 'den', enabled: true, recurrence: 'DAILY', time: '07:30:59',
    duration: null, timezone: 'UTC', title: 'Morning', volume: 15, include_linked: false,
    media_ref: { provider: 'chime', content_id: 'default', account_ref: null } };
  return {
    alarms: [
      { ...alarm, active_run: { id: 'run-a', status: 'playing', room: 'patio' }, run_id: 'run-a' },
      { ...alarm, id: 8, title: 'Earlier', recurrence: 'ONCE', completed: true, duration: 61,
        last_run: { id: 'run-b', status: 'stopped', room: 'den' }, run_id: null, active_run: null },
    ],
    sources: [], rooms: [{ key: 'den', name: 'Den' }, { key: 'patio', name: 'Patio' }],
  };
}

test('alarm controls send the displayed revision and act only on the corresponding active occurrence', async t => {
  const { page, writes } = await open(t, 'alarms', {
    'GET /api/alarms': alarms(), 'POST /api/alarms/test': {}, 'POST /api/alarms/delete': {},
    'POST /api/alarms/stop': {}, 'POST /api/alarms/snooze': {}, 'PUT /api/alarms': {},
  });
  const active = page.locator('.alarm').first(), inactive = page.locator('.alarm').last();
  assert.match(await active.textContent(), /Playing in Patio/);
  assert.match(await inactive.textContent(), /Completed/);
  assert.ok(await inactive.locator('[data-stop]').isDisabled());
  assert.ok(await inactive.locator('[data-snooze]').isDisabled());
  assert.ok(!await inactive.locator('.alarm-enabled').isChecked());
  for (const selector of ['[data-test]', '[data-snooze]', '[data-stop]', '.delete']) {
    const done = page.waitForResponse(r => r.url().endsWith('/api/alarms') && r.request().method() === 'GET');
    await active.locator(selector).click();
    await done;
  }
  await inactive.locator('.alarm-enabled').check({ force: true });
  await page.waitForSelector('.alarm-enabled:enabled');
  const base = { id: 4, revision: 5 };
  assert.deepEqual(writes, [
    ['POST /api/alarms/test', { ...base, room: 'den' }],
    ['POST /api/alarms/snooze', { ...base, room: 'patio', run_id: 'run-a' }],
    ['POST /api/alarms/stop', { ...base, room: 'patio', run_id: 'run-a' }],
    ['POST /api/alarms/delete', { ...base, room: 'den' }],
    ['PUT /api/alarms', { id: 8, revision: 5, enabled: true }],
  ]);
});

test('mismatched occurrences cannot be controlled and an already snoozed alarm can only be stopped', async t => {
  const data = alarms(), active = data.alarms[0];
  data.alarms = [
    { ...active, run_id: 'run-b' },
    { ...active, id: 6, active_run: { ...active.active_run, alarm_id: 7 } },
    { ...active, id: 7, revision: null },
    { ...active, id: 8, active_run: { ...active.active_run, status: 'snoozed' } },
  ];
  const { page, writes } = await open(t, 'alarms', { 'GET /api/alarms': data });
  assert.equal(await page.locator('[data-snooze]:enabled').count(), 0);
  assert.equal(await page.locator('[data-stop]:enabled').count(), 1);
  assert.ok(await page.locator('.alarm').last().locator('[data-stop]').isEnabled());
  assert.equal(await page.locator('.alarm').nth(2).locator('input:enabled, button:enabled').count(), 0);
  assert.deepEqual(writes, []);
});

test('volume-only alarm edits preserve seconds, unlimited playback, and non-minute durations', async t => {
  const { page, writes } = await open(t, 'alarms', { 'GET /api/alarms': alarms(), 'PUT /api/alarms': {} });
  for (const [index, duration] of [null, 61].entries()) {
    await page.locator('.alarm .edit').nth(index).click();
    assert.equal(await page.inputValue('[name=time]'), '07:30:59');
    assert.equal(await page.inputValue('[name=duration]'), duration == null ? 'unlimited' : String(duration));
    await page.fill('[name=volume]', '25');
    await page.click('.alarm-editor button[type=submit]');
    await page.waitForSelector('.alarm-editor', { state: 'detached' });
    const payload = writes[index][1];
    assert.equal(payload.time, '07:30:59');
    assert.equal(payload.duration, duration);
    assert.equal(payload.volume, 25);
    assert.equal(payload.revision, 5);
    assert.ok(!('active_run' in payload || 'last_run' in payload || 'once_date' in payload || 'completed' in payload));
  }
});

test('editing the volume does not re-enable a one-time alarm that fired during editing', async t => {
  const data = alarms();
  data.alarms[1].completed = false;
  const { page, writes } = await open(t, 'alarms', { 'GET /api/alarms': data, 'PUT /api/alarms': {} });
  await page.locator('.alarm .edit').last().click();
  assert.ok(await page.isChecked('.alarm-editor [name=enabled]'));
  data.alarms[1].completed = true;
  await page.fill('[name=volume]', '36');
  await page.click('.alarm-editor button[type=submit]');
  await page.getByText(/Once · Completed/).waitFor();
  assert.equal(writes[0][1].volume, 36);
  assert.ok(!('enabled' in writes[0][1]));
});

test('an alarm draft is offered after login only while its revision still matches', async t => {
  const { page, routes, expire, signIn, writes, prompts } = await open(t, 'alarms', { 'GET /api/alarms': alarms() });
  await page.locator('.alarm .edit').first().click();
  await page.fill('[name=volume]', '26');
  await page.selectOption('[name=room]', 'patio');
  await expire();
  assert.ok(await page.isHidden('.alarm-editor'));
  await signIn();
  assert.equal(await page.inputValue('[name=volume]'), '26');
  assert.equal(await page.inputValue('[name=room]'), 'patio');
  await expire();
  ++routes['GET /api/alarms'].alarms[0].revision;
  await signIn();
  assert.ok(await page.isHidden('.alarm-editor'));
  assert.equal(prompts.length, 1);
  assert.deepEqual(writes, []);
});

const reviewed = { selection_id: 'first', sha256: 'a'.repeat(64) };
function controllers(firmware) {
  return {
    'GET /api/controllers': { controllers: [{ mac: 'A', name: 'Kitchen', update_prompt_ready: true }],
      household: 'home', pairing: { available: true }, radio_running: true, max_name_length: 30, channel: 6 },
    'GET /api/updates': { controllers: { A: firmware } },
    'GET /api/controllers/A/bootstrap': { bootstrap: { status: 'none' }, firmware_identity: { classification: 'stock' } },
  };
}

test('a slow poll cannot replace a manual refresh and controller names honor the advertised limit', async t => {
  const late = delayed();
  const { page, routes, tick } = await open(t, 'controllers', controllers({ status: 'none' }));
  const initial = routes['GET /api/controllers'];
  const inFlight = delayed();
  routes['GET /api/controllers'] = () => { inFlight.resolve(); return late.promise; };
  await tick(3000);
  await inFlight.promise;
  routes['GET /api/controllers'] = { ...initial, channel: 11, max_name_length: 17 };
  await page.click(refresh);
  await page.waitForFunction(() => document.querySelector('#radio-channel')?.value === '11');
  const settled = page.waitForResponse('**/api/controllers');
  late.resolve({ ...initial, channel: 1 });
  await settled;
  await page.click('.rename-controller');
  assert.equal(await page.getAttribute('.rename-input', 'maxlength'), '17');
  assert.equal(await page.inputValue('#radio-channel'), '11');
});

test('an unfinished controller rename survives sign-in without a PUT and requires the same controller name', async t => {
  const { page, routes, expire, signIn, writes, prompts } = await open(t, 'controllers', controllers({ status: 'none' }));
  await page.click('.rename-controller');
  await page.fill('.rename-input', 'Still typing');
  await expire();
  await signIn();
  assert.equal(await page.inputValue('.rename-input'), 'Still typing');
  await expire();
  routes['GET /api/controllers'].controllers[0].name = 'Renamed elsewhere';
  await signIn();
  assert.equal(prompts.length, 1);
  assert.equal(await page.textContent('.controller .tile .name'), 'Renamed elsewhere');
  assert.deepEqual(writes, []);
});

function components() {
  return { controller: { mac: 'A', name: 'Kitchen' }, visible_components: ['A'],
    components: ['A', 'B', 'C'].map(key => ({ key, kind: 'room', enabled: true, name: 'Room ' + key })) };
}

test('a controller room selection edited during save stays open and can be restored after sign-in', async t => {
  const data = components(), submitted = delayed();
  const { page, writes, expire, signIn } = await open(t, 'controllers', {
    ...controllers({ status: 'none' }),
    'GET /api/controllers/A/components': () => data,
    'PUT /api/controllers/A/components': async body => {
      await submitted.promise;
      data.visible_components = body.visible_components;
      return data;
    },
  });
  const rooms = page.locator('.controller-component-list input');
  const submit = '.controller-component-picker button[type=submit]';
  await page.click('.choose-rooms');
  await rooms.nth(1).check({ force: true });
  await page.click(submit);
  await rooms.nth(2).check({ force: true });
  submitted.resolve();
  await page.waitForSelector(submit + ':enabled');
  assert.ok(await rooms.nth(2).isChecked());
  assert.deepEqual(writes, [['PUT /api/controllers/A/components', { visible_components: ['A', 'B'] }]]);
  await expire();
  assert.ok(await page.isHidden('.controller-component-picker'));
  await signIn();
  assert.ok(await rooms.nth(2).isChecked());
  assert.equal(writes.length, 1);
  await page.click(submit);
  await page.waitForSelector('.controller-component-picker', { state: 'detached' });
  assert.deepEqual(writes[1], ['PUT /api/controllers/A/components', { visible_components: ['A', 'B', 'C'] }]);
});

test('changed controller room selections and inventories invalidate login drafts', async t => {
  const data = components();
  const { page, expire, signIn, prompts, writes } = await open(t, 'controllers', {
    ...controllers({ status: 'none' }), 'GET /api/controllers/A/components': () => data,
  });
  for (const change of [() => { data.visible_components = ['A', 'B']; }, () => { data.components[1].enabled = false; }]) {
    await page.click('.choose-rooms');
    await page.locator('[name=room-visibility][value=all]').check({ force: true });
    await expire();
    change();
    await signIn();
    assert.ok(await page.isHidden('.controller-component-picker'));
  }
  assert.deepEqual(prompts, []);
  assert.deepEqual(writes, []);
});

test('the controller rename field accepts 30 characters and prevents the 31st', async t => {
  const { page, writes } = await open(t, 'controllers', {
    ...controllers({ status: 'none' }), 'PUT /api/controllers/A': {},
  });
  await page.click('.rename-controller');
  await page.keyboard.insertText('a'.repeat(30) + 'b');
  assert.equal(await page.inputValue('.rename-input'), 'a'.repeat(30));
  await page.press('.rename-input', 'Enter');
  await page.getByText('Renamed', { exact: true }).waitFor();
  assert.deepEqual(writes, [['PUT /api/controllers/A', { name: 'a'.repeat(30) }]]);
});

test('automatic offers use the selection and hash returned by the new upload', async t => {
  const fresh = { selection_id: 'fresh', sha256: 'b'.repeat(64) };
  const firmware = { ...fresh, version: '2', status: 'staged', signature_valid: true };
  const { page, writes } = await open(t, 'controllers', {
    ...controllers({ ...reviewed, version: '1', status: 'staged' }),
    'POST /api/controllers/A/firmware': { firmware },
    'POST /api/controllers/A/firmware/install': { firmware: { ...firmware, status: 'armed' }, update_prompt_ready: true },
  });
  await page.setInputFiles('.firmware-file', { name: 'offline.upd', mimeType: 'application/octet-stream', buffer: Buffer.from('fixture') });
  await page.waitForSelector('.firmware-prompt');
  assert.deepEqual(writes, [
    ['POST /api/controllers/A/firmware', null],
    ['POST /api/controllers/A/firmware/install', { ...fresh, force: false, allow_unverified: false }],
  ]);
});

test('offer, prompt and cancellation use the reviewed selection and completed receipts replace prompt notices', async t => {
  const firmware = { ...reviewed, version: '2', firmware_kind: 'official', status: 'staged' };
  const reply = status => ({ firmware: { ...firmware, status }, update_prompt_ready: true });
  const { page, writes, routes, tick } = await open(t, 'controllers', {
    ...controllers(firmware),
    'POST /api/controllers/A/firmware/install': reply('armed'),
    'POST /api/controllers/A/firmware/prompt': reply('armed'),
    'POST /api/controllers/A/firmware/cancel': reply('cancelled'),
  });
  await page.click('.firmware-offer');
  await page.click('.firmware-prompt');
  await page.getByText('Update prompt opened on the CR100.').waitFor();
  routes['GET /api/updates'].controllers.A = reply('downloading').firmware;
  await tick(3000);
  await page.locator('.firmware-status').getByText(/Installing/).waitFor();
  routes['GET /api/updates'].controllers.A = reply('completed').firmware;
  await tick(3000);
  await page.locator('.firmware-status').getByText(/Updated to/).waitFor();
  const replacement = { ...reviewed, selection_id: 'second' };
  routes['GET /api/updates'].controllers.A = { ...firmware, ...replacement };
  await tick(3000);
  await page.click('.firmware-cancel');
  await page.waitForSelector('.firmware-cancel', { state: 'hidden' });
  assert.deepEqual(writes, [
    ['POST /api/controllers/A/firmware/install', { ...reviewed, force: false, allow_unverified: false }],
    ['POST /api/controllers/A/firmware/prompt', reviewed],
    ['POST /api/controllers/A/firmware/cancel', replacement],
  ]);
});

test('declining a stale dialog cancels only the reviewed upload even when the replacement hash matches', async t => {
  const staged = { ...reviewed, version: '2', status: 'staged', signature_valid: false };
  const { page, routes, writes, prompts, tick } = await open(t, 'controllers', {
    ...controllers(staged), decline: true,
    'POST /api/controllers/A/firmware/cancel': { httpStatus: 409, error: 'Review the current firmware' },
  });
  routes['GET /api/updates'].controllers.A = { ...staged, selection_id: 'replacement', status: 'armed' };
  await page.click('.firmware-offer');
  await page.getByText('Review the current firmware').waitFor();
  assert.equal(prompts.length, 1);
  assert.deepEqual(writes, [['POST /api/controllers/A/firmware/cancel', reviewed]]);
  await tick(3000);
  await page.waitForSelector('.firmware-prompt');
  assert.equal(await page.textContent('.firmware-error'), '');
});

test('both upload paths send the original file and report progress, with the public key confined to setup', async t => {
  const sent = [];
  const record = (_, request) => {
    const headers = request.headers();
    sent.push([headers['x-bridge'], headers['x-firmware-name'], headers['x-public-key'], request.postDataBuffer().toString()]);
    return { message: 'Accepted' };
  };
  const { page } = await open(t, 'controllers', {
    ...controllers({ status: 'none' }), 'POST /api/controllers/A/firmware': record, 'POST /api/controllers/A/bootstrap': record,
  });
  const progress = await page.evaluate(async () => {
    // Fulfilled routes never transmit bytes. Supply the browser events that a transfer emits.
    const send = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.send = function (body) {
      this.upload.dispatchEvent(new ProgressEvent('progress', { lengthComputable: false }));
      for (const loaded of [1, body.size]) {
        this.upload.dispatchEvent(new ProgressEvent('progress', { lengthComputable: true, loaded, total: body.size }));
      }
      return send.call(this, body);
    };
    const file = new File(['fixture'], 'test file.upd');
    const key = new File(['test'], 'test.pub');
    const regular = [], setup = [];
    await uploadControllerFirmware('A', file, percent => regular.push(percent));
    await uploadStockBootstrap('A', file, key, percent => setup.push(percent));
    return [regular.slice(0, 2), setup.slice(0, 2)];
  });
  assert.deepEqual(progress, [[14, 100], [14, 100]]);
  assert.deepEqual(sent, [
    ['1', 'test%20file.upd', undefined, 'fixture'],
    ['1', 'test%20file.upd', 'dGVzdA==', 'fixture'],
  ]);
});
