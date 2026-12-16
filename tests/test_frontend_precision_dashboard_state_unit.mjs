import { afterEach, beforeEach, describe, it } from 'node:test';
import assert from 'node:assert/strict';

import {
  createTelemetrySettingsController,
  UNCONFIRMED_RESTART_MESSAGE,
} from '../frontend/src/controllers/telemetry_settings.js';

const originalFetch = globalThis.fetch;
const originalNavigatorDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'navigator');

function makeEl(extra = {}) {
  return {
    textContent: '',
    innerHTML: '',
    className: '',
    disabled: false,
    hidden: false,
    ...extra,
  };
}

function makeDom() {
  return {
    gDashSovitsBadge: makeEl(),
    gDashSovitsStatus: makeEl(),
    gDashSovitsUrl: makeEl(),
    gBtnRestartSovits: makeEl(),
    gBtnTogglePrecision: makeEl(),
    gBtnTogglePrecisionText: makeEl(),
    gDashPrecisionBadge: makeEl(),
    gDashPrecisionVal: makeEl(),
    gDashDeviceVal: makeEl(),
    gDashHardwareVal: makeEl(),
    gDashUptimeVal: makeEl(),
    gDashCacheVal: makeEl(),
  };
}

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

beforeEach(() => {
  if (!globalThis.navigator) {
    Object.defineProperty(globalThis, 'navigator', {
      value: { onLine: true },
      configurable: true,
      writable: true,
    });
  }
});

afterEach(() => {
  globalThis.fetch = originalFetch;
  if (originalNavigatorDescriptor) {
    Object.defineProperty(globalThis, 'navigator', originalNavigatorDescriptor);
  } else {
    delete globalThis.navigator;
  }
});

describe('TelemetrySettingsController engine & precision dashboard state', () => {
  it('renders ready state, fires onEngineReady on recovery, and shows unconfirmed restart message', () => {
    const dom = makeDom();
    let readyCount = 0;
    let unconfirmed = true;
    const ctrl = createTelemetrySettingsController(dom, {
      onEngineReady: () => { readyCount += 1; },
      isEngineRestartUnconfirmed: () => unconfirmed,
    });

    ctrl.renderEngineStatus({ state: 'starting', ready: false, message: '启动中' });
    assert.equal(dom.gBtnRestartSovits.disabled, true);
    assert.equal(dom.gBtnTogglePrecision.disabled, true);
    assert.match(dom.gBtnRestartSovits.innerHTML, /正在加载模型/);

    ctrl.renderEngineStatus({
      state: 'ready',
      ready: true,
      message: '运行正常',
      base_url: 'http://127.0.0.1:9880',
    });
    assert.equal(readyCount, 1);
    assert.equal(dom.gDashSovitsBadge.textContent, '在线');
    assert.equal(dom.gDashSovitsBadge.className, 'badge-status-pill badge-pill-green');
    assert.equal(dom.gDashSovitsStatus.textContent, UNCONFIRMED_RESTART_MESSAGE);
    assert.equal(dom.gDashSovitsUrl.textContent, 'http://127.0.0.1:9880');
    assert.equal(dom.gBtnRestartSovits.disabled, false);
    assert.equal(dom.gBtnTogglePrecision.disabled, false);
    assert.match(dom.gBtnRestartSovits.innerHTML, /重启 SoVITS 引擎/);

    unconfirmed = false;
    ctrl.renderEngineStatus({ state: 'failed', ready: false, message: '启动失败' });
    assert.equal(dom.gDashSovitsBadge.textContent, '启动失败');
    assert.match(dom.gBtnRestartSovits.innerHTML, /启动 SoVITS 引擎/);
  });

  it('formats FP16, CPU (no GPU), and pending-restart precision telemetry', async () => {
    const dom = makeDom();
    let gpuAvailable = null;
    const ctrl = createTelemetrySettingsController(dom, {
      settingsVisible: () => true,
      onGpuAvailabilityChange: (v) => { gpuAvailable = v; },
    });

    globalThis.fetch = async (url) => {
      if (url.includes('/api/system/status')) {
        return jsonResponse({
          hardware: {
            gpu_available: true,
            precision_source: 'managed_launch',
            inference_precision: 'fp16',
            gpu_name: 'RTX 4090',
            precision_pending_restart: true,
            next_inference_precision: 'FP32',
          },
          app: { memory_usage_mb: 512.4, pid: 4321, uptime_seconds: 3665 },
        });
      }
      if (url.includes('/api/cache/stats')) {
        return jsonResponse({ total_entries: 12, total_size_mb: 3.45 });
      }
      return jsonResponse({ state: 'ready', ready: true, message: '在线' });
    };

    await ctrl.fetchSystemTelemetry();
    assert.equal(gpuAvailable, true);
    assert.equal(dom.gDashPrecisionBadge.textContent, 'FP16');
    assert.equal(dom.gDashPrecisionBadge.className, 'badge-status-pill badge-pill-indigo');
    assert.equal(dom.gDashPrecisionVal.textContent, 'FP16 半精度');
    assert.equal(dom.gBtnTogglePrecisionText.textContent, '切为 FP32 重启');
    assert.match(dom.gDashDeviceVal.textContent, /已保存：FP32 单精度；重启引擎后生效/);
    assert.equal(dom.gDashHardwareVal.textContent, '服务内存：512 MB');
    assert.equal(dom.gDashUptimeVal.textContent, '进程号：4321 · 运行：1小时 1分 5秒');
    assert.equal(dom.gDashCacheVal.textContent, '12 个文件 · 3.5 MB');

    globalThis.fetch = async (url) => {
      if (url.includes('/api/system/status')) {
        return jsonResponse({
          hardware: {
            gpu_available: false,
            precision_source: 'managed_launch',
            inference_precision: 'CPU',
          },
          app: {},
        });
      }
      return jsonResponse({});
    };

    await ctrl.fetchSystemTelemetry();
    assert.equal(gpuAvailable, false);
    assert.equal(dom.gDashPrecisionBadge.textContent, 'CPU');
    assert.equal(dom.gBtnTogglePrecision.hidden, true);
    assert.equal(dom.gBtnTogglePrecisionText.textContent, '当前仅支持 CPU 模式');
    assert.equal(dom.gDashHardwareVal.textContent, '服务内存：正常');
    assert.equal(dom.gDashUptimeVal.textContent, '进程号：- · 运行：0小时 0分 0秒');
  });

  it('handles null-safe rendering when endpoints fail and stops after dispose()', async () => {
    const dom = makeDom();
    const ctrl = createTelemetrySettingsController(dom, {
      settingsVisible: () => true,
    });

    globalThis.fetch = async () => jsonResponse({ detail: 'error' }, 500);

    await ctrl.fetchSystemTelemetry();
    assert.equal(ctrl.lastEngineState, 'checking');
    assert.equal(dom.gDashSovitsBadge.textContent, '待检查');
    assert.equal(dom.gDashSovitsBadge.className, 'badge-status-pill badge-pill-yellow');

    ctrl.dispose();
    ctrl.renderEngineStatus({ state: 'ready', ready: true, message: 'ignored' });
    assert.equal(dom.gDashSovitsBadge.textContent, '待检查');
  });
});
