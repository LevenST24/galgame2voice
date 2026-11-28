// @ts-check
// 会话状态管理 + localStorage 持久化（含会话级设置与全局设置）
import { normalizeSnapshot, portableSnapshot } from './session_data.js';
import { splitGraphemes } from './adv/graphemes.js';

/**
 * @typedef {import('./session_data.js').DialogueLine} DialogueLine
 * @typedef {import('./session_data.js').ChatMessage} ChatMessage
 * @typedef {import('./session_data.js').SessionSettings} SessionSettings
 * @typedef {import('./session_data.js').GlobalSettings} GlobalSettings
 * @typedef {import('./session_data.js').ChatSession} ChatSession
 * @typedef {import('./session_data.js').PortableChatSnapshot} PortableChatSnapshot
 */

/**
 * @typedef {object} StorageStatus
 * @property {boolean} ok
 * @property {string} message
 * @property {boolean} damaged
 */

/**
 * @typedef {object} AppState
 * @property {ChatSession[]} sessions
 * @property {string | null} activeId
 * @property {GlobalSettings} global
 */

const STORAGE_KEY = 'gal2voice.chat.v1';
const BACKUP_KEY = `${STORAGE_KEY}.backup`;
const LEGACY_KEYS = ['inkwell.chat.v2', 'inkwell.chat.v1'];
/** @type {Set<(status: StorageStatus) => void>} */
const listeners = new Set();
/** @type {string | null} */
let damagedRaw = null;
/** @type {string | null} */
let lastStoredRaw = null;
let skipBackupOnce = false;
let storageStatus = { ok: true, message: '', damaged: false };

/** @returns {StorageStatus} */
export function getStorageStatus() { return { ...storageStatus, damaged: damagedRaw !== null }; }
/**
 * @param {(status: StorageStatus) => void} listener
 * @returns {() => boolean}
 */
export function onStorageStatus(listener) { listeners.add(listener); return () => listeners.delete(listener); }
/**
 * @param {boolean} ok
 * @param {string} [message]
 */
function reportStorage(ok, message = '') {
  const damaged = damagedRaw !== null;
  if (storageStatus.ok === ok && storageStatus.message === message && storageStatus.damaged === damaged) return;
  storageStatus = { ok, message, damaged };
  for (const listener of listeners) {
    try { listener(getStorageStatus()); } catch (error) { console.warn('更新保存状态提示失败', error); }
  }
}

/** @returns {string | null} */
export function getDamagedSessionData() { return damagedRaw; }
/** @returns {PortableChatSnapshot} */
const snapshot = () => ({ sessions: state.sessions, activeId: state.activeId, global: state.global });

/** @param {ChatMessage | null | undefined} m @returns {number | null} */
function persistedMessageId(m) {
  if (!m || (m.role === 'user' && m.failed)) return null;
  if (Number.isSafeInteger(m.serverMessageId) && /** @type {number} */ (m.serverMessageId) > 0) return /** @type {number} */ (m.serverMessageId);
  const match = typeof m.id === 'string' ? /^m_(\d+)$/.exec(m.id) : null;
  const parsed = match ? Number(match[1]) : 0;
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

/**
 * Microphone audio lives only in this browser. When a message copy is dropped,
 * keep voiceKey/dur under the server message id so a later history read can put it back.
 * @param {ChatSession | null | undefined} session
 * @param {ChatMessage[] | null | undefined} messages
 */
export function rememberVoiceLinks(session, messages) {
  if (!session || !Array.isArray(messages)) return;
  /** @type {NonNullable<ChatSession['voiceLinks']>} */
  const links = { ...(session.voiceLinks || {}) };
  let changed = false;
  for (let i = 0; i < messages.length; i++) {
    const message = messages[i];
    if (!message || message.role !== 'user' || typeof message.voiceKey !== 'string' || !message.voiceKey) continue;
    let serverId = persistedMessageId(message);
    if (serverId == null) {
      const next = messages[i + 1];
      const linked = next && next.role === 'assistant' ? next.serverUserMessageId : null;
      if (Number.isSafeInteger(linked) && /** @type {number} */ (linked) > 0) serverId = /** @type {number} */ (linked);
    }
    if (serverId == null) continue;
    const key = String(serverId);
    const dur = typeof message.dur === 'number' && Number.isFinite(message.dur) && message.dur >= 0 ? message.dur : undefined;
    const prev = links[key];
    if (prev && prev.voiceKey === message.voiceKey && prev.dur === dur) continue;
    links[key] = dur === undefined ? { voiceKey: message.voiceKey } : { voiceKey: message.voiceKey, dur };
    changed = true;
  }
  if (changed) session.voiceLinks = links;
}

/**
 * @param {ChatSession | null | undefined} session
 * @param {ChatMessage[] | null | undefined} messages
 */
export function applyVoiceLinks(session, messages) {
  const links = session?.voiceLinks;
  if (!links || !Array.isArray(messages)) return;
  for (const message of messages) {
    const id = persistedMessageId(message);
    if (id == null) continue;
    const key = String(id);
    const link = links[key];
    if (!link?.voiceKey) continue;
    if (!message.voiceKey) {
      message.voiceKey = link.voiceKey;
      if (link.dur !== undefined) message.dur = link.dur;
    }
    if (message.voiceKey === link.voiceKey) delete links[key];
  }
  if (Object.keys(links).length === 0) delete session.voiceLinks;
}

/** @type {SessionSettings} */
export const DEFAULT_SESSION_SETTINGS = {
  systemPrompt: '',
  voiceProfileId: null,
  temperature: 0.7,
  topP: 1.0,
  maxTokens: 1024,
  freqPenalty: 0,
  presPenalty: 0,
  maxContext: 20,
  aiAdaptiveVoice: true,
  ttsSpeed: 1.0,
  ttsTopK: 15,
  ttsTopP: 1.0,
  ttsTemperature: 1.0,
  advPlayerName: '我',
  advPrimaryLanguage: 'zh',
  advSubtitleLanguage: 'ja',
  advWindowOpacity: 75,
  advTextIntervalMs: 30,
  advInterruptVoice: true,
  advAutoBaseMs: 1500,
  advAutoPerCharMs: 45,
  advAutoMode: 'voice-priority',
  advOutfit: '',
  advBackground: '',
  advBgTime: 'auto',
  advBlink: true,
  advLipSync: true,
};

// A browser that already saved voiceMode keeps its choice; only new browsers
// start with voice on, since the ADV stage is built around voiced lines.
/** @type {GlobalSettings} */
export const DEFAULT_GLOBAL = {
  voiceMode: true,
  ttsPreset: '',
};

/** @type {AppState} */
export const state = {
  sessions: [],
  activeId: null,
  global: { ...DEFAULT_GLOBAL },
};

// LOG and the title screen show it as plain text, so no Markdown.
// The title quote is at most two lines, so this stays short enough to show in full.
export const GREETING =
  '回车发送或点麦克风。齿轮打开设置中心，可返回首页。';

// Greetings that sessions created by earlier versions still carry.
export const LEGACY_GREETINGS = [
  '欢迎使用 Gal2Voice。\n\n轮到你时，在文本框里打字后回车发送，或点麦克风说话。默认语音同步模式会等本句声音开始再出字，AUTO 等说完再翻句；点击画面也可先看文字。\n\n首页齿轮和聊天菜单的设置按钮都打开同一个设置中心：“角色与会话”选择音色和人设，“聊天体验”调整字幕与播放方式，“对话模型”配置模型。窗口顶部可关闭设置或返回首页。\n\n每个会话的上下文互相独立，切换回来时记录原样保留。',
  '欢迎使用 Gal2Voice。\n\n轮到你时，在文本框里打字后回车发送，或点麦克风说话。默认语音同步模式会等本句声音开始再出字，AUTO 等说完再翻句；点击画面也可先看文字。\n\n首页齿轮和聊天菜单的设置按钮都打开同一个设置中心：“角色与会话”选择音色和人设，“聊天体验”调整字幕与播放方式，“对话模型”配置模型。窗口顶部可关闭设置或返回开始页。\n\n每个会话的上下文互相独立，切换回来时记录原样保留。',
  '欢迎使用 Gal2Voice。\n\n支持语音输入与朗读回复：轮到你时，在文本框里打字后回车发送，或者点文本框里的麦克风说话。回复会一句一句显示并配上语音，点击画面推进。快捷菜单 CONFIG 面板的底部可以打开会话与角色设置（音色、人设、采样参数）和对话模型设置。\n\n每个会话的上下文互相独立，切换回来时记录原样保留。',
  '你好，我是 **Gal2Voice**。\n\n支持语音输入与朗读回复：点输入框旁的麦克风说话会自动转成文字，点顶栏喇叭可以朗读我的回复。设置中心的“角色与会话”可绑定角色音色并配置人设与采样参数，“对话模型”可切换模型；各设置页都可以返回首页。\n\n每个会话的上下文互相独立，切换回来时记录原样保留。',
  '你好，我是 **Gal2Voice**。\n\n支持语音输入与朗读回复：点输入框旁的麦克风说话会自动转成文字，点顶栏喇叭可以朗读我的回复。右上角`会话设置`可配置专属人设与采样参数，侧边栏底部齿轮可切换音色与对话模型。\n\n每个会话的上下文互相独立，切换回来时记录原样保留。',
  '你好，我是 **Gal2Voice**。\n\n支持语音输入与朗读回复：点输入框旁的麦克风说话会自动转成文字，点顶栏喇叭可以朗读我的回复。右上角`会话设置`可绑定角色音色并配置人设与采样参数，侧边栏底部齿轮可切换对话模型。\n\n每个会话的上下文互相独立，切换回来时记录原样保留。',
];

/**
 * The how-to line a new session opens with. It lives only in the browser, never in the database.
 * @param {{ role?: string, content?: string, noVoice?: boolean } | null | undefined} message
 */
export function isStarterGreeting(message) {
  return Boolean(message && message.noVoice && message.role === 'assistant'
    && (message.content === GREETING || LEGACY_GREETINGS.includes(/** @type {string} */ (message.content))));
}

/**
 * @template {ChatSession | null | undefined} T
 * @param {T} session
 * @returns {T}
 */
function refreshLegacyGreeting(session) {
  if (!session || !Array.isArray(session.messages) || session.messages.length === 0) return session;
  const firstAssistant = session.messages.find((m) => m && m.role === 'assistant');
  if (firstAssistant && LEGACY_GREETINGS.includes(firstAssistant.content)) {
    firstAssistant.content = GREETING;
  }
  return session;
}

/**
 * @param {string} [prefix]
 * @returns {string}
 */
export function uid(prefix = 'id') {
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
}

const now = () => Date.now();

// 只表示另一网页写过 gal2voice.chat.v1。原记录损坏或这次写入失败都不是这个情况。
/** @returns {boolean} */
export function storageChangedByAnotherPage() {
  try {
    return localStorage.getItem(STORAGE_KEY) !== lastStoredRaw;
  } catch {
    return false;
  }
}

/**
 * @param {{ allowDamaged?: boolean }} [options]
 * @returns {boolean}
 */
function writeState({ allowDamaged = false } = {}) {
  if (!allowDamaged && damagedRaw !== null) {
    reportStorage(false, '原会话记录无法读取，已保留原内容。请在「设置中心 → 备份与更新」导出原始记录，再恢复本地保存。');
    return false;
  }
  try {
    if (storageChangedByAnotherPage()) {
      reportStorage(
        false,
        damagedRaw === null
          ? '另一个页面改动了聊天记录，当前页面已暂停保存。刷新本页即可看到最新记录。'
          : '另一网页已修改聊天记录。为避免覆盖，当前网页暂停保存；请先导出当前聊天备份，再刷新后导入需要保留的记录。',
      );
      return false;
    }
    const previous = localStorage.getItem(STORAGE_KEY);
    let next = JSON.stringify(snapshot());
    try { localStorage.setItem(STORAGE_KEY, next); }
    catch (error) {
      if (error.name !== 'QuotaExceededError') throw error;
      // Evict only our optional fallback snapshot, never the primary record.
      localStorage.removeItem(BACKUP_KEY);
      try {
        localStorage.setItem(STORAGE_KEY, next);
      } catch (retryError) {
        if (retryError.name !== 'QuotaExceededError') throw retryError;
        const inactive = state.sessions
          .filter((s) => s && s.id !== state.activeId && Array.isArray(s.messages) && s.messages.length > 0 &&
            !s.messages.some((m) => m && m.role === 'user' && m.failed))
          .sort((a, b) => (a.updatedAt || 0) - (b.updatedAt || 0));
        /** @type {Array<{ session: ChatSession, messages: ChatMessage[], lastLine: string | undefined, hasServerMessages: boolean | undefined, voiceLinks: ChatSession['voiceLinks'] }>} */
        const evicted = [];
        let saved = false;
        /** @type {ChatSession | undefined} */
        let active;
        /** @type {ChatSession['voiceLinks']} */
        let previousLinks;
        for (const s of inactive) {
          evicted.push({ session: s, messages: s.messages, lastLine: s.lastLine, hasServerMessages: s.hasServerMessages, voiceLinks: s.voiceLinks });
          if (!s.lastLine) {
            const last = s.messages.at(-1);
            s.lastLine = last?.lines?.at(-1)?.zh || last?.lines?.at(-1)?.ja || last?.content || last?.japanese || '';
          }
          if (s.messages.some((m) => m && m.role === 'user')) {
            s.hasServerMessages = true;
          }
          rememberVoiceLinks(s, s.messages);
          s.messages = [];
          next = JSON.stringify(snapshot());
          try {
            localStorage.setItem(STORAGE_KEY, next);
            saved = true;
            break;
          } catch (evictError) {
            if (evictError.name !== 'QuotaExceededError') throw evictError;
          }
        }
        if (!saved) {
          active = state.sessions.find((s) => s && s.id === state.activeId);
          previousLinks = active?.voiceLinks;
          if (active) rememberVoiceLinks(active, active.messages);
          const syncedIdx = active?.messages?.reduce((acc, m, i) => (persistedMessageId(m) !== null ? (acc.push(i), acc) : acc), /** @type {number[]} */ ([])) || [];
          for (let dropCount = 0; active && dropCount < syncedIdx.length;) {
            dropCount += Math.max(1, Math.ceil((syncedIdx.length - dropCount) / 2));
            const dropSet = new Set(syncedIdx.slice(0, dropCount));
            const kept = active.messages.filter((_, i) => !dropSet.has(i));
            const oldestId = kept.map(persistedMessageId).find((id) => id !== null) ?? null;
            const trimmed = { ...active, messages: kept, hasMoreHistory: true, hasServerMessages: true, oldestMessageId: oldestId };
            next = JSON.stringify({ ...snapshot(), sessions: state.sessions.map((s) => (s === active ? trimmed : s)) });
            try { localStorage.setItem(STORAGE_KEY, next); saved = true; break; }
            catch (trimError) { if (trimError.name !== 'QuotaExceededError') throw trimError; }
          }
        }
        if (!saved) {
          for (const item of evicted) {
            item.session.messages = item.messages;
            if (item.lastLine === undefined) {
              delete item.session.lastLine;
            } else {
              item.session.lastLine = item.lastLine;
            }
            if (item.hasServerMessages === undefined) {
              delete item.session.hasServerMessages;
            } else {
              item.session.hasServerMessages = item.hasServerMessages;
            }
            if (item.voiceLinks === undefined) delete item.session.voiceLinks;
            else item.session.voiceLinks = item.voiceLinks;
          }
          if (active) {
            if (previousLinks === undefined) delete active.voiceLinks;
            else active.voiceLinks = previousLinks;
          }
          throw retryError;
        }
      }
    }
    lastStoredRaw = next;
    // A fallback snapshot is best effort; lack of quota must not fail the main
    // write or remove any existing user records.
    if (previous && previous !== next && !skipBackupOnce) {
      try { localStorage.setItem(BACKUP_KEY, previous); } catch { /* keep the previous backup */ }
    }
    skipBackupOnce = false;
    damagedRaw = null;
    reportStorage(true);
    return true;
  } catch (e) {
    console.warn('保存会话失败', e);
    reportStorage(false, '浏览器未能保存聊天记录。请先在「设置中心 → 备份与更新」导出聊天备份，再检查浏览器存储权限或清理不需要的会话；关闭网页前请完成备份。');
    return false;
  }
}

/** @returns {boolean} */
export function saveState() {
  return writeState();
}

/**
 * @param {Omit<ChatSession, 'settings'> & { settings?: Partial<SessionSettings> }} session
 * @returns {ChatSession}
 */
function ensureSettings(session) {
  session.settings = { ...DEFAULT_SESSION_SETTINGS, ...(session.settings || {}) };
  return /** @type {ChatSession} */ (session);
}

/** @returns {ChatSession} */
function makeStarterSession() {
  const s = ensureSettings({
    id: uid('s'),
    title: '新对话',
    createdAt: now(),
    updatedAt: now(),
    messages: [{ id: uid('m'), role: 'assistant', content: GREETING, noVoice: true, ts: now() }],
  });
  state.sessions.unshift(s);
  state.activeId = s.id;
  saveState();
  return s;
}

/** @returns {void} */
export function loadState() {
  state.sessions = [];
  state.activeId = null;
  state.global = { ...DEFAULT_GLOBAL };
  damagedRaw = null;
  lastStoredRaw = null;
  skipBackupOnce = false;
  try {
    lastStoredRaw = localStorage.getItem(STORAGE_KEY);
    for (const key of [STORAGE_KEY, BACKUP_KEY, ...LEGACY_KEYS]) {
      const raw = localStorage.getItem(key);
      if (!raw) continue;
      try {
        const data = normalizeSnapshot(JSON.parse(raw), DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL);
        Object.assign(state, data);
        break;
      } catch {
        if (key === STORAGE_KEY) damagedRaw = raw;
      }
    }
  } catch (e) {
    console.warn('读取本地会话失败', e);
  }
  for (const session of state.sessions) refreshLegacyGreeting(session);
  if (!state.sessions.length) makeStarterSession();
  if (!state.sessions.some((s) => s.id === state.activeId)) {
    state.activeId = state.sessions[0]?.id ?? null;
  }
  saveState();
}

/**
 * @param {Array<{ id?: number | string | null, name?: string | null }>} [profiles]
 * @returns {PortableChatSnapshot}
 */
export function buildLocalBackupSnapshot(profiles = []) {
  const local = normalizeSnapshot(snapshot(), DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL);
  const nameById = new Map();
  if (Array.isArray(profiles)) {
    for (const profile of profiles) {
      const id = Number(profile?.id);
      const name = typeof profile?.name === 'string' ? profile.name.trim() : '';
      if (Number.isInteger(id) && id > 0 && name && name.length <= 200) {
        nameById.set(id, name);
      }
    }
  }
  for (const session of local.sessions) {
    const voiceId = session.settings.voiceProfileId;
    const resolvedName = voiceId !== null ? nameById.get(voiceId) : undefined;
    if (resolvedName) {
      session.characterName = resolvedName;
    } else {
      delete session.characterName;
    }
  }
  return local;
}

/**
 * @param {Array<{ id?: number | string | null, name?: string | null }>} [profiles]
 * @returns {string}
 */
export function exportSessionData(profiles = []) {
  const portable = portableSnapshot(buildLocalBackupSnapshot(profiles));
  return JSON.stringify({
    format: 'galgame2voice.chat',
    version: 1,
    exportedAt: new Date().toISOString(),
    ...portable,
  }, null, 2);
}

// Ids come from the raw text of the chosen file (before parsing fills in missing times) plus the
// session's position, so retrying the same file sends the same ids and the server's "session
// exists" check (409) stops a second copy. A different file never reuses an id.
/**
 * @param {string} text
 * @returns {string}
 */
function importFileKey(text) {
  let h1 = 0xdeadbeef, h2 = 0x41c6ce57;
  for (let i = 0; i < text.length; i++) {
    const ch = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return [h2, h1].map(h => (h >>> 0).toString(16).padStart(8, '0')).join('');
}

/**
 * @param {string} raw
 * @returns {PortableChatSnapshot}
 */
export function prepareSessionImport(raw) {
  let parsed;
  try { parsed = JSON.parse(raw); } catch { throw new Error('无法读取 JSON，请选择之前导出的聊天备份文件。'); }
  if (parsed?.format !== 'galgame2voice.chat' || parsed.version !== 1) {
    throw new Error('备份格式或版本不受支持，请选择由 Gal2Voice 导出的聊天备份文件。');
  }
  const incoming = portableSnapshot(normalizeSnapshot(parsed, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL));
  if (incoming.sessions.length === 0) throw new Error('备份中没有聊天会话，当前记录未修改。');
  if (incoming.sessions.length > 10000) throw new Error('单份备份超过 10000 个会话，请先导出较小的备份再导入。');
  const fileKey = importFileKey(raw);
  incoming.sessions.forEach((session, index) => {
    session.id = `s_import_${fileKey}_${index}`;
    session.settings.voiceProfileId = null;
    refreshLegacyGreeting(session);
  });
  return incoming;
}

/**
 * @param {PortableChatSnapshot} incoming
 * @param {Array<{ id?: string, voice_profile_id?: number | null }>} [restoredSessions]
 * @returns {{ count: number, restoredCount: number, saved: boolean }}
 */
export function applySessionImport(incoming, restoredSessions = []) {
  const restoredById = new Map();
  if (Array.isArray(restoredSessions)) {
    for (const item of restoredSessions) {
      if (item && typeof item.id === 'string' && Number.isInteger(item.voice_profile_id) && /** @type {number} */ (item.voice_profile_id) > 0) {
        restoredById.set(item.id, /** @type {number} */ (item.voice_profile_id));
      }
    }
  }
  let restoredCount = 0;
  for (const session of incoming.sessions) {
    const voiceId = restoredById.get(session.id) ?? null;
    session.settings.voiceProfileId = voiceId;
    delete session.characterName;
    if (voiceId !== null) restoredCount += 1;
  }
  state.sessions.unshift(...incoming.sessions);
  state.activeId = incoming.sessions[0].id;
  const saved = saveState();
  return { count: incoming.sessions.length, restoredCount, saved };
}

/** @returns {boolean} */
export function resumeLocalSaving() {
  if (damagedRaw !== null) {
    if (storageChangedByAnotherPage()) {
      reportStorage(false, '另一网页已修改聊天记录。为避免覆盖，当前网页暂停保存；请先导出当前聊天备份，再刷新后导入需要保留的记录。');
      return false;
    }
    const backupKey = `${STORAGE_KEY}.damaged.${Date.now()}`;
    try {
      localStorage.setItem(backupKey, damagedRaw);
    } catch {
      throw new Error('无法另存原始记录。请先导出原始记录，并检查浏览器存储权限和可用空间。');
    }
    skipBackupOnce = true;
    const saved = writeState({ allowDamaged: true });
    if (!saved) {
      skipBackupOnce = false;
      try { localStorage.removeItem(backupKey); } catch { /* ignore cleanup failure */ }
    }
    return saved;
  }
  return saveState();
}

/**
 * @param {string} [title]
 * @returns {ChatSession}
 */
export function createSession(title = '新对话') {
  const s = ensureSettings({
    id: uid('s'),
    title,
    createdAt: now(),
    updatedAt: now(),
    messages: [],
  });
  state.sessions.unshift(s);
  state.activeId = s.id;
  saveState();
  return s;
}

/**
 * A copy of the sessions with the most recently used first, the order home uses.
 * @param {ChatSession[]} sessions
 * @returns {ChatSession[]}
 */
export function sessionsByRecent(sessions) {
  return [...sessions].sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
}

/**
 * @param {string} id
 * @returns {void}
 */
export function deleteSession(id) {
  state.sessions = state.sessions.filter((s) => s.id !== id);
  if (state.activeId === id) state.activeId = sessionsByRecent(state.sessions)[0]?.id ?? null;
  if (!state.sessions.length) makeStarterSession();
  saveState();
}

/** @returns {ChatSession | null} */
export function getActive() {
  if (!state.sessions.length) makeStarterSession();
  let s = state.sessions.find((sess) => sess.id === state.activeId);
  if (!s) {
    state.activeId = state.sessions[0]?.id ?? null;
    s = state.sessions[0] ?? null;
  }
  return refreshLegacyGreeting(s);
}

/**
 * @param {string | null | undefined} id
 * @returns {ChatSession | null}
 */
export function getSession(id) {
  const s = state.sessions.find((s) => s.id === id) ?? null;
  return refreshLegacyGreeting(s);
}

/**
 * @param {ChatSession | null | undefined} session
 * @returns {boolean}
 */
export function autoTitle(session) {
  if (!session || (session.title && session.title !== '新对话' && session.title !== '开始 · Gal2Voice 使用指南')) return false;
  const firstUser = session.messages.find((m) => m.role === 'user');
  if (!firstUser) return false;
  const t = firstUser.content.replace(/[\r\n\t]+/g, ' ').trim();
  if (!t) return false;
  // Count whole characters so an emoji at the cut is never split in half.
  const chars = splitGraphemes(t);
  session.title = chars.length > 20 ? `${chars.slice(0, 20).join('')}…` : t;
  return true;
}

/**
 * @param {ChatMessage['role']} role
 * @param {string} content
 * @param {string | null} [sessionId]
 * @returns {ChatMessage | null}
 */
export function addMessage(role, content, sessionId = state.activeId) {
  const s = getSession(sessionId);
  if (!s) return null;
  const msg = { id: uid('m'), role, content, ts: now() };
  s.messages.push(msg);
  s.updatedAt = now();
  autoTitle(s);
  saveState();
  return msg;
}
