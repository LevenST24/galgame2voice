// @ts-check
// 应用入口：事件绑定、渲染调度、设置协调、流式回复
import {
  state,
  loadState,
  saveState,
  storageChangedByAnotherPage,
  getStorageStatus,
  createSession,
  deleteSession,
  sessionsByRecent,
  getSession,
  getActive,
  addMessage,
  autoTitle,
  uid,
  DEFAULT_SESSION_SETTINGS,
  GREETING,
  LEGACY_GREETINGS,
} from './store.js';
import { createConversation } from './conversation.js';
import { createLineAudioRecovery } from './controllers/line_audio_recovery.js';
import { mountAdv } from './adv/adv_app.js';
import { startOfflineDemo } from './adv/demo_runner.js';
import { CONFIG_PANEL_FIELDS } from './adv/config_panel.js';
import { getModelStatus } from './model_badge.js';
import { audioStore } from './voice.js';
import { fetchAndCacheAudio, pruneUnreferencedRecordings, putCachedAudioBlob, setPrivacyMode } from './cache.js';
import { streamAudioController } from './audio_player.js';
import { renderSessionList, showToast, needsModelSettings, needsSessionSettings, voiceErrorGuidance } from './ui.js';
import { advActions, createTitleActions } from './adv/actions.js';
import { showTitle } from './adv/title_hook.js';
import { createPortraitCache } from './adv/portrait_cache.js';

import { initAuthInterceptor, promptConsoleToken } from './auth.js';
import { createSettingsCenter } from './controllers/settings_center.js';
import { createBehaviorSettings } from './controllers/behavior_settings.js';
import { initSessionBackup } from './controllers/session_backup.js';
import { requestJson } from './api.js';
import { persistSession, deletePersistedSession, isSessionDeleting, isSessionImporting, fetchAllSessions, fetchSessionHistoryPage, earliestServerMessageId,
  reserveSessionImport, forgetDeletedSessions } from './session_api.js';
import { serverTimestamp, normalizeLines, pickSettings } from './session_data.js';
import { openModal, closeModal, closeAllModals, hasOpenModal, initSettingsUi, onModalChange } from './settings_ui.js';

// Modular controllers
import { initUpdateManager, loadSystemVersionInfo } from './controllers/update_manager.js';
import {
  initVoiceSettings,
  openSessionSettings,
  ensureSessionVoiceSelect,
  cancelSessionSettingsLoad,
  fetchVoiceProfiles,
  ensureSessionVoice,
  getVoiceProfiles,
  getActiveProfileId,
  invalidateEngineDirectoryScan,
  retryFailedSessionVoice,
} from './controllers/voice_settings.js';
import {
  initGlobalSettings,
  openGlobalSettings,
  ensureProvidersLoaded,
  getCurrentActiveProvider,
  getActiveProviderCheck,
  haveProvidersLoaded,
  hasProviderReadError,
  noteActiveProviderReplied,
} from './controllers/global_settings.js';
import {
  initAudioPlayerUi,
  playUserVoice,
  stopCurrentVoice,
  revokeAllCachedAudioUrls,
  toggleVoiceMode,
  getCurrentVoice,
  clearMicTimers,
  disarmMicAutoSend,
  takePendingVoice,
  deferMicSend,
  toggleMic,
  cancelMic,
} from './controllers/audio_player_ui.js';

// Stable integration point for the separately implemented title screen.
export { advActions };

const appDependencies = {
  state, getActive, getSession, addMessage, uid,
  saveState, persistSession, isSessionDeleting, audioStore, putCachedAudioBlob,
  fetchAndCacheAudio, streamAudioController, getCurrentVoice, stopCurrentVoice,
  clearMicTimers, disarmMicAutoSend, takePendingVoice, deferMicSend, renderSessionList,
  showToast, autoTitle, fetchSessionHistoryPage, earliestServerMessageId,
  getCurrentActiveProvider, getVoiceProfiles, haveProvidersLoaded, hasProviderReadError,
  ensureProvidersLoaded, noteActiveProviderReplied,
  openGlobalSettings, openSessionSettings,
  showTitle,
};

/** @param {Record<string, any>} bm */
export function mapBackendMessage(bm) {
  /** @type {Record<string, any>} */
  const msg = {
    id: `m_${bm.id}`,
    ...(Number.isSafeInteger(bm.id) && bm.id > 0 ? { serverMessageId: bm.id } : {}),
    role: bm.role,
    content: bm.content_chinese,
    japanese: bm.content_japanese || '',
    audioUrls: bm.audio_url ? [bm.audio_url] : [],
    ts: serverTimestamp(bm.created_at),
  };
  if (Array.isArray(bm.lines)) {
    msg.lines = normalizeLines(bm.lines);
  }
  return msg;
}

/** @param {Record<string, any> | null | undefined} msg @returns {number | null} */
function extractServerId(msg) {
  if (!msg) return null;
  if (Number.isSafeInteger(msg.serverMessageId) && msg.serverMessageId > 0) {
    return msg.serverMessageId;
  }
  if (typeof msg.id === 'string') {
    const match = /^m_(\d+)$/.exec(msg.id);
    if (match) {
      const parsed = Number(match[1]);
      if (Number.isSafeInteger(parsed) && parsed > 0) return parsed;
    }
  }
  return null;
}

function isLocalStarterGreeting(msg) {
  return (
    msg.noVoice &&
    msg.role === 'assistant' &&
    (msg.content === GREETING || LEGACY_GREETINGS.includes(msg.content)) &&
    extractServerId(msg) === null
  );
}

/** @param {Record<string, any> | null | undefined} bs */
function hasServerChatMessages(bs) {
  const count = Number(bs?.message_count) || 0;
  if (count <= 0) return false;
  if (count === 1 && (bs?.last_message === GREETING || LEGACY_GREETINGS.includes(bs?.last_message))) {
    return false;
  }
  return true;
}

/**
 * Mirrors SovitsEndpoint.is_local: plain http on a loopback host without a subpath,
 * the only kind of engine this app starts itself from a local folder.
 * @param {unknown} url
 */
function isManagedEngineUrl(url) {
  try {
    const u = new URL(String(url || ''));
    const host = u.hostname.replace(/^\[|\]$/g, '').toLowerCase();
    return u.protocol === 'http:' && (u.pathname === '/' || u.pathname === '')
      && (host === 'localhost' || host === '::1' || /^127\.\d+\.\d+\.\d+$/.test(host));
  } catch {
    return false;
  }
}

// 服务端会删掉没得到回复的提问，所以每条失败提问都只在本地；只有末尾那条提供「重新发送」。
function retainLocalOnlyMessages(messages = []) {
  return messages.filter((m) =>
    isLocalStarterGreeting(m) ||
    (m.role === 'user' && m.failed && extractServerId(m) === null)
  );
}

/** @param {Record<string, any> | null | undefined} msg */
function isUnpersistedLocalReply(msg) {
  return Boolean(
    msg &&
    msg.role === 'assistant' &&
    extractServerId(msg) === null &&
    Number.isSafeInteger(msg.serverUserMessageId) &&
    !msg.turnConflict
  );
}

/** @param {import('./session_data.js').ChatSession | null | undefined} session */
function hasPersistedServerState(session) {
  return Boolean(
    session?.hasServerMessages ||
    session?.messages?.some((m) =>
      extractServerId(m) !== null ||
      (Number.isSafeInteger(m?.serverUserMessageId) && /** @type {number} */ (m.serverUserMessageId) > 0)
    )
  );
}

/** @param {Record<string, any> | null | undefined} msg */
function isImportableHistoryMessage(msg) {
  return Boolean(
    msg &&
    !isLocalStarterGreeting(msg) &&
    !(msg.role === 'user' && msg.failed && extractServerId(msg) === null)
  );
}

// 可注入存储、流和渲染器，测试无需启动鉴权或麦克风。
/** @param {Record<string, any>} [options] */
export function initApp({ dom: injectedDom, initialize = true, ...callbacks } = {}) {
  const {
    state, getActive, getSession, addMessage, uid,
    saveState, persistSession, isSessionDeleting, audioStore, putCachedAudioBlob,
    fetchAndCacheAudio, streamAudioController, getCurrentVoice, stopCurrentVoice,
    clearMicTimers, disarmMicAutoSend, takePendingVoice, deferMicSend, renderSessionList,
    showToast, autoTitle, fetchSessionHistoryPage, earliestServerMessageId,
    getCurrentActiveProvider, getVoiceProfiles, haveProvidersLoaded, hasProviderReadError,
    ensureProvidersLoaded, noteActiveProviderReplied,
    openGlobalSettings, openSessionSettings,
    showTitle: showTitleScreen,
  } = { ...appDependencies, ...callbacks };
  if (initialize) {
    initSettingsUi();
    initAuthInterceptor();
  }
  const $ = (id) => document.getElementById(id);
  const dom = injectedDom || {
    sidebar: $('sidebar'),
    sidebarClose: $('sidebarClose'),
    newChatBtn: $('newChatBtn'),
    sessionList: $('sessionList'),
    sessionCount: $('sessionCount'),
    globalSettingsBtn: $('globalSettingsBtn'),
    globalModal: $('globalModal'),
    sessionModal: $('sessionModal'),
    sTitle: $('sTitle'),
    sSystem: $('sSystem'),
    sVoice: $('sVoice'),
    sVoiceActive: $('sVoiceActive'),
    sVoiceRescan: $('sVoiceRescan'),
    sVoiceImport: $('sVoiceImport'),
    sVoiceImportFolder: $('sVoiceImportFolder'),
    sVoiceImportZipInput: $('sVoiceImportZipInput'),
    sVoiceImportDirInput: $('sVoiceImportDirInput'),
    sVoiceRedeem: $('sVoiceRedeem'),
    sVoiceRedeemPanel: $('sVoiceRedeemPanel'),
    sVoiceRedeemCode: $('sVoiceRedeemCode'),
    sVoiceRedeemQuery: $('sVoiceRedeemQuery'),
    sVoiceRedeemList: $('sVoiceRedeemList'),
    sVoiceRedeemStatus: $('sVoiceRedeemStatus'),
    sVoiceDropOverlay: $('sVoiceDropOverlay'),
    sVoiceDelete: $('sVoiceDelete'),
    sCustomVoiceBox: $('sCustomVoiceBox'),
    sCvName: $('sCvName'),
    sCvGpt: $('sCvGpt'),
    sCvSovits: $('sCvSovits'),
    sCvRef: $('sCvRef'),
    sCvPromptText: $('sCvPromptText'),
    sCvLang: $('sCvLang'),
    sCvCreate: $('sCvCreate'),
    sTemp: $('sTemp'),
    sTempVal: $('sTempVal'),
    sTopP: $('sTopP'),
    sTopPVal: $('sTopPVal'),
    sFreq: $('sFreq'),
    sFreqVal: $('sFreqVal'),
    sPres: $('sPres'),
    sPresVal: $('sPresVal'),
    sMaxTokens: $('sMaxTokens'),
    sCtx: $('sCtx'),
    sCtxVal: $('sCtxVal'),
    sAiAdaptiveVoice: $('sAiAdaptiveVoice'),
    sAiAdaptiveVoiceHint: $('sAiAdaptiveVoiceHint'),
    sTtsSpeed: $('sTtsSpeed'),
    sTtsSpeedVal: $('sTtsSpeedVal'),
    sTtsTopK: $('sTtsTopK'),
    sTtsTopKVal: $('sTtsTopKVal'),
    sTtsTopP: $('sTtsTopP'),
    sTtsTopPVal: $('sTtsTopPVal'),
    sTtsTemp: $('sTtsTemp'),
    sTtsTempVal: $('sTtsTempVal'),
    sSave: $('sSave'),
    sReset: $('sReset'),
    smTitle: $('smTitle'),
    gProvider: $('gProvider'),
    gProviderActive: $('gProviderActive'),
    gProviderActiveBadge: $('gProviderActiveBadge'),
    gAllowPrivateEndpoints: $('gAllowPrivateEndpoints'),
    gPrivateEndpointsStatus: $('gPrivateEndpointsStatus'),
    gProviderDesc: $('gProviderDesc'),
    gProviderKeyTag: $('gProviderKeyTag'),
    gKeyStatusText: $('gKeyStatusText'),
    gCustomNameField: $('gCustomNameField'),
    gCustomName: $('gCustomName'),
    gApiKey: $('gApiKey'),
    gBtnToggleKeyVisibility: $('gBtnToggleKeyVisibility'),
    gIconKeyEye: $('gIconKeyEye'),
    gBtnToggleKeyText: $('gBtnToggleKeyText'),
    gBtnClearKey: $('gBtnClearKey'),
    gApiKeyTip: $('gApiKeyTip'),
    gBaseUrl: $('gBaseUrl'),
    gBtnResetBaseUrl: $('gBtnResetBaseUrl'),
    gChatModelSelect: $('gChatModelSelect'),
    gChatModel: $('gChatModel'),
    gReasoningEffort: $('gReasoningEffort'),
    gProviderTestResult: $('gProviderTestResult'),
    gTestResultTitle: $('gTestResultTitle'),
    gTestResultLatency: $('gTestResultLatency'),
    gTestResultBody: $('gTestResultBody'),
    gProviderTest: $('gProviderTest'),
    gProviderActivate: $('gProviderActivate'),
    gPrecision: $('gPrecision'),
    gAudioRetention: $('gAudioRetention'),
    gTgSave: $('gTgSave'),
    gTabs: $('gTabs'),
    gDashSovitsBadge: $('gDashSovitsBadge'),
    gDashSovitsStatus: $('gDashSovitsStatus'),
    gDashSovitsUrl: $('gDashSovitsUrl'),
    gBtnRestartSovits: $('gBtnRestartSovits'),
    gBtnTogglePrecision: $('gBtnTogglePrecision'),
    gBtnTogglePrecisionText: $('gBtnTogglePrecisionText'),
    gDashPrecisionBadge: $('gDashPrecisionBadge'),
    gDashPrecisionVal: $('gDashPrecisionVal'),
    gDashDeviceVal: $('gDashDeviceVal'),
    gDashHardwareVal: $('gDashHardwareVal'),
    gDashUptimeVal: $('gDashUptimeVal'),
    gDashPerfSummary: $('g-dash-perf-summary'),
    gDashCacheVal: $('gDashCacheVal'),
    gBtnClearCache: $('gBtnClearCache'),
    gBtnRefreshStatus: $('gBtnRefreshStatus'),
    gParamSovitsUrl: $('gParamSovitsUrl'),
    gSovitsDirectory: $('gSovitsDirectory'),
    gSovitsDirectoryStatus: $('gSovitsDirectoryStatus'),
    gBrowseSovitsDirectory: $('gBrowseSovitsDirectory'),
    gSaveSovitsDirectory: $('gSaveSovitsDirectory'),
    gResetBtn: $('gResetBtn'),
    gMemoryTitle: $('gMemoryTitle'),
    gMemoryNote: $('gMemoryNote'),
    gMemoryError: $('gMemoryError'),
    gMemoryList: $('gMemoryList'),
    gBehaviorDetails: $('gBehaviorDetails'),
    gBehaviorBody: $('gBehaviorBody'),
    // 系统版本与更新
    gDashVersionBadge: $('gDashVersionBadge'),
    gDashVersionCommit: $('gDashVersionCommit'),
    gDashVersionBranch: $('gDashVersionBranch'),
    gBtnGoUpdateTab: $('gBtnGoUpdateTab'),
    gCurrentCommit: $('gCurrentCommit'),
    gCurrentBranch: $('gCurrentBranch'),
    gRemoteStatusTag: $('gRemoteStatusTag'),
    gBtnCheckUpdate: $('gBtnCheckUpdate'),
    gBtnCheckUpdateText: $('gBtnCheckUpdateText'),
    gReleaseDownloadLink: $('gReleaseDownloadLink'),
    gUpdateNoticeBox: $('gUpdateNoticeBox'),
    gUpdateNoticeIcon: $('gUpdateNoticeIcon'),
    gUpdateNoticeTitle: $('gUpdateNoticeTitle'),
    gUpdateNoticeDesc: $('gUpdateNoticeDesc'),
  };

  let _syncSessionsGen = 0;
  // Set while the last /api/chat/sessions read failed; the home refresh reads it again.
  let sessionListReadFailed = false;
  /** @type {{ gen: number, promise: Promise<boolean> } | null} */
  let sessionSyncInFlight = null;
  // Set while the page re-reads the server after the player comes back to it.
  /** @type {Promise<unknown> | null} */
  let returnRefresh = null;
  // Set when the player came back while a reply or an editor was open, so the re-read was put off.
  let missedReturnRefresh = false;
  /** @type {() => Promise<unknown> | null} */
  let refreshBeforeSessionSave = () => returnRefresh;
  const sessionsBehindServer = new Set();
  /** @type {ReturnType<typeof mountAdv> | null} */
  let advApp = null;
  /** @type {ReturnType<typeof startOfflineDemo> | null} */
  let activeDemo = null;
  /** @type {AbortController | null} */
  let statusProbeAbort = null;
  let syncingAdv = false;
  // Home opens after the startup sync; a voice result that arrives earlier belongs to it too.
  let homeStarting = true;
  let startupSessionSwitched = false;
  let privacyConfigSynced = false;
  /** @type {Promise<void> | null} */
  let privacyConfigInFlight = null;
  function syncPrivacyConfig() {
    if (privacyConfigSynced) return Promise.resolve();
    if (!privacyConfigInFlight) {
      privacyConfigInFlight = requestJson('/api/config').then(cfg => {
        if (cfg && typeof cfg === 'object') {
          setPrivacyMode(cfg.privacy_mode);
          privacyConfigSynced = true;
        }
      }).catch(() => {}).finally(() => { privacyConfigInFlight = null; });
    }
    return privacyConfigInFlight;
  }
  const portraits = createPortraitCache(id => requestJson(`/api/characters/${encodeURIComponent(id)}/portrait`));
  const conversation = createConversation({
    state, getActive, getSession, addMessage, uid, saveState, persistSession,
    isSessionDeleting, audioStore, putCachedAudioBlob, fetchAndCacheAudio,
    audioPlayer: streamAudioController, getCurrentVoice, stopCurrentVoice,
    clearMicTimers, takePendingVoice, deferMicSend, beforeSend: () => {
      ++_syncSessionsGen;
      if (initialize && !privacyConfigSynced) void syncPrivacyConfig();
    },
    onBlocked: (message) => showToast(message, 'info'),
    fetchHistory: (sessionId, opts) => fetchSessionHistoryPage(sessionId, opts),
    fetch: callbacks.fetch || (/** @type {typeof fetch} */ ((...args) => globalThis.fetch(...args))),
  });
  /** @type {ReturnType<typeof createBehaviorSettings> | null} */
  let behaviorSettings = null;
  // Leaving or reloading the page cuts the reply's connection. Stop the turn first, so the
  // question is kept as stopped instead of blaming a lost connection to the local service.
  window.addEventListener?.('pagehide', () => { activeDemo?.stop?.(); conversation.stop(); behaviorSettings?.dispose(); });

  const closeDrawer = () => advApp?.closeDrawer();
  const regenerateLineAudio = createLineAudioRecovery({
    getSession: getActive, getVoiceProfiles, saveState, isSessionDeleting,
    fetchHistory: (sessionId, opts) => fetchSessionHistoryPage(sessionId, opts),
  });

  /* ---------- 渲染与状态栏 ---------- */
  function updateBadge() {
    syncAdv();
  }

  function syncAdv() {
    const root = dom.advRoot || (!injectedDom && $('advRoot'));
    if (!root || syncingAdv) return;
    syncingAdv = true;
    try {
      root.hidden = false;
      if (advApp) { advApp.update(); return; }
      advApp = mountAdv({ ...dom, root }, {
        controller: conversation, audio: streamAudioController, getSession: getActive,
        voiceEnabled: () => state.global.voiceMode,
        getCharacter: () => {
          // An unbound imported session has no character of its own. On home,
          // do not present the engine's globally loaded voice as that session.
          const homeOpen = advApp?.stage.stage.classList.contains('is-home');
          const id = getActive()?.settings?.voiceProfileId || (homeOpen ? null : getActiveProfileId());
          const profile = getVoiceProfiles().find(p => p.id === id);
          return { id, name: profile?.name || '角色', work: profile?.work ?? null };
        },
        getModelStatus: () => {
          const model = getModelStatus({ getCurrentActiveProvider, getActive, getVoiceProfiles, haveProvidersLoaded,
            hasProviderReadError, getActiveProviderCheck });
          return { ...model, state: conversation.busy ? 'busy' : model.state };
        },
        loadPortrait: (id, options) => portraits.get(id, options),
        loadAffection: async (id, options) => {
          const data = await requestJson('/api/characters', { signal: options?.signal }, { timeoutMs: 10000 });
          const entry = (data?.characters || []).find(c => Number(c?.id) === Number(id));
          return entry?.affection?.affection_level ?? null;
        },
        saveSettings: (patch, { confirm = false } = {}) => {
          const session = getActive();
          if (!session) throw new Error('当前没有可保存的会话。');
          const apply = () => {
            if (!state.sessions.includes(session)) {
              throw new Error('当前会话已不存在，设置未保存。');
            }
            ++_syncSessionsGen;
            session.settings = pickSettings({ ...session.settings, ...patch }, DEFAULT_SESSION_SETTINGS);
            session.updatedAt = Math.max(Date.now(), (session.updatedAt || 0) + 1);
            const version = (session.unconfirmedSettingsVersion || 0) + 1;
            session.unconfirmedSettingsVersion = version;
            saveState();
            if (storageChangedByAnotherPage()) {
              if (confirm) return Promise.reject(new Error(getStorageStatus().message));
              return;
            }
            const confirmation = persistSession(session).then((res) => {
              if (session.unconfirmedSettingsVersion === version) {
                delete session.unconfirmedSettingsVersion;
                saveState();
              }
              return res;
            });
            if (confirm) return confirmation;
            confirmation.catch(error => showToast(`当前页面已应用显示设置，但本机服务尚未确认保存：${error.message}`, 'error'));
          };
          // A save now would cancel the return refresh and post this page's old copy of the session.
          const pendingRefresh = refreshBeforeSessionSave();
          if (pendingRefresh) {
            const later = pendingRefresh.then(() => {
              const result = apply();
              updateControls();
              return result;
            });
            if (confirm) return later;
            later.catch(error => showToast(error?.message || String(error), 'error'));
            return;
          }
          return apply();
        },
        onSettingsSaveError: (error, origin) => showToast(`会话「${origin?.title || '原会话'}」的聊天体验尚未确认保存：${error?.message || error}。请重新打开聊天体验并保存。`, 'error'),
        toggleVoice: () => toggleVoiceMode(),
        stopOtherVoice: stopCurrentVoice,
        onMic: () => toggleMic(),
        disarmMicAutoSend,
        cancelMic,
        onSettings: openSessionSettings,
        ...(document.getElementById('gp-experience') ? {
          readingSettingsContainer: document.getElementById('gp-experience'),
          onOpenReadingSettings: () => openGlobalSettings('experience'),
          onReadingSettingsClose: () => settingsCenter?.experienceClosed(),
        } : {}),
        onModelSettings: () => openGlobalSettings('models'),
        onOpenSettings: () => openGlobalSettings(),
        onHome: () => returnHome(),
        onNewSession: newChat,
        loadOlderHistory: session => loadOlderSessionHistory(session),
        playUserVoice,
        regenerateLineAudio,
        getRecoveryVoice: () => getVoiceProfiles().find(profile => profile.id === getActive()?.settings?.voiceProfileId) || null,
        subscribeOverlay: onModalChange,
        closeOverlay: () => /** @type {HTMLElement | null} */ (document.querySelector('.overlay.active [data-close]'))?.click(),
      });
      if (hasOpenModal()) root.inert = true;
    } finally { syncingAdv = false; }
  }

  function renderSidebar() {
    if (dom.sessionList) {
      renderSessionList(dom.sessionList, {
        sessions: sessionsByRecent(state.sessions),
        activeId: state.activeId,
        onSelect: switchSession,
        onDelete: handleDelete,
      });
    }
    if (dom.sessionCount) {
      dom.sessionCount.textContent = state.sessions.length;
    }
  }

  function renderHeader() {
    updateBadge();
    onModelStatus?.({});
    behaviorSettings?.refreshIfOpen();
  }

  function fullRender() {
    renderSidebar();
    renderHeader();
  }

  function updateControls() { advApp?.update(); }

  /* ---------- 流式回复与打断 ---------- */
  function stopStream() {
    conversation.stop();
  }

  function interruptAll() {
    stopStream();
    stopCurrentVoice();
  }

  function sendMessage(rawText, voiceMeta) {
    return conversation.send(typeof rawText === 'string' ? rawText : advApp?.textbox.draft || '', voiceMeta);
  }

  conversation.on('turnstart', () => {
    renderSidebar();
    renderHeader();
    if (!getActive()?.settings?.voiceProfileId) {
      ensureSessionVoice(getActive(), { silent: true });
    }
  });
  for (const kind of ['done', 'error', 'cancelled']) conversation.on(kind, event => {
    const { error, kind: code, failedInline, originId, meta = {}, withdrawnText } = event;
    // The model answered: a failed connectivity test no longer describes it.
    if (kind === 'done') noteActiveProviderReplied?.();
    // The chat was deleted elsewhere: give back what the player typed unless they already typed more.
    if (withdrawnText && advApp && !advApp.textbox.draft) advApp.textbox.setDraft(withdrawnText);
    if (error && !(failedInline && originId === state.activeId)) {
      const toastAction = needsModelSettings(error, code)
        ? { actionLabel: '配置对话模型', onAction: () => openGlobalSettings('models') }
        : needsSessionSettings(code)
          ? { actionLabel: '去调整参数', onAction: () => openSessionSettings() }
          : null;
      showToast(error, 'error', toastAction);
    } else if (meta.audioError && !meta.cancelled && state.global.voiceMode) {
      const guidance = voiceErrorGuidance(meta.audioError);
      const openPage = {
        inference: () => openGlobalSettings('inference'),
        session: () => openSessionSettings(),
        dashboard: () => openGlobalSettings('dashboard'),
      };
      showToast(meta.audioError, 'info', { actionLabel: guidance.actionLabel, onAction: openPage[guidance.page] });
    }
    renderSidebar(); renderHeader();
  });

  /* ---------- 会话操作 ---------- */
  async function loadSessionHistory(session) {
    if (!session) return;
    const isBehind = sessionsBehindServer.has(session.id);
    if (!isBehind && session.messages && session.messages.length > 0) return;
    const initialCount = session.messages ? session.messages.length : 0;
    // A retry already in flight cleared `failed` without adding a message. Another
    // load, including the home preview after startup, must not replace it.
    if (conversation.busy && getActive() === session) return;
    // beforeSend bumps this when a message is sent or retried during the request.
    const historyGen = _syncSessionsGen;
    try {
      const data = await fetchSessionHistoryPage(session.id, { limit: 100 });
      // A send during this load, or a session that was deleted, wins over this page.
      // If the chat is still in the list, keep it behind so the next open refetches.
      const loadedSession = getSession(session.id);
      if (historyGen !== _syncSessionsGen || loadedSession !== session || (session.messages ? session.messages.length : 0) !== initialCount) {
        if (loadedSession === session) sessionsBehindServer.add(session.id);
        return;
      }
      if (Array.isArray(data.messages) && data.messages.length > 0) {
        const incoming = data.messages.map(mapBackendMessage);
        const serverTail = incoming[incoming.length - 1];
        /** @type {Map<any, any>} server message -> the local message it matched */
        const pairedServer = new Map();
        if (session.messages && session.messages.length > 0) {
          const usedIndices = new Set();
          const pairedLocal = new Set();
          /** @type {Map<any, number>} local message -> matched server message id */
          const pairedLocalId = new Map();

          // 1. 本地消息有已知服务端 ID（serverMessageId 或 m_<数字> 形式的 id）时，只和同 ID 的服务端消息配对。
          const incomingById = new Map();
          for (let j = 0; j < incoming.length; j++) {
            const sid = extractServerId(incoming[j]);
            if (sid !== null) {
              incomingById.set(sid, j);
            }
          }

          for (let i = 0; i < session.messages.length; i++) {
            const localMsg = session.messages[i];
            const sid = extractServerId(localMsg);
            if (sid !== null && incomingById.has(sid)) {
              const j = incomingById.get(sid);
              if (!usedIndices.has(j)) {
                const serverMsg = incoming[j];
                if (serverMsg.role === localMsg.role) {
                  usedIndices.add(j);
                  pairedLocal.add(localMsg);
                  pairedLocalId.set(localMsg, sid);
                  pairedServer.set(serverMsg, localMsg);
                  if (localMsg.voiceKey) {
                    serverMsg.voiceKey = localMsg.voiceKey;
                    if (localMsg.dur !== undefined) {
                      serverMsg.dur = localMsg.dur;
                    }
                    if (audioStore && audioStore.has(localMsg.id)) {
                      audioStore.set(serverMsg.id, audioStore.get(localMsg.id));
                    }
                  }
                }
              }
            }
          }

          // 2. 没有已知 ID 的本地用户消息才按正文配对，而且只配给没被 ID 占用的服务端用户消息，保持从后往前的顺序。
          /** @param {number} fromIndex */
          const minLaterServerId = (fromIndex) => {
            let ceiling = Infinity;
            for (let k = fromIndex + 1; k < session.messages.length; k++) {
              const sid = extractServerId(session.messages[k]) ?? pairedLocalId.get(session.messages[k]) ?? null;
              if (sid !== null && sid < ceiling) ceiling = sid;
            }
            return ceiling;
          };

          for (let i = session.messages.length - 1; i >= 0; i--) {
            const localMsg = session.messages[i];
            if (localMsg && localMsg.role === 'user' && extractServerId(localMsg) === null) {
              // 本地提问只能配给它前面已知消息之后、后面已知/已配对消息之前的服务端提问。
              const floorId = Math.max(
                0,
                ...session.messages
                  .slice(0, i)
                  .flatMap((m) => [extractServerId(m), m.serverUserMessageId])
                  .filter(Number.isSafeInteger)
              );
              const ceilingId = minLaterServerId(i);
              for (let j = incoming.length - 1; j >= 0; j--) {
                if (usedIndices.has(j)) continue;
                const serverMsg = incoming[j];
                const serverSid = extractServerId(serverMsg);
                if (localMsg.failed && !(serverSid !== null && serverSid > floorId)) continue;
                if (serverSid !== null && (serverSid <= floorId || serverSid >= ceilingId)) continue;
                if (serverMsg.role === 'user' && serverMsg.content === localMsg.content) {
                  usedIndices.add(j);
                  pairedLocal.add(localMsg);
                  if (serverSid !== null) pairedLocalId.set(localMsg, serverSid);
                  pairedServer.set(serverMsg, localMsg);
                  if (localMsg.voiceKey) {
                    serverMsg.voiceKey = localMsg.voiceKey;
                    if (localMsg.dur !== undefined) {
                      serverMsg.dur = localMsg.dur;
                    }
                    if (audioStore && audioStore.has(localMsg.id)) {
                      audioStore.set(serverMsg.id, audioStore.get(localMsg.id));
                    }
                  }
                  break;
                }
              }
            }
          }

          // 服务端已删掉的较早失败提问按原顺序留下，插在本地下一条已配对消息（或更晚窗口）之前；末尾那条由下一步处理。
          for (let i = 0; i < session.messages.length - 1; i++) {
            const localMsg = session.messages[i];
            if (localMsg.role !== 'user' || !localMsg.failed || extractServerId(localMsg) !== null || pairedLocal.has(localMsg)) continue;
            const nextPaired = session.messages.slice(i + 1).find((m) => pairedLocal.has(m));
            let at = nextPaired ? incoming.findIndex((m) => pairedServer.get(m) === nextPaired) : -1;
            if (at === -1) {
              const ceilingId = minLaterServerId(i);
              if (ceilingId < Infinity) {
                at = incoming.findIndex((m) => {
                  const sid = extractServerId(m);
                  return sid !== null && sid >= ceilingId;
                });
              }
            }
            incoming.splice(at === -1 ? incoming.length : at, 0, localMsg);
          }

          // 3. 本地最后一条是带 failed 或尚无服务端 ID 的用户消息，且没有配上任何服务端消息时，补标 failed 并接到新列表末尾。
          const lastLocalMsg = session.messages[session.messages.length - 1];
          if (
            lastLocalMsg &&
            lastLocalMsg.role === 'user' &&
            !pairedLocal.has(lastLocalMsg) &&
            (lastLocalMsg.failed || extractServerId(lastLocalMsg) === null)
          ) {
            if (!lastLocalMsg.failed) {
              lastLocalMsg.failed = { error: '对话已中断，未收到回复', code: 'cancelled' };
            }
            incoming.push(lastLocalMsg);
          }
          for (const localMsg of session.messages) {
            if (!isUnpersistedLocalReply(localMsg)) continue;
            const userIdx = incoming.findIndex(
              (m) => m.role === 'user' && extractServerId(m) === localMsg.serverUserMessageId
            );
            if (userIdx !== -1 && incoming[userIdx + 1]?.role !== 'assistant') {
              incoming.splice(userIdx + 1, 0, localMsg);
            }
          }
        }
        // 服务端历史停在无回复提问且后面没有更新的本地提问时，去掉服务端身份并保留「重新发送」。
        if (incoming[incoming.length - 1] === serverTail && serverTail.role === 'user') {
          const matchedLocal = pairedServer.get(serverTail);
          const oldId = serverTail.id;
          const serverQuestionId = extractServerId(serverTail);
          delete serverTail.serverMessageId;
          if (serverQuestionId) serverTail.serverQuestionId = serverQuestionId;
          serverTail.id = matchedLocal && extractServerId(matchedLocal) === null ? matchedLocal.id : uid('m');
          if (audioStore && serverTail.id !== oldId && audioStore.has(oldId) && !audioStore.has(serverTail.id)) {
            audioStore.set(serverTail.id, audioStore.get(oldId));
          }
          serverTail.failed = matchedLocal?.failed || { error: '对话已中断，未收到回复', code: 'cancelled' };
        }
        // A long chat is held only as a window, so every refresh re-reads its newest page. When that
        // page still overlaps what is here, keep the older pages the player already scrolled back to.
        const freshOldestId = Number.isInteger(data.oldest_id) ? data.oldest_id : earliestServerMessageId(incoming);
        const keptOlder = data.has_more && freshOldestId !== null
          && Number.isInteger(session.oldestMessageId) && session.oldestMessageId < freshOldestId
          && session.messages.some((m) => extractServerId(m) === freshOldestId)
          ? session.messages.filter((m) => {
            const sid = extractServerId(m);
            return sid !== null && sid < freshOldestId;
          })
          : [];
        session.messages = keptOlder.length ? [...keptOlder, ...incoming] : incoming;
        session.hasServerMessages = Boolean(data.has_more) || incoming.some((m) => m.role === 'user');
        session.hasMoreHistory = keptOlder.length ? session.hasMoreHistory : Boolean(data.has_more);
        session.oldestMessageId = keptOlder.length
          ? session.oldestMessageId
          : Number.isInteger(data.oldest_id) ? data.oldest_id : earliestServerMessageId(session.messages);
        autoTitle(session);
        sessionsBehindServer.delete(session.id);
        saveState();
      } else {
        if (Array.isArray(data.messages)) {
          const retained = retainLocalOnlyMessages(session.messages);
          const changed = initialCount !== retained.length || Boolean(session.lastLine);
          session.messages = retained;
          session.lastLine = '';
          session.hasServerMessages = false;
          if (changed) saveState();
        }
        session.hasMoreHistory = false;
        session.oldestMessageId = null;
        sessionsBehindServer.delete(session.id);
      }
    } catch (e) {
      console.debug('Failed to load session history:', e);
      // Switching away or deleting the chat stays quiet. A send that bumped the
      // generation still has to leave this chat behind, or the next click will not retry.
      const loadedSession = getSession(session.id);
      if (historyGen !== _syncSessionsGen || loadedSession !== session || getActive() !== session) {
        if (historyGen !== _syncSessionsGen && loadedSession === session) sessionsBehindServer.add(session.id);
        return;
      }
      showToast(`历史记录暂时无法读取：${e.message} 恢复连接后点击当前对话可重试。`, 'error');
    }
  }

  async function loadOlderSessionHistory(session) {
    if (!session || session.loadingOlder) return;
    if (conversation.busy) {
      showToast('回复完成后即可查看更早的聊天记录。', 'info');
      return;
    }
    const beforeId = Number.isInteger(session.oldestMessageId)
      ? session.oldestMessageId
      : earliestServerMessageId(session.messages);
    if (!beforeId || beforeId <= 1) {
      session.hasMoreHistory = false;
      if (getActive() === session) fullRender();
      return;
    }
    session.loadingOlder = true;
    updateControls();
    if (getActive() === session) fullRender();
    try {
      const data = await fetchSessionHistoryPage(session.id, { limit: 100, beforeId });
      if (getSession(session.id) !== session) return;
      const incoming = Array.isArray(data.messages) ? data.messages.map(mapBackendMessage) : [];
      const existingIds = new Set((session.messages || []).map((m) => m.id));
      const uniqueOlder = incoming.filter((m) => !existingIds.has(m.id));
      if (uniqueOlder.length > 0) {
        session.messages = [...uniqueOlder, ...(session.messages || [])];
      }
      session.hasMoreHistory = Boolean(data.has_more);
      session.oldestMessageId = Number.isInteger(data.oldest_id)
        ? data.oldest_id
        : earliestServerMessageId(session.messages);
      autoTitle(session);
      saveState();
    } catch (e) {
      if (getSession(session.id) !== session || getActive() !== session) return;
      showToast('加载更早消息失败：请恢复连接后点「加载更早的记录」重试。', 'error');
    } finally {
      session.loadingOlder = false;
      updateControls();
      if (getActive() === session) {
        fullRender();
      }
    }
  }

  function ensureHomeEntryVoice(session) {
    const want = session?.settings?.voiceProfileId;
    // The saved active ID does not prove that weights finished loading (or
    // survived an engine restart). The switch endpoint checks actual readiness.
    if (want) ensureSessionVoice(session, { silent: getActiveProfileId() === want });
  }

  async function switchSession(id, { focusInput = true, enterFromHome = false, homePreview = false } = {}) {
    if (!getSession(id)) return false;
    if (!homePreview) startupSessionSwitched = true;
    closeDrawer();
    if (id === state.activeId) {
      const current = getActive();
      if (current && (!current.messages?.length || sessionsBehindServer.has(current.id))) {
        await loadSessionHistory(current);
      }
      if (getActive() === current) {
        fullRender();
        if (enterFromHome) ensureHomeEntryVoice(current);
      }
      if (focusInput) advApp?.textbox.inputElement?.focus();
      return;
    }
    interruptAll();
    state.activeId = id;
    revokeAllCachedAudioUrls();
    const s = getActive();
    saveState();
    fullRender();
    if (enterFromHome) ensureHomeEntryVoice(s);
    else ensureSessionVoice(s);
    if (s && (!s.messages || s.messages.length === 0 || sessionsBehindServer.has(s.id))) {
      await loadSessionHistory(s);
      if (getActive() !== s) return;
      fullRender();
    }
    if (focusInput) advApp?.textbox.inputElement?.focus();
  }

  async function handleDelete(id) {
    if (isSessionDeleting(id) || isSessionImporting(id)) {
      if (isSessionImporting(id)) showToast('该对话正在导入中，请稍后重试。', 'info');
      return;
    }
    ++_syncSessionsGen;
    // Deleting another session leaves the open one's reply and voice alone.
    if (id === state.activeId || conversation.originId === id) {
      interruptAll();
    }
    try {
      const removal = deletePersistedSession(id);
      updateControls();
      await removal;
    } catch (error) {
      showToast(`尚未确认删除，对话保留在列表中。${error.message} 可以稍后重试。`, 'error');
      updateControls();
      return;
    }
    if (isSessionImporting(id)) return;
    sessionsBehindServer.delete(id);
    const sess = getSession(id);
    if (sess) {
      for (const m of sess.messages) {
        if (audioStore.has(m.id)) {
          audioStore.delete(m.id);
        }
      }
    }
    const switched = id === state.activeId && state.sessions.some((item) => item.id !== id);
    const wasLast = !state.sessions.some((item) => item.id !== id);
    deleteSession(id);
    const starter = wasLast ? getActive() : null;
    if (starter && sess?.settings) {
      // The starter chat that replaces the last one keeps 聊天体验, as 新对话 does.
      for (const field of CONFIG_PANEL_FIELDS) {
        if (field !== 'advOutfit' && sess.settings[field] !== undefined) starter.settings[field] = sess.settings[field];
      }
      saveState();
    }
    fullRender();
    const active = getActive();
    ensureSessionVoice(active);
    showToast(switched ? `对话已删除，现在是「${/** @type {NonNullable<typeof active>} */ (active).title}」。` : '对话已删除');
    if (switched && active && (!active.messages || active.messages.length === 0 || sessionsBehindServer.has(active.id))) {
      await loadSessionHistory(active);
      if (getActive() === active) fullRender();
    }
  }

  function newChat(selection, { enterFromHome = false } = {}) {
    if (!selection || !Object.hasOwn(selection, 'voiceProfileId')) selection = null;
    ++_syncSessionsGen;
    startupSessionSwitched = true;
    interruptAll();
    closeDrawer();
    revokeAllCachedAudioUrls();
    const prevSession = getActive();
    const s = createSession();
    const activeProfileId = getActiveProfileId();
    const voiceProfiles = getVoiceProfiles();

    if (prevSession && prevSession.settings) {
      for (const field of CONFIG_PANEL_FIELDS) {
        if (field === 'advOutfit') continue;
        if (Object.hasOwn(prevSession.settings, field) && prevSession.settings[field] !== undefined) {
          s.settings[field] = prevSession.settings[field];
        }
      }
    }
    if (prevSession && prevSession.settings && prevSession.settings.voiceProfileId) {
      // 只继承角色绑定与语速；人设提示词属于角色包，由后端按绑定角色解析，
      // 不再复制会话副本（复制正是同一角色在不同会话设定不一致的来源）
      s.settings.voiceProfileId = prevSession.settings.voiceProfileId;
      s.settings.ttsSpeed = prevSession.settings.ttsSpeed;
    }
    if (selection && Object.hasOwn(selection, 'voiceProfileId')) {
      // A character deleted after the home draft picked it must not be bound to the new chat.
      s.settings.voiceProfileId = voiceProfiles.some((p) => p.id === selection.voiceProfileId) ? selection.voiceProfileId : null;
      s.settings.advBackground = selection.advBackground;
      s.settings.advBgTime = selection.advBgTime;
      s.settings.ttsSpeed = DEFAULT_SESSION_SETTINGS.ttsSpeed;
    }
    if (selection || !s.settings.voiceProfileId) {
      const active = voiceProfiles.find((p) => p.id === (selection ? selection.voiceProfileId : activeProfileId));
      if (active) {
        s.settings.voiceProfileId = active.id;
        const manifestSpeed = Number(active.default_tts_speed);
        s.settings.ttsSpeed = Number.isFinite(manifestSpeed) && manifestSpeed > 0
          ? manifestSpeed
          : DEFAULT_SESSION_SETTINGS.ttsSpeed;
      }
    }
    if (
      prevSession?.settings?.advOutfit &&
      s.settings.voiceProfileId != null &&
      prevSession.settings.voiceProfileId === s.settings.voiceProfileId
    ) {
      s.settings.advOutfit = prevSession.settings.advOutfit;
    }
    s.unconfirmedSettingsVersion = 1;
    saveState();
    fullRender();
    if (enterFromHome) ensureHomeEntryVoice(s);
    else ensureSessionVoice(s);
    advApp?.textbox.inputElement?.focus();
    if (!storageChangedByAnotherPage()) persistSession(s).then(() => {
      if (s.unconfirmedSettingsVersion === 1) { delete s.unconfirmedSettingsVersion; saveState(); }
    }).catch(() => {});
    return s;
  }

  /** @type {((next: any) => void) | null} */
  let onModelStatus = null;
  const sampleModel = () => ({
    model: getModelStatus({ getCurrentActiveProvider, getActive,
      getVoiceProfiles, haveProvidersLoaded, hasProviderReadError, getActiveProviderCheck }),
    modelLoaded: haveProvidersLoaded(), hasModel: Boolean(getCurrentActiveProvider()),
  });
  /** @param {{ trigger?: HTMLElement | null, onExit?: ((opts?: { restoreFocus?: boolean }) => void) | null }} [options] */
  function startDemo({ trigger = null, onExit: onTitleExit = null } = {}) {
    if (activeDemo) return activeDemo;
    const advRoot = dom.advRoot || (!injectedDom && $('advRoot'));
    let demoRoot = dom.demoRoot || (!injectedDom && $('demoRoot'));
    if (!demoRoot && document?.body) {
      demoRoot = document.createElement('div');
      demoRoot.id = 'demoRoot';
      demoRoot.hidden = true;
      document.body.appendChild(demoRoot);
    }
    const finishDemo = ({ importCharacter = false } = {}) => {
      activeDemo = null;
      if (advRoot) advRoot.inert = hasOpenModal();
      onTitleExit?.({ restoreFocus: !importCharacter });
      if (importCharacter) openSessionSettings();
    };
    const handle = startOfflineDemo({
      root: demoRoot,
      audio: streamAudioController,
      documentObj: document,
      fetchImpl: callbacks.fetch || (/** @type {typeof fetch} */ ((...args) => globalThis.fetch(...args))),
      triggerElement: trigger,
      onBeforeStart: () => {
        statusProbeAbort?.abort();
        statusProbeAbort = null;
        stopCurrentVoice();
        if (advRoot) advRoot.inert = true;
      },
      onImportCharacter: () => finishDemo({ importCharacter: true }),
      onExit: () => finishDemo({ importCharacter: false }),
      onError: message => showToast(message, 'info'),
    });
    activeDemo = handle;
    return handle;
  }
  const actions = createTitleActions({
    getSessions: () => state.sessions, getProfiles: getVoiceProfiles,
    getActiveId: () => state.activeId,
    isBehindServer: id => sessionsBehindServer.has(id),
    startNew: selection => newChat(selection, { enterFromHome: true }),
    loadSession: id => switchSession(id, { enterFromHome: true }),
    previewSession: id => switchSession(id, { focusInput: false, homePreview: true }),
    openCharacters: openSessionSettings, openSettings: page => openGlobalSettings(page),
    startDemo,
    getBackgroundUrl: (id, time, work) => advApp?.backgroundUrl(id, time, work) || '',
    getBackgrounds: () => advApp?.listBackgrounds() || [],
    getAvatar: session => portraits.avatar(session),
    getStatus: async onModel => {
      if (activeDemo) return null;
      if (onModel) {
        onModelStatus = onModel;
        if (haveProvidersLoaded()) onModel(sampleModel());
      }
      if (!haveProvidersLoaded() || hasProviderReadError()) {
        Promise.resolve(ensureProvidersLoaded()).catch(() => {});
      }
      if (sessionListReadFailed) {
        const sync = sessionSyncInFlight && sessionSyncInFlight.gen === _syncSessionsGen
          ? sessionSyncInFlight.promise : syncSessionsFromBackend();
        sync.then(synced => { if (synced) onModel?.({}); }).catch(() => {});
      }
      statusProbeAbort?.abort();
      const probe = new AbortController();
      statusProbeAbort = probe;
      let engine, engineRead = true;
      try { engine = await requestJson('/api/system/engine-status', { signal: probe.signal }, { timeoutMs: 10000 }); }
      catch (error) {
        if (activeDemo || probe.signal.aborted) return null;
        engine = { state: 'unavailable', message: error.message }; engineRead = false;
      }
      if (activeDemo || probe.signal.aborted) return null;
      // A remote address or an unreadable status is fixed in 「语音服务」, not with the start button.
      if (engineRead && engine?.state !== 'ready' && engine?.directory_configured == null
        && isManagedEngineUrl(engine?.base_url)) {
        try {
          const dir = await requestJson('/api/system/sovits-directory', { signal: probe.signal }, { timeoutMs: 5000 });
          if (activeDemo || probe.signal.aborted) return null;
          engine = { ...engine, directory_configured: Boolean(dir?.valid) };
        } catch (_) {
          if (activeDemo || probe.signal.aborted) return null;
        }
      }
      if (statusProbeAbort === probe) statusProbeAbort = null;
      if (activeDemo || probe.signal.aborted) return null;
      syncAdv();
      // Read the model fields together. Providers may finish during the engine
      // request; do not pair that flag with a snapshot taken earlier.
      return { ...sampleModel(), engine };
    },
    voiceEnabled: () => state.global.voiceMode,
    setVoiceEnabled: enabled => {
      state.global.voiceMode = Boolean(enabled);
      saveState();
      if (!state.global.voiceMode) stopCurrentVoice();
      syncAdv();
    },
    playExcerpt: excerpt => {
      stopCurrentVoice();
      return streamAudioController.playLine(excerpt.line.index, excerpt.line.audio.chunks, { msgId: excerpt.messageId });
    },
    stopExcerpt: () => streamAudioController.stopLine({ fadeMs: 0 }),
    subscribeSettings: listener => onModalChange(open => listener(open)),
  });
  Object.assign(advActions, actions);
  function returnHome() {
    activeDemo?.stop?.();
    activeDemo = null;
    interruptAll();
    cancelSessionSettingsLoad();
    closeAllModals();
    advApp?.prepareHome();
    return showTitleScreen(actions);
  }
  const app = { sendMessage, loadOlderSessionHistory, fullRender, updateControls, conversation,
    switchSession, syncAdv, actions, returnHome, get adv() { return advApp; } };
  /** @type {ReturnType<typeof createSettingsCenter> | null} */
  let settingsCenter = null;
  if (!initialize) return app;

  dom.newChatBtn?.addEventListener('click', newChat);

  /* ---------- 初始化控制器 ---------- */
  initUpdateManager(dom);
  behaviorSettings = dom.gBehaviorDetails && dom.gBehaviorBody
    ? createBehaviorSettings({
      detailsEl: dom.gBehaviorDetails,
      bodyEl: dom.gBehaviorBody,
      getCharacterId: () => getActive()?.settings?.voiceProfileId ?? null,
      getCharacterName: () => {
        const id = getActive()?.settings?.voiceProfileId ?? null;
        return getVoiceProfiles().find((p) => Number(p.id) === Number(id))?.name || '';
      },
      requestJson,
      showToast,
    })
    : null;
  settingsCenter = createSettingsCenter({ dom, openCenter: openGlobalSettings,
    getExperience: () => advApp?.configPanel, getSession: getActive, loadSession: openSessionSettings,
    ensureSessionVoiceSelect, cancelSession: cancelSessionSettingsLoad });
  const settingsOpen = el => settingsCenter ? settingsCenter.open(el) : openModal(el);
  const settingsClose = el => settingsCenter ? settingsCenter.close(el) : closeModal(el);
  initVoiceSettings(dom, {
    openModal: settingsOpen,
    closeModal: settingsClose,
    renderSidebar,
    renderHeader,
    onOpenSessionSettings: openSessionSettings,
    onOpenVoiceSettings: () => openGlobalSettings('inference'),
    onOpenEngineStatus: () => openGlobalSettings('dashboard'),
    onCharactersChanged: ids => { portraits.forget(ids); advApp?.reloadCharacters(ids); behaviorSettings?.refresh(); },
    isHomeOpen: () => homeStarting || Boolean(advApp?.stage.stage.classList.contains('is-home')),
    isVoiceEnabled: () => state.global.voiceMode,
    invalidateSessionSync: () => { ++_syncSessionsGen; },
    waitForSessionRefresh: () => refreshBeforeSessionSave(),
  });
  initGlobalSettings(dom, {
    ...(settingsCenter ? { onSettingsTabChange: name => settingsCenter.select(name) } : {}),
    onBehaviorTabChange: name => behaviorSettings?.onTabChange(name),
    onSettingsClosed: () => behaviorSettings?.cancelLoad(),
    onOpenSessionSettings: openSessionSettings,
    onOpenReadingSettings: () => advApp?.action('reading_settings'),
    onSovitsDirectorySaved: invalidateEngineDirectoryScan,
    openModal: settingsOpen,
    closeModal: settingsClose,
    loadSystemVersionInfo,
    fetchVoiceProfiles,
    getVoiceProfiles,
    getActiveProfileId,
    getActiveSession: getActive,
    onEngineReady: retryFailedSessionVoice,
    updateBadge: () => {
      updateBadge();
      onModelStatus?.(sampleModel());
    },
    revokeAllCachedAudioUrls,
  });
  initAudioPlayerUi(dom, {
    getInput: () => advApp?.textbox.inputElement,
    getMicButton: () => advApp?.textbox.micButton,
    sendMessage,
    isBusy: () => conversation.busyReason,
    onOpenSessionSettings: openSessionSettings,
    onOpenEngineStatus: () => openGlobalSettings('dashboard'),
  });

  if (dom.globalSettingsBtn) {
    dom.globalSettingsBtn.addEventListener('click', () => openGlobalSettings());
  }
  document.querySelectorAll('[data-home]').forEach(button => button.addEventListener('click', returnHome));
  document.querySelectorAll('[data-settings-center]').forEach(button => button.addEventListener('click', () => {
    closeAllModals(); openGlobalSettings();
  }));
  /* ---------- 启动同步与渲染 ---------- */
  loadState();
  // Privacy mode: generated voice must not stay in the browser's disk cache either.
  void syncPrivacyConfig();
  initSessionBackup({
    isBusy: () => conversation.busy,
    onOpenBackupTab: () => openGlobalSettings('update'),
    onImport: () => {
      ++_syncSessionsGen;
      interruptAll();
      fullRender();
      ensureSessionVoice(getActive(), { silent: true });
    },
  });
  fullRender();
  updateControls();
  const initialActive = getActive();
  if (hasPersistedServerState(initialActive)) {
    // Wait for syncSessionsFromBackend to verify this database owns the session before switching
    // voice weights: on a new install folder, the saved voiceProfileId may name a different character.
    fetchVoiceProfiles({ silent: true }).then(() => renderHeader()).catch(() => {});
  } else {
    ensureSessionVoice(initialActive);
  }
  if (window.innerWidth > 820) /** @type {ReturnType<typeof mountAdv> | null} */ (advApp)?.textbox.inputElement?.focus();

  let recordingsPruned = false;
  // 同步后端 SQLite 会话列表及历史消息（generation counter 防止过期结果覆盖用户新建会话）
  function syncSessionsFromBackend(options) {
    const gen = ++_syncSessionsGen;
    const promise = runSyncSessions(gen, options);
    sessionSyncInFlight = { gen, promise };
    return promise;
  }
  // A chat this server doesn't list but whose messages carry server ids was saved by another
  // database: a new install folder, or an older data folder restored. Only this browser has its
  // history, so put it on this server under the same id before a reply or a settings save starts
  // the chat over empty there (the next sync would then replace the browser copy with that).
  /** @param {import('./session_data.js').ChatSession} session @returns {Promise<boolean>} whether this server now has the history */
  async function importChatFromAnotherDatabase(session) {
    // Live-sent user messages carry local uids without serverMessageId, so keep every
    // non-starter, non-failed-local message rather than filtering only by extractServerId.
    const saved = (session.messages || []).filter(isImportableHistoryMessage);
    if (saved.length === 0) return false;
    let release = null;
    try {
      release = reserveSessionImport([session.id]);
      const response = await requestJson('/api/chat/import', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sessions: [{ id: session.id, title: session.title, settings: session.settings,
          created_at: session.createdAt, updated_at: session.updatedAt,
          messages: saved.map((m) => ({ role: m.role, content: m.content, japanese: m.japanese || '', ts: m.ts, lines: m.lines })) }] }) },
      { timeoutMs: 60000 });
      const ids = response?.message_ids?.[session.id];
      if (!Array.isArray(ids) || ids.length !== saved.length) return false;
      forgetDeletedSessions([session.id]);
      // Swap the other database's ids for this one's, so paging, retries and the next history
      // read pair each message (and its recording) with its own row.
      saved.forEach((m, i) => {
        if (/^m_\d+$/.test(m.id)) m.id = `m_${ids[i]}`;
        m.serverMessageId = ids[i];
        delete m.serverUserMessageId;
        delete m.turnConflict;
      });
      session.hasServerMessages = saved.some((m) => m.role === 'user');
      session.hasMoreHistory = false;
      session.oldestMessageId = ids[0] ?? null;
      saveState();
      return true;
    } catch (err) {
      console.debug('Failed to import a chat saved by another database:', err);
      return false;
    } finally {
      release?.();
    }
  }
  async function runSyncSessions(gen, { fromReturn = false } = {}) {
    const isStale = () => gen !== _syncSessionsGen;
    const privacySync = syncPrivacyConfig();
    try {
      /** @type {Set<string>} */
      const deletedOnServer = new Set();
      const backendSessions = await fetchAllSessions({ deletedIds: deletedOnServer });
      if (isStale()) {
        // Dropped because the user acted during the read: the list is still not applied,
        // so the home refresh reads it again, unless a newer read has taken over.
        if (sessionSyncInFlight?.gen === gen) sessionListReadFailed = true;
        Promise.resolve(ensureProvidersLoaded()).catch(() => {});
        return false;
      }
      const prevActiveId = state.activeId;
      const prevVoiceId = state.sessions.find((s) => s.id === prevActiveId)?.settings?.voiceProfileId ?? null;
      // 保存设置尚未确认时本机已记录标记。刷新后保留本机设置并补发，不要用服务端旧设置盖掉它。
      const unconfirmedLocalSessions = [];
      const markInterruptedPrompt = (session, serverCount = 0) => {
        const lastMsg = session.messages ? session.messages[session.messages.length - 1] : null;
        if (
          lastMsg &&
          lastMsg.role === 'user' &&
          !lastMsg.failed &&
          extractServerId(lastMsg) === null &&
          typeof serverCount === 'number' &&
          serverCount < session.messages.length
        ) {
          lastMsg.failed = { error: '对话已中断，未收到回复', code: 'cancelled' };
        }
      };
      // Deleted on another device or tab. A chat the server merely lacks (an older database restored) stays.
      let openChatDeletedOnServer = false;
      if (deletedOnServer.size > 0) {
        state.sessions = state.sessions.filter((s) => !deletedOnServer.has(s.id));
        if (!state.sessions.some((s) => s.id === state.activeId)) {
          state.activeId = null;
          openChatDeletedOnServer = true;
        }
      }
      if (backendSessions.length > 0) {
        const existingMap = new Map(state.sessions.map((s) => [s.id, s]));
        const merged = [];
        for (const bs of backendSessions) {
          let local = existingMap.get(bs.id);
          if (local) {
            local.lastLine = bs.last_message || '';
            local.hasServerMessages = hasServerChatMessages(bs);
            if (bs.title && (local.title === '新对话' || !local.title)) local.title = bs.title;
            const serverUpdatedAt = serverTimestamp(bs.updated_at, local.updatedAt);
            if (local.unconfirmedSettingsVersion) {
              unconfirmedLocalSessions.push(local);
            } else {
              local.updatedAt = serverUpdatedAt;
              if (bs.title && bs.title !== '新对话') local.title = bs.title;
              if (bs.voice_profile_id && !local.settings.voiceProfileId) local.settings.voiceProfileId = bs.voice_profile_id;
              if (bs.settings && Object.keys(bs.settings).length > 0) local.settings = pickSettings({ ...local.settings, ...bs.settings }, DEFAULT_SESSION_SETTINGS);
              if (local.settings.voiceProfileId !== null) delete local.characterName;
            }
            markInterruptedPrompt(local, bs.message_count);
            const localOnlyMessages = retainLocalOnlyMessages(local.messages);
            const unpersistedReplies = local.messages.filter(isUnpersistedLocalReply).length;
            const lastMsg = local.messages ? local.messages[local.messages.length - 1] : null;
            const hasUnpersistedTailPrompt = Boolean(
              lastMsg &&
              lastMsg.role === 'user' &&
              !lastMsg.failed &&
              extractServerId(lastMsg) === null
            );
            const persistedLocalCount = local.messages.length - localOnlyMessages.length - unpersistedReplies - (hasUnpersistedTailPrompt ? 1 : 0);
            if (bs.message_count === 0 && persistedLocalCount > 0) {
              local.messages = localOnlyMessages;
              local.hasMoreHistory = false;
              local.oldestMessageId = null;
              sessionsBehindServer.delete(local.id);
            } else if (Number.isInteger(bs.message_count) && bs.message_count !== persistedLocalCount) {
              sessionsBehindServer.add(local.id);
            } else {
              sessionsBehindServer.delete(local.id);
            }
            // 人设提示词是角色级数据，会话里残留的旧副本一律丢弃
            delete local.settings.systemPrompt;
            delete local.settings.promptProfileId;
            merged.push(local);
            existingMap.delete(bs.id);
          } else {
            merged.push({
              id: bs.id,
              title: bs.title || '新对话',
              createdAt: serverTimestamp(bs.created_at),
              updatedAt: serverTimestamp(bs.updated_at),
              messages: [],
              lastLine: bs.last_message || '',
              hasServerMessages: hasServerChatMessages(bs),
              settings: pickSettings({
                ...DEFAULT_SESSION_SETTINGS,
                ...(bs.settings || {}),
                voiceProfileId: bs.voice_profile_id || null,
                systemPrompt: '',
              }, DEFAULT_SESSION_SETTINGS),
            });
          }
        }
        for (const [_, rem] of existingMap) {
          markInterruptedPrompt(rem);
          if (rem.unconfirmedSettingsVersion) unconfirmedLocalSessions.push(rem);
          if (rem.unconfirmedSettingsVersion || (rem.messages && rem.messages.some((m) => m.role === 'user')) || (startupSessionSwitched && rem.id === state.activeId)) {
            merged.push(rem);
          }
        }
        state.sessions = merged;
        if (!state.activeId || !state.sessions.some((s) => s.id === state.activeId)) {
          state.activeId = state.sessions[0]?.id || null;
        }
      } else if (state.sessions.length === 0) {
        const s = createSession('新对话');
        if (!storageChangedByAnotherPage()) persistSession(s).catch(() => {});
      } else {
        for (const rem of state.sessions) { markInterruptedPrompt(rem); if (rem.unconfirmedSettingsVersion) unconfirmedLocalSessions.push(rem); }
      }
      // As deleting here does: the open chat gives way to the one used most recently, judged by the
      // server's times now merged in, which also cover chats used or started on the other device.
      if (openChatDeletedOnServer) state.activeId = sessionsByRecent(state.sessions)[0]?.id || null;
      const listedIds = new Set(backendSessions.map((bs) => bs.id));
      const chatsFromOtherDb = state.sessions.filter(
        (session) => !listedIds.has(session.id) && hasPersistedServerState(session),
      );
      for (const session of chatsFromOtherDb) {
        // Character ids are per database too: the saved id may now name a different character.
        session.settings.voiceProfileId = null;
        session.settings.advOutfit = '';
      }
      if (chatsFromOtherDb.length > 0) saveState();
      for (const session of chatsFromOtherDb) {
        if (storageChangedByAnotherPage()) break;
        if (!(session.messages || []).some(isImportableHistoryMessage)) {
          session.hasServerMessages = false;
          session.lastLine = '';
          continue;
        }
        if (!(await importChatFromAnotherDatabase(session))) {
          // Not on this server: a settings save now would start it there empty.
          const index = unconfirmedLocalSessions.indexOf(session);
          if (index !== -1) unconfirmedLocalSessions.splice(index, 1);
        }
        if (isStale()) break;
      }
      const curActive = getActive();
      if (curActive && (!curActive.messages || curActive.messages.length === 0 || sessionsBehindServer.has(curActive.id))) {
        await loadSessionHistory(curActive);
      }
      await privacySync;
      if (isStale()) {
        Promise.resolve(ensureProvidersLoaded()).catch(() => {});
        return false;
      }
      saveState();
      if (!recordingsPruned) {
        recordingsPruned = true;
        if (!storageChangedByAnotherPage() && !getStorageStatus().damaged) {
          /** @type {Set<string>} */
          const referencedKeys = new Set();
          for (const s of state.sessions) {
            for (const m of /** @type {any[]} */ (s.messages || [])) if (m?.voiceKey) referencedKeys.add(m.voiceKey);
          }
          void pruneUnreferencedRecordings(referencedKeys);
        }
      }
      for (const session of storageChangedByAnotherPage() ? [] : unconfirmedLocalSessions) {
        const version = session.unconfirmedSettingsVersion;
        persistSession(session).then(() => {
          if (session.unconfirmedSettingsVersion === version) {
            delete session.unconfirmedSettingsVersion;
            saveState();
          }
        }).catch(() => {});
      }
      sessionListReadFailed = false;
      const homeOpen = Boolean(advApp?.stage.stage.classList.contains('is-home'));
      const carryDraft = !homeOpen && !startupSessionSwitched && prevActiveId && state.activeId !== prevActiveId
        ? (advApp?.textbox.draft || '')
        : '';
      fullRender();
      if (carryDraft && advApp && !advApp.textbox.draft) {
        advApp.textbox.setDraft(carryDraft);
        advApp.update();
      }
      const active = getActive();
      const voiceChanged = prevActiveId !== state.activeId
        || prevVoiceId !== (active?.settings?.voiceProfileId ?? null);
      if (!fromReturn || voiceChanged) ensureSessionVoice(active, { silent: true });
      if (!fromReturn && !homeOpen && window.innerWidth > 820) advApp?.textbox.inputElement?.focus();
      Promise.resolve(ensureProvidersLoaded()).catch(() => {});
      return true;
    } catch (err) {
      if (!isStale()) sessionListReadFailed = true;
      console.debug('Failed to sync sessions from backend:', err);
      throw err;
    } finally {
      if (sessionSyncInFlight?.gen === gen) sessionSyncInFlight = null;
    }
  }

  const hasStartupUserActivity = () => (
    startupSessionSwitched || Boolean(advApp?.textbox.draft || advApp?.textbox.composing)
  );
  // The first protected request completes token authentication before title UI.
  const startTitleSync = () => syncSessionsFromBackend().then(synced => (
    synced && !hasStartupUserActivity() ? showTitleScreen(actions) : null
  )).catch(error => {
    console.debug('Title startup deferred:', error);
    if (error?.status === 401) {
      showToast('需要输入访问令牌才能读取对话，请点右侧按钮重新输入。', 'error', {
        actionLabel: '输入访问令牌',
        onAction: () => { promptConsoleToken().then(token => {
          if (!token) return;
          // The cancelled prompt also failed the stage's startup reads (backgrounds, portrait).
          advApp?.reloadCharacters();
          void startTitleSync();
        }); },
      });
    }
  });
  app.ready = startTitleSync().finally(() => { homeStarting = false; });

  // Another device (its own browser storage) may have changed this session while the page was
  // away. Re-read the server on return, or the next save posts this page's old copy of every setting.
  const RETURN_REFRESH_AFTER_MS = 5000;
  let awaySince = document.visibilityState === 'hidden' ? Date.now() : 0;
  const leavePage = () => { if (!awaySince) awaySince = Date.now(); };
  const startReturnRefresh = () => {
    missedReturnRefresh = false;
    const refresh = syncSessionsFromBackend({ fromReturn: true }).catch(() => false)
      .finally(() => { if (returnRefresh === refresh) returnRefresh = null; });
    returnRefresh = refresh;
  };
  const returnToPage = () => {
    const away = awaySince ? Date.now() - awaySince : 0;
    awaySince = 0;
    if (away < RETURN_REFRESH_AFTER_MS || activeDemo || returnRefresh || homeStarting || sessionSyncInFlight) return;
    if (storageChangedByAnotherPage()) return;
    // A reply in progress or an open editor keeps its own handling; the re-read still has to run
    // before the next save, or that save posts this page's old copy of every setting.
    if (conversation.busy || hasOpenModal() || advApp?.configPanel.isOpen) { missedReturnRefresh = true; return; }
    startReturnRefresh();
  };
  refreshBeforeSessionSave = () => {
    if (missedReturnRefresh && !returnRefresh && !homeStarting && !sessionSyncInFlight
        && !conversation.busy && !storageChangedByAnotherPage()) startReturnRefresh();
    return returnRefresh;
  };
  document.addEventListener?.('visibilitychange', () => {
    if (document.visibilityState === 'hidden') leavePage();
    else returnToPage();
  });
  window.addEventListener?.('blur', leavePage);
  window.addEventListener?.('focus', returnToPage);

  const urlParams = new URLSearchParams(window.location.search);
  if (urlParams.get('settings') === '1' || window.location.hash === '#settings') {
    openGlobalSettings();
  }

  return app;
}

if (typeof document !== 'undefined') initApp();
