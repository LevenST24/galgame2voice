import test from 'node:test';
import assert from 'node:assert/strict';

function createMemoryStorage() {
  const store = new Map();
  return {
    getItem(key) {
      return store.has(key) ? store.get(key) : null;
    },
    setItem(key, value) {
      store.set(key, String(value));
    },
    removeItem(key) {
      store.delete(key);
    },
    clear() {
      store.clear();
    },
  };
}

function createFakeElement(id = '') {
  const listeners = new Map();
  return {
    id,
    value: '',
    textContent: '',
    hidden: false,
    classList: { add() {}, remove() {}, contains() { return false; } },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of [...(listeners.get(type) || [])]) {
        fn({ preventDefault() {}, ...event });
      }
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    setCustomValidity(msg) {
      this._validity = msg;
    },
    reportValidity() {
      this._reported = true;
    },
    focus() {},
  };
}

function setupBrowserGlobals() {
  const sessionStorage = createMemoryStorage();
  const elements = new Map();
  const windowObj = {
    sessionStorage,
    prompt: () => null,
    alert: () => {},
    fetch: async () => new Response('{}', { status: 200 }),
  };
  const documentObj = {
    getElementById(id) {
      return elements.get(id) || null;
    },
    querySelector() {
      return null;
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };
  globalThis.window = windowObj;
  globalThis.document = documentObj;
  globalThis.location = { origin: 'http://127.0.0.1:8000', hostname: '127.0.0.1' };
  return { windowObj, documentObj, sessionStorage, elements };
}

const env = setupBrowserGlobals();
const auth = await import('../frontend/src/auth.js');
const req = await import('../frontend/src/request.js');

test('normalizeConsoleToken and isUsableConsoleToken handle IME and invisible chars', () => {
  assert.equal(auth.normalizeConsoleToken('  \u200Bａｂｃ１２３\uFEFF  '), 'abc123');
  assert.equal(auth.normalizeConsoleToken(null), '');
  assert.equal(auth.isUsableConsoleToken('abc-123_XYZ!'), true);
  assert.equal(auth.isUsableConsoleToken(''), false);
  assert.equal(auth.isUsableConsoleToken('abc 123'), false);
  assert.equal(auth.isUsableConsoleToken('令牌'), false);
});

test('getConsoleToken reads normalized token and handles storage errors', () => {
  env.sessionStorage.clear();
  env.sessionStorage.setItem('galgame_console_token', '  \u200Btok_123  ');
  assert.equal(auth.getConsoleToken(), 'tok_123');

  const origStorage = env.windowObj.sessionStorage;
  env.windowObj.sessionStorage = {
    getItem() {
      throw new Error('blocked');
    },
  };
  assert.equal(auth.getConsoleToken(), '');
  env.windowObj.sessionStorage = origStorage;
});

test('promptConsoleToken fallback uses window.prompt and validates token', async () => {
  env.sessionStorage.clear();
  env.elements.clear();

  let alerted = '';
  env.windowObj.alert = (msg) => { alerted = msg; };
  env.windowObj.prompt = () => '无效令牌';
  assert.equal(await auth.promptConsoleToken('need token'), null);
  assert.match(alerted, /令牌/);

  env.windowObj.prompt = () => '  \u200Bvalid_tok_1  ';
  assert.equal(await auth.promptConsoleToken('need token'), 'valid_tok_1');
  assert.equal(auth.getConsoleToken(), 'valid_tok_1');
});

test('promptConsoleToken modal deduplicates, validates, and notifies close listeners', async () => {
  env.sessionStorage.clear();
  env.elements.clear();

  const modal = createFakeElement('tokenModal');
  const input = createFakeElement('consoleTokenInput');
  const saveBtn = createFakeElement('tokenModalSave');
  const reasonEl = createFakeElement('tokenModalReason');
  const closeBtn = createFakeElement('closeBtn');
  modal.querySelectorAll = () => [closeBtn];

  env.elements.set('tokenModal', modal);
  env.elements.set('consoleTokenInput', input);
  env.elements.set('tokenModalSave', saveBtn);
  env.elements.set('tokenModalReason', reasonEl);

  let closedCount = 0;
  const unsub = auth.onConsoleTokenPromptClose(() => { closedCount += 1; });

  const p1 = auth.promptConsoleToken('请输入令牌');
  const p2 = auth.promptConsoleToken('ignored');
  assert.equal(p1, p2);
  assert.ok(auth.pendingConsoleTokenPrompt());
  assert.equal(reasonEl.textContent, '请输入令牌');
  assert.equal(reasonEl.hidden, false);

  // Invalid token keeps modal open
  input.value = '中文';
  saveBtn.dispatch('click');
  assert.match(input._validity, /令牌/);
  assert.ok(auth.pendingConsoleTokenPrompt());

  // IME composing Enter is ignored
  input.value = 'tok_ime';
  input.dispatch('keydown', { key: 'Enter', isComposing: true });
  assert.ok(auth.pendingConsoleTokenPrompt());

  // Valid save resolves and closes
  input.dispatch('keydown', { key: 'Enter', isComposing: false });
  assert.equal(await p1, 'tok_ime');
  assert.equal(auth.pendingConsoleTokenPrompt(), null);
  assert.equal(closedCount, 1);
  assert.equal(auth.getConsoleToken(), 'tok_ime');

  // Escape cancels and resolves null
  const p3 = auth.promptConsoleToken('');
  assert.equal(reasonEl.hidden, true);
  input.dispatch('keydown', { key: 'Escape' });
  assert.equal(await p3, null);
  assert.equal(closedCount, 2);
  unsub();
});

test('initAuthInterceptor injects Bearer token for same-origin API and retries on 401', async () => {
  env.sessionStorage.clear();
  env.elements.clear();
  env.sessionStorage.setItem('galgame_console_token', 'tok_initial');

  const calls = [];
  env.windowObj.fetch = async (url, init = {}) => {
    const authHeader = new Headers(init.headers || {}).get('Authorization');
    calls.push({ url, authHeader });
    if (url === '/api/ping' && authHeader === 'Bearer tok_initial') {
      return new Response('{}', { status: 401 });
    }
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };
  env.windowObj.prompt = () => 'tok_refreshed';

  auth.initAuthInterceptor();
  // Calling twice is idempotent
  auth.initAuthInterceptor();

  // Cross-origin request is not touched
  await env.windowObj.fetch('https://example.com/api/ping');
  assert.equal(calls[0].authHeader, null);

  // Same-origin /api/ request injects token, clears bad token on 401, prompts, and retries
  const res = await env.windowObj.fetch('/api/ping');
  assert.equal(res.status, 200);
  assert.equal(calls[1].authHeader, 'Bearer tok_initial');
  assert.equal(calls[2].authHeader, 'Bearer tok_refreshed');
  assert.equal(auth.getConsoleToken(), 'tok_refreshed');
});

test('getErrorMessage extracts Chinese messages, strips diagnostics, and maps HTTP statuses', () => {
  assert.equal(
    req.getErrorMessage({ detail: '保存失败：Traceback (most recent call last) File "x.py"' }),
    '保存失败',
  );
  assert.equal(
    req.getErrorMessage({ detail: '数据库写入失败（database or disk is full）' }),
    '数据库写入失败',
  );
  assert.equal(
    req.getErrorMessage({ detail: [{ loc: ['body', 'prompt'], type: 'string_too_long' }] }),
    '单次发送内容不能超过 4000 字，请删减后再发送。',
  );
  assert.equal(
    req.getErrorMessage({ detail: [{ loc: ['body', 'prompt'], type: 'string_too_short' }] }),
    '请输入要发送的对话内容。',
  );
  assert.equal(req.getErrorMessage({ detail: 'raw english error' }, 'HTTP 401'),
    '需要访问令牌，请在弹出的验证窗口中输入启动目录 data/.console_token 中的令牌。');
  assert.equal(req.getErrorMessage({}, 'HTTP 429'), '请求过于频繁，请稍候再试。');
  assert.equal(req.getErrorMessage({}, 'HTTP 500'),
    '此次操作未完成，请稍后重试；若仍失败，请打开「运行状态」检查服务。');
});

test('openedFromAnotherDevice and connectionMessage distinguish local vs remote hosts', () => {
  globalThis.location = { origin: 'http://127.0.0.1:8000', hostname: '127.0.0.1' };
  assert.equal(req.openedFromAnotherDevice(), false);
  assert.match(req.connectionMessage(new TypeError('Failed to fetch')), /启动\.bat/);

  globalThis.location = { origin: 'http://192.168.1.50:8000', hostname: '192.168.1.50' };
  assert.equal(req.openedFromAnotherDevice(), true);
  assert.match(req.connectionMessage(new TypeError('Failed to fetch')), /Wi-Fi/);

  globalThis.location = { origin: 'http://127.0.0.1:8000', hostname: '127.0.0.1' };
  const timeoutErr = Object.assign(new Error('自定义超时'), { code: 'REQUEST_TIMEOUT' });
  assert.equal(req.connectionMessage(timeoutErr), '自定义超时');
});

test('requestJson handles success, invalid JSON, HTTP errors, abort, and timeout', async () => {
  const origFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response(JSON.stringify({ ok: 1 }), { status: 200 });
    assert.deepEqual(await req.requestJson('/api/test'), { ok: 1 });

    globalThis.fetch = async () => new Response('not-json', { status: 200 });
    await assert.rejects(() => req.requestJson('/api/test'), /无法读取的结果/);

    globalThis.fetch = async () => new Response(JSON.stringify({ detail: '参数错误：invalid' }), { status: 422 });
    await assert.rejects(
      () => req.requestJson('/api/test'),
      (err) => err.status === 422 && err.message === '参数错误：invalid',
    );

    const ac = new AbortController();
    ac.abort();
    await assert.rejects(
      () => req.requestJson('/api/test', { signal: ac.signal }),
      (err) => err.name === 'AbortError',
    );

    globalThis.fetch = (_url, init) => new Promise((_, reject) => {
      init.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
    });
    await assert.rejects(
      () => req.requestJson('/api/slow', {}, { timeoutMs: 15 }),
      (err) => err.code === 'REQUEST_TIMEOUT',
    );
  } finally {
    globalThis.fetch = origFetch;
  }
});
