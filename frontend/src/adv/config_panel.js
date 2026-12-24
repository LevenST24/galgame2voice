// @ts-check
/**
 * config_panel.js - ADV settings overlay component.
 *
 * Implements the full-stage translucent settings panel inspired by 天使☆騒々 RE-BOOT!.
 * Features:
 * - 10 ADV session fields reusing rules and definitions from adv/settings.js
 * - Live preview on stage (opacity, outfit, languages) and revert on Cancel/Esc
 * - In-panel live text speed sample line with typewriter and reduced-motion support
 * - Global voice-mode toggle
 * - Navigation buttons to existing model settings and session settings modals
 * - Focus preservation, focus trapping, and keyboard navigation
 */

import { ADV_LABELS, validateAdvField, validateAdvLanguages } from './settings.js';
import { pickSettings, validAdvSetting } from '../session_data.js';
import { DEFAULT_SESSION_SETTINGS } from '../store.js';
import { splitGraphemes } from './graphemes.js';
import { createVoiceVolume, VOICE_VOLUME } from './voice_volume.js';
import { getHandsFree, setHandsFree } from './hands_free.js';
import { getTextSize, setTextSize, TEXT_SIZE } from './text_size.js';
import { createShortcutList } from './shortcut_list.js';

export const CONFIG_PANEL_FIELDS = [
  'advPlayerName',
  'advPrimaryLanguage',
  'advSubtitleLanguage',
  'advWindowOpacity',
  'advTextIntervalMs',
  'advAutoBaseMs',
  'advAutoPerCharMs',
  'advAutoMode',
  'advReplyLength',
  'advNarration',
  'advOfferIdeas',
  'advIdleOpening',
  'advInterruptVoice',
  'advOutfit',
  'advBlink',
  'advLipSync',
];

const SAMPLE_TEXT = '这是一段用于测试文字显示速度的示例文本。';

function isElementHidden(el) {
  let cur = el;
  while (cur) {
    if (cur.hidden || (cur.getAttribute?.('hidden') ?? null) !== null || cur.style?.display === 'none') {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

/**
 * Creates the ADV config panel overlay inside container.
 *
 * @param {HTMLElement} container Parent layer element (typically stage.overlay)
 * @param {object} [options]
 * @returns {object} { open, close, load, read, isOpen, element, destroy }
 */
export function createConfigPanel(container, {
  getSession,
  getCharacter,
  getCostumes,
  saveSettings,
  voiceEnabled,
  toggleVoice,
  onModelSettings,
  onSessionSettings,
  onOpenSettings,
  onReturnHome,
  onPreview,
  onRevert,
  onOpen,
  onClose,
  onSaveError,
  embedded = false,
  clock = {
    now: () => (typeof performance !== 'undefined' ? performance.now() : Date.now()),
    setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (id) => globalThis.clearTimeout(id),
  },
  matchMedia = (query => globalThis.matchMedia?.(query)),
  documentObj,
} = {}) {
  const doc = documentObj || container?.ownerDocument || globalThis.document;
  const disposers = [];
  function listen(el, type, fn, opts) {
    if (!el?.addEventListener) return;
    el.addEventListener(type, fn, opts);
    disposers.push(() => el.removeEventListener(type, fn, opts));
  }

  let isOpen = false;
  let savedFocus = null;
  let baseline = { ...DEFAULT_SESSION_SETTINGS };
  let baselineVoiceMode = true;
  let loadedSnapshot = '';
  let draftVoiceMode = true;
  let sampleTimer = null;
  let saving = null;
  let editorRevision = 0;

  // Root overlay
  const overlay = doc.createElement('div');
  overlay.className = 'adv-config-overlay';
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', '聊天体验');
  if (embedded) {
    overlay.classList.add('is-embedded');
    for (const attribute of ['role', 'aria-modal', 'aria-label']) overlay.removeAttribute(attribute);
  }
  overlay.hidden = true;
  overlay.setAttribute('hidden', '');

  // Backdrop
  const backdrop = doc.createElement('div');
  backdrop.className = 'adv-config-backdrop';
  overlay.appendChild(backdrop);

  // Dialog card
  const dialog = doc.createElement('div');
  dialog.className = 'adv-config-dialog';
  overlay.appendChild(dialog);

  // Stop clicks inside dialog from bubbling to backdrop
  listen(dialog, 'click', (e) => e.stopPropagation());
  listen(backdrop, 'click', () => close({ revert: true }));

  // Header
  const header = doc.createElement('header');
  header.className = 'adv-config-header';

  const titleGroup = doc.createElement('div');
  titleGroup.className = 'adv-config-title-group';

  const title = doc.createElement('h2');
  title.className = 'adv-config-title';
  title.textContent = '聊天体验';

  const subtitle = doc.createElement('span');
  subtitle.className = 'adv-config-subtitle';
  subtitle.textContent = '文字、字幕、自动播放与立绘';

  titleGroup.appendChild(title);
  titleGroup.appendChild(subtitle);

  const btnClose = doc.createElement('button');
  btnClose.type = 'button';
  btnClose.className = 'adv-config-btn-close';
  btnClose.setAttribute('aria-label', '关闭设置');
  btnClose.innerHTML = '<svg viewBox="0 0 24 24"><path d="M18 6L6 18M6 6l12 12" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>';
  listen(btnClose, 'click', () => close({ revert: true }));

  header.appendChild(titleGroup);
  header.appendChild(btnClose);
  dialog.appendChild(header);

  // Body
  const body = doc.createElement('div');
  body.className = 'adv-config-body';
  dialog.appendChild(body);

  const controls = {};
  const valEls = {};
  const errorEls = {};
  const rowEls = {};

  function makeRow(key, labelText, hintText, controlEl, { valSuffix = '', hasError = true } = {}) {
    const row = doc.createElement('div');
    row.className = 'adv-config-row';
    row.dataset.field = key;
    rowEls[key] = row;

    const rowMain = doc.createElement('div');
    rowMain.className = 'adv-config-row-main';

    const label = doc.createElement('label');
    label.className = 'adv-config-label';
    if (controlEl.id) label.htmlFor = controlEl.id;

    const labelSpan = doc.createElement('span');
    labelSpan.textContent = labelText;
    label.appendChild(labelSpan);

    if (hintText) {
      const hintSpan = doc.createElement('span');
      hintSpan.className = 'adv-config-hint';
      hintSpan.textContent = hintText;
      label.appendChild(hintSpan);
    }

    rowMain.appendChild(label);

    const controlWrap = doc.createElement('div');
    controlWrap.className = 'adv-config-control';
    controlWrap.appendChild(controlEl);

    if (valSuffix !== undefined) {
      const valSpan = doc.createElement('span');
      valSpan.className = 'adv-config-val';
      valSpan.id = `cfg-${key}-val`;
      valEls[key] = valSpan;
      controlWrap.appendChild(valSpan);
    }

    rowMain.appendChild(controlWrap);
    row.appendChild(rowMain);

    if (hasError) {
      const errEl = doc.createElement('div');
      errEl.className = 'adv-config-field-error';
      errEl.hidden = true;
      errEl.setAttribute('hidden', '');
      errorEls[key] = errEl;
      row.appendChild(errEl);
    }

    return row;
  }

  // An on/off setting. The button's value is 'true' or 'false', so it is read like any other control.
  function makeSwitch(id) {
    const button = doc.createElement('button');
    button.type = 'button';
    button.id = id;
    button.className = 'adv-config-switch';
    setSwitch(button, true);
    listen(button, 'click', () => setSwitch(button, button.value !== 'true'));
    return button;
  }
  function setSwitch(button, on) {
    button.value = String(on);
    button.setAttribute('aria-pressed', String(on));
  }

  // Slider position (the filled part of the track) and its number.
  function showSliderValue(key, value, suffix) {
    const slider = controls[key];
    slider.style?.setProperty?.('--fill', `${(value - slider.min) / (slider.max - slider.min) * 100}%`);
    valEls[key].textContent = `${value}${suffix}`;
  }

  // --- Group 1: 画面与视效 ---
  const groupDisplay = doc.createElement('section');
  groupDisplay.className = 'adv-config-group';

  const groupDisplayTitle = doc.createElement('h3');
  groupDisplayTitle.className = 'adv-config-group-title';
  groupDisplayTitle.textContent = '画面与视效';
  groupDisplay.appendChild(groupDisplayTitle);

  // advWindowOpacity
  const opacityInput = doc.createElement('input');
  opacityInput.type = 'range';
  opacityInput.id = 'cfg-advWindowOpacity';
  opacityInput.className = 'adv-config-slider';
  opacityInput.min = '0';
  opacityInput.max = '100';
  opacityInput.step = '1';
  controls.advWindowOpacity = opacityInput;

  const rowOpacity = makeRow('advWindowOpacity', '窗口不透明度', '对话框底色透明度 (0–100%)', opacityInput, { valSuffix: '%' });
  groupDisplay.appendChild(rowOpacity);

  // advOutfit
  const outfitSelect = doc.createElement('select');
  outfitSelect.id = 'cfg-advOutfit';
  outfitSelect.className = 'adv-config-select';
  controls.advOutfit = outfitSelect;

  const rowOutfit = makeRow('advOutfit', '服装', '选择角色服装', outfitSelect, { valSuffix: undefined });
  groupDisplay.appendChild(rowOutfit);

  // advBlink
  const blinkSwitch = makeSwitch('cfg-advBlink');
  controls.advBlink = blinkSwitch;
  const rowBlink = makeRow('advBlink', '眨眼动画', '开启后角色立绘展示自然眨眼', blinkSwitch, { valSuffix: undefined });
  groupDisplay.appendChild(rowBlink);

  // advLipSync
  const lipSyncSwitch = makeSwitch('cfg-advLipSync');
  controls.advLipSync = lipSyncSwitch;
  const rowLipSync = makeRow('advLipSync', '口型同步', '开启后角色立绘随语音开合口型', lipSyncSwitch, { valSuffix: undefined });
  groupDisplay.appendChild(rowLipSync);

  body.appendChild(groupDisplay);

  // --- Group 2: 文字与语言 ---
  const groupText = doc.createElement('section');
  groupText.className = 'adv-config-group';

  const groupTextTitle = doc.createElement('h3');
  groupTextTitle.className = 'adv-config-group-title';
  groupTextTitle.textContent = '文字与语言';
  groupText.appendChild(groupTextTitle);

  // advPlayerName
  const playerNameInput = doc.createElement('input');
  playerNameInput.type = 'text';
  playerNameInput.id = 'cfg-advPlayerName';
  playerNameInput.className = 'adv-config-input';
  playerNameInput.maxLength = 40;
  controls.advPlayerName = playerNameInput;

  const rowPlayerName = makeRow('advPlayerName', '玩家名字', '对话框显示的名字，角色也会知道（最多40字）', playerNameInput, { valSuffix: undefined });
  groupText.appendChild(rowPlayerName);

  // advPrimaryLanguage & advSubtitleLanguage
  const langWrap = doc.createElement('div');
  langWrap.className = 'adv-config-control-dual';

  const priWrap = doc.createElement('div');
  priWrap.className = 'adv-config-select-wrap';
  const priSublabel = doc.createElement('span');
  priSublabel.className = 'adv-config-sublabel';
  priSublabel.textContent = '主要：';
  const priSelect = doc.createElement('select');
  priSelect.id = 'cfg-advPrimaryLanguage';
  priSelect.className = 'adv-config-select';
  for (const [v, text] of [['zh', '中文'], ['ja', '日文']]) {
    const opt = doc.createElement('option');
    opt.value = v; opt.textContent = text;
    priSelect.appendChild(opt);
  }
  controls.advPrimaryLanguage = priSelect;
  priWrap.appendChild(priSublabel);
  priWrap.appendChild(priSelect);

  const subWrap = doc.createElement('div');
  subWrap.className = 'adv-config-select-wrap';
  const subSublabel = doc.createElement('span');
  subSublabel.className = 'adv-config-sublabel';
  subSublabel.textContent = '字幕：';
  const subSelect = doc.createElement('select');
  subSelect.id = 'cfg-advSubtitleLanguage';
  subSelect.className = 'adv-config-select';
  for (const [v, text] of [['ja', '日文'], ['zh', '中文'], ['none', '无']]) {
    const opt = doc.createElement('option');
    opt.value = v; opt.textContent = text;
    subSelect.appendChild(opt);
  }
  controls.advSubtitleLanguage = subSelect;
  subWrap.appendChild(subSublabel);
  subWrap.appendChild(subSelect);

  langWrap.appendChild(priWrap);
  langWrap.appendChild(subWrap);

  const rowLanguages = makeRow('advLanguages', '双语字幕设定', '主要语言与副字幕语言', langWrap, { valSuffix: undefined });
  groupText.appendChild(rowLanguages);

  // advTextIntervalMs (Text Speed) with live sample box
  const textSpeedInput = doc.createElement('input');
  textSpeedInput.type = 'range';
  textSpeedInput.id = 'cfg-advTextIntervalMs';
  textSpeedInput.className = 'adv-config-slider';
  textSpeedInput.min = '0';
  textSpeedInput.max = '100';
  textSpeedInput.step = '1';
  controls.advTextIntervalMs = textSpeedInput;

  const rowTextSpeed = makeRow('advTextIntervalMs', '文字显现速度', '逐字间隔毫秒（0为瞬间显示）', textSpeedInput, { valSuffix: ' ms' });

  // Sample box inside text speed row
  const sampleBox = doc.createElement('div');
  sampleBox.className = 'adv-config-sample-box';
  sampleBox.setAttribute('aria-live', 'off');
  sampleBox.title = '点击重新播放文字速度预览';

  const sampleLabel = doc.createElement('span');
  sampleLabel.className = 'adv-config-sample-label';
  sampleLabel.textContent = '预览：';

  const sampleText = doc.createElement('span');
  sampleText.className = 'adv-config-sample-text';
  sampleText.textContent = SAMPLE_TEXT;

  sampleBox.appendChild(sampleLabel);
  sampleBox.appendChild(sampleText);
  rowTextSpeed.appendChild(sampleBox);

  listen(sampleBox, 'click', () => {
    startSampleTypewriter(Number(controls.advTextIntervalMs.value));
  });

  groupText.appendChild(rowTextSpeed);

  // Kept in this browser, not in the chat's settings; saved and dropped with the rest of the page.
  const sizeInput = doc.createElement('input');
  sizeInput.type = 'range';
  sizeInput.id = 'cfg-textSize';
  sizeInput.className = 'adv-config-slider';
  sizeInput.min = String(TEXT_SIZE.min);
  sizeInput.max = String(TEXT_SIZE.max);
  sizeInput.step = String(TEXT_SIZE.step);
  controls.textSize = sizeInput;
  const rowTextSize = makeRow('textSize', '台词文字大小', '只在这台设备上生效，手机和电脑可以各调各的', sizeInput, { valSuffix: '%', hasError: false });
  const showTextSize = () => {
    showSliderValue('textSize', sizeInput.value, '%');
    sampleText.style.fontSize = `${Number(sizeInput.value) / 100}em`;
  };
  listen(sizeInput, 'input', showTextSize);
  groupText.appendChild(rowTextSize);

  // advReplyLength
  const replyLengthSelect = doc.createElement('select');
  replyLengthSelect.id = 'cfg-advReplyLength';
  replyLengthSelect.className = 'adv-config-select';
  for (const [v, text] of [['auto', '由角色决定'], ['short', '简短（1–2 句）'], ['medium', '适中（3–4 句）'], ['long', '多说一点（5–8 句）']]) {
    const opt = doc.createElement('option');
    opt.value = v; opt.textContent = text;
    replyLengthSelect.appendChild(opt);
  }
  controls.advReplyLength = replyLengthSelect;
  groupText.appendChild(makeRow('advReplyLength', '每次说多少', '角色每次回复大约几句，从下一条回复开始；说得越少，说完越快、用量越少', replyLengthSelect, { valSuffix: undefined }));

  // advNarration
  const narrationSwitch = makeSwitch('cfg-advNarration');
  controls.advNarration = narrationSwitch;
  groupText.appendChild(makeRow('advNarration', '旁白', '台词之间偶尔插一行旁白，写角色的动作、神情和周围发生的事，只显示不配音。从下一条回复开始', narrationSwitch, { valSuffix: undefined }));

  // advOfferIdeas
  const offerIdeasSwitch = makeSwitch('cfg-advOfferIdeas');
  controls.advOfferIdeas = offerIdeasSwitch;
  groupText.appendChild(makeRow('advOfferIdeas', '每次给我选项', '每条回复后自动给出三句你可以说的话，点一句就发出，也可以照常自己打字。每条回复会多发一次请求', offerIdeasSwitch, { valSuffix: undefined }));

  // advIdleOpening
  const idleOpeningSelect = doc.createElement('select');
  idleOpeningSelect.id = 'cfg-advIdleOpening';
  idleOpeningSelect.className = 'adv-config-select';
  for (const [v, text] of [['off', '关闭'], ['2', '安静 2 分钟后'], ['5', '安静 5 分钟后'], ['10', '安静 10 分钟后']]) {
    const opt = doc.createElement('option');
    opt.value = v; opt.textContent = text;
    idleOpeningSelect.appendChild(opt);
  }
  controls.advIdleOpening = idleOpeningSelect;
  groupText.appendChild(makeRow('advIdleOpening', '安静久了主动开口', '停在输入框没说话时，角色会先找你说一次话，等你开口后才会有下一次；隔了 4 小时以上再回来，角色会先打招呼。每次用量和发一条消息一样', idleOpeningSelect, { valSuffix: undefined }));
  body.appendChild(groupText);

  // --- Group 3: 自动播放与语音 ---
  const groupPlay = doc.createElement('section');
  groupPlay.className = 'adv-config-group';

  const groupPlayTitle = doc.createElement('h3');
  groupPlayTitle.className = 'adv-config-group-title';
  groupPlayTitle.textContent = '自动播放与语音';
  groupPlay.appendChild(groupPlayTitle);

  // advAutoMode
  const autoModeSelect = doc.createElement('select');
  autoModeSelect.id = 'cfg-advAutoMode';
  autoModeSelect.className = 'adv-config-select';
  for (const [v, text] of [['voice-priority', ADV_LABELS['voice-priority']], ['normal', ADV_LABELS.normal]]) {
    const opt = doc.createElement('option');
    opt.value = v; opt.textContent = text;
    autoModeSelect.appendChild(opt);
  }
  controls.advAutoMode = autoModeSelect;
  const rowAutoMode = makeRow('advAutoMode', '文字与语音', '语音同步从声音开始时出字，自动播放等说完再翻句；点击仍可先看文字', autoModeSelect, { valSuffix: undefined });
  groupPlay.appendChild(rowAutoMode);

  // advAutoBaseMs
  const autoBaseInput = doc.createElement('input');
  autoBaseInput.type = 'range';
  autoBaseInput.id = 'cfg-advAutoBaseMs';
  autoBaseInput.className = 'adv-config-slider';
  autoBaseInput.min = '0';
  autoBaseInput.max = '6000';
  autoBaseInput.step = '50';
  controls.advAutoBaseMs = autoBaseInput;
  const rowAutoBase = makeRow('advAutoBaseMs', '自动播放基础等待', '每页基础停留时间，听语音的时间也算在内（0–6000 毫秒）', autoBaseInput, { valSuffix: ' ms' });
  groupPlay.appendChild(rowAutoBase);

  // advAutoPerCharMs
  const autoPerCharInput = doc.createElement('input');
  autoPerCharInput.type = 'range';
  autoPerCharInput.id = 'cfg-advAutoPerCharMs';
  autoPerCharInput.className = 'adv-config-slider';
  autoPerCharInput.min = '0';
  autoPerCharInput.max = '200';
  autoPerCharInput.step = '5';
  controls.advAutoPerCharMs = autoPerCharInput;
  const rowAutoPerChar = makeRow('advAutoPerCharMs', '自动播放每字等待', '依主要语言字数累加（0–200 毫秒）', autoPerCharInput, { valSuffix: ' ms' });
  groupPlay.appendChild(rowAutoPerChar);

  // advInterruptVoice
  const interruptSwitch = makeSwitch('cfg-advInterruptVoice');
  controls.advInterruptVoice = interruptSwitch;
  const rowInterrupt = makeRow('advInterruptVoice', '推进时打断语音', '推进下一句对话时立即停止上一句语音', interruptSwitch, { valSuffix: undefined });
  groupPlay.appendChild(rowInterrupt);

  // Global voiceMode toggle
  const voiceModeBtn = makeSwitch('cfg-voiceMode');
  listen(voiceModeBtn, 'click', () => { draftVoiceMode = voiceModeBtn.value === 'true'; });

  const rowVoiceMode = makeRow('voiceMode', '自动播放语音（全局）', '开启后角色回复自动播放合成配音', voiceModeBtn, { valSuffix: undefined, hasError: false });
  groupPlay.appendChild(rowVoiceMode);

  const handsFreeSwitch = makeSwitch('cfg-handsFree');
  controls.handsFree = handsFreeSwitch;
  groupPlay.appendChild(makeRow('handsFree', '连续语音对话', '用麦克风说话后，角色会一口气说完，再自动打开麦克风听你说；不说话、改用打字或再点一下麦克风就停。只在这台设备上生效', handsFreeSwitch, { valSuffix: undefined, hasError: false }));

  // Kept by character in this browser, not in the chat's settings; saved and dropped with the rest of the page.
  const voiceVolume = createVoiceVolume({ getCharacter: () => getCharacter?.(), getSession: () => getSession?.() });
  disposers.push(() => voiceVolume.destroy());
  const volumeInput = doc.createElement('input');
  volumeInput.type = 'range';
  volumeInput.id = 'cfg-voiceVolume';
  volumeInput.className = 'adv-config-slider';
  volumeInput.min = String(VOICE_VOLUME.min);
  volumeInput.max = String(VOICE_VOLUME.max);
  volumeInput.step = String(VOICE_VOLUME.step);
  controls.voiceVolume = volumeInput;
  const rowVolume = makeRow('voiceVolume', '角色音量', '只调现在这个角色，100% 是原声。聊过之后，松手会把上一句念给你听', volumeInput, { valSuffix: '%', hasError: false });
  groupPlay.appendChild(rowVolume);
  listen(volumeInput, 'input', () => showSliderValue('voiceVolume', volumeInput.value, '%'));
  listen(volumeInput, 'change', () => { voiceVolume.sample(Number(volumeInput.value)); });

  body.appendChild(groupPlay);
  body.appendChild(createShortcutList(doc));

  // --- Group 4: 高级与外部设定 ---
  const groupNav = doc.createElement('section');
  groupNav.className = 'adv-config-group adv-config-nav-group';

  const groupNavTitle = doc.createElement('h3');
  groupNavTitle.className = 'adv-config-group-title';
  groupNavTitle.textContent = '更多设置';
  groupNav.appendChild(groupNavTitle);

  const navBtns = doc.createElement('div');
  navBtns.className = 'adv-config-nav-buttons';

  const btnModels = doc.createElement('button');
  btnModels.type = 'button';
  btnModels.id = 'cfg-btn-models';
  btnModels.className = 'adv-config-btn-link';
  btnModels.innerHTML = '<svg viewBox="0 0 24 24"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-6h2v6zm0-8h-2V7h2v2z" fill="currentColor"/></svg><span>对话模型设置…</span>';
  listen(btnModels, 'click', () => {
    close({ revert: true });
    onModelSettings?.();
  });

  const btnSession = doc.createElement('button');
  btnSession.type = 'button';
  btnSession.id = 'cfg-btn-session';
  btnSession.className = 'adv-config-btn-link';
  btnSession.innerHTML = '<svg viewBox="0 0 24 24"><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V5c0-1.1-.9-2-2-2zm-5 14H7v-2h7v2zm3-4H7v-2h10v2zm0-4H7V7h10v2z" fill="currentColor"/></svg><span>角色音色与会话参数…</span>';
  listen(btnSession, 'click', () => {
    close({ revert: true });
    onSessionSettings?.();
  });

  navBtns.appendChild(btnModels);
  navBtns.appendChild(btnSession);
  groupNav.appendChild(navBtns);
  body.appendChild(groupNav);

  // Footer
  const footer = doc.createElement('footer');
  footer.className = 'adv-config-footer';

  const globalError = doc.createElement('div');
  globalError.className = 'adv-config-footer-status';
  globalError.id = 'cfg-global-error';
  globalError.setAttribute('aria-live', 'polite');
  globalError.hidden = true;
  globalError.setAttribute('hidden', '');
  footer.appendChild(globalError);

  const footerBtns = doc.createElement('div');
  footerBtns.className = 'adv-config-footer-buttons';
  for (const [id, label, callback] of [
    ['cfg-btn-home', '返回首页', onReturnHome], ['cfg-btn-center', '设置中心', onOpenSettings],
  ]) {
    if (!callback) continue;
    const button = doc.createElement('button'); button.type = 'button'; button.id = id;
    button.className = 'adv-config-btn'; button.textContent = label;
    listen(button, 'click', () => { close({ revert: true }); callback(); });
    footerBtns.appendChild(button);
  }

  const btnCancel = doc.createElement('button');
  btnCancel.type = 'button';
  btnCancel.className = 'adv-config-btn adv-config-btn-cancel';
  btnCancel.dataset.action = 'cancel';
  btnCancel.textContent = '关闭 (Esc)';
  listen(btnCancel, 'click', () => close({ revert: true }));

  const btnSave = doc.createElement('button');
  btnSave.type = 'button';
  btnSave.className = 'adv-config-btn adv-config-btn-save';
  btnSave.dataset.action = 'save';
  btnSave.textContent = '保存设置';
  listen(btnSave, 'click', () => save());

  footerBtns.appendChild(btnCancel);
  footerBtns.appendChild(btnSave);
  footer.appendChild(footerBtns);
  dialog.appendChild(footer);

  // Live typewriter for text speed sample
  function startSampleTypewriter(speed) {
    if (sampleTimer !== null) {
      clock.clearTimeout(sampleTimer);
      sampleTimer = null;
    }
    const mql = matchMedia?.('(prefers-reduced-motion: reduce)');
    const isReduced = Boolean(mql?.matches);
    if (isReduced || speed === 0) {
      sampleText.textContent = SAMPLE_TEXT;
      return;
    }
    const clusters = splitGraphemes(SAMPLE_TEXT);
    let index = 0;
    sampleText.textContent = '';
    function step() {
      index++;
      sampleText.textContent = clusters.slice(0, index).join('');
      if (index < clusters.length) {
        sampleTimer = clock.setTimeout(step, speed);
      } else {
        sampleTimer = null;
      }
    }
    sampleTimer = clock.setTimeout(step, speed);
  }

  // Subscribe to reduced motion changes to update typewriter
  const mql = matchMedia?.('(prefers-reduced-motion: reduce)');
  const handleMotionChange = (e) => {
    if (e.matches) {
      if (sampleTimer !== null) {
        clock.clearTimeout(sampleTimer);
        sampleTimer = null;
      }
      sampleText.textContent = SAMPLE_TEXT;
    }
  };
  if (mql?.addEventListener) {
    mql.addEventListener('change', handleMotionChange);
    disposers.push(() => mql.removeEventListener('change', handleMotionChange));
  } else if (mql?.addListener) {
    mql.addListener(handleMotionChange);
    disposers.push(() => mql.removeListener(handleMotionChange));
  }

  // Live input handlers
  listen(controls.advWindowOpacity, 'input', () => {
    const v = controls.advWindowOpacity.value;
    showSliderValue('advWindowOpacity', v, '%');
    clearFieldError('advWindowOpacity');
    const parsed = validateAdvField('advWindowOpacity', v, DEFAULT_SESSION_SETTINGS);
    if (parsed.valid) onPreview?.({ advWindowOpacity: parsed.value });
  });

  listen(controls.advTextIntervalMs, 'input', () => {
    const v = controls.advTextIntervalMs.value;
    showSliderValue('advTextIntervalMs', v, ' ms');
    clearFieldError('advTextIntervalMs');
    const parsed = validateAdvField('advTextIntervalMs', v, DEFAULT_SESSION_SETTINGS);
    startSampleTypewriter(Number(v));
    if (parsed.valid) onPreview?.({ advTextIntervalMs: parsed.value });
  });

  listen(controls.advAutoBaseMs, 'input', () => {
    const v = controls.advAutoBaseMs.value;
    showSliderValue('advAutoBaseMs', v, ' ms');
    clearFieldError('advAutoBaseMs');
  });

  listen(controls.advAutoPerCharMs, 'input', () => {
    const v = controls.advAutoPerCharMs.value;
    showSliderValue('advAutoPerCharMs', v, ' ms');
    clearFieldError('advAutoPerCharMs');
  });

  const handleOutfitChange = () => {
    const v = controls.advOutfit.value;
    clearFieldError('advOutfit');
    if (validAdvSetting('advOutfit', v)) {
      onPreview?.({ advOutfit: v });
    }
  };
  listen(controls.advOutfit, 'change', handleOutfitChange);
  listen(controls.advOutfit, 'input', handleOutfitChange);

  for (const key of ['advBlink', 'advLipSync']) {
    listen(controls[key], 'click', () => {
      const parsed = validateAdvField(key, controls[key].value, DEFAULT_SESSION_SETTINGS);
      if (parsed.valid) onPreview?.({ [key]: parsed.value });
    });
  }

  listen(controls.advPrimaryLanguage, 'change', () => {
    clearFieldError('advLanguages');
    if (controls.advPrimaryLanguage.value === controls.advSubtitleLanguage.value) {
      controls.advSubtitleLanguage.value = controls.advPrimaryLanguage.value === 'zh' ? 'ja' : 'zh';
    }
    onPreview?.({
      advPrimaryLanguage: controls.advPrimaryLanguage.value,
      advSubtitleLanguage: controls.advSubtitleLanguage.value,
    });
  });

  listen(controls.advSubtitleLanguage, 'change', () => {
    clearFieldError('advLanguages');
    onPreview?.({
      advPrimaryLanguage: controls.advPrimaryLanguage.value,
      advSubtitleLanguage: controls.advSubtitleLanguage.value,
    });
  });

  listen(controls.advPlayerName, 'input', () => {
    clearFieldError('advPlayerName');
  });

  // Keyboard navigation & Focus trapping
  listen(dialog, 'keydown', (e) => {
    if (embedded) return; // The shared settings dialog owns Escape and focus.
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      close({ revert: true });
      return;
    }
    if (e.key === 'Tab') {
      const focusable = getFocusableElements(dialog);
      if (!focusable.length) {
        e.preventDefault();
        return;
      }
      const first = focusable[0];
      const last = focusable.at(-1);
      if (!dialog.contains(doc.activeElement) ||
          (e.shiftKey && doc.activeElement === first) ||
          (!e.shiftKey && doc.activeElement === last)) {
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
      }
    }
  });

  function getFocusableElements(root) {
    return [...root.querySelectorAll('button, input, select, textarea, [tabindex]')]
      .filter(el => !el.disabled && el.tabIndex >= 0 && !isElementHidden(el));
  }

  function clearFieldError(key) {
    const err = errorEls[key];
    if (err) {
      err.hidden = true;
      err.setAttribute('hidden', '');
      err.textContent = '';
    }
    rowEls[key]?.classList.remove('has-error');
    if (globalError) {
      globalError.hidden = true;
      globalError.setAttribute('hidden', '');
      globalError.textContent = '';
      globalError.classList.remove('is-info');
    }
  }

  function setFieldError(key, msg) {
    const err = errorEls[key];
    if (err) {
      err.hidden = false;
      err.removeAttribute('hidden');
      err.textContent = msg;
    }
    rowEls[key]?.classList.add('has-error');
  }

  function clearAllErrors() {
    for (const key of Object.keys(errorEls)) {
      clearFieldError(key);
    }
    if (globalError) {
      globalError.hidden = true;
      globalError.setAttribute('hidden', '');
      globalError.textContent = '';
      globalError.classList.remove('is-info');
    }
  }

  function populateCostumes(selectedOutfit) {
    // Populate advOutfit options from current costumes
    const costumes = typeof getCostumes === 'function' ? (getCostumes() || []) : [];
    controls.advOutfit.innerHTML = '';

    const optDefault = doc.createElement('option');
    optDefault.value = '';
    optDefault.textContent = '默认（角色包默认）';
    controls.advOutfit.appendChild(optDefault);

    const installedIds = new Set();
    for (const c of costumes) {
      if (!c || !c.id) continue;
      const id = String(c.id);
      installedIds.add(id);
      const opt = doc.createElement('option');
      opt.value = id;
      opt.textContent = String(c.name || c.id);
      controls.advOutfit.appendChild(opt);
    }

    const storedOutfit = String(selectedOutfit || '');
    if (storedOutfit && !installedIds.has(storedOutfit)) {
      const optExtra = doc.createElement('option');
      optExtra.value = storedOutfit;
      optExtra.textContent = `（未安装）${storedOutfit}`;
      controls.advOutfit.appendChild(optExtra);
    }
    controls.advOutfit.value = storedOutfit;
  }

  function load(settings) {
    const values = pickSettings(settings, DEFAULT_SESSION_SETTINGS);
    controls.advPlayerName.value = String(values.advPlayerName);
    controls.advPrimaryLanguage.value = String(values.advPrimaryLanguage);
    controls.advSubtitleLanguage.value = String(values.advSubtitleLanguage);
    controls.advWindowOpacity.value = String(values.advWindowOpacity);
    controls.advTextIntervalMs.value = String(values.advTextIntervalMs);
    controls.advAutoBaseMs.value = String(values.advAutoBaseMs);
    controls.advAutoPerCharMs.value = String(values.advAutoPerCharMs);
    controls.advAutoMode.value = String(values.advAutoMode);
    controls.advReplyLength.value = String(values.advReplyLength);
    controls.advIdleOpening.value = String(values.advIdleOpening);
    setSwitch(controls.advNarration, values.advNarration);
    setSwitch(controls.advOfferIdeas, values.advOfferIdeas);
    setSwitch(controls.advInterruptVoice, values.advInterruptVoice);
    setSwitch(controls.advBlink, values.advBlink);
    setSwitch(controls.advLipSync, values.advLipSync);
    populateCostumes(values.advOutfit);

    showSliderValue('advWindowOpacity', values.advWindowOpacity, '%');
    showSliderValue('advTextIntervalMs', values.advTextIntervalMs, ' ms');
    showSliderValue('advAutoBaseMs', values.advAutoBaseMs, ' ms');
    showSliderValue('advAutoPerCharMs', values.advAutoPerCharMs, ' ms');

    setSwitch(voiceModeBtn, draftVoiceMode);
    rowVolume.hidden = Boolean(getCharacter?.()?.textOnly);
    setSwitch(handsFreeSwitch, getHandsFree());
    volumeInput.value = String(voiceVolume.get());
    showSliderValue('voiceVolume', voiceVolume.get(), '%');

    sizeInput.value = String(getTextSize());
    showTextSize();

    startSampleTypewriter(values.advTextIntervalMs);
  }

  function read() {
    const result = {};
    for (const key of CONFIG_PANEL_FIELDS) {
      const raw = controls[key].value;
      const parsed = validateAdvField(key, raw, DEFAULT_SESSION_SETTINGS);
      if (!parsed.valid) {
        throw new Error(parsed.error);
      }
      result[key] = parsed.value;
    }
    const langErr = validateAdvLanguages(result.advPrimaryLanguage, result.advSubtitleLanguage);
    if (langErr) {
      throw new Error(langErr);
    }
    return result;
  }

  function getFirstControl() {
    const bodyControls = getFocusableElements(body);
    return bodyControls[0] || getFocusableElements(dialog)[0] || null;
  }

  function focusFirstControl() {
    const target = getFirstControl();
    target?.focus?.();
    return target;
  }

  listen(doc, 'focusin', () => {
    if (!isOpen || embedded) return;
    if (!dialog.contains(doc.activeElement)) {
      focusFirstControl();
    }
  });

  listen(doc, 'keydown', (e) => {
    if (!isOpen || embedded) return;
    if (e.key === 'Tab' && !dialog.contains(doc.activeElement)) {
      e.preventDefault();
      focusFirstControl();
    }
  });

  function open() {
    if (isOpen) return;
    editorRevision++;
    isOpen = true;
    savedFocus = doc.activeElement;

    const session = getSession?.();
    baseline = pickSettings(session?.settings, DEFAULT_SESSION_SETTINGS);
    baselineVoiceMode = Boolean(voiceEnabled?.());
    draftVoiceMode = baselineVoiceMode;

    clearAllErrors();
    load(baseline);
    loadedSnapshot = snapshot();

    overlay.hidden = false;
    overlay.removeAttribute('hidden');
    onOpen?.();

    if (!embedded) focusFirstControl();
  }

  const snapshot = () => JSON.stringify([CONFIG_PANEL_FIELDS.map(key => controls[key].value), draftVoiceMode, volumeInput.value, sizeInput.value]);

  // The edits a closing panel would drop, as a function that saves them after all. Null when there are none.
  function unsavedEdits() {
    if (saving || snapshot() === loadedSnapshot) return null;
    let values;
    try { values = read(); } catch { return null; }
    const patch = Object.fromEntries(Object.entries(values).filter(([key, value]) => value !== baseline[key]));
    const origin = getSession?.();
    const voiceMode = draftVoiceMode !== baselineVoiceMode ? draftVoiceMode : null;
    const volume = Number(volumeInput.value), textSize = Number(sizeInput.value), handsFree = handsFreeSwitch.value === 'true';
    return async () => {
      if (getSession?.() !== origin) return false;
      voiceVolume.set(volume);
      setTextSize(textSize);
      setHandsFree(handsFree);
      if (voiceMode !== null && voiceMode !== Boolean(voiceEnabled?.())) toggleVoice?.();
      try {
        if (Object.keys(patch).length && await saveSettings?.(patch) === false) throw new Error('未能确认设置已保存');
        return true;
      } catch (error) {
        onSaveError?.(error, origin);
        return null;
      }
    };
  }

  /** @returns {(() => Promise<boolean | null>) | null} saves the dropped edits; resolves false in another chat, null on failure */
  function close({ revert = false } = {}) {
    if (!isOpen) return null;
    const dropped = revert ? unsavedEdits() : null;
    editorRevision++;

    if (sampleTimer !== null) {
      clock.clearTimeout(sampleTimer);
      sampleTimer = null;
    }

    if (revert) {
      onRevert?.(baseline);
      if (Boolean(voiceEnabled?.()) !== baselineVoiceMode) {
        toggleVoice?.();
      }
    }

    overlay.hidden = true;
    overlay.setAttribute('hidden', '');
    isOpen = false;
    voiceVolume.stopSample();
    onClose?.();

    if (!embedded && savedFocus?.isConnected && typeof savedFocus.focus === 'function') {
      savedFocus.focus();
    }
    return dropped;
  }

  function save() {
    if (saving) return saving;
    if (!isOpen) return false;
    clearAllErrors();
    let hasError = false;
    let firstInvalid = null;
    const values = {};

    for (const key of CONFIG_PANEL_FIELDS) {
      const raw = controls[key].value;
      const parsed = validateAdvField(key, raw, DEFAULT_SESSION_SETTINGS);
      if (!parsed.valid) {
        setFieldError(key, parsed.error);
        hasError = true;
        firstInvalid ||= controls[key];
      } else {
        values[key] = parsed.value;
      }
    }

    const langErr = validateAdvLanguages(controls.advPrimaryLanguage.value, controls.advSubtitleLanguage.value);
    if (langErr) {
      setFieldError('advLanguages', langErr);
      hasError = true;
      firstInvalid ||= controls.advSubtitleLanguage;
    }

    if (hasError) {
      if (globalError) {
        globalError.hidden = false;
        globalError.removeAttribute('hidden');
        globalError.textContent = '请检查并修正上述标红设置项。';
      }
      firstInvalid?.focus?.();
      return false;
    }

    const origin = getSession?.();
    const revision = editorRevision;
    const ownsEditor = () => isOpen && revision === editorRevision && getSession?.() === origin;
    const submitted = snapshot();
    const status = (message, info = false) => {
      globalError.hidden = false;
      globalError.removeAttribute('hidden');
      globalError.classList.toggle('is-info', info);
      globalError.textContent = message;
      globalError.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    };
    const failed = error => {
      if (ownsEditor()) status(`保存尚未确认：${error?.message || error || '请稍后重试'}。编辑内容已保留，可再次保存。`);
      else onSaveError?.(error, origin);
      return false;
    };
    const confirmed = result => {
      if (result === false) return failed(new Error('未能确认设置已保存'));
      if (ownsEditor()) {
        if (snapshot() === submitted) close({ revert: false });
        else status('本次提交已保存；保存期间新增的修改已保留，请再次保存。', true);
      }
      return true;
    };
    try {
      const result = saveSettings?.(values);
      if (result === false) return failed(new Error('未能确认设置已保存'));
      // The application applies the local snapshot before starting its write.
      // Closing during confirmation must not revert those submitted values.
      baseline = pickSettings(origin?.settings, DEFAULT_SESSION_SETTINGS);
      if (draftVoiceMode !== Boolean(voiceEnabled?.())) toggleVoice?.();
      voiceVolume.set(Number(volumeInput.value));
      setTextSize(Number(sizeInput.value));
      setHandsFree(handsFreeSwitch.value === 'true');
      baselineVoiceMode = Boolean(voiceEnabled?.());
      loadedSnapshot = submitted;
      if (!result || typeof result.then !== 'function') return confirmed(result);
      btnSave.disabled = true;
      btnSave.textContent = '正在保存…';
      saving = Promise.resolve(result).then(confirmed, failed).finally(() => {
        saving = null;
        btnSave.disabled = false;
        btnSave.textContent = '保存设置';
      });
      return saving;
    } catch (error) { return failed(error); }
  }

  if (container) {
    container.appendChild(overlay);
  }
  if (embedded) body.appendChild(globalError);

  return {
    open,
    close,
    load,
    refreshCostumes() { populateCostumes(controls.advOutfit.value); },
    read,
    save,
    focusFirstControl,
    getFirstControl,
    get isOpen() { return isOpen; },
    get saving() { return saving !== null; },
    get element() { return overlay; },
    get controls() { return controls; },
    get errorElements() { return errorEls; },
    get valElements() { return valEls; },
    destroy() {
      editorRevision++;
      isOpen = false;
      for (const off of disposers.splice(0)) off();
      if (sampleTimer !== null) {
        clock.clearTimeout(sampleTimer);
        sampleTimer = null;
      }
      overlay.remove();
    },
  };
}
