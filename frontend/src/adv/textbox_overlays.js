// @ts-check
/**
 * textbox_overlays.js - Error and demo-ending view helpers for the ADV textbox.
 */

/**
 * @param {{
 *   speechViewEl: HTMLElement,
 *   inputWrapEl: HTMLElement,
 *   errorWrapEl: HTMLElement,
 *   errorMessageEl: HTMLElement,
 *   errorActionsEl: HTMLElement,
 *   demoEndEl: HTMLElement,
 *   demoEndMsgEl: HTMLElement,
 *   demoEndActionsEl: HTMLElement,
 *   listen: (el: EventTarget, type: string, handler: EventListener, disposers?: Array<() => void>) => void,
 *   isOverlayBlocked: () => boolean,
 *   resetBeforeOverlay: () => void,
 * }} deps
 */
export function createTextboxOverlays(deps) {
  const {
    speechViewEl,
    inputWrapEl,
    errorWrapEl,
    errorMessageEl,
    errorActionsEl,
    demoEndEl,
    demoEndMsgEl,
    demoEndActionsEl,
    listen,
    isOverlayBlocked,
    resetBeforeOverlay,
  } = deps;

  /** @type {Array<() => void>} */
  const errorDisposers = [];
  /** @type {Array<() => void>} */
  const demoEndDisposers = [];

  function clearError() {
    for (const off of errorDisposers.splice(0)) off();
    errorActionsEl.innerHTML = '';
    errorMessageEl.textContent = '';
    errorWrapEl.classList.add('is-hidden');
    speechViewEl.classList.remove('is-hidden');
  }

  function clearDemoEnd() {
    for (const off of demoEndDisposers.splice(0)) off();
    demoEndActionsEl.innerHTML = '';
    demoEndMsgEl.textContent = '';
    demoEndEl.classList.add('is-hidden');
  }

  /** @param {{ message?: string, actions?: Array<{ label?: string, run?: () => void }> }} [opts] */
  function showError({ message = '', actions = [] } = {}) {
    resetBeforeOverlay();
    clearError();

    errorMessageEl.textContent = message;
    errorActionsEl.innerHTML = '';

    for (const act of actions) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'adv-error-btn';
      btn.textContent = act.label || '';
      listen(btn, 'click', (e) => {
        e.stopPropagation();
        act.run?.();
      }, errorDisposers);
      errorActionsEl.appendChild(btn);
    }

    speechViewEl.classList.add('is-hidden');
    inputWrapEl.classList.add('is-hidden');
    errorWrapEl.classList.remove('is-hidden');
  }

  /** @param {{ message?: string, actions?: Array<{ id?: string, label?: string, run?: () => void }> }} [opts] */
  function showDemoEnd({ message = '', actions = [] } = {}) {
    resetBeforeOverlay();
    clearError();
    clearDemoEnd();

    demoEndMsgEl.textContent = message;
    demoEndActionsEl.innerHTML = '';

    /** @type {HTMLButtonElement | null} */
    let firstButton = null;
    actions.forEach((act, idx) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = idx === 0 ? 'adv-demo-end-btn is-primary' : 'adv-demo-end-btn';
      if (act.id) btn.dataset.demoEndAction = act.id;
      btn.textContent = act.label || '';
      listen(btn, 'click', (e) => {
        e.stopPropagation();
        act.run?.();
      }, demoEndDisposers);
      demoEndActionsEl.appendChild(btn);
      if (idx === 0) firstButton = btn;
    });

    speechViewEl.classList.add('is-hidden');
    inputWrapEl.classList.add('is-hidden');
    errorWrapEl.classList.add('is-hidden');
    demoEndEl.classList.remove('is-hidden');
    if (firstButton && !isOverlayBlocked()) {
      try { /** @type {HTMLButtonElement} */ (firstButton).focus?.({ preventScroll: true }); } catch {}
    }
  }

  return { showError, clearError, showDemoEnd, clearDemoEnd };
}
