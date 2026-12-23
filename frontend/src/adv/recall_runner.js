// @ts-check
/**
 * recall_runner.js - 「重温」: acts a stored stretch of the chat out again on its own stage.
 *
 * It borrows the offline demo's separate stage, so the real chat, its draft and its settings
 * stay untouched, and nothing is asked of the model or the voice engine.
 */

import { startOfflineDemo } from './demo_runner.js';
import { extractLegacyChunks } from './backlog_render.js';

const hasText = (/** @type {any} */ line) => Boolean(line?.zh?.trim?.() || line?.ja?.trim?.());

/** @param {any} message */
function characterLines(message) {
  if (Array.isArray(message.lines) && message.lines.length) return message.lines;
  // Old replies were stored without lines.
  const chunks = extractLegacyChunks(message);
  return [{ zh: message.content, ja: message.japanese, emotion: message.emotion,
    audio: { status: chunks.length ? 'ready' : 'skipped', chunks } }];
}

/**
 * The lines to act out from message `from` on, the player's own words included.
 * @param {any[]} messages
 * @param {number} from
 * @returns {{ history: any[], lines: any[] }}
 */
export function buildRecallScript(messages, from) {
  const history = messages.slice(0, from);
  /** @type {any[]} */
  const lines = [];
  for (const message of messages.slice(from)) {
    if (message?.role === 'user') {
      if (!message.failed && message.content?.trim?.()) {
        lines.push({ role: 'user', zh: message.content, ...(message.picture ? { picture: message.picture } : {}) });
      }
    } else if (message?.role === 'assistant') {
      for (const line of characterLines(message)) {
        if (!hasText(line)) continue;
        const chunks = Array.isArray(line.audio?.chunks) ? line.audio.chunks : [];
        // A place with no picture was announced back then; it needs no second notice.
        const { place: _place, ...act } = line.act || {};
        lines.push({ zh: line.zh, ja: line.ja, emotion: line.emotion, act,
          audio: { status: line.audio?.status === 'ready' && chunks.length ? 'ready' : 'skipped', chunks } });
      }
    }
  }
  lines.forEach((line, index) => { line.index = index; });
  // Open where the story was at that moment, not at the character's usual place.
  const scene = history.flatMap(message => (message?.role === 'assistant' && Array.isArray(message.lines) ? message.lines : []))
    .map(line => line?.act?.scene).filter(Boolean).at(-1);
  if (scene && lines[0] && !lines[0].act?.scene) lines[0].act = { ...lines[0].act, scene };
  return { history, lines };
}

/**
 * @param {{
 *   messages: any[], from: number, stage: any, root: HTMLElement | null, audio: any,
 *   triggerElement?: HTMLElement | null, onBeforeStart?: () => void, onExit?: () => void,
 *   onError?: (message: string) => void, onRestart?: (handle: any) => void, [key: string]: any,
 * }} options `stage` is what the chat's own stage was mounted with.
 */
export function startRecall({ messages, from, stage, onRestart, ...options }) {
  const session = stage.getSession();
  const character = stage.getCharacter?.();
  let voiceOn = Boolean(stage.voiceEnabled?.());
  /** @type {ReturnType<typeof startOfflineDemo>} */
  let handle;
  // A fresh stage each time: the last run's place and pose must not open the next one.
  const run = () => {
    handle = startOfflineDemo({
      ...options,
      script: buildRecallScript(messages, from),
      session: { id: `recall_${session.id}`, title: session.title, messages: [], hasMoreHistory: false,
        settings: structuredClone(session.settings) },
      failure: '这段对话暂时没法重温，请稍后再试。',
      voiceFailure: '有些语音播放不了，这几句先只显示文字。',
      stageDeps: {
        audio: options.audio,
        getCharacter: () => character,
        voiceEnabled: () => voiceOn,
        toggleVoice: () => { voiceOn = !voiceOn; },
        loadPortrait: stage.loadPortrait,
        loadAffection: stage.loadAffection,
        fetchBackgrounds: stage.fetchBackgrounds,
        demoMode: {
          scenes: true,
          endMessage: '这段就重温到这里',
          tools: { replay: '从头重温', exit: '退出重温' },
          actions: [
            { id: 'replay', label: '再看一遍', run: () => restart() },
            { id: 'back', label: '回到记录', run: () => handle.exit() },
          ],
          onReplay: () => restart(),
          // The chat's own 记录 is still open underneath.
          onLog: () => handle.exit(),
          onExit: () => handle.exit(),
        },
      },
    });
    return handle;
  };
  const restart = () => { handle.stop(); onRestart?.(run()); };
  return run();
}
