// @ts-check
/** diary.js - 「日记」 inside the LOG: what the character of this chat wrote about the days of chatting. */
import { requestJson } from '../request.js';
import { showStoredPicture } from './picture_pick.js';
import { voiceChoices } from '../controllers/line_audio_recovery.js';

const ADDRESS = '/api/diary';
// As the server keeps it.
const MAX_RECAP_CHARS = 700;
const ASK_AGAIN_MS = 4000;
const JSON_BODY = { 'Content-Type': 'application/json' };

/** @param {string} day `YYYY-MM-DD` @param {string} [today] @returns {string} */
export function dayLabel(day, today) {
  const [year, month, date] = day.split('-').map(Number);
  if (day === today) return '今天';
  return `${today?.startsWith(`${year}-`) ? '' : `${year}年`}${month}月${date}日`;
}

/**
 * @param {{
 *   doc: any, listEl: any, countEl: any, getSession: () => any, request?: typeof requestJson,
 *   voiceEnabled?: () => boolean, replay?: { state: any, stop: () => void, audio: any },
 * }} options `replay`: the LOG's one voice at a time.
 */
export function createDiaryView({ doc, listEl, countEl, getSession, request = requestJson, voiceEnabled = () => false, replay }) {
  let shown = 0;
  let query = '';
  /** Whose diary is being written; it goes on when the player looks elsewhere. @type {string | null} */
  let writing = null;
  let problem = '';
  /** @type {any} */
  let diary = null;
  /** What the player is making of the recap, while it is being changed. @type {string | null} */
  let recapDraft = null;
  /** The entry being read aloud. @type {{ day: string, sequence: number, speaking: boolean } | null} */
  let reading = null;
  /** Voices made for an entry, so that hearing it again starts at once. @type {Map<string, Promise<any[]>[]>} */
  const voices = new Map();

  /** @param {string} tag @param {string} className @param {string} [text] */
  function make(tag, className, text = '') {
    const el = doc.createElement(tag);
    el.className = className;
    el.textContent = text;
    if (tag === 'button') el.type = 'button';
    return el;
  }

  /** @param {string} text */
  function notice(text) { listEl.replaceChildren(make('div', 'adv-log-empty', text)); }

  /** A button that throws an entry away acts on the second click. @param {string} text @param {string} again @param {() => void} act */
  function carefulButton(text, again, act) {
    const button = make('button', 'adv-log-fork', text);
    let armed = false;
    button.onclick = (/** @type {Event} */ event) => {
      event.stopPropagation();
      if (armed) { act(); return; }
      armed = true;
      button.textContent = again;
      setTimeout(() => { armed = false; button.textContent = text; }, ASK_AGAIN_MS);
    };
    return button;
  }

  const where = () => {
    const session = getSession();
    return {
      session_id: String(session?.id || ''), voice_profile_id: session?.settings?.voiceProfileId || null,
      utc_offset_minutes: 0 - new Date().getTimezoneOffset(),
    };
  };
  const whose = () => { const at = where(); return `${at.session_id}|${at.voice_profile_id}`; };

  async function load() {
    const mine = shown, at = where();
    const asked = new URLSearchParams({ session_id: at.session_id, utc_offset_minutes: String(at.utc_offset_minutes) });
    if (at.voice_profile_id) asked.set('voice_profile_id', String(at.voice_profile_id));
    const answer = await request(`${ADDRESS}?${asked}`);
    if (mine !== shown) return;
    diary = answer;
    render();
  }

  async function write() {
    if (writing) return;
    const owner = whose();
    writing = owner;
    problem = '';
    if (diary) render();
    try {
      await request(ADDRESS, { method: 'POST', headers: JSON_BODY, body: JSON.stringify(where()) }, { timeoutMs: 90_000 });
    } catch (error) {
      if (owner === whose()) problem = /** @type {Error} */ (error).message;
    }
    writing = null;
    if (diary) await load().catch(() => render());
  }

  const stillReading = () => reading && reading.sequence === replay?.state.replaySequence;

  /** @param {any} item */
  async function read(item) {
    if (!replay) return;
    const again = stillReading() && reading?.day === item.day;
    replay.stop();
    problem = '';
    reading = again ? null : { day: item.day, sequence: replay.state.replaySequence, speaking: false };
    const mine = reading;
    render();
    if (!mine) return;
    const at = where(), profileId = diary.voice_profile_id, settings = getSession()?.settings || {};
    const on = () => mine === reading && stillReading();
    try {
      const { lines } = await request(`${ADDRESS}/${profileId}/${item.day}/reading`, { method: 'POST' }, { timeoutMs: 90_000 });
      // The first sentence tells which language it is read in.
      const key = `${profileId}|${item.day}|${item.written_at}|${lines[0]?.ja}`;
      const made = voices.get(key) || [];
      voices.set(key, made);
      /** @param {number} place */
      const voice = place => {
        made[place] ||= request('/api/voice/regenerate-line', { method: 'POST', headers: JSON_BODY, body: JSON.stringify({
          session_id: at.session_id, line_index: place, text: lines[place].ja, voice_profile_id: profileId,
          emotion: lines[place].emotion, ...voiceChoices(settings),
        }) }, { timeoutMs: 600_000 }).then(done => done.audio.chunks);
        // One that failed is made again next time.
        made[place].catch(() => { delete made[place]; });
        return made[place];
      };
      for (let place = 0; place < lines.length && on(); place += 1) {
        const chunks = await voice(place);
        if (!on()) return;
        if (!mine.speaking) { mine.speaking = true; render(); }
        // The next sentence is made while this one is heard.
        if (place + 1 < lines.length) voice(place + 1);
        if (await replay.audio?.playLine?.(0, chunks, { msgId: 'diary' }) === 'failed' && on()) throw new Error('这句没有播出来，再点一次试试');
      }
    } catch (error) {
      if (on()) problem = `没有念成：${/** @type {Error} */ (error).message}`;
    }
    if (mine === reading) { reading = null; render(); }
  }

  /** @param {any} item */
  async function remove(item) {
    problem = '';
    try {
      await request(`${ADDRESS}/${diary.voice_profile_id}/${item.day}`, { method: 'DELETE' });
    } catch (error) { problem = `没有删掉：${/** @type {Error} */ (error).message}`; }
    if (diary) await load().catch(() => render());
  }

  /** What the player showed that day; a tap opens one on its own. @param {string[]} names */
  function pictures(names) {
    const row = make('div', 'adv-diary-pictures');
    row.style.cssText = 'display:flex;flex-wrap:wrap;gap:8px;margin-top:10px';
    for (const name of names) {
      const link = make('a', '');
      link.target = '_blank';
      link.rel = 'noopener';
      const image = make('img', '');
      image.alt = '那天给对方看的照片';
      image.style.cssText = 'display:block;height:110px;max-width:100%;object-fit:cover;border-radius:8px';
      showStoredPicture(image, name, { link, onGone: () => link.remove() });
      link.appendChild(image);
      row.appendChild(link);
    }
    return row;
  }

  /** @param {any} item */
  function entry(item) {
    const el = make('div', 'adv-log-entry is-assistant');
    const header = make('div', 'adv-log-entry-header');
    const controls = make('div', 'adv-log-entry-controls');
    if (voiceEnabled()) {
      const mine = stillReading() && reading?.day === item.day;
      const voice = make('button', `adv-log-replay-btn${mine ? ' is-playing' : ''}`, !mine ? '念给我听' : reading?.speaking ? '停下' : '正在准备…');
      voice.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); read(item); };
      controls.appendChild(voice);
    }
    if (item.day === diary.last_day && !writing) {
      const stale = diary.writable_day === item.day;
      controls.appendChild(carefulButton(stale ? '后来又聊了，重写' : '重写', '再点一次，换掉这篇', write));
    }
    if (!writing) controls.appendChild(carefulButton('删除', '再点一次删除', () => remove(item)));
    header.appendChild(make('span', 'adv-log-speaker', dayLabel(item.day, diary.today)));
    header.appendChild(controls);
    const texts = make('div', 'adv-log-text-wrap');
    texts.appendChild(make('div', 'adv-log-primary', item.text.replaceAll('\n', '\n\n')));
    if (item.pictures?.length) texts.appendChild(pictures(item.pictures));
    el.appendChild(header);
    el.appendChild(texts);
    return el;
  }

  async function saveRecap() {
    const mine = shown, text = String(recapDraft ?? '').trim();
    problem = '';
    try {
      const { recap } = await request(`${ADDRESS}/recap`, { method: 'PUT', headers: JSON_BODY, body: JSON.stringify({ session_id: where().session_id, text }) });
      if (mine !== shown) return;
      diary.recap = recap;
      recapDraft = null;
    } catch (error) {
      if (mine !== shown) return;
      problem = `前情提要没有存好：${/** @type {Error} */ (error).message}`;
    }
    render();
  }

  /** What the character remembers of the part of this chat it no longer reads word by word. */
  function recapEntry() {
    const el = make('div', 'adv-log-entry is-assistant');
    const header = make('div', 'adv-log-entry-header');
    const controls = make('div', 'adv-log-entry-controls');
    /** @param {string} text @param {() => void} act */
    const control = (text, act) => {
      const button = make('button', 'adv-log-fork', text);
      button.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); act(); };
      controls.appendChild(button);
    };
    const texts = make('div', 'adv-log-text-wrap');
    if (recapDraft === null) {
      control('修改', () => { recapDraft = diary.recap; render(); listEl.querySelector('textarea')?.focus?.(); });
      texts.appendChild(make('div', 'adv-log-primary', diary.recap));
    } else {
      control('保存', saveRecap);
      control('取消', () => { recapDraft = null; problem = ''; render(); });
      const box = make('textarea', 'adv-log-primary');
      box.value = recapDraft;
      box.maxLength = MAX_RECAP_CHARS;
      box.rows = 7;
      box.setAttribute('aria-label', '前情提要');
      box.style.cssText = 'width:100%;box-sizing:border-box;padding:10px;border:1px solid rgba(255,255,255,.24);border-radius:8px;background:none;font-family:inherit;resize:vertical;user-select:text';
      box.addEventListener('input', () => { recapDraft = box.value; });
      box.addEventListener('keydown', (/** @type {Event} */ event) => event.stopPropagation());
      texts.appendChild(box);
    }
    header.appendChild(make('span', 'adv-log-speaker', '这段聊天的前情提要'));
    header.appendChild(controls);
    el.appendChild(header);
    el.appendChild(texts);
    return el;
  }

  function render() {
    if (!diary) return;
    const name = diary.character_name || '角色';
    const entries = diary.entries;
    const wanted = query.trim().toLocaleLowerCase();
    const found = entries.filter((/** @type {any} */ item) => `${dayLabel(item.day, diary.today)}\n${item.text}`.toLocaleLowerCase().includes(wanted));
    countEl.hidden = entries.length === 0;
    countEl.textContent = wanted ? `匹配 ${found.length} / ${entries.length}` : `共 ${entries.length} 篇`;
    const parts = [];
    const busy = writing === whose();
    if (busy || (diary.last_day && !entries.some((/** @type {any} */ item) => item.day === diary.last_day))) {
      const day = diary.last_day;
      const button = make('button', 'adv-log-more-btn', busy ? `${name}正在写日记…` : `请${name}写${dayLabel(day, diary.today)}的日记`);
      button.disabled = Boolean(writing);
      button.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); write(); };
      parts.push(button);
    }
    if (diary.recap && !wanted) parts.push(recapEntry());
    if (problem) parts.push(make('div', 'adv-log-empty', problem));
    if (found.length) parts.push(...found.map(entry));
    else if (!problem && !busy) {
      parts.push(make('div', 'adv-log-empty', entries.length ? '日记里没有找到'
        : diary.last_day ? `${name}还没有写过日记。写好的会一直留在这里` : `和${name}聊过天以后，可以请${name}写一篇当天的日记`));
    }
    listEl.replaceChildren(...parts);
  }

  return {
    /** @param {string} text what is typed in the search box */
    async show(text) {
      query = text;
      if (diary) { render(); return; }
      const mine = ++shown;
      countEl.hidden = true;
      notice('正在打开日记…');
      try { await load(); } catch (error) {
        if (mine === shown) notice(`日记没有打开：${/** @type {Error} */ (error).message}`);
      }
    },
    /** The list is someone else's from here on; an entry being written is still kept by the server. */
    hide() {
      if (stillReading()) replay?.stop();
      shown += 1; diary = null; problem = ''; reading = null; recapDraft = null;
    },
  };
}
