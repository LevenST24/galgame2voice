// @ts-check
/**
 * textbox_dom.js - DOM construction for the ADV textbox component.
 */

export const INPUT_PLACEHOLDER = '请输入你的回答（Enter 发送，Shift+Enter 换行）';
// The reply text is all in, while its last voice lines are still being made:
// the player can send right away to skip the remaining tail voice, or keep writing.
export const VOICE_INTERRUPT_PLACEHOLDER = '语音还在准备，可直接发送下一句（发送将跳过剩余语音）';
export const VOICE_WAIT_PLACEHOLDER = '语音还在准备，可以先写下一句';

/**
 * Builds the ADV textbox DOM tree inside `container` and returns element refs.
 * @param {HTMLElement} container
 * @param {{ isOverlayOpen?: () => boolean }} [opts]
 */
export function buildTextboxDom(container, opts = {}) {
  const rootEl = document.createElement('div');
  rootEl.className = 'adv-textbox-root';

  const bandEl = document.createElement('div');
  bandEl.className = 'adv-band';
  bandEl.setAttribute('aria-hidden', 'true');

  const faceSlot = document.createElement('div');
  faceSlot.className = 'adv-face-slot';
  faceSlot.setAttribute('aria-hidden', 'true');

  const namePlateEl = document.createElement('div');
  namePlateEl.className = 'adv-name-plate';

  const bracketLeft = document.createElement('span');
  bracketLeft.className = 'adv-name-bracket adv-name-bracket-left';
  bracketLeft.setAttribute('aria-hidden', 'true');
  bracketLeft.textContent = '【';

  const nameTextEl = document.createElement('span');
  nameTextEl.className = 'adv-name-text';

  const bracketRight = document.createElement('span');
  bracketRight.className = 'adv-name-bracket adv-name-bracket-right';
  bracketRight.setAttribute('aria-hidden', 'true');
  bracketRight.textContent = '】';

  namePlateEl.appendChild(bracketLeft);
  namePlateEl.appendChild(nameTextEl);
  namePlateEl.appendChild(bracketRight);

  const textColumnEl = document.createElement('div');
  textColumnEl.className = 'adv-text-column';

  const measurerEl = document.createElement('div');
  measurerEl.className = 'adv-text-measurer';
  measurerEl.setAttribute('aria-hidden', 'true');
  textColumnEl.appendChild(measurerEl);

  const subMeasurerEl = document.createElement('div');
  subMeasurerEl.className = 'adv-subtitle-measurer';
  subMeasurerEl.setAttribute('aria-hidden', 'true');
  textColumnEl.appendChild(subMeasurerEl);

  const speechViewEl = document.createElement('div');
  speechViewEl.className = 'adv-speech-view';

  const primaryTextEl = document.createElement('div');
  primaryTextEl.className = 'adv-primary-text';
  primaryTextEl.setAttribute('role', 'text');

  const subtitleTextEl = document.createElement('div');
  subtitleTextEl.className = 'adv-subtitle-text';
  subtitleTextEl.setAttribute('role', 'text');

  const thinkingDotsEl = document.createElement('span');
  thinkingDotsEl.className = 'adv-thinking-dots is-hidden';
  thinkingDotsEl.setAttribute('aria-hidden', 'true');
  thinkingDotsEl.textContent = '……';

  const waitHintEl = document.createElement('span');
  waitHintEl.className = 'adv-wait-hint is-hidden';
  waitHintEl.setAttribute('aria-hidden', 'true');
  waitHintEl.textContent = '语音还在准备，点击可先看文字';

  speechViewEl.appendChild(primaryTextEl);
  speechViewEl.appendChild(subtitleTextEl);
  speechViewEl.appendChild(thinkingDotsEl);
  speechViewEl.appendChild(waitHintEl);

  const inputWrapEl = document.createElement('div');
  inputWrapEl.className = 'adv-player-input-wrap is-hidden';

  const textareaEl = document.createElement('textarea');
  textareaEl.className = 'adv-player-textarea';
  textareaEl.rows = 2;
  textareaEl.maxLength = 4000;
  textareaEl.placeholder = INPUT_PLACEHOLDER;

  function isOverlayBlocked() {
    /** @type {any} */
    let cur = rootEl;
    while (cur) {
      if (cur.inert || (cur.getAttribute?.('inert') ?? null) !== null) return true;
      cur = cur.parentNode;
    }
    if (container) {
      /** @type {any} */
      let curC = container;
      while (curC) {
        if (curC.inert || (curC.getAttribute?.('inert') ?? null) !== null) return true;
        curC = curC.parentNode;
      }
    }
    return Boolean(opts.isOverlayOpen?.());
  }

  const origTextareaFocus = textareaEl.focus;
  if (typeof origTextareaFocus === 'function') {
    textareaEl.focus = function (...args) {
      if (isOverlayBlocked()) return;
      return origTextareaFocus.apply(this, args);
    };
  }

  const playerControlsEl = document.createElement('div');
  playerControlsEl.className = 'adv-player-controls';

  const micBtn = document.createElement('button');
  micBtn.type = 'button';
  micBtn.className = 'adv-player-mic-btn';
  micBtn.title = '语音输入';
  micBtn.setAttribute('aria-label', '语音输入');
  micBtn.innerHTML = '<svg viewBox="0 0 24 24" class="adv-icon"><path d="M12 14c1.66 0 3-1.34 3-3V5c0-1.66-1.34-3-3-3S9 3.34 9 5v6c0 1.66 1.34 3 3 3z" fill="currentColor"/><path d="M17 11c0 2.76-2.24 5-5 5s-5-2.24-5-5H5c0 3.53 2.61 6.43 6 6.92V21h2v-3.08c3.39-.49 6-3.39 6-6.92h-2z" fill="currentColor"/></svg>';

  const sendBtn = document.createElement('button');
  sendBtn.type = 'button';
  sendBtn.className = 'adv-player-send-btn';
  sendBtn.title = '发送 (Enter)';
  sendBtn.setAttribute('aria-label', '发送');
  sendBtn.innerHTML = '<svg viewBox="0 0 24 24" class="adv-icon"><path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z" fill="currentColor"/></svg>';

  playerControlsEl.appendChild(micBtn);
  playerControlsEl.appendChild(sendBtn);
  inputWrapEl.appendChild(textareaEl);
  inputWrapEl.appendChild(playerControlsEl);

  const errorWrapEl = document.createElement('div');
  errorWrapEl.className = 'adv-error-wrap is-hidden';
  errorWrapEl.setAttribute('role', 'alert');

  const errorMessageEl = document.createElement('span');
  errorMessageEl.className = 'adv-error-message';

  const errorActionsEl = document.createElement('div');
  errorActionsEl.className = 'adv-error-actions';

  errorWrapEl.appendChild(errorMessageEl);
  errorWrapEl.appendChild(errorActionsEl);

  const demoEndEl = document.createElement('div');
  demoEndEl.className = 'adv-demo-end is-hidden';
  demoEndEl.setAttribute('role', 'region');
  demoEndEl.setAttribute('aria-label', '离线体验结束');

  const demoEndMsgEl = document.createElement('p');
  demoEndMsgEl.className = 'adv-demo-end-message';

  const demoEndActionsEl = document.createElement('div');
  demoEndActionsEl.className = 'adv-demo-end-actions';

  demoEndEl.appendChild(demoEndMsgEl);
  demoEndEl.appendChild(demoEndActionsEl);

  textColumnEl.appendChild(speechViewEl);
  textColumnEl.appendChild(inputWrapEl);
  textColumnEl.appendChild(errorWrapEl);
  textColumnEl.appendChild(demoEndEl);

  const clickGlyphEl = document.createElement('div');
  clickGlyphEl.className = 'adv-click-glyph is-hidden';
  clickGlyphEl.setAttribute('aria-hidden', 'true');
  clickGlyphEl.innerHTML = '<svg viewBox="0 0 32 32" class="adv-glyph-svg"><path d="M 6 26 C 8 20 12 14 18 10 C 24 6 28 5 28 5 C 28 5 27 10 23 15 C 19 20 14 24 7 27 Z" fill="currentColor"/><path d="M 12 21 C 15 17 18 14 23 12" fill="none" stroke="#ffffff" stroke-width="1.5" stroke-linecap="round"/><circle cx="26" cy="7" r="2" fill="#ffe27a"/></svg>';

  const voiceDisplayEl = document.createElement('div');
  voiceDisplayEl.className = 'adv-voice-display is-hidden';
  voiceDisplayEl.setAttribute('aria-hidden', 'true');

  const voiceLabelEl = document.createElement('span');
  voiceLabelEl.className = 'adv-voice-label';
  voiceLabelEl.textContent = '语音';

  const voiceMeterEl = document.createElement('div');
  voiceMeterEl.className = 'adv-voice-meter';
  for (let i = 1; i <= 5; i++) {
    const bar = document.createElement('span');
    bar.className = `adv-voice-bar bar-${i}`;
    voiceMeterEl.appendChild(bar);
  }

  const voiceProgressEl = document.createElement('span');
  voiceProgressEl.className = 'adv-voice-progress';

  voiceDisplayEl.appendChild(voiceLabelEl);
  voiceDisplayEl.appendChild(voiceMeterEl);
  voiceDisplayEl.appendChild(voiceProgressEl);

  const liveRegionEl = document.createElement('div');
  liveRegionEl.className = 'adv-live-region';
  liveRegionEl.setAttribute('aria-live', 'polite');
  liveRegionEl.setAttribute('aria-atomic', 'true');

  rootEl.appendChild(bandEl);
  rootEl.appendChild(faceSlot);
  rootEl.appendChild(namePlateEl);
  rootEl.appendChild(textColumnEl);
  rootEl.appendChild(clickGlyphEl);
  rootEl.appendChild(voiceDisplayEl);
  rootEl.appendChild(liveRegionEl);

  if (container) {
    container.appendChild(rootEl);
  }

  return {
    rootEl,
    bandEl,
    faceSlot,
    namePlateEl,
    bracketLeft,
    bracketRight,
    nameTextEl,
    textColumnEl,
    measurerEl,
    subMeasurerEl,
    speechViewEl,
    primaryTextEl,
    subtitleTextEl,
    thinkingDotsEl,
    waitHintEl,
    inputWrapEl,
    textareaEl,
    micBtn,
    sendBtn,
    errorWrapEl,
    errorMessageEl,
    errorActionsEl,
    demoEndEl,
    demoEndMsgEl,
    demoEndActionsEl,
    clickGlyphEl,
    voiceDisplayEl,
    voiceProgressEl,
    liveRegionEl,
    isOverlayBlocked,
  };
}
