// @ts-check
/**
 * adv_resize_controller.js - Throttled viewport resize & relayout controller for ADV stage.
 */

const RELAYOUT_STATES = ['revealing', 'waiting_advance', 'waiting_audio'];

/**
 * @param {{
 *   player: any,
 *   textbox: any,
 *   getCurrentLine: () => any,
 *   isDestroyed: () => boolean,
 *   raf: (cb: FrameRequestCallback) => number,
 *   cancelRaf: (id: number) => void,
 * }} deps
 */
export function createAdvResizeController(deps) {
  const { player, textbox, getCurrentLine, isDestroyed, raf, cancelRaf } = deps;

  let relayoutLine = null;
  let activeState = player.state;
  let resizeRafId = null;
  let resizeTrailing = false;

  function cancelResizeThrottle() {
    if (resizeRafId !== null) {
      cancelRaf(resizeRafId);
      resizeRafId = null;
    }
    resizeTrailing = false;
  }

  function relayout() {
    const currentLine = getCurrentLine();
    if (!currentLine || !RELAYOUT_STATES.includes(player.state)) return;
    if (player.hidden) { relayoutLine = currentLine; return; }
    relayoutLine = null;
    const wasRevealing = player.state === 'revealing';
    const pages = player.repaginate();
    textbox.reflow({ pageIndex: player.page, pages });
    if (wasRevealing) player.advance();
  }

  function flushRelayout() {
    const hasPendingTrailing = resizeTrailing;
    cancelResizeThrottle();
    const currentLine = getCurrentLine();
    if ((relayoutLine && relayoutLine === currentLine) || hasPendingTrailing) relayout();
  }

  function handleViewportResize() {
    if (isDestroyed()) return;
    const currentLine = getCurrentLine();
    if (currentLine && player.state === 'suspended' && RELAYOUT_STATES.includes(activeState)) {
      relayoutLine = currentLine;
      return;
    }
    if (!currentLine || !RELAYOUT_STATES.includes(player.state)) return;
    if (player.hidden) {
      relayoutLine = currentLine;
      return;
    }
    if (resizeRafId !== null) {
      resizeTrailing = true;
      return;
    }
    relayout();
    resizeRafId = raf(() => {
      resizeRafId = null;
      if (isDestroyed()) return;
      if (resizeTrailing) {
        resizeTrailing = false;
        handleViewportResize();
      }
    });
  }

  function onPlayerState(state) {
    if (state === 'suspended') return;
    activeState = state;
    if (!relayoutLine) return;
    const currentLine = getCurrentLine();
    if (relayoutLine === currentLine && RELAYOUT_STATES.includes(state)) queueMicrotask(flushRelayout);
    else relayoutLine = null;
  }

  return {
    cancelResizeThrottle,
    flushRelayout,
    handleViewportResize,
    onPlayerState,
    setRelayoutLine: (line) => { relayoutLine = line; },
  };
}
