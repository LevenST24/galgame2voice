import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { searchChatMessages } from '../frontend/src/api.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { GLOBAL_SEARCH_DEBOUNCE_MS, GLOBAL_SEARCH_EMPTY_PROMPT } from '../frontend/src/adv/backlog_global_search.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeClock, fakeDocument } from './helpers/adv_dom.mjs';

const flush = () => new Promise((resolve) => setImmediate(resolve));

function setupBacklog(t, options = {}) {
  const doc = fakeDocument();
  const root = doc.createElement('div');
  doc.body.appendChild(root);
  const session = options.session || {
    id: 's_local',
    messages: [
      { id: 'u1', role: 'user', content: '本地消息' },
      { id: 'a1', role: 'assistant', lines: [{ index: 0, zh: '本地回复', ja: 'ローカル返事', audio: { status: 'none', chunks: [] } }] },
    ],
  };
  const log = createBacklog(root, {
    getSession: () => session,
    getSettings: () => DEFAULT_SESSION_SETTINGS,
    getCharacter: () => ({ id: 1, name: '夏目' }),
    voiceEnabled: () => true,
    ...options,
  });
  t.after(() => log.destroy());
  return { doc, root, log };
}

function typeSearch(input, value) {
  input.value = value;
  input.dispatchEvent({ type: 'input' });
}

test('backlog.js stays modularized at <= 650 LOC', () => {
  const src = fs.readFileSync(new URL('../frontend/src/adv/backlog.js', import.meta.url), 'utf8');
  const lines = src.replace(/\r?\n$/, '').split(/\r?\n/).length;
  assert.ok(lines <= 650, `expected backlog.js <= 650 LOC, got ${lines}`);
});

test('searchChatMessages builds exact /api/chat/search query params and forwards AbortSignal', async (t) => {
  const calls = [];
  const prevFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return {
      ok: true,
      status: 200,
      async json() {
        return { query: '红茶', total: 1, limit: 20, offset: 5, has_more: false, results: [] };
      },
    };
  };
  t.after(() => { globalThis.fetch = prevFetch; });

  const controller = new AbortController();
  const data = await searchChatMessages({
    q: '红茶',
    characterId: 7,
    role: 'assistant',
    limit: 20,
    offset: 5,
    signal: controller.signal,
  });
  assert.equal(data.total, 1);
  assert.equal(calls.length, 1);
  const parsed = new URL(calls[0].url, 'http://localhost');
  assert.equal(parsed.pathname, '/api/chat/search');
  assert.equal(parsed.searchParams.get('q'), '红茶');
  assert.equal(parsed.searchParams.get('character_id'), '7');
  assert.equal(parsed.searchParams.get('role'), 'assistant');
  assert.equal(parsed.searchParams.get('limit'), '20');
  assert.equal(parsed.searchParams.get('offset'), '5');
  assert.ok(calls[0].init.signal instanceof AbortSignal);
});

test('跨会话 chip toggles global search mode, shows empty prompt, and filters assistant role', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const calls = [];
  const { log } = setupBacklog(t, {
    searchChatMessages: async (params) => {
      calls.push(params);
      return {
        query: params.q,
        total: 1,
        limit: 30,
        offset: 0,
        has_more: false,
        results: [
          {
            message_id: 'm_10',
            session_id: 's_other',
            session_title: '海边黄昏',
            character_id: 2,
            role: 'assistant',
            snippet: '一起喝红茶吧',
            created_at: '2026-05-01T12:30:00Z',
          },
        ],
      };
    },
  });

  const globalBtn = log.element.querySelector('[data-log-filter="global"]');
  const assistantBtn = log.element.querySelector('[data-log-filter="assistant"]');
  assert.ok(globalBtn, 'expected 跨会话 button');
  assert.equal(globalBtn.textContent, '跨会话');
  assert.equal(globalBtn.getAttribute('aria-pressed'), 'false');

  // Toggle global mode on with empty query -> shows empty prompt without fetching
  globalBtn.click();
  assert.equal(globalBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(log.listElement.querySelector('.adv-log-empty')?.textContent, GLOBAL_SEARCH_EMPTY_PROMPT);
  assert.equal(calls.length, 0);

  // Type query -> debounced 250ms
  typeSearch(log.searchInput, '红茶');
  assert.equal(calls.length, 0);
  t.mock.timers.tick(GLOBAL_SEARCH_DEBOUNCE_MS - 1);
  assert.equal(calls.length, 0);
  t.mock.timers.tick(1);
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].q, '红茶');
  assert.equal(calls[0].role, null);

  // Enable 仅角色 -> triggers role: 'assistant' search
  assistantBtn.click();
  t.mock.timers.tick(GLOBAL_SEARCH_DEBOUNCE_MS);
  await flush();
  assert.equal(calls.length, 2);
  assert.equal(calls[1].role, 'assistant');

  // Toggle global mode off -> restores local entries
  globalBtn.click();
  assert.equal(globalBtn.getAttribute('aria-pressed'), 'false');
  assert.ok(log.listElement.querySelectorAll('.adv-log-entry').length >= 1);
});

test('global search aborts stale in-flight requests on new input, close, and destroy', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const signals = [];
  const resolvers = [];
  let closed = 0;

  const { log } = setupBacklog(t, {
    onClose: () => { closed += 1; },
    searchChatMessages: ({ signal }) => {
      signals.push(signal);
      return new Promise((resolve, reject) => {
        resolvers.push({ resolve, reject });
        signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
      });
    },
  });

  log.element.querySelector('[data-log-filter="global"]').click();
  typeSearch(log.searchInput, '第一次');
  t.mock.timers.tick(GLOBAL_SEARCH_DEBOUNCE_MS);
  assert.equal(signals.length, 1);
  assert.equal(signals[0].aborted, false);

  // Second query aborts first in-flight request immediately
  typeSearch(log.searchInput, '第二次');
  assert.equal(signals[0].aborted, true);
  t.mock.timers.tick(GLOBAL_SEARCH_DEBOUNCE_MS);
  assert.equal(signals.length, 2);
  assert.equal(signals[1].aborted, false);

  // Closing LOG aborts active request
  log.closeButton.click();
  assert.equal(closed, 1);
  assert.equal(signals[1].aborted, true);
});

test('global search renders untrusted snippets safely without innerHTML and jumps to session on click', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const jumps = [];
  let closed = 0;
  const xssTitle = '<img src=x onerror=alert(1)>';
  const xssSnippet = '前面 <script>alert("xss")</script> 关键词 后面';

  const { log } = setupBacklog(t, {
    onClose: () => { closed += 1; },
    onJumpSession: (sessionId, hit) => { jumps.push({ sessionId, hit }); },
    searchChatMessages: async () => ({
      query: '关键词',
      total: 1,
      limit: 30,
      offset: 0,
      has_more: false,
      results: [
        {
          message_id: 'm_99',
          session_id: 's_target',
          session_title: xssTitle,
          character_id: 3,
          role: 'user',
          snippet: xssSnippet,
          created_at: '2026-06-15T08:05:00Z',
        },
      ],
    }),
  });

  log.element.querySelector('[data-log-filter="global"]').click();
  typeSearch(log.searchInput, '关键词');
  t.mock.timers.tick(GLOBAL_SEARCH_DEBOUNCE_MS);
  await flush();

  const hitBtn = log.listElement.querySelector('.adv-log-hit');
  assert.ok(hitBtn, 'expected rendered hit button');
  assert.equal(hitBtn.getAttribute('data-session-id'), 's_target');
  assert.equal(hitBtn.querySelector('.adv-log-hit-title')?.textContent, xssTitle);
  assert.equal(hitBtn.querySelector('.adv-log-hit-title')?.innerHTML, '');

  const mark = hitBtn.querySelector('mark');
  assert.ok(mark, 'expected <mark> highlight element');
  assert.equal(mark.textContent, '关键词');
  assert.equal(hitBtn.querySelector('.adv-log-primary')?.innerHTML, '');
  assert.equal(hitBtn.querySelector('script'), null);
  assert.equal(hitBtn.querySelector('img'), null);

  // Click hit -> closes LOG and triggers onJumpSession
  hitBtn.click();
  assert.equal(closed, 1);
  assert.equal(jumps.length, 1);
  assert.equal(jumps[0].sessionId, 's_target');
  assert.equal(jumps[0].hit.message_id, 'm_99');
});

test('global search renders friendly empty and error states', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let mode = 'empty';
  const { log } = setupBacklog(t, {
    searchChatMessages: async () => {
      if (mode === 'error') throw new Error('服务暂时不可用');
      return { query: '无匹配', total: 0, limit: 30, offset: 0, has_more: false, results: [] };
    },
  });

  log.element.querySelector('[data-log-filter="global"]').click();
  typeSearch(log.searchInput, '无匹配');
  t.mock.timers.tick(GLOBAL_SEARCH_DEBOUNCE_MS);
  await flush();
  assert.equal(log.listElement.querySelector('.adv-log-empty')?.textContent, '没有找到匹配的对话记录');

  mode = 'error';
  typeSearch(log.searchInput, '触发错误');
  t.mock.timers.tick(GLOBAL_SEARCH_DEBOUNCE_MS);
  await flush();
  assert.match(log.listElement.querySelector('.adv-log-empty')?.textContent || '', /搜索失败：服务暂时不可用/);
});

test('advApp.showHistoryMessage renders matched hit or latest message on stage textbox with input closed', (t) => {
  const doc = fakeDocument();
  const prevDoc = globalThis.document;
  globalThis.document = doc;
  t.after(() => { globalThis.document = prevDoc; });

  const sessionA = {
    id: 's_a',
    title: '星海灯塔',
    settings: { ...DEFAULT_SESSION_SETTINGS, advTextIntervalMs: 0 },
    messages: [
      { id: 'm_1', role: 'user', content: '你还记得星海灯塔约定吗？' },
      { id: 'm_2', role: 'assistant', content: '那晚我们在星海灯塔约定，以后每年夏天都要回来看看。', lines: [{ index: 0, zh: '那晚我们在星海灯塔约定，以后每年夏天都要回来看看。', ja: 'あの夜、灯台で約束したよね。' }] },
    ],
  };
  const root = doc.createElement('div');
  doc.body.appendChild(root);
  const app = mountAdv({ root }, {
    controller: { busy: false, on: () => () => {}, send: () => true, canRetry: () => false, stop() {} },
    audio: { playLine: async () => 'ended', stopLine() {} },
    clock: fakeClock(),
    getSession: () => sessionA,
    voiceEnabled: () => false,
    getCharacter: () => ({ id: 1, name: '夏目' }),
    raf: () => 1,
    cancelRaf() {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    viewport: doc.createElement('div'),
  });
  t.after(() => app.unmount());

  // Jumping to matched assistant message displays it on stage with player input closed
  assert.equal(app.showHistoryMessage({ message_id: 'm_2', role: 'assistant', snippet: '星海灯塔约定' }), true);
  assert.match(app.stage.stage.querySelector('.adv-primary-text')?.textContent || '', /星海灯塔约定/);
  assert.equal(app.stage.stage.querySelector('.adv-player-input-wrap')?.classList.contains('is-hidden'), true);

  // Fallback when hit has no matching id renders latest message
  assert.equal(app.showHistoryMessage({ message_id: 'm_999' }), true);
  assert.match(app.stage.stage.querySelector('.adv-primary-text')?.textContent || '', /星海灯塔约定/);

  // Off-page hit with snippet renders snippet instead of latest message
  assert.equal(app.showHistoryMessage({ message_id: 'm_888', role: 'assistant', snippet: '…更早的约定片段…' }), true);
  assert.match(app.stage.stage.querySelector('.adv-primary-text')?.textContent || '', /…更早的约定片段…/);

  // serverMessageId matching & ellipsis-trimmed needle matching
  const sessionB = {
    id: 's_b',
    settings: { ...DEFAULT_SESSION_SETTINGS, advTextIntervalMs: 0 },
    messages: [
      { id: 'local_1', serverMessageId: 42, role: 'assistant', lines: [{ index: 0, zh: '第一句', ja: '' }, { index: 1, zh: '中间藏着关键词的台词', ja: '' }] },
    ],
  };
  const appB = mountAdv({ root: doc.createElement('div') }, {
    controller: { busy: false, on: () => () => {}, send: () => true, canRetry: () => false, stop() {} },
    audio: { playLine: async () => 'ended', stopLine() {} },
    clock: fakeClock(),
    getSession: () => sessionB,
    voiceEnabled: () => false,
    getCharacter: () => ({ id: 1, name: '夏目' }),
    raf: () => 1,
    cancelRaf() {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    viewport: doc.createElement('div'),
  });
  t.after(() => appB.unmount());
  assert.equal(appB.showHistoryMessage({ message_id: 42, role: 'assistant', snippet: '…藏着关键词…' }), true);
  assert.match(appB.stage.stage.querySelector('.adv-primary-text')?.textContent || '', /中间藏着关键词的台词/);
});

test('global search pagination loads more results via .adv-log-more-btn', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const calls = [];
  const { log } = setupBacklog(t, {
    searchChatMessages: async (params) => {
      calls.push(params);
      if (!params.cursor) {
        return {
          query: params.q,
          total: 2,
          limit: 30,
          offset: 0,
          has_more: true,
          next_cursor: 'cursor-after-m_1',
          results: [{ message_id: 'm_1', session_id: 's1', session_title: 'S1', role: 'assistant', snippet: '第一页匹配' }],
        };
      }
      return {
        query: params.q,
        total: 2,
        limit: 30,
        offset: 1,
        has_more: false,
        results: [{ message_id: 'm_2', session_id: 's1', session_title: 'S1', role: 'assistant', snippet: '第二页匹配' }],
      };
    },
  });

  log.element.querySelector('[data-log-filter="global"]').click();
  typeSearch(log.searchInput, '匹配');
  t.mock.timers.tick(GLOBAL_SEARCH_DEBOUNCE_MS);
  await flush();

  const moreBtn = log.listElement.querySelector('.adv-log-more-btn');
  assert.ok(moreBtn, 'expected .adv-log-more-btn when has_more is true');
  moreBtn.click();
  await flush();

  assert.equal(calls.length, 2);
  assert.equal(calls[1].cursor, 'cursor-after-m_1', 'load more must continue from next_cursor, not an offset');
  assert.equal(log.listElement.querySelectorAll('.adv-log-hit').length, 2);
  assert.equal(log.listElement.querySelector('.adv-log-more-btn'), null);
});
