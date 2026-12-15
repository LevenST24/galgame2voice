// @ts-check
/**
 * line_player_audio.js - Pure pagination/timing helpers and voice playback,
 * page-following, and prefetch coordination for line_player.js.
 */

import { countGraphemes, countAutoGraphemes } from './graphemes.js';

/** How often a page of a voiced line checks whether the voice has reached the next page. */
export const FOLLOW_POLL_MS = 100;

/**
 * Returns true when a line's audio snapshot has playable chunks.
 * @param {string | undefined} status
 * @param {any} chunks
 */
export function isAudioPlayable(status, chunks) {
  return (status === 'ready' || status === 'failed') && Array.isArray(chunks) && chunks.length > 0;
}

/**
 * Extracts non-empty audio URLs from line audio chunk entries.
 * @param {any} chunks
 * @returns {string[]}
 */
export function extractChunkUrls(chunks) {
  if (!Array.isArray(chunks)) return [];
  /** @type {string[]} */
  const urls = [];
  for (const c of chunks) {
    const u = typeof c === 'string' ? c : (c?.audio_url || c?.url || '');
    if (u) urls.push(u);
  }
  return urls;
}

/**
 * Computes cumulative grapheme counts per display page.
 * @param {string[]} pages
 * @returns {{ cumulative: number[], total: number }}
 */
export function computePageGraphemes(pages) {
  const cumulative = new Array(pages.length);
  let total = 0;
  for (let i = 0; i < pages.length; i++) {
    total += countGraphemes(pages[i] ?? '');
    cumulative[i] = total;
  }
  return { cumulative, total };
}

/**
 * Splits a line into display pages according to primary language settings.
 * @param {any} line
 * @param {{ primary?: string }} settings
 * @param {(line: object, primaryText: string) => string[]} paginate
 * @returns {string[]}
 */
export function resolvePagesForLine(line, settings, paginate) {
  const primaryField = settings.primary || 'zh';
  const selected = line?.[primaryField] || '';
  const primaryText = selected.trim() ? selected : (line?.[primaryField === 'zh' ? 'ja' : 'zh'] || '');
  let result = paginate(line, primaryText);
  if (!Array.isArray(result) || result.length === 0) {
    result = [primaryText];
  }
  return result;
}

/**
 * Maps an existing page position into a newly paginated array (preserving reading share across language switches).
 * @param {string[]} oldPages
 * @param {number} oldPage
 * @param {string[]} newPages
 * @returns {number}
 */
export function resolveRepaginatedPage(oldPages, oldPage, newPages) {
  const before = oldPages.join('');
  let offset = oldPages.slice(0, oldPage).join('').length;
  const middle = offset + (oldPages[oldPage]?.length ?? 0) / 2;
  const after = newPages.join('');
  if (after !== before && before.length > 0) {
    // The other language is now primary; open the page holding the middle of the old page at the same share.
    offset = (middle / before.length) * after.length;
  }
  let start = 0;
  const nextPage = newPages.findIndex(text => {
    start += text.length;
    return start > offset;
  });
  return nextPage < 0 ? Math.max(0, newPages.length - 1) : nextPage;
}

/**
 * Computes bounded AUTO-advance dwell delay in milliseconds for a display page.
 * @param {string} pageText
 * @param {{ autoBaseMs: number, autoPerCharMs: number }} settings
 * @returns {number}
 */
export function computeAutoDelayMs(pageText, settings) {
  const count = countAutoGraphemes(pageText);
  return Math.min(6000, Math.max(1200, settings.autoBaseMs + settings.autoPerCharMs * count));
}

/**
 * Manages voice playback tokens, page-following timer, and next-line audio prefetching.
 * @param {{
 *   clock: any,
 *   voice: any,
 *   getContext: () => {
 *     turnId: any,
 *     currentIndex: number | null,
 *     state: string,
 *     settings: any,
 *     skip: boolean,
 *     hidden: boolean,
 *     isPlayerEditing: boolean,
 *     replaying: boolean,
 *     page: number,
 *     pageCount: number,
 *     pageCumulativeGraphemes: number[],
 *     totalPageGraphemes: number,
 *     lineAudio: Map<number, { status: string, chunks: any[] }>,
 *   },
 *   onVoiceEnd: (result: any) => void,
 *   onFollowReached: () => void,
 * }} deps
 */
export function createLineAudioChannel({ clock, voice, getContext, onVoiceEnd, onFollowReached }) {
  let voicePlaying = false;
  let voiceEnded = false;
  let playSequence = 0;
  /** @type {{ turnId: any, lineIndex: number, seq: number } | null} */
  let currentVoiceToken = null;
  /** @type {any} */
  let followTimerId = null;
  /** @type {AbortController | null} */
  let prefetchController = null;
  /** @type {Set<string>} */
  const prefetchedUrls = new Set();

  function clearFollowTimer() {
    if (followTimerId !== null) {
      clock.clearTimeout(followTimerId);
      followTimerId = null;
    }
  }

  function clearPrefetch() {
    if (prefetchController) {
      prefetchController.abort();
      prefetchController = null;
    }
    prefetchedUrls.clear();
    voice?.cancelPrefetch?.();
  }

  function maybePrefetchNextAudio() {
    const ctx = getContext();
    const prefetchFn = typeof voice?.prefetchAudio === 'function'
      ? voice.prefetchAudio.bind(voice)
      : (typeof voice?.prefetch === 'function' ? voice.prefetch.bind(voice) : null);
    if (!prefetchFn || !ctx.settings.voiceEnabled || ctx.skip || ctx.hidden || ctx.isPlayerEditing) return;
    if (ctx.currentIndex === null) return;
    if (!voicePlaying && ctx.state !== 'revealing' && ctx.state !== 'waiting_advance') return;
    const nextAudio = ctx.lineAudio.get(ctx.currentIndex + 1);
    if (!nextAudio || nextAudio.status !== 'ready') return;
    const urls = extractChunkUrls(nextAudio.chunks);
    if (!urls.length) return;
    if (!prefetchController || prefetchController.signal.aborted) {
      prefetchController = new AbortController();
    }
    const { signal } = prefetchController;
    for (const url of urls) {
      if (prefetchedUrls.has(url)) continue;
      prefetchedUrls.add(url);
      try {
        Promise.resolve(prefetchFn(url, { signal })).catch(() => {});
      } catch (_) {}
    }
  }

  // A line wider than the text window is split into pages, but its voice is one
  // recording. While it plays, turn to the next page once the voice has played
  // that page's share of the text, so nobody has to click to keep up with it.
  function followVoice() {
    clearFollowTimer();
    const ctx = getContext();
    if (ctx.skip || ctx.hidden || ctx.page >= ctx.pageCount - 1) return;
    if (!voiceEnded && (!(voicePlaying || ctx.replaying) || typeof voice?.progress !== 'function')) return;
    followTimerId = clock.setTimeout(() => {
      followTimerId = null;
      const live = getContext();
      if (live.skip || live.hidden || live.page >= live.pageCount - 1 || (!voicePlaying && !live.replaying && !voiceEnded)) {
        return;
      }
      const heard = voiceEnded ? 1 : voice.progress();
      const before = live.pageCumulativeGraphemes[live.page] ?? 0;
      const reached = typeof heard === 'number' && heard * live.totalPageGraphemes >= before;
      if (reached) onFollowReached();
      const after = getContext();
      if (after.page >= after.pageCount - 1) voiceEnded = false;
      followVoice();
    }, FOLLOW_POLL_MS);
  }

  function handleVoiceEnd(token, result) {
    if (
      !currentVoiceToken ||
      currentVoiceToken.turnId !== token.turnId ||
      currentVoiceToken.lineIndex !== token.lineIndex ||
      currentVoiceToken.seq !== token.seq
    ) {
      // Stale resolution from superseded or stopped playback
      return;
    }
    currentVoiceToken = null;
    voicePlaying = false;
    clearFollowTimer();
    onVoiceEnd(result);
  }

  function playVoice(lineIndex, chunks, onStart) {
    const ctx = getContext();
    playSequence++;
    const token = { turnId: ctx.turnId, lineIndex, seq: playSequence };
    currentVoiceToken = token;
    voicePlaying = true;
    voiceEnded = false;
    followVoice();
    maybePrefetchNextAudio();

    let playPromise;
    try {
      playPromise = Promise.resolve(voice?.play?.(lineIndex, chunks || [], {
        onStart: () => {
          if (currentVoiceToken === token) onStart?.();
        },
      }));
    } catch (err) {
      playPromise = Promise.reject(err);
    }
    playPromise
      .then((result) => handleVoiceEnd(token, result))
      .catch(() => handleVoiceEnd(token, 'failed'));
  }

  function stopVoice(options = { fadeMs: 40 }) {
    currentVoiceToken = null;
    if (voicePlaying) {
      voicePlaying = false;
      voice?.stop?.(options);
    }
  }

  function resetVoiceEnded() {
    voiceEnded = false;
    clearFollowTimer();
  }

  return {
    playVoice,
    stopVoice,
    followVoice,
    clearFollowTimer,
    clearPrefetch,
    maybePrefetchNextAudio,
    resetVoiceEnded,
    get voicePlaying() { return voicePlaying; },
    get voiceEnded() { return voiceEnded; },
    set voiceEnded(val) { voiceEnded = Boolean(val); },
  };
}
