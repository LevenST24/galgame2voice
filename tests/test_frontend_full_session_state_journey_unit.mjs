import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  state,
  loadState,
  saveState,
  createSession,
  getActive,
  getSession,
  addMessage,
  autoTitle,
  deleteSession,
  sessionsByRecent,
  exportSessionData,
  prepareSessionImport,
  applySessionImport,
  DEFAULT_SESSION_SETTINGS,
  DEFAULT_GLOBAL,
} from '../frontend/src/store.js';
import {
  normalizeSnapshot,
  portableSnapshot,
  normalizeLines,
} from '../frontend/src/session_data.js';
import {
  normalizeTurnChoices,
  createChoiceOverlay,
} from '../frontend/src/adv/choice_overlay.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { createLineAudioRecovery } from '../frontend/src/controllers/line_audio_recovery.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

function withBrowserStubs(fn) {
  const prevStorage = globalThis.localStorage;
  const prevDocument = globalThis.document;
  const prevNavigatorDesc = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  const mem = new Map();
  globalThis.localStorage = {
    getItem: (k) => (mem.has(k) ? mem.get(k) : null),
    setItem: (k, v) => { mem.set(k, String(v)); },
    removeItem: (k) => { mem.delete(k); },
    clear: () => { mem.clear(); },
  };
  globalThis.document = fakeDocument();
  if (!globalThis.navigator) {
    Object.defineProperty(globalThis, 'navigator', {
      value: { userAgent: 'node-test' },
      configurable: true,
      writable: true,
    });
  }
  try {
    return fn(mem);
  } finally {
    if (prevStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevStorage;
    if (prevDocument === undefined) delete globalThis.document;
    else globalThis.document = prevDocument;
    if (prevNavigatorDesc) Object.defineProperty(globalThis, 'navigator', prevNavigatorDesc);
    else delete globalThis.navigator;
  }
}

test('full session state journey: create -> message -> choices -> backlog -> audio recovery -> export/import -> delete', async () => {
  await withBrowserStubs(async () => {
    state.sessions = [];
    state.activeId = null;
    state.global = { ...DEFAULT_GLOBAL };
    loadState();

    const s1 = createSession('新对话');
    s1.settings.voiceProfileId = 7;
    assert.ok(s1.id);
    assert.equal(getActive()?.id, s1.id);

    const userMsg = addMessage('user', '你好，今天天气怎么样？', s1.id);
    assert.equal(userMsg.role, 'user');
    autoTitle(s1);
    assert.notEqual(s1.title, '新对话');

    const lines = [
      { index: 0, zh: '今天阳光很好。', ja: '今日はいい天気ですね。', emotion: 'happy', act: {}, audio: { status: 'failed', chunks: [] } },
      { index: 1, zh: '我们去散步吧。', ja: '散歩に行きましょう。', emotion: 'neutral', act: {}, audio: { status: 'ready', chunks: [{ index: 0, line: 1, audio_url: '/audio/ok.wav', sentence: '散歩に行きましょう。' }] } },
    ];
    assert.equal(normalizeLines(lines).length, 2);
    const aiMsg = addMessage('assistant', '今天阳光很好。\n我们去散步吧。', s1.id);
    aiMsg.serverMessageId = 101;
    aiMsg.japanese = '今日はいい天気ですね。\n散歩に行きましょう。';
    aiMsg.lines = lines;
    saveState();

    // Choices normalization + overlay selection
    const choices = normalizeTurnChoices(['去公园', '去咖啡厅', '']);
    assert.deepEqual(choices, ['去公园', '去咖啡厅']);
    let selectedChoice = null;
    const stageEl = globalThis.document.createElement('div');
    const overlay = createChoiceOverlay(stageEl, { onSelect: (c) => { selectedChoice = c; } });
    overlay.show(choices);
    const firstBtn = stageEl.querySelector('button');
    assert.ok(firstBtn);
    firstBtn.click();
    assert.equal(selectedChoice, '去公园');

    // Backlog renders messages and lines
    const backlogEl = globalThis.document.createElement('div');
    const backlog = createBacklog(backlogEl, {
      getPlayerName: () => s1.settings.advPlayerName,
      getCharacterName: () => 'AI',
    });
    backlog.renderAll(s1.messages);
    assert.ok(backlogEl.children.length > 0);

    // Line audio recovery preserves failed state on 409 conflict
    const recover = createLineAudioRecovery({
      getSession: () => getSession(s1.id),
      getVoiceProfiles: () => [{ id: 7, name: 'TestVoice' }],
      request: async (url) => {
        if (url === '/api/voice/regenerate-line') {
          throw Object.assign(new Error('conflict'), { status: 409 });
        }
        throw new Error(`Unexpected url: ${url}`);
      },
      saveState,
    });
    await assert.rejects(() => recover({ messageId: aiMsg.id, lineIndex: 0 }), /conflict/);
    assert.equal(aiMsg.lines[0].audio.status, 'failed');

    // Export / import round-trip
    const exported = exportSessionData([{ id: 7, name: 'TestVoice' }]);
    const prepared = prepareSessionImport(exported);
    const snap = normalizeSnapshot(prepared, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL);
    const portable = portableSnapshot(snap);
    assert.equal(portable.sessions.length, state.sessions.length);

    const s2 = createSession('第二个会话');
    assert.equal(sessionsByRecent(state.sessions)[0].id, s2.id);
    applySessionImport(prepared, []);
    assert.ok(state.sessions.length >= 1);

    // Delete session updates activeId cleanly
    const activeBefore = state.activeId;
    deleteSession(activeBefore);
    assert.notEqual(state.activeId, activeBefore);
  });
});
