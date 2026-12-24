// @ts-check
/**
 * saved_lines.js - 「已收藏」: starred lines of every chat, kept by the server with their voice.
 *
 * The browser's own store still answers "is this line starred" at once. This wraps it so that each
 * star reaches the server, and brings both sides together when the LOG opens.
 */
import { requestJson } from '../request.js';
import { serverTimestamp } from '../session_data.js';
import { saveVoiceFile } from './voice_file.js';
import { formatSearchTimestamp } from './backlog_global_search.js';

/** The stars this browser knows the server has; one missing there later was taken off elsewhere. */
export const SAVED_LINES_KNOWN_KEY = 'g2v.lineFavorites.known.v1';
const ADDRESS = '/api/saved-lines';

/** @param {string} key @returns {string} the server's address of a line, or '' while its reply is not stored yet */
function lineAddress(key) {
  const match = /^srv:(\d+):(\d+|legacy)$/.exec(key);
  return match ? `${ADDRESS}/${match[1]}/${match[2] === 'legacy' ? -1 : match[2]}` : '';
}

/** @param {{ message_id: number, line_index: number }} line */
const keyOf = line => `srv:${line.message_id}:${line.line_index < 0 ? 'legacy' : line.line_index}`;

/** @returns {Storage | null} */
function browserStorage() {
  try { return globalThis.localStorage || null; } catch { return null; }
}

/**
 * @param {{
 *   store: any,
 *   request?: typeof requestJson,
 *   storage?: Pick<Storage, 'getItem' | 'setItem'> | null,
 *   onChange?: () => void,
 *   onToast?: (message: string, kind?: string) => void,
 * }} options `onChange`: a star changed other than by the click that asked for it.
 */
export function createSavedLines({ store, request = requestJson, storage = browserStorage(), onChange, onToast }) {
  /** @type {any[] | null} */
  let lines = null;
  /** @type {Promise<any>} */
  let queue = Promise.resolve();
  /** Stars whose request has not been answered; a list asked for before it is out of date for them. */
  const pending = new Map();
  /** Starred while the reply was still being written: sent once it is stored. */
  const unwritten = new Set();
  /** @type {(() => void) | null} */
  let onSaved = null;

  function readKnown() {
    try { return new Set(JSON.parse(storage?.getItem(SAVED_LINES_KNOWN_KEY) || '[]')); } catch { return new Set(); }
  }
  /** @param {Iterable<string>} keys */
  function writeKnown(keys) {
    try { storage?.setItem(SAVED_LINES_KNOWN_KEY, JSON.stringify([...keys])); } catch { /* asked again next time */ }
  }
  /** One request at a time, so that starring and unstarring a line quickly ends as it looks. @param {() => Promise<any>} job */
  function inTurn(job) {
    const done = queue.then(job);
    queue = done.catch(() => {});
    return done;
  }

  /** @param {string} key @param {boolean} saved */
  async function send(key, saved) {
    const address = lineAddress(key);
    if (!address) return;
    pending.set(key, (pending.get(key) || 0) + 1);
    try {
      await inTurn(() => request(address, { method: saved ? 'PUT' : 'DELETE' }));
      if (saved) lines = null;
      const known = readKnown();
      if (saved) known.add(key); else known.delete(key);
      writeKnown(known);
      if (saved) onSaved?.();
    } catch (error) {
      if (store.has(key) === saved) store.toggle(key);
      onChange?.();
      onToast?.(`${saved ? '没有收藏成功' : '没有取消收藏'}：${/** @type {Error} */ (error).message}`, 'error');
    } finally {
      if (pending.get(key) > 1) pending.set(key, pending.get(key) - 1); else pending.delete(key);
    }
  }

  async function load() {
    const known = readKnown();
    let answer = await inTurn(() => request(ADDRESS));
    const there = new Set(answer.lines.map(keyOf));
    const mine = store.keys().filter((/** @type {string} */ key) => lineAddress(key) && !there.has(key) && !pending.has(key));
    let added = false;
    for (const key of mine) {
      if (!known.has(key)) {
        try {
          await inTurn(() => request(lineAddress(key), { method: 'PUT' }));
          added = true;
          continue;
        } catch (error) {
          // Only a line that is gone for good loses its star; the others are tried again next time.
          if (/** @type {any} */ (error).status !== 404) continue;
        }
      }
      if (store.has(key)) store.toggle(key);
    }
    if (added) answer = await inTurn(() => request(ADDRESS));
    lines = answer.lines.filter((/** @type {any} */ line) => !pending.has(keyOf(line)) || store.has(keyOf(line)));
    const all = answer.lines.map(keyOf);
    for (const key of all) if (!store.has(key) && !pending.has(key)) store.toggle(key);
    writeKnown(all);
    onChange?.();
    return lines;
  }

  return {
    load,
    get lines() { return lines; },
    keyOf,
    /** A star is on its way that the list cannot show yet. */
    get waiting() { return unwritten.size > 0; },
    /** @param {() => void} handler called when the server has taken a new star */
    set onSaved(handler) { onSaved = handler; },
    /** The browser's store, with every change also sent to the server. */
    favorites: {
      ...store,
      /** @param {string} key */
      toggle(key) {
        const saved = store.toggle(key);
        if (!saved) lines = lines?.filter(line => keyOf(line) !== key) ?? null;
        if (saved && !lineAddress(key)) unwritten.add(key); else unwritten.delete(key);
        send(key, saved);
        return saved;
      },
      /** @param {string} from @param {string} to */
      replaceKey(from, to) {
        const replaced = store.replaceKey(from, to);
        unwritten.delete(from);
        if (replaced) send(to, true);
        return replaced;
      },
    },
  };
}

/**
 * The list inside the LOG.
 * @param {{
 *   doc: any, listEl: any, countEl: any, saved: ReturnType<typeof createSavedLines>,
 *   getSettings: () => any, voiceEnabled: () => boolean, onOpen: (line: any) => void,
 *   replay: { state: any, stop: () => void, audio: any },
 * }} options
 */
export function createSavedLinesView({ doc, listEl, countEl, saved, getSettings, voiceEnabled, onOpen, replay }) {
  let shown = 0;
  /** What is being searched for while the list is on screen. @type {string | null} */
  let openQuery = null;

  /** @param {string} text */
  function notice(text) {
    const el = doc.createElement('div');
    el.className = 'adv-log-empty';
    el.textContent = text;
    listEl.replaceChildren(el);
  }

  /** @param {string} tag @param {string} className @param {string} text */
  function make(tag, className, text) {
    const el = doc.createElement(tag);
    el.className = className;
    el.textContent = text;
    if (tag === 'button') el.type = 'button';
    return el;
  }

  /** @param {any} button @param {string} url */
  async function play(button, url) {
    const playing = replay.state.activeReplayButton === button;
    replay.stop();
    if (playing) return;
    const mine = replay.state.replaySequence;
    replay.state.activeReplayButton = button;
    button.classList.add('is-playing');
    let result;
    try { result = await replay.audio?.playLine?.(0, [{ index: 0, audio_url: url }], { msgId: 'saved' }); } catch { result = 'failed'; }
    if (mine !== replay.state.replaySequence) return;
    button.classList.remove('is-playing');
    replay.state.activeReplayButton = null;
    if (result === 'failed') button.textContent = '没有播出来，再试一次';
  }

  /** @param {any} line @param {string} query */
  function entry(line, query) {
    const settings = getSettings();
    const el = make('div', 'adv-log-entry is-assistant', '');
    const header = make('div', 'adv-log-entry-header', '');
    const controls = make('div', 'adv-log-entry-controls', '');
    const star = make('button', 'adv-log-fav', '★');
    star.title = '取消收藏';
    star.setAttribute('aria-label', '取消收藏');
    star.setAttribute('aria-pressed', 'true');
    star.onclick = (/** @type {Event} */ event) => {
      event.stopPropagation();
      saved.favorites.toggle(saved.keyOf(line));
      render(query);
    };
    controls.appendChild(star);
    if (line.session_id) {
      const open = make('button', 'adv-log-fork', '去这段对话');
      open.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); onOpen(line); };
      controls.appendChild(open);
    }
    if (line.audio_url) {
      const voice = make('button', 'adv-log-replay-btn', '语音');
      voice.disabled = !voiceEnabled();
      if (voice.disabled) voice.title = '语音已关闭';
      voice.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); play(voice, line.audio_url); };
      controls.appendChild(voice);
      const keep = make('button', 'adv-log-fork', '存成文件');
      keep.onclick = async (/** @type {Event} */ event) => {
        event.stopPropagation();
        keep.disabled = true;
        try { await saveVoiceFile(doc, line); keep.textContent = '存成文件'; } catch { keep.textContent = '没有存成，再试一次'; }
        keep.disabled = false;
      };
      controls.appendChild(keep);
    }
    header.appendChild(make('span', 'adv-log-speaker', line.character_name || '角色'));
    header.appendChild(make('span', 'adv-log-hit-meta', formatSearchTimestamp(serverTimestamp(line.said_at))));
    header.appendChild(controls);
    const texts = make('div', 'adv-log-text-wrap', '');
    const [first, second] = settings.advPrimaryLanguage === 'ja' ? [line.ja, line.zh] : [line.zh, line.ja];
    texts.appendChild(make('div', 'adv-log-primary', first || second));
    if (first && second && settings.advSubtitleLanguage !== 'none') texts.appendChild(make('div', 'adv-log-subtitle', second));
    el.appendChild(header);
    el.appendChild(texts);
    return el;
  }

  /** @param {string} query */
  function render(query) {
    const lines = saved.lines || [];
    const wanted = query.trim().toLocaleLowerCase();
    const found = lines.filter(line => `${line.character_name}\n${line.zh}\n${line.ja}`.toLocaleLowerCase().includes(wanted));
    countEl.hidden = lines.length === 0;
    countEl.textContent = wanted ? `匹配 ${found.length} / ${lines.length}` : `共 ${lines.length} 句`;
    if (found.length) listEl.replaceChildren(...found.map(line => entry(line, query)));
    else notice(lines.length ? '收藏里没有找到' : saved.waiting ? '刚收藏的那句，等角色把话说完就会出现在这里' : '还没有收藏。在「对话记录」里点台词旁边的 ☆，台词和语音就会一直留在这里');
  }

  const view = {
    /** @param {string} query */
    async show(query) {
      openQuery = query;
      const mine = ++shown;
      if (saved.lines) return render(query);
      countEl.hidden = true;
      notice('正在打开收藏…');
      try {
        await saved.load();
        if (mine === shown) render(query);
      } catch (error) {
        if (mine === shown) notice(`收藏没有打开：${/** @type {Error} */ (error).message}`);
      }
      return undefined;
    },
    hide() { shown += 1; openQuery = null; },
  };
  saved.onSaved = () => { if (openQuery !== null) view.show(openQuery); };
  return view;
}
