// @ts-check
/**
 * line_player.js - DOM-free line state machine for the visual-novel (ADV) UI.
 */

import { countGraphemes } from './graphemes.js';
import {
  computeAutoDelayMs,
  computePageGraphemes,
  createLineAudioChannel,
  isAudioPlayable,
  resolvePagesForLine,
  resolveRepaginatedPage,
} from './line_player_audio.js';

export const DEFAULT_SETTINGS = {
  revealMsPerGrapheme: 30,
  autoBaseMs: 1500,
  autoPerCharMs: 45,
  autoMode: 'voice-priority', // 'voice-priority' | 'normal'
  interruptVoice: true,
  voiceEnabled: true,
  reducedMotion: false,
  audioWaitMs: 1500,
  skipIntervalMs: 80,
  primary: 'zh', // 'zh' | 'ja'
};

/** Pause between a line's voice and the next line in AUTO. */
const AFTER_VOICE_MS = 700;

/** States where the stage is showing or about to show a line of the current turn. */
const PRESENTING_STATES = new Set(['waiting_line', 'waiting_audio', 'revealing', 'waiting_advance']);

/**
 * Creates a deterministic visual-novel line player state machine.
 *
 * @param {object} [params]
 * @param {any} [params.clock] { now(): number, setTimeout(fn, ms): id, clearTimeout(id) }
 * @param {any} [params.voice] { play(lineIndex, chunks): Promise<'ended'|'interrupted'|'failed'>, stop({ fadeMs }): void,
 *   progress?(): number|null } progress is the share of the playing line's voice already heard.
 * @param {object} [params.render] Render adapter (all methods optional)
 * @param {(line: object, primaryText: string) => string[]} [params.paginate] Split text into display pages
 * @param {object} [params.settings]
 * @returns {object} player
 */
export function createLinePlayer({
  clock,
  voice,
  render,
  paginate = (line, primaryText) => [primaryText],
  settings: initialSettings = {},
} = {}) {
  let settings = { ...DEFAULT_SETTINGS, ...initialSettings };

  // Core state
  let state = 'idle'; // 'idle' | 'waiting_line' | 'waiting_audio' | 'revealing' | 'waiting_advance' | 'input' | 'suspended' | 'error'
  let currentTurnId = null;
  let currentIndex = null;
  let page = 0;
  /** @type {string[]} */
  let pages = [];
  /** @type {number[]} */
  let pageCumulativeGraphemes = [];
  let totalPageGraphemes = 0;
  /** @type {any[]} */
  let lines = [];
  const lineAudio = new Map(); // index -> { status, chunks }
  let turnSettled = false;
  let isPlayerEditing = false;
  // The server said the reply text is final and only voice is still being made.
  let textDone = false;
  /** @type {false | 'manual' | 'auto'} who asked to advance once the voice ends */
  let pendingAdvance = false;
  let suspendedFrom = null;
  const pauseReasons = new Set();
  // The stage is voicing a replay of the current line itself (see replay()).
  let replaying = false;
  // The page on screen when the replay began, put back if the replay plays no sound.
  let replayFromPage = 0;
  // The current line's first voice arrived while an overlay held its shown text.
  let heldVoice = false;
  // When the page on screen was fully shown, and whether the current line was heard to its end.
  let pageShownAt = 0;
  let heardLine = false;

  let auto = false;
  let skip = false;
  let hidden = false;

  // Active timers managed through clock
  let revealTimerId = null;
  let audioWaitTimerId = null;
  let autoTimerId = null;
  let skipTimerId = null;

  // Event listeners
  const listeners = new Map();

  const audioChannel = createLineAudioChannel({
    clock,
    voice,
    getContext: () => ({
      turnId: currentTurnId,
      currentIndex,
      state,
      settings,
      skip,
      hidden,
      isPlayerEditing,
      replaying,
      page,
      pageCount: pages.length,
      pageCumulativeGraphemes,
      totalPageGraphemes,
      lineAudio,
    }),
    onFollowReached: () => {
      if (replaying) showPage(page + 1);
      else if (state === 'waiting_advance') advance();
    },
    onVoiceEnd: (result) => {
      // Download/decode or AudioContext activation can fail before playback starts.
      // Text must remain accessible even when there was no start notification.
      const wasWaitingAudio = state === 'waiting_audio';
      heardLine = result === 'ended';
      if (wasWaitingAudio) revealPage(page);

      if (pendingAdvance) {
        pendingAdvance = false;
        advance();
        return;
      }

      if (result === 'ended' && !hidden && !skip && settings.voiceEnabled && page < pages.length - 1) {
        audioChannel.voiceEnded = true;
        if (!wasWaitingAudio && state === 'waiting_advance') {
          advance();
        }
        if (page < pages.length - 1) {
          audioChannel.followVoice();
        } else {
          audioChannel.voiceEnded = false;
        }
      }

      if (auto && !hidden && state === 'waiting_advance' && autoTimerId === null
        && settings.autoMode === 'voice-priority') {
        startAutoTimer();
      }
    },
  });

  function on(event, fn) {
    if (!listeners.has(event)) listeners.set(event, new Set());
    listeners.get(event).add(fn);
    return () => { listeners.get(event)?.delete(fn); };
  }

  function emit(event, ...args) {
    const set = listeners.get(event);
    if (!set) return;
    for (const fn of Array.from(set)) {
      try { fn(...args); } catch (err) { console.error(err); }
    }
  }

  function clearTimer(id) {
    if (id !== null) clock.clearTimeout(id);
    return null;
  }

  function clearAllTimers() {
    revealTimerId = clearTimer(revealTimerId);
    audioWaitTimerId = clearTimer(audioWaitTimerId);
    autoTimerId = clearTimer(autoTimerId);
    skipTimerId = clearTimer(skipTimerId);
    audioChannel.clearFollowTimer();
  }

  function changeState(newState) {
    if (state === newState) return;
    if (newState === 'input' || newState === 'error') {
      auto = false; skip = false; clearAllTimers();
    }
    state = newState;
    render?.waitingForAudio?.(newState === 'waiting_audio');
    emit('state', newState);
  }

  function setPages(nextPages) {
    pages = nextPages;
    const stats = computePageGraphemes(pages);
    pageCumulativeGraphemes = stats.cumulative;
    totalPageGraphemes = stats.total;
  }

  function playAndReveal(index, chunks, pageIndex = 0) {
    // Only voice-priority holds the text until the sound starts. Reading mode
    // shows it as soon as playable audio is known, however long decoding takes.
    if (voice?.supportsStartNotification === true && settings.autoMode === 'voice-priority') {
      changeState('waiting_audio');
      audioChannel.playVoice(index, chunks, () => {
        if (state === 'waiting_audio') revealPage(pageIndex);
      });
    } else {
      audioChannel.playVoice(index, chunks);
      revealPage(pageIndex);
    }
  }

  function activateLine(index) {
    currentIndex = index;
    page = 0;
    heldVoice = false;
    heardLine = false;
    pendingAdvance = false;
    audioChannel.resetVoiceEnded();
    const line = lines[index];
    setPages(resolvePagesForLine(line, settings, paginate));

    const skipping = !!skip;
    const reducedMotion = !!settings.reducedMotion;

    render?.activate?.(line, { skipping, reducedMotion });
    emit('activate', line, { skipping, reducedMotion });

    if (skipping || !settings.voiceEnabled) {
      revealPage(0);
      return;
    }

    const audioInfo = lineAudio.get(index);
    if (audioInfo) {
      if (isAudioPlayable(audioInfo.status, audioInfo.chunks)) {
        playAndReveal(index, audioInfo.chunks);
      } else {
        // skipped, or failed without playable chunks: reveal immediately
        revealPage(0);
        audioChannel.maybePrefetchNextAudio();
      }
    } else {
      waitForAudio();
    }
  }

  function waitForAudio() {
    if (turnSettled) {
      revealPage(page);
      return;
    }
    changeState('waiting_audio');
    // A preview deadline is useful in reading mode, but breaks voice sync when
    // synthesis takes longer. Stream completion/failure bounds the synced wait;
    // manual advance and disabling voice always remain available.
    if (settings.autoMode !== 'voice-priority') {
      audioWaitTimerId = clock.setTimeout(() => {
        audioWaitTimerId = null;
        revealPage(page);
      }, settings.audioWaitMs);
    }
  }

  function revealPage(pageIndex) {
    page = pageIndex;
    const pageText = pages[pageIndex] ?? '';
    const pageCount = pages.length;
    if (pageIndex >= pageCount - 1) audioChannel.resetVoiceEnded();

    render?.glyph?.(false);

    if (skip) {
      changeState('waiting_advance');
      render?.reveal?.(pageText, { durationMs: 0, pageIndex, pageCount });
      render?.completeReveal?.();
      scheduleSkipAdvance();
      return;
    }

    const isInstant = settings.reducedMotion || settings.revealMsPerGrapheme === 0;
    const pageGraphemes = pageIndex < pageCumulativeGraphemes.length
      ? pageCumulativeGraphemes[pageIndex] - (pageIndex > 0 ? pageCumulativeGraphemes[pageIndex - 1] : 0)
      : countGraphemes(pageText);
    const durationMs = isInstant ? 0 : pageGraphemes * settings.revealMsPerGrapheme;

    if (durationMs === 0) {
      changeState('revealing');
      render?.reveal?.(pageText, { durationMs: 0, pageIndex, pageCount });
      render?.completeReveal?.();
      changeState('waiting_advance');
      onRevealComplete();
    } else {
      changeState('revealing');
      render?.reveal?.(pageText, { durationMs, pageIndex, pageCount });
      revealTimerId = clock.setTimeout(() => {
        revealTimerId = null;
        render?.completeReveal?.();
        changeState('waiting_advance');
        onRevealComplete();
      }, durationMs);
    }
  }

  function onRevealComplete() {
    revealTimerId = clearTimer(revealTimerId);
    pageShownAt = clock.now();
    if (!skip) render?.glyph?.(true);
    if (auto && !hidden && state !== 'suspended') startAutoTimer();
  }

  function startAutoTimer() {
    autoTimerId = clearTimer(autoTimerId);
    if (!auto || hidden || state === 'suspended' || state === 'error' || state === 'input') return;

    const isFinalPage = page === pages.length - 1;
    if (settings.autoMode === 'voice-priority' && audioChannel.voicePlaying
      && (isFinalPage || typeof voice?.progress === 'function')) {
      // In voice-priority mode the final page's delay starts after the voice
      // ends, and earlier pages turn when the voice reaches them (followVoice).
      return;
    }
    if (isFinalPage && settings.autoMode === 'voice-priority' && settings.voiceEnabled
      && !turnSettled && !lineAudio.has(currentIndex)) {
      // The text preview deadline is not an audio failure. Do not AUTO past a
      // sentence whose synthesis is still pending, discarding its late audio.
      return;
    }

    let delayMs = computeAutoDelayMs(pages[page] ?? '', settings);
    // The player read along while the line was spoken: only the rest of the reading time is
    // left, and the next sentence follows at a speaking pace.
    if (heardLine) delayMs = Math.max(AFTER_VOICE_MS, delayMs - (clock.now() - pageShownAt));
    autoTimerId = clock.setTimeout(() => {
      autoTimerId = null;
      advance(true);
    }, delayMs);
  }

  function scheduleSkipAdvance() {
    skipTimerId = clearTimer(skipTimerId);
    if (!skip) return;
    skipTimerId = clock.setTimeout(() => {
      skipTimerId = null;
      advance();
    }, settings.skipIntervalMs);
  }

  function enterInputReady() {
    if (skip) {
      skip = false;
      skipTimerId = clearTimer(skipTimerId);
    }
    changeState('input');
    render?.enterInput?.({ canSend: true });
    emit('input', { canSend: true });
  }

  function moveToNextLine() {
    render?.glyph?.(false);
    const nextIndex = currentIndex + 1;
    if (lines[nextIndex]) {
      activateLine(nextIndex);
    } else if (turnSettled) {
      enterInputReady();
    } else if (textDone) {
      enterVoiceTail();
    } else {
      changeState('waiting_line');
      render?.thinking?.(true);
    }
  }

  // Every line is shown and no more text is coming, but the reply is not settled
  // because its last voice lines are still being made. Let the player write and
  // send right away (sending skips the remaining voice tail).
  function enterVoiceTail() {
    isPlayerEditing = true;
    render?.glyph?.(false);
    render?.thinking?.(false);
    changeState('input');
    render?.enterInput?.({ canSend: true, voicePending: true });
    emit('input', { canSend: true, voicePending: true });
  }

  function textComplete(turnId) {
    if (turnId !== currentTurnId || turnSettled || textDone) return;
    textDone = true;
    if (isPlayerEditing) {
      if (!pauseReasons.size) {
        render?.enterInput?.({ canSend: true, voicePending: true });
        emit('input', { canSend: true, voicePending: true });
      }
      return;
    }
    if (state !== 'waiting_line' || hidden || currentIndex === null) return;
    if (!lines[currentIndex + 1]) enterVoiceTail();
  }

  function advance(fromAuto = false) {
    if (state === 'error' || state === 'input' || state === 'idle' || state === 'suspended' || state === 'waiting_line') {
      return;
    }
    if (state === 'waiting_audio') {
      audioWaitTimerId = clearTimer(audioWaitTimerId);
      revealPage(0);
      return;
    }
    if (state === 'revealing') {
      revealTimerId = clearTimer(revealTimerId);
      render?.completeReveal?.();
      changeState('waiting_advance');
      onRevealComplete();
      return;
    }
    if (state === 'waiting_advance') {
      autoTimerId = clearTimer(autoTimerId);
      if (page < pages.length - 1) {
        revealPage(page + 1);
        return;
      }
      // Final page: moving to next line
      if (audioChannel.voicePlaying && !skip) {
        if (settings.interruptVoice) {
          const hasNextLine = Boolean(lines[currentIndex + 1]);
          audioChannel.stopVoice(hasNextLine ? { fadeMs: 40, keepPrefetch: true } : { fadeMs: 40 });
        } else {
          pendingAdvance = pendingAdvance === 'manual' || !fromAuto ? 'manual' : 'auto';
          return;
        }
      }
      moveToNextLine();
    }
  }

  function setAuto(onFlag) {
    const next = !!onFlag;
    if (auto === next) return;
    auto = next;
    if (auto) {
      if (skip) setSkip(false);
      if (state === 'waiting_advance' && !hidden) startAutoTimer();
    } else {
      autoTimerId = clearTimer(autoTimerId);
      if (pendingAdvance === 'auto') pendingAdvance = false;
    }
  }

  function setSkip(onFlag) {
    const next = !!onFlag;
    if (skip === next || (next && hidden)) return;
    skip = next;
    if (skip) {
      if (auto) setAuto(false);
      audioChannel.resetVoiceEnded();
      audioChannel.clearPrefetch();
      audioChannel.stopVoice({ fadeMs: 40 });
      if (state === 'waiting_audio') {
        audioWaitTimerId = clearTimer(audioWaitTimerId);
        revealPage(page);
      } else if (state === 'revealing') {
        revealTimerId = clearTimer(revealTimerId);
        render?.completeReveal?.();
        changeState('waiting_advance');
        scheduleSkipAdvance();
      } else if (state === 'waiting_advance') {
        scheduleSkipAdvance();
      }
    } else {
      skipTimerId = clearTimer(skipTimerId);
      if (state === 'waiting_advance') {
        render?.glyph?.(true);
        if (auto && !hidden) startAutoTimer();
      }
    }
  }

  function hide() {
    if (hidden) return;
    hidden = true;
    pendingAdvance = false;
    audioChannel.resetVoiceEnded();
    setSkip(false);
    autoTimerId = clearTimer(autoTimerId);
  }

  function unhide() {
    if (!hidden) return;
    hidden = false;
    if ((audioChannel.voicePlaying || replaying) && !skip && page < pages.length - 1) {
      audioChannel.followVoice();
    }
    if (state === 'waiting_line' && !hidden) {
      const nextIndex = currentIndex === null ? 0 : currentIndex + 1;
      if (lines[nextIndex]) {
        render?.thinking?.(false);
        activateLine(nextIndex);
      } else if (turnSettled) {
        render?.thinking?.(false);
        enterInputReady();
      } else if (textDone && currentIndex !== null) {
        enterVoiceTail();
      }
    } else if (auto && state === 'waiting_advance') {
      startAutoTimer();
    }
    audioChannel.maybePrefetchNextAudio();
  }

  function suspend(reason = 'default') {
    pauseReasons.add(reason);
    if (state === 'suspended') return;
    suspendedFrom = state;
    // Clearing pendingAdvance explicitly on suspend: after resume the user advances again
    pendingAdvance = false;
    audioChannel.resetVoiceEnded();
    if (skip) setSkip(false);
    autoTimerId = clearTimer(autoTimerId);
    audioChannel.stopVoice({ fadeMs: 40 });
    revealTimerId = clearTimer(revealTimerId);
    audioWaitTimerId = clearTimer(audioWaitTimerId);
    changeState('suspended');
  }

  // The stage replays the current line's voice itself while the player stays suspended.
  // The line starts again from its first page and its pages follow that voice like the
  // first play; resume('replay') ends it.
  function replay() {
    if (!replaying) replayFromPage = page;
    suspend('replay');
    replaying = true;
    heldVoice = false;
    showPage(0);
    audioChannel.followVoice();
  }

  function showPage(pageIndex) {
    if (pageIndex === page) return;
    page = pageIndex;
    render?.reveal?.(pages[page] ?? '', { durationMs: 0, pageIndex: page, pageCount: pages.length });
  }

  function resume(reason = 'default', { ended = false, silent = false } = {}) {
    if (reason === 'replay' && replaying) {
      replaying = false;
      audioChannel.clearFollowTimer();
      // A replay heard to its end leaves the last page on screen, as the first play does.
      if (ended) showPage(pages.length - 1);
      // One that could not play at all (load failure, blocked audio) turned no page
      // with its voice: go back to the page the player was reading.
      else if (silent) showPage(Math.min(replayFromPage, pages.length - 1));
    }
    pauseReasons.delete(reason);
    if (pauseReasons.size || state !== 'suspended') return;
    const restoreTo = suspendedFrom;
    suspendedFrom = null;

    if (restoreTo === 'waiting_advance' || restoreTo === 'revealing') {
      changeState('waiting_advance');
      render?.completeReveal?.();
      render?.glyph?.(true);
      // Play a voice that arrived behind the overlay, as it would have played on screen.
      const audioInfo = heldVoice ? lineAudio.get(currentIndex) : null;
      heldVoice = false;
      if (audioInfo && isAudioPlayable(audioInfo.status, audioInfo.chunks)
        && !skip && settings.voiceEnabled && !audioChannel.voicePlaying) {
        audioChannel.playVoice(currentIndex, audioInfo.chunks);
      }
      if (auto && !hidden) startAutoTimer();
      audioChannel.maybePrefetchNextAudio();
    } else if (restoreTo === 'waiting_audio') {
      const audioInfo = lineAudio.get(currentIndex);
      if (!settings.voiceEnabled) {
        // Voice may have been disabled while the settings overlay was open.
        revealPage(page);
      } else if (audioInfo) {
        if (isAudioPlayable(audioInfo.status, audioInfo.chunks) && !skip && settings.voiceEnabled) {
          playAndReveal(currentIndex, audioInfo.chunks, page);
        } else {
          revealPage(page);
        }
      } else {
        waitForAudio();
      }
    } else if (restoreTo === 'waiting_line') {
      // Re-evaluate line queue and settlement that may have arrived while suspended
      const nextIndex = currentIndex === null ? 0 : currentIndex + 1;
      if (hidden) {
        changeState('waiting_line');
        // Entering waiting_line hides the dots; put them back so unhiding shows the reply is coming.
        render?.thinking?.(true);
      } else if (lines[nextIndex]) {
        render?.thinking?.(false);
        activateLine(nextIndex);
      } else if (turnSettled) {
        render?.thinking?.(false);
        enterInputReady();
      } else if (textDone && currentIndex !== null) {
        enterVoiceTail();
      } else {
        changeState('waiting_line');
        render?.thinking?.(true);
      }
    } else {
      changeState(restoreTo || 'idle');
      if (restoreTo === 'input') {
        const canSend = Boolean(turnSettled || textDone);
        const voicePending = Boolean(textDone && !turnSettled);
        render?.enterInput?.({ canSend, voicePending });
        emit('input', voicePending ? { canSend, voicePending } : { canSend });
      }
    }
  }

  function beginPlayerEdit() {
    if (isPlayerEditing) return;
    isPlayerEditing = true;

    auto = false;
    skip = false;
    pendingAdvance = false;
    audioChannel.resetVoiceEnded();
    clearAllTimers();
    audioChannel.clearPrefetch();
    audioChannel.stopVoice({ fadeMs: 40 });

    render?.completeReveal?.();
    render?.glyph?.(false);
    render?.thinking?.(false);

    const startLogIdx = currentIndex === null ? 0 : currentIndex + 1;
    for (let i = startLogIdx; i < lines.length; i++) {
      const l = lines[i];
      if (l) {
        render?.logOnly?.(l);
        emit('logged', l);
      }
    }

    changeState('input');
    const canSend = Boolean(turnSettled || textDone);
    const voicePending = Boolean(textDone && !turnSettled);
    render?.enterInput?.({ canSend, voicePending });
    emit('input', voicePending ? { canSend, voicePending } : { canSend });
  }

  function dismissError() {
    if (state !== 'error') return;
    changeState('input');
    render?.enterInput?.({ canSend: true });
    emit('input', { canSend: true });
  }

  function clearTurnBuffers() {
    clearAllTimers();
    audioChannel.clearPrefetch();
    audioChannel.stopVoice({ fadeMs: 40 });
    audioChannel.voiceEnded = false;
    currentIndex = null;
    page = 0;
    setPages([]);
    lines = [];
    lineAudio.clear();
    textDone = false;
    pendingAdvance = false;
  }

  function reset() {
    pauseReasons.clear();
    replaying = false;
    currentTurnId = null;
    clearTurnBuffers();
    auto = false;
    skip = false;
    hidden = false;
    isPlayerEditing = false;
    turnSettled = false;
    suspendedFrom = null;

    render?.glyph?.(false);
    render?.thinking?.(false);
    changeState('idle');
  }

  function startTurn(turnId) {
    pauseReasons.clear();
    replaying = false;
    clearTurnBuffers();
    currentTurnId = turnId;
    turnSettled = false;
    isPlayerEditing = false;
    suspendedFrom = null;

    render?.glyph?.(false);
    changeState('waiting_line');
    render?.thinking?.(true);
  }

  function pushLine(turnId, line) {
    if (turnId !== currentTurnId) return;
    if (line.index === 0 && lines.length > 0) {
      clearTurnBuffers();
      if (!isPlayerEditing) {
        render?.glyph?.(false);
        if (state === 'suspended') suspendedFrom = 'waiting_line';
        else changeState('waiting_line');
      }
    }
    lines[line.index] = line;

    if (isPlayerEditing) {
      render?.logOnly?.(line);
      emit('logged', line);
      return;
    }

    if (state === 'waiting_line' && !hidden) {
      if (currentIndex === null && line.index === 0) {
        render?.thinking?.(false);
        activateLine(0);
      } else if (currentIndex !== null && line.index === currentIndex + 1) {
        render?.thinking?.(false);
        activateLine(currentIndex + 1);
      }
    }
  }

  function setLineAudio(turnId, index, { status, chunks }) {
    if (turnId !== currentTurnId) return;
    const chunkList = chunks || [];
    const firstArrival = !lineAudio.has(index);
    lineAudio.set(index, { status, chunks: chunkList });

    if (index === currentIndex) {
      const playable = isAudioPlayable(status, chunkList);
      if (state === 'waiting_audio') {
        audioWaitTimerId = clearTimer(audioWaitTimerId);
        if (playable && !skip && settings.voiceEnabled) {
          playAndReveal(index, chunkList);
        } else {
          revealPage(0);
        }
      } else {
        // Late audio while line is still current and on screen; never while
        // suspended under an overlay, typing in input mode, or in an error.
        const onScreen = state === 'revealing' || state === 'waiting_advance';
        if (onScreen && playable && !skip && settings.voiceEnabled && !audioChannel.voicePlaying) {
          audioChannel.playVoice(index, chunkList);
          if (auto && autoTimerId !== null && settings.autoMode === 'voice-priority'
            && (page === pages.length - 1 || typeof voice?.progress === 'function')) {
            autoTimerId = clearTimer(autoTimerId);
          }
        } else if (state === 'waiting_advance' && !playable && auto) {
          startAutoTimer();
        } else if (state === 'suspended' && firstArrival && playable
          && (suspendedFrom === 'waiting_advance' || suspendedFrom === 'revealing')) {
          heldVoice = true;
        }
      }
    } else if (currentIndex !== null && index === currentIndex + 1) {
      audioChannel.maybePrefetchNextAudio();
    }
  }

  function settle(turnId, result) {
    if (turnId !== currentTurnId) return;

    if (result.ok === true) {
      turnSettled = true;
      if (state === 'waiting_audio' && !audioChannel.voicePlaying) {
        audioWaitTimerId = clearTimer(audioWaitTimerId);
        revealPage(page);
      }
      if (isPlayerEditing) {
        if (pauseReasons.size) {
          suspendedFrom = 'input';
          changeState('suspended');
        } else {
          render?.enterInput?.({ canSend: true });
          emit('input', { canSend: true });
        }
        return;
      }
      if (state === 'waiting_line') {
        render?.thinking?.(false);
        if (hidden) return;
        const nextIndex = currentIndex === null ? 0 : currentIndex + 1;
        if (lines[nextIndex]) {
          activateLine(nextIndex);
          return;
        }
        enterInputReady();
        return;
      }
      // Otherwise unread lines are still current; do not jump over them
      if (state === 'waiting_advance' && auto && autoTimerId === null) startAutoTimer();
    } else {
      turnSettled = true;
      pendingAdvance = false;
      audioChannel.resetVoiceEnded();
      clearAllTimers();
      audioChannel.clearPrefetch();
      audioChannel.stopVoice({ fadeMs: 40 });
      skip = false;
      render?.glyph?.(false);
      render?.thinking?.(false);

      if (result.kind === 'error') {
        if (pauseReasons.size) {
          suspendedFrom = 'error';
          changeState('suspended');
        } else changeState('error');
        render?.showError?.(result.error);
      } else if (result.kind === 'cancelled') {
        if (pauseReasons.size) {
          suspendedFrom = 'input';
          changeState('suspended');
        } else {
          changeState('input');
          render?.enterInput?.({ canSend: true });
          emit('input', { canSend: true });
        }
      }
    }
  }

  function setSettings(patch) {
    const previousVoice = settings.voiceEnabled;
    const previousMode = settings.autoMode;
    settings = { ...settings, ...patch };
    if (state === 'waiting_audio' && !audioChannel.voicePlaying && previousMode !== settings.autoMode) {
      audioWaitTimerId = clearTimer(audioWaitTimerId);
      waitForAudio();
    }
    if (!settings.voiceEnabled) {
      audioChannel.resetVoiceEnded();
      audioChannel.clearPrefetch();
    }
    if (!settings.voiceEnabled && audioChannel.voicePlaying) {
      audioChannel.stopVoice({ fadeMs: 40 });
      if (pendingAdvance && state === 'waiting_advance') {
        pendingAdvance = false;
        advance();
      }
    }
    if (!settings.voiceEnabled && state === 'waiting_audio') {
      audioWaitTimerId = clearTimer(audioWaitTimerId);
      revealPage(page);
    }
    if (settings.reducedMotion && state === 'revealing') {
      revealTimerId = clearTimer(revealTimerId);
      render?.completeReveal?.();
      changeState('waiting_advance');
      onRevealComplete();
    }
    if (state === 'waiting_advance' && auto
      && (previousVoice !== settings.voiceEnabled || previousMode !== settings.autoMode)) startAutoTimer();
  }

  function repaginate() {
    if (currentIndex === null || !lines[currentIndex]) return null;
    const oldPages = pages;
    const nextPages = resolvePagesForLine(lines[currentIndex], settings, paginate);
    setPages(nextPages);
    page = resolveRepaginatedPage(oldPages, page, pages);
    if (page >= pages.length - 1) {
      audioChannel.resetVoiceEnded();
    } else if (audioChannel.voicePlaying || audioChannel.voiceEnded) {
      // A wider window can leave one page, a narrower one can need more.
      audioChannel.followVoice();
    }
    return pages;
  }

  function isPresenting() { return PRESENTING_STATES.has(state === 'suspended' ? suspendedFrom : state); }

  return {
    startTurn, pushLine, setLineAudio, settle, textComplete,
    advance, setAuto, setSkip, hide, unhide, suspend, resume, replay,
    beginPlayerEdit, dismissError, reset, repaginate, setSettings, isPresenting, on,
    get state() { return state; },
    get currentIndex() { return currentIndex; },
    get page() { return page; },
    get auto() { return auto; },
    get skip() { return skip; },
    get hidden() { return hidden; },
    get settings() { return { ...settings }; },
    get canSend() { return turnSettled || textDone; },
    get inVoiceTail() { return textDone && !turnSettled; },
  };
}
