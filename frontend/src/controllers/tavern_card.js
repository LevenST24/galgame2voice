// @ts-check
/**
 * tavern_card.js - reads a SillyTavern-style character card (V1, V2 or V3; a PNG that carries the
 * card, or a bare JSON file) into a name and a persona. Runs in the page; nothing is uploaded.
 */
import {
  MAX_LORE_CONTENT_CHARS, MAX_LORE_ENTRIES, MAX_LORE_KEYWORD_CHARS, MAX_LORE_KEYWORDS, MAX_OPENING_TEXT_CHARS, MAX_OPENINGS,
} from './behavior_schema.js';

export const MAX_CARD_BYTES = 30 * 1024 * 1024;
const MAX_NAME_CHARS = 100;
const MAX_PERSONA_CHARS = 20000;
// Every reply pays for the whole persona, so what only adds colour gets a limit of its own.
const MAX_OPENING_CHARS = 800;
const MAX_EXAMPLE_CHARS = 1500;
const MAX_LORE_CHARS = 6000;
// All of it travels as one form field, which the server reads up to 256 KiB.
const MAX_LORE_TOTAL_CHARS = 60000;
const PNG_SIGNATURE = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];
// Lore that only tells another app how to draw its reply: HTML, code, templates and variables.
const RE_MARKUP = /<\/?[a-z][^>]*>|```|<%|\{\{\s*(?:set|get|add)(?:global)?var/i;

/** @param {Uint8Array} bytes */
const latin1 = (bytes) => {
  let out = '';
  for (let i = 0; i < bytes.length; i += 0x8000) out += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return out;
};

/** @param {Uint8Array} bytes */
export function isPng(bytes) {
  return bytes.length > 8 && PNG_SIGNATURE.every((b, i) => bytes[i] === b);
}

/**
 * The card's JSON text inside a PNG, or '' when it carries none. A V3 card is preferred: the V2
 * copy beside it may be cut down.
 * @param {Uint8Array} bytes
 */
export function readPngCard(bytes) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const found = { chara: '', ccv3: '' };
  let pos = 8;
  while (pos + 12 <= bytes.length) {
    const size = view.getUint32(pos);
    const start = pos + 8;
    if (start + size > bytes.length) break;
    const type = latin1(bytes.subarray(pos + 4, start));
    if (type === 'IEND') break;
    if (type === 'tEXt') {
      const body = bytes.subarray(start, start + size);
      const zero = body.indexOf(0);
      const key = latin1(body.subarray(0, Math.max(0, zero))).toLowerCase();
      if (key === 'chara' || key === 'ccv3') found[key] = latin1(body.subarray(zero + 1));
    }
    pos = start + size + 4;
  }
  const encoded = found.ccv3 || found.chara;
  if (!encoded) return '';
  try {
    const raw = atob(encoded.trim());
    return new TextDecoder().decode(Uint8Array.from(raw, (c) => c.charCodeAt(0)));
  } catch {
    return '';
  }
}

/** @param {any} value @param {string} name */
function clean(value, name) {
  return (typeof value === 'string' ? value : '')
    .replace(/\{\{\s*(?:\/\/|comment:)[^}]*\}\}/gi, '')
    .replace(/\{\{\s*char\s*\}\}|<(?:bot|char)>/gi, () => name)
    .replace(/\{\{\s*user\s*\}\}|<user>/gi, '玩家')
    .replace(/<(style|script)\b[\s\S]*?<\/\1\s*>/gi, '')
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<\/?[a-z][a-z0-9-]*(?:\s[^>]*)?\/?>/gi, '')
    .replace(/\r\n?/g, '\n')
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

/** @param {string} text @param {number} limit */
function shorten(text, limit) {
  if (text.length <= limit) return text;
  const head = text.slice(0, limit);
  const end = Math.max(head.lastIndexOf('\n'), head.lastIndexOf('。'), head.lastIndexOf('. '));
  return head.slice(0, end > limit / 2 ? end + 1 : limit).trim();
}

/** @param {any} entry @param {string} name */
function keywordsOf(entry, name) {
  // The app matches plain words only. `use_regex` says nothing: SillyTavern sets it on every entry
  // it exports, and a key is a pattern when it is written /like this/.
  const keys = (Array.isArray(entry.keys) ? entry.keys : [])
    .map((/** @type {any} */ key) => clean(key, name))
    .filter((/** @type {string} */ key) => key && key.length <= MAX_LORE_KEYWORD_CHARS && !/^\/.+\/[a-z]*$/.test(key));
  return [...new Set(keys)].slice(0, MAX_LORE_KEYWORDS);
}

/** The first message and the other ones to begin with. @param {any} data @param {string} name */
function openingsOf(data, name) {
  const all = [data.first_mes, ...(Array.isArray(data.alternate_greetings) ? data.alternate_greetings : [])]
    // One that draws its own page is no use as a scene to act.
    .filter((text) => typeof text === 'string' && !/```|<%|<(?:style|script|html|div|table)\b/i.test(text))
    .map((text) => shorten(clean(text, name), MAX_OPENING_TEXT_CHARS))
    .filter(Boolean);
  return [...new Set(all)].slice(0, MAX_OPENINGS).map((text) => ({ title: '', text }));
}

/**
 * @typedef {{ keywords: string[], content: string }} LoreEntry
 * @typedef {{ title: string, text: string }} Opening
 *
 * @param {string} json
 * @returns {{ name: string, persona: string, openings: Opening[], lore: LoreEntry[], skippedLore: number, shortened: boolean } | null} null when it is not a character card
 */
export function parseCard(json) {
  let card;
  try { card = JSON.parse(json.replace(/^\uFEFF/, '')); } catch { return null; }
  const data = card?.data && typeof card.data === 'object' ? card.data : card;
  if (!data || typeof data !== 'object' || typeof data.name !== 'string' || !data.name.trim()) return null;
  const name = data.name.trim().slice(0, MAX_NAME_CHARS);
  /** @param {string} key */
  const text = (key) => clean(data[key], name);

  /** @type {string[]} */
  const always = [];
  /** @type {LoreEntry[]} */
  const lore = [];
  let skippedLore = 0;
  let alwaysChars = 0;
  let loreChars = 0;
  const entries = data.character_book?.entries;
  for (const entry of Array.isArray(entries) ? entries : Object.values(entries || {})) {
    if (!entry || entry.enabled === false || typeof entry.content !== 'string' || !entry.content.trim()) continue;
    const content = clean(entry.content, name);
    const usable = content && !RE_MARKUP.test(entry.content);
    if (usable && entry.constant === true && alwaysChars + content.length <= MAX_LORE_CHARS) {
      alwaysChars += content.length;
      always.push(content);
      continue;
    }
    // Said to the character only while one of its keywords is being talked about.
    const keywords = keywordsOf(entry, name);
    const short = content.slice(0, MAX_LORE_CONTENT_CHARS);
    if (!usable || !keywords.length || lore.length >= MAX_LORE_ENTRIES || loreChars + short.length > MAX_LORE_TOTAL_CHARS) {
      skippedLore += 1;
      continue;
    }
    loreChars += short.length;
    lore.push({ keywords, content: short });
  }

  const body = [
    ['', text('description')],
    ['性格', text('personality')],
    ['背景与现在的情景', text('scenario')],
    ['设定', always.join('\n')],
  ].filter(([, value]) => value);
  const opening = shorten(text('first_mes'), MAX_OPENING_CHARS);
  const examples = shorten(text('mes_example').replace(/<START>/gi, '').trim(), MAX_EXAMPLE_CHARS);
  if (!body.length && !opening && !examples) return null;
  if (opening) body.push(['初次见面的情景（只参考语气和关系，不要照抄）', opening]);
  if (examples) body.push(['说话方式举例（只参考语气，不要照抄）', examples]);
  const persona = [`你是${name}。`, ...body.map(([title, value]) => (title ? `【${title}】\n${value}` : value))].join('\n\n');
  return {
    name,
    persona: persona.slice(0, MAX_PERSONA_CHARS).trim(),
    openings: openingsOf(data, name),
    lore,
    skippedLore,
    shortened: persona.length > MAX_PERSONA_CHARS,
  };
}

/**
 * @param {File | Blob} file
 * @returns {Promise<{ name: string, persona: string, openings: Opening[], lore: LoreEntry[], skippedLore: number, shortened: boolean, picture: File | Blob | null }>}
 */
export async function readTavernCard(file) {
  if (file.size > MAX_CARD_BYTES) throw new Error('这个文件超过 30 MB，不像是角色卡。');
  const bytes = new Uint8Array(await file.arrayBuffer());
  const png = isPng(bytes);
  const json = png ? readPngCard(bytes) : new TextDecoder().decode(bytes);
  if (png && !json) {
    throw new Error('这张图片里没有角色卡内容。网页预览图和聊天软件转发的图常会丢掉它，请用下载到的原图。');
  }
  const card = parseCard(json);
  if (!card) throw new Error('没有读到角色卡。请选择酒馆（SillyTavern）导出的 PNG 或 JSON 角色卡。');
  return { ...card, picture: png ? file : null };
}
