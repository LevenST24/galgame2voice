// A start that fails because of the engine folder itself offers 「选择引擎文件夹」 on its toast.
import assert from 'node:assert/strict';
import test from 'node:test';

globalThis.document ??= { getElementById: () => null, hidden: false };
const { createEngineSettingsController } = await import('../frontend/src/controllers/engine_settings.js');

const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });

async function startWith(restart, engineStatus) {
  const original = globalThis.fetch;
  globalThis.fetch = async (url) => {
    if (url === '/api/system/restart_sovits') return response(...restart);
    if (url === '/api/system/engine-status') return response(engineStatus);
    return response({});
  };
  const toasts = [];
  const focused = [];
  let opened = 0;
  try {
    const engine = createEngineSettingsController({ gSovitsDirectory: { focus: () => focused.push(1) } }, {
      renderEngineStatus() {},
      showToast: (message, type, options) => toasts.push({ message, type, options }),
      isConfigLoaded: () => true,
      goToInferenceTab: () => { opened += 1; },
    });
    await engine.handleRestartSovits();
  } finally {
    globalThis.fetch = original;
  }
  const last = toasts.at(-1);
  return { last, act: () => { last.options.onAction(); return { opened, focused: focused.length }; } };
}

// Server texts: sovits_installation._incomplete_message and engine_recovery.engine_failure_message.
const INCOMPLETE = '引擎文件夹不完整，缺少 GPT_SoVITS/pretrained_models。可能还没解压完，请等解压完成或重新完整解压 GPT-SoVITS 集成包后再选择。';
const NOT_WRITABLE = '语音引擎无法读写当前目录。请将完整引擎文件夹移到「文档」等可写位置，在「语音服务」重新选择目录后启动。';

test('a start refused because the engine folder is incomplete offers to choose the folder', async () => {
  const { last, act } = await startWith([{ detail: INCOMPLETE }, 400]);
  assert.equal(last.message, INCOMPLETE);
  assert.equal(last.type, 'error');
  assert.equal(last.options?.actionLabel, '选择引擎文件夹');
  assert.deepEqual(act(), { opened: 1, focused: 1 });
});

test('an engine that cannot write to its folder offers to choose the moved folder', async () => {
  const { last } = await startWith([{ status: 'starting', message: 'ok' }],
    { state: 'failed', ready: false, message: NOT_WRITABLE });
  assert.equal(last.message, NOT_WRITABLE);
  assert.equal(last.options?.actionLabel, '选择引擎文件夹');
});

test('failures the folder does not cause keep a plain toast', async () => {
  for (const message of [
    '语音引擎因系统内存不足停止。请关闭占用内存的程序，再在「运行状态」页启动引擎。文字聊天可继续使用。',
    '语音引擎已关闭（引擎窗口被关闭或进程已退出）。点击「启动 SoVITS 引擎」即可重新启动；文字聊天可继续使用。',
  ]) {
    const { last } = await startWith([{ status: 'starting', message: 'ok' }], { state: 'failed', ready: false, message });
    assert.equal(last.message, message);
    assert.equal(last.options, null);
  }
  const { last } = await startWith([{ detail: '所选文件夹缺少 api_v2.py。请完整解压引擎包，在「语音服务」重新选择引擎文件夹。' }, 400]);
  assert.equal(last.options?.actionLabel, '选择引擎文件夹');
});
