// 设置中心 → 运行状态: starting the voice engine, following it, and the status cards.
import assert from 'node:assert/strict';
import test from 'node:test';
import { waitForEngine } from '../frontend/src/controllers/engine_recovery.js';
import * as settings from '../frontend/src/controllers/global_settings.js';
import { flush, offline, READY, refuse, reply, settingsPage } from './helpers/settings_page.mjs';

const RESTART = 'POST /api/system/restart_sovits';
const ENGINE = 'GET /api/system/engine-status';
const STATUS = 'GET /api/system/status';
const DOWN = { state: 'unavailable', ready: false, message: '语音引擎尚未就绪。' };
const STARTING = { state: 'starting', ready: false, message: '引擎正在加载模型' };
const dashboard = (t, options = {}) => settingsPage(t, { tab: 'dashboard', ...options });
const TONES = { 在线: 'green', 离线: 'red', 启动失败: 'red' };
function card(dom) {
  const badge = dom.gDashSovitsBadge;
  assert.ok(badge.classList.contains(`badge-pill-${TONES[badge.textContent] || 'yellow'}`), badge.className);
  return [badge.textContent, dom.gDashSovitsStatus.textContent];
}
const managed = (precision, extra = {}) => ({
  hardware: { precision_source: 'managed_launch', inference_precision: precision, ...extra } });

// Runs waitForEngine against a list of answers; the last one repeats.
async function poll(t, answers, options = {}) {
  t.mock.method(globalThis, 'fetch', async () => {
    const answer = answers.length > 1 ? answers.shift() : answers[0];
    if (answer instanceof Error) throw answer;
    return answer.json ? answer : reply(answer);
  });
  const states = [];
  const onProgress = status => states.push(status.state);
  const result = await waitForEngine({ timeoutMs: 5000, intervalMs: 1, onProgress, ...options }).catch(error => error);
  return { states, result, reads: globalThis.fetch.mock.callCount() };
}

for (const [name, first] of [
  ['a lost connection', offline()], ['HTTP 503', reply({}, 503)], ['HTTP 429', reply({}, 429)],
  ['an unreadable answer', {}], ['a changed process', { state: 'checking', ready: false, message: '引擎进程已变更' }],
]) {
  test(`following the engine goes on after ${name}`, async t => {
    const { states, result } = await poll(t, [first, STARTING, READY]);
    assert.deepEqual(states, ['checking', 'starting', 'ready']);
    assert.equal(result.ready, true);
  });
}

test('following the engine ends at once when the player has to act', async t => {
  for (const [answer, code] of [[refuse('需要访问令牌', 401), 401], [reply({}, 404), 404]]) {
    const { result, reads } = await poll(t, [answer]);
    assert.deepEqual([result.status, reads], [code, 1]);
  }
  for (const state of ['failed', 'unavailable']) {
    const { result } = await poll(t, [offline(), { state, ready: false, message: '请选择完整引擎包' }]);
    assert.deepEqual([result.message, result.engineState], ['请选择完整引擎包', state]);
  }
});

test('an engine that never answers or never finishes is reported as unsure, not as failed', async t => {
  const lost = await poll(t, [offline()], { timeoutMs: 40 });
  assert.equal(lost.result.state, 'checking');
  assert.match(lost.result.message, /暂时无法确认语音引擎状态/);
  const slow = await poll(t, [STARTING], { timeoutMs: 40, intervalMs: 50 });
  assert.equal(slow.result.state, 'loading_slow');
  assert.match(slow.result.message, /无需反复重启/);
});

test('starting shows the progress until the engine is ready', async t => {
  let readyCalls = 0;
  const { dom, server, ...p } = await dashboard(t, { callbacks: { onEngineReady: async () => { readyCalls += 1; } } });
  assert.deepEqual(card(dom), ['离线', DOWN.message]);
  assert.match(dom.gBtnRestartSovits.innerHTML, /启动 SoVITS 引擎/);
  server.on[RESTART] = () => {
    server.engine = { ...STARTING, base_url: 'http://127.0.0.1:9999' };
    return { message: '开始加载' };
  };
  await p.edit('gPrecision', 'cpu');
  const answer = server.hold(RESTART);
  await p.click('gBtnRestartSovits');
  assert.equal(card(dom)[0], '启动中');
  assert.match(dom.gBtnRestartSovits.innerHTML, /正在准备引擎/);
  assert.deepEqual(p.disabled('gBtnRestartSovits', 'gBtnTogglePrecision'), [true, true]);
  await settings.handleRestartSovits();
  await answer();
  assert.deepEqual(server.sent(RESTART), [{ precision: 'cpu' }], 'a second press starts nothing');
  assert.match(dom.gBtnRestartSovits.innerHTML, /正在加载模型/);
  assert.equal(dom.gDashSovitsUrl.textContent, 'http://127.0.0.1:9999');
  for (const [engine, label] of [[{ ...STARTING, state: 'loading_slow' }, /加载时间较长/], [{}, /正在核对状态/]]) {
    server.engine = engine;
    await p.tick(1000);
    assert.match(dom.gBtnRestartSovits.innerHTML, label);
  }
  server.engine = READY;
  await p.tick(1000);
  assert.deepEqual(card(dom), ['在线', '引擎已就绪']);
  assert.equal(readyCalls, 1, 'the characters are read again');
  assert.match(dom.gBtnRestartSovits.innerHTML, /重启 SoVITS 引擎/);
  assert.deepEqual(p.disabled('gBtnRestartSovits', 'gBtnTogglePrecision'), [false, false]);
  assert.deepEqual(p.toasts().slice(-2), ['info: 开始加载', 'success: 引擎已就绪']);
});

test('starting before the settings were read sends no guessed calculation mode', async t => {
  const { server, ...p } = await dashboard(t, { before: server => { server.on['GET /api/config'] = offline; } });
  await p.click('gBtnRestartSovits');
  assert.deepEqual(server.sent(RESTART), [{}]);
});

const NO_FOLDER = '尚未选择语音引擎目录。请在「设置中心 → 语音服务」点击「选择文件夹」。';
for (const [name, answer, badge, message, toast = 'error'] of [
  ['the folder is missing', () => refuse(NO_FOLDER), '启动失败', NO_FOLDER],
  ['the port is taken', () => refuse('端口 9880 已被别的程序占用。', 409), '待确认', '端口 9880 已被别的程序占用。', 'info'],
  ['the engine exits', () => refuse('启动语音引擎失败：进程退出', 502), '启动失败', '启动语音引擎失败：进程退出'],
  ['memory runs out while loading', { state: 'failed', ready: false, message: '系统内存不足。' }, '启动失败', '系统内存不足。'],
  ['the token is missing while loading', refuse('需要访问令牌', 403), '待确认', '需要访问令牌'],
]) {
  test(`a start that ends because ${name} keeps its reason on the card`, async t => {
    const { dom, server, doc, ...p } = await dashboard(t);
    server.on[RESTART] = typeof answer === 'function' ? answer : () => { server.engine = answer; return {}; };
    await p.click('gBtnRestartSovits');
    assert.deepEqual(card(dom), [badge, message]);
    assert.match(dom.gBtnRestartSovits.innerHTML, /启动 SoVITS 引擎/);
    assert.equal(p.toasts().at(-1), `${toast}: ${message}`);
    await p.tick(5000);
    assert.deepEqual(card(dom), [badge, message], 'the next status read says only that nothing runs');
    const button = p.shown.at(-1).querySelector('button');
    assert.equal(button?.textContent, message === NO_FOLDER ? '选择引擎文件夹' : undefined);
    if (button) {
      button.click();
      assert.equal(p.tab(), 'inference');
      assert.equal(doc.activeElement, dom.gSovitsDirectory);
      await p.edit('gSovitsDirectory', 'D:/engine');
      await p.open();
      assert.equal(card(dom)[0], '离线', 'the reason ends with the new folder');
    }
    server.engine = READY;
    await p.open();
    await p.click('gBtnRefreshStatus');
    assert.equal(card(dom)[0], '在线');
  });
}

test('a lost start answer is settled by reading the engine, never by starting again', async t => {
  for (const lost of [offline(), refuse('响应丢失', 500)]) {
    const { dom, server, ...p } = await dashboard(t);
    server.on[RESTART] = () => { server.engine = READY; return lost; };
    await settings.handleRestartSovits('fp32');
    await flush();
    assert.equal(server.sent(RESTART).length, 1);
    assert.equal(card(dom)[0], '在线');
    assert.match(card(dom)[1], /重启请求结果未确认；当前引擎已在线/);
    assert.deepEqual(p.toasts(), [`info: ${card(dom)[1]}`]);
    assert.equal(dom.gPrecision.value, 'auto', 'an unconfirmed mode is not shown as chosen');
    // The engine is really down: show why the start failed instead of checking for minutes.
    server.engine = DOWN;
    server.on[RESTART] = () => lost;
    await p.click('gBtnRestartSovits');
    assert.match(card(dom)[1], /无法连接本机服务|响应丢失/);
    t.mock.timers.reset();
  }
});

test('a mode the server kept although the start failed is used by the next start', async t => {
  const { dom, server, ...p } = await dashboard(t, { status: managed('FP16') });
  server.on[RESTART] = (body, next) => { next(); server.engine = DOWN; return refuse('旧进程仍占用端口', 409); };
  await p.click('gBtnTogglePrecision');
  assert.equal(dom.gPrecision.value, 'fp32');
  await p.click('gBtnRestartSovits');
  assert.deepEqual(server.sent(RESTART), [{ precision: 'fp32' }, { precision: 'fp32' }]);
});

for (const [name, status, badge, value, device, button, sent] of [
  ['CPU without a card', managed('CPU', { gpu_available: false }), 'CPU', 'CPU 模式', /免显存/, null, []],
  ['CPU with a card', managed('CPU', { gpu_available: true }), 'CPU', 'CPU 模式', /免显存/, '切为 GPU(FP16)', ['fp16']],
  ['FP16', managed('fp16', { gpu_name: 'RTX 4070' }), 'FP16', 'FP16 半精度', /^RTX 4070$/, '切为 FP32 重启', ['fp32']],
  ['FP16 without a card', managed('FP16', { gpu_available: false }), 'FP16', 'FP16 半精度', /硬件加速/, '切为 CPU 模式', ['cpu']],
  ['FP32, CPU saved', managed('FP32', { precision_pending_restart: true, next_inference_precision: 'CPU' }),
    'FP32', 'FP32 单精度', /已保存：CPU 模式；重启引擎后生效/, '切为 CPU 模式', ['cpu']],
  ['an external engine', { hardware: { precision_source: 'unknown', inference_precision: null } },
    '待确认', '计算方式待确认', /外部引擎/, '按已保存设置启动', ['auto']],
]) {
  test(`the calculation card for ${name} offers the right switch`, async t => {
    const { dom, server, ...p } = await dashboard(t, { status });
    assert.deepEqual(p.text('gDashPrecisionBadge', 'gDashPrecisionVal'), [badge, value]);
    assert.match(dom.gDashDeviceVal.textContent, device);
    assert.equal(dom.gBtnTogglePrecision.hidden, button === null);
    if (button) assert.equal(dom.gBtnTogglePrecisionText.textContent, button);
    await p.click('gBtnTogglePrecision');
    assert.deepEqual(server.sent(RESTART).map(body => body.precision), sent);
  });
}

test('memory, uptime and cache are shown, and the cache is cleared only after a yes', async t => {
  let revoked = 0;
  const hardware = { system_memory_gb: 32, system_memory_avail_gb: 16.5 };
  const { dom, server, ...p } = await dashboard(t, { cache: { total_entries: 12, total_size_mb: 3.45 },
    status: { hardware, app: { memory_usage_mb: 256.4, uptime_seconds: 3665, pid: 4321 } },
    callbacks: { revokeAllCachedAudioUrls: () => { revoked += 1; } } });
  assert.deepEqual(p.text('gDashHardwareVal', 'gDashHostRam', 'gDashUptimeVal', 'gDashCacheVal'),
    ['服务内存：256 MB', '系统可用：16.5G / 32.0G', '进程号：4321 · 运行：1小时 1分 5秒', '12 个文件 · 3.5 MB']);
  const CLEAR = 'POST /api/cache/clear';
  globalThis.confirm = () => false;
  await p.click('gBtnClearCache');
  assert.equal(server.sent(CLEAR).length, 0);
  globalThis.confirm = () => true;
  server.on[CLEAR] = () => ({ deleted_files: 12, freed_mb: 3.5 });
  const answer = server.hold(CLEAR);
  await p.click('gBtnClearCache');
  assert.equal(dom.gBtnClearCache.disabled, true);
  await answer();
  assert.deepEqual([revoked, p.toasts().at(-1)], [1, 'success: 缓存已清空：删除 12 个文件，释放 3.5 MB']);
  server.on[CLEAR] = () => refuse('文件正被占用', 500);
  await p.click('gBtnClearCache');
  assert.equal(p.toasts().at(-1), 'error: 清空缓存失败: 文件正被占用');
  assert.equal(dom.gBtnClearCache.disabled, false);
});

test('the open page follows the engine every 5 seconds and stops when it is not looked at', async t => {
  const { dom, server, doc, ...p } = await dashboard(t, { engine: STARTING });
  const reads = () => server.sent(ENGINE).length;
  assert.equal(card(dom)[0], '启动中');
  // Started from another tab: pressing start now would kill it and load from scratch.
  assert.deepEqual(p.disabled('gBtnRestartSovits', 'gBtnTogglePrecision'), [true, true]);
  for (const [engine, badge, label] of [
    [{ ...STARTING, state: 'loading_slow' }, '加载较慢', /重启/], [STARTING, '启动中', /加载模型/],
    [{ state: 'checking', ready: false, was_ready: true, message: '核对中' }, '待确认', /重启/], [READY, '在线', /重启/],
  ]) {
    server.engine = engine;
    await p.tick(5000);
    assert.equal(card(dom)[0], badge);
    assert.match(dom.gBtnRestartSovits.innerHTML, label);
    assert.equal(dom.gBtnRestartSovits.disabled, badge === '启动中');
  }
  assert.equal(reads(), 4);
  for (const [leave, back] of [
    [() => p.close(), () => p.open(null)],
    [() => p.goTo('models'), () => p.goTo('dashboard')],
    [() => { doc.hidden = true; doc.dispatchEvent({ type: 'visibilitychange' }); },
      () => { doc.hidden = false; doc.dispatchEvent({ type: 'visibilitychange' }); }],
  ]) {
    server.hold(ENGINE);
    await p.tick(5000);
    const before = reads();
    await leave();
    assert.equal(server.calls.findLast(call => call.key === ENGINE).signal.aborted, true, 'its read is cancelled');
    await p.tick(20000);
    if (dom.globalModal.hidden || doc.hidden) await settings.fetchSystemTelemetry();
    assert.equal(reads(), before);
    await back();
    await flush();
    assert.equal(reads(), before + 1, 'coming back reads at once');
    await p.tick(5000);
    assert.equal(reads(), before + 2, 'with one timer');
  }
});

test('a late answer never replaces what a newer read or start shows', async t => {
  const state = (n, message) => (
    { cache: { total_entries: n }, status: { app: { pid: n } }, engine: { ...READY, message } });
  const { dom, server, ...p } = await dashboard(t, state(1, '旧状态'));
  const late = ['GET /api/cache/stats', STATUS, ENGINE].map(key => server.hold(key, { stale: true }));
  await p.tick(5000);
  await p.close();
  Object.assign(server, state(2, '新状态'));
  await p.open();
  late.forEach(answer => answer());
  await flush();
  assert.match(dom.gDashCacheVal.textContent, /^2 个文件/);
  assert.match(dom.gDashUptimeVal.textContent, /进程号：2 /);
  assert.equal(card(dom)[1], '新状态');

  const engine = server.hold(ENGINE);
  const general = server.hold(STATUS);
  await p.tick(5000);
  server.on[RESTART] = () => { server.engine = STARTING; return {}; };
  await p.click('gBtnRestartSovits');
  engine(DOWN);
  await general({ gpt_sovits: { status: 'unreachable' } });
  assert.equal(card(dom)[0], '启动中');
});

test('without an engine status the card falls back to the general one, or says it cannot refresh', async t => {
  const { dom, server, ...p } = await dashboard(t, { engine: {},
    status: { gpt_sovits: { status: 'reachable', latency_ms: 7 } } });
  assert.deepEqual(card(dom), ['在线', '运行正常 (7ms)']);
  server.status = { gpt_sovits: { status: 'unreachable', base_url: 'http://127.0.0.1:1' } };
  await p.tick(5000);
  assert.deepEqual(card(dom), ['离线', '服务未响应（可点下方配置或重启）']);
  assert.equal(dom.gDashSovitsUrl.textContent, 'http://127.0.0.1:1');
  for (const [host, hint] of [['127.0.0.1', /请保留启动窗口/], ['192.168.1.5', /同一个 Wi-Fi/]]) {
    globalThis.location = { hostname: host };
    for (const key of [ENGINE, STATUS]) server.on[key] = offline;
    await p.tick(5000);
    assert.equal(card(dom)[0], '待检查');
    assert.match(card(dom)[1], hint);
  }
});
