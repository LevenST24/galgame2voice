// Importing a chat backup while the browser copy is near the localStorage quota (the steady
// state for a long-time player) must not rewrite the whole copy once per cleared session:
// each attempt serializes and stores several MB, which froze the page for seconds.
import test from 'node:test';
import assert from 'node:assert/strict';
import { state, loadState, saveState, prepareSessionImport, applySessionImport } from '../frontend/src/store.js';

const KEY = 'gal2voice.chat.v1';

class QuotaStorage {
  values = new Map();
  writes = 0;
  constructor(limit) { this.limit = limit; }
  getItem(k) { return this.values.get(k) ?? null; }
  removeItem(k) { this.values.delete(k); }
  setItem(k, v) {
    if (k === KEY) this.writes++;
    let used = k.length + String(v).length;
    for (const [key, value] of this.values) if (key !== k) used += key.length + value.length;
    if (used > this.limit) { const e = new Error('quota'); e.name = 'QuotaExceededError'; throw e; }
    this.values.set(k, String(v));
  }
}

const zh = '今天天气真好呢，要不要一起去散步？哥哥总是这样，真拿你没办法。';
const ja = '今日はいい天気だね、一緒に散歩しない？お兄ちゃんはいつもそうなんだから、本当に仕方ないなあ。';
let mid = 1;
const line = (i) => ({ index: i, zh, ja, emotion: 'happy', act: { face: 'smile' }, audio: { status: 'skipped', chunks: [] } });
const turn = (k) => (k % 2 === 0
  ? { id: `m_${mid++}`, role: 'user', content: '好的，我们走吧', japanese: '', ts: 1e12 }
  : { id: `m_${mid++}`, role: 'assistant', content: zh.repeat(3), japanese: ja.repeat(3), ts: 1e12, lines: [0, 1, 2].map(line) });

test('importing many sessions onto a full browser copy clears old sessions with few rewrites', () => {
  globalThis.localStorage = new QuotaStorage(1024 * 1024);
  loadState();
  // Sessions opened over the months, filling the browser copy close to its quota.
  state.sessions = Array.from({ length: 40 }, (_, s) => ({ id: `old_${s}`, title: `旧${s}`, settings: {}, createdAt: 1,
    updatedAt: 1.8e12 + s, messages: Array.from({ length: 50 }, (_, k) => turn(k)) }));
  state.activeId = 'old_0';
  const raw = JSON.stringify({ format: 'galgame2voice.chat', version: 1, activeId: 's_0', global: {},
    sessions: Array.from({ length: 200 }, (_, s) => ({ id: `s_${s}`, title: `会话${s}`, settings: {}, createdAt: 1,
      updatedAt: 1.7e12 - s, messages: Array.from({ length: 4 }, (_, k) => turn(k)) })) });
  const incoming = prepareSessionImport(raw);
  const fullMessages = new Map([...state.sessions, ...incoming.sessions].map((s) => [s.id, structuredClone(s.messages)]));
  localStorage.writes = 0;

  const result = applySessionImport(incoming, []);

  assert.equal(result.saved, true);
  assert.equal(result.count, 200);
  // Clearing one session per attempt needs over two hundred full rewrites here; doubling and
  // then halving over the 239 inactive sessions needs at most about twice log2(239) of them.
  assert.ok(localStorage.writes <= 24, `saving the import rewrote the browser copy ${localStorage.writes} times`);

  // The stored copy matches memory, the active session is intact, and the cleared sessions are
  // exactly the oldest inactive ones: no more were cleared than needed.
  const stored = localStorage.getItem(KEY);
  assert.equal(stored, JSON.stringify({ sessions: state.sessions, activeId: state.activeId, global: state.global }));
  const active = state.sessions.find((s) => s.id === state.activeId);
  assert.equal(active.messages.length, 4);
  const inactive = state.sessions.filter((s) => s !== active).sort((a, b) => a.updatedAt - b.updatedAt);
  const cleared = inactive.filter((s) => s.messages.length === 0);
  assert.ok(cleared.length > 100, `expected the import to need many sessions cleared, got ${cleared.length}`);
  assert.deepEqual(cleared, inactive.slice(0, cleared.length));
  for (const s of cleared) {
    assert.equal(s.lastLine, zh);
    assert.equal(s.hasServerMessages, true);
  }
  const lastCleared = cleared.at(-1);
  const withOneFewer = JSON.stringify({ sessions: state.sessions.map((s) => (s === lastCleared
    ? { ...s, messages: fullMessages.get(s.id), lastLine: undefined, hasServerMessages: undefined }
    : s)), activeId: state.activeId, global: state.global });
  assert.ok(KEY.length + withOneFewer.length > localStorage.limit, 'one fewer cleared session would still have fit');
});

test('when clearing the oldest session is enough, saving still writes it only once more', () => {
  globalThis.localStorage = new QuotaStorage(Infinity);
  loadState();
  state.sessions = Array.from({ length: 30 }, (_, s) => ({ id: `play_${s}`, title: `会话${s}`, settings: {}, createdAt: 1,
    updatedAt: 1.8e12 + s, messages: Array.from({ length: 20 }, (_, k) => turn(k)) }));
  state.activeId = 'play_29';
  assert.equal(saveState(), true);
  localStorage.limit = KEY.length + localStorage.getItem(KEY).length;
  state.sessions.at(-1).messages.push(turn(0));
  localStorage.writes = 0;

  assert.equal(saveState(), true);
  // The plain write, the retry after dropping the fallback copy, then one write clearing play_0.
  assert.equal(localStorage.writes, 3);
  assert.deepEqual(state.sessions.filter((s) => s.messages.length === 0).map((s) => s.id), ['play_0']);
});
