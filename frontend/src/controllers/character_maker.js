// @ts-check
// 4-step New-Character Wizard controller: collects persona metadata, portrait images,
// and per-emotion reference audio clips, submits to POST /api/characters/create, and
// renders the pre-export check report reusing pack_check.js.
import { getConsoleToken, isUsableConsoleToken, promptConsoleToken } from '../auth.js';
import { getErrorMessage } from '../request.js';
import { formatEmotionLabel } from './behavior_schema.js';
import { normalizePackCheckReport, renderPackCheckPanel } from './pack_check.js';
import { createPersonaWriter } from './persona_writer.js';
import { readTavernCard } from './tavern_card.js';
import {
  LANG_OPTIONS,
  MAX_REF_AUDIO_S,
  MIN_REF_AUDIO_S,
  WIZARD_EMOTION_OPTIONS,
  audioFileSignature,
  buildCreateCharacterFormData,
  createEmptyEmotionRow,
  createEmptyMakerDraft,
  isDurationInRange,
  probeAudioFileDuration,
  validateImageFile,
  validateStep1,
  validateStep2,
  validateStep3,
} from './character_maker_helpers.js';

const STEP_LABELS = Object.freeze(['基本信息', '立绘图片', '情绪与音频', '确认生成']);

function style(el, props) {
  Object.assign(el.style, props);
  return el;
}

/**
 * @param {Document | any} doc
 * @param {string} tag
 * @param {string} [className]
 * @param {string} [text]
 * @returns {any}
 */
function makeEl(doc, tag, className = '', text = '') {
  const el = doc.createElement(tag);
  if (className) el.className = className;
  if (text) el.textContent = text;
  return el;
}

/**
 * @param {Document | any} doc
 * @param {string} text
 * @param {'ok' | 'error' | 'warn'} kind
 */
function makeStatusTag(doc, text, kind) {
  const variant = kind === 'ok' ? ' tag-configured' : (kind === 'error' ? ' tag-unconfigured' : '');
  const pill = makeEl(doc, 'span', `provider-status-tag${variant}`);
  const dot = makeEl(doc, 'span', 'status-indicator-dot');
  dot.setAttribute('aria-hidden', 'true');
  const label = makeEl(doc, 'span', '', text);
  pill.append(dot, label);
  return pill;
}

/** @param {string} url */
function revokeUrl(url) {
  if (!url) return;
  try {
    globalThis.URL?.revokeObjectURL?.(url);
  } catch {
    // ignore
  }
}

/** @param {File | Blob} file */
function makeObjectUrl(file) {
  try {
    return globalThis.URL?.createObjectURL?.(file) || '';
  } catch {
    return '';
  }
}

/**
 * Restores a previously chosen file onto a freshly created `<input type="file">` via
 * DataTransfer so the browser keeps showing the filename after re-renders without firing `change`.
 * @param {any} input
 * @param {File | Blob | null} file
 */
function restoreFileInput(input, file) {
  if (!input || !file || typeof globalThis.DataTransfer !== 'function') return;
  try {
    const dt = new globalThis.DataTransfer();
    dt.items.add(/** @type {File} */ (file));
    input.files = dt.files;
  } catch {
    // Skip gracefully when DataTransfer is unavailable or rejects non-File blobs.
  }
}

/**
 * @param {{
 *   toggleBtn?: any,
 *   panel?: any,
 *   doc?: Document | any,
 *   fetchImpl?: typeof fetch,
 *   probeDuration?: typeof probeAudioFileDuration,
 *   onCreated?: (data: any) => Promise<void> | void,
 *   showToast?: (message: string, kind?: string) => void,
 * }} options
 */
export function createCharacterMaker(options) {
  const {
    toggleBtn = null,
    panel = null,
    doc = typeof globalThis.document !== 'undefined' ? globalThis.document : null,
    fetchImpl = (...args) => globalThis.fetch(...args),
    probeDuration = probeAudioFileDuration,
    onCreated = undefined,
    showToast = () => {},
  } = options;

  let isOpen = false;
  let shownPage = '';
  let disposed = false;
  let step = 1;
  let submitting = false;
  let errorMessage = '';
  let cardNote = '';
  /** @type {any} */
  let createdResult = null;
  let draft = createEmptyMakerDraft();

  function invalidateAllRowProbes() {
    for (const row of draft.emotions) {
      row.probeToken = (row.probeToken || 0) + 1;
    }
  }

  function revokeAllPreviewUrls() {
    revokeUrl(draft.defaultPortraitUrl);
    draft.defaultPortraitUrl = '';
    for (const row of draft.emotions) {
      revokeUrl(row.portraitUrl);
      row.portraitUrl = '';
    }
  }

  function resetDraft() {
    revokeAllPreviewUrls();
    invalidateAllRowProbes();
    step = 1;
    errorMessage = '';
    cardNote = '';
    createdResult = null;
    draft = createEmptyMakerDraft();
  }

  function nextUnusedEmotionCode() {
    const used = new Set(draft.emotions.map((r) => r.name.trim()));
    const hit = WIZARD_EMOTION_OPTIONS.find(([code]) => !used.has(code));
    return hit ? hit[0] : '';
  }

  function syncToggleState() {
    if (toggleBtn) toggleBtn.setAttribute('aria-expanded', String(isOpen));
    if (panel) {
      panel.classList?.toggle('hidden', !isOpen);
      panel.setAttribute('data-maker-step', String(step));
    }
  }

  /** @param {string} msg */
  function setError(msg) {
    errorMessage = msg;
    render();
  }

  /** @param {number} targetStep */
  function goNext(targetStep) {
    if (targetStep === 2) {
      const err = validateStep1(draft);
      if (err) { setError(err); return; }
    } else if (targetStep === 3) {
      const err = validateStep2(draft);
      if (err) { setError(err); return; }
    } else if (targetStep === 4) {
      const err = validateStep3(draft);
      if (err) { setError(err); return; }
    }
    errorMessage = '';
    step = targetStep;
    render();
  }

  /** @param {any} input @param {() => void} onDone */
  function readImageChoice(input, target, label, onDone) {
    const file = input?.files?.[0] || null;
    const currentFile = target === 'default'
      ? draft.defaultPortraitFile
      : draft.emotions[target]?.portraitFile;
    if (!file || file === currentFile) return;
    if (input) input.value = '';
    const filename = String(file.name || 'image.png');
    const err = validateImageFile(file, filename, label);
    if (err) {
      errorMessage = err;
      showToast(err, 'error');
      render();
      return;
    }
    const prevUrl = target === 'default' ? draft.defaultPortraitUrl : draft.emotions[target]?.portraitUrl;
    const url = makeObjectUrl(file);
    if (prevUrl) revokeUrl(prevUrl);
    if (target === 'default') {
      draft.defaultPortraitFile = file;
      draft.defaultPortraitName = filename;
      draft.defaultPortraitUrl = url;
    } else if (draft.emotions[target]) {
      draft.emotions[target].portraitFile = file;
      draft.emotions[target].portraitName = filename;
      draft.emotions[target].portraitUrl = url;
    }
    errorMessage = '';
    onDone();
  }

  /** @param {File} file */
  async function fillFromCard(file) {
    if (createdResult) resetDraft();
    const target = draft;
    let card;
    try {
      card = await readTavernCard(file);
    } catch (error) {
      showToast(/** @type {Error} */ (error).message, 'error');
      return;
    }
    if (disposed || draft !== target) return;
    const typed = draft.systemPrompt.trim();
    if (typed && typed !== card.persona && !globalThis.confirm('用角色卡里的内容替换已经填写的角色名和人设？')) return;
    draft.name = card.name;
    draft.systemPrompt = card.persona;
    draft.lore = card.lore;
    draft.openings = card.openings;
    draft.textOnly = true; // A card never comes with a voice.
    const filename = file.name || 'card.png';
    const usable = Boolean(card.picture) && !validateImageFile(card.picture, filename, '默认立绘');
    if (usable) {
      revokeUrl(draft.defaultPortraitUrl);
      draft.defaultPortraitFile = card.picture;
      draft.defaultPortraitName = filename;
      draft.defaultPortraitUrl = makeObjectUrl(/** @type {Blob} */ (card.picture));
    }
    errorMessage = '';
    isOpen = true;
    step = 1;
    cardNote = [
      `已读入角色卡「${card.name}」${usable ? '，卡片图片会用作立绘' : '，立绘在下一步选'}。看看人设有没有要改的，再点「下一步」。`,
      card.openings.length ? `卡里写好的 ${card.openings.length} 个开场也会带上，新聊天里点「设个开场」就能选。` : '',
      card.lore.length ? `世界书里有 ${card.lore.length} 条会一起带上，聊到它们的关键词时角色才会想起来。` : '',
      card.skippedLore ? `另有 ${card.skippedLore} 条世界书用不上（没有关键词、只管排版或太长），没有带上。` : '',
      card.shortened ? '原卡太长，人设后面的部分被截掉了。' : '',
    ].filter(Boolean).join('');
    render();
  }

  /** @param {number} idx @param {any} input */
  async function handleEmotionAudioChange(idx, input) {
    const row = draft.emotions[idx];
    const file = input?.files?.[0] || null;
    if (!row || !file) return;
    const nextName = String(file.name || `emotion_${idx}.wav`);
    const prevSig = audioFileSignature(row.audioFile, row.audioName);
    const nextSig = audioFileSignature(file, nextName);
    const isSameFile = file === row.audioFile || (prevSig !== null && prevSig === nextSig);
    if (isSameFile && (row.durationProbing || row.durationS !== null || row.durationError)) return;
    if (input) input.value = '';
    const myToken = (row.probeToken = (row.probeToken || 0) + 1);
    row.audioFile = file;
    row.audioName = nextName;
    row.durationS = null;
    row.durationError = '';
    row.durationProbing = true;
    errorMessage = '';
    render();

    const duration = await probeDuration(file);
    if (disposed || !draft.emotions.includes(row) || myToken !== row.probeToken) return;
    row.durationProbing = false;
    row.durationS = duration;
    if (duration !== null && !isDurationInRange(duration)) {
      row.durationError = `当前 ${duration.toFixed(1)} 秒，需要 ${MIN_REF_AUDIO_S}–${MAX_REF_AUDIO_S} 秒`;
    } else if (duration === null) {
      row.durationError = '未能读取时长，提交后由服务端校验（需 3–10 秒）';
    } else {
      row.durationError = '';
    }
    render();
  }

  /** @param {boolean} [retriedAuth] */
  async function sendCreateRequest(retriedAuth = false) {
    const headers = new Headers();
    const token = getConsoleToken();
    if (token && isUsableConsoleToken(token)) {
      headers.set('Authorization', `Bearer ${token}`);
    }
    const body = buildCreateCharacterFormData(draft);
    const resp = await fetchImpl('/api/characters/create', {
      method: 'POST',
      headers,
      body,
    });
    if (resp.status === 401 && !retriedAuth) {
      let nextToken = null;
      try { nextToken = await promptConsoleToken('服务需要访问令牌验证'); } catch { /* ignore */ }
      if (nextToken) return sendCreateRequest(true);
    }
    const data = await resp.json().catch(() => null);
    return { ok: resp.ok, status: resp.status, data };
  }

  async function handleSubmit() {
    if (submitting) return;
    const err = validateStep1(draft) || validateStep2(draft) || validateStep3(draft);
    if (err) { setError(err); return; }
    submitting = true;
    errorMessage = '';
    render();
    try {
      const { ok, status, data } = await sendCreateRequest(false);
      if (disposed) return;
      if (!ok) {
        const fallback = status ? `HTTP ${status}` : '新建角色失败，请确认本机服务正在运行后重试。';
        const msg = getErrorMessage(data, fallback);
        errorMessage = msg;
        showToast(msg, 'error');
        return;
      }
      createdResult = data;
      showToast(`已创建并切换到新角色「${data?.name || draft.name.trim()}」`, 'success');
      if (typeof onCreated === 'function') {
        try {
          await onCreated(data);
        } catch (err2) {
          showToast(err2?.message || '角色包已创建，但切换列表失败，请点击「扫描」刷新。', 'info');
        }
      }
    } catch (e) {
      if (disposed) return;
      const msg = e?.message || '新建角色失败，请确认本机服务正在运行后重试。';
      errorMessage = msg;
      showToast(msg, 'error');
    } finally {
      if (!disposed) {
        submitting = false;
        render();
      }
    }
  }

  function renderStepper() {
    const bar = style(makeEl(doc, 'div'), { display: 'flex', flexWrap: 'wrap', gap: '6px', marginBottom: '10px' });
    STEP_LABELS.forEach((label, idx) => {
      const num = idx + 1;
      const chip = makeEl(doc, 'span', 'status-card-meta-tag', `${num}. ${label}`);
      style(chip, num === step
        ? { fontWeight: '700', borderColor: 'var(--accent, currentColor)' }
        : { opacity: num < step ? '0.9' : '0.55' });
      bar.appendChild(chip);
    });
    return bar;
  }

  function renderField(labelText, control, hintText = '') {
    const wrap = makeEl(doc, 'div', 'field');
    wrap.appendChild(makeEl(doc, 'label', '', labelText));
    wrap.appendChild(control);
    if (hintText) wrap.appendChild(makeEl(doc, 'small', 'memory-panel-note', hintText));
    return wrap;
  }

  function makeInput(type, value, placeholder, attr, val, onChange) {
    const el = makeEl(doc, type === 'textarea' ? 'textarea' : 'input');
    if (type === 'textarea') el.rows = 4;
    else el.type = type;
    el.value = value;
    if (placeholder) el.placeholder = placeholder;
    el.setAttribute(attr, val);
    el.addEventListener('input', () => onChange(el.value));
    return el;
  }

  function renderStep1() {
    const body = makeEl(doc, 'div');
    const cardInput = makeEl(doc, 'input');
    cardInput.type = 'file';
    cardInput.accept = '.png,.json,image/png,application/json';
    cardInput.setAttribute('data-maker-field', 'card');
    cardInput.addEventListener('change', () => {
      const file = cardInput.files?.[0];
      cardInput.value = '';
      if (file) void fillFromCard(file);
    });
    const row = style(makeEl(doc, 'div', 'field-row-2'), { marginTop: '12px' });
    row.append(
      renderField('角色名（必填）', makeInput('text', draft.name, '例如：星野 凛', 'data-maker-field', 'name', (v) => { draft.name = v; })),
      renderField('角色 ID（可选）', makeInput('text', draft.characterId, '留空时按角色名自动生成', 'data-maker-field', 'characterId', (v) => { draft.characterId = v; })),
    );
    const persona = makeInput('textarea', draft.systemPrompt, '填写角色的性格、背景和说话方式…', 'data-maker-field', 'systemPrompt', (v) => { draft.systemPrompt = v; });
    const personaField = renderField('人设文字（必填）', persona);
    personaField.appendChild(createPersonaWriter({ textarea: persona, getName: () => draft.name.trim(), showToast, doc }).element);
    body.append(
      renderField('有酒馆（SillyTavern）角色卡？选 PNG 或 JSON，自动填好下面的内容（可选）', cardInput, cardNote),
      row,
      personaField,
      renderField('作品 ID（可选）', makeInput('text', draft.work, '可选，英文字母/数字/下划线/短横线，如 my_story', 'data-maker-field', 'work', (v) => { draft.work = v; })),
      renderField('角色简介（可选）', makeInput('text', draft.description, '一句话简介（可选）', 'data-maker-field', 'description', (v) => { draft.description = v; })),
    );
    return body;
  }

  function renderThumb(url, altText) {
    const img = style(makeEl(doc, 'img'), { width: '72px', height: '96px', objectFit: 'cover', borderRadius: '6px', display: 'block' });
    img.src = url;
    img.alt = altText;
    return img;
  }

  function renderPreviewRow(url, filename, onRemove) {
    const row = style(makeEl(doc, 'div'), { display: 'flex', alignItems: 'center', gap: '10px' });
    row.append(renderThumb(url, filename), makeEl(doc, 'span', 'memory-panel-note', filename));
    if (onRemove) {
      const clearBtn = makeEl(doc, 'button', 'btn ghost danger', '移除');
      clearBtn.type = 'button';
      clearBtn.addEventListener('click', onRemove);
      row.appendChild(clearBtn);
    }
    return row;
  }

  /** @param {any} card @param {any} row @param {number} idx */
  function appendEmotionPortrait(card, row, idx) {
    const label = formatEmotionLabel(row.name.trim()) || `情绪 ${idx + 1}`;
    const pInput = makeEl(doc, 'input');
    pInput.type = 'file';
    pInput.accept = '.png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp';
    pInput.setAttribute('data-maker-portrait-emo', String(idx));
    restoreFileInput(pInput, row.portraitFile);
    pInput.addEventListener('change', () => readImageChoice(pInput, idx, `情绪「${label}」的立绘`, render));
    card.appendChild(renderField(`情绪「${label}」立绘（可选）`, pInput));
    if (!row.portraitUrl) return;
    card.appendChild(renderPreviewRow(row.portraitUrl, row.portraitName || label, () => {
      revokeUrl(row.portraitUrl);
      row.portraitUrl = '';
      row.portraitFile = null;
      row.portraitName = '';
      render();
    }));
  }

  function renderStep2() {
    const body = makeEl(doc, 'div');
    const card = style(makeEl(doc, 'div', 'rel-card'), { marginBottom: '8px' });
    const defInput = makeEl(doc, 'input');
    defInput.type = 'file';
    defInput.accept = '.png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp';
    defInput.setAttribute('data-maker-field', 'portraitDefault');
    restoreFileInput(defInput, draft.defaultPortraitFile);
    defInput.addEventListener('change', () => readImageChoice(defInput, 'default', '默认立绘', render));
    card.appendChild(renderField('默认立绘（必选，PNG / JPG / WebP，≤10 MiB）', defInput));
    if (draft.defaultPortraitUrl) card.appendChild(renderPreviewRow(draft.defaultPortraitUrl, draft.defaultPortraitName || '默认立绘', null));
    const optNote = makeEl(doc, 'div', 'settings-note');
    optNote.appendChild(makeEl(doc, 'p', '', '可选：在下面为单个情绪上传独立差分立绘，未上传的情绪会自动复用默认立绘。'));
    body.append(card, optNote);

    draft.emotions.forEach((row, idx) => {
      const emoCard = style(makeEl(doc, 'div', 'rel-card'), { marginTop: '8px' });
      appendEmotionPortrait(emoCard, row, idx);
      body.appendChild(emoCard);
    });
    return body;
  }

  function renderStep3() {
    const body = makeEl(doc, 'div');
    const silent = makeEl(doc, 'input');
    silent.type = 'checkbox';
    silent.checked = draft.textOnly;
    silent.setAttribute('data-maker-field', 'textOnly');
    silent.addEventListener('change', () => {
      draft.textOnly = silent.checked;
      errorMessage = '';
      render();
      panel?.querySelector?.('[data-maker-field="textOnly"]')?.focus?.();
    });
    const silentLabel = style(makeEl(doc, 'label'), { display: 'flex', alignItems: 'center', gap: '6px', marginBottom: '8px' });
    silentLabel.append(silent, makeEl(doc, 'span', '', '先不配声音，只用文字聊天'));
    body.appendChild(silentLabel);
    body.appendChild(style(
      makeEl(doc, 'p', 'memory-panel-note', draft.textOnly ? '不需要参考音频，直接点「下一步」就行。想让表情跟着情绪变，可以在这里添加情绪并上传对应的立绘。声音以后能在「试听台」里补。' : `每个情绪需要独立的参考音频（${MIN_REF_AUDIO_S}–${MAX_REF_AUDIO_S} 秒）和逐字对应的参考文本。聊天里每句台词的情绪只有这 7 种，没有添加的情绪会用默认情绪的音频。`),
      { marginBottom: '8px' },
    ));

    draft.emotions.forEach((row, idx) => {
      const card = style(makeEl(doc, 'div', 'rel-card'), { marginBottom: '8px' });
      card.setAttribute('data-maker-emo-row', String(idx));

      const head = style(makeEl(doc, 'div'), { display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap', marginBottom: '6px' });
      const defLabel = style(makeEl(doc, 'label'), { display: 'inline-flex', alignItems: 'center', gap: '4px', flexShrink: '0', whiteSpace: 'nowrap' });
      const radio = makeEl(doc, 'input');
      radio.type = 'radio';
      radio.name = 'makerDefaultEmotion';
      radio.checked = draft.defaultEmotionIndex === idx;
      radio.setAttribute('data-maker-emo-default', String(idx));
      radio.addEventListener('change', () => { draft.defaultEmotionIndex = idx; });
      defLabel.append(radio, makeEl(doc, 'span', '', '默认情绪'));

      const usedInOtherRows = new Set(
        draft.emotions
          .filter((_, otherIdx) => otherIdx !== idx)
          .map((other) => other.name.trim()),
      );
      const nameSel = style(makeEl(doc, 'select'), { flex: '1 1 120px', width: 'auto', minWidth: '0' });
      nameSel.setAttribute('data-maker-emo-name', String(idx));
      for (const [code, label] of WIZARD_EMOTION_OPTIONS) {
        const opt = makeEl(doc, 'option', '', label);
        opt.value = code;
        opt.disabled = usedInOtherRows.has(code);
        if (row.name === code) opt.selected = true;
        nameSel.appendChild(opt);
      }
      nameSel.value = row.name;
      nameSel.addEventListener('change', () => {
        const nextVal = String(nameSel.value || '').trim();
        if (!nextVal || usedInOtherRows.has(nextVal)) {
          nameSel.value = row.name;
          return;
        }
        row.name = nextVal;
        render();
        panel?.querySelector?.(`[data-maker-emo-name="${idx}"]`)?.focus?.();
      });

      const langSel = style(makeEl(doc, 'select'), { flex: '0 1 120px', width: 'auto', minWidth: '0' });
      langSel.setAttribute('data-maker-emo-lang', String(idx));
      for (const [val, text] of LANG_OPTIONS) {
        const opt = makeEl(doc, 'option', '', text);
        opt.value = val;
        if (row.lang === val) opt.selected = true;
        langSel.appendChild(opt);
      }
      langSel.addEventListener('change', () => { row.lang = langSel.value; });

      if (draft.textOnly) head.appendChild(nameSel);
      else head.append(defLabel, nameSel, langSel);
      if (draft.emotions.length > 1) {
        const delBtn = style(makeEl(doc, 'button', 'btn ghost danger', '删除'), { flexShrink: '0' });
        delBtn.type = 'button';
        delBtn.setAttribute('data-maker-emo-remove', String(idx));
        delBtn.addEventListener('click', () => {
          revokeUrl(row.portraitUrl);
          draft.emotions.splice(idx, 1);
          if (draft.defaultEmotionIndex >= draft.emotions.length) draft.defaultEmotionIndex = Math.max(0, draft.emotions.length - 1);
          else if (draft.defaultEmotionIndex > idx) draft.defaultEmotionIndex -= 1;
          render();
        });
        head.appendChild(delBtn);
      }
      card.appendChild(head);
      if (draft.textOnly) {
        appendEmotionPortrait(card, row, idx);
        body.appendChild(card);
        return;
      }

      const audioInput = makeEl(doc, 'input');
      audioInput.type = 'file';
      audioInput.accept = '.wav,.ogg,.mp3,.flac,.m4a,.aac,audio/*';
      audioInput.setAttribute('data-maker-audio', String(idx));
      restoreFileInput(audioInput, row.audioFile);
      audioInput.addEventListener('change', () => { void handleEmotionAudioChange(idx, audioInput); });
      card.appendChild(renderField('参考音频（3–10 秒）', audioInput));

      if (row.audioName) {
        const metaRow = style(makeEl(doc, 'div'), { display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap', marginBottom: '6px' });
        metaRow.appendChild(makeEl(doc, 'span', 'font-mono memory-panel-note', row.audioName));
        if (row.durationProbing) metaRow.appendChild(makeStatusTag(doc, '正在读取时长…', 'warn'));
        else if (row.durationS !== null && isDurationInRange(row.durationS)) metaRow.appendChild(makeStatusTag(doc, `${row.durationS.toFixed(1)} 秒 · 符合要求`, 'ok'));
        else if (row.durationError) metaRow.appendChild(makeStatusTag(doc, row.durationError, 'error'));
        card.appendChild(metaRow);
      }

      card.appendChild(renderField('参考文本（必填）', makeInput('text', row.text, '逐字填写参考音频里说的话（必填）', 'data-maker-emo-text', String(idx), (v) => { row.text = v; })));
      body.appendChild(card);
    });

    const addRow = style(makeEl(doc, 'div'), { display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' });
    const atEmotionCap = draft.emotions.length >= WIZARD_EMOTION_OPTIONS.length;
    const addBtn = makeEl(doc, 'button', 'btn ghost', '添加情绪');
    addBtn.type = 'button';
    addBtn.disabled = atEmotionCap;
    addBtn.addEventListener('click', () => {
      const nextCode = nextUnusedEmotionCode();
      if (!nextCode) return;
      draft.emotions.push(createEmptyEmotionRow(nextCode));
      render();
    });
    addRow.appendChild(addBtn);
    if (atEmotionCap) addRow.appendChild(makeEl(doc, 'span', 'memory-panel-note', `${WIZARD_EMOTION_OPTIONS.length} 种情绪都已添加`));
    body.appendChild(addRow);
    return body;
  }

  function renderStep4() {
    const body = makeEl(doc, 'div');
    const card = style(makeEl(doc, 'div', 'rel-card'), { display: 'flex', flexDirection: 'column', gap: '6px' });
    card.append(
      makeEl(doc, 'strong', '', `角色名：${draft.name.trim()}`),
      makeEl(doc, 'span', 'memory-panel-note font-mono', `角色 ID：${draft.characterId.trim() || '（自动按角色名生成）'}`),
    );
    if (draft.work.trim()) card.appendChild(makeEl(doc, 'span', 'memory-panel-note', `作品 ID：${draft.work.trim()}`));
    if (draft.defaultPortraitUrl) card.appendChild(renderThumb(draft.defaultPortraitUrl, draft.defaultPortraitName || '默认立绘'));
    const defName = formatEmotionLabel(draft.emotions[draft.defaultEmotionIndex]?.name.trim() || '');
    card.appendChild(makeEl(doc, 'span', 'memory-panel-note', draft.textOnly ? '只用文字聊天，没有声音' : `情绪数量：${draft.emotions.length}（默认：${defName}）`));
    if (draft.openings.length) card.appendChild(makeEl(doc, 'span', 'memory-panel-note', `开场：${draft.openings.length} 个`));
    if (draft.lore.length) card.appendChild(makeEl(doc, 'span', 'memory-panel-note', `设定资料：${draft.lore.length} 条`));
    const emoSummary = style(makeEl(doc, 'ul', 'memory-panel-note'), { paddingLeft: '18px' });
    draft.emotions.forEach((row) => {
      const dur = row.durationS !== null ? ` · ${row.durationS.toFixed(1)}s` : '';
      emoSummary.appendChild(makeEl(doc, 'li', '', `${formatEmotionLabel(row.name.trim())}${draft.textOnly ? '' : ` [${row.lang}]${dur}`}${row.portraitFile ? ' · 含独立立绘' : ''}`));
    });
    card.append(emoSummary, makeEl(doc, 'p', 'memory-panel-note', '向导生成的角色包不包含 GPT / SoVITS 权重；生成后检查报告出现「未配置语音权重」提示属于正常现象。'));
    body.appendChild(card);
    return body;
  }

  function renderCreatedView() {
    const body = makeEl(doc, 'div');
    const banner = style(makeEl(doc, 'div', 'settings-note'), { marginBottom: '8px' });
    banner.append(
      makeEl(doc, 'strong', '', `角色包「${createdResult?.name || draft.name.trim()}」已生成`),
      makeEl(doc, 'p', 'memory-panel-note', `已注册到角色列表（目录：${createdResult?.folder || createdResult?.package_id || ''}），并切换到该角色。`),
      makeEl(doc, 'p', 'memory-panel-note', draft.textOnly ? '现在就可以用文字聊天。想让角色开口说话，先在「试听台」里给情绪添加参考音频，再在「语音权重」里选好 GPT 和 SoVITS 模型文件。' : '想让角色开口说话，在上方「语音权重」里选好 GPT 和 SoVITS 模型文件，再点「保存权重」。'),
    );
    const actions = style(makeEl(doc, 'div'), { display: 'flex', gap: '8px', marginTop: '10px' });
    const againBtn = makeEl(doc, 'button', 'btn ghost', '再建一个');
    againBtn.type = 'button';
    againBtn.addEventListener('click', () => { resetDraft(); render(); });
    const closeBtn = makeEl(doc, 'button', 'btn primary', '完成');
    closeBtn.type = 'button';
    closeBtn.addEventListener('click', () => { isOpen = false; syncToggleState(); });
    actions.append(againBtn, closeBtn);
    body.append(banner, renderPackCheckPanel(doc, normalizePackCheckReport(createdResult?.check || {})), actions);
    return body;
  }

  function render() {
    if (!panel || !doc || disposed) return;
    panel.innerHTML = '';
    syncToggleState();
    if (!isOpen) return;
    // The pages differ in height, so the button just pressed would leave the next one out of sight.
    const page = createdResult ? 'created' : String(step);
    if (shownPage && page !== shownPage) panel.scrollIntoView?.({ block: 'start' });
    shownPage = page;
    if (createdResult) { panel.appendChild(renderCreatedView()); return; }

    panel.appendChild(renderStepper());
    if (errorMessage) {
      const errEl = style(makeEl(doc, 'p', 'settings-error', errorMessage), { marginBottom: '8px' });
      errEl.setAttribute('role', 'alert');
      panel.appendChild(errEl);
    }
    panel.appendChild(step === 1 ? renderStep1() : step === 2 ? renderStep2() : step === 3 ? renderStep3() : renderStep4());

    const footer = style(makeEl(doc, 'div'), { display: 'flex', gap: '8px', marginTop: '10px', justifyContent: 'flex-end' });
    if (step > 1) {
      const prevBtn = makeEl(doc, 'button', 'btn ghost', '上一步');
      prevBtn.type = 'button';
      prevBtn.disabled = submitting;
      prevBtn.addEventListener('click', () => { errorMessage = ''; step -= 1; render(); });
      footer.appendChild(prevBtn);
    }
    if (step < 4) {
      const nextBtn = makeEl(doc, 'button', 'btn primary', '下一步');
      nextBtn.type = 'button';
      nextBtn.addEventListener('click', () => goNext(step + 1));
      footer.appendChild(nextBtn);
    } else {
      const submitBtn = makeEl(doc, 'button', 'btn primary', submitting ? '正在生成…' : '生成角色包');
      submitBtn.type = 'button';
      submitBtn.disabled = submitting;
      submitBtn.addEventListener('click', () => { void handleSubmit(); });
      footer.appendChild(submitBtn);
    }
    panel.appendChild(footer);
  }

  function handleToggle() {
    isOpen = !isOpen;
    if (isOpen && createdResult) resetDraft();
    render();
  }

  toggleBtn?.addEventListener?.('click', handleToggle);
  syncToggleState();

  return {
    isOpen: () => isOpen,
    open: () => { isOpen = true; render(); },
    fillFromCard,
    close: () => { isOpen = false; syncToggleState(); },
    reset: () => { resetDraft(); render(); },
    dispose: () => {
      if (disposed) return;
      disposed = true;
      invalidateAllRowProbes();
      toggleBtn?.removeEventListener?.('click', handleToggle);
      revokeAllPreviewUrls();
    },
  };
}
