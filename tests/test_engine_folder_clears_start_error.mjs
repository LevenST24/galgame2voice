import assert from 'node:assert/strict';
import test from 'node:test';
import { fetchSystemTelemetry, initGlobalSettings, openGlobalSettings } from '../frontend/src/controllers/global_settings.js';
import { openModal, closeModal } from '../frontend/src/settings_ui.js';

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(resolve => setImmediate(resolve)); };
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
function element(extra = {}) {
  const classes = new Set(['hidden']);
  const listeners = new Map();
  return { textContent: '', hidden: true, inert: false, disabled: false, innerHTML: '', value: '',
    classList: { add: x => classes.add(x), remove: x => classes.delete(x), contains: x => classes.has(x) },
    querySelectorAll: () => [], querySelector: () => null,
    addEventListener: (type, fn) => { listeners.set(type, [...(listeners.get(type) || []), fn]); },
    removeEventListener: (type, fn) => { listeners.set(type, (listeners.get(type) || []).filter(f => f !== fn)); },
    fire: async type => { for (const fn of listeners.get(type) || []) await fn({}); },
    ...extra,
  };
}
globalThis.document = { getElementById: () => null, activeElement: null, hidden: false };
globalThis.localStorage = { getItem: () => null, setItem() {} };

test('saving the engine folder clears the stale "no folder chosen" start failure on 运行状态', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const NO_DIR = '尚未选择语音引擎目录。请在「设置中心 → 语音服务」点击「选择文件夹」，选择完整解压的引擎包并保存。';
  let directory = '';
  let started = false;
  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET';
    if (url === '/api/system/restart_sovits') {
      if (!directory) return response({ detail: NO_DIR }, 400);
      started = true;
      return response({ message: '引擎开始加载，请稍候。' });
    }
    if (url === '/api/system/sovits-directory' && method === 'PUT') {
      directory = JSON.parse(options.body).directory;
      return response({ directory, valid: true, runtime_available: true, message: '引擎目录有效，可在「运行状态」中启动或重启引擎。' });
    }
    if (url === '/api/system/sovits-directory') return response({ directory, valid: Boolean(directory), message: '' });
    if (url.endsWith('/engine-status')) {
      if (started) return response({ state: 'ready', ready: true, message: '语音引擎已就绪。' });
      return response({ state: 'unavailable', ready: false, base_url: 'http://127.0.0.1:9880',
        message: '语音引擎尚未就绪。请在「语音服务」选择引擎目录后启动，或检查已配置的远端引擎地址。文字聊天可继续使用。' });
    }
    return response({});
  };
  const dom = {
    globalModal: element(), gDashSovitsBadge: element(), gDashSovitsStatus: element(),
    gBtnRestartSovits: element({ innerHTML: '<span>启动 SoVITS 引擎</span>' }),
    gSovitsDirectory: element(), gSaveSovitsDirectory: element(), gSovitsDirectoryStatus: element(),
  };
  initGlobalSettings(dom, { openModal, closeModal });
  t.after(() => closeModal(dom.globalModal));
  openGlobalSettings('dashboard');
  await settle();

  // Player presses 启动 before choosing a folder: the start is refused with the folder hint.
  await dom.gBtnRestartSovits.fire('click');
  await settle();
  assert.equal(dom.gDashSovitsBadge.textContent, '启动失败');
  assert.match(dom.gDashSovitsStatus.textContent, /尚未选择语音引擎目录/);

  // Player chooses and saves the folder in 语音服务, then comes back to 运行状态.
  dom.gSovitsDirectory.value = '/games/GPT-SoVITS';
  await dom.gSovitsDirectory.fire('input');
  await dom.gSaveSovitsDirectory.fire('click');
  await settle();
  assert.equal(directory, '/games/GPT-SoVITS', 'folder saved (precondition)');
  await fetchSystemTelemetry();
  await settle();

  assert.doesNotMatch(dom.gDashSovitsStatus.textContent, /尚未选择语音引擎目录/,
    'the dashboard still tells the player to choose the folder they just saved');
  assert.notEqual(dom.gDashSovitsBadge.textContent, '启动失败');
});
