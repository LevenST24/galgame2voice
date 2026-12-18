import test from 'node:test';
import assert from 'node:assert/strict';

import {
  wellFormed,
  wellFormedText,
  serverTimestamp,
  pickSettings,
  validAdvSetting,
  normalizeLines,
  normalizeSnapshot,
  portableSnapshot,
} from '../frontend/src/session_data.js';

import {
  isSessionDeleting,
  isSessionImporting,
  reserveSessionImport,
  persistSession,
  renamePersistedSession,
  createSessionRenamer,
  forkPersistedSession,
  createSessionForker,
  deletePersistedSession,
  forgetDeletedSessions,
  fetchAllSessions,
  fetchSessionHistoryPage,
  earliestServerMessageId,
} from '../frontend/src/session_api.js';

const SESSION_DEFAULTS = {
  systemPrompt: '',
  promptProfileId: null,
  voiceProfileId: null,
  temperature: 0.7,
  topP: 0.9,
  maxTokens: 1024,
  freqPenalty: 0,
  presPenalty: 0,
  maxContext: 20,
  aiAdaptiveVoice: false,
  ttsSpeed: 1,
  ttsTopK: 5,
  ttsTopP: 1,
  ttsTemperature: 1,
  advPlayerName: '我',
  advPrimaryLanguage: 'zh',
  advSubtitleLanguage: 'ja',
  advWindowOpacity: 85,
  advTextIntervalMs: 25,
  advInterruptVoice: true,
  advAutoBaseMs: 1200,
  advAutoPerCharMs: 60,
  advAutoMode: 'normal',
  advOutfit: '',
  advBackground: '',
  advBgTime: 'auto',
  advBlink: true,
  advLipSync: true,
};

const GLOBAL_DEFAULTS = { voiceMode: false, ttsPreset: 'default' };

test('wellFormed, wellFormedText, and serverTimestamp handle surrogates and SQLite UTC', () => {
  assert.equal(wellFormed('hi\uD83Dbye'), 'hi\uFFFDbye');
  assert.equal(wellFormed('ok😀'), 'ok😀');
  assert.equal(wellFormed(123), 123);
  assert.equal(wellFormedText('hi\uD83Dbye'), 'hibye');

  assert.equal(serverTimestamp('2026-01-02 03:04:05'), Date.parse('2026-01-02T03:04:05Z'));
  assert.equal(serverTimestamp('2026-01-02T03:04:05+08:00'), Date.parse('2026-01-02T03:04:05+08:00'));
  assert.equal(serverTimestamp('invalid', 999), 999);
});

test('validAdvSetting and pickSettings enforce bounds, types, and language pairs', () => {
  assert.equal(validAdvSetting('advWindowOpacity', 100), true);
  assert.equal(validAdvSetting('advWindowOpacity', 101), false);
  assert.equal(validAdvSetting('advPlayerName', '  '), false);
  assert.equal(validAdvSetting('advOutfit', '../bad'), false);
  assert.equal(validAdvSetting('advOutfit', 'school_uniform'), true);
  assert.equal(validAdvSetting('advBackground', 'none'), true);
  assert.equal(validAdvSetting('advBackground', 'work_1/room-2'), true);
  assert.equal(validAdvSetting('advBackground', 'bad/path/extra'), false);

  const picked = pickSettings(
    {
      temperature: Number.NaN,
      voiceProfileId: 7,
      advPlayerName: 'Player',
      advPrimaryLanguage: 'ja',
      advSubtitleLanguage: 'ja',
      advWindowOpacity: 90,
    },
    SESSION_DEFAULTS,
  );
  assert.equal(picked.temperature, 0.7);
  assert.equal(picked.voiceProfileId, 7);
  assert.equal(picked.advPlayerName, '我');
  assert.equal(picked.advPrimaryLanguage, 'ja');
  assert.equal(picked.advSubtitleLanguage, 'zh');
  assert.equal(picked.advWindowOpacity, 90);
});

test('normalizeLines, normalizeSnapshot, and portableSnapshot clean transient state', () => {
  const lines = normalizeLines([
    null,
    { index: -1, zh: 'a', ja: 'b', emotion: 'c' },
    {
      index: 0,
      zh: '你好',
      ja: 'こんにちは',
      emotion: 'happy',
      act: { pose: 'wave' },
      audio: { status: 'pending', chunks: [{ url: '/a.wav' }], generated_at: 10, voice_profile_id: 2, voice_name: 'v' },
    },
  ]);
  assert.equal(lines?.length, 1);
  assert.equal(lines?.[0].audio.status, 'failed');
  assert.equal(lines?.[0].audio.voice_profile_id, 2);

  assert.throws(() => normalizeSnapshot({ sessions: 'bad' }, SESSION_DEFAULTS, GLOBAL_DEFAULTS));
  assert.throws(() => normalizeSnapshot({
    sessions: [
      { id: 's1', title: 'a', messages: [] },
      { id: 's1', title: 'b', messages: [] },
    ],
  }, SESSION_DEFAULTS, GLOBAL_DEFAULTS));

  const snap = normalizeSnapshot({
    activeId: 'missing',
    sessions: [{
      id: 's1',
      title: 'T\uD83D',
      createdAt: 100,
      updatedAt: 200,
      characterName: '  Rin  ',
      lastLine: 'hi',
      hasServerMessages: true,
      unconfirmedSettingsVersion: 3,
      messages: [{
        id: 'm1',
        role: 'assistant',
        content: 'hello',
        ts: 150,
        serverMessageId: 12,
        turnConflict: true,
        lines: [{ index: 0, zh: '你好', ja: 'こんにちは', emotion: 'neutral', audio: { status: 'ready', chunks: [{ url: '/x.wav' }] } }],
      }],
    }],
    global: { voiceMode: true },
  }, SESSION_DEFAULTS, GLOBAL_DEFAULTS);

  assert.equal(snap.activeId, 's1');
  assert.equal(snap.sessions[0].title, 'T');
  assert.equal(snap.sessions[0].characterName, 'Rin');
  assert.equal(snap.global.voiceMode, true);

  const portable = portableSnapshot(snap);
  assert.equal('unconfirmedSettingsVersion' in portable.sessions[0], false);
  assert.equal('lastLine' in portable.sessions[0], false);
  assert.equal('hasServerMessages' in portable.sessions[0], false);
  assert.deepEqual(portable.sessions[0].messages[0].lines?.[0].audio, { status: 'skipped', chunks: [] });
});

test('persistSession, renamePersistedSession, forkPersistedSession, and deletePersistedSession serialize and guard state', async () => {
  const origFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = async (url, init = {}) => {
    requests.push({ url, method: init.method || 'GET', body: init.body ? JSON.parse(init.body) : null });
    return new Response(JSON.stringify({ ok: true, title: init.body ? JSON.parse(init.body).title : undefined }), { status: 200 });
  };

  try {
    await persistSession({ id: 'sess_1', title: 'Hi\uD83D', settings: { voiceProfileId: 3 } });
    assert.equal(requests[0].url, '/api/chat/sessions');
    assert.equal(requests[0].method, 'POST');
    assert.deepEqual(requests[0].body, {
      id: 'sess_1',
      title: 'Hi\uFFFD',
      voice_profile_id: 3,
      settings: { voiceProfileId: 3 },
    });

    await renamePersistedSession('sess_1', '  New Title  ');
    assert.equal(requests[1].url, '/api/chat/sessions/sess_1');
    assert.equal(requests[1].method, 'PATCH');
    assert.deepEqual(requests[1].body, { title: 'New Title' });

    await forkPersistedSession('sess_1', { upToMessageId: 42, title: '  Branch  ' });
    assert.equal(requests[2].url, '/api/chat/sessions/sess_1/fork');
    assert.deepEqual(requests[2].body, { up_to_message_id: 42, title: 'Branch' });

    const release = reserveSessionImport(['sess_1']);
    assert.equal(isSessionImporting('sess_1'), true);
    await assert.rejects(() => persistSession({ id: 'sess_1', title: 'x', settings: {} }), /导入中/);
    release();
    release(); // idempotent
    assert.equal(isSessionImporting('sess_1'), false);

    const delPromise = deletePersistedSession('sess_1');
    assert.equal(isSessionDeleting('sess_1'), true);
    assert.equal(deletePersistedSession('sess_1'), delPromise);
    await delPromise;
    assert.equal(isSessionDeleting('sess_1'), false);

    await assert.rejects(() => persistSession({ id: 'sess_1', title: 'x', settings: {} }), /已删除/);
    forgetDeletedSessions(['sess_1']);
    await persistSession({ id: 'sess_1', title: 'Restored', settings: {} });
  } finally {
    globalThis.fetch = origFetch;
  }
});

test('createSessionRenamer and createSessionForker handle validation, 404 fallback, and UI callbacks', async () => {
  const origFetch = globalThis.fetch;
  const toasts = [];
  let saved = 0;
  let updated = 0;
  let reverted = 0;
  const sess = { id: 'sess_ui', title: 'Old', settings: {} };

  const rename = createSessionRenamer({
    getSession: (id) => (id === 'sess_ui' ? sess : null),
    saveState: () => { saved += 1; },
    onUpdated: () => { updated += 1; },
    onRevert: () => { reverted += 1; },
    showToast: (msg, type) => toasts.push({ msg, type }),
    persistSession: async (s) => ({ title: s.title }),
  });

  assert.equal(await rename('sess_ui', '   '), false);
  assert.equal(reverted, 1);
  assert.equal(await rename('sess_ui', 'Old'), true);

  globalThis.fetch = async () => new Response(JSON.stringify({ detail: 'missing' }), { status: 404 });
  try {
    assert.equal(await rename('sess_ui', 'Recovered'), true);
    assert.equal(sess.title, 'Recovered');
    assert.equal(saved, 1);
    assert.equal(updated, 1);

    globalThis.fetch = async () => new Response(JSON.stringify({
      session: { id: 'sess_fork', title: 'Forked' },
      message_id_map: { '10': 99 },
    }), { status: 200 });

    const hits = [];
    const fork = createSessionForker({
      insertSession: (s) => s,
      switchSession: async () => true,
      showHistoryMessage: (hit) => hits.push(hit),
      showToast: (msg, type) => toasts.push({ msg, type }),
    });
    const res = await fork({ sessionId: 'sess_ui', messageId: 10, title: 'Forked' });
    assert.equal(res?.session?.id, 'sess_fork');
    assert.deepEqual(hits, [{ message_id: 99 }]);
  } finally {
    globalThis.fetch = origFetch;
  }
});

test('fetchAllSessions, fetchSessionHistoryPage, and earliestServerMessageId handle pagination and IDs', async () => {
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    if (String(url).includes('offset=0')) {
      return new Response(JSON.stringify({
        sessions: [{ id: 'a' }],
        deleted_session_ids: ['d1'],
        has_more: true,
      }), { status: 200 });
    }
    if (String(url).includes('offset=200')) {
      return new Response(JSON.stringify({
        sessions: [{ id: 'b' }],
        deleted_session_ids: ['d2'],
        has_more: false,
      }), { status: 200 });
    }
    return new Response(JSON.stringify({ ok: true, url: String(url) }), { status: 200 });
  };

  try {
    const deletedIds = new Set();
    const sessions = await fetchAllSessions({ deletedIds });
    assert.deepEqual(sessions, [{ id: 'a' }, { id: 'b' }]);
    assert.deepEqual([...deletedIds], ['d1', 'd2']);

    const page = await fetchSessionHistoryPage('s1', { limit: 50, beforeId: 120 });
    assert.match(page.url, /session_id=s1/);
    assert.match(page.url, /limit=50/);
    assert.match(page.url, /before_id=120/);

    assert.equal(earliestServerMessageId([{ id: 'local_1' }, { id: 'm_30' }, { id: 'm_12' }]), 12);
    assert.equal(earliestServerMessageId([]), null);
  } finally {
    globalThis.fetch = origFetch;
  }
});
