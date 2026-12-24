// @ts-check
/**
 * stage_music.js - Background music from the player's own files.
 *
 * It loops under the chat, can be different in each place, gets quieter while a voice plays, is silent while the microphone
 * listens, and stops on the home page and in a tab nobody looks at.
 */
import streamAudioController from '../audio_player.js';
import { getConsoleToken } from '../auth.js';
import { requestJson } from '../request.js';
import { isListening } from '../voice.js';

export const MUSIC_STORAGE_KEY = 'g2v.music.v1';
/** Every track, one after the other. */
export const ALL_TRACKS = '*';
export const MUSIC_LEVELS = /** @type {const} */ ([['low', '轻', 0.12], ['mid', '中', 0.25], ['high', '响', 0.5]]);
const UNDER_VOICE = 0.4;
const TICK_MS = 100;
/** From silence to full in about a second. */
const STEP = 0.05;

/**
 * An address the player can open, for when an access token is needed: an <audio> cannot send one.
 * @param {string} url
 */
async function fetchTrack(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return URL.createObjectURL(await response.blob());
}

/** @typedef {{ name: string, title: string, url: string }} Track */

/** @returns {Storage | null} */
function browserStorage() {
  try { return globalThis.localStorage || null; } catch { return null; }
}

/**
 * @param {{
 *   doc?: any,
 *   voice?: { isPlaying: boolean },
 *   listening?: () => boolean,
 *   atHome?: () => boolean,
 *   getPlace?: () => { id: string, name: string } | null,
 *   createAudio?: () => any,
 *   request?: typeof requestJson,
 *   needsToken?: () => boolean,
 *   openTrack?: (url: string) => Promise<string>,
 *   storage?: Pick<Storage, 'getItem' | 'setItem'> | null,
 *   every?: (run: () => void, ms: number) => () => void,
 * }} [options]
 */
export function createStageMusic({
  doc = globalThis.document,
  voice = streamAudioController,
  listening = isListening,
  atHome = () => false,
  getPlace = () => null,
  createAudio = () => new Audio(),
  request = requestJson,
  needsToken = () => Boolean(getConsoleToken()),
  openTrack = fetchTrack,
  storage = browserStorage(),
  every = (run, ms) => { const timer = setInterval(run, ms); return () => clearInterval(timer); },
} = {}) {
  let choice = '', level = 'mid';
  /** What plays in the places that have music of their own; elsewhere it is `choice`. @type {Map<string, string>} */
  const places = new Map();
  /** @type {Track[]} */
  let tracks = [];
  /** @type {any} */
  let player = null;
  let volume = 0;
  /** The track in the player. */
  let current = '';
  /** The track is still being fetched. */
  let loading = false;
  /** The fetched file in the player. */
  let blobUrl = '';
  let latest = 0;
  /** @type {(() => void) | null} */
  let stopTicking = null;
  // The browser refuses sound before the first click or key press.
  let blocked = false;
  /** Tracks that would not play, by name; they are tried again after the next choice. */
  const broken = new Set();
  let destroyed = false;

  try {
    const saved = JSON.parse(storage?.getItem(MUSIC_STORAGE_KEY) || '{}');
    if (typeof saved?.track === 'string') choice = saved.track;
    if (MUSIC_LEVELS.some(([id]) => id === saved?.level)) level = saved.level;
    for (const [place, track] of Object.entries(saved?.places || {})) if (typeof track === 'string') places.set(place, track);
  } catch { /* starts without music */ }

  function save() {
    try { storage?.setItem(MUSIC_STORAGE_KEY, JSON.stringify({ track: choice, level, places: Object.fromEntries(places) })); } catch { /* until the page closes */ }
  }

  const here = () => places.get(getPlace()?.id || '') ?? choice;

  function targetVolume() {
    if (listening() || wanted()?.name !== current) return 0;
    const full = MUSIC_LEVELS.find(([id]) => id === level)?.[2] ?? 0.25;
    return voice.isPlaying ? full * UNDER_VOICE : full;
  }

  /** @param {number} value */
  function setVolume(value) {
    volume = value;
    player.volume = value;
    player.muted = value === 0; // iPhones keep their own volume, but do go silent.
  }

  function tick() {
    if (!player || !current) {
      if (wanted()) put(wanted()); // Silence at the last place, music at this one.
      return;
    }
    if (atHome() || doc?.visibilityState === 'hidden') {
      if (!player.paused) player.pause();
      return;
    }
    if (loading) return;
    if (player.paused && !blocked) start();
    setLoop(); // One place repeats this track, the next may go on from it.
    const target = targetVolume();
    // Quieter at once enough not to cover the first word, louder again slowly.
    const step = target < volume ? STEP * 2 : STEP / 2;
    setVolume(Math.abs(target - volume) <= step ? target : volume + Math.sign(target - volume) * step);
    // The story moved to a place with other music: it starts once this one has faded out.
    if (volume === 0 && wanted()?.name !== current) put(wanted());
  }

  function start() {
    Promise.resolve(player?.play()).catch((/** @type {any} */ error) => {
      if (error?.name === 'NotAllowedError') blocked = true;
    });
  }

  const unblock = () => { if (blocked) { blocked = false; tick(); } };
  for (const type of ['pointerup', 'keydown']) doc?.addEventListener?.(type, unblock, true);

  /** @param {Track | undefined} track */
  function put(track) {
    current = track?.name || '';
    const mine = ++latest;
    loading = false;
    if (track || places.size) stopTicking ||= every(tick, TICK_MS);
    else { stopTicking?.(); stopTicking = null; }
    if (!track) { player?.pause(); return; }
    if (!player) {
      player = createAudio();
      player.addEventListener('ended', next);
      player.addEventListener('error', fail);
    }
    setLoop();
    setVolume(0);
    if (!needsToken()) { play(track.url); return; }
    player.pause();
    loading = true;
    openTrack(track.url).then(address => {
      if (mine !== latest) { URL.revokeObjectURL(address); return; }
      play(address);
      blobUrl = address;
    }, () => { if (mine === latest) fail(); });
  }

  /** @param {string} address */
  function play(address) {
    loading = false;
    player.src = address;
    if (blobUrl) URL.revokeObjectURL(blobUrl);
    blobUrl = '';
    tick();
  }

  function fail() {
    broken.add(current);
    put(wanted());
  }

  function next() {
    const at = tracks.findIndex(track => track.name === current) + 1;
    put([...tracks.slice(at), ...tracks.slice(0, at)].find(track => !broken.has(track.name)));
  }

  function setLoop() { player.loop = here() !== ALL_TRACKS || tracks.length === 1; }

  /** The track that belongs on now. */
  function wanted() {
    const pick = here();
    const playable = tracks.filter(track => !broken.has(track.name));
    if (pick !== ALL_TRACKS) return playable.find(track => track.name === pick);
    return playable.find(track => track.name === current) || playable[0];
  }

  /** Makes the player match the choice and the list at once. */
  function sync() {
    const track = wanted();
    if ((track?.name || '') !== current || !stopTicking) put(track);
    else if (player) setLoop();
  }

  async function load() {
    const answer = await request('/api/music');
    if (destroyed) return tracks;
    tracks = Array.isArray(answer?.tracks) ? answer.tracks : [];
    sync();
    return tracks;
  }

  /** @param {string} track a track's name, ALL_TRACKS, or '' for no music */
  function choose(track) {
    const place = getPlace()?.id || '';
    if (places.has(place)) places.set(place, track); else choice = track;
    broken.clear();
    save();
    sync();
  }

  if (choice || places.size) load().catch(() => {}); // The panel asks again when it opens.

  return {
    load,
    choose,
    get tracks() { return tracks; },
    /** What was chosen for where the story is now. */
    get choice() { const pick = here(); return pick === ALL_TRACKS || tracks.some(track => track.name === pick) ? pick : ''; },
    get place() { return getPlace(); },
    get onlyHere() { return places.has(getPlace()?.id || ''); },
    /** Gives this place music of its own, at first what plays now, or takes it away. @param {boolean} on */
    setOnlyHere(on) {
      const place = getPlace()?.id;
      if (!place) return;
      if (on) places.set(place, here()); else places.delete(place);
      broken.clear();
      save();
      sync();
    },
    get level() { return level; },
    /** @param {string} value */
    setLevel(value) { level = value; save(); tick(); },
    /** Adds files and plays them. @param {File[]} files */
    async add(files) {
      const added = [];
      try {
        for (const file of files) {
          added.push((await request(`/api/music/${encodeURIComponent(file.name)}`, {
            method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: file,
          }, { timeoutMs: 300000 })).name);
        }
      } finally {
        await load();
        if (added.length) choose(added.length > 1 ? ALL_TRACKS : added[0]);
      }
    },
    /** @param {string} name */
    async remove(name) {
      // Windows does not delete a file that is still being sent to the player.
      for (const [place, track] of places) if (track === name) places.delete(place);
      save();
      if (current === name) { put(undefined); player.removeAttribute('src'); player.load(); }
      try { await request(`/api/music/${encodeURIComponent(name)}`, { method: 'DELETE' }); } finally { await load(); }
    },
    destroy() {
      destroyed = true;
      put(undefined);
      for (const type of ['pointerup', 'keydown']) doc?.removeEventListener?.(type, unblock, true);
    },
  };
}

/**
 * The rows of buttons the 「背景」 panel is made of.
 * @param {any} doc
 */
export function createPanelRows(doc) {
  /** @param {string} label */
  const section = label => {
    const element = doc.createElement('section');
    element.className = 'adv-bg-section';
    const title = doc.createElement('h3');
    title.className = 'adv-bg-section-title';
    title.textContent = label;
    const row = doc.createElement('div');
    row.className = 'adv-bg-times';
    row.setAttribute('role', 'group');
    row.setAttribute('aria-label', label);
    element.appendChild(title);
    element.appendChild(row);
    return { element, row };
  };
  /** @param {string} label @param {() => void} run @param {boolean} [on] whether it is the chosen one of its row */
  function button(label, run, on) {
    const node = doc.createElement('button');
    node.type = 'button';
    node.className = 'adv-bg-time';
    node.textContent = label;
    if (on !== undefined) {
      node.setAttribute('aria-pressed', String(on));
      node.classList.toggle('is-selected', on);
    }
    node.onclick = () => run();
    return node;
  }

  /** @param {any} node the row whose button had focus keeps it on the same place */
  function fill(node, buttons) {
    const at = [...node.children].indexOf(doc.activeElement);
    node.replaceChildren(...buttons);
    if (at >= 0) node.children[Math.min(at, node.children.length - 1)]?.focus?.();
  }

  return { section, button, fill };
}

/**
 * The music part of the 「背景」 panel, made of the panel's own kinds of buttons.
 * @param {any} doc
 * @param {ReturnType<typeof createStageMusic>} music
 */
export function createMusicSection(doc, music) {
  const { section, button: plainButton, fill } = createPanelRows(doc);
  const { element, row: list } = section('音乐');
  const { element: scope, row: where } = section('这首音乐用在');
  const { element: volume, row: tools } = section('音乐音量');
  const note = doc.createElement('p');
  note.className = 'adv-bg-hint';
  note.setAttribute('role', 'status');
  const input = doc.createElement('input');
  input.type = 'file';
  input.accept = 'audio/*,.mp3,.ogg,.opus,.m4a,.flac,.wav';
  input.multiple = true;
  input.hidden = true;
  element.appendChild(input);

  let busy = false;
  /** @type {typeof plainButton} */
  const button = (label, run, on) => Object.assign(plainButton(label, run, on), { disabled: busy });

  function render(message = '') {
    const { tracks, choice, level } = music;
    /** @param {string} track */
    const pick = track => () => { music.choose(track); render(); };
    fill(list, [
      ...(tracks.length ? [button('不放', pick(''), !choice)] : []),
      ...(tracks.length > 1 ? [button('轮流放', pick(ALL_TRACKS), choice === ALL_TRACKS)] : []),
      ...tracks.map(track => button(track.title, pick(track.name), choice === track.name)),
      button('＋ 添加音乐', () => input.click()),
      note,
    ]);
    const chosen = tracks.find(track => track.name === choice);
    fill(tools, [
      ...MUSIC_LEVELS.map(([id, label]) => button(label, () => { music.setLevel(id); render(); }, level === id)),
      ...(chosen ? [button(`移除「${chosen.title}」`, () => work(() => music.remove(chosen.name)))] : []),
    ]);
    volume.hidden = !choice;
    const { place, onlyHere } = music;
    fill(where, place ? [
      button('所有地方', () => { music.setOnlyHere(false); render(); }, !onlyHere),
      button(`只在「${place.name}」`, () => { music.setOnlyHere(true); render(); }, onlyHere),
    ] : []);
    scope.hidden = !place || !tracks.length || (!choice && !onlyHere);
    note.textContent = message || (tracks.length ? '' : '选电脑或手机里的音乐文件，聊天时会循环播放，角色说话时自动调低。');
    note.hidden = !note.textContent;
  }

  /** @param {() => Promise<any>} job @param {string} [message] */
  async function work(job, message) {
    busy = true;
    render(message);
    let failure = '';
    try { await job(); } catch (error) { failure = /** @type {Error} */ (error).message; }
    busy = false;
    render(failure);
  }

  input.onchange = () => {
    const files = [...(input.files || [])];
    input.value = '';
    if (files.length) work(() => music.add(files), '正在添加…');
  };

  return {
    /** The stage may show another place. */
    refresh() { if (!busy) render(); },
    elements: [element, scope, volume],
    /** The panel opened. */
    open() {
      render();
      music.load().then(() => { if (!busy) render(); }, error => render(`音乐列表没有读到：${error.message}`));
    },
  };
}
