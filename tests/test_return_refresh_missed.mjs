// A refresh skipped on return (editor open) must still happen before the next save posts the session.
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

test('a CONFIG panel left open while away does not post stale settings when saved after return', async (t) => {
  const page = boot(t);
  await page.app.ready;
  const panel = page.app.adv.configPanel;
  panel.open();

  // On the phone: switch this chat to 丛雨 and raise the temperature.
  page.editOnOtherDevice();
  await page.leaveAndReturn();

  // Back on the PC, the player only changes the text box opacity and saves.
  panel.controls.advWindowOpacity.value = '50';
  await panel.save();
  await flush();
  await flush();

  const last = page.net.posts.at(-1);
  assert.ok(last, '保存应提交到服务端');
  assert.equal(page.row.settings.advWindowOpacity, 50);
  assert.equal(page.row.voice_profile_id, 8, '另一台设备换成的角色被旧页面改回去了');
  assert.equal(page.row.settings.temperature, 1.2, '另一台设备保存的温度被旧页面覆盖');
});

test('a session settings window left open while away keeps the player name saved on the phone', async (t) => {
  const page = boot(t, { sessionControls: true });
  await page.app.ready;
  await openSessionSettings();
  page.editOnOtherDevice();
  await page.leaveAndReturn();

  page.controls.sTtsSpeed.value = '1.2';
  page.controls.sSave.click();
  await flush();
  await flush();

  assert.ok(page.net.posts.length > 0, '保存应提交到服务端');
  assert.equal(page.row.settings.advPlayerName, '小明', '另一台设备保存的玩家名被旧页面覆盖');
});
