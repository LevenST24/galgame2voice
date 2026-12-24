// @ts-check
import { isStarterGreeting } from '../store.js';

// Filled by main at initialization; also exported by adv_app for home integration.
export const advActions = {};

/**
 * The line to quote a reply by: its last one with words in it, so a trailing 「……」 does not stand for all of it.
 * @param {any} lines
 */
export function lastSpokenLine(lines) {
  const texts = (Array.isArray(lines) ? lines : []).filter(line => !line?.act?.aside && String(line?.zh || line?.ja || '').trim());
  return texts.findLast(line => /[\p{L}\p{N}]/u.test(line.zh || line.ja)) || texts.at(-1);
}

/** Last textual assistant turn, with the user turn immediately preceding it. */
export function homeExcerpt(messages = []) {
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i];
    if (msg.role !== 'assistant' || isStarterGreeting(msg)) continue; // How-to text is not something the character said.
    const line = lastSpokenLine(msg.lines?.filter((/** @type {any} */ item) => !item?.act?.by)); // The page shows the chat's own character.
    const zh = line?.zh || msg.content || '';
    const ja = line?.ja || (!line ? msg.japanese : '') || '';
    if (!String(zh).trim() && !String(ja).trim()) continue;
    const user = messages.slice(0, i).findLast(item => item.role === 'user');
    return { zh, ja, user: user?.content || '',
      messageId: msg.id, ts: msg.ts, line: line ? structuredClone(line) : null };
  }
  return { zh: '', ja: '', user: '', line: null };
}

/**
 * Read fresh snapshots; no mutable session or settings object leaves this boundary.
 * @param {object} deps
 * @param {() => any[]} deps.getSessions
 * @param {() => any[]} deps.getProfiles
 * @param {() => any} [deps.getActiveId]
 * @param {(options?: any) => any} deps.startNew
 * @param {(id: any) => any} deps.loadSession
 * @param {(id: any) => any} [deps.previewSession]
 * @param {() => any} deps.openCharacters
 * @param {(page?: string) => any} deps.openSettings
 * @param {(id?: string, time?: string, work?: string | null) => string} [deps.getBackgroundUrl]
 * @param {(onUpdate?: (next: any) => void) => any} [deps.getStatus]
 * @param {() => any[]} [deps.getBackgrounds]
 * @param {(session?: any) => Promise<any>} [deps.getAvatar]
 * @param {(session?: any, line?: any) => Promise<any>} [deps.playExcerpt]
 * @param {() => any} [deps.stopExcerpt]
 * @param {(fn: (open: boolean) => void) => () => void} [deps.subscribeSettings]
 * @param {() => boolean} [deps.voiceEnabled]
 * @param {(enabled: boolean) => any} [deps.setVoiceEnabled]
 * @param {(id?: any) => boolean} [deps.isBehindServer]
 * @param {() => Promise<number>} [deps.countSaves]
 * @param {(id: string) => Promise<string>} [deps.getRecap] what happened earlier in a chat, empty while it is short
 * @param {() => void} [deps.showSaves] opens 「存档」 of the chat on stage
 * @param {(options?: any) => any} [deps.startDemo]
 * @param {(options?: any) => any} [deps.chatWithShiori]
 */
export function createTitleActions({ getSessions, getProfiles, getActiveId = () => null,
  startNew, loadSession, previewSession = loadSession, openCharacters, openSettings,
  getBackgroundUrl = () => '', getStatus = () => ({}), getBackgrounds = () => [],
  getAvatar = async () => null, playExcerpt = async () => 'ended', stopExcerpt = () => {},
  subscribeSettings = () => () => {}, voiceEnabled = () => true, setVoiceEnabled = () => {},
  isBehindServer = () => false, countSaves = async () => 0, showSaves = () => {}, getRecap = async () => '', startDemo = () => null, chatWithShiori = () => null }) {
  function listSessions() {
    const profiles = getProfiles();
    return [...getSessions()].sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0)).map(session => {
      const excerpt = homeExcerpt(session.messages);
      const settings = { ...session.settings };
      const profile = profiles.find(p => p.id === settings.voiceProfileId);
      const last = session.messages?.findLast(message => !isStarterGreeting(message));
      const behind = Boolean(isBehindServer?.(session.id));
      const lastLine = (behind && session.lastLine) || excerpt.zh || excerpt.ja || last?.lines?.at(-1)?.zh || last?.lines?.at(-1)?.ja || last?.content || session.lastLine || '';
      const lastUser = session.messages?.findLast ? session.messages.findLast(m => m.role === 'user') : null;
      return { id: session.id, title: session.title || '新对话', characterName: profile?.name || '',
        lastLine,
        excerpt: (behind && session.lastLine)
          ? { zh: session.lastLine, ja: '', user: lastUser?.content || (last?.role === 'user' ? last.content : ''), messageId: null, ts: session.updatedAt, line: null }
          : excerpt,
        settings, hasUserMessages: Boolean(session.hasServerMessages || session.messages?.some(m => m.role === 'user')), updatedAt: session.updatedAt || 0,
        get background() { return getBackgroundUrl(settings.advBackground || '', settings.advBgTime, profile?.work || null) || ''; },
      };
    });
  }
  return {
    startNew: () => startNew(),
    startNewWith: settings => startNew({ voiceProfileId: settings.voiceProfileId,
      advBackground: settings.advBackground, advBgTime: settings.advBgTime }),
    continueLatest: () => { const latest = listSessions()[0]; return latest ? loadSession(latest.id) : startNew(); },
    loadSession: id => loadSession(id), previewSession: id => previewSession(id),
    countSaves: () => countSaves(), getRecap: id => getRecap(id),
    openSaves: async id => { if (await loadSession(id) !== false) showSaves(); },
    makeCharacter: async () => {
      await openCharacters();
      const toggle = globalThis.document?.getElementById?.('sVoiceCreate');
      if (toggle?.getAttribute('aria-expanded') !== 'true') toggle?.click();
      globalThis.document?.getElementById?.('sVoiceCreatePanel')?.scrollIntoView?.({ block: 'start' });
    },
    openCharacters: () => openCharacters(), openSettings: page => openSettings(page),
    listSessions, getActiveId, getStatus, getBackgrounds,
    listCharacters: () => getProfiles().map(({ id, name, work, is_builtin, text_only, package_id }) => {
      const isBuiltin = Boolean(is_builtin || package_id === 'builtin_shiori');
      const textOnly = Boolean(text_only || isBuiltin);
      return { id, name, work, ...(isBuiltin ? { isBuiltin: true } : {}), ...(textOnly ? { textOnly: true } : {}) };
    }),
    getAvatar, playExcerpt, stopExcerpt, subscribeSettings, voiceEnabled, setVoiceEnabled,
    startDemo: opts => startDemo(opts),
    chatWithShiori: opts => chatWithShiori(opts),
  };
}
