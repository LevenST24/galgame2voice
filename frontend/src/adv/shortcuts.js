// @ts-check
/**
 * shortcuts.js - ADV shortcut keys and gestures handler.
 *
 * Implements §3.4 shortcuts table and interaction gestures:
 * - Enter, Space, left click -> advance (or unhide if hidden)
 * - Right click -> toggle hide (except inside editor)
 * - Wheel up -> LOG (except over input/overlay, or with Ctrl held to zoom)
 * - Esc -> close overlay, unhide, or stop generation
 * - Ctrl+K -> new session
 * - Hold Ctrl -> skip-hold-start / skip-hold-end (Ctrl alone for CTRL_SKIP_DELAY_MS; a Ctrl chord or
 *   Ctrl+wheel, such as browser zoom, cancels it)
 * - F5 -> LOG only when stageFocused; otherwise native reload
 * - Letter shortcuts (A, F, R, S, L, H, T, X) suppressed in input/composing
 * - Function keys (F6, F7, F9) suppressed in input
 */

// Ctrl must be held on its own this long before hold-skip starts, so Ctrl+=/-/0, Ctrl+wheel zoom
// and other Ctrl shortcuts never fast-forward the reply.
export const CTRL_SKIP_DELAY_MS = 280;

function isInputElement(el) {
  if (!el || typeof el.tagName !== 'string') return false;
  const tag = el.tagName.toUpperCase();
  if (tag === 'INPUT' || tag === 'TEXTAREA') return true;
  if (el.isContentEditable) return true;
  return false;
}

function isInteractive(el) {
  return Boolean(el?.closest?.('button, a[href], input, textarea, select, [role="button"], [contenteditable]'));
}

// A held key repeats its keydown. These act once per press, so holding H or A does not flicker
// the window or auto mode, and holding Esc to close the LOG does not then stop the reply.
const ONCE_PER_PRESS = new Set([
  'toggle_auto', 'toggle_skip', 'toggle_hide', 'unhide', 'swap_languages', 'replay_voice',
  'log', 'settings', 'close_overlay', 'stop', 'input', 'save_moment', 'saves',
]);

/**
 * Pure decision function mapping an input event and state context to an action string or null.
 *
 * @param {object} event Synthetic or native event
 * @param {object} [context]
 * @param {boolean} [context.inInput]
 * @param {boolean} [context.composing]
 * @param {boolean} [context.overlayOpen]
 * @param {boolean} [context.stageFocused]
 * @param {boolean} [context.hidden]
 * @param {boolean} [context.subtitleNone]
 * @param {boolean} [context.playerInput]
 * @returns {string | null} Action name, or null if unhandled
 */
export function decide(event, context = {}) {
  const action = decideAction(event, context);
  if (action && event.type === 'keydown' && event.repeat && ONCE_PER_PRESS.has(action)) {
    // Still swallow the key, so a held F6 or F7 does not reach the browser.
    event.preventDefault?.();
    return null;
  }
  return action;
}

function decideAction(event, context) {
  if (!event) return null;

  const inInput = !!context.inInput || !!context.playerInput;
  const composing = !!context.composing || !!event.isComposing || event.keyCode === 229;
  const overlayOpen = !!context.overlayOpen;
  const stageFocused = !!context.stageFocused;
  const hidden = !!context.hidden;
  const subtitleNone = !!context.subtitleNone;

  // Nothing is handled during IME composition
  if (composing) {
    return null;
  }

  // Handle blur (window loss of focus) to clear temporary skip
  if (event.type === 'blur') {
    return 'skip-hold-end';
  }

  // Handle Ctrl release for temporary skip
  if (event.type === 'keyup') {
    if (event.key === 'Control') {
      if (!inInput) {
        return 'skip-hold-end';
      }
    }
    return null;
  }

  // Handle keydown events
  if (event.type === 'keydown') {
    // Hold Ctrl for temporary skip. Not behind an open LOG or panel: Ctrl+C there copies text,
    // and must not fast-forward the lines behind it.
    if (event.key === 'Control') {
      if (event.repeat || overlayOpen) return null;
      if (!inInput) {
        return 'skip-hold-start';
      }
      return null;
    }

    // Ctrl+K: new session outside composition. A held key or an open overlay only swallows it,
    // so neither starts another session nor falls through to the browser's search shortcut.
    if ((event.ctrlKey || event.metaKey) && (event.key === 'k' || event.key === 'K')) {
      if (event.repeat || overlayOpen) {
        event.preventDefault?.();
        return null;
      }
      return 'new_session';
    }

    // Escape: close overlay, unhide, or stop generation
    if (event.key === 'Escape') {
      if (overlayOpen) {
        return 'close_overlay';
      }
      if (hidden) {
        return 'unhide';
      }
      return 'stop';
    }

    if (event.key === 'F5' && event.repeat && stageFocused) {
      event.preventDefault?.();
      return null;
    }

    if (overlayOpen) return null;

    // Enter & Space: advance dialogue outside input; restore window if hidden
    if (event.key === 'Enter' || event.key === ' ') {
      if (isInteractive(event.target)) return null;
      if (hidden) return 'unhide';
      if (inInput) {
        // Native editor handling (Enter sends, Shift+Enter newlines, Space types space)
        return null;
      }
      return 'advance';
    }

    // Function keys
    if (event.key === 'F5') {
      // F5 is LOG only when stage is focused; otherwise allow browser reload
      if (stageFocused) {
        return 'log';
      }
      return null;
    }

    if (event.key === 'F6') {
      if (inInput) return null;
      return 'toggle_auto';
    }

    if (event.key === 'F7') {
      if (inInput) return null;
      return 'toggle_skip';
    }

    if (event.key === 'F8') {
      // Settings: available outside IME composition, preserves draft
      return 'settings';
    }

    if (event.key === 'F9') {
      if (inInput) return null;
      return 'replay_voice';
    }

    // Letter shortcuts: suppressed if modifier keys (Ctrl/Alt/Meta) are active, or when in input
    if (event.ctrlKey || event.altKey || event.metaKey) {
      return null;
    }

    const key = event.key ? event.key.toLowerCase() : '';
    if (hidden && key === 'h') return 'unhide';

    if (inInput) {
      return null;
    }
    switch (key) {
      case 'a':
        return 'toggle_auto';
      case 'f':
        return 'toggle_skip';
      case 'r':
        return 'log';
      case 's':
        return 'save_moment';
      case 'l':
        return 'saves';
      case 'h':
        return 'toggle_hide';
      case 't':
        return hidden ? null : 'input';
      case 'x':
        if (subtitleNone) return null;
        return 'swap_languages';
      default:
        return null;
    }
  }

  // Right click (contextmenu)
  if (overlayOpen) return null;
  if (event.type === 'contextmenu') {
    if (hidden) return 'unhide';
    if (inInput) {
      // Keep native context menu inside editor
      return null;
    }
    return 'toggle_hide';
  }

  // Wheel up -> LOG
  if (event.type === 'wheel') {
    // Ctrl+wheel and a touchpad pinch (sent as a wheel with ctrlKey) zoom the page.
    if (event.ctrlKey || event.metaKey) return null;
    if (event.deltaY < 0) {
      // Scrolled up
      if (context.inInput || overlayOpen) {
        return null;
      }
      const errorMessage = event.target?.closest?.('.adv-error-message');
      if (errorMessage && (errorMessage.scrollTop > 0 || errorMessage.scrollHeight > errorMessage.clientHeight)) {
        return null;
      }
      return 'log';
    }
    return null;
  }

  // Left click
  if (event.type === 'click') {
    if (event.button !== undefined && event.button !== 0) {
      return null;
    }
    if (hidden && !isInteractive(event.target)) return 'unhide';
    if (inInput) {
      return null;
    }

    const t = event.target;
    if (t) {
      if (isInputElement(t)) return null;

      if (typeof t.closest === 'function') {
        if (t.closest('input, textarea, [contenteditable="true"], .adv-player-input-wrap')) return null;
        if (t.closest('.adv-quick-menu, .adv-quick-menu-strip, .adv-layer-quickmenu')) return null;
        if (t.closest('.adv-error-actions, .adv-demo-end, .adv-demo-end-actions, .adv-choices')) return null;
        if (t.closest('.adv-shell') && !t.closest('.adv-stage')) return null;
      }
      if (t.classList?.contains?.('adv-shell')) return null;
      if (t.classList?.contains?.('adv-quick-menu') || t.classList?.contains?.('adv-quick-menu-strip')) return null;
    }

    if (hidden) {
      return 'unhide';
    }
    return 'advance';
  }

  return null;
}

/**
 * Creates shortcut and gesture event listeners on a target element (e.g. window or stage).
 *
 * @param {EventTarget & { querySelector?: (selector: string) => Element | null, ownerDocument?: EventTarget | null }} target
 * @param {object} [options]
 * @param {() => any} [options.getContext]
 * @param {(action: string, event: Event) => void} [options.onAction]
 * @param {{ setTimeout: (fn: () => void, ms: number) => any, clearTimeout: (id: any) => void }} [options.clock]
 * @returns {object} { destroy }
 */
export function createShortcuts(target, { getContext, onAction,
  clock = { setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout: id => clearTimeout(id) },
} = {}) {
  let hold = null, origin = null, consumed = false;
  let ctrlTimer = null, ctrlSkipping = false;
  function stopCtrlTimer() {
    if (ctrlTimer !== null) clock.clearTimeout(ctrlTimer);
    ctrlTimer = null;
  }
  function cancelCtrlSkip(event) {
    stopCtrlTimer();
    if (ctrlSkipping) { ctrlSkipping = false; onAction?.('skip-hold-end', event); }
  }
  const heldClicks = new WeakSet();
  function cancelHold() {
    if (hold !== null) clock.clearTimeout(hold);
    hold = null; origin = null;
  }
  function pointerDown(event) {
    cancelHold(); consumed = false;
    if (event.pointerType !== 'touch' || event.isPrimary === false || isInteractive(event.target) ||
        event.target?.closest?.('.adv-layer-overlay')) return;
    origin = { x: event.clientX, y: event.clientY };
    hold = clock.setTimeout(() => {
      hold = null; origin = null;
      const context = getContext?.() || {};
      const action = decide({ type: 'contextmenu', target: event.target }, context);
      if (action) { consumed = true; onAction?.(action, event); }
    }, 500);
  }
  function pointerMove(event) {
    if (origin && Math.hypot(event.clientX - origin.x, event.clientY - origin.y) > 10) cancelHold();
  }
  function suppressHoldClick(event) {
    if (consumed && (event.type === 'click' || event.type === 'contextmenu')) {
      heldClicks.add(event);
      event.preventDefault(); event.stopPropagation();
      if (event.type === 'click') consumed = false;
      return true;
    }
    return false;
  }
  function contextFor(event) {
    const baseContext = getContext?.() || {};
    const targetEl = event.target;

    const inInput = baseContext.inInput ?? isInputElement(targetEl);
    let stageFocused = baseContext.stageFocused;
    if (typeof stageFocused === 'function') {
      stageFocused = stageFocused();
    }
    if (stageFocused === undefined && typeof document !== 'undefined') {
      const stageEl = baseContext.stage || document.querySelector?.('.adv-stage') || (typeof target.querySelector === 'function' ? target.querySelector('.adv-stage') : null);
      const activeEl = document.activeElement;
      if (stageEl && activeEl) {
        stageFocused = (activeEl === stageEl) || (typeof stageEl.contains === 'function' && stageEl.contains(activeEl));
      } else {
        stageFocused = false;
      }
    }

    return {
      ...baseContext,
      inInput,
      stageFocused: !!stageFocused,
    };
  }
  function handleEvent(event) {
    if (heldClicks.has(event)) return;
    if (suppressHoldClick(event)) return;
    const touchContextMenu = event.type === 'contextmenu' && hold !== null;
    if (touchContextMenu) cancelHold();
    if (event.type === 'blur') { cancelHold(); consumed = false; }
    // Another key or the wheel while Ctrl is down is a Ctrl shortcut (zoom, copy, ...), not a hold.
    if ((event.type === 'keydown' && event.key !== 'Control' && event.ctrlKey) ||
        (event.type === 'wheel' && event.ctrlKey)) cancelCtrlSkip(event);
    if (event.type === 'blur' || (event.type === 'keyup' && event.key === 'Control')) {
      stopCtrlTimer(); ctrlSkipping = false;
    }
    const context = contextFor(event);

    let action = decide(event, context);
    if (action === 'skip-hold-start') {
      stopCtrlTimer();
      if (!event.shiftKey && !event.altKey && !event.metaKey) {
        ctrlTimer = clock.setTimeout(() => {
          ctrlTimer = null;
          if (decide(event, contextFor(event)) !== 'skip-hold-start') return;
          ctrlSkipping = true;
          onAction?.('skip-hold-start', event);
        }, CTRL_SKIP_DELAY_MS);
        event.preventDefault?.();
      }
      action = null;
    }
    if (action) {
      if (touchContextMenu) consumed = true;
      if (typeof event.preventDefault === 'function') {
        event.preventDefault();
      }
      onAction?.(action, event);
    }
  }

  const events = ['keydown', 'keyup', 'contextmenu', 'wheel', 'click', 'blur'];
  // Consume the synthetic tap before a textbox child can advance it.
  const captureHoldClick = event => { suppressHoldClick(event); };
  target.addEventListener('click', captureHoldClick, true);
  const pointers = { pointerdown: pointerDown, pointermove: pointerMove,
    pointerup: cancelHold, pointercancel: cancelHold };
  for (const [name, handler] of Object.entries(pointers)) target.addEventListener(name, handler);
  for (const name of events) {
    target.addEventListener(name, handleEvent, name === 'wheel' ? { passive: false } : undefined);
  }

  const windowBlurHandler = (target !== globalThis && typeof globalThis.addEventListener === 'function')
    ? handleEvent
    : null;
  if (windowBlurHandler) {
    globalThis.addEventListener('blur', windowBlurHandler);
  }
  // Catch Ctrl+wheel zoom even when the pointer is over the letterbox outside target.
  const ctrlWheelTarget = target === globalThis
    ? null
    : (typeof target.ownerDocument?.addEventListener === 'function'
      ? target.ownerDocument
      : (typeof globalThis.addEventListener === 'function' ? globalThis : null));
  const ctrlWheelHandler = ctrlWheelTarget
    ? (/** @type {any} */ event) => { if (event.ctrlKey) cancelCtrlSkip(event); }
    : null;
  if (ctrlWheelTarget && ctrlWheelHandler) {
    ctrlWheelTarget.addEventListener('wheel', ctrlWheelHandler, { capture: true, passive: true });
  }

  function destroy() {
    cancelHold();
    stopCtrlTimer();
    target.removeEventListener('click', captureHoldClick, true);
    for (const [name, handler] of Object.entries(pointers)) target.removeEventListener(name, handler);
    for (const name of events) {
      target.removeEventListener(name, handleEvent);
    }
    if (windowBlurHandler) {
      globalThis.removeEventListener('blur', windowBlurHandler);
    }
    if (ctrlWheelTarget && ctrlWheelHandler) {
      ctrlWheelTarget.removeEventListener('wheel', ctrlWheelHandler, { capture: true });
    }
  }

  return {
    destroy,
  };
}
