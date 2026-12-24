// @ts-check
/**
 * shiori_chat.js - Built-in text character (Sumikawa Shiori) helpers,
 * demo ending bar actions, and "Chat with Shiori" flow orchestration.
 */

import { startRecall } from './recall_runner.js';

export const BUILTIN_SHIORI_PACKAGE_ID = 'builtin_shiori';
export const BUILTIN_SHIORI_WORK = 'builtin_shiori';
export const BUILTIN_SHIORI_BACKGROUND = Object.freeze({
  key: 'builtin_shiori/seaside_sunset',
  work: BUILTIN_SHIORI_WORK,
  id: 'seaside_sunset',
  name: '海边黄昏',
  bundled: true,
  variants: Object.freeze({ evening: '/static/demo/bg.webp' }),
});
export const BUILTIN_SHIORI_WORK_ENTRY = Object.freeze({
  id: BUILTIN_SHIORI_WORK,
  name: '自带背景',
  default: BUILTIN_SHIORI_BACKGROUND.key,
});

/** @param {any} profile @returns {boolean} */
export function isBuiltinCharacter(profile) {
  return Boolean(
    profile?.is_builtin
    || profile?.isBuiltin
    || profile?.package_id === BUILTIN_SHIORI_PACKAGE_ID
    || profile?.packageId === BUILTIN_SHIORI_PACKAGE_ID,
  );
}

/** @param {any} profile @returns {boolean} */
export function isTextOnlyCharacter(profile) {
  return Boolean(profile?.text_only || profile?.textOnly || isBuiltinCharacter(profile));
}

/** @param {any} profile @returns {boolean} */
export function isUnweightedPackCharacter(profile) {
  if (!profile || isBuiltinCharacter(profile)) return false;
  return Boolean(profile.text_only || profile.textOnly);
}

/** @param {any[]} [profiles] @returns {any | null} */
export function findShioriProfile(profiles = []) {
  if (!Array.isArray(profiles)) return null;
  return profiles.find((p) => (
    p?.package_id === BUILTIN_SHIORI_PACKAGE_ID
    || p?.packageId === BUILTIN_SHIORI_PACKAGE_ID
    || isBuiltinCharacter(p)
  )) || null;
}

/**
 * Formats a character/voice dropdown label.
 * @param {any} profile
 * @param {number | null | undefined} activeProfileId
 * @returns {string}
 */
export function formatCharacterOptionLabel(profile, activeProfileId) {
  if (!profile) return '';
  if (isBuiltinCharacter(profile)) {
    return `${profile.name}（内置 · 文字角色）`;
  }
  if (isUnweightedPackCharacter(profile)) {
    return `${profile.name} · 文字角色（未配置语音权重）`;
  }
  return `${profile.name}${activeProfileId != null && Number(profile.id) === Number(activeProfileId) ? '（语音已加载）' : ''}`;
}

/**
 * Builds the four action buttons for the offline demo ending bar.
 * @param {any} demoMode
 * @returns {Array<{ id: string, label: string, run: () => void }>}
 */
export function buildDemoEndActions(demoMode) {
  if (Array.isArray(demoMode?.actions) && demoMode.actions.length) {
    return demoMode.actions;
  }
  return [
    { id: 'chat_shiori', label: '和栞继续聊天', run: () => demoMode?.onChatWithShiori?.() },
    { id: 'replay', label: '再看一遍', run: () => demoMode?.onReplay?.() },
    { id: 'import', label: '导入我的角色', run: () => demoMode?.onImportCharacter?.() },
    { id: 'home', label: '返回首页', run: () => demoMode?.onExit?.() },
  ];
}

/**
 * Syncs the top-left voice mode pill on the ADV stage, showing a read-only
 * badge for text-only characters instead of the voice toggle.
 * @param {HTMLButtonElement | undefined} button
 * @param {{ voiceOn: boolean, textOnly: boolean, isBuiltin?: boolean }} state
 */
export function syncVoiceModeButton(button, { voiceOn, textOnly, isBuiltin = true }) {
  if (!button) return;
  if (textOnly) {
    button.disabled = true;
    button.setAttribute('aria-pressed', 'false');
    if (isBuiltin) {
      button.textContent = '内置 · 文字角色';
      button.setAttribute('aria-label', '内置文字角色，无语音');
      button.title = '内置文字角色不包含语音';
    } else {
      button.textContent = '文字角色（未配置权重）';
      button.setAttribute('aria-label', '文字角色，未配置语音权重');
      button.title = '该角色包未配置 GPT/SoVITS 语音权重，目前作为文字角色使用';
    }
    return;
  }
  button.disabled = false;
  button.setAttribute('aria-pressed', String(voiceOn));
  button.textContent = voiceOn ? '语音：开' : '语音：关';
  button.setAttribute('aria-label', voiceOn ? '语音已开启，点击关闭' : '语音已关闭，点击开启');
  button.title = voiceOn ? '语音已开启，点击关闭自动播放语音回复' : '语音已关闭，点击重新开启语音回复';
}

/**
 * Creates the "Chat with Shiori" entry action shared by the demo ending bar
 * and the home showcase card.
 * @param {{
 *   getModelStatus: () => any,
 *   haveProvidersLoaded: () => boolean,
 *   ensureProvidersLoaded?: () => Promise<any>,
 *   getVoiceProfiles: () => any[],
 *   fetchVoiceProfiles?: (opts?: { silent?: boolean }) => Promise<any>,
 *   startNew: (selection: { voiceProfileId: number, advBackground: string, advBgTime: string }) => any,
 *   openModelSettings: () => any,
 *   closeSettings?: () => any,
 *   showToast: (message: string, type?: string) => any,
 * }} deps
 */
export function createShioriChatStarter({
  getModelStatus,
  haveProvidersLoaded,
  ensureProvidersLoaded,
  getVoiceProfiles,
  fetchVoiceProfiles,
  startNew,
  openModelSettings,
  closeSettings,
  showToast,
}) {
  /** The request that sent the user to model settings; it goes ahead once the model works.
   * @type {{ onEnterChat?: (() => void) | null } | null} */
  let waiting = null;
  /**
   * @param {{ onEnterChat?: (() => void) | null }} [options]
   * @returns {Promise<{ outcome: 'needs_model' | 'missing_profile' | 'started', session?: any, profile?: any }>}
   */
  async function chatWithShiori({ onEnterChat = null } = {}) {
    waiting = null;
    if (!haveProvidersLoaded()) {
      try { await ensureProvidersLoaded?.(); } catch (_) {}
    }
    const model = getModelStatus();
    const modelReady = Boolean(haveProvidersLoaded() && model?.state === 'ok');
    if (!modelReady) {
      openModelSettings();
      waiting = { onEnterChat };
      showToast('先选对话模型并填好密钥，保存后就会直接开始和澄川 栞聊天。', 'info');
      return { outcome: 'needs_model' };
    }
    let shiori = findShioriProfile(getVoiceProfiles());
    if (!shiori && typeof fetchVoiceProfiles === 'function') {
      try { await fetchVoiceProfiles({ silent: true }); } catch (_) {}
      shiori = findShioriProfile(getVoiceProfiles());
    }
    if (!shiori) {
      showToast('暂时无法读取内置角色「澄川 栞」，请确认本机服务已启动后重试。', 'error');
      return { outcome: 'missing_profile' };
    }
    onEnterChat?.();
    const session = startNew({
      voiceProfileId: shiori.id,
      advBackground: '',
      advBgTime: 'auto',
    });
    return { outcome: 'started', session, profile: shiori };
  }
  return Object.assign(chatWithShiori, {
    /** The user left settings without a working model: a later save must not open a chat. */
    cancel() { waiting = null; },
    /** The saved model just answered its test. */
    async resume() {
      const request = waiting;
      if (!request) return null;
      closeSettings?.();
      return chatWithShiori(request);
    },
  });
}

/**
 * The buttons at the top of a stage that only plays something back.
 * @param {any} demoMode
 */
export function buildDemoTools({ tools: { replay = '重播演示', exit = '退出体验' } = {} } = {}) {
  return [
    ['语音开关', 'voice_mode', '语音开关', ''],
    ['重播', 'demo_replay', replay === '重播演示' ? '重播整段演示' : replay, replay === '重播演示' ? '从头重播演示' : replay],
    [exit, 'demo_exit', exit, `${exit} (Esc)`],
  ];
}

/**
 * Coordinates launching and tearing down the isolated offline demo inside #demoRoot.
 * @param {{
 *   startOfflineDemo: (opts: any) => any,
 *   getAdvRoot: () => HTMLElement | null,
 *   getOrCreateDemoRoot: () => HTMLElement | null,
 *   audio: any,
 *   fetchImpl: typeof fetch,
 *   hasOpenModal: () => boolean,
 *   onBeforeStart: () => void,
 *   openSessionSettings: () => any,
 *   chatWithShiori: (opts?: { onEnterChat?: (() => void) | null }) => any,
 *   showToast: (message: string, type?: string) => any,
 *   getActiveDemo: () => any,
 *   setActiveDemo: (handle: any) => void,
 * }} deps
 */
export function createAppDemoLauncher(deps) {
  /**
   * @param {{ trigger?: HTMLElement | null, onExit?: ((opts?: { restoreFocus?: boolean }) => void) | null, onEnterChat?: (() => void) | null }} [options]
   */
  function startDemo({ trigger = null, onExit: onTitleExit = null, onEnterChat = null } = {}) {
    const existing = deps.getActiveDemo();
    if (existing) return existing;
    const advRoot = deps.getAdvRoot();
    const demoRoot = deps.getOrCreateDemoRoot();
    const finishDemo = ({ importCharacter = false, chatShiori = false } = {}) => {
      deps.setActiveDemo(null);
      if (advRoot) advRoot.inert = deps.hasOpenModal();
      onTitleExit?.({ restoreFocus: !importCharacter && !chatShiori });
      if (importCharacter) {
        deps.openSessionSettings();
      } else if (chatShiori) {
        void deps.chatWithShiori({ onEnterChat });
      }
    };
    const handle = deps.startOfflineDemo({
      root: demoRoot,
      audio: deps.audio,
      documentObj: document,
      fetchImpl: deps.fetchImpl,
      triggerElement: trigger,
      onBeforeStart: () => {
        deps.onBeforeStart();
        if (advRoot) advRoot.inert = true;
      },
      onChatWithShiori: () => finishDemo({ chatShiori: true }),
      onImportCharacter: () => finishDemo({ importCharacter: true }),
      onExit: () => finishDemo(),
      onError: (/** @type {string} */ message) => deps.showToast(message, 'info'),
    });
    deps.setActiveDemo(handle);
    return handle;
  }

  /**
   * 「重温」 from a message in 记录, which stays open underneath.
   * @param {{ messages: any[], from: number, stage: any, trigger?: HTMLElement | null }} request
   */
  startDemo.recall = ({ messages, from, stage, trigger = null }) => {
    const advRoot = deps.getAdvRoot();
    if (deps.getActiveDemo() || !stage.getSession?.()) return;
    deps.setActiveDemo(startRecall({
      messages, from, stage,
      root: deps.getOrCreateDemoRoot(),
      audio: deps.audio,
      documentObj: document,
      triggerElement: trigger,
      onBeforeStart: () => {
        deps.onBeforeStart();
        if (advRoot) advRoot.inert = true;
      },
      onRestart: deps.setActiveDemo,
      onExit: () => {
        deps.setActiveDemo(null);
        if (advRoot) advRoot.inert = deps.hasOpenModal();
      },
      onError: message => deps.showToast(message, 'info'),
    }));
  };
  return startDemo;
}
