// @ts-check
/**
 * textbox.js - ADV message window component and line_player render adapter.
 */

import { useTextSize } from './text_size.js';
import { createPicturePick, PICTURE_ONLY } from './picture_pick.js';
import { createKeyboardFit } from './keyboard_fit.js';
import { createStagePicture } from './stage_picture.js';
import { splitGraphemes, countGraphemes } from './graphemes.js';
import { paginate as purePaginate, pairSubtitle, pairToFit } from './paginate.js';

/** What the player "says" to let the character speak instead, as a silent galgame hero does. */
export const SILENCE = '……';

const QUOTE_PAIRS = /** @type {Record<string, string>} */ ({ '「': '」', '『': '』', '“': '”', '"': '"' });
const CLOSING_TO_OPEN = /** @type {Record<string, string>} */ ({ '」': '「', '』': '『', '”': '“', '"': '"' });
/** End marks that may follow a closing quote without making it an inner quotation. */
const TRAILING_MARKS = /[。．.！!？?…～〜~、，,]+$/u;
const STAGE_DIRECTION_ONLY = /^(?:[（(][^（）()]+[）)]\s*)+$/u;
/** @param {string} text */
const stripTrailingMarks = (text) => text.replace(TRAILING_MARKS, '').trimEnd();

/**
 * How a line's own quote marks sit around it:
 * 'whole' when one pair encloses the whole line, perhaps followed by end marks or another whole quote,
 * 'open' when the first opener is never closed,
 * 'close' when the line ends on a closer (perhaps followed by end marks) that has no opener, and 'none' otherwise.
 * An inner quotation at either end (「笨蛋」什么的 / 就是「笨蛋」) is 'none'.
 * @param {string} trimmed
 */
function outerQuoteShape(trimmed) {
  const open = trimmed[0];
  const close = QUOTE_PAIRS[open];
  if (close) {
    let closeIndex = -1;
    if (open === close) {
      closeIndex = trimmed.indexOf(close, 1);
      if (closeIndex === -1) return 'open';
    } else {
      let depth = 0;
      for (let i = 0; i < trimmed.length; i++) {
        if (trimmed[i] === open) depth++;
        else if (trimmed[i] === close && --depth === 0) {
          closeIndex = i;
          break;
        }
      }
      if (depth > 0) return 'open';
    }
    if (closeIndex > 0) {
      // 「好啊」。 and 「等等！」「听我说！」 are already quoted as a whole.
      const rest = trimmed.slice(closeIndex + 1).trimStart();
      if (!stripTrailingMarks(rest) || (rest[0] in QUOTE_PAIRS && outerQuoteShape(rest) === 'whole')) {
        return 'whole';
      }
    }
  }
  const core = stripTrailingMarks(trimmed);
  const last = core.at(-1) || '';
  const opener = CLOSING_TO_OPEN[last];
  if (!opener) return 'none';
  if (opener === last) return (core.split(last).length - 1) % 2 === 1 ? 'close' : 'none';
  let depth = 0;
  for (let i = core.length - 1; i >= 0; i--) {
    if (core[i] === last) depth++;
    else if (core[i] === opener && --depth === 0) return 'none';
  }
  return 'close';
}

/**
 * Wraps text with display-only quotation marks if it is character speech
 * and not already enclosed in quotes. Never mutates the raw stored string.
 * @param {string} text
 * @param {string} mode
 */
export function formatDisplayQuote(text, mode) {
  if (!text) return '';
  if (mode !== 'character') return text;
  const trimmed = text.trim();
  // A line that is only a stage direction, （转过身去） or （笑）, is not something said aloud.
  if (STAGE_DIRECTION_ONLY.test(trimmed)) return text;
  switch (outerQuoteShape(trimmed)) {
    case 'whole': return text;
    case 'open': return `${text}${QUOTE_PAIRS[trimmed[0]]}`;
    case 'close': {
      const last = stripTrailingMarks(trimmed).at(-1) || '';
      return `${CLOSING_TO_OPEN[last] || '「'}${text}`;
    }
    default: return `「${text}」`;
  }
}

/**
 * Creates the ADV textbox inside container.
 *
 * @param {HTMLElement} container
 * @param {object} [opts]
 * @param {() => any} [opts.getSettings]
 * @param {() => boolean} [opts.isOverlayOpen]
 * @param {() => void} [opts.onAdvance]
 * @param {(text: string, voice?: null, picture?: string) => boolean} [opts.onSend] Return true only after accepting the send.
 * @param {() => void} [opts.onMic]
 * @param {{ has: (line: any) => boolean | null, toggle: (line: any) => void, refresh: () => void }} [opts.star] Keeps the line on screen
 * @param {() => void} [opts.onIdeas] The player wants a few lines to choose from
 * @param {(message: string) => void} [opts.onNotice]
 * @param {() => boolean} [opts.canFollowOn] Whether words sent early still make sense, now that the turn has ended.
 * @param {(action: string, data?: any) => void} [opts.onAction]
 * @param {any} [opts.clock]
 * @param {(query: string) => any} [opts.matchMedia]
 * @param {any} [opts.player]
 * @param {() => any} [opts.getPlayer]
 * @param {() => { line: any, speaker?: string } | null} [opts.getLastLine] What the character said last
 * @param {() => void} [opts.onOpening] The player wants to choose what a new chat begins with
 * @param {() => boolean} [opts.canRedo] Whether the last reply can be answered anew
 * @param {() => void} [opts.onRedo] The player wants another answer
 * @param {() => string} [opts.getOpener] Who could speak first in a chat nobody has spoken in yet, else ''
 * @param {(candidate: string) => boolean} [opts.fits]
 * @param {(candidate: string) => boolean} [opts.fitsSubtitle]
 * @returns {object} line_player render adapter + extras
 */
export function createTextbox(container, opts = {}) {
  const clock = opts.clock || {
    now: () => (typeof performance !== 'undefined' ? performance.now() : Date.now()),
    setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (id) => globalThis.clearTimeout(id),
  };

  const eventDisposers = [];
  const errorDisposers = [];
  const demoEndDisposers = [];
  function listen(el, type, handler, disposers = eventDisposers) {
    el.addEventListener(type, handler);
    disposers.push(() => el.removeEventListener(type, handler));
  }

  // Root wrapper
  const rootEl = document.createElement('div');
  rootEl.className = 'adv-textbox-root';
  useTextSize(rootEl);

  // 1. Gradient band
  const bandEl = document.createElement('div');
  bandEl.className = 'adv-band';
  bandEl.setAttribute('aria-hidden', 'true');

  // 2. Face window slot (x=0, y=696, w=450, h=404)
  const faceSlot = document.createElement('div');
  faceSlot.className = 'adv-face-slot';
  faceSlot.setAttribute('aria-hidden', 'true');

  // 3. Name plate (x=468, y=822, w=1120, h=48)
  const namePlateEl = document.createElement('div');
  namePlateEl.className = 'adv-name-plate';

  const bracketLeft = document.createElement('span');
  bracketLeft.hidden = true;
  bracketLeft.className = 'adv-name-bracket adv-name-bracket-left';
  bracketLeft.setAttribute('aria-hidden', 'true');
  bracketLeft.textContent = '【';

  const nameTextEl = document.createElement('span');
  nameTextEl.className = 'adv-name-text';

  const bracketRight = document.createElement('span');
  bracketRight.hidden = true;
  bracketRight.className = 'adv-name-bracket adv-name-bracket-right';
  bracketRight.setAttribute('aria-hidden', 'true');
  bracketRight.textContent = '】';

  namePlateEl.appendChild(bracketLeft);
  namePlateEl.appendChild(nameTextEl);
  namePlateEl.appendChild(bracketRight);

  // The input box covers the line it answers, so that line stays readable in the name row.
  const recallEl = document.createElement('span');
  recallEl.className = 'adv-name-recall is-hidden';
  namePlateEl.appendChild(recallEl);

  // A new chat is an empty stage with an empty box, so the same row offers to let the character begin.
  const openerBtn = document.createElement('button');
  const openingBtn = document.createElement('button');
  const redoBtn = document.createElement('button');
  redoBtn.textContent = '换个回答';
  redoBtn.title = '让角色重新回答上一句，可以说说想要什么样的';
  openingBtn.textContent = '设个开场';
  openingBtn.title = '选一个情景，从那里开始聊';
  for (const button of [openerBtn, openingBtn, redoBtn]) {
    button.type = 'button';
    button.className = 'adv-name-recall adv-name-opener is-hidden';
    Object.assign(button.style, {
      padding: '.15em .8em', border: '1px solid currentColor', borderRadius: '9em', background: 'none', cursor: 'pointer', pointerEvents: 'auto', flex: 'none',
    });
    namePlateEl.appendChild(button);
  }

  const starEl = document.createElement('button');
  starEl.type = 'button';
  starEl.className = 'adv-name-star';
  namePlateEl.appendChild(starEl);

  // 4. Text column
  const textColumnEl = document.createElement('div');
  textColumnEl.className = 'adv-text-column';

  // Hidden DOM measurer for paginate()
  const measurerEl = document.createElement('div');
  measurerEl.className = 'adv-text-measurer';
  measurerEl.setAttribute('aria-hidden', 'true');
  textColumnEl.appendChild(measurerEl);

  const subMeasurerEl = document.createElement('div');
  subMeasurerEl.className = 'adv-subtitle-measurer';
  subMeasurerEl.setAttribute('aria-hidden', 'true');
  textColumnEl.appendChild(subMeasurerEl);

  // Speech view (primary + subtitle + thinking)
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

  // While a line waits for its voice, the dots stay where the line will appear. This note
  // sits in the subtitle row and only fades in (CSS) once the wait has lasted a few seconds.
  const waitHintEl = document.createElement('span');
  waitHintEl.className = 'adv-wait-hint is-hidden';
  waitHintEl.setAttribute('aria-hidden', 'true');
  const VOICE_WAIT_HINT = '语音还在准备，点击可先看文字';
  waitHintEl.textContent = VOICE_WAIT_HINT;

  speechViewEl.appendChild(primaryTextEl);
  speechViewEl.appendChild(subtitleTextEl);
  speechViewEl.appendChild(thinkingDotsEl);
  speechViewEl.appendChild(waitHintEl);

  // Player input view
  const inputWrapEl = document.createElement('div');
  inputWrapEl.className = 'adv-player-input-wrap is-hidden';

  const textareaEl = document.createElement('textarea');
  textareaEl.className = 'adv-player-textarea';
  textareaEl.rows = 2;
  textareaEl.maxLength = 4000;
  // A phone keyboard has no Shift+Enter, and the note would fill the short box there.
  const touch = Boolean((opts.matchMedia || (query => globalThis.matchMedia?.(query)))('(pointer: coarse)')?.matches);
  const INPUT_PLACEHOLDER = touch ? '请输入你的回答' : '请输入你的回答（Enter 发送，Shift+Enter 换行）';
  textareaEl.setAttribute('enterkeyhint', 'send');
  // The reply text is all in, while its last voice lines are still being made:
  // the player can send right away to skip the remaining tail voice, or keep writing.
  const VOICE_INTERRUPT_PLACEHOLDER = '语音还在准备，可直接发送下一句（发送将跳过剩余语音）';
  const VOICE_WAIT_PLACEHOLDER = '语音还在准备，可以先写下一句';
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

  // An input that is hidden cannot hold focus. It would fall to the page body, where the stage's
  // shortcuts never see a key.
  function focusStage() {
    /** @type {HTMLElement | null | undefined} */ (rootEl.closest?.('.adv-stage'))?.focus({ preventScroll: true });
  }

  const showPicture = createStagePicture(rootEl, { onDismiss: focusStage });

  const origTextareaFocus = textareaEl.focus;
  if (typeof origTextareaFocus === 'function') {
    textareaEl.focus = function (...args) {
      if (isOverlayBlocked()) {
        return;
      }
      if (inputWrapEl.classList.contains('is-hidden')) return focusStage();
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

  const silentBtn = document.createElement('button');
  silentBtn.type = 'button';
  // The round outlined look is the mic's.
  silentBtn.className = 'adv-player-mic-btn adv-player-silent-btn';
  silentBtn.title = '不说话，让对方开口';
  silentBtn.setAttribute('aria-label', '不说话，让对方开口');
  silentBtn.innerHTML = '<svg viewBox="0 0 24 24" class="adv-icon"><path d="M6 10a2 2 0 100 4 2 2 0 000-4zm6 0a2 2 0 100 4 2 2 0 000-4zm6 0a2 2 0 100 4 2 2 0 000-4z" fill="currentColor"/></svg>';

  const ideasBtn = document.createElement('button');
  ideasBtn.type = 'button';
  ideasBtn.className = 'adv-player-mic-btn adv-player-ideas-btn';
  ideasBtn.title = '帮我想几句';
  ideasBtn.setAttribute('aria-label', '帮我想几句');
  ideasBtn.innerHTML = '<svg viewBox="0 0 24 24" class="adv-icon"><path d="M9 21c0 .55.45 1 1 1h4c.55 0 1-.45 1-1v-1H9v1zm3-19a7 7 0 00-4 12.74V17c0 .55.45 1 1 1h6c.55 0 1-.45 1-1v-2.26A7 7 0 0012 2z" fill="currentColor"/></svg>';

  const picture = createPicturePick({
    listen, onNotice: message => opts.onNotice?.(message), isAway: isOverlayBlocked,
    isOpen: () => !inputWrapEl.classList.contains('is-hidden') && !isOverlayBlocked(),
    onChange: () => { setQueued(false); opts.onAction?.('player_edit'); textareaEl.focus?.({ preventScroll: true }); },
  });

  createKeyboardFit({ field: textareaEl, root: rootEl, listen });

  playerControlsEl.appendChild(micBtn);
  playerControlsEl.appendChild(picture.button);
  playerControlsEl.appendChild(picture.input);
  playerControlsEl.appendChild(ideasBtn);
  playerControlsEl.appendChild(silentBtn);
  playerControlsEl.appendChild(sendBtn);

  inputWrapEl.appendChild(textareaEl);
  inputWrapEl.appendChild(playerControlsEl);

  // Error view
  const errorWrapEl = document.createElement('div');
  errorWrapEl.className = 'adv-error-wrap is-hidden';
  errorWrapEl.setAttribute('role', 'alert');

  const errorMessageEl = document.createElement('span');
  errorMessageEl.className = 'adv-error-message';

  const errorActionsEl = document.createElement('div');
  errorActionsEl.className = 'adv-error-actions';

  errorWrapEl.appendChild(errorMessageEl);
  errorWrapEl.appendChild(errorActionsEl);

  // Offline demo ending bar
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

  // 5. Click-wait glyph (x=1640, y=990, w=30, h=36)
  const clickGlyphEl = document.createElement('div');
  clickGlyphEl.className = 'adv-click-glyph is-hidden';
  clickGlyphEl.setAttribute('aria-hidden', 'true');
  clickGlyphEl.innerHTML = '<svg viewBox="0 0 32 32" class="adv-glyph-svg"><path d="M 6 26 C 8 20 12 14 18 10 C 24 6 28 5 28 5 C 28 5 27 10 23 15 C 19 20 14 24 7 27 Z" fill="currentColor"/><path d="M 12 21 C 15 17 18 14 23 12" fill="none" stroke="#ffffff" stroke-width="1.5" stroke-linecap="round"/><circle cx="26" cy="7" r="2" fill="#ffe27a"/></svg>';

  // 6. VOICE display (x=1710, y=988, w=160, h=28)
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

  // 7. Visually hidden aria-live polite region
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

  // State
  let currentSpeaker = { name: '', mode: 'character' };
  let currentLine = null;
  let currentPrimaryText = '';
  let currentSubText = '';
  let currentFullPageText = '';
  let currentPageIndex = 0;
  let pageRevealed = false;
  let currentSubPages = [];
  let reflowRevision = 0;
  let typewriterTimerId = null;
  let isHidden = false;
  let canSendInput = false;
  let voicePendingInput = false;
  // Sent while a reply was still on its way: goes out by itself once it can, unless it is edited first.
  let queued = false;
  /** @type {'none' | 'wait' | 'interrupt'} */
  let voiceNoteMode = 'none';
  // The player opened the input box over a line still on stage. Lines go on underneath
  // until the player types, advances the stage or sends; until then the box stays open.
  let inputHeld = false;
  let glyphOn = false;
  // What was on stage when the box opened: the line, its page and whether that page was shown.
  let heldStage = null;

  let boundPlayer = opts.player || null;
  function getBoundPlayer() {
    return boundPlayer || opts.player || opts.getPlayer?.() || null;
  }
  function setPlayer(p) {
    boundPlayer = p;
  }

  // Reduced motion tracking
  let systemReducedMotion = false;
  let mql = null;
  let mqlHandler = null;
  const matchMedia = opts.matchMedia || (query => globalThis.matchMedia?.(query));
  if (typeof matchMedia === 'function') {
    try {
      mql = matchMedia('(prefers-reduced-motion: reduce)');
      systemReducedMotion = Boolean(mql?.matches);
      mqlHandler = (e) => {
        systemReducedMotion = !!e.matches;
        rootEl.classList.toggle('reduced-motion', systemReducedMotion);
        if (systemReducedMotion && typewriterTimerId !== null) {
          completeReveal();
        }
      };
      if (typeof mql?.addEventListener === 'function') {
        mql.addEventListener('change', mqlHandler);
      } else if (typeof mql?.addListener === 'function') {
        mql.addListener(mqlHandler);
      }
    } catch {
      // Ignore in non-browser environment
    }
  }

  function getEffectiveSettings() {
    const s = opts.getSettings?.() || {};
    return {
      primary: s.primary || 'zh',
      subtitle: s.subtitle !== undefined ? s.subtitle : 'ja',
      playerName: s.playerName || '你',
      advWindowOpacity: s.advWindowOpacity !== undefined ? s.advWindowOpacity : 75,
      reducedMotion: s.reducedMotion !== undefined ? s.reducedMotion : systemReducedMotion,
    };
  }

  function applyWindowOpacity() {
    const { advWindowOpacity } = getEffectiveSettings();
    const alpha = Math.max(0, Math.min(100, advWindowOpacity));
    bandEl.style.setProperty('--adv-window-opacity', String(alpha));
  }
  applyWindowOpacity();

  /** @param {any} line @param {string} [speaker] */
  function setRecall(line, speaker = '') {
    const text = line ? resolveLineTexts(line, getEffectiveSettings()).primaryText.replace(/\s+/g, ' ').trim() : '';
    recallEl.textContent = text && speaker ? `${speaker}：${text}` : text;
  }

  function recallLast() {
    const last = opts.getLastLine?.();
    setRecall(last?.line, last?.speaker);
  }

  function syncStar() {
    const starred = opts.star?.has(currentLine) ?? null;
    starEl.hidden = starred === null || inputHeld || currentSpeaker.mode !== 'character';
    starEl.textContent = starred ? '★' : '☆';
    starEl.setAttribute('aria-pressed', String(Boolean(starred)));
    starEl.title = starred ? '取消收藏这句' : '收藏这句（连同语音）';
    starEl.setAttribute('aria-label', starEl.title);
  }
  listen(starEl, 'click', (e) => {
    e.stopPropagation();
    opts.star?.toggle(currentLine);
    syncStar();
    // As in the quick menu: after a click, Space and Enter go on with the story.
    if (e.detail > 0) /** @type {HTMLElement | null} */ (rootEl.closest('.adv-stage'))?.focus?.({ preventScroll: true });
  });

  function updateSpeakerUI() {
    const { mode, name } = inputHeld ? { mode: 'player', name: '' } : currentSpeaker;
    syncStar();
    recallEl.classList.toggle('is-hidden', mode !== 'player' || !recallEl.textContent);
    const opener = mode === 'player' && !recallEl.textContent && opts.getOpener?.();
    openerBtn.textContent = opener ? `让${opener}先开口` : '';
    openerBtn.classList.toggle('is-hidden', !opener);
    openingBtn.classList.toggle('is-hidden', !opener || !opts.onOpening);
    redoBtn.classList.toggle('is-hidden', mode !== 'player' || !recallEl.textContent || !opts.canRedo?.());

    if (mode === 'narration') {
      faceSlot.classList.add('is-hidden');
      namePlateEl.classList.add('is-hidden');
      bracketLeft.style.display = 'none';
      bracketRight.style.display = 'none';
      nameTextEl.textContent = '';
    } else if (mode === 'player') {
      faceSlot.classList.add('is-hidden');
      namePlateEl.classList.remove('is-hidden');
      bracketLeft.style.display = 'none';
      bracketRight.style.display = 'none';
      const settings = getEffectiveSettings();
      nameTextEl.textContent = name || settings.playerName;
    } else {
      // Character
      faceSlot.classList.remove('is-hidden');
      bracketLeft.style.display = '';
      bracketRight.style.display = '';
      if (name) {
        namePlateEl.classList.remove('is-hidden');
        nameTextEl.textContent = name;
      } else {
        namePlateEl.classList.add('is-hidden');
        nameTextEl.textContent = '';
      }
    }
  }

  function resolveLineTexts(line, settings) {
    const primaryLang = settings.primary || 'zh';
    const subLang = settings.subtitle;

    let primary = line?.[primaryLang] ?? '';
    // Empty text falls back without duplicating
    if (!primary) {
      const fallbackLang = primaryLang === 'zh' ? 'ja' : 'zh';
      primary = line?.[fallbackLang] ?? '';
    }

    let sub = '';
    if (subLang && subLang !== 'none') {
      if (subLang !== primaryLang) {
        sub = line?.[subLang] ?? '';
      }
      if (sub === primary) {
        sub = '';
      }
    }

    return { primaryText: primary, subText: sub };
  }

  // Player input IME composition state
  let isComposing = false;
  let justComposed = false;
  let justComposedTimerId = null;

  function clearJustComposed() {
    justComposed = false;
    if (justComposedTimerId !== null) {
      clock.clearTimeout(justComposedTimerId);
      justComposedTimerId = null;
    }
  }

  listen(textareaEl, 'compositionstart', () => {
    isComposing = true;
    clearJustComposed();
    opts.onAction?.('player_edit');
  });

  listen(textareaEl, 'compositionend', () => {
    isComposing = false;
    clearJustComposed();
    justComposed = true;
    justComposedTimerId = clock.setTimeout(() => {
      justComposedTimerId = null;
      justComposed = false;
    }, 0);
  });

  // Keys first pressed in this box. Space or Enter held to rush through the lines keeps
  // repeating once the box opens and takes focus; those repeats must not type or send.
  const keysPressedHere = new Set();
  const keyId = e => e.code || e.key;

  listen(textareaEl, 'keyup', (e) => {
    keysPressedHere.delete(keyId(e));
    clearJustComposed();
  });

  listen(textareaEl, 'blur', () => keysPressedHere.clear());

  listen(textareaEl, 'focus', () => {
    if (isOverlayBlocked()) textareaEl.blur?.();
  });

  listen(textareaEl, 'input', () => {
    setQueued(false);
    opts.onAction?.('player_edit');
  });

  // maxLength makes the browser drop whatever a paste brings past the limit without a word.
  listen(textareaEl, 'paste', (e) => {
    if (picture.paste(e)) return;
    const pasted = String(e.clipboardData?.getData('text/plain') ?? '').replace(/\r\n?/g, '\n');
    const selected = Math.max(0, (textareaEl.selectionEnd ?? 0) - (textareaEl.selectionStart ?? 0));
    if (textareaEl.value.length - selected + pasted.length > textareaEl.maxLength) {
      opts.onNotice?.(`输入框最多 ${textareaEl.maxLength} 字，粘贴内容超出的部分没有放进去。`);
    }
  });

  /** @param {boolean} value */
  function setQueued(value) {
    queued = value;
    sendBtn.classList.toggle('is-queued', value);
    syncSendButton();
  }

  function syncSendButton() {
    sendBtn.disabled = !canSendInput && (queued || !(textareaEl.value.trim() || picture.name));
  }

  // Runs after the turn has settled, so that a failed reply can call it off.
  function sendQueued() {
    if (!queued || !canSendInput || isComposing) return;
    setQueued(false);
    if (opts.canFollowOn?.() !== false) trySend();
  }

  function trySend() {
    if (isComposing || justComposed) return;
    const text = textareaEl.value.trim() || (picture.name && PICTURE_ONLY);
    if (picture.loading) opts.onNotice?.('照片还在处理，好了再发送');
    if (!text || picture.loading) return;
    if (!canSendInput) {
      if (!queued) opts.onNotice?.('等这条回复写完就自动发出');
      setQueued(true);
      return;
    }
    setQueued(false);
    if ((picture.name ? opts.onSend?.(text, undefined, picture.name) : opts.onSend?.(text)) !== true) return;
    picture.clear();
    clearJustComposed();
    opts.onAction?.('send', text);
    textareaEl.value = '';
    syncSendButton();
  }

  listen(textareaEl, 'keydown', (e) => {
    if (!(e.isComposing || e.keyCode === 229 || isComposing)) {
      if (!e.repeat) keysPressedHere.add(keyId(e));
      else if (!keysPressedHere.has(keyId(e)) && (e.key === 'Enter' || e.key?.length === 1)) {
        e.preventDefault();
        return;
      }
    }
    if (e.key === 'Enter') {
      if (e.isComposing || e.keyCode === 229 || isComposing || justComposed) {
        return;
      }
      if (!e.shiftKey) {
        e.preventDefault();
        trySend();
      }
    }
  });

  listen(micBtn, 'click', (e) => {
    e.stopPropagation();
    opts.onMic?.();
    opts.onAction?.('mic');
  });

  for (const button of [silentBtn, openerBtn]) {
    listen(button, 'click', (e) => {
      e.stopPropagation();
      // A half-written line stays in the box for the next turn; a recording is not part of the silence.
      if (canSendInput && opts.onSend?.(SILENCE, null) === true) opts.onAction?.('send', SILENCE);
    });
  }

  listen(openingBtn, 'click', (e) => {
    e.stopPropagation();
    if (canSendInput) opts.onOpening?.();
  });

  listen(redoBtn, 'click', (e) => {
    e.stopPropagation();
    if (canSendInput) opts.onRedo?.();
  });

  listen(ideasBtn, 'click', (e) => {
    e.stopPropagation();
    if (canSendInput) opts.onIdeas?.();
  });

  listen(sendBtn, 'click', (e) => {
    e.stopPropagation();
    clearJustComposed();
    trySend();
  });

  function clearTypewriter() {
    if (typewriterTimerId !== null) {
      clock.clearTimeout(typewriterTimerId);
      typewriterTimerId = null;
    }
  }

  function syncInputView() {
    speechViewEl.classList.toggle('is-hidden', inputHeld);
    inputWrapEl.classList.toggle('is-hidden', !inputHeld);
    clickGlyphEl.classList.toggle('is-hidden', !glyphOn || inputHeld);
  }

  // Back to the line on stage, as it stands now. Returns true when that page reached
  // the stage under the box, so the player has not seen it yet.
  function releaseInput() {
    if (!inputHeld) return false;
    inputHeld = false;
    syncInputView();
    updateSpeakerUI();
    return pageRevealed && (!heldStage?.revealed || heldStage.line !== currentLine || heldStage.page !== currentPageIndex);
  }

  // --- Render Adapter Methods ---

  function activate(line, { skipping = false, reducedMotion = false } = {}) {
    currentLine = line;
    if (!inputHeld) setRecall(null);
    syncStar();
    pageRevealed = false;
    currentPageIndex = 0;
    currentFullPageText = '';
    clearTypewriter();
    // The player may hold this line's text until its voice starts; meanwhile the
    // previous line must not stay on screen beside this line's acting.
    primaryTextEl.textContent = '';
    subtitleTextEl.textContent = '';
    applyWindowOpacity();

    // Mode is character by default unless setSpeaker called
    if (currentSpeaker.mode !== 'narration' && currentSpeaker.mode !== 'player') {
      currentSpeaker.mode = 'character';
      if (line?.speaker && !currentSpeaker.name) {
        currentSpeaker.name = line.speaker;
      }
    }
    updateSpeakerUI();

    syncInputView();
    clearDemoEnd();
    errorWrapEl.classList.add('is-hidden');
    waitingForAudio(false);

    const settings = getEffectiveSettings();
    const { primaryText, subText } = resolveLineTexts(line, settings);
    currentPrimaryText = primaryText;
    currentSubText = subText;

    // Accessibility: announce full line once on activate
    const speakerLabel = currentSpeaker.mode === 'character' && currentSpeaker.name ? `${currentSpeaker.name}：` : '';
    liveRegionEl.textContent = `${speakerLabel}${primaryText}`;
  }

  function reveal(pageText, { durationMs = 0, pageIndex = 0, pageCount = 1 } = {}) {
    pageRevealed = true;
    clearTypewriter();
    currentPageIndex = pageIndex;

    syncInputView();
    waitingForAudio(false);

    // Subtitle rendering
    const settings = getEffectiveSettings();
    if (currentSubText && settings.subtitle !== 'none') {
      let subPage = '';
      if (Array.isArray(currentSubPages) && currentSubPages.length === pageCount) {
        subPage = currentSubPages[pageIndex] ?? '';
      } else {
        const subPages = pairSubtitle(currentSubText, pageCount);
        subPage = subPages[pageIndex] ?? '';
      }
      subtitleTextEl.textContent = formatDisplayQuote(subPage, currentSpeaker.mode);
      subtitleTextEl.classList.toggle('is-hidden', !subPage);
    } else {
      subtitleTextEl.textContent = '';
      subtitleTextEl.classList.add('is-hidden');
    }

    const fullText = formatDisplayQuote(pageText, currentSpeaker.mode);
    currentFullPageText = fullText;

    const isInstant = durationMs === 0 || settings.reducedMotion;
    if (isInstant) {
      primaryTextEl.textContent = fullText;
      return;
    }

    const clusters = splitGraphemes(fullText);
    if (clusters.length === 0) {
      primaryTextEl.textContent = '';
      return;
    }

    const intervalMs = Math.max(1, durationMs / clusters.length);
    let currentClusterIdx = 1;
    primaryTextEl.textContent = clusters.slice(0, 1).join('');

    function tick() {
      currentClusterIdx++;
      primaryTextEl.textContent = clusters.slice(0, currentClusterIdx).join('');
      if (currentClusterIdx < clusters.length) {
        typewriterTimerId = clock.setTimeout(tick, intervalMs);
      } else {
        typewriterTimerId = null;
      }
    }

    typewriterTimerId = clock.setTimeout(tick, intervalMs);
  }

  function completeReveal() {
    if (!pageRevealed) return;
    clearTypewriter();
    primaryTextEl.textContent = currentFullPageText;
  }

  function glyph(on) {
    glyphOn = Boolean(on);
    clickGlyphEl.classList.toggle('is-hidden', !glyphOn || inputHeld);
  }

  function thinking(on) {
    clearTypewriter();
    if (on) {
      pageRevealed = false;
      clearDemoEnd();
      syncInputView();
      primaryTextEl.textContent = '';
      subtitleTextEl.textContent = '';
      waitHintEl.classList.add('is-hidden');
      thinkingDotsEl.classList.remove('is-hidden');
      if (currentSpeaker.mode === 'character') {
        updateSpeakerUI();
      }
    } else {
      thinkingDotsEl.classList.add('is-hidden');
    }
  }

  function waitingForAudio(on) {
    thinkingDotsEl.classList.toggle('is-hidden', !on);
    waitHintEl.textContent = VOICE_WAIT_HINT;
    waitHintEl.classList.toggle('is-hidden', !on);
  }

  // The model service answered busy or rate limited, and the request is sent again on its own.
  // Without this the player only sees the dots, for up to a minute and a half.
  function retrying() {
    if (thinkingDotsEl.classList.contains('is-hidden')) return;
    waitHintEl.textContent = '模型服务正忙或限流，正在自动重试';
    waitHintEl.classList.remove('is-hidden');
  }

  function enterInput({ canSend = true, voicePending = false } = {}) {
    inputHeld = false;
    pageRevealed = false;
    clearTypewriter();
    voicePendingInput = Boolean(voicePending);
    setCanSend(canSend);
    clearError();
    clearDemoEnd();

    recallLast();
    setSpeaker({ name: '', mode: 'player' });

    speechViewEl.classList.add('is-hidden');
    errorWrapEl.classList.add('is-hidden');
    inputWrapEl.classList.remove('is-hidden');
    glyph(false);

    try {
      textareaEl.focus();
    } catch {
      // Ignore if focus is unavailable in headless / test environment
    }
  }

  // Opening the editor alone does not discard unread lines. Only its first edit
  // invokes player_edit; the application can therefore preserve IME drafts.
  function prepareInput({ canSend = false, voicePending = false } = {}) {
    clearError();
    voicePendingInput = Boolean(voicePending);
    setCanSend(canSend);
    if (!inputHeld) {
      heldStage = { line: currentLine, page: currentPageIndex, revealed: pageRevealed };
      // Only what the player has already seen; a line still waiting for its voice stays hidden.
      if (currentSpeaker.mode === 'character') setRecall(pageRevealed ? currentLine : null, currentSpeaker.name);
    }
    inputHeld = true;
    syncInputView();
    errorWrapEl.classList.add('is-hidden');
    updateSpeakerUI();
    try {
      textareaEl.focus();
    } catch {
      // Ignore if focus is unavailable in headless / test environment
    }
  }

  function logOnly(line) {
    opts.onAction?.('logged', line);
  }

  // --- Extras ---

  function paginate(line, primaryText) {
    const speakerMode = line?.mode || currentSpeaker?.mode || 'character';
    /** @type {number | null} */
    let cachedColWidth = null;
    function getColWidth() {
      if (cachedColWidth === null) {
        cachedColWidth = textColumnEl.getBoundingClientRect?.()?.width || 0;
      }
      return cachedColWidth;
    }

    function fitsPrimary(candidate) {
      const displayCandidate = formatDisplayQuote(candidate, speakerMode);
      if (typeof opts.fits === 'function') {
        return opts.fits(candidate);
      }
      if (measurerEl && typeof measurerEl.getBoundingClientRect === 'function') {
        const colWidth = getColWidth();
        if (colWidth > 0) {
          measurerEl.textContent = displayCandidate;
          const rect = measurerEl.getBoundingClientRect();
          if (rect.width > 0) {
            return rect.width <= colWidth;
          }
        }
      }
      return countGraphemes(displayCandidate) <= 32;
    }

    function fitsSubtitle(candidate) {
      const displayCandidate = formatDisplayQuote(candidate, speakerMode);
      if (typeof opts.fitsSubtitle === 'function') {
        return opts.fitsSubtitle(candidate);
      }
      if (subMeasurerEl && typeof subMeasurerEl.getBoundingClientRect === 'function') {
        const colWidth = getColWidth();
        if (colWidth > 0) {
          subMeasurerEl.textContent = displayCandidate;
          const rect = subMeasurerEl.getBoundingClientRect();
          if (rect.width > 0) {
            return rect.width <= colWidth;
          }
        }
      }
      return countGraphemes(displayCandidate) <= 37;
    }

    const pPages = purePaginate(primaryText, fitsPrimary);

    const settings = getEffectiveSettings();
    const subField = settings.subtitle !== 'none' ? settings.subtitle : null;
    const subText = (subField && line) ? (line[subField] ?? '') : '';

    if (!subText) {
      currentSubPages = [];
      return pPages;
    }

    const sPages = purePaginate(subText, fitsSubtitle);
    const targetCount = Math.max(pPages.length, sPages.length);
    // The language with fewer pages turns where the other one does, so a page of
    // Chinese sits beside the Japanese that says the same thing.
    const leading = pPages.length >= sPages.length ? pPages : sPages;
    const leadingTotal = countGraphemes(leading.join(''));
    let leadingSoFar = 0;
    const shares = leadingTotal > 0
      ? leading.slice(0, -1).map(page => (leadingSoFar += countGraphemes(page)) / leadingTotal)
      : undefined;

    let finalPrimaryPages = pPages;
    if (pPages.length < targetCount) {
      finalPrimaryPages = pairToFit(primaryText, targetCount, fitsPrimary, shares);
    }

    let finalSubPages = sPages;
    if (sPages.length < targetCount) {
      finalSubPages = pairToFit(subText, targetCount, fitsSubtitle, shares);
    }

    currentSubPages = finalSubPages;
    return finalPrimaryPages;
  }

  /** @param {{ name?: string, mode?: string }} [speaker] */
  function setSpeaker({ name, mode = 'character' } = {}) {
    currentSpeaker = {
      name: name !== undefined ? name : currentSpeaker.name,
      mode,
    };
    updateSpeakerUI();
  }

  /** @param {{ active?: boolean, progress?: number | string }} [voice] */
  function setVoice({ active = false, progress } = {}) {
    if (active) {
      voiceDisplayEl.classList.remove('is-hidden');
      voiceDisplayEl.classList.add('is-active');
      if (progress !== undefined) {
        voiceProgressEl.textContent = typeof progress === 'number' ? `${Math.round(progress * 100)}%` : String(progress);
      } else {
        voiceProgressEl.textContent = '';
      }
    } else {
      voiceDisplayEl.classList.add('is-hidden');
      voiceDisplayEl.classList.remove('is-active');
      voiceProgressEl.textContent = '';
    }
  }

  function showError({ message = '', actions = [] } = {}) {
    inputHeld = false;
    pageRevealed = false;
    clearDemoEnd();
    clearError();
    clearTypewriter();
    glyph(false);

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

    const hadFocus = inputWrapEl.contains(document.activeElement);
    speechViewEl.classList.add('is-hidden');
    inputWrapEl.classList.add('is-hidden');
    errorWrapEl.classList.remove('is-hidden');
    if (hadFocus) focusStage();
  }

  function clearError() {
    for (const off of errorDisposers.splice(0)) off();
    errorActionsEl.innerHTML = '';
    errorMessageEl.textContent = '';
    errorWrapEl.classList.add('is-hidden');
    speechViewEl.classList.remove('is-hidden');
  }

  /** @param {{ message?: string, actions?: Array<{ id?: string, label?: string, run?: () => void }> }} [opts] */
  function showDemoEnd({ message = '', actions = [] } = {}) {
    inputHeld = false;
    pageRevealed = false;
    clearError();
    clearDemoEnd();
    clearTypewriter();
    glyph(false);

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

  function clearDemoEnd() {
    for (const off of demoEndDisposers.splice(0)) off();
    demoEndActionsEl.innerHTML = '';
    demoEndMsgEl.textContent = '';
    demoEndEl.classList.add('is-hidden');
  }

  // Kept until voicePending clears, so a later setCanSend(...) from syncControls keeps the note.
  /** @param {boolean} value @param {{ voicePending?: boolean }} [options] */
  function setCanSend(value, options) {
    canSendInput = Boolean(value);
    if (options && 'voicePending' in options) {
      voicePendingInput = Boolean(options.voicePending);
    }
    syncSendButton();
    if (queued && canSendInput) clock.setTimeout(sendQueued, 0);
    openerBtn.disabled = openingBtn.disabled = redoBtn.disabled = silentBtn.disabled = ideasBtn.disabled = !canSendInput;
    /** @type {'none' | 'wait' | 'interrupt'} */
    const nextMode = !voicePendingInput ? 'none' : (canSendInput ? 'interrupt' : 'wait');
    if (nextMode === voiceNoteMode) return;
    // Only swap our own note in and out: the mic writes its listening text here too.
    voiceNoteMode = nextMode;
    if (nextMode === 'interrupt') {
      textareaEl.placeholder = VOICE_INTERRUPT_PLACEHOLDER;
      sendBtn.title = '发送并跳过剩余语音 (Enter)';
    } else if (nextMode === 'wait') {
      textareaEl.placeholder = VOICE_WAIT_PLACEHOLDER;
      sendBtn.title = '语音准备好后可发送';
    } else {
      textareaEl.placeholder = INPUT_PLACEHOLDER;
      sendBtn.title = '发送 (Enter)';
    }
  }

  function setHidden(bool) {
    isHidden = !!bool;
    rootEl.classList.toggle('is-hidden', isHidden);
    opts.star?.refresh(); // LOG may have been open since.
    syncStar();
  }

  function swapLanguages() {
    const settings = getEffectiveSettings();
    if (settings.subtitle === 'none') return false;

    const oldPrimary = settings.primary;
    const oldSubtitle = settings.subtitle;
    const newPrimary = oldSubtitle;
    const newSubtitle = oldPrimary;

    const revBefore = reflowRevision;
    opts.onAction?.('swap_languages', { primary: newPrimary, subtitle: newSubtitle });

    // If the host already repaginated and reflowed the swapped languages during onAction,
    // skip the redundant second pagination pass.
    if (reflowRevision !== revBefore) {
      return true;
    }

    const p = getBoundPlayer();
    let repaginatedPages = null;
    if (p) {
      p.setSettings?.({ primary: newPrimary });
      repaginatedPages = p.repaginate?.() ?? null;
    }

    if (currentLine) {
      const resolved = resolveLineTexts(currentLine, { primary: newPrimary, subtitle: newSubtitle });
      currentPrimaryText = resolved.primaryText;
      currentSubText = resolved.subText;

      // Reflow current page without replaying voice
      const newPages = Array.isArray(repaginatedPages) && repaginatedPages.length > 0
        ? repaginatedPages
        : paginate(currentLine, currentPrimaryText);
      const newPageCount = newPages.length;
      const targetPageIdx = Math.min(p ? p.page : currentPageIndex, newPageCount - 1);
      const newPageText = newPages[targetPageIdx] ?? '';

      // Reflow updates language and pagination, but the line player alone opens
      // the first text gate (audio start, preview deadline or manual advance).
      if (!pageRevealed) return true;
      reveal(newPageText, {
        durationMs: 0,
        pageIndex: targetPageIdx,
        pageCount: newPageCount,
      });
      completeReveal();
    }

    return true;
  }

  /** @param {{ pageIndex?: number, pages?: string[] | null }} [options] */
  function reflow({ pageIndex = currentPageIndex, pages = null } = {}) {
    if (!currentLine) return;
    reflowRevision += 1;
    const resolved = resolveLineTexts(currentLine, getEffectiveSettings());
    currentPrimaryText = resolved.primaryText;
    currentSubText = resolved.subText;
    const newPages = Array.isArray(pages) && pages.length > 0
      ? pages
      : paginate(currentLine, currentPrimaryText);
    const target = Math.min(pageIndex, newPages.length - 1);
    if (!pageRevealed) return;
    reveal(newPages[target] || '', { durationMs: 0, pageIndex: target, pageCount: newPages.length });
    completeReveal();
  }

  function destroy() {
    queued = false;
    clearError();
    clearDemoEnd();
    for (const off of eventDisposers.splice(0)) off();
    clearTypewriter();
    clearJustComposed();
    if (mql && mqlHandler) {
      if (typeof mql.removeEventListener === 'function') {
        mql.removeEventListener('change', mqlHandler);
      } else if (typeof mql.removeListener === 'function') {
        mql.removeListener(mqlHandler);
      }
    }
    if (rootEl.parentNode) {
      rootEl.parentNode.removeChild(rootEl);
    }
  }

  return {
    // Render adapter methods for line_player
    activate,
    reveal,
    completeReveal,
    glyph,
    thinking,
    waitingForAudio,
    retrying,
    enterInput,
    prepareInput,
    releaseInput,
    setCanSend,
    logOnly,
    showError,

    // Extras
    paginate,
    setSpeaker,
    setVoice,
    clearError,
    showDemoEnd,
    clearDemoEnd,
    clearAnnouncement() { liveRegionEl.textContent = ''; },
    setHidden,
    syncStar,
    swapLanguages,
    reflow,
    refreshSettings() {
      applyWindowOpacity(); updateSpeakerUI();
      // The character list or the history can arrive after the input box opened.
      if (!inputHeld && currentSpeaker.mode === 'player' && !inputWrapEl.classList.contains('is-hidden')) recallLast();
    },
    setPlayer,
    faceSlot,
    rootEl,
    destroy,

    // Internal getters for inspection & tests
    get currentSpeaker() { return { ...currentSpeaker }; },
    get currentLine() { return currentLine; },
    get currentPrimaryText() { return currentPrimaryText; },
    get currentSubText() { return currentSubText; },
    get isHidden() { return isHidden; },
    get draft() { return textareaEl.value; },
    setDraft(text) { textareaEl.value = text; setQueued(false); },
    /** Another chat: neither the picture waiting to be sent nor the one on the stage belongs to it. */
    clearPicture() { picture.clear(); showPicture(''); },
    showPicture,
    get inputElement() { return textareaEl; },
    get composing() { return isComposing || justComposed; },
    get micButton() { return micBtn; },
  };
}
