import assert from 'node:assert/strict';
import test from 'node:test';
import { initGlobalSettings, handleRestartSovits, fetchSystemTelemetry } from '../frontend/src/controllers/global_settings.js';

const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const tick = () => new Promise(resolve => setImmediate(resolve));
const element = () => ({ value: 'fp16', textContent: '', innerHTML: '', disabled: false, dataset: {}, addEventListener() {} });
const label = button => button.innerHTML.replace(/<[^>]+>/g, '');

const loadingSlow = { state: 'loading_slow', ready: false,
  message: '引擎加载时间较长，尚未确认就绪。无需反复重启；请点击「刷新状态」稍后检查，若持续没有进展，可提供 logs/gpt_sovits.log 排查。文字聊天可继续使用。' };

globalThis.localStorage = { getItem: () => null, setItem() {} };

test('after a start times out while the engine is still loading, the button offers 重启, not 启动', async t => {
  globalThis.document = { getElementById: () => null };
  const dom = Object.fromEntries(['gBtnRestartSovits', 'gDashSovitsBadge', 'gDashSovitsStatus'].map(id => [id, element()]));
  initGlobalSettings(dom);
  globalThis.fetch = async url => url.endsWith('/restart_sovits')
    ? response({ status: 'starting', ready: false, message: '语音引擎已按 FP16 半精度 开始加载，请稍候；就绪前仍可进行文字聊天。' })
    : url.endsWith('/engine-status') ? response(loadingSlow) : response({});
  // Skip the 180 s frontend wait: each clock read jumps a minute ahead.
  const realNow = performance.now;
  let clock = 0;
  performance.now = () => (clock += 60000);
  try {
    await handleRestartSovits();
  } finally {
    performance.now = realNow;
  }
  await tick();
  await fetchSystemTelemetry();
  assert.equal(dom.gDashSovitsBadge.textContent, '加载较慢');
  assert.equal(dom.gBtnRestartSovits.disabled, false);

  // Same engine state reached when the load was started elsewhere (lock -> unlock) reads 重启.
  globalThis.document = { getElementById: () => null };
  const other = Object.fromEntries(['gBtnRestartSovits', 'gDashSovitsBadge', 'gDashSovitsStatus'].map(id => [id, element()]));
  initGlobalSettings(other);
  let engine = { state: 'starting', ready: false, message: '引擎正在加载模型，请稍候；文字聊天可继续使用。' };
  globalThis.fetch = async url => url.endsWith('/engine-status') ? response(engine) : response({});
  await fetchSystemTelemetry();
  engine = loadingSlow;
  await fetchSystemTelemetry();
  assert.equal(other.gDashSovitsBadge.textContent, '加载较慢');
  assert.equal(label(other.gBtnRestartSovits), '重启 SoVITS 引擎');

  // The engine process is running (just slow); 「启动」 tells the player it is not.
  assert.equal(label(dom.gBtnRestartSovits), '重启 SoVITS 引擎');
  t.after(tick);
});
