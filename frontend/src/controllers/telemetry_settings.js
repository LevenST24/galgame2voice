// @ts-check
// Telemetry Settings Controller: System status polling, engine diagnostic card, hardware/cache telemetry
import { requestJson } from '../api.js';
import { openedFromAnotherDevice } from '../request.js';
import { onModalChange } from '../settings_ui.js';

export const UNCONFIRMED_RESTART_MESSAGE = '重启请求结果未确认；当前引擎已在线。计算方式以「启动计算方式」显示的状态为准。';

/** @param {number} count */
const roughly = count => (count < 1000 ? '不到 1000' : count < 10000 ? `约 ${Math.round(count / 1000) * 1000}` : `约 ${Number((count / 10000).toFixed(count < 100000 ? 1 : 0))} 万`);

/** The texts of the 「最近的聊天」 card. @param {any} data */
export function describeChats(data) {
  if (!data.replies_30_days) return { count: '近 30 天还没有聊过', speed: '', tokens: '近 30 天用量：-', source: '' };
  const seconds = (/** @type {number | null} */ ms) => ms && `${(ms / 1000).toFixed(1)} 秒`;
  const text = seconds(data.first_text_ms), voice = seconds(data.first_voice_ms);
  return {
    count: `今天 ${data.replies_today} 回 · 近 30 天 ${data.replies_30_days} 回`,
    speed: [text && `发出后一般 ${text}开始回复`, voice && `${voice}出声`].filter(Boolean).join('，'),
    // Read from the provider's cache, the unchanging start of the prompt costs a fraction and answers sooner.
    tokens: `近 30 天用量：${roughly(data.tokens_30_days)} token${data.cached_tokens_30_days ? `，其中${roughly(data.cached_tokens_30_days)} 读自缓存` : ''}`,
    source: `${data.tokens_reported ? '按模型服务报告的用量' : '模型服务没有报告用量的回复按字数估算'}，只算聊天回复；费用以模型服务的账单为准`,
  };
}

class TelemetrySettingsController {
  constructor(dom = {}, coordinator = {}) {
    this.dom = dom || {};
    this.coordinator = coordinator || {};
    /** @type {any} */
    this.telemetryTimer = null;
    this.telemetryGeneration = 0;
    this.telemetryActive = false;
    this.telemetryController = null;
    this.engineStatusRevision = 0;
    this.lastEngineState = null;
    /** @type {any} */
    this.startError = null;
    this.lockedForLoading = false;
    /** @type {string | null} */
    this.activeTab = null;
    /** @type {string | null} */
    this.pendingTab = null;
    this.unsubscribeVisibility = null;
    this.disposed = false;
    this.cleanups = [];

    this._bindEvents();
  }

  _bind(element, type, handler) {
    if (!element || typeof element.addEventListener !== 'function') return;
    const bound = (...args) => {
      if (this.disposed) return;
      return handler(...args);
    };
    element.addEventListener(type, bound);
    this.cleanups.push(() => {
      if (typeof element.removeEventListener === 'function') {
        element.removeEventListener(type, bound);
      }
    });
  }

  _bindEvents() {
    if (this.dom.gBtnRefreshStatus) {
      this._bind(this.dom.gBtnRefreshStatus, 'click', () => {
        this.fetchSystemTelemetry();
        this.coordinator.loadGlobalConfig?.();
        this.coordinator.showToast?.('诊断数据已刷新', 'info');
      });
    }

    const doc = typeof document !== 'undefined' ? document : null;
    if (doc) {
      const sync = () => this.syncTelemetryVisibility();
      doc.addEventListener?.('visibilitychange', sync);
      const unsubModal = onModalChange(sync);
      this.unsubscribeVisibility = () => {
        unsubModal();
        doc.removeEventListener?.('visibilitychange', sync);
      };
    }
  }

  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    this.stopTelemetryRefresh();
    if (this.unsubscribeVisibility) {
      this.unsubscribeVisibility();
      this.unsubscribeVisibility = null;
    }
    for (const cleanup of this.cleanups) {
      try { cleanup(); } catch (_) {}
    }
    this.cleanups = [];
    this.dom = {};
    this.coordinator = {};
  }

  isDashboardVisible() {
    if (!this.coordinator.settingsVisible?.()) return false;
    if (typeof this.coordinator.dashboardVisible === 'function') {
      return Boolean(this.coordinator.dashboardVisible());
    }
    if (this.pendingTab !== null) {
      return this.pendingTab === 'dashboard';
    }
    const doc = typeof document !== 'undefined' ? document : null;
    const panel = this.dom.gpDashboard || doc?.getElementById?.('gp-dashboard') || null;
    if (panel) {
      return !panel.hidden && !panel.classList?.contains('hidden');
    }
    const activeTab = this.dom.gTabs?.querySelector?.('.active')?.dataset?.gtab;
    if (activeTab) return activeTab === 'dashboard';
    if (this.activeTab !== null) return this.activeTab === 'dashboard';
    return true;
  }

  /** @param {string | null} name */
  setPendingTab(name) {
    if (this.disposed) return;
    this.pendingTab = name || null;
  }

  /** @param {string | null | undefined} name */
  onTabChange(name) {
    if (this.disposed) return;
    this.pendingTab = null;
    this.activeTab = name || null;
    this.syncTelemetryVisibility();
  }

  syncTelemetryVisibility() {
    if (this.disposed) return;
    const doc = typeof document !== 'undefined' ? document : null;
    if (!this.coordinator.settingsVisible?.() || doc?.hidden) {
      this.stopTelemetryRefresh();
      this.coordinator.onTelemetryHidden?.();
      return;
    }
    if (this.isDashboardVisible()) {
      this.startTelemetryRefresh();
    } else {
      this.stopTelemetryRefresh();
    }
  }

  startTelemetryRefresh() {
    const doc = typeof document !== 'undefined' ? document : null;
    if (this.disposed || this.telemetryActive || doc?.hidden || !this.isDashboardVisible()) return;
    this.telemetryActive = true;
    const generation = ++this.telemetryGeneration;
    const refresh = async () => {
      if (!this.coordinator.isRestarting?.() && !(typeof document !== 'undefined' && document.hidden)) {
        await this.fetchSystemTelemetry();
      }
      if (this.disposed || generation !== this.telemetryGeneration) return;
      if (!this.isDashboardVisible()) {
        this.stopTelemetryRefresh();
        return;
      }
      this.telemetryTimer = setTimeout(refresh, 5000);
    };
    refresh();
  }

  stopTelemetryRefresh() {
    clearTimeout(this.telemetryTimer);
    this.telemetryTimer = null;
    this.telemetryActive = false;
    this.telemetryController?.abort();
    this.telemetryController = null;
    this.telemetryGeneration += 1;
    this.engineStatusRevision += 1;
  }

  renderEngineStatus(status = {}) {
    if (this.disposed) return;
    this.engineStatusRevision += 1;
    this._applyEngineStatus(status);
    this.startError = status.state === 'failed' || status.state === 'checking' ? status : null;
  }

  clearStartError() {
    this.startError = null;
  }

  _applyEngineStatus(status = {}) {
    if (this.disposed) return;
    const wasDown = this.lastEngineState != null && this.lastEngineState !== 'ready';
    this.lastEngineState = status.state || null;
    const ready = status.state === 'ready' && status.ready === true;
    if (ready && wasDown) this.coordinator.onEngineReady?.();
    const loading = status.state === 'starting' || status.state === 'loading_slow';
    const checking = status.state === 'checking';
    if (this.dom.gDashSovitsBadge) {
      this.dom.gDashSovitsBadge.className = `badge-status-pill badge-pill-${ready ? 'green' : loading || checking ? 'yellow' : 'red'}`;
      this.dom.gDashSovitsBadge.textContent = ready ? '在线' : status.state === 'loading_slow' ? '加载较慢'
        : loading ? '启动中' : checking ? '待确认' : status.state === 'failed' ? '启动失败' : '离线';
    }
    if (this.dom.gDashSovitsStatus) {
      const unconfirmed = this.coordinator.isEngineRestartUnconfirmed ? this.coordinator.isEngineRestartUnconfirmed() : false;
      this.dom.gDashSovitsStatus.textContent = ready && unconfirmed && !status.message?.includes('重启请求结果未确认')
        ? UNCONFIRMED_RESTART_MESSAGE
        : status.message;
    }
    if (this.dom.gDashSovitsUrl && status.base_url) {
      this.dom.gDashSovitsUrl.textContent = status.base_url;
    }
    const button = this.dom.gBtnRestartSovits;
    const restarting = Boolean(this.coordinator.isRestarting?.());
    // A slow load is a running engine: 「重启」 is what helps, as when it was started from another tab.
    const restartable = ready || status.state === 'loading_slow' || (checking && status.was_ready === true);
    // While a fresh launch is still loading (started from another tab or before a reload),
    // pressing 启动/重启 would kill it and load from scratch. Lock both buttons until it
    // settles; a slow or unconfirmed load unlocks them so a stuck engine can be restarted.
    const lock = !restarting && status.state === 'starting';
    if (lock && !this.lockedForLoading) {
      this.lockedForLoading = true;
      if (button) {
        button.disabled = true;
        button.innerHTML = '<svg class="icon"><use href="#i-play"></use></svg><span>正在加载模型…</span>';
      }
      if (this.dom.gBtnTogglePrecision) this.dom.gBtnTogglePrecision.disabled = true;
    } else if (!lock && this.lockedForLoading) {
      this.lockedForLoading = false;
      if (button && !restarting) {
        button.disabled = false;
        if (!(restartable || status.state === 'failed' || status.state === 'unavailable')) {
          button.innerHTML = '<svg class="icon"><use href="#i-play"></use></svg><span>重启 SoVITS 引擎</span>';
        }
      }
      if (this.dom.gBtnTogglePrecision && !restarting) this.dom.gBtnTogglePrecision.disabled = false;
    }
    const idle = button && !button.disabled && !restarting;
    if (idle && (restartable || status.state === 'failed' || status.state === 'unavailable')) {
      const label = restartable ? '重启 SoVITS 引擎' : '启动 SoVITS 引擎';
      button.innerHTML = `<svg class="icon"><use href="#i-play"></use></svg><span>${label}</span>`;
    }
  }

  async fetchSystemTelemetry() {
    if (this.disposed) return;
    const doc = typeof document !== 'undefined' ? document : null;
    if (doc?.hidden || (this.dom.globalModal && !this.coordinator.settingsVisible?.())) return;
    this.telemetryController?.abort();
    const controller = new AbortController();
    this.telemetryController = controller;
    const revision = ++this.engineStatusRevision;
    const current = () => !this.disposed && this.telemetryController === controller && !controller.signal.aborted && revision === this.engineStatusRevision;

    try {
      /** @type {any} */ let statusRes = null;
      /** @type {any} */ let engineRes = null;
      const renderStatus = (data) => {
        if (!current() || !data) return;
        const isRestarting = this.coordinator.isRestarting ? this.coordinator.isRestarting() : false;

        // 1. Precision & GPU
        if (data.hardware && revision === this.engineStatusRevision && !isRestarting) {
          const hasNoGpu = data.hardware.gpu_available === false;
          this.coordinator.onGpuAvailabilityChange?.(!hasNoGpu);
          const prec = data.hardware.precision_source === 'managed_launch'
            ? (data.hardware.inference_precision || '').toUpperCase() : '';
          const isCpu = prec === 'CPU';
          const isFp16 = prec === 'FP16';
          const known = isCpu || isFp16 || prec === 'FP32';
          const labels = { CPU: 'CPU 模式', FP16: 'FP16 半精度', FP32: 'FP32 单精度' };
          if (this.dom.gDashPrecisionBadge) {
            if (!known) {
              this.dom.gDashPrecisionBadge.className = 'badge-status-pill badge-pill-yellow';
              this.dom.gDashPrecisionBadge.textContent = '待确认';
            } else if (isCpu) {
              this.dom.gDashPrecisionBadge.className = 'badge-status-pill badge-pill-yellow';
              this.dom.gDashPrecisionBadge.textContent = 'CPU';
            } else if (isFp16) {
              this.dom.gDashPrecisionBadge.className = 'badge-status-pill badge-pill-indigo';
              this.dom.gDashPrecisionBadge.textContent = 'FP16';
            } else {
              this.dom.gDashPrecisionBadge.className = 'badge-status-pill badge-pill-green';
              this.dom.gDashPrecisionBadge.textContent = 'FP32';
            }
          }
          if (this.dom.gDashPrecisionVal) {
            this.dom.gDashPrecisionVal.textContent = labels[prec] || '计算方式待确认';
          }
          if (this.dom.gBtnTogglePrecision) {
            this.dom.gBtnTogglePrecision.hidden = Boolean(isCpu && hasNoGpu);
          }
          if (this.dom.gBtnTogglePrecisionText) {
            if (!known) {
              this.dom.gBtnTogglePrecisionText.textContent = '按已保存设置启动';
            } else if (isCpu) {
              this.dom.gBtnTogglePrecisionText.textContent = hasNoGpu
                ? '当前仅支持 CPU 模式'
                : '切为 GPU(FP16)';
            } else if (isFp16) {
              this.dom.gBtnTogglePrecisionText.textContent = hasNoGpu
                ? '切为 CPU 模式'
                : '切为 FP32 重启';
            } else {
              this.dom.gBtnTogglePrecisionText.textContent = '切为 CPU 模式';
            }
          }
          if (this.dom.gDashDeviceVal) {
            if (!known) {
              this.dom.gDashDeviceVal.textContent = '启动配置待确认；外部引擎请在对应程序中查看。';
            } else if (data.hardware.precision_pending_restart === true) {
              this.dom.gDashDeviceVal.textContent = `已保存：${labels[data.hardware.next_inference_precision] || '新的计算方式'}；重启引擎后生效。`;
            } else if (isCpu) {
              this.dom.gDashDeviceVal.textContent = '免显存占用 · 依托物理大内存';
            } else {
              this.dom.gDashDeviceVal.textContent = data.hardware.gpu_name ? data.hardware.gpu_name : '硬件加速中';
            }
          }
          if (this.dom.gDashHardwareVal) {
            const procMem =
              data.app && data.app.memory_usage_mb !== undefined && data.app.memory_usage_mb !== null
                ? `${Math.round(data.app.memory_usage_mb)} MB`
                : '正常';
            this.dom.gDashHardwareVal.textContent = `服务内存：${procMem}`;
          }
          const hostRamEl = typeof document !== 'undefined' ? document.getElementById?.('gDashHostRam') : null;
          if (hostRamEl) {
            if (data.hardware.system_memory_gb && data.hardware.system_memory_avail_gb) {
              hostRamEl.textContent = `系统可用：${data.hardware.system_memory_avail_gb.toFixed(1)}G / ${data.hardware.system_memory_gb.toFixed(1)}G`;
            } else {
              hostRamEl.textContent = '系统内存：良好';
            }
          }
        }

        // 2. Uptime & PID
        if (data.app && this.dom.gDashUptimeVal) {
          const sec = Math.round(data.app.uptime_seconds || 0);
          const h = Math.floor(sec / 3600);
          const m = Math.floor((sec % 3600) / 60);
          const s = sec % 60;
          this.dom.gDashUptimeVal.textContent = `进程号：${data.app.pid || '-'} · 运行：${h}小时 ${m}分 ${s}秒`;
        }
      };

      const options = { signal: controller.signal };
      // An engine that was never launched reads as a generic 'unavailable'; keep the reason the
      // last start failed or was refused until the user starts again or the engine state changes.
      const shown = (data) => {
        if (data.state !== 'unavailable') this.startError = null;
        return this.startError || data;
      };
      const statusRead = requestJson('/api/system/status', options, { timeoutMs: 15000 }).catch(() => null).then((data) => {
        statusRes = data;
        renderStatus(data);
      });
      const cacheRead = requestJson('/api/cache/stats', options, { timeoutMs: 15000 }).catch(() => null).then((data) => {
        if (current() && data && this.dom.gDashCacheVal) {
          this.dom.gDashCacheVal.textContent = `${data.total_entries || 0} 个文件 · ${(data.total_size_mb || 0).toFixed(1)} MB`;
        }
      });
      const chatRead = requestJson(`/api/metrics/chat?utc_offset_minutes=${0 - new Date().getTimezoneOffset()}`, options, { timeoutMs: 15000 }).catch(() => null).then((data) => {
        if (!current() || !data || !this.dom.gDashChatCount) return;
        const { count, speed, tokens, source } = describeChats(data);
        this.dom.gDashChatCount.textContent = count;
        this.dom.gDashChatSpeed.textContent = speed;
        this.dom.gDashChatTokens.textContent = tokens;
        this.dom.gDashChatTokens.title = source;
      });
      const engineRead = requestJson('/api/system/engine-status', options, { timeoutMs: 10000 }).catch(() => null).then((data) => {
        engineRes = data;
        const isRestarting = this.coordinator.isRestarting ? this.coordinator.isRestarting() : false;
        if (current() && data?.state && !isRestarting) {
          this._applyEngineStatus(shown(data));
        }
      });

      await Promise.all([statusRead, cacheRead, chatRead, engineRead]);
      const isRestarting = this.coordinator.isRestarting ? this.coordinator.isRestarting() : false;
      if (current() && !isRestarting) {
        if (engineRes?.state) {
          const fallbackUrl = statusRes?.gpt_sovits ? (statusRes.gpt_sovits.base_url || 'http://127.0.0.1:9880') : undefined;
          this._applyEngineStatus(shown({
            ...engineRes,
            base_url: engineRes.base_url || fallbackUrl,
          }));
        } else if (statusRes?.gpt_sovits && this.dom.gDashSovitsStatus) {
          const isOnline = statusRes.gpt_sovits.status === 'reachable';
          if (isOnline || !['starting', 'loading_slow', 'checking', 'failed'].includes(this.lastEngineState)) {
            this._applyEngineStatus({
              state: isOnline ? 'ready' : 'unavailable',
              ready: isOnline,
              base_url: statusRes.gpt_sovits.base_url || 'http://127.0.0.1:9880',
              message: isOnline ? `运行正常 (${statusRes.gpt_sovits.latency_ms || 0}ms)` : '服务未响应（可点下方配置或重启）',
            });
          } else if (this.dom.gDashSovitsUrl && statusRes.gpt_sovits.base_url) {
            this.dom.gDashSovitsUrl.textContent = statusRes.gpt_sovits.base_url;
          }
        } else if (!statusRes && this.dom.gDashSovitsStatus) {
          this.lastEngineState = 'checking';
          this.dom.gDashSovitsStatus.textContent = openedFromAnotherDevice()
            ? '无法刷新状态，请确认这台设备和电脑连着同一个 Wi-Fi，且电脑上的启动窗口没有关。'
            : '无法刷新状态，请保留启动窗口；若已关闭，请重新双击启动。';
          if (this.dom.gDashSovitsBadge) {
            this.dom.gDashSovitsBadge.textContent = '待检查';
            this.dom.gDashSovitsBadge.className = 'badge-status-pill badge-pill-yellow';
          }
        }
      }
    } catch (e) {
      if (!controller.signal.aborted) console.warn('Failed to fetch telemetry:', e);
    } finally {
      if (this.telemetryController === controller) {
        this.telemetryController = null;
      }
      controller.abort();
    }
  }
}

export function createTelemetrySettingsController(dom, coordinator) {
  return new TelemetrySettingsController(dom, coordinator);
}
