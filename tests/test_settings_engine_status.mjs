// 设置中心 → 运行状态: starting the voice engine, following it, and the status cards.
import assert from 'node:assert/strict';
import test from 'node:test';
import { waitForEngine } from '../frontend/src/controllers/engine_recovery.js';
import * as settings from '../frontend/src/controllers/global_settings.js';
import { flush, offline, READY, refuse, reply, settingsPage } from './helpers/settings_page.mjs';

const RESTART = 'POST /api/system/restart_sovits';
const ENGINE = 'GET /api/system/engine-status';
const STATUS = 'GET /api/system/status';
const CONFIG = 'GET /api/config';
const DOWN = { state: 'unavailable', ready: false, message: '语音引擎尚未就绪。' };
const STARTING = { state: 'starting', ready: false, message: '引擎正在加载模型' };
const dashboard = (t, options = {}) => settingsPage(t, { tab: 'dashboard', ...options });
const [START, RESTARTS] = ['启动 SoVITS 引擎', '重启 SoVITS 引擎'];
const TONES = { 在线: 'green', 离线: 'red', 启动失败: 'red' };
// The engine card: badge, message, and what the start button says.
function card(dom) {
  const badge = dom.gDashSovitsBadge;
  assert.ok(badge.classList.contains(`badge-pill-${TONES[badge.textContent] || 'yellow'}`), badge.className);
  const [, button] = dom.gBtnRestartSovits.innerHTML.match(/<span>(.*)<\/span>/) || [];
  return [badge.textContent, dom.gDashSovitsStatus.textContent, button];
}
const managed = (precision, extra = {}) => ({
  hardware: { precision_source: 'managed_launch', inference_precision: precision, ...extra } });

test('an engine that never answers or never finishes is reported as unsure, not as failed', async t => {
  for (const [answer, state, message] of [[offline(), 'checking', /暂时无法确认语音引擎状态/],
    [reply(STARTING), 'loading_slow', /无需反复重启/]]) {
    t.mock.method(globalThis, 'fetch', async () => { if (answer instanceof Error) throw answer; return answer; });
    const result = await waitForEngine({ timeoutMs: 40, intervalMs: 50, onProgress: () => {} });
    assert.equal(result.state, state);
    assert.match(result.message, message);
  }
});

test('starting shows the progress until the engine is ready', async t => {
  const loads = [];
  const callbacks = { onEngineReady: async () => loads.push('characters') };
  const { dom, server, ...p } = await dashboard(t, { callbacks });
  assert.deepEqual(card(dom), ['离线', DOWN.message, START]);
  server.on[RESTART] = () => {
    server.engine = { ...STARTING, base_url: 'http://127.0.0.1:9999' };
    return { message: '开始加载' };
  };
  await p.edit('gPrecision', 'cpu');
  const answer = server.hold(RESTART);
  await p.click('gBtnRestartSovits');
  assert.deepEqual(card(dom), ['启动中', '正在确认设置并准备语音引擎；文字聊天可继续使用。', '正在准备引擎…']);
  assert.deepEqual(p.disabled('gBtnRestartSovits', 'gBtnTogglePrecision'), [true, true]);
  await settings.handleRestartSovits();
  await answer();
  assert.deepEqual(server.sent(RESTART), [{ precision: 'cpu' }], 'a second press starts nothing');
  assert.deepEqual(card(dom), ['启动中', STARTING.message, '正在加载模型…']);
  assert.equal(dom.gDashSovitsUrl.textContent, 'http://127.0.0.1:9999');
  for (const lost of [offline(), reply({}, 503), reply({}, 429), {}, { state: 'ready', ready: false }]) {
    server.on[ENGINE] = () => lost;
    await p.tick(1000);
    assert.deepEqual([card(dom)[0], card(dom)[2]], ['待确认', '正在核对状态…'], 'it goes on asking');
  }
  server.on[ENGINE] = () => ({ ...STARTING, state: 'loading_slow' });
  await p.tick(1000);
  assert.deepEqual(card(dom), ['加载较慢', STARTING.message, '加载时间较长…']);
  delete server.on[ENGINE];
  Object.assign(server, { engine: READY, status: managed('CPU') });
  await p.tick(1000);
  assert.deepEqual([...card(dom), dom.gDashPrecisionBadge.textContent], ['在线', '引擎已就绪', RESTARTS, 'CPU']);
  assert.deepEqual([loads, server.sent(CONFIG).length], [['characters'], 1], 'and their voice is shown');
  assert.deepEqual(p.disabled('gBtnRestartSovits', 'gBtnTogglePrecision'), [false, false]);
  assert.deepEqual(p.toasts().slice(-2), ['info: 开始加载', 'success: 引擎已就绪']);
});

const NO_FOLDER = '尚未选择语音引擎目录。请在「设置中心 → 语音服务」点击「选择文件夹」。';
for (const [name, answer, badge, message, toast = 'error'] of [
  ['the folder is missing', () => refuse(NO_FOLDER), '启动失败', NO_FOLDER],
  ['the port is taken', () => refuse('端口 9880 已被别的程序占用。', 409), '待确认', '端口 9880 已被别的程序占用。', 'info'],
  ['memory runs out while loading', { state: 'failed', ready: false, message: '系统内存不足。' }, '启动失败', '系统内存不足。'],
  ['it stops while loading', { ...DOWN, message: '请选择完整引擎包' }, '启动失败', '请选择完整引擎包'],
  ['the token is missing while loading', refuse('需要访问令牌', 403), '待确认', '需要访问令牌'],
]) {
  test(`a start that ends because ${name} keeps its reason on the card`, async t => {
    const { dom, server, doc, ...p } = await dashboard(t);
    server.on[RESTART] = typeof answer === 'function' ? answer : () => { server.engine = answer; return {}; };
    await p.click('gBtnRestartSovits');
    assert.deepEqual(card(dom), [badge, message, START]);
    assert.equal(p.toasts().at(-1), `${toast}: ${message}`);
    await p.tick(5000);
    assert.deepEqual(card(dom).slice(0, 2), [badge, message], 'the next status read says only that nothing runs');
    const button = p.shown.at(-1).querySelector('button');
    assert.equal(button?.textContent, message === NO_FOLDER ? '选择引擎文件夹' : undefined);
    if (button) {
      button.click();
      assert.deepEqual([p.tab(), doc.activeElement], ['inference', dom.gSovitsDirectory]);
      await p.edit('gSovitsDirectory', 'D:/engine');
      await p.open();
      assert.equal(card(dom)[0], '离线', 'the reason ends with the new folder');
    }
    server.engine = READY;
    await p.open();
    p.forget();
    await p.click('gBtnRefreshStatus');
    assert.equal(card(dom)[0], '在线');
    assert.deepEqual(p.toasts(), ['info: 诊断数据已刷新']);
    assert.equal(server.sent(CONFIG).length, 1);
  });
}

test('a lost start answer is settled by reading the engine, never by starting again', async t => {
  for (const [lost, kept] of [[offline(), 'auto'], [refuse('响应丢失', 500), 'fp32']]) {
    const { dom, server, ...p } = await dashboard(t);
    server.on[RESTART] = (body, next) => { if (kept === 'fp32') next(); server.engine = READY; return lost; };
    const answer = server.hold(ENGINE);
    settings.handleRestartSovits('fp32');
    await flush();
    assert.match(card(dom).join(), /^待确认,重启请求结果未确认，正在核对当前引擎状态.*无需再次点击重启/);
    await answer();
    assert.equal(server.sent(RESTART).length, 1);
    assert.match(card(dom).join(), /^在线,重启请求结果未确认；当前引擎已在线/);
    assert.deepEqual(p.toasts(), [`info: ${card(dom)[1]}`]);
    assert.equal(dom.gPrecision.value, kept, 'only a mode the server kept is shown as chosen');
    // The engine is really down: show why the start failed instead of checking for minutes.
    server.on[RESTART] = (body, next) => { next(); server.engine = DOWN; return lost; };
    await settings.handleRestartSovits('fp16');
    await flush();
    assert.match(card(dom)[1], /无法连接本机服务|响应丢失/);
    assert.equal(dom.gPrecision.value, 'fp16', 'the server kept this mode, so the next start uses it');
    delete server.on[RESTART];
    await p.click('gBtnRestartSovits');
    assert.equal(card(dom)[1], READY.message, 'an answered start is certain again');
    t.mock.timers.reset();
  }
});

const [CPU, FP16] = [['CPU', 'CPU 模式', 'yellow'], ['FP16', 'FP16 半精度', 'indigo']];
for (const [name, status, [badge, value, tone], device, button, sent] of [
  ['CPU without a card', managed('CPU', { gpu_available: false }), CPU, /免显存/, null, []],
  ['CPU with a card', managed('CPU', { gpu_available: true }), CPU, /免显存/, '切为 GPU(FP16)', ['fp16']],
  ['FP16', managed('fp16', { gpu_name: 'RTX 4070' }), FP16, /^RTX 4070$/, '切为 FP32 重启', ['fp32']],
  ['FP16 without a card', managed('FP16', { gpu_available: false }), FP16, /硬件加速/, '切为 CPU 模式', ['cpu']],
  ['FP32, CPU saved', managed('FP32', { precision_pending_restart: true, next_inference_precision: 'CPU' }),
    ['FP32', 'FP32 单精度', 'green'], /已保存：CPU 模式；重启引擎后生效/, '切为 CPU 模式', ['cpu']],
  ['an external engine', { hardware: { precision_source: 'unknown', inference_precision: null } },
    ['待确认', '计算方式待确认', 'yellow'], /外部引擎/, '按已保存设置启动', ['auto']],
]) {
  test(`the calculation card for ${name} offers the right switch`, async t => {
    const { dom, server, ...p } = await dashboard(t, { status });
    assert.deepEqual(p.text('gDashPrecisionBadge', 'gDashPrecisionVal'), [badge, value]);
    assert.ok(dom.gDashPrecisionBadge.classList.contains(`badge-pill-${tone}`));
    assert.deepEqual(p.text('gDashHardwareVal', 'gDashHostRam', 'gDashCacheVal'),
      ['服务内存：正常', '系统内存：良好', '0 个文件 · 0.0 MB']);
    assert.match(dom.gDashDeviceVal.textContent, device);
    assert.equal(dom.gBtnTogglePrecision.hidden, button === null);
    if (button) assert.equal(dom.gBtnTogglePrecisionText.textContent, button);
    await p.click('gBtnTogglePrecision');
    assert.deepEqual(server.sent(RESTART).map(body => body.precision), sent);
  });
}

test('memory, uptime and cache are shown, and the cache is cleared only after a yes', async t => {
  let revoked = 0;
  const { dom, server, ...p } = await dashboard(t, { cache: { total_entries: 12, total_size_mb: 3.45 },
    status: { hardware: { system_memory_gb: 32, system_memory_avail_gb: 16.5 },
      app: { memory_usage_mb: 256.4, uptime_seconds: 219660, pid: 4321 }, gpt_sovits: { base_url: 'http://pc.lan:1' } },
    callbacks: { revokeAllCachedAudioUrls: () => { revoked += 1; } } });
  assert.deepEqual(p.text('gDashHardwareVal', 'gDashHostRam', 'gDashUptimeVal', 'gDashCacheVal', 'gDashSovitsUrl'),
    ['服务内存：256 MB', '系统可用：16.5G / 32.0G', '进程号：4321 · 运行：61小时 1分 0秒', '12 个文件 · 3.5 MB',
      'http://pc.lan:1']);
  const CLEAR = 'POST /api/cache/clear';
  globalThis.confirm = () => false;
  await p.click('gBtnClearCache');
  assert.equal(server.sent(CLEAR).length, 0);
  globalThis.confirm = () => true;
  server.on[CLEAR] = () => { server.cache = {}; return { deleted_files: 12, freed_mb: 3.5 }; };
  const answer = server.hold(CLEAR);
  await p.click('gBtnClearCache');
  assert.equal(dom.gBtnClearCache.disabled, true);
  await answer();
  assert.deepEqual([revoked, p.toasts().at(-1), dom.gDashCacheVal.textContent],
    [1, 'success: 缓存已清空：删除 12 个文件，释放 3.5 MB', '0 个文件 · 0.0 MB']);
  server.on[CLEAR] = () => refuse('文件正被占用', 500);
  await p.click('gBtnClearCache');
  assert.deepEqual([p.toasts().at(-1), dom.gBtnClearCache.disabled], ['error: 清空缓存失败: 文件正被占用', false]);
});

test('the chat card tells how much was chatted and how fast replies begin', async t => {
  const { dom, server, ...p } = await dashboard(t);
  const card = () => p.text('gDashChatCount', 'gDashChatSpeed', 'gDashChatTokens');
  assert.deepEqual(card(), ['近 30 天还没有聊过', '', '近 30 天用量：-']);
  for (const [tokens, text, voice, shown] of [
    [1234567, 1040, 2260, ['发出后一般 1.0 秒开始回复，2.3 秒出声', '约 123 万']], [34560, 1040, null, ['发出后一般 1.0 秒开始回复', '约 3.5 万']],
    [800, null, null, ['', '不到 1000']], [6700, null, null, ['', '约 7000']],
  ]) {
    server.chats = { replies_today: 3, replies_30_days: 40, tokens_30_days: tokens, first_text_ms: text, first_voice_ms: voice };
    await p.click('gBtnRefreshStatus');
    assert.deepEqual(card(), ['今天 3 回 · 近 30 天 40 回', shown[0], `近 30 天用量：${shown[1]} token`]);
    assert.match(dom.gDashChatTokens.title, /按字数估算/);
  }
  Object.assign(server.chats, { tokens_30_days: 34560, tokens_reported: true, cached_tokens_30_days: 21000 });
  await p.click('gBtnRefreshStatus');
  assert.deepEqual([card()[2], /估算/.test(dom.gDashChatTokens.title)], ['近 30 天用量：约 3.5 万 token，其中约 2.1 万 读自缓存', false]);
});

test('the open page follows the engine every 5 seconds and stops when it is not looked at', async t => {
  const { dom, server, doc, ...p } = await dashboard(t, { engine: STARTING });
  const reads = () => server.sent(ENGINE).length;
  const locked = () => p.disabled('gBtnRestartSovits', 'gBtnTogglePrecision');
  assert.deepEqual(locked(), [true, true], 'started elsewhere: a press now would kill it and load from scratch');
  for (const [engine, badge, button] of [
    [{ ...STARTING, state: 'loading_slow' }, '加载较慢', RESTARTS], [STARTING, '启动中', '正在加载模型…'],
    [{ state: 'checking', ready: false, message: '核对中' }, '待确认', RESTARTS], [STARTING, '启动中', '正在加载模型…'],
    [{ state: 'checking', ready: false, was_ready: true, message: '核对中' }, '待确认', RESTARTS], [READY, '在线', RESTARTS],
  ]) {
    server.engine = engine;
    await p.tick(5000);
    assert.deepEqual(card(dom), [badge, engine.message, button]);
    assert.deepEqual(locked(), Array(2).fill(badge === '启动中'));
  }
  assert.equal(reads(), 6);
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

test('without an engine status the card falls back to the general one, or says it cannot refresh', async t => {
  const { dom, server, ...p } = await dashboard(t, { engine: {},
    status: { gpt_sovits: { status: 'reachable', latency_ms: 7 } } });
  assert.deepEqual([...card(dom), dom.gDashSovitsUrl.textContent],
    ['在线', '运行正常 (7ms)', RESTARTS, 'http://127.0.0.1:9880']);
  server.status = { gpt_sovits: { status: 'unreachable', base_url: 'http://127.0.0.1:1' } };
  for (const [engine, badge] of [[STARTING, '启动中'], [{}, '启动中'], [DOWN, '离线'], [{}, '离线']]) {
    server.engine = engine;
    await p.tick(5000);
    assert.equal(card(dom)[0], badge, 'a missed read does not end a start');
  }
  assert.deepEqual([...card(dom), dom.gDashSovitsUrl.textContent],
    ['离线', '服务未响应（可点下方配置或重启）', START, 'http://127.0.0.1:1']);
  for (const [host, hint] of [['127.0.0.1', /请保留启动窗口/], ['192.168.1.5', /同一个 Wi-Fi/]]) {
    globalThis.location = { hostname: host };
    for (const key of [ENGINE, STATUS]) server.on[key] = offline;
    await p.tick(5000);
    assert.equal(card(dom)[0], '待检查');
    assert.match(card(dom)[1], hint);
  }
});
