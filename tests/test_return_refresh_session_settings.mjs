// A page left open on one device (PC) keeps the session it read at startup.
// When the player changes that session on another device (phone, its own
// browser storage) and later comes back, the old page must catch up with the
// server before a save, or that save posts its stale copy of every setting.
import assert from 'node:assert/strict';
import test from 'node:test';
import { initApp } from '../frontend/src/main.js';
import { state, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL } from '../frontend/src/store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const KEY = 'gal2voice.chat.v1';
const flush = () => new Promise(resolve => setTimeout(resolve, 20));
const allText = node => [node.textContent, ...(node.children || []).map(allText)].join('\n');

function boot(t) {
  const row = {
    id: 's1', title: '和芳乃', voice_profile_id: 7,
    created_at: '2026-12-01 10:00:00', updated_at: '2026-12-01 10:00:00',
    message_count: 4, last_message: '晚安',
    settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 7, temperature: 0.7, advPlayerName: '我', advWindowOpacity: 80 },
  };
  const profiles = [{ id: 7, name: '芳乃', system_prompt: '' }, { id: 8, name: '丛雨', system_prompt: '' }];
  const net = { posts: [], sessionReads: 0, failPosts: false, holdReads: null };
  const doc = fakeDocument();
  doc.querySelectorAll = selector => doc.body.querySelectorAll(selector);
  doc.visibilityState = 'visible';
  const root = doc.createElement('div'); root.id = 'advRoot'; doc.body.appendChild(root);
  const toasts = doc.createElement('div'); toasts.id = 'toastRoot'; doc.body.appendChild(toasts);
  const storage = new Map([[KEY, JSON.stringify({ sessions: [{
    id: 's1', title: '和芳乃', createdAt: 1, updatedAt: 1, settings: { ...row.settings },
    messages: [{ id: 'm_1', role: 'user', content: '你好', ts: 1 }, { id: 'm_2', role: 'assistant', content: '你好呀', ts: 2 },
      { id: 'm_3', role: 'user', content: '晚安', ts: 3 }, { id: 'm_4', role: 'assistant', content: '晚安', ts: 4 }],
  }], activeId: 's1', global: { ...DEFAULT_GLOBAL } })]]);
  globalThis.document = doc;
  globalThis.localStorage = { getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k) };
  globalThis.location = { origin: 'http://192.168.1.5:8000' };
  globalThis.window = { innerWidth: 1280, location: { search: '', hash: '', origin: 'http://192.168.1.5:8000' },
    sessionStorage: { getItem: () => '', setItem() {}, removeItem() {} }, prompt: () => null };
  globalThis.window.fetch = async (url, options = {}) => {
    const target = String(url);
    if (target.includes('/api/chat/sessions') && (options.method || 'GET') === 'POST') {
      const body = JSON.parse(options.body);
      net.posts.push(body);
      if (net.failPosts) return Response.json({ detail: '本机服务暂时不可用' }, { status: 503 });
      // Same semantics as crud.upsert_session: explicit binding, settings replaced wholesale.
      if (body.title != null) row.title = body.title;
      row.voice_profile_id = body.voice_profile_id;
      if (body.settings != null) row.settings = body.settings;
      return Response.json({ status: 'ok', session: {} });
    }
    if (target.includes('/api/chat/sessions')) {
      net.sessionReads++;
      if (net.holdReads) await net.holdReads;
      return Response.json({ sessions: [structuredClone(row)], has_more: false, count: 1 });
    }
    if (target.includes('/api/chat/history')) return Response.json({ messages: [], has_more: false, count: 0 });
    if (target.includes('/api/voice/profiles')) return Response.json({ profiles, active_profile_id: 7 });
    if (target.includes('/api/providers')) return Response.json({ providers: [], active_provider: null });
    if (target.includes('/api/backgrounds')) return Response.json({ backgrounds: [] });
    return Response.json({});
  };
  globalThis.fetch = (...args) => globalThis.window.fetch(...args);
  const realNow = Date.now;
  let skew = 0;
  Date.now = () => realNow() + skew;
  const app = initApp({ dom: { advRoot: root }, renderSessionList() {}, showTitle() {} });
  t.after(() => {
    Date.now = realNow;
    try { app.conversation.stop(); app.adv?.unmount(); } catch {}
    for (const toast of toasts.children) clearTimeout(toast._timer);
    for (const k of ['document', 'window', 'localStorage', 'fetch', 'location']) delete globalThis[k];
  });
  const setVisibility = value => {
    doc.visibilityState = value;
    doc.hidden = value === 'hidden';
    doc.dispatchEvent({ type: 'visibilitychange' });
  };
  return {
    app, row, net, doc,
    // The player leaves the page for a while (another app, another device) and comes back.
    async leaveAndReturn({ awayMs = 60_000, settle = true } = {}) {
      setVisibility('hidden');
      skew += awayMs;
      setVisibility('visible');
      if (settle) await flush();
    },
    // Meanwhile on the phone: switch this chat to 丛雨, raise temperature, rename the player.
    editOnOtherDevice() {
      row.voice_profile_id = 8;
      row.settings = { ...row.settings, voiceProfileId: 8, temperature: 1.2, advPlayerName: '小明' };
      row.updated_at = '2026-12-01 23:00:00';
    },
  };
}

test('coming back to an old page picks up settings saved on another device before a save', async (t) => {
  const page = boot(t);
  await page.app.ready;
  assert.equal(state.sessions[0].settings.voiceProfileId, 7);

  page.editOnOtherDevice();
  await page.leaveAndReturn();

  // The page shows what the other device saved.
  const session = state.sessions[0];
  assert.equal(session.settings.voiceProfileId, 8);
  assert.equal(session.settings.temperature, 1.2);
  assert.equal(session.settings.advPlayerName, '小明');
  page.app.adv.action('log');
  const logText = allText(page.doc.body);
  assert.ok(logText.includes('丛雨') && logText.includes('小明'), 'LOG 仍显示旧的角色名或玩家名');
  page.app.adv.action('log');
  const panel = page.app.adv.configPanel;
  panel.open();
  assert.equal(panel.controls.advPlayerName.value, '小明');

  // Only the text box opacity changes on this page.
  panel.controls.advWindowOpacity.value = '50';
  await panel.save();
  await flush();

  assert.equal(page.row.settings.advWindowOpacity, 50);
  assert.equal(page.row.voice_profile_id, 8, '另一台设备换成的角色被旧页面改回去了');
  assert.equal(page.row.settings.temperature, 1.2, '另一台设备保存的温度被旧页面覆盖');
  assert.equal(page.row.settings.advPlayerName, '小明', '另一台设备保存的玩家名被旧页面覆盖');
});

test('a quick tab switch does not read the session list again', async (t) => {
  const page = boot(t);
  await page.app.ready;
  const reads = page.net.sessionReads;
  await page.leaveAndReturn({ awayMs: 1000 });
  assert.equal(page.net.sessionReads, reads);
});

test('a save made while the return refresh is still reading waits for it', async (t) => {
  const page = boot(t);
  await page.app.ready;
  page.editOnOtherDevice();
  let release;
  page.net.holdReads = new Promise(resolve => { release = resolve; });
  await page.leaveAndReturn({ settle: false });

  const panel = page.app.adv.configPanel;
  panel.open();
  panel.controls.advWindowOpacity.value = '50';
  const saving = panel.save();
  await flush();
  assert.equal(page.net.posts.length, 0, '刷新还没读到服务端数据时不应先提交旧会话');
  page.net.holdReads = null;
  release();
  await saving;
  await flush();

  assert.equal(page.row.settings.advWindowOpacity, 50);
  assert.equal(page.row.voice_profile_id, 8);
  assert.equal(page.row.settings.temperature, 1.2);
});

test('an unconfirmed local save survives coming back to the page', async (t) => {
  const page = boot(t);
  await page.app.ready;

  // The save on this page did not reach the server before the player left.
  page.net.failPosts = true;
  const panel = page.app.adv.configPanel;
  panel.open();
  panel.controls.advWindowOpacity.value = '30';
  await panel.save();
  panel.close();
  assert.equal(state.sessions[0].unconfirmedSettingsVersion, 1);

  page.editOnOtherDevice();
  page.net.failPosts = false;
  await page.leaveAndReturn();

  assert.equal(state.sessions[0].settings.advWindowOpacity, 30);
  assert.equal(page.row.settings.advWindowOpacity, 30);
});

test('an open settings editor keeps its draft when the player comes back', async (t) => {
  const page = boot(t);
  await page.app.ready;
  const panel = page.app.adv.configPanel;
  panel.open();
  panel.controls.advWindowOpacity.value = '40';

  page.editOnOtherDevice();
  await page.leaveAndReturn();

  assert.equal(panel.isOpen, true);
  assert.equal(panel.controls.advWindowOpacity.value, '40');
  assert.equal(state.sessions[0].settings.advWindowOpacity, 80);
});
