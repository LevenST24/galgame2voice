// @ts-check
/** save_slots.js - 「存档」 inside the LOG: moments of a chat that can be opened again, as in a visual novel. */
import { requestJson } from '../request.js';
import { serverTimestamp } from '../session_data.js';
import { formatSearchTimestamp } from './backlog_global_search.js';
import { drawStage } from './stage_photo.js';

const ADDRESS = '/api/saves';
const PICTURE_WIDTH = 480;
// As the server takes it.
const MAX_PICTURE_CHARS = 200_000;
const ASK_AGAIN_MS = 4000;

/** The stage as a small picture, without its text; empty when it cannot be drawn. @param {any} stage @returns {string} */
export function stageThumbnail(stage) {
  try {
    const whole = drawStage(stage, { words: false });
    const small = stage.ownerDocument.createElement('canvas');
    small.width = PICTURE_WIDTH;
    small.height = Math.round(PICTURE_WIDTH * whole.height / whole.width);
    const ctx = small.getContext('2d');
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(whole, 0, 0, small.width, small.height);
    const picture = small.toDataURL('image/jpeg', 0.8);
    return picture.startsWith('data:image/jpeg') && picture.length <= MAX_PICTURE_CHARS ? picture : '';
  } catch { return ''; }
}

const BUSY = '角色还在回答，等说完再存。';

/** @param {any} session @param {string} picture @param {typeof requestJson} [request] */
const store = (session, picture, request = requestJson) => request(ADDRESS, {
  method: 'POST', headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ session_id: String(session?.id || ''), picture }),
});

let storing = false;
/**
 * 「存档」 on the stage itself: one press, and the story goes on.
 * @param {{ stage: any, session: any, busy: boolean, onToast: (message: string, kind?: string) => void, request?: typeof requestJson }} options
 */
export async function saveMoment({ stage, session, busy, onToast, request }) {
  if (storing) return;
  if (busy) { onToast(BUSY, 'info'); return; }
  storing = true;
  try {
    await store(session, stageThumbnail(stage), request);
    onToast('存好了，在「记录」的「存档」里可以读档', 'success');
  } catch (error) {
    onToast(`没有存好：${/** @type {Error} */ (error).message}`, 'error');
  } finally { storing = false; }
}

/**
 * @param {{
 *   doc: any, listEl: any, countEl: any, getSession: () => any, isBusy: () => boolean,
 *   onLoad: (saveId: number) => void, request?: typeof requestJson, takePicture?: () => string,
 * }} options `isBusy`: a reply is being written, which is not part of the chat yet.
 */
export function createSavesView({
  doc, listEl, countEl, getSession, isBusy, onLoad, request = requestJson,
  takePicture = () => stageThumbnail(listEl.closest('.adv-stage')),
}) {
  let shown = 0;
  let query = '';
  let problem = '';
  let saving = false;
  /** @type {any[] | null} */
  let saves = null;

  /** @param {string} tag @param {string} className @param {string} [text] */
  function make(tag, className, text = '') {
    const el = doc.createElement(tag);
    el.className = className;
    el.textContent = text;
    if (tag === 'button') el.type = 'button';
    return el;
  }

  /** @param {string} text @param {() => void} act */
  function control(text, act) {
    const button = make('button', 'adv-log-fork', text);
    button.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); act(); };
    return button;
  }

  async function load() {
    const mine = shown;
    const answer = await request(ADDRESS);
    if (mine !== shown) return;
    saves = answer.saves;
    render();
  }

  /** @param {string} what @param {() => Promise<any>} job */
  async function change(what, job) {
    const mine = shown;
    problem = '';
    try {
      await job();
      if (mine === shown) await load();
    } catch (error) {
      if (mine === shown) problem = `${what}：${/** @type {Error} */ (error).message}`;
    }
  }

  async function save() {
    if (saving) return;
    if (isBusy()) { problem = BUSY; render(); return; }
    saving = true;
    render();
    await change('没有存好', () => store(getSession(), takePicture(), request));
    saving = false;
    render();
  }

  /** @param {any} item */
  async function remove(item) {
    await change('没有删掉', () => request(`${ADDRESS}/${item.id}`, { method: 'DELETE' }));
    render();
  }

  /** @param {any} item */
  function entry(item) {
    const el = make('div', 'adv-log-entry is-assistant');
    const header = make('div', 'adv-log-entry-header');
    const controls = make('div', 'adv-log-entry-controls');
    controls.appendChild(control('读档', () => onLoad(item.id)));
    let armed = false;
    const removal = control('删除', () => {
      if (armed) { remove(item); return; }
      armed = true;
      removal.textContent = '再点一次删除';
      setTimeout(() => { armed = false; removal.textContent = '删除'; }, ASK_AGAIN_MS);
    });
    controls.appendChild(removal);
    header.appendChild(make('span', 'adv-log-speaker', item.character_name || '角色'));
    header.appendChild(make('span', 'adv-log-hit-meta', formatSearchTimestamp(serverTimestamp(item.saved_at))));
    header.appendChild(controls);
    const body = make('div', 'adv-log-text-wrap');
    body.style.cssText = 'display:flex;gap:16px;align-items:center';
    if (item.picture) {
      const image = make('img', '');
      image.src = item.picture;
      image.alt = '';
      image.style.cssText = 'flex:none;width:min(240px,40%);aspect-ratio:16/9;object-fit:cover;object-position:50% 30%;border-radius:8px';
      body.appendChild(image);
    }
    const words = make('div', '');
    words.style.cssText = 'min-width:0';
    words.appendChild(make('div', 'adv-log-primary', item.last_line || '（没有文字）'));
    words.appendChild(make('div', 'adv-log-subtitle', `${item.title || '新对话'} · ${item.message_count} 条`));
    body.appendChild(words);
    el.appendChild(header);
    el.appendChild(body);
    return el;
  }

  function render() {
    if (!saves) return;
    const wanted = query.trim().toLocaleLowerCase();
    const found = saves.filter(item => `${item.character_name}\n${item.title}\n${item.last_line}`.toLocaleLowerCase().includes(wanted));
    countEl.hidden = saves.length === 0;
    countEl.textContent = wanted ? `匹配 ${found.length} / ${saves.length}` : `共 ${saves.length} 个`;
    const button = make('button', 'adv-log-more-btn', saving ? '正在存…' : '存下现在这一刻');
    button.disabled = saving;
    button.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); save(); };
    const parts = [button];
    if (problem) parts.push(make('div', 'adv-log-empty', problem));
    if (found.length) parts.push(...found.map(entry));
    else if (!problem) {
      parts.push(make('div', 'adv-log-empty', saves.length ? '存档里没有找到'
        : '还没有存档。存下现在这一刻，以后随时能回到这里，换一种说法接着聊'));
    }
    listEl.replaceChildren(...parts);
  }

  return {
    /** @param {string} text what is typed in the search box */
    async show(text) {
      query = text;
      if (saves) { render(); return; }
      const mine = ++shown;
      countEl.hidden = true;
      listEl.replaceChildren(make('div', 'adv-log-empty', '正在打开存档…'));
      try { await load(); } catch (error) {
        if (mine === shown) listEl.replaceChildren(make('div', 'adv-log-empty', `存档没有打开：${/** @type {Error} */ (error).message}`));
      }
    },
    /** The list is someone else's from here on. */
    hide() { shown += 1; saves = null; problem = ''; },
  };
}
