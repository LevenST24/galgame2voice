// A page left open on one device (PC) keeps the session it read at startup.
// When the player changes that session on another device (phone, its own
// browser storage) and later comes back, the old page must catch up with the
// server before a save, or that save posts its stale copy of every setting.
import assert from 'node:assert/strict';
import test from 'node:test';
import { initApp } from '../frontend/src/main.js';
import { openSessionSettings } from '../frontend/src/controllers/voice_settings.js';
import { closeAllModals } from '../frontend/src/settings_ui.js';
import { state, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL } from '../frontend/src/store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const KEY = 'gal2voice.chat.v1';
const flush = () => new Promise(resolve => setTimeout(resolve, 20));
const allText = node => [node.textContent, ...(node.children || []).map(allText)].join('\n');

const SESSION_CONTROLS = [
  'sTitle', 'sSystem', 'sVoice', 'sTemp', 'sTopP', 'sFreq', 'sPres', 'sMaxTokens', 'sCtx',
  'sAiAdaptiveVoice', 'sTtsSpeed', 'sTtsTopK', 'sTtsTopP', 'sTtsTemp', 'sSave',
];

function installSessionControls(doc) {
  const controls = {};
  const modal = doc.createElement('div');
  modal.id = 'sessionModal';
  modal.className = 'overlay hidden';
  const dialog = doc.createElement('div');
  dialog.className = 'modal';
  modal.appendChild(dialog);
  doc.body.appendChild(modal);
  controls.sessionModal = modal;
  for (const id of SESSION_CONTROLS) {
    const tag = id === 'sSave' ? 'button' : (id === 'sVoice' || id === 'sAiAdaptiveVoice' ? 'select' : 'input');
    const el = doc.createElement(tag);
    el.id = id;
    doc.body.appendChild(el);
    controls[id] = el;
  }
  return controls;
}

function boot(t, {
  extraRows = [],
  emptyFirst = false,
  initialVisibility = 'visible',
  failVoiceSwitch = false,
  sessionControls = false,
} = {}) {
  const row = {
    id: 's1', title: '和芳乃', voice_profile_id: 7,
    created_at: '2026-12-01 10:00:00', updated_at: '2026-12-01 10:00:00',
    message_count: emptyFirst ? 0 : 4, last_message: emptyFirst ? '' : '晚安',
    settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 7, temperature: 0.7, advPlayerName: '我', advWindowOpacity: 80 },
  };
  const rows = [row, ...extraRows];
  const profiles = [{ id: 7, name: '芳乃', system_prompt: '' }, { id: 8, name: '丛雨', system_prompt: '' }];
  const net = { posts: [], sessionReads: 0, voiceSwitches: 0, failPosts: false, failVoiceSwitch, holdReads: null };
  const doc = fakeDocument();
  doc.querySelectorAll = selector => doc.body.querySelectorAll(selector);
  doc.visibilityState = initialVisibility;
  doc.hidden = initialVisibility === 'hidden';
  const root = doc.createElement('div'); root.id = 'advRoot'; doc.body.appendChild(root);
  const toasts = doc.createElement('div'); toasts.id = 'toastRoot'; doc.body.appendChild(toasts);
  const controls = sessionControls ? installSessionControls(doc) : {};
  const localSessions = rows.map((item, idx) => ({
    id: item.id, title: item.title, createdAt: 1, updatedAt: 1, settings: { ...item.settings },
    messages: idx === 0 && emptyFirst ? [] : [
      { id: `m_${idx * 10 + 1}`, role: 'user', content: '你好', ts: 1 },
      { id: `m_${idx * 10 + 2}`, role: 'assistant', content: '你好呀', ts: 2 },
      { id: `m_${idx * 10 + 3}`, role: 'user', content: '晚安', ts: 3 },
      { id: `m_${idx * 10 + 4}`, role: 'assistant', content: '晚安', ts: 4 },
    ],
  }));
  const storage = new Map([[KEY, JSON.stringify({ sessions: localSessions, activeId: 's1', global: { ...DEFAULT_GLOBAL } })]]);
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
      const found = rows.find(r => r.id === body.id);
      if (found) {
        if (body.title != null) found.title = body.title;
        found.voice_profile_id = body.voice_profile_id;
        if (body.settings != null) found.settings = body.settings;
      }
      return Response.json({ status: 'ok', session: {} });
    }
    if (target.includes('/api/chat/sessions')) {
      net.sessionReads++;
      if (net.holdReads) await net.holdReads;
      return Response.json({ sessions: structuredClone(rows), has_more: false, count: rows.length });
    }
    if (target.includes('/api/voice/switch')) {
      net.voiceSwitches++;
      if (net.failVoiceSwitch) return Response.json({ detail: '引擎未启动' }, { status: 502 });
      return Response.json({ status: 'switched' });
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
  const app = initApp({ dom: { advRoot: root, ...controls }, renderSessionList() {}, showTitle() {} });
  t.after(() => {
    Date.now = realNow;
    closeAllModals();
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
    app, row, rows, net, doc, toasts, controls,
    advance(ms) { skew += ms; },
    show() { setVisibility('visible'); },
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

test('a deferred save during return refresh cannot overwrite another session after switching', async (t) => {
  const s2 = {
    id: 's2', title: '和丛雨', voice_profile_id: 8,
    created_at: '2026-12-01 09:00:00', updated_at: '2026-12-01 09:00:00',
    message_count: 4, last_message: '早安',
    settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 8, temperature: 0.9, advPlayerName: '小红', advWindowOpacity: 90 },
  };
  const page = boot(t, { extraRows: [s2] });
  await page.app.ready;

  let release;
  page.net.holdReads = new Promise(resolve => { release = resolve; });
  await page.leaveAndReturn({ settle: false });

  const panel = page.app.adv.configPanel;
  panel.open();
  panel.controls.advWindowOpacity.value = '45';
  const saving = panel.save();
  // Before the refresh finishes, the player switches to s2.
  await page.app.switchSession('s2');
  page.net.holdReads = null;
  release();
  await saving;
  await flush();

  assert.equal(s2.settings.advWindowOpacity, 90, '另一个会话 s2 的透明度被 s1 延迟保存覆盖了');
  assert.equal(s2.settings.advPlayerName, '小红', '另一个会话 s2 的玩家名被 s1 延迟保存覆盖了');
  assert.equal(page.row.settings.advWindowOpacity, 45, '原会话 s1 仍应保存自己的改动');
});

test('a deferred experience save aborts instead of overwriting another session when the empty session was deleted', async (t) => {
  const s2 = {
    id: 's2', title: '保留的对话', voice_profile_id: 8,
    created_at: '2026-12-01 09:00:00', updated_at: '2026-12-01 09:00:00',
    message_count: 4, last_message: '早安',
    settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 8, temperature: 0.9, advPlayerName: '小红', advWindowOpacity: 90 },
  };
  const page = boot(t, { extraRows: [s2], emptyFirst: true });
  await page.app.ready;

  page.rows.splice(0, 1);
  let release;
  page.net.holdReads = new Promise(resolve => { release = resolve; });
  await page.leaveAndReturn({ settle: false });

  const panel = page.app.adv.configPanel;
  panel.open();
  panel.controls.advWindowOpacity.value = '45';
  const saving = panel.save();
  page.net.holdReads = null;
  release();
  const ok = await saving;
  await flush();

  assert.equal(ok, false);
  assert.equal(page.net.posts.length, 0, '已被删除的会话不应把设置写到切过去的另一个会话');
  assert.equal(s2.settings.advWindowOpacity, 90);
  assert.equal(s2.settings.advPlayerName, '小红');
});

test('a deferred session settings save aborts if return refresh removes a deleted empty session', async (t) => {
  const s2 = {
    id: 's2', title: '保留的对话', voice_profile_id: 8,
    created_at: '2026-12-01 09:00:00', updated_at: '2026-12-01 09:00:00',
    message_count: 4, last_message: '早安',
    settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 8, temperature: 0.9, advPlayerName: '小红', advWindowOpacity: 90 },
  };
  const page = boot(t, { extraRows: [s2], emptyFirst: true, sessionControls: true });
  await page.app.ready;

  // The other device deleted the empty s1.
  page.rows.splice(0, 1);
  let release;
  page.net.holdReads = new Promise(resolve => { release = resolve; });
  await page.leaveAndReturn({ settle: false });

  await openSessionSettings();
  page.controls.sTemp.value = '1.1';
  page.controls.sSave.click();
  await flush();
  assert.equal(page.net.posts.length, 0);

  page.net.holdReads = null;
  release();
  await flush();
  await flush();

  assert.equal(page.net.posts.length, 0, '已被删除的会话不应提交保存');
  const toastText = allText(page.toasts);
  assert.ok(!toastText.includes('设置已保存'), `已删除的会话不应提示保存成功: ${toastText}`);
  assert.match(toastText, /不存在|未保存/);
});

test('returning without a character change does not retry voice switch or spam error toasts', async (t) => {
  const page = boot(t, { failVoiceSwitch: true });
  await page.app.ready;
  await flush();
  page.net.voiceSwitches = 0;
  for (const toast of page.toasts.children) clearTimeout(toast._timer);
  page.toasts.children.length = 0;

  await page.leaveAndReturn();
  await flush();

  assert.equal(page.net.voiceSwitches, 0, '角色未变化时切回页面不应重新请求 /api/voice/switch');
  assert.equal(page.toasts.children.length, 0, `引擎未启动时切回页面不应重复弹出错误提示: ${allText(page.toasts)}`);

  // When the other device DOES change the character, returning switches the voice.
  page.editOnOtherDevice();
  page.net.failVoiceSwitch = false;
  await page.leaveAndReturn();
  await flush();
  assert.equal(page.net.voiceSwitches, 1, '另一台设备换了角色时切回页面应切换引擎音色');
});

test('a tab opened in the background refreshes when shown for the first time', async (t) => {
  const page = boot(t, { initialVisibility: 'hidden' });
  await page.app.ready;
  assert.equal(state.sessions[0].settings.voiceProfileId, 7);

  page.editOnOtherDevice();
  page.advance(60_000);
  page.show();
  await flush();

  assert.equal(state.sessions[0].settings.voiceProfileId, 8);
  assert.equal(state.sessions[0].settings.temperature, 1.2);
  assert.equal(state.sessions[0].settings.advPlayerName, '小明');
});
