// @ts-check
// Global Settings Controller: Coordinator & compatibility facade for Providers, Telemetry, Engine
import {
  requestJson,
} from '../api.js';
import { showToast } from '../ui.js';
import { initEngineDirectory } from './engine_directory.js';
import { initVoiceReadings } from './voice_readings.js';
import { runSettingsMutation, saveConfirmedConfig } from './config_recovery.js';
import {
  createProviderSettingsController,
} from './provider_settings.js';
import {
  createTelemetrySettingsController,
} from './telemetry_settings.js';
import {
  createEngineSettingsController,
} from './engine_settings.js';
import {
  createMemorySettingsController,
} from './memory_settings.js';
import { initSettingsTabs, onModalChange } from '../settings_ui.js';
import { setPrivacyMode } from '../cache.js';
import { createSettingsDraftStore } from './settings_draft_store.js';

const $ = (id) => (typeof document !== 'undefined' ? document.getElementById?.(id) : null);

let _dom = {};
let _callbacks = {};
let providerController = null;
let telemetryController = null;
let engineController = null;
let memoryController = null;
let engineDirectory = null;
let voiceReadings = null;
let tabsCleanup = null;
let coordinatorCleanups = [];
let settingsCoordinatorRevision = 0;
let configSaving = false;
let configDirty = false;
let configRevision = 0;
let configLoad = 0;
let configLoaded = false;
const dirtyConfigFields = new Set();
const RESET_CONFIG_FIELDS = ['gPrecision', 'gVoiceKeep', 'gAudioRetention'];
let privateEndpointRevision = 0;
let privateEndpointSaved = false;
let privateEndpointSaving = false;
let precisionSavedRevision = 0;
let gpuAvailable = true;
const CONFIG_FIELDS = ['gParamSovitsUrl', 'gPrecision', 'gVoiceKeep', 'gAudioRetention'];
// The precision dropdown saves through its own handler; these fields autosave here.
const AUTOSAVE_CONFIG_FIELDS = ['gParamSovitsUrl', 'gVoiceKeep', 'gAudioRetention'];
let autosaveRunning = false;
let autosaveQueued = false;
let autosaveAfterLoad = false;
let discardConfigAfterClose = false;
const AUTOSAVE_RETRY_MS = 300;

// A blank, fractional or out-of-range value is refused instead of being saved as another number.
export function readRetentionMinutes(raw) {
  const minutes = Number(raw);
  if (!String(raw).trim() || !Number.isInteger(minutes) || minutes < 1 || minutes > 10080) {
    throw new Error('「临时语音保留时间」请填 1 到 10080 之间的整数分钟');
  }
  return minutes;
}

function _bindCoordinator(element, type, handler) {
  if (!element || typeof element.addEventListener !== 'function') return;
  const bound = (...args) => handler(...args);
  element.addEventListener(type, bound);
  coordinatorCleanups.push(() => {
    if (typeof element.removeEventListener === 'function') {
      element.removeEventListener(type, bound);
    }
  });
}

export function getCurrentActiveProvider() {
  return providerController ? providerController.getCurrentActiveProvider() : null;
}

/** 模型列表是否已读取过（成功或失败）；之前没有活跃模型不代表「未配置」。 */
export function haveProvidersLoaded() {
  return providerController ? providerController.haveProvidersLoaded() : false;
}

export function hasProviderReadError() {
  return providerController ? providerController.hasProviderReadError() : false;
}

export function getActiveProviderCheck() {
  return providerController ? providerController.getActiveProviderCheck() : null;
}

export function noteActiveProviderReplied() {
  providerController?.noteActiveProviderReplied();
}

export function loadProviders(options) {
  return providerController ? providerController.loadProviders(options) : Promise.resolve();
}

export function ensureProvidersLoaded() {
  return providerController ? providerController.ensureProvidersLoaded() : Promise.resolve();
}

export function onProviderChange() {
  return providerController?.onProviderChange();
}

export function handleProviderTest() {
  return providerController ? providerController.handleProviderTest() : Promise.resolve();
}

export function handleActivateProvider() {
  return providerController ? providerController.handleActivateProvider() : Promise.resolve(false);
}

export function handleRestartSovits(precision) {
  return engineController ? engineController.handleRestartSovits(precision) : Promise.resolve();
}

export function fetchSystemTelemetry() {
  return telemetryController ? telemetryController.fetchSystemTelemetry() : Promise.resolve();
}

function updateSaveButtons() {
  const busy = (providerController?.isProviderSaving() ?? false) || configSaving;
  if (_dom.gProviderActivate) _dom.gProviderActivate.disabled = busy;
  if (_dom.gTgSave) _dom.gTgSave.disabled = busy;
}

function settingsVisible() {
  return _dom.globalModal && !_dom.globalModal.hidden && !_dom.globalModal.classList.contains('hidden');
}

function discardConfigDraft() {
  configDirty = false;
  dirtyConfigFields.clear();
  autosaveAfterLoad = false;
}

function discardConfigIfClosed() {
  if (discardConfigAfterClose && !configSaving && !autosaveRunning && !settingsVisible()) {
    discardConfigDraft();
  }
}

function goToInferenceTab() {
  const tabBtn = _dom.gTabs ? _dom.gTabs.querySelector('[data-gtab="inference"]') : null;
  if (tabBtn) tabBtn.click();
}

/** Choosing the folder is the last thing a first-time user has to do, so go on to the start itself. */
async function startEngineIfStopped(saved) {
  if (!saved?.valid || !saved.runtime_available) return false;
  const coordinatorRevision = settingsCoordinatorRevision;
  const status = await requestJson('/api/system/engine-status', { cache: 'no-store' }, { timeoutMs: 5000 }).catch(() => null);
  // An engine that is running, loading or cannot be read stays as it is; so does one whose page the user left.
  if (!['unavailable', 'failed'].includes(status?.state) || coordinatorRevision !== settingsCoordinatorRevision
    || !settingsVisible() || !engineController || engineController.isRestarting()) return false;
  goToDashboardTab();
  void engineController.handleRestartSovits();
  return true;
}

function goToDashboardTab({ focusRestart = false } = {}) {
  // The toast that offers this outlives the settings window: reopen it instead of switching a hidden tab.
  if (!settingsVisible()) openGlobalSettings('dashboard');
  else {
    const tabBtn = _dom.gTabs ? _dom.gTabs.querySelector('[data-gtab="dashboard"]') : null;
    if (tabBtn) tabBtn.click();
  }
  if (focusRestart) _dom.gBtnRestartSovits?.focus?.();
}

export function initGlobalSettings(dom, callbacks = {}) {
  // 1. Release previous controllers and coordinator listeners
  telemetryController?.dispose();
  engineController?.dispose();
  providerController?.dispose();
  memoryController?.dispose();
  engineDirectory?.dispose?.();
  voiceReadings?.dispose();
  if (typeof tabsCleanup === 'function') {
    tabsCleanup();
    tabsCleanup = null;
  }
  for (const cleanup of coordinatorCleanups) {
    try { cleanup(); } catch (_) {}
  }
  coordinatorCleanups = [];

  // 2. Set coordinator state
  settingsCoordinatorRevision += 1;
  _dom = dom || {};
  _callbacks = callbacks || {};
  configSaving = false;
  configDirty = false;
  configRevision = 0;
  configLoaded = false;
  dirtyConfigFields.clear();
  privateEndpointRevision += 1;
  privateEndpointSaved = false;
  privateEndpointSaving = false;
  precisionSavedRevision += 1;
  gpuAvailable = true;
  autosaveRunning = false;
  autosaveQueued = false;
  autosaveAfterLoad = false;
  discardConfigAfterClose = false;

  // 3. Instantiate domain controllers
  providerController = createProviderSettingsController(_dom, {
    updateBadge: () => _callbacks.updateBadge?.(),
    updateSaveButtons,
    isConfigSaving: () => configSaving,
    isConnectionPreferencePending: connectionPreferencePending,
    settingsVisible,
    showToast,
    onModelReady: () => _callbacks.onModelReady?.(),
  });

  telemetryController = createTelemetrySettingsController(_dom, {
    settingsVisible,
    isRestarting: () => engineController?.isRestarting() ?? false,
    isEngineRestartUnconfirmed: () => engineController?.isEngineRestartUnconfirmed() ?? false,
    loadGlobalConfig,
    showToast,
    onGpuAvailabilityChange: (available) => {
      gpuAvailable = available !== false;
    },
    onTelemetryHidden: () => {
      providerController?.invalidateActiveProviderTest();
    },
    // Once a retried character load settles, refresh the 「音色」 chip.
    onEngineReady: () => { _callbacks.onEngineReady?.()?.then(loadGlobalConfig); },
  });

  engineController = createEngineSettingsController(_dom, {
    isConfigLoaded: () => configLoaded,
    isGpuAvailable: () => gpuAvailable,
    showToast,
    fetchSystemTelemetry: () => telemetryController?.fetchSystemTelemetry(),
    renderEngineStatus: (status) => telemetryController?.renderEngineStatus(status),
    goToInferenceTab,
    revokeAllCachedAudioUrls: () => _callbacks.revokeAllCachedAudioUrls?.(),
    // An autosaved choice is no longer a pending edit, so later loads may refresh it.
    onPrecisionSaved: (value) => {
      precisionSavedRevision += 1;
      if (_dom.gPrecision?.value === value) dirtyConfigFields.delete('gPrecision');
    },
  });

  memoryController = createMemorySettingsController(_dom, {
    getActiveSession: _callbacks.getActiveSession,
    showToast,
  });

  updateSaveButtons();

  // 4. Bind coordinator-owned controls
  if (_dom.gAllowPrivateEndpoints) {
    _bindCoordinator(_dom.gAllowPrivateEndpoints, 'change', savePrivateEndpointPreference);
  }

  CONFIG_FIELDS.forEach((field) => {
    for (const event of ['input', 'change']) {
      if (_dom[field]) {
        _bindCoordinator(_dom[field], event, () => {
          configDirty = true;
          configRevision += 1;
          dirtyConfigFields.add(field);
        });
      }
    }
  });
  AUTOSAVE_CONFIG_FIELDS.forEach((field) => {
    if (_dom[field]) _bindCoordinator(_dom[field], 'change', () => { autosaveConfig(); });
  });

  engineDirectory = initEngineDirectory(
    _dom,
    showToast,
    () => {
      // A start refused for the old folder no longer applies once a folder is saved.
      telemetryController?.clearStartError();
      _callbacks.onSovitsDirectorySaved?.();
    },
    () => goToDashboardTab({ focusRestart: true }),
    startEngineIfStopped,
  );

  voiceReadings = initVoiceReadings();

  // Tabs
  tabsCleanup = initSettingsTabs(_dom.gTabs, (name) => {
    memoryController.onTabChange(name);
    telemetryController.onTabChange(name);
    if (name === 'inference') voiceReadings?.load();
    _callbacks.onSettingsTabChange?.(name);
    _callbacks.onBehaviorTabChange?.(name);
  });

  // Settings cross-navigation
  for (const id of ['gOpenSessionSettings', 'gOpenCharacterSettings']) {
    const el = $(id);
    if (el) {
      _bindCoordinator(el, 'click', () => {
        if (_callbacks.onSettingsTabChange) {
          if (id === 'gOpenSessionSettings') _dom.gTabs?.querySelector('[data-gtab="session"]')?.click();
          return;
        }
        _callbacks.closeModal?.(_dom.globalModal);
        _callbacks.onOpenSessionSettings?.();
      });
    }
  }

  const openReading = $('gOpenChatExperience');
  if (openReading) {
    _bindCoordinator(openReading, 'click', () => {
      if (_callbacks.onSettingsTabChange) return;
      _callbacks.closeModal?.(_dom.globalModal);
      _callbacks.onOpenReadingSettings?.();
    });
  }

  // Global save footer button
  if (_dom.gTgSave) {
    _bindCoordinator(_dom.gTgSave, 'click', saveGlobalConfig);
  }

  // Diagnostic Chips
  const diagModelChip = $('gDiagModelChip');
  if (diagModelChip) {
    diagModelChip.style.cursor = 'pointer';
    _bindCoordinator(diagModelChip, 'click', () => {
      const tabBtn = _dom.gTabs ? _dom.gTabs.querySelector('[data-gtab="models"]') : null;
      if (tabBtn) tabBtn.click();
    });
  }
  const diagVoiceChip = $('gDiagVoiceChip');
  if (diagVoiceChip) {
    diagVoiceChip.style.cursor = 'pointer';
    _bindCoordinator(diagVoiceChip, 'click', () => {
      if (_callbacks.onSettingsTabChange) {
        _dom.gTabs?.querySelector('[data-gtab="session"]')?.click();
        return;
      }
      _callbacks.closeModal?.(_dom.globalModal);
      _callbacks.onOpenSessionSettings?.();
    });
  }

  // Reset parameters
  if (_dom.gResetBtn) {
    _bindCoordinator(_dom.gResetBtn, 'click', () => {
      if (typeof confirm === 'function' && !confirm('确定要将全局参数恢复为推荐默认值吗？')) return;
      configDirty = true;
      configRevision += 1;
      RESET_CONFIG_FIELDS.forEach((field) => dirtyConfigFields.add(field));
      if (_dom.gPrecision) _dom.gPrecision.value = 'auto';
      if (_dom.gVoiceKeep) _dom.gVoiceKeep.value = '7';
      if (_dom.gAudioRetention) _dom.gAudioRetention.value = '30';
      autosaveConfig();
    });
  }

  // Modal close buttons
  if (_dom.globalModal) {
    _dom.globalModal.querySelectorAll('[data-close]').forEach((btn) => {
      _bindCoordinator(btn, 'click', () => {
        if (_callbacks.closeModal) _callbacks.closeModal(_dom.globalModal);
      });
    });
  }
  // Like the other settings pages, closing the settings center drops unsaved model edits.
  coordinatorCleanups.push(onModalChange(() => {
    if (settingsVisible()) {
      discardConfigAfterClose = false;
      return;
    }
    providerController?.discardDraft();
    _callbacks.onSettingsClosed?.();
    // Autosave stores every finished edit, so a field still dirty here was refused (e.g. an
    // address typed with a full-width colon). Drop it like an unsaved model edit, so the next
    // visit shows the value in use and a later autosave does not resend the refused one.
    discardConfigAfterClose = true;
    discardConfigIfClosed();
  }));
}

/** @param {string | null} [tabName] */
export function openGlobalSettings(tabName = null) {
  providerController?.invalidateActiveProviderTest();
  providerController?.resetTestResultBox();
  const targetTabBtn = typeof tabName === 'string' && tabName && _dom.gTabs
    ? _dom.gTabs.querySelector(`[data-gtab="${tabName}"]`)
    : null;
  if (targetTabBtn) telemetryController?.setPendingTab(tabName);
  if (_callbacks.openModal) _callbacks.openModal(_dom.globalModal);
  if (targetTabBtn) {
    targetTabBtn.click();
    if (telemetryController?.pendingTab !== null) telemetryController?.onTabChange(tabName);
  } else {
    const activeTab = _dom.gTabs?.querySelector('.active')?.dataset.gtab;
    memoryController?.onTabChange(activeTab);
    telemetryController?.onTabChange(activeTab);
    _callbacks.onSettingsTabChange?.(activeTab);
    _callbacks.onBehaviorTabChange?.(activeTab);
  }
  loadProviders();
  loadGlobalConfig();
  if (settingsVisible()) telemetryController?.startTelemetryRefresh();
  else if (typeof document !== 'undefined' && !document.hidden) telemetryController?.fetchSystemTelemetry();
  if (_callbacks.loadSystemVersionInfo) {
    _callbacks.loadSystemVersionInfo(false).catch(() => {});
  }
}

export async function savePrivateEndpointPreference() {
  if (!_dom.gAllowPrivateEndpoints || privateEndpointSaving) return;
  const revision = ++privateEndpointRevision;
  const dom = _dom;
  const allowed = dom.gAllowPrivateEndpoints.checked;
  privateEndpointSaving = true;
  dom.gAllowPrivateEndpoints.disabled = true;
  if (dom.gPrivateEndpointsStatus) dom.gPrivateEndpointsStatus.textContent = '正在保存连接范围…';
  try {
    await saveConfirmedConfig({ allow_private_llm_endpoints: allowed });
    if (revision !== privateEndpointRevision) return;
    privateEndpointSaved = allowed;
    if (dom.gPrivateEndpointsStatus) dom.gPrivateEndpointsStatus.textContent = allowed
      ? '已保存：允许连接本机或局域网的模型服务。仅填写你信任的服务地址。'
      : '已保存：尚未允许连接本机或局域网的模型服务。';
  } catch (error) {
    if (revision !== privateEndpointRevision) return;
    dom.gAllowPrivateEndpoints.checked = privateEndpointSaved;
    if (dom.gPrivateEndpointsStatus) dom.gPrivateEndpointsStatus.textContent = `连接范围尚未确认保存，已恢复上次确认的选择。请重试：${error.message}`;
    showToast(`连接范围保存失败：${error.message}`, 'error');
  } finally {
    if (revision === privateEndpointRevision) {
      privateEndpointSaving = false;
      dom.gAllowPrivateEndpoints.disabled = false;
    }
  }
}

function connectionPreferencePending() {
  if (!privateEndpointSaving) return false;
  showToast('正在保存模型连接范围，请完成后再测试或启用模型。', 'info');
  return true;
}

export async function loadGlobalConfig() {
  engineDirectory?.load();
  const coordinatorRevision = settingsCoordinatorRevision;
  const targetDom = _dom;
  const load = ++configLoad;
  const privateRevision = privateEndpointRevision;
  const precisionRevision = precisionSavedRevision;
  try {
    const fetchVoice = _callbacks.fetchVoiceProfiles
      ? _callbacks.fetchVoiceProfiles().catch(() => null)
      : Promise.resolve(null);
    const [cfg] = await Promise.all([requestJson('/api/config'), fetchVoice]);
    if (coordinatorRevision !== settingsCoordinatorRevision || targetDom !== _dom || load !== configLoad) return;
    const configError = $('gConfigError');
    if (configError) { configError.textContent = ''; configError.classList.add('hidden'); }
    const s = cfg.settings || {};
    setPrivacyMode(cfg.privacy_mode);
    if (privateRevision === privateEndpointRevision && !privateEndpointSaving) {
      privateEndpointSaved = Boolean(s.allow_private_llm_endpoints);
      if (targetDom.gAllowPrivateEndpoints) targetDom.gAllowPrivateEndpoints.checked = privateEndpointSaved;
      if (targetDom.gPrivateEndpointsStatus) targetDom.gPrivateEndpointsStatus.textContent = privateEndpointSaved
        ? '允许连接本机或局域网的模型服务。更改后自动保存；仅填写你信任的服务地址。'
        : '允许连接本机或局域网的模型服务。使用 Ollama、LM Studio 或局域网模型时开启；更改后自动保存。仅填写你信任的服务地址。';
    }
    const provider = cfg.active_provider;
    const voiceProfiles = _callbacks.getVoiceProfiles ? _callbacks.getVoiceProfiles() : [];
    const activeProfileId = _callbacks.getActiveProfileId ? _callbacks.getActiveProfileId() : null;
    const activeVoice = voiceProfiles.find((p) => p.id === activeProfileId);

    const isOk = cfg.status === 'ok';
    const hasKey = Boolean(String(provider?.api_key || '').trim());
    const apiKeyUnreadable = Boolean(provider?.api_key_unreadable) && !hasKey;
    const missingKey = Boolean(provider) && (provider.id !== 'custom' || apiKeyUnreadable) && !hasKey;
    const providerStr = !provider
      ? '未配置'
      : apiKeyUnreadable
        ? `${provider.name} · 需重填 API Key`
        : missingKey
          ? `${provider.name} · 未填写 API Key`
          : `${provider.name} · ${provider.chat_model || '-'}`;
    const providerTitle = !provider
      ? '尚未配置对话模型'
      : apiKeyUnreadable
        ? `「${provider.name}」之前保存的 API 密钥在这台电脑上无法读取，请重新填写或清除`
        : missingKey
          ? `「${provider.name}」尚未填写 API Key，请先填写并保存`
          : providerStr;
    const voiceStr = activeVoice ? activeVoice.name : '未加载';

    const diagBackend = $('gDiagBackend');
    const diagBackendDot = $('gDiagBackendDot');
    const diagModel = $('gDiagModel');
    const diagModelDot = $('gDiagModelDot');
    const diagVoice = $('gDiagVoice');
    const diagVoiceDot = $('gDiagVoiceDot');

    if (diagBackend) diagBackend.textContent = isOk ? '运行正常' : String(cfg.status);
    if (diagBackendDot) diagBackendDot.className = `diag-dot ${isOk ? 'ok' : ''}`;
    if (diagModel) {
      diagModel.textContent = providerStr;
      diagModel.title = providerTitle;
    }
    if (diagModelDot) diagModelDot.className = `diag-dot ${provider && !missingKey ? 'ok' : ''}`;
    if (diagVoice) {
      diagVoice.textContent = voiceStr;
      diagVoice.title = voiceStr;
    }
    if (diagVoiceDot) diagVoiceDot.className = `diag-dot ${activeVoice ? 'ok' : ''}`;

    // Fill every field the user has not edited; edited fields keep their pending values.
    const fill = (field, apply) => {
      if (targetDom[field] && !dirtyConfigFields.has(field)) apply(targetDom[field]);
    };

    // 语音与推理参数
    fill('gParamSovitsUrl', (el) => { el.value = s.gpt_sovits_url || 'http://127.0.0.1:9880'; });
    if (precisionRevision === precisionSavedRevision) {
      fill('gPrecision', (el) => { el.value = s.inference_precision || 'auto'; });
    }
    fill('gVoiceKeep', (el) => { el.value = String(s.voice_keep_days ?? 7); });
    fill('gAudioRetention', (el) => { el.value = s.audio_retention_minutes || 30; });

    configLoaded = true;
    if (autosaveAfterLoad) {
      autosaveAfterLoad = false;
      autosaveConfig();
    }
  } catch (e) {
    if (coordinatorRevision !== settingsCoordinatorRevision || targetDom !== _dom || load !== configLoad) return;
    const configError = $('gConfigError');
    if (configError) { configError.textContent = e.message; configError.classList.remove('hidden'); }
    if (autosaveAfterLoad) {
      autosaveAfterLoad = false;
      showToast('自动保存失败：尚未读取到当前配置，请检查服务后重试。', 'error');
    }
  }
}

const settingsDraftStore = createSettingsDraftStore({
  isConfigSaving: () => configSaving,
  getProviderController: () => providerController,
  isConfigLoaded: () => configLoaded,
  showToast,
  reloadConfig: () => { loadGlobalConfig(); },
  getEngineDirectory: () => engineDirectory,
  getCoordinatorRevision: () => settingsCoordinatorRevision,
  setConfigSaving: (saving) => {
    configSaving = saving;
    updateSaveButtons();
    if (!saving) discardConfigIfClosed();
  },
  getConfigRevision: () => configRevision,
  // An autosave sends only the fields edited here, so a value another tab or device saved
  // after this page read the config is not written back from this page's old copy.
  readConfigPayload: ({ autosave = false } = {}) => {
    const wanted = field => !autosave || dirtyConfigFields.has(field);
    const payload = {};
    if (_dom.gParamSovitsUrl && wanted('gParamSovitsUrl')) {
      payload.gpt_sovits_url = _dom.gParamSovitsUrl.value.trim() || 'http://127.0.0.1:9880';
    }
    if (_dom.gPrecision && wanted('gPrecision')) payload.inference_precision = _dom.gPrecision.value;
    if (_dom.gVoiceKeep?.value && wanted('gVoiceKeep')) payload.voice_keep_days = Number(_dom.gVoiceKeep.value);
    if (wanted('gAudioRetention')) {
      payload.audio_retention_minutes = _dom.gAudioRetention ? readRetentionMinutes(_dom.gAudioRetention.value) : 30;
    }
    return payload;
  },
  runSettingsMutation,
  clearConfigDirtyIfUnchanged: (savedRevision) => {
    if (savedRevision === configRevision) {
      configDirty = false;
      dirtyConfigFields.clear();
    }
  },
  isConfigDirty: () => configDirty,
  refreshTelemetry: () => { fetchSystemTelemetry(); },
});

export async function saveGlobalConfig() {
  return settingsDraftStore.commitAll();
}

/**
 * Save the voice service page as soon as an edit is finished, so closing the settings never
 * leaves a value on screen that was not stored. Edits made while a save runs are saved next.
 */
export async function autosaveConfig() {
  if (autosaveRunning) {
    autosaveQueued = true;
    return;
  }
  const revision = settingsCoordinatorRevision;
  autosaveRunning = true;
  try {
    do {
      autosaveQueued = false;
      if (!configDirty) break;
      const result = await settingsDraftStore.commitAll({ autosave: true });
      if (revision !== settingsCoordinatorRevision) return;
      if (result === 'busy') {
        // Another save holds the config; try again once it is done.
        await new Promise((resolve) => setTimeout(resolve, AUTOSAVE_RETRY_MS));
        if (revision !== settingsCoordinatorRevision) return;
        autosaveQueued = true;
      } else if (result === 'not-loaded') {
        autosaveAfterLoad = true;
        break;
      }
    } while (autosaveQueued);
  } finally {
    if (revision === settingsCoordinatorRevision) {
      autosaveRunning = false;
      discardConfigIfClosed();
    }
  }
}
