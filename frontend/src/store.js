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
  advReplyLength: 'auto',
  advNarration: false,
  advOfferIdeas: false,
  advIdleOpening: 'off',
  advOpening: '',
  advGuest: null,
  advOutfit: '',
  advBackground: '',
  advBgTime: 'auto',
  advWeather: 'none',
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
  // Only the browser's own starter line. A database row keeps its stored text, or the
  // backup export would no longer find it on the server and copy the whole chat.
  if (firstAssistant && LEGACY_GREETINGS.includes(firstAssistant.content)
    && !firstAssistant.serverMessageId && !/^m_\d+$/.test(firstAssistant.id || '')) {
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
    const previous = localStorage.getItem(STORAGE_KEY);
    if (previous !== lastStoredRaw) {
      reportStorage(
        false,
        damagedRaw === null
          ? '另一个页面改动了聊天记录，当前页面已暂停保存。刷新本页即可看到最新记录。'
          : '另一网页已修改聊天记录。为避免覆盖，当前网页暂停保存；请先导出当前聊天备份，再刷新后导入需要保留的记录。',
      );
      return false;
    }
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
        /** @typedef {{ session: ChatSession, messages: ChatMessage[], lastLine: string | undefined, hasServerMessages: boolean | undefined }} EvictedSession */
        /** @type {EvictedSession[]} */
        const evicted = [];
        /** @param {EvictedSession} item */
        const restore = (item) => {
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
        };
        // Leaves exactly the `count` oldest inactive sessions with their messages cleared.
        /** @param {number} count */
        const evictOldest = (count) => {
          while (evicted.length > count) restore(/** @type {EvictedSession} */ (evicted.pop()));
          while (evicted.length < count) {
            const s = inactive[evicted.length];
            evicted.push({ session: s, messages: s.messages, lastLine: s.lastLine, hasServerMessages: s.hasServerMessages });
            if (!s.lastLine) {
              const last = s.messages.at(-1);
              s.lastLine = last?.lines?.at(-1)?.zh || last?.lines?.at(-1)?.ja || last?.content || last?.japanese || '';
            }
            if (s.messages.some((m) => m && m.role === 'user')) {
              s.hasServerMessages = true;
            }
            s.messages = [];
          }
        };
        /** @param {number} count */
        const saveEvicting = (count) => {
          evictOldest(count);
          const raw = JSON.stringify(snapshot());
          try {
            localStorage.setItem(STORAGE_KEY, raw);
            next = raw;
            return true;
          } catch (evictError) {
            if (evictError.name !== 'QuotaExceededError') throw evictError;
            return false;
          }
        };
        // Every try serializes and writes the whole copy (several MB after months of play), so
        // find the fewest oldest sessions to clear by doubling and then halving, not one per try.
        let saved = false;
        let tooFew = 0;
        for (let count = 1; count <= inactive.length; count = Math.min(count * 2, inactive.length)) {
          if (saveEvicting(count)) { saved = true; break; }
          tooFew = count;
          if (count === inactive.length) break;
        }
        if (saved) {
          let enough = evicted.length;
          while (enough - tooFew > 1) {
            const count = Math.floor((tooFew + enough) / 2);
            if (saveEvicting(count)) enough = count;
            else tooFew = count;
          }
          // The last successful write cleared `enough` sessions; match memory to it.
          evictOldest(enough);
        }
        if (!saved) {
          const active = state.sessions.find((s) => s && s.id === state.activeId);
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
          evicted.forEach(restore);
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
    messages: [{ id: uid('m'), role: 'assistant', content: GREETING, noVoice: true, ts: now() }],
    createdAt: now(),
    updatedAt: now(),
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
  let loadedFromPrimary = false;
  try {
    lastStoredRaw = localStorage.getItem(STORAGE_KEY);
    for (const key of [STORAGE_KEY, BACKUP_KEY, ...LEGACY_KEYS]) {
      const raw = key === STORAGE_KEY ? lastStoredRaw : localStorage.getItem(key);
      if (!raw) continue;
      try {
        const data = normalizeSnapshot(JSON.parse(raw), DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL);
        Object.assign(state, data);
        loadedFromPrimary = key === STORAGE_KEY;
        break;
      } catch {
        if (key === STORAGE_KEY) damagedRaw = raw;
      }
    }
  } catch (e) {
    console.warn('读取本地会话失败', e);
  }
  for (const session of state.sessions) refreshLegacyGreeting(session);
  let savedInLoad = false;
  if (!state.sessions.length) {
    makeStarterSession();
    savedInLoad = true;
  }
  let activeFixed = false;
  if (!state.sessions.some((s) => s.id === state.activeId)) {
    state.activeId = state.sessions[0]?.id ?? null;
    activeFixed = true;
  }
  if (!savedInLoad || activeFixed) {
    if (damagedRaw !== null || !loadedFromPrimary || activeFixed || JSON.stringify(snapshot()) !== lastStoredRaw) {
      saveState();
    } else {
      reportStorage(true);
    }
  }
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
    } else if (voiceId !== null) {
      // An unbound session keeps the name its backup came with, so the next backup can still find the character.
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
  });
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
    // Keep the backup's name on sessions no installed character matched yet.
    if (voiceId !== null) {
      delete session.characterName;
      restoredCount += 1;
    }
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
    messages: [],
    createdAt: now(),
    updatedAt: now(),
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
  if (saveState() || !storageChangedByAnotherPage()) return;
  // 另一页的记录只去掉这次删除的会话。不更新 lastStoredRaw，本页之后仍不能用内存覆盖它。
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return;
    const record = JSON.parse(raw);
    record.sessions = record.sessions.filter((session) => session.id !== id);
    if (record.activeId === id) record.activeId = sessionsByRecent(record.sessions)[0]?.id ?? null;
    localStorage.setItem(STORAGE_KEY, JSON.stringify(record));
  } catch { /* 服务端已经删了，读不出或写不回就作罢 */ }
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
 * The title a chat has before its first message: 新对话, or the starter title old saves still hold.
 * @param {string | null | undefined} title
 * @returns {boolean}
 */
export function isPlaceholderTitle(title) {
  return title === '新对话' || title === '开始 · Gal2Voice 使用指南';
}

/** @param {unknown} text */
function isSilence(text) {
  return typeof text === 'string' && /^[…\s]+$/.test(text);
}

/**
 * @param {ChatSession | null | undefined} session
 * @returns {boolean}
 */
export function autoTitle(session) {
  if (!session || (session.title && !isPlaceholderTitle(session.title))) return false;
  // A turn passed in silence says nothing about the chat; the first real words name it.
  const firstUser = session.messages.find((m) => m.role === 'user' && !isSilence(m.content));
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
 * @param {Record<string, any>} [extra]
 * @returns {ChatMessage | null}
 */
export function addMessage(role, content, sessionId = state.activeId, extra = {}) {
  const s = getSession(sessionId);
  if (!s) return null;
  const msg = { id: uid('m'), role, content, ts: now(), ...extra };
  s.messages.push(msg);
  s.updatedAt = now();
  autoTitle(s);
  saveState();
  return msg;
}
