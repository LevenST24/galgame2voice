// @ts-check
/**
 * demo_runner.js - Pure-frontend offline demo runner.
 *
 * Mounts an isolated ADV stage inside #demoRoot backed exclusively by static
 * assets under /static/demo/. Guarantees zero /api/ requests, zero writes to
 * localStorage/IndexedDB/Cache Storage, and zero mutation of user sessions.
 */

import { mountAdv } from './adv_app.js';
import { DEFAULT_SESSION_SETTINGS } from '../store.js';
import { streamAudioController } from '../audio_player.js';
import { createLineFavoritesStore } from './line_favorites.js';

export const DEMO_SCRIPT_URL = '/static/demo/script.json';

/**
 * Pure in-memory controller implementing the conversation event contract for mountAdv.
 * @param {any} script
 * @param {{ session: any, now?: () => number }} opts
 */
export function createDemoController(script, { session, now = () => Date.now() }) {
  /** @type {Map<string, Set<(event: any) => void>>} */
  const listeners = new Map();
  let runSeq = 0;

  /**
   * @param {string} type
   * @param {any} payload
   */
  function emit(type, payload) {
    const set = listeners.get(type);
    if (!set) return;
    for (const fn of [...set]) {
      try { fn(payload); } catch (err) { console.error(err); }
    }
  }

  return {
    busy: false,
    /**
     * @param {string} type
     * @param {(event: any) => void} fn
     */
    on(type, fn) {
      let set = listeners.get(type);
      if (!set) {
        set = new Set();
        listeners.set(type, set);
      }
      set.add(fn);
      return () => { set?.delete(fn); };
    },
    send() { return false; },
    canRetry() { return false; },
    retry() {},
    stop() { ++runSeq; },
    start() {
      const seq = ++runSeq;
      const messageId = `demo_msg_${seq}`;
      const ts = now();
      const lines = (Array.isArray(script?.lines) ? script.lines : []).map((raw, idx) => {
        const line = structuredClone(raw);
        line.index = Number.isInteger(line.index) ? line.index : idx;
        return line;
      });
      const assistantMessage = {
        id: messageId,
        role: 'assistant',
        ts,
        lines,
      };
      // Replace ephemeral demo session messages on each run so replay never duplicates LOG rows.
      session.messages = script?.history || [assistantMessage];

      emit('turnstart', {
        originId: session.id,
        assistantMessage: { id: messageId, role: 'assistant', ts, lines: [] },
        userMessage: null,
      });
      for (const line of lines) {
        if (seq !== runSeq) return;
        emit('line', { messageId, line });
        emit('line_audio', {
          messageId,
          line: line.index,
          status: line.audio?.status || 'skipped',
          chunks: Array.isArray(line.audio?.chunks) ? line.audio.chunks : [],
        });
      }
      if (seq !== runSeq) return;
      emit('text_complete', { messageId });
      emit('done', { originId: session.id, message: assistantMessage });
    },
  };
}

/**
 * Starts an isolated offline demo session inside `root`.
 * Unlocks AudioContext synchronously inside the triggering user click gesture.
 *
 * @param {object} [options]
 * @param {HTMLElement | null} [options.root]
 * @param {any} [options.audio]
 * @param {Document} [options.documentObj]
 * @param {typeof fetch} [options.fetchImpl]
 * @param {any} [options.clock]
 * @param {(fn: FrameRequestCallback) => number} [options.raf]
 * @param {(id: number) => void} [options.cancelRaf]
 * @param {(query: string) => any} [options.matchMedia]
 * @param {any} [options.ImageClass]
 * @param {any} [options.viewport]
 * @param {() => number} [options.wallNow]
 * @param {() => number} [options.random]
 * @param {any} [options.script]
 * @param {any} [options.session] The in-memory chat to show instead of the demo's own.
 * @param {any} [options.stageDeps] Replaces the demo's own stage dependencies, for 「重温」.
 * @param {string} [options.failure] Shown when the stage cannot be opened.
 * @param {string} [options.voiceFailure] Shown once when a voice cannot be played.
 * @param {boolean} [options.auto]
 * @param {HTMLElement | null} [options.triggerElement]
 * @param {() => void} [options.onBeforeStart]
 * @param {() => void} [options.onChatWithShiori]
 * @param {() => void} [options.onImportCharacter]
 * @param {() => void} [options.onExit]
 * @param {(message: string) => void} [options.onError]
 */
export function startOfflineDemo({
  root: providedRoot = null,
  audio: baseAudio = streamAudioController,
  documentObj = globalThis.document,
  fetchImpl = (...args) => globalThis.fetch(...args),
  clock,
  raf,
  cancelRaf,
  matchMedia,
  ImageClass,
  viewport,
  wallNow,
  random,
  script: providedScript = null,
  session: providedSession = null,
  stageDeps = null,
  failure = '离线体验素材加载失败，请刷新页面后重试。',
  voiceFailure = '演示语音暂时无法播放，字幕将继续演示。',
  auto = true,
  triggerElement = null,
  onBeforeStart,
  onChatWithShiori,
  onImportCharacter,
  onExit,
  onError,
} = {}) {
  const doc = documentObj || providedRoot?.ownerDocument || globalThis.document;
  // Unlock Web Audio synchronously inside the user's click gesture before any await.
  try { baseAudio?.stopLine?.({ fadeMs: 0 }); } catch (_) {}
  try { baseAudio?.ensureContext?.({ resumeIfSuspended: true }); } catch (_) {}
  onBeforeStart?.();

  /** @type {HTMLElement | null} */
  let root = providedRoot;
  let createdRoot = false;
  if (!root && doc?.body) {
    root = /** @type {HTMLElement} */ (doc.createElement('div'));
    root.id = 'demoRoot';
    root.hidden = true;
    doc.body.appendChild(root);
    createdRoot = true;
  }

  let stopped = false;
  /** @type {ReturnType<typeof mountAdv> | null} */
  let adv = null;
  /** @type {ReturnType<typeof createDemoController> | null} */
  let controller = null;
  const fetchAbort = new AbortController();

  // Keep real app's audio error toast handler intact while demo runs.
  const hasOnErrorSlot = Boolean(baseAudio && typeof baseAudio === 'object' && 'onError' in baseAudio);
  const prevAudioOnError = hasOnErrorSlot ? baseAudio.onError : undefined;
  let audioNoticeShown = false;
  if (hasOnErrorSlot) {
    baseAudio.onError = (error) => {
      if (stopped || audioNoticeShown) return;
      audioNoticeShown = true;
      const blocked = Boolean(error?.message?.includes('浏览器'));
      onError?.(blocked
        ? (stageDeps ? '浏览器尚未允许自动播放语音，先只显示文字；可点「重播」收听。'
          : '浏览器尚未允许自动播放演示语音，字幕将继续演示；可点「重播」或「记录」里的「语音」收听。')
        : voiceFailure);
    };
  }

  /** @param {KeyboardEvent} event */
  const onDocKeyDown = (event) => {
    if (stopped || event.defaultPrevented || event.repeat || event.isComposing || event.keyCode === 229) return;
    if (event.key !== 'Escape') return;
    event.preventDefault();
    if (adv?.backlog) {
      adv.action('close_overlay');
      return;
    }
    if (adv?.player?.hidden) {
      adv.action('unhide');
      return;
    }
    stop({ importCharacter: false, notify: true });
  };
  doc?.addEventListener?.('keydown', onDocKeyDown);

  /**
   * @param {{ importCharacter?: boolean, chatWithShiori?: boolean, notify?: boolean }} [opts]
   */
  function stop({ importCharacter = false, chatWithShiori = false, notify = false } = {}) {
    if (stopped) return;
    stopped = true;
    fetchAbort.abort();
    doc?.removeEventListener?.('keydown', onDocKeyDown);
    controller?.stop();
    try { baseAudio?.stopLine?.({ fadeMs: 0 }); } catch (_) {}
    if (hasOnErrorSlot) {
      baseAudio.onError = prevAudioOnError;
    }
    if (adv) {
      adv.unmount();
      adv = null;
    }
    if (root) {
      root.replaceChildren?.();
      root.hidden = true;
      if (createdRoot) root.remove?.();
    }
    if (notify) {
      if (chatWithShiori) {
        onChatWithShiori?.();
      } else if (importCharacter) {
        onImportCharacter?.();
      } else {
        onExit?.();
        if (triggerElement?.isConnected && !triggerElement.hidden) {
          try { triggerElement.focus?.({ preventScroll: true }); } catch (_) {}
        }
      }
    }
  }

  async function loadScript() {
    if (providedScript) return providedScript;
    const res = await fetchImpl(DEMO_SCRIPT_URL, { signal: fetchAbort.signal });
    if (!res?.ok) throw new Error(`HTTP ${res?.status ?? 'ERR'}`);
    return res.json();
  }

  const ready = (async () => {
    try {
      const script = await loadScript();
      if (stopped || !root) return null;

      let demoVoiceEnabled = true;
      const character = {
        id: script?.character?.id || 'demo_shiori',
        name: script?.character?.name || '澄川 栞',
        work: script?.character?.work || 'demo',
      };
      const bg = script?.background || null;
      const demoSession = providedSession || {
        id: 'demo_session',
        title: '离线体验',
        messages: [],
        hasMoreHistory: false,
        settings: {
          ...DEFAULT_SESSION_SETTINGS,
          voiceProfileId: character.id,
          advPrimaryLanguage: 'zh',
          advSubtitleLanguage: 'ja',
          advAutoMode: 'voice-priority',
          advAutoBaseMs: 900,
          advAutoPerCharMs: 25,
          advBackground: bg?.key || '',
          advBgTime: 'evening',
          advOutfit: script?.portrait?.defaultCostume || '',
        },
      };

      const demoAudio = {
        get supportsStartNotification() { return Boolean(baseAudio?.supportsStartNotification); },
        get isPaused() { return Boolean(baseAudio?.isPaused); },
        get ctx() { return baseAudio?.ctx ?? null; },
        ensureContext: (opts) => baseAudio?.ensureContext?.(opts),
        playLine: (index, chunks, opts = {}) => {
          if (!baseAudio?.playLine) return Promise.resolve('failed');
          return baseAudio.playLine(index, chunks, { ...opts, cacheResult: false });
        },
        stopLine: (opts) => baseAudio?.stopLine?.(opts),
        lineProgress: () => baseAudio?.lineProgress?.() ?? null,
        getRms: () => baseAudio?.getRms?.() ?? 0,
      };

      controller = createDemoController(script, {
        session: demoSession,
        now: wallNow || (() => Date.now()),
      });

      root.hidden = false;
      root.removeAttribute?.('hidden');

      const replayDemo = () => {
        if (stopped || !adv || !controller) return;
        adv.action('close_overlay');
        try { baseAudio?.stopLine?.({ fadeMs: 0 }); } catch (_) {}
        controller.start();
        if (auto && !adv.player.auto) adv.action('auto');
      };

      adv = mountAdv({ root }, {
        controller,
        audio: demoAudio,
        getSession: () => demoSession,
        voiceEnabled: () => demoVoiceEnabled,
        toggleVoice: () => { demoVoiceEnabled = !demoVoiceEnabled; },
        getCharacter: () => character,
        loadPortrait: async () => (script?.portrait ? structuredClone(script.portrait) : null),
        fetchBackgrounds: async () => ({
          backgrounds: bg ? [structuredClone(bg)] : [],
          works: bg ? [{ id: character.work, default: bg.key }] : [],
        }),
        saveSettings: (patch) => {
          Object.assign(demoSession.settings, patch);
        },
        // The demo LOG never reaches real chats: no cross-session search, and favorites
        // live in memory for this run only, so starring a demo line can't touch (or
        // evict) the user's saved favorites in localStorage.
        logOptions: { favoritesStore: createLineFavoritesStore(null), globalSearch: false },
        demoMode: {
          endMessage: '这就是 Galgame2Voice 的舞台演出',
          onChatWithShiori: () => stop({ chatWithShiori: true, notify: true }),
          onReplay: replayDemo,
          onImportCharacter: () => stop({ importCharacter: true, notify: true }),
          onExit: () => stop({ importCharacter: false, notify: true }),
        },
        clock,
        raf,
        cancelRaf,
        matchMedia,
        ImageClass,
        viewport,
        wallNow,
        random,
        ...stageDeps,
      });

      controller.start();
      if (auto && !adv.player.auto) {
        adv.action('auto');
      }
      return adv;
    } catch (error) {
      if (stopped || error?.name === 'AbortError') return null;
      onError?.(failure);
      stop({ importCharacter: false, notify: true });
      return null;
    }
  })();

  return {
    ready,
    get adv() { return adv; },
    get active() { return !stopped; },
    stop: () => stop({ importCharacter: false, notify: false }),
    exit: () => stop({ importCharacter: false, notify: true }),
  };
}
