import assert from 'node:assert/strict';
import test from 'node:test';
import {
  createBehaviorSettings,
  parseContentDispositionFilename,
  safePackFilename,
} from '../frontend/src/controllers/behavior_settings.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const settle = () => new Promise((resolve) => setImmediate(resolve));

function setupPackExport(t, { characterId = 7, characterName = '澄川 栞', fetchImpl } = {}) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const doc = fakeDocument();
  const prevDoc = globalThis.document;
  globalThis.document = doc;

  const detailsEl = doc.createElement('details');
  detailsEl.open = true;
  const bodyEl = doc.createElement('div');
  detailsEl.appendChild(bodyEl);
  doc.body.appendChild(detailsEl);

  const toasts = [];
  const fetchCalls = [];
  const ctl = createBehaviorSettings({
    detailsEl,
    bodyEl,
    getCharacterId: () => characterId,
    getCharacterName: () => characterName,
    requestJson: async () => ({
      character_id: characterId,
      character_name: characterName,
      source: 'pack',
      has_pack_folder: true,
      writable: true,
      validation_warning: null,
      config: { version: '1.0' },
    }),
    fetchImpl: async (url, init) => {
      fetchCalls.push({ url: String(url), init });
      return fetchImpl(url, init);
    },
    showToast: (msg, kind) => toasts.push({ msg, kind }),
  });

  t.after(() => {
    ctl.dispose();
    globalThis.document = prevDoc;
  });

  return { doc, detailsEl, bodyEl, toasts, fetchCalls, ctl };
}

test('parseContentDispositionFilename handles UTF-8 filename*, quoted filename, traversal, and fallback', () => {
  assert.equal(
    parseContentDispositionFilename("attachment; filename=\"fallback.zip\"; filename*=UTF-8''%E6%BE%84%E5%B7%9D%20%E6%A0%9E.zip", 'def.zip'),
    '澄川 栞.zip',
  );
  assert.equal(
    parseContentDispositionFilename('attachment; filename="natsume-pack.zip"', 'def.zip'),
    'natsume-pack.zip',
  );
  assert.equal(
    parseContentDispositionFilename('attachment; filename="../../evil/pack.zip"', 'def.zip'),
    'pack.zip',
  );
  assert.equal(
    parseContentDispositionFilename('', safePackFilename('澄川 栞')),
    '澄川_栞.zip',
  );
});

test('导出角色包 button disables during fetch, prevents double-click, sends auth header, downloads Blob and revokes URL', async (t) => {
  const prevWindow = globalThis.window;
  globalThis.window = /** @type {any} */ ({
    sessionStorage: {
      getItem: (k) => (k === 'galgame_console_token' ? 'secret-token-123' : null),
    },
  });
  const createdUrls = [];
  const revokedUrls = [];
  const prevCreate = URL.createObjectURL;
  const prevRevoke = URL.revokeObjectURL;
  URL.createObjectURL = (blob) => {
    const u = `blob:pack-${createdUrls.length + 1}`;
    createdUrls.push({ url: u, blob });
    return u;
  };
  URL.revokeObjectURL = (u) => revokedUrls.push(u);

  t.after(() => {
    globalThis.window = prevWindow;
    URL.createObjectURL = prevCreate;
    URL.revokeObjectURL = prevRevoke;
  });

  let resolveFetch;
  const { doc, bodyEl, toasts, fetchCalls, ctl } = setupPackExport(t, {
    characterId: 42,
    characterName: '澄川 栞',
    fetchImpl: () => new Promise((resolve) => { resolveFetch = resolve; }),
  });

  const clickedLinks = [];
  const origCreate = doc.createElement.bind(doc);
  doc.createElement = (tag) => {
    const el = origCreate(tag);
    if (String(tag).toLowerCase() === 'a') {
      el.click = () => clickedLinks.push({ href: el.href, download: el.download });
    }
    return el;
  };

  await ctl.load();
  await settle();

  const btn = bodyEl.querySelector('[data-behavior-action="export-pack"]');
  assert.ok(btn, 'expected 导出角色包 button');
  assert.equal(btn.className, 'btn ghost');
  assert.equal(btn.textContent, '导出角色包');
  assert.equal(btn.disabled, false);

  // First click starts download and disables button
  btn.click();
  const busyBtn = bodyEl.querySelector('[data-behavior-action="export-pack"]');
  assert.equal(busyBtn.disabled, true);
  assert.equal(busyBtn.textContent, '导出中…');

  // Second click while busy is ignored
  busyBtn.click();
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, '/api/characters/42/export-ticket');
  assert.equal(fetchCalls[0].init.method, 'POST');
  assert.equal(fetchCalls[0].init.headers.get('Authorization'), 'Bearer secret-token-123');

  // Ticket endpoint returns 404 -> falls back to GET /export blob
  resolveFetch({ ok: false, status: 404, async json() { return {}; } });
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(fetchCalls.length, 2);
  assert.equal(fetchCalls[1].url, '/api/characters/42/export');
  assert.equal(fetchCalls[1].init.method, 'GET');

  // Resolve with UTF-8 Content-Disposition and zip blob
  resolveFetch({
    ok: true,
    status: 200,
    headers: new Headers({
      'Content-Disposition': "attachment; filename*=UTF-8''%E6%BE%84%E5%B7%9D%E8%A7%92%E8%89%B2%E5%8C%85.zip",
    }),
    async blob() {
      return new Blob(['PK\x03\x04dummy'], { type: 'application/zip' });
    },
  });
  await settle();

  assert.equal(createdUrls.length, 1);
  assert.equal(clickedLinks.length, 1);
  assert.equal(clickedLinks[0].href, 'blob:pack-1');
  assert.equal(clickedLinks[0].download, '澄川角色包.zip');
  assert.equal(toasts.at(-1)?.kind, 'success');
  assert.match(toasts.at(-1)?.msg || '', /澄川角色包\.zip/);

  // Button re-enabled after download
  const readyBtn = bodyEl.querySelector('[data-behavior-action="export-pack"]');
  assert.equal(readyBtn.disabled, false);
  assert.equal(readyBtn.textContent, '导出角色包');

  // Blob URL revoked cleanly after timeout
  t.mock.timers.tick(1000);
  assert.deepEqual(revokedUrls, ['blob:pack-1']);
});

test('导出角色包 shows friendly error toast on HTTP failure and network error', async (t) => {
  let mode = 'http';
  const { bodyEl, toasts, ctl } = setupPackExport(t, {
    characterId: 7,
    fetchImpl: async () => {
      if (mode === 'network') throw new TypeError('Failed to fetch');
      return {
        ok: false,
        status: 404,
        headers: new Headers(),
        async json() { return { detail: '该角色暂无可导出的本地角色包目录' }; },
      };
    },
  });

  await ctl.load();
  await settle();

  bodyEl.querySelector('[data-behavior-action="export-pack"]').click();
  await settle();
  assert.equal(toasts.at(-1)?.kind, 'error');
  assert.match(toasts.at(-1)?.msg || '', /该角色暂无可导出的本地角色包目录/);
  assert.equal(bodyEl.querySelector('[data-behavior-action="export-pack"]').disabled, false);

  mode = 'network';
  bodyEl.querySelector('[data-behavior-action="export-pack"]').click();
  await settle();
  assert.equal(toasts.at(-1)?.kind, 'error');
  assert.match(toasts.at(-1)?.msg || '', /无法连接本机服务/);
  assert.equal(bodyEl.querySelector('[data-behavior-action="export-pack"]').disabled, false);
});
