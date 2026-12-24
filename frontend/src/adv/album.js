// @ts-check
/** album.js - 「相册」 inside the LOG: every 「留影」, the newest first. */
import { requestJson } from '../request.js';
import { formatSearchTimestamp } from './backlog_global_search.js';
import { showStoredPicture } from './picture_pick.js';

const ADDRESS = '/api/album';
const ASK_AGAIN_MS = 4000;

/** @param {{ doc: any, listEl: any, countEl: any, request?: typeof requestJson }} options */
export function createAlbumView({ doc, listEl, countEl, request = requestJson }) {
  let shown = 0;
  let query = '';

  /** @param {string} tag @param {string} className @param {string} [text] */
  function make(tag, className, text = '') {
    const el = doc.createElement(tag);
    el.className = className;
    el.textContent = text;
    return el;
  }

  /** @param {string} text */
  const say = text => listEl.replaceChildren(make('div', 'adv-log-empty', text));

  /** @param {{ name: string, taken_at: number }} photo */
  function card({ name, taken_at }) {
    const time = formatSearchTimestamp(taken_at);
    const el = make('figure', '');
    el.style.cssText = 'margin:0;min-width:0';
    const link = make('a', '');
    link.target = '_blank';
    link.rel = 'noopener';
    const image = make('img', '');
    image.alt = `${time} 的留影，点开看大图`;
    image.loading = 'lazy';
    image.style.cssText = 'display:block;width:100%;aspect-ratio:16/9;object-fit:cover;object-position:50% 30%;border-radius:8px;background:#0004';
    showStoredPicture(image, name, { folder: 'album', link, onGone: () => el.remove() });
    link.appendChild(image);
    const foot = make('figcaption', '');
    foot.style.cssText = 'display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:4px';
    foot.appendChild(make('span', 'adv-log-hit-meta', time));
    const removal = make('button', 'adv-log-fork', '删除');
    removal.type = 'button';
    let armed = false;
    removal.onclick = async (/** @type {Event} */ event) => {
      event.stopPropagation();
      if (!armed) {
        armed = true;
        removal.textContent = '再点一次删除';
        setTimeout(() => { armed = false; removal.textContent = '删除'; }, ASK_AGAIN_MS);
        return;
      }
      const mine = shown;
      try { await request(`${ADDRESS}/${name}`, { method: 'DELETE' }); if (mine === shown) await load(); } catch (error) {
        removal.textContent = `没有删掉：${/** @type {Error} */ (error).message}`;
      }
    };
    foot.appendChild(removal);
    el.appendChild(link);
    el.appendChild(foot);
    return el;
  }

  async function load() {
    const mine = ++shown;
    try {
      const { photos } = await request(ADDRESS);
      if (mine !== shown) return;
      const found = photos.filter((/** @type {any} */ photo) => formatSearchTimestamp(photo.taken_at).includes(query));
      countEl.hidden = !photos.length;
      countEl.textContent = query ? `匹配 ${found.length} / ${photos.length}` : `共 ${photos.length} 张`;
      if (!found.length) { say(photos.length ? '这一天没有留影' : '还没有照片。聊到喜欢的一幕时，点画面左上角的「留影」，照片会留在这里'); return; }
      const grid = make('div', '');
      grid.style.cssText = 'display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:16px;padding:12px 0';
      grid.replaceChildren(...found.map(card));
      listEl.replaceChildren(grid);
    } catch (error) {
      if (mine === shown) say(`相册没有打开：${/** @type {Error} */ (error).message}`);
    }
  }

  return {
    /** @param {string} text what is typed in the search box: part of the date */
    show(text) { query = text.trim(); return load(); },
    /** The list is someone else's from here on. */
    hide() { shown += 1; },
  };
}
