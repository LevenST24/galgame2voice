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
  exportSessionData,
  prepareSessionImport,
  applySessionImport,
  DEFAULT_SESSION_SETTINGS,
  DEFAULT_GLOBAL,
} from '../frontend/src/store.js';
import { normalizeSnapshot, portableSnapshot } from '../frontend/src/session_data.js';

function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function withStorageStub(fn) {
  const prevStorage = globalThis.localStorage;
  const prevNavigatorDesc = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  const mem = new Map();
  globalThis.localStorage = {
    getItem: (k) => (mem.has(k) ? mem.get(k) : null),
    setItem: (k, v) => { mem.set(k, String(v)); },
    removeItem: (k) => { mem.delete(k); },
    clear: () => { mem.clear(); },
  };
  if (!globalThis.navigator) {
    Object.defineProperty(globalThis, 'navigator', {
      value: { userAgent: 'node-test' },
      configurable: true,
      writable: true,
    });
  }
  try {
    return fn();
  } finally {
    if (prevStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevStorage;
    if (prevNavigatorDesc) Object.defineProperty(globalThis, 'navigator', prevNavigatorDesc);
    else delete globalThis.navigator;
  }
}

function assertStoreInvariants() {
  assert.ok(Array.isArray(state.sessions));
  const ids = state.sessions.map((s) => s.id);
  assert.equal(new Set(ids).size, ids.length, 'session IDs must be unique');
  if (state.activeId !== null) {
    const active = getActive();
    assert.ok(active, 'activeId must resolve to an existing session');
    assert.equal(active.id, state.activeId);
    assert.equal(getSession(state.activeId)?.id, state.activeId);
  } else {
    assert.equal(getActive(), null);
  }
  for (const s of state.sessions) {
    assert.ok(Array.isArray(s.messages));
    assert.ok(s.settings && typeof s.settings === 'object');
  }
}

test('seeded-random store mutation fuzzing preserves state and round-trip invariants', () => {
  withStorageStub(() => {
    const rand = mulberry32(20261216);
    state.sessions = [];
    state.activeId = null;
    state.global = { ...DEFAULT_GLOBAL };
    loadState();
    assertStoreInvariants();

    for (let step = 0; step < 120; step += 1) {
      const op = Math.floor(rand() * 6);
      if (op === 0 || state.sessions.length === 0) {
        const s = createSession(`会话_${step}`);
        assert.equal(state.activeId, s.id);
      } else if (op === 1) {
        const idx = Math.floor(rand() * state.sessions.length);
        const target = state.sessions[idx];
        const role = rand() < 0.5 ? 'user' : 'assistant';
        addMessage(role, `msg_${step}_${Math.floor(rand() * 1000)}`, target.id);
        autoTitle(target);
      } else if (op === 2) {
        const idx = Math.floor(rand() * state.sessions.length);
        state.activeId = state.sessions[idx].id;
      } else if (op === 3) {
        const idx = Math.floor(rand() * state.sessions.length);
        deleteSession(state.sessions[idx].id);
      } else if (op === 4) {
        const countBefore = state.sessions.length;
        const activeBefore = state.activeId;
        saveState();
        loadState();
        assert.equal(state.sessions.length, countBefore);
        assert.equal(state.activeId, activeBefore);
      } else if (op === 5 && state.sessions.length < 30) {
        const exported = exportSessionData([]);
        const prepared = prepareSessionImport(exported);
        const normalized = normalizeSnapshot(prepared, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL);
        const portable = portableSnapshot(normalized);
        assert.equal(portable.sessions.length, state.sessions.length);
        applySessionImport(prepared, []);
      }
      assertStoreInvariants();
    }
  });
});
