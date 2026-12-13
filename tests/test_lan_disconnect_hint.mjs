import assert from 'node:assert/strict';
import test from 'node:test';
import { connectionMessage, requestJson } from '../frontend/src/request.js';
import { streamChat } from '../frontend/src/ai.js';
import { initGlobalSettings, fetchSystemTelemetry } from '../frontend/src/controllers/global_settings.js';

// A phone or tablet on the same Wi-Fi opens the page by the computer's LAN address.
const THIS_COMPUTER = [undefined, 'localhost', '127.0.0.1', '[::1]'];
const OTHER_DEVICE = ['192.168.1.23', 'desktop-pc.local'];

function at(t, hostname) {
  const had = Object.hasOwn(globalThis, 'location');
  const before = globalThis.location;
  if (hostname === undefined) delete globalThis.location;
  else globalThis.location = /** @type {any} */ ({ hostname });
  t.after(() => { if (had) globalThis.location = before; else delete globalThis.location; });
}

const dropped = () => new TypeError('Failed to fetch');

function streamError() {
  return new Promise(resolve => {
    streamChat({
      prompt: '你好', sessionId: 's1', settings: {}, preset: {},
      onChunk() {}, onAudio() {}, onEvent() {},
      onEnd: (_text, result) => resolve(result.error),
      fetch: async () => { throw dropped(); },
    });
  });
}

function element() {
  return { value: '', textContent: '', innerHTML: '', className: '', disabled: false, dataset: {}, addEventListener() {} };
}

async function telemetryStatus() {
  globalThis.document = /** @type {any} */ ({ getElementById: () => null });
  const dom = { gDashSovitsBadge: element(), gDashSovitsStatus: element() };
  initGlobalSettings(dom);
  globalThis.fetch = async () => { throw dropped(); };
  await fetchSystemTelemetry();
  return dom.gDashSovitsStatus.textContent;
}

for (const hostname of THIS_COMPUTER) test(`on the computer itself (${hostname ?? 'no location'}) a dropped connection still says to start 启动.bat`, async t => {
  at(t, hostname);
  assert.match(connectionMessage(dropped()), /双击「启动\.bat」/);
});

test('on the computer itself every disconnect message keeps the 启动 window hint', async t => {
  at(t, '127.0.0.1');
  globalThis.fetch = async () => { throw dropped(); };
  await assert.rejects(requestJson('/api/x', {}, { timeoutMs: 0 }), /双击「启动\.bat」/);
  assert.match(await streamError(), /双击「启动\.bat」/);
  assert.match(await telemetryStatus(), /双击启动/);
});

for (const hostname of OTHER_DEVICE) test(`opened from a phone on the LAN (${hostname}) a dropped connection points at Wi-Fi and the computer`, async t => {
  at(t, hostname);
  globalThis.fetch = async () => { throw dropped(); };
  const messages = [
    connectionMessage(dropped()),
    await requestJson('/api/x', {}, { timeoutMs: 0 }).then(() => '', e => e.message),
    await streamError(),
    await telemetryStatus(),
  ];
  for (const message of messages) {
    assert.doesNotMatch(message, /双击|启动\.bat/, message);
    assert.match(message, /Wi-Fi/, message);
    assert.match(message, /电脑/, message);
  }
});

function midReplyError() {
  const line = `event: line\ndata: ${JSON.stringify({ index: 0, zh: '你好', ja: 'こんにちは' })}\n\n`;
  let sent = false;
  const reader = {
    async read() {
      if (sent) throw dropped();
      sent = true;
      return { done: false, value: new TextEncoder().encode(line) };
    },
    async cancel() {},
    releaseLock() {},
  };
  return new Promise(resolve => {
    streamChat({
      prompt: '你好', sessionId: 's1', settings: {}, preset: {},
      onChunk() {}, onAudio() {}, onEvent() {},
      onEnd: (_text, result) => resolve(result.error),
      fetch: async () => ({ ok: true, headers: new Headers(), body: { getReader: () => reader } }),
    });
  });
}

test('a reply cut off on the computer itself keeps the lines and still says to start 启动.bat', async t => {
  at(t, '127.0.0.1');
  const message = await midReplyError();
  assert.match(message, /已收到的台词/);
  assert.match(message, /双击「启动\.bat」/);
});

test('a reply cut off on a phone over the LAN keeps the lines and points at Wi-Fi and the computer', async t => {
  at(t, '192.168.1.23');
  const message = await midReplyError();
  assert.match(message, /已收到的台词/);
  assert.doesNotMatch(message, /双击|启动\.bat/);
  assert.match(message, /Wi-Fi/);
  assert.match(message, /电脑/);
});
