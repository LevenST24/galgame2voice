import assert from 'node:assert/strict';
import test from 'node:test';
import { forkSession } from '../frontend/src/api.js';
import { createSessionForker, forkPersistedSession } from '../frontend/src/session_api.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { extractPersistedMessageId } from '../frontend/src/adv/backlog_render.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

test('forkSession and forkPersistedSession send POST /api/chat/sessions/{id}/fork', async (t) => {
  const calls = [];
  const prevFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return {
      ok: true,
      status: 200,
      async json() {
        return {
          status: 'ok',
          copied_messages: 2,
          message_id_map: { '12': 42 },
          session: { id: 's_fork_1', title: '星海 · 分支', settings: {} },
        };
      },
    };
  };
  t.after(() => { globalThis.fetch = prevFetch; });

  const r1 = await forkSession('s 1', { upToMessageId: 12, title: '  新支线  ' });
  assert.equal(r1.session.id, 's_fork_1');
  assert.equal(calls[0].url, '/api/chat/sessions/s%201/fork');
  assert.equal(calls[0].init.method, 'POST');
  assert.deepEqual(JSON.parse(calls[0].init.body), { up_to_message_id: 12, title: '新支线' });

  const r2 = await forkPersistedSession('s 1', { upToMessageId: 12 });
  assert.equal(r2.copied_messages, 2);
  assert.equal(calls[1].url, '/api/chat/sessions/s%201/fork');
  assert.deepEqual(JSON.parse(calls[1].init.body), { up_to_message_id: 12 });
});

test('createSessionForker inserts forked session, switches, syncs remapped anchor, and toasts', async (t) => {
  const prevFetch = globalThis.fetch;
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    async json() {
      return {
        status: 'ok',
        copied_messages: 2,
        message_id_map: { '15': 88 },
        session: { id: 's_branch_88', title: '天台 · 分支', settings: {} },
      };
    },
  });
  t.after(() => { globalThis.fetch = prevFetch; });

  const inserted = [];
  const switched = [];
  const shown = [];
  const toasts = [];
  const fork = createSessionForker({
    insertSession: (s) => { inserted.push(s); return s; },
    switchSession: async (id, opts) => { switched.push({ id, opts }); },
    showHistoryMessage: (hit) => { shown.push(hit); },
    showToast: (msg, type) => { toasts.push({ msg, type }); },
  });

  const res = await fork({ sessionId: 's_orig', messageId: 15 });
  assert.equal(res?.session?.id, 's_branch_88');
  assert.equal(inserted.length, 1);
  assert.deepEqual(switched, [{ id: 's_branch_88', opts: { focusInput: false } }]);
  assert.deepEqual(shown, [{ message_id: 88 }]);
  assert.deepEqual(toasts, [{ msg: '已创建分支会话「天台 · 分支」', type: 'success' }]);
});

test('LOG renders a single 分支 button per persisted assistant turn and invokes onForkFromMessage', async () => {
  assert.equal(extractPersistedMessageId({ id: 'm_101' }), 101);
  assert.equal(extractPersistedMessageId({ id: 'local_1', serverMessageId: 202 }), 202);
  assert.equal(extractPersistedMessageId({ id: 'local_unsaved' }), null);
  assert.equal(extractPersistedMessageId({ id: 'm_101', failed: true }), null);

  const doc = fakeDocument();
  const overlayRoot = doc.createElement('div');
  doc.body.appendChild(overlayRoot);

  const forkCalls = [];
  let closed = 0;
  const session = {
    id: 's_main',
    messages: [
      {
        id: 'm_10',
        role: 'assistant',
        content: '第一句第二句',
        lines: [
          { index: 0, zh: '第一句', ja: '一', emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] } },
          { index: 1, zh: '第二句', ja: '二', emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] } },
        ],
      },
      {
        id: 'm_11',
        role: 'assistant',
        content: '旧版回复',
        japanese: '旧返答',
      },
      {
        id: 'local_live',
        role: 'assistant',
        content: '未落库回复',
        lines: [{ index: 0, zh: '未落库', ja: '', emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] } }],
      },
    ],
  };

  const log = createBacklog(overlayRoot, {
    getSession: () => session,
    getSettings: () => ({}),
    getCharacter: () => ({ name: '测试角色' }),
    onClose: () => { closed += 1; },
    onForkFromMessage: (req) => { forkCalls.push(req); },
  });

  const forkBtns = log.element.querySelectorAll('.adv-log-fork');
  assert.equal(forkBtns.length, 2, 'expected 1 fork button on multi-line m_10 (last line) + 1 on legacy m_11, 0 on unsaved');
  forkBtns[0].click();
  assert.equal(closed, 1);
  assert.equal(forkCalls.length, 1);
  assert.equal(forkCalls[0].sessionId, 's_main');
  assert.equal(forkCalls[0].messageId, 10);
  await new Promise((r) => setImmediate(r));
  assert.equal(forkBtns[0].disabled, false, 'fork button must re-enable after promise settles');
  log.destroy();
});

test('createSessionForker shows error toast when switchSession returns false', async (t) => {
  const prevFetch = globalThis.fetch;
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    async json() {
      return { status: 'ok', session: { id: 's_branch_fail', title: '分支', settings: {} } };
    },
  });
  t.after(() => { globalThis.fetch = prevFetch; });

  const toasts = [];
  const fork = createSessionForker({
    insertSession: (s) => s,
    switchSession: async () => false,
    showToast: (msg, type) => toasts.push({ msg, type }),
  });
  const res = await fork({ sessionId: 's_orig', messageId: 15 });
  assert.equal(res, null);
  assert.deepEqual(toasts, [{ msg: '创建分支失败：切换到分支会话失败', type: 'error' }]);
});
