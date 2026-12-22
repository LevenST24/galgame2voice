// @ts-check
// Tells the player, once, that the wait before a reply was the model thinking, and where to turn it down.
import { showToast } from '../ui.js';

export const LONG_THINKING_MS = 5000;
const SEEN_KEY = 'g2v_thinking_tip_seen';

/**
 * @param {(() => void) | null | undefined} onModelSettings
 * @returns {(telemetry: Record<string, any>) => void}
 */
export function createThinkingTip(onModelSettings) {
  /** @type {Set<string>} kept here too, so blocked storage cannot make the tip repeat every turn */
  const shown = new Set();

  return (telemetry) => {
    const ms = Number(telemetry.llm_thinking_ms);
    if (!onModelSettings || !(ms >= LONG_THINKING_MS)) return;
    // Turning it down did not help: say that instead, also once.
    const turnedDown = ['none', 'minimal', 'low'].includes(telemetry.reasoning_effort);
    const kind = turnedDown ? 'model' : 'effort';
    let seen = shown.has(kind);
    try { seen = seen || (localStorage.getItem(SEEN_KEY) || '').split(',').includes(kind); } catch {}
    if (seen) return;
    shown.add(kind);
    try { localStorage.setItem(SEEN_KEY, [localStorage.getItem(SEEN_KEY), kind].filter(Boolean).join(',')); } catch {}
    const waited = `模型开口前思考了 ${Math.round(ms / 1000)} 秒。`;
    // Before 0.12.4 Ollama ignores or cannot read "none", so the model goes on thinking.
    const cannotStop = telemetry.reasoning_effort === 'none'
      ? '思考强度已经关闭，模型还是想了很久。本机 Ollama 要 0.12.4 或更高版本才关得掉，请先更新；也可以换一个不思考的模型'
      : '思考强度已经调低，这个模型还是会想很久；换一个不思考的模型，角色会开口更快';
    showToast(
      turnedDown
        ? `${waited}${cannotStop}`
        : `${waited}想让角色更快开口，可以在「对话模型」的「更多设置」里把「思考强度」设为「关闭」（本机 Ollama 要 0.12.4 或更高版本），或换一个不思考的模型`,
      'info',
      { actionLabel: '去设置', onAction: onModelSettings },
    );
  };
}
