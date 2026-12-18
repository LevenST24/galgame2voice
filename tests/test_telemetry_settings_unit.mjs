import assert from 'node:assert/strict';
import test from 'node:test';

function makeElement(initial = {}) {
  const listeners = new Map();
  const classes = new Set(initial.classes || []);
  return {
    hidden: false,
    disabled: false,
    textContent: '',
    innerHTML: '',
    className: '',
    dataset: {},
    ...initial,
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, force) => {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (force) {
          classes.add(c);
        } else {
          classes.delete(c);
        }
      },
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of listeners.get(type) || []) fn(event);
    },
    listenerCount(type) {
      return listeners.get(type)?.size || 0;
    },
  };
}

function setupGlobals({ hidden = false, hostRamEl = null } = {}) {
  const docListeners = new Map();
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  const prevFetch = globalThis.fetch;

  globalThis.document = {
    hidden,
    getElementById: (id) => (id === 'gDashHostRam' ? hostRamEl : null),
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, new Set());
      docListeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      docListeners.get(type)?.delete(fn);
    },
  };
  globalThis.window = {
    location: { hostname: '127.0.0.1' },
    addEventListener() {},
    removeEventListener() {},
  };

  return {
    docListeners,
    restore() {
      globalThis.document = prevDoc;
      globalThis.window = prevWin;
      globalThis.fetch = prevFetch;
    },
  };
}

test('isDashboardVisible respects settingsVisible, dashboardVisible, pendingTab, panel, tabs, and activeTab', async () => {
  const env = setupGlobals();
  try {
    const { createTelemetrySettingsController } = await import('../frontend/src/controllers/telemetry_settings.js');
    let settingsOpen = false;
    let dashOverride;
    const gpDashboard = makeElement();
    const gTabs = {
      querySelector: () => ({ dataset: { gtab: 'models' } }),
    };

    const ctrl = createTelemetrySettingsController(
      { gpDashboard, gTabs },
      {
        settingsVisible: () => settingsOpen,
        dashboardVisible: () => dashOverride,
      },
    );

    assert.equal(ctrl.isDashboardVisible(), false);
    settingsOpen = true;
    dashOverride = false;
    assert.equal(ctrl.isDashboardVisible(), false);
    dashOverride = true;
    assert.equal(ctrl.isDashboardVisible(), true);

    // Without dashboardVisible override
    const ctrl2 = createTelemetrySettingsController(
      { gpDashboard, gTabs },
      { settingsVisible: () => settingsOpen },
    );
    ctrl2.setPendingTab('models');
    assert.equal(ctrl2.isDashboardVisible(), false);
    ctrl2.setPendingTab('dashboard');
    assert.equal(ctrl2.isDashboardVisible(), true);

    ctrl2.onTabChange('models');
    // gpDashboard is visible, so panel check wins over activeTab
    assert.equal(ctrl2.isDashboardVisible(), true);
    gpDashboard.hidden = true;
    assert.equal(ctrl2.isDashboardVisible(), false);
    gpDashboard.hidden = false;
    gpDashboard.classList.add('hidden');
    assert.equal(ctrl2.isDashboardVisible(), false);

    // Fallback to gTabs and activeTab when no panel
    const ctrl3 = createTelemetrySettingsController(
      { gTabs },
      { settingsVisible: () => settingsOpen },
    );
    assert.equal(ctrl3.isDashboardVisible(), false);

    const ctrl4 = createTelemetrySettingsController(
      {},
      { settingsVisible: () => settingsOpen },
    );
    assert.equal(ctrl4.isDashboardVisible(), true);
    ctrl4.activeTab = 'models';
    assert.equal(ctrl4.isDashboardVisible(), false);

    ctrl.dispose();
    ctrl2.dispose();
    ctrl3.dispose();
    ctrl4.dispose();
  } finally {
    env.restore();
  }
});

test('renderEngineStatus handles starting lock, loading_slow unlock, ready transition, failed, and unconfirmed restart', async () => {
  const env = setupGlobals();
  try {
    const { createTelemetrySettingsController, UNCONFIRMED_RESTART_MESSAGE } = await import(
      '../frontend/src/controllers/telemetry_settings.js'
    );
    let readyCalls = 0;
    let unconfirmed = false;
    const dom = {
      gDashSovitsBadge: makeElement(),
      gDashSovitsStatus: makeElement(),
      gDashSovitsUrl: makeElement(),
      gBtnRestartSovits: makeElement(),
      gBtnTogglePrecision: makeElement(),
    };
    const ctrl = createTelemetrySettingsController(dom, {
      onEngineReady: () => { readyCalls += 1; },
      isEngineRestartUnconfirmed: () => unconfirmed,
    });

    // 1. starting -> locks buttons
    ctrl.renderEngineStatus({ state: 'starting', message: '正在启动' });
    assert.equal(dom.gDashSovitsBadge.textContent, '启动中');
    assert.equal(dom.gDashSovitsBadge.className, 'badge-status-pill badge-pill-yellow');
    assert.equal(dom.gBtnRestartSovits.disabled, true);
    assert.equal(dom.gBtnTogglePrecision.disabled, true);
    assert.equal(ctrl.lockedForLoading, true);
    assert.equal(ctrl.startError, null);

    // 2. loading_slow -> unlocks buttons and sets restart label
    ctrl.renderEngineStatus({ state: 'loading_slow', message: '加载较慢' });
    assert.equal(dom.gDashSovitsBadge.textContent, '加载较慢');
    assert.equal(dom.gBtnRestartSovits.disabled, false);
    assert.equal(dom.gBtnTogglePrecision.disabled, false);
    assert.match(dom.gBtnRestartSovits.innerHTML, /重启 SoVITS 引擎/);
    assert.equal(ctrl.lockedForLoading, false);

    // 3. ready after non-ready -> triggers onEngineReady and unconfirmed message
    unconfirmed = true;
    ctrl.renderEngineStatus({ state: 'ready', ready: true, message: 'OK', base_url: 'http://127.0.0.1:9880' });
    assert.equal(readyCalls, 1);
    assert.equal(dom.gDashSovitsBadge.textContent, '在线');
    assert.equal(dom.gDashSovitsBadge.className, 'badge-status-pill badge-pill-green');
    assert.equal(dom.gDashSovitsStatus.textContent, UNCONFIRMED_RESTART_MESSAGE);
    assert.equal(dom.gDashSovitsUrl.textContent, 'http://127.0.0.1:9880');

    // 4. failed -> sets startError and start label
    ctrl.renderEngineStatus({ state: 'failed', message: '端口被占用' });
    assert.equal(dom.gDashSovitsBadge.textContent, '启动失败');
    assert.equal(dom.gDashSovitsBadge.className, 'badge-status-pill badge-pill-red');
    assert.match(dom.gBtnRestartSovits.innerHTML, /启动 SoVITS 引擎/);
    assert.deepEqual(ctrl.startError, { state: 'failed', message: '端口被占用' });

    ctrl.clearStartError();
    assert.equal(ctrl.startError, null);
    ctrl.dispose();
  } finally {
    env.restore();
  }
});

test('fetchSystemTelemetry renders hardware precision, cache, uptime, and preserves startError on unavailable', async () => {
  const hostRamEl = makeElement();
  const env = setupGlobals({ hostRamEl });
  try {
    const { createTelemetrySettingsController } = await import('../frontend/src/controllers/telemetry_settings.js');
    let gpuState = null;
    const dom = {
      globalModal: makeElement(),
      gDashPrecisionBadge: makeElement(),
      gDashPrecisionVal: makeElement(),
      gBtnTogglePrecision: makeElement(),
      gBtnTogglePrecisionText: makeElement(),
      gDashDeviceVal: makeElement(),
      gDashHardwareVal: makeElement(),
      gDashUptimeVal: makeElement(),
      gDashCacheVal: makeElement(),
      gDashSovitsBadge: makeElement(),
      gDashSovitsStatus: makeElement(),
      gDashSovitsUrl: makeElement(),
      gBtnRestartSovits: makeElement(),
    };
    const ctrl = createTelemetrySettingsController(dom, {
      settingsVisible: () => true,
      onGpuAvailabilityChange: (v) => { gpuState = v; },
    });
    ctrl.renderEngineStatus({ state: 'failed', message: '上次启动失败' });

    globalThis.fetch = async (url) => {
      if (url.includes('/api/system/status')) {
        return new Response(JSON.stringify({
          hardware: {
            gpu_available: false,
            precision_source: 'managed_launch',
            inference_precision: 'cpu',
            system_memory_gb: 32,
            system_memory_avail_gb: 16.5,
          },
          app: { memory_usage_mb: 256.4, uptime_seconds: 3665, pid: 4321 },
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.includes('/api/cache/stats')) {
        return new Response(JSON.stringify({ total_entries: 12, total_size_mb: 3.45 }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/system/engine-status')) {
        return new Response(JSON.stringify({ state: 'unavailable', message: '未启动' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('{}', { status: 404 });
    };

    await ctrl.fetchSystemTelemetry();

    assert.equal(gpuState, false);
    assert.equal(dom.gDashPrecisionBadge.textContent, 'CPU');
    assert.equal(dom.gDashPrecisionVal.textContent, 'CPU 模式');
    assert.equal(dom.gBtnTogglePrecision.hidden, true);
    assert.equal(dom.gBtnTogglePrecisionText.textContent, '当前仅支持 CPU 模式');
    assert.equal(dom.gDashHardwareVal.textContent, '服务内存：256 MB');
    assert.equal(hostRamEl.textContent, '系统可用：16.5G / 32.0G');
    assert.equal(dom.gDashUptimeVal.textContent, '进程号：4321 · 运行：1小时 1分 5秒');
    assert.equal(dom.gDashCacheVal.textContent, '12 个文件 · 3.5 MB');
    // startError preserved because engine-status returned unavailable
    assert.equal(dom.gDashSovitsStatus.textContent, '上次启动失败');

    ctrl.dispose();
  } finally {
    env.restore();
  }
});

test('fetchSystemTelemetry handles total network failure and dispose prevents further work', async () => {
  const env = setupGlobals();
  try {
    const { createTelemetrySettingsController } = await import('../frontend/src/controllers/telemetry_settings.js');
    const refreshBtn = makeElement();
    let hiddenCalls = 0;
    const dom = {
      gBtnRefreshStatus: refreshBtn,
      gDashSovitsBadge: makeElement(),
      gDashSovitsStatus: makeElement(),
    };
    const ctrl = createTelemetrySettingsController(dom, {
      settingsVisible: () => false,
      onTelemetryHidden: () => { hiddenCalls += 1; },
    });

    assert.equal(refreshBtn.listenerCount('click'), 1);
    ctrl.syncTelemetryVisibility();
    assert.equal(hiddenCalls, 1);

    globalThis.fetch = async () => {
      throw new Error('network down');
    };
    await ctrl.fetchSystemTelemetry();
    assert.equal(dom.gDashSovitsBadge.textContent, '待检查');
    assert.match(dom.gDashSovitsStatus.textContent, /无法刷新状态/);

    ctrl.dispose();
    assert.equal(ctrl.disposed, true);
    assert.equal(refreshBtn.listenerCount('click'), 0);
    // Calling methods after dispose is a safe no-op
    ctrl.renderEngineStatus({ state: 'ready', ready: true });
    assert.equal(dom.gDashSovitsBadge.textContent, '待检查');
  } finally {
    env.restore();
  }
});
