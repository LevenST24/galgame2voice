// @ts-check
/**
 * script_export.js - Pure Visual Novel Dialogue Script Markdown (.md) formatter,
 * safe filename builder, and Blob download helper for the ADV LOG overlay.
 */

import { makeLineFavoriteKey } from './line_favorites.js';
import { isStarterGreeting } from '../store.js';

const CONTROL_CHARS_RE = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g;
const FILENAME_FORBIDDEN_RE = /[<>:"/\\|?*\u0000-\u001f\u007f]+/g;

/**
 * Normalizes untrusted dialogue text for safe Markdown output (no raw HTML injection).
 * @param {unknown} value
 * @returns {string}
 */
function sanitizeDialogueText(value) {
  if (typeof value !== 'string') return '';
  return value
    .replace(/\r\n?/g, '\n')
    .replace(CONTROL_CHARS_RE, '')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .trim();
}

/**
 * Normalizes a single-line heading/speaker label for Markdown.
 * @param {unknown} value
 * @param {string} fallback
 * @returns {string}
 */
function sanitizeLabel(value, fallback) {
  const cleaned = sanitizeDialogueText(value).replace(/\s+/g, ' ').trim();
  return cleaned || fallback;
}

/**
 * Formats an exportedAt value deterministically.
 * @param {string | number | Date | null | undefined} exportedAt
 * @returns {string}
 */
function formatExportedAt(exportedAt) {
  if (typeof exportedAt === 'string' && exportedAt.trim()) {
    const trimmed = sanitizeDialogueText(exportedAt);
    const parsed = Date.parse(trimmed);
    if (Number.isFinite(parsed) && /^\d{4}-\d{2}-\d{2}T/.test(trimmed)) {
      return `${new Date(parsed).toISOString().slice(0, 19).replace('T', ' ')} UTC`;
    }
    return trimmed;
  }
  const date = exportedAt instanceof Date
    ? exportedAt
    : (typeof exportedAt === 'number' && Number.isFinite(exportedAt) ? new Date(exportedAt) : new Date());
  if (!Number.isFinite(date.getTime())) return '';
  return `${date.toISOString().slice(0, 19).replace('T', ' ')} UTC`;
}

/**
 * Checks whether a favorite key is present in a Set, store ({ has }), or Array.
 * @param {Set<string> | { has: (key: string) => boolean } | ReadonlyArray<string> | null | undefined} favorites
 * @param {string} key
 * @returns {boolean}
 */
function isFavoriteKey(favorites, key) {
  if (!key || !favorites) return false;
  if (typeof (/** @type {any} */ (favorites)).has === 'function') {
    return Boolean(/** @type {{ has: (k: string) => boolean }} */ (favorites).has(key));
  }
  if (Array.isArray(favorites)) return favorites.includes(key);
  return false;
}

/**
 * Extracts normalized dialogue entries from session messages.
 * @param {ReadonlyArray<any> | null | undefined} messages
 * @param {string | number | null | undefined} sessionId
 * @returns {Array<{ role: 'user' | 'assistant' | 'narration', primary: string, secondary: string, favKey: string, by?: string }>}
 */
function collectDialogueEntries(messages, sessionId) {
  if (!Array.isArray(messages)) return [];
  /** @type {Array<{ role: 'user' | 'assistant' | 'narration', primary: string, secondary: string, favKey: string, by?: string }>} */
  const entries = [];
  for (const msg of messages) {
    if (!msg || typeof msg !== 'object') continue;
    if (msg.role === 'user') {
      const text = sanitizeDialogueText(msg.content ?? msg.text);
      if (!text) continue;
      entries.push({ role: 'user', primary: text, secondary: '', favKey: '' });
      continue;
    }
    if (msg.role === 'assistant') {
      if (Array.isArray(msg.lines) && msg.lines.length > 0) {
        for (let i = 0; i < msg.lines.length; i += 1) {
          const line = msg.lines[i];
          if (!line || typeof line !== 'object') continue;
          const zh = sanitizeDialogueText(line.zh);
          const ja = sanitizeDialogueText(line.ja);
          if (!zh && !ja) continue;
          const primary = zh || ja;
          const secondary = zh && ja && ja !== zh ? ja : '';
          const lineIndex = Number.isInteger(line.index) && line.index >= 0 ? line.index : i;
          const favKey = makeLineFavoriteKey({
            sessionId,
            serverId: msg.serverMessageId ?? msg.serverId,
            messageId: msg.id,
            lineIndex,
            zh: line.zh,
            ja: line.ja,
          });
          entries.push(line.act?.aside ? { role: 'narration', primary, secondary: '', favKey: '' } : { role: 'assistant', primary, secondary, favKey, by: line.act?.by });
        }
      } else {
        const rawZh = msg.content ?? msg.zh;
        const rawJa = msg.japanese ?? msg.ja;
        const zh = sanitizeDialogueText(rawZh);
        const ja = sanitizeDialogueText(rawJa);
        if (!zh && !ja) continue;
        const primary = zh || ja;
        const secondary = zh && ja && ja !== zh ? ja : '';
        const favKey = makeLineFavoriteKey({
          sessionId,
          serverId: msg.serverMessageId ?? msg.serverId,
          messageId: msg.id,
          zh: rawZh,
          ja: rawJa,
        });
        entries.push({ role: 'assistant', primary, secondary, favKey });
      }
    }
  }
  return entries;
}

/**
 * Formats a secondary (Japanese) dialogue line as a clean Markdown blockquote.
 * @param {string} text
 * @returns {string}
 */
function formatSecondaryQuote(text) {
  return text.split('\n').map(line => `> ${line}`).join('\n');
}

/**
 * Formats active session messages into a clean, human-readable Markdown visual novel script.
 * Pure, deterministic, no HTML injection, no secrets/API metadata.
 * @param {{
 *   sessionId?: string | number | null,
 *   sessionTitle?: string | null,
 *   characterName?: string | null,
 *   userName?: string | null,
 *   messages?: ReadonlyArray<any> | null,
 *   favorites?: Set<string> | { has: (key: string) => boolean } | ReadonlyArray<string> | null,
 *   exportedAt?: string | number | Date | null,
 * }} [options]
 * @returns {string}
 */
export function formatDialogueScriptMarkdown({
  sessionId = '',
  sessionTitle = '',
  characterName = '',
  userName = '',
  messages = [],
  favorites = null,
  exportedAt = null,
} = {}) {
  const title = sanitizeLabel(sessionTitle, '对话剧本');
  const speaker = sanitizeLabel(characterName, '角色');
  const player = sanitizeLabel(userName, '玩家');
  const entries = collectDialogueEntries(messages, sessionId);
  const timeText = formatExportedAt(exportedAt);
  const metaParts = [`角色：${speaker}`];
  if (timeText) metaParts.push(`导出时间：${timeText}`);
  metaParts.push(`共 ${entries.length} 句`);

  const blocks = [`# ${title}`, `> ${metaParts.join(' · ')}`];
  for (const entry of entries) {
    if (entry.role === 'user') {
      blocks.push(`**${player}**: ${entry.primary}`);
    } else if (entry.role === 'narration') {
      blocks.push(`*${entry.primary.replace(/\n+/g, ' ')}*`);
    } else {
      const star = isFavoriteKey(favorites, entry.favKey) ? ' ★' : '';
      const head = `**${entry.by ? sanitizeDialogueText(entry.by) : speaker}**${star}: ${entry.primary}`;
      blocks.push(entry.secondary ? `${head}\n${formatSecondaryQuote(entry.secondary)}` : head);
    }
  }
  return `${blocks.join('\n\n')}\n`;
}

/**
 * Sanitizes a session title into a safe `.md` script filename.
 * Returns `<safe_title>-script.md`, or `dialogue-script.md` when empty/unsafe.
 * @param {unknown} sessionTitle
 * @returns {string}
 */
export function buildScriptExportFilename(sessionTitle) {
  const raw = typeof sessionTitle === 'string' ? sessionTitle.trim() : '';
  if (!raw) return 'dialogue-script.md';
  const safe = raw
    .replace(FILENAME_FORBIDDEN_RE, '-')
    .replace(/\s+/g, '-')
    .replace(/-+/g, '-')
    .replace(/^[-.]+|[-.]+$/g, '')
    .slice(0, 64)
    .replace(/^[-.]+|[-.]+$/g, '');
  if (!safe) return 'dialogue-script.md';
  return `${safe}-script.md`;
}

/**
 * Counts exportable (non-blank) dialogue lines in a message list.
 * @param {ReadonlyArray<any> | null | undefined} messages
 * @returns {number}
 */
export function countExportableDialogueLines(messages) {
  return collectDialogueEntries(messages, '').length;
}

/**
 * Exports the active session's dialogue as a UTF-8 Markdown file download,
 * revoking the object URL cleanly and notifying via `onToast`.
 * @param {{
 *   doc?: Document | any,
 *   urlApi?: Pick<typeof URL, 'createObjectURL' | 'revokeObjectURL'>,
 *   BlobClass?: typeof Blob,
 *   session?: any,
 *   liveMessage?: any,
 *   settings?: any,
 *   character?: any,
 *   favorites?: any,
 *   exportedAt?: string | number | Date,
 *   revokeDelayMs?: number,
 *   onToast?: ((message: string, type?: string) => void) | null,
 * }} [options]
 */
export function exportDialogueScript({
  doc = globalThis.document,
  urlApi = globalThis.URL,
  BlobClass = globalThis.Blob,
  session = null,
  liveMessage = null,
  settings = {},
  character = null,
  favorites = null,
  exportedAt = Date.now(),
  revokeDelayMs = 1000,
  onToast = null,
} = {}) {
  const sessionMessages = Array.isArray(session?.messages) ? session.messages : [];
  const messages = sessionMessages.filter(msg => !isStarterGreeting(msg));
  if (liveMessage && !sessionMessages.some(m => m?.id === liveMessage.id)) {
    messages.push(liveMessage);
  }
  if (countExportableDialogueLines(messages) === 0) {
    onToast?.('当前会话暂无可导出的对话', 'info');
    return { exported: false, reason: 'empty', filename: '', markdown: '' };
  }
  const sessionTitle = session?.title || '';
  const characterName = character?.name || '';
  const userName = settings?.advPlayerName || '玩家';
  const markdown = formatDialogueScriptMarkdown({
    sessionId: session?.id,
    sessionTitle,
    characterName,
    userName,
    messages,
    favorites,
    exportedAt,
  });
  const filename = buildScriptExportFilename(sessionTitle);
  const blob = new BlobClass([markdown], { type: 'text/markdown;charset=utf-8' });
  const objectUrl = urlApi.createObjectURL(blob);
  const link = doc.createElement('a');
  link.href = objectUrl;
  link.download = filename;
  doc.body?.appendChild?.(link);
  try {
    link.click?.();
  } finally {
    link.remove?.();
    const revoke = () => { try { urlApi.revokeObjectURL(objectUrl); } catch { /* ignore */ } };
    if (revokeDelayMs > 0) setTimeout(revoke, revokeDelayMs);
    else revoke();
  }
  onToast?.(session?.hasMoreHistory ? '已导出对话剧本（仅含当前已加载记录）' : '已导出对话剧本', 'success');
  return { exported: true, filename, markdown };
}
