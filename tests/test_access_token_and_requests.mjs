// The access token prompt and the shared request function: what is sent, when it stops, what the player reads.
import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { json } from './helpers/app_page.mjs';
import { getConsoleToken, initAuthInterceptor, promptConsoleToken } from '../frontend/src/auth.js';
import { getErrorMessage, requestJson } from '../frontend/src/request.js';
import { searchChatMessages, testProviderConnection } from '../frontend/src/api.js';

const TOKEN = 'galgame_console_token';

function openPage(t, { hostname = '127.0.0.1', token, dialog = false, accepts = () => true } = {}) {
  const doc = fakeDocument(), stored = new Map(token ? [[TOKEN, token]] : []), sent = [], prompts = [];
  const answers = [];
  globalThis.document = doc;
  globalThis.location = { origin: `http://${hostname}:8000`, hostname };
  globalThis.window = { alert: text => prompts.push(text),
    prompt: text => (prompts.push(text) && answers.shift()) ?? null,
    sessionStorage: { getItem: key => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value),
      removeItem: key => stored.delete(key) },
    fetch: async (_url, init) => {
      const auth = new Headers(init?.headers).get('Authorization');
      sent.push(auth);
      return accepts(auth) ? json({ ok: 1 }) : json({}, 401);
    } };
  globalThis.fetch = (...args) => globalThis.window.fetch(...args);
  t.after(() => { for (const key of ['document', 'location', 'window', 'fetch']) delete globalThis[key]; });
  const page = { doc, sent, prompts, answers };
  if (dialog) {
    for (const id of ['tokenModal', 'consoleTokenInput', 'tokenModalSave', 'tokenModalReason']) {
      page[id] = Object.assign(doc.createElement('input'), { id });
      (id === 'tokenModal' ? doc.body : page.tokenModal).appendChild(page[id]);
    }
    page.close = page.tokenModal.appendChild(doc.createElement('button'));
    page.close.setAttribute('data-close', '');
    page.consoleTokenInput.setCustomValidity = text => { page.problem = text; };
  }
  initAuthInterceptor();
  initAuthInterceptor();
  return page;
}

test('the token goes only to this server, cleaned of what an input method or a copy adds', async t => {
  const page = openPage(t, { token: '\u200Bａｂｃ-1\uFEFF ' });
  for (const url of ['/api/config', '/audio/x.wav', '/static/x.js', 'https://other.example/api/x']) await fetch(url);
  assert.deepEqual(page.sent, ['Bearer abc-1', 'Bearer abc-1', null, null]);
  globalThis.window.sessionStorage.setItem(TOKEN, '令牌');
  await fetch('/api/config');
  assert.equal(page.sent.at(-1), null, 'a token no header can carry is left off');
  globalThis.window.sessionStorage.getItem = () => { throw new Error('blocked'); };
  assert.equal(getConsoleToken(), '');
});

test('a refused token is cleared and asked for again, until it works or the player cancels', async t => {
  const page = openPage(t, { token: 'old', accepts: auth => auth === 'Bearer good' });
  page.answers.push('wrong', 'good');
  assert.equal((await fetch('/api/config', { method: 'POST' })).status, 200);
  assert.deepEqual([page.sent, getConsoleToken()], [['Bearer old', 'Bearer wrong', 'Bearer good'], 'good']);
  assert.match(page.prompts[0], /令牌不对.*console_token/);
  const other = openPage(t, { accepts: () => false });
  other.answers.push('令牌');
  assert.equal((await fetch('/api/config')).status, 401);
  assert.deepEqual([other.prompts.length, getConsoleToken()], [2, '']);
  assert.match(other.prompts[1], /只含英文字母/);
  other.answers.push('wrong');
  assert.equal((await fetch('/api/config')).status, 401);
  assert.deepEqual([other.sent.length, other.prompts.length, getConsoleToken()], [3, 4, '']);
});

test('the token dialog is shared by waiting requests and closes on Enter, the button, Escape or cancel', async t => {
  const page = openPage(t, { dialog: true, accepts: auth => auth === 'Bearer good' });
  const input = page.consoleTokenInput;
  const press = (key, extra) => input.dispatchEvent({ type: 'keydown', key, ...extra });
  const both = Promise.all([fetch('/api/a'), fetch('/api/b')]); await microtasks();
  assert.deepEqual([page.tokenModal.hidden, page.tokenModalReason.hidden], [false, true]);
  input.value = '令牌';
  press('Enter');
  assert.match(page.problem, /只含英文字母/);
  assert.equal(page.tokenModal.hidden, false);
  input.dispatchEvent({ type: 'input' });
  assert.equal(page.problem, '');
  input.value = ' good ';
  press('Enter', { isComposing: true });
  press('Escape', { keyCode: 229 });
  assert.equal(page.tokenModal.hidden, false, 'keys of an input method do not close it');
  press('Enter');
  assert.deepEqual((await both).map(r => r.status), [200, 200]);
  assert.equal(page.tokenModal.hidden, true);
  for (const [leave, token] of [[() => press('Escape'), null], [() => page.close.click(), null],
    [() => { input.value = 'new'; page.tokenModalSave.click(); }, 'new']]) {
    const asking = promptConsoleToken('令牌不对');
    assert.deepEqual([page.tokenModalReason.textContent, page.tokenModalReason.hidden], ['令牌不对', false]);
    leave();
    assert.deepEqual([await asking, page.tokenModal.hidden], [token, true]);
  }
});

test('time spent typing the token does not count against a request', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const page = openPage(t, { dialog: true, accepts: auth => auth === 'Bearer good' });
  let outcome = null;
  const request = requestJson('/api/x', {}, { timeoutMs: 1000 }).catch(error => error.code)
    .then(result => { outcome = result; });
  await microtasks();
  await new Promise(setImmediate);
  t.mock.timers.tick(60_000); await microtasks();
  assert.equal(outcome, null);
  globalThis.window.fetch = null;
  page.consoleTokenInput.value = 'good';
  page.tokenModalSave.click();
  t.mock.timers.tick(900);
  await request;
  assert.deepEqual(outcome, { ok: 1 });
  let aborted = 0;
  globalThis.fetch = (_url, { signal }) => new Promise((_, reject) => {
    signal.addEventListener('abort', () => { aborted++; });
    signal.addEventListener('abort', () => reject(new DOMException('x', 'AbortError')));
  });
  const slow = assert.rejects(requestJson('/api/x', {}, { timeoutMs: 1000 }),
    { code: 'REQUEST_TIMEOUT', message: /等待服务响应超时/ });
  t.mock.timers.tick(1000);
  await slow;
  assert.equal(aborted, 1, 'the connection is closed, not left waiting');
  for (const early of [true, false]) {
    const stop = new AbortController();
    if (early) stop.abort();
    const cancelled = assert.rejects(requestJson('/api/x', { signal: stop.signal }), { name: 'AbortError' });
    stop.abort();
    await cancelled;
  }
});

test('request errors are shown in Chinese without technical details', async t => {
  const TOO_LONG = '单次发送内容不能超过 4000 字，请删减后再发送。', RANGE = /数值超出范围.*重新保存/;
  const item = (field, type) => ({ detail: [{ loc: ['body', field], type }] });
  for (const [data, status, expected] of [
    [{ detail: '保存失败：Traceback (most recent call last) File "x.py"' }, 500, /^保存失败$/],
    [{ message: '数据库写入失败（database or disk is full）' }, 500, /^数据库写入失败$/],
    [{ detail: { message: '音色已删除' } }, 404, /^音色已删除$/],
    [item('prompt', 'string_too_long'), 422, new RegExp(TOO_LONG)], [item('prompt', 'string_too_short'), 422, /请输入要发送/],
    [item('temperature', 'greater_than'), 422, RANGE], [{ detail: 'bad' }, 400, RANGE], [{}, 401, /需要访问令牌/],
    [{}, 403, /未获授权/], [{}, 404, /已不存在/], [{}, 429, /过于频繁/], [{}, 500, /稍后重试.*运行状态/]]) {
    assert.match(getErrorMessage(data, `HTTP ${status}`), expected);
  }
  assert.equal(getErrorMessage({}, '读取失败'), '读取失败');
  for (const [hostname, reply, expected] of [['127.0.0.1', new TypeError('Failed to fetch'), /启动\.bat/],
    ['192.168.1.5', new TypeError('Failed to fetch'), /同一个 Wi-Fi/], ['localhost', new Error('boom'), /连接中断/],
    ['localhost', new Response('<html>'), /无法读取的结果/], ['localhost', new Response('<html>', { status: 429 }), /过于频繁/]]) {
    openPage(t, { hostname });
    globalThis.fetch = async () => { if (reply instanceof Error) throw reply; return reply; };
    await assert.rejects(requestJson('/api/x'), { message: expected });
  }
});

test('a chat search sends only the filters the player set', async t => {
  openPage(t);
  const urls = [];
  globalThis.fetch = async url => json({ ok: urls.push(url) });
  await searchChatMessages({ q: '神社 & 猫', characterId: 7, role: 'user' });
  await searchChatMessages({ q: 'x', role: 'other', cursor: 'c1' });
  const query = new URLSearchParams({ q: '神社 & 猫', character_id: 7, role: 'user', limit: 30, offset: 0 });
  assert.deepEqual(urls, [`/api/chat/search?${query}`, '/api/chat/search?q=x&limit=30&cursor=c1']);
});

test('a failed connection test keeps the diagnosis of the server, a lost server is an error', async t => {
  openPage(t);
  const diagnosis = { error_code: 'API_KEY_INVALID', summary_zh: '密钥不对', action_zh: '重新填写' };
  globalThis.fetch = async () => json({ detail: '密钥无效', ...diagnosis }, 401);
  const result = await testProviderConnection({});
  assert.deepEqual({ ...result, ...diagnosis }, result);
  assert.deepEqual([result.success, result.message, result.status_code], [false, '密钥无效', 401]);
  globalThis.fetch = async () => { throw new TypeError('Failed to fetch'); };
  await assert.rejects(testProviderConnection({}), /启动\.bat/);
});
