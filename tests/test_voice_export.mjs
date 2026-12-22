import assert from 'node:assert/strict';
import test from 'node:test';
import { createVoiceExport } from '../frontend/src/controllers/voice_export.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

globalThis.localStorage ??= { getItem: () => null, setItem() {}, removeItem() {} };

const settle = async () => { for (let i = 0; i < 12; i += 1) await new Promise((resolve) => setImmediate(resolve)); };
const all = (el) => [el, ...(el.children || []).flatMap(all)];
const textOf = (el) => all(el).map((node) => node.textContent || '').join('\n');

function setup(t, { check = async () => ({ issues: [] }), exportStatus = 200 } = {}) {
  const doc = fakeDocument();
  const prev = { document: globalThis.document, create: URL.createObjectURL, revoke: URL.revokeObjectURL };
  globalThis.document = doc;
  URL.createObjectURL = () => 'blob:pack';
  URL.revokeObjectURL = () => {};
  const downloads = [];
  const create = doc.createElement.bind(doc);
  doc.createElement = (tag) => {
    const el = create(tag);
    if (tag === 'a') el.click = () => downloads.push(el.download);
    return el;
  };
  const toggleBtn = doc.createElement('button');
  const panel = doc.createElement('div');
  panel.classList.add('hidden');
  const view = { profile: { id: 7, name: '琉璃', gpt_weights_path: 'a.ckpt' } };
  const urls = [];
  const toasts = [];
  const ctl = createVoiceExport({
    toggleBtn, panel,
    getProfile: () => view.profile,
    requestJson: async (url, init) => { urls.push(String(url)); return check(url, init); },
    fetchImpl: async (url) => {
      urls.push(String(url));
      return {
        ok: exportStatus < 400, status: exportStatus,
        headers: new Headers({ 'Content-Disposition': "attachment; filename*=UTF-8''%E7%90%89%E7%92%83.zip" }),
        async blob() { return {}; }, async json() { return { detail: '磁盘空间不足' }; },
      };
    },
    showToast: (message, kind) => toasts.push([message, kind]),
  });
  t.after(() => {
    ctl.dispose();
    globalThis.document = prev.document;
    URL.createObjectURL = prev.create;
    URL.revokeObjectURL = prev.revoke;
  });
  const act = (name) => all(panel).find((el) => el.getAttribute?.('data-export-action') === name);
  const light = () => all(panel).find((el) => el.getAttribute?.('data-behavior-field') === 'export_light_pack');
  return { ctl, toggleBtn, panel, view, urls, toasts, downloads, act, light };
}

test('the selected character is checked and then downloaded', async (t) => {
  const ui = setup(t);
  assert.equal(ui.toggleBtn.hidden, false);
  ui.toggleBtn.click();
  assert.equal(ui.panel.classList.contains('hidden'), false);
  ui.act('download').click();
  await settle();
  assert.deepEqual(ui.urls, ['/api/characters/7/check', '/api/characters/7/export']);
  assert.deepEqual(ui.downloads, ['琉璃.zip']);
  assert.deepEqual(ui.toasts, [['已导出角色包：琉璃.zip', 'success']]);
});

test('the light pack option reaches both the check and the download', async (t) => {
  const ui = setup(t);
  ui.toggleBtn.click();
  const box = ui.light();
  box.checked = true;
  box.dispatchEvent({ type: 'change', target: box });
  ui.act('download').click();
  await settle();
  assert.deepEqual(ui.urls, ['/api/characters/7/check?include_weights=false', '/api/characters/7/export?include_weights=false']);
});

test('a problem that must be fixed is listed and nothing is downloaded', async (t) => {
  const ui = setup(t, { check: async () => ({ issues: [{ severity: 'error', code: 'x', message: '缺少参考音频' }] }) });
  ui.toggleBtn.click();
  ui.act('download').click();
  await settle();
  assert.match(textOf(ui.panel), /缺少参考音频/);
  assert.deepEqual(ui.downloads, []);
  assert.equal(ui.act('download').disabled, false);
});

test('a failed download says why and can be tried again', async (t) => {
  const ui = setup(t, { exportStatus: 507 });
  ui.toggleBtn.click();
  ui.act('download').click();
  await settle();
  assert.match(textOf(ui.panel), /磁盘空间不足/);
  assert.equal(ui.act('download').disabled, false);
});

test('built-in characters and an empty selection have no export', (t) => {
  const ui = setup(t);
  ui.toggleBtn.click();
  ui.view.profile = { id: 1, name: '澄川 栞', is_builtin: true };
  ui.ctl.sync();
  assert.equal(ui.toggleBtn.hidden, true);
  assert.equal(ui.panel.classList.contains('hidden'), true);
  ui.view.profile = undefined;
  ui.ctl.sync();
  assert.equal(ui.toggleBtn.hidden, true);
});

test('switching character mid-check drops the old result and does not download it', async (t) => {
  let finish;
  const ui = setup(t, { check: () => new Promise((resolve) => { finish = resolve; }) });
  ui.toggleBtn.click();
  ui.act('download').click();
  await settle();
  ui.view.profile = { id: 8, name: '爱丽丝' };
  ui.ctl.sync();
  finish({ issues: [{ severity: 'warning', code: 'x', message: '琉璃的提示' }] });
  await settle();
  assert.deepEqual(ui.urls, ['/api/characters/7/check']);
  assert.doesNotMatch(textOf(ui.panel), /琉璃的提示/);
  assert.equal(ui.act('download').disabled, false);
});

test('changing the weights clears a check made for the old ones', async (t) => {
  const ui = setup(t, { check: async () => ({ issues: [{ severity: 'warning', code: 'x', message: '会带上 a.ckpt' }] }) });
  ui.toggleBtn.click();
  ui.act('check').click();
  await settle();
  assert.match(textOf(ui.panel), /会带上 a\.ckpt/);
  ui.view.profile = { ...ui.view.profile, gpt_weights_path: 'b.ckpt' };
  ui.ctl.sync();
  assert.doesNotMatch(textOf(ui.panel), /会带上 a\.ckpt/);
});
