// @ts-check
/**
 * background.js - ADV stage background.
 *
 * Draws the selected artwork (day / evening / night variant) on the stage
 * background layer, crossfading between two persistent <img> buffers, or keeps
 * the CSS gradient sky when nothing is selected or nothing could be loaded.
 */

export const BG_TIME_CHOICES = ['auto', 'day', 'evening', 'night'];

// A missing variant is replaced by the next closest light level.
const FALLBACK_ORDER = {
  day: ['day', 'evening', 'night'],
  evening: ['evening', 'day', 'night'],
  night: ['night', 'evening', 'day'],
};

const AUTO_CHECK_MS = 60000;

export function timeOfDay(date) {
  const hour = typeof date?.getHours === 'function' ? date.getHours() : NaN;
  if (!Number.isInteger(hour) || hour < 0 || hour > 23) return 'day';
  if (hour >= 6 && hour <= 15) return 'day';
  if (hour >= 16 && hour <= 18) return 'evening';
  return 'night';
}

export function resolveVariant(background, time) {
  const variants = background?.variants;
  if (!variants || typeof variants !== 'object') return null;
  for (const name of FALLBACK_ORDER[time] || FALLBACK_ORDER.day) {
    const url = variants[name];
    if (typeof url === 'string' && url) return { time: name, url };
  }
  return null;
}

// Stored advBackground values: '' follows the character's work, 'none' is the plain sky,
// anything else is a global "<work>/<id>" key.
export const BG_AUTO = '';
export const BG_NONE = 'none';

/**
 * True when the session's background setting is in auto mode (not manually pinned
 * to a specific background key or disabled with 'none').
 * @param {string | null | undefined} stored
 * @returns {boolean}
 */
export function isAutoBackgroundSelection(stored) {
  return stored == null || stored === BG_AUTO || stored === 'auto';
}

/**
 * Resolves a line's `act.scene` token against the loaded background list.
 * Accepts an exact "<work>/<id>" key or an unambiguous bare "<id>" (preferring
 * the active character's work). Returns '' when unknown or ambiguous.
 * @param {unknown} scene
 * @param {{ list?: any[], work?: string | null }} [options]
 * @returns {string}
 */
export function resolveSceneBackgroundKey(scene, { list, work } = {}) {
  if (typeof scene !== 'string') return '';
  const trimmed = scene.trim();
  if (!trimmed || trimmed === BG_NONE || trimmed === 'auto') return '';
  const items = Array.isArray(list) ? list : [];
  if (!items.length) return '';
  const byKey = items.find(item => item?.key === trimmed);
  if (byKey && typeof byKey.key === 'string') return byKey.key;
  if (!trimmed.includes('/')) {
    if (work) {
      const own = items.find(item => item?.work === work && item?.id === trimmed && typeof item.key === 'string');
      if (own) return own.key;
    }
    const matches = items.filter(item => item?.id === trimmed && typeof item.key === 'string');
    if (matches.length === 1) return matches[0].key;
  }
  return '';
}

// The key the stage shows for a stored value; '' (the sky) when nothing fits.
/**
 * @param {string} stored
 * @param {{ list?: any[], works?: any[], work?: string | null }} [options]
 */
export function effectiveBackgroundKey(stored, { list, works, work } = {}) {
  if (stored === BG_NONE) return '';
  const items = Array.isArray(list) ? list : [];
  // Bare ids saved before per-work packs fall back to auto, like an empty value. So does a key
  // the loaded list no longer has (its background was deleted or renamed on disk).
  if (typeof stored === 'string' && stored.includes('/') &&
    (!items.length || items.some(item => item?.key === stored))) return stored;
  // With no artwork of the player's own, any character stands in front of the one that comes with the app.
  if (items.length && items.every(item => item?.bundled)) return items[0].key;
  if (!work) return '';
  const declared = (Array.isArray(works) ? works : []).find(entry => entry?.id === work)?.default;
  if (typeof declared === 'string' && items.some(item => item?.key === declared)) return declared;
  return items.find(item => item?.work === work && typeof item.key === 'string')?.key || '';
}

// The image a thumbnail of a background key shows: its chosen time, or the clock's for auto.
export function selectionUrl(list, value, now = new Date()) {
  const { id, time } = normalizeBackgroundSelection(value);
  const found = id && Array.isArray(list) ? list.find(item => item?.key === id) : null;
  return resolveVariant(found, time === 'auto' ? timeOfDay(now) : time)?.url || '';
}

function validTime(time) {
  return BG_TIME_CHOICES.includes(time) ? time : 'auto';
}

// A missing or malformed stored value falls back to the defaults: no artwork,
// and the day part follows the clock.
export function normalizeBackgroundSelection(value) {
  const raw = value || {};
  return { id: typeof raw.id === 'string' ? raw.id : '', time: validTime(raw.time) };
}

/**
 * @param {object} [options]
 * @param {HTMLElement} [options.layer] stage background layer
 * @param {() => Date} [options.now]
 * @param {(fn: () => void, ms: number) => any} [options.setTimer]
 * @param {(id: any) => void} [options.clearTimer]
 * @param {(query: string) => any} [options.matchMedia]
 * @param {any} [options.ImageClass]
 * @param {Document} [options.documentObj]
 * @param {{ usable: boolean, travel: (swap: () => void) => any }} [options.curtain] covers the stage while the story moves elsewhere
 * @param {() => void} [options.onLoadFailed] called when an artwork image fails to load
 * @returns {{ setList: (list: any[]) => void, setSelection: (s: { id?: string, time?: string }, options?: { keepOnError?: boolean, travel?: boolean }) => void, destroy: () => void }}
 */
export function createBackgroundView({
  layer,
  now = () => new Date(),
  setTimer = (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimer = id => globalThis.clearTimeout(id),
  matchMedia = query => globalThis.matchMedia?.(query),
  ImageClass = globalThis.Image,
  documentObj,
  curtain,
  onLoadFailed,
} = {}) {
  const doc = documentObj || layer?.ownerDocument || globalThis.document;

  const sky = doc.createElement('div');
  sky.className = 'adv-bg-sky';
  sky.setAttribute('aria-hidden', 'true');
  sky.dataset.time = timeOfDay(now());
  layer?.appendChild(sky);

  const buffers = [];
  for (let index = 0; index < 2; index++) {
    const image = typeof ImageClass === 'function' ? new ImageClass() : doc.createElement('img');
    image.className = 'adv-bg-image';
    image.setAttribute?.('alt', '');
    image.setAttribute?.('aria-hidden', 'true');
    image.classList.add('is-hidden');
    buffers.push(image);
    layer?.appendChild(image);
  }

  let backgrounds = new Map();
  let selection = { id: '', time: 'auto' };
  let front = -1;
  let shownUrl = null;
  /** @type {string | null} */
  let pendingUrl = null;
  // A failed decode keeps the shown artwork, unless it belongs to another session.
  let keepOnError = true;
  let request = 0;
  let timer = null;
  let destroyed = false;
  const preloaded = new Map();
  let preloadedFor = null;

  function preloadVariants() {
    const variants = backgrounds.get(selection.id)?.variants;
    if (!variants) return;
    const urls = new Set(Object.values(variants).filter(url => typeof url === 'string' && url));
    // Hold decoded variants for the chosen background only, so browsing the panel
    // does not pin every full-size image in memory.
    for (const [url, image] of preloaded) {
      if (preloadedFor !== selection.id || !urls.has(url)) {
        release(image);
        preloaded.delete(url);
      }
    }
    preloadedFor = selection.id;
    for (const url of urls) {
      if (preloaded.has(url)) continue;
      const image = typeof ImageClass === 'function' ? new ImageClass() : doc.createElement('img');
      preloaded.set(url, image);
      image.src = url;
      // Warm the HTTP and decode caches; failure must not interrupt playback.
      try { image.decode?.().catch(() => {}); } catch { /* unsupported decode */ }
    }
  }

  const reducedMotion = () => Boolean(matchMedia?.('(prefers-reduced-motion: reduce)')?.matches);

  function release(image) {
    image.onload = null;
    image.onerror = null;
    image.classList.remove('is-visible', 'is-instant');
    image.classList.add('is-hidden');
    if (image.removeAttribute) image.removeAttribute('src');
    else image.src = '';
  }

  function part() {
    return selection.time === 'auto' ? timeOfDay(now()) : selection.time;
  }

  function target() {
    const background = selection.id ? backgrounds.get(selection.id) : null;
    return background ? resolveVariant(background, part()) : null;
  }

  function showSky() {
    ++request;
    pendingUrl = null;
    const instant = reducedMotion();
    for (const image of buffers) {
      image.classList.toggle('is-instant', instant);
      image.classList.remove('is-visible');
      image.classList.add('is-hidden');
    }
    front = -1;
    shownUrl = null;
  }

  function show(url, travel) {
    const token = ++request;
    pendingUrl = url;
    const backIndex = front === 0 ? 1 : 0;
    const incoming = buffers[backIndex];
    const outgoing = front >= 0 ? buffers[front] : null;
    incoming.classList.remove('is-visible', 'is-instant');
    incoming.src = url;
    const settle = ok => {
      // A newer selection owns the buffers; an aborted decode must not touch them.
      if (destroyed || token !== request) return;
      if (!ok) {
        pendingUrl = null;
        release(incoming);
        if (!keepOnError) showSky();
        onLoadFailed?.();
        return;
      }
      if (travel && curtain?.usable && !reducedMotion()) curtain.travel(() => commit(true));
      else commit(reducedMotion());
    };
    const commit = instant => {
      if (destroyed || token !== request) return;
      pendingUrl = null;
      incoming.classList.toggle('is-instant', instant);
      layer?.appendChild(incoming);
      incoming.classList.remove('is-hidden');
      incoming.classList.add('is-visible');
      if (outgoing && outgoing !== incoming) {
        outgoing.classList.toggle('is-instant', instant);
        outgoing.classList.remove('is-visible');
        outgoing.classList.add('is-hidden');
      }
      front = backIndex;
      shownUrl = url;
      keepOnError = true;
    };
    try {
      if (typeof incoming.decode === 'function') incoming.decode().then(() => settle(true), () => settle(false));
      else settle(true);
    } catch (error) {
      settle(false);
    }
  }

  function render(travel = false) {
    if (destroyed) return;
    preloadVariants();
    sky.dataset.time = part();
    const found = target();
    if (!found) {
      if (front !== -1 || shownUrl !== null || pendingUrl !== null) showSky();
      return;
    }
    if (found.url === shownUrl) {
      if (pendingUrl !== null) {
        ++request;
        pendingUrl = null;
        release(buffers[front === 0 ? 1 : 0]);
      }
      return;
    }
    if (found.url !== pendingUrl) show(found.url, travel);
  }

  function schedule() {
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
    if (destroyed || selection.time !== 'auto') return;
    timer = setTimer(() => {
      timer = null;
      render();
      schedule();
    }, AUTO_CHECK_MS);
  }

  return {
    setList(list) {
      const next = new Map();
      for (const item of Array.isArray(list) ? list : []) {
        if (item && typeof item.key === 'string' && item.key) next.set(item.key, item);
      }
      backgrounds = next;
      render();
    },
    setSelection(value, { keepOnError: keep = true, travel = false } = {}) {
      selection = normalizeBackgroundSelection(value);
      if (!keep) keepOnError = false;
      schedule();
      render(travel);
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      ++request;
      pendingUrl = null;
      if (timer !== null) {
        clearTimer(timer);
        timer = null;
      }
      for (const image of buffers) {
        release(image);
        image.remove?.();
      }
      sky.remove?.();
      for (const image of preloaded.values()) release(image);
      preloaded.clear();
    },
  };
}
