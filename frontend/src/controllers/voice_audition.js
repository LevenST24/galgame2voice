// @ts-check
// Per-emotion Voice Audition Bench Controller.
// Renders static reference-audio diagnostics for the selected character and
// drives single-track / sequential-batch live audition using one <audio> element.
import { requestJson as defaultRequestJson } from '../api.js';
import { getErrorMessage } from '../request.js';
import { showToast as defaultShowToast } from '../ui.js';
import { formatEmotionLabel } from './behavior_schema.js';
import { createEmotionEditor, missingEmotions } from './voice_emotion_edit.js';

export const DEFAULT_AUDITION_SAMPLES = Object.freeze({
  ja: 'こんにちは、今日もいい天気ですね。一緒に少しお話しませんか？',
  zh: '你好呀，今天天气真不错，要一起聊聊天吗？',
  en: 'Hello there! It is such a lovely day today, shall we chat for a bit?',
});

export const ISSUE_BADGE_LABELS = Object.freeze({
  missing: '缺失',
  unreadable: '无法读取',
  too_short: '太短',
  too_long: '太长',
  text_empty: '文本为空',
  text_mismatch_suspect: '可能不符',
});

export const ENGINE_OFFLINE_HINT = '语音引擎没有连接，请先在「设置中心 → 语音服务」里启动或连接引擎。';
const BUILTIN_TEXT_ONLY_FALLBACK = '当前角色为内置文字角色，不包含语音，无法试听。';
const UNWEIGHTED_PACK_FALLBACK = '这个角色包没有配置 GPT/SoVITS 语音权重，目前作为文字角色使用，无法试听。';

const MAX_SAMPLE_CHARS = 100;

/** @param {string} lang @returns {string} */
const sampleForLanguage = (lang) => (
  lang === 'zh' || lang === 'en' || lang === 'ja' ? DEFAULT_AUDITION_SAMPLES[lang] : DEFAULT_AUDITION_SAMPLES.ja
);

/** @param {any} err @returns {boolean} */
const isAbortError = (err) => Boolean(err && (err.name === 'AbortError' || err.code === 'ABORT_ERR'));

/**
 * @param {string} tag
 * @param {string} [className]
 * @param {string} [text]
 * @returns {any}
 */
function makeEl(tag, className = '', text = '') {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text) el.textContent = text;
  return el;
}

/**
 * @param {string} url
 * @param {AbortSignal} signal
 * @returns {Promise<{ src: string, revoke: () => void }>}
 */
async function defaultLoadAudioSrc(url, signal) {
  if (typeof globalThis.fetch !== 'function' || typeof globalThis.URL?.createObjectURL !== 'function') {
    return { src: url, revoke() {} };
  }
  const resp = await globalThis.fetch(url, { signal });
  if (!resp.ok) throw new Error(`音频文件读取失败（HTTP ${resp.status}）`);
  const objUrl = globalThis.URL.createObjectURL(await resp.blob());
  return {
    src: objUrl,
    revoke: () => { try { globalThis.URL.revokeObjectURL(objUrl); } catch (_) { /* ignore */ } },
  };
}

/**
 * @param {{
 *   toggleBtn?: any,
 *   panel?: any,
 *   getCharacterId: () => number | null,
 *   requestJson?: typeof defaultRequestJson,
 *   loadAudioSrc?: typeof defaultLoadAudioSrc,
 *   createAudioElement?: () => any,
 *   showToast?: typeof defaultShowToast,
 * }} options
 */
export function createVoiceAudition(options) {
  const {
    toggleBtn = null,
    panel = null,
    getCharacterId,
    requestJson = defaultRequestJson,
    loadAudioSrc = defaultLoadAudioSrc,
    createAudioElement = () => document.createElement('audio'),
    showToast = defaultShowToast,
  } = options;

  let isOpen = false;
  let disposed = false;
  /** @type {number | null} */
  let loadedCharacterId = null;
  /** @type {any} */
  let currentData = null;
  let loading = false;
  let loadError = '';
  let engineOfflineMessage = '';

  /** @type {string} */
  let sampleText = DEFAULT_AUDITION_SAMPLES.ja;
  let sampleEditedByUser = false;

  /** @type {AbortController | null} */
  let loadAbort = null;
  /** @type {AbortController | null} */
  let playAbort = null;
  let loadGeneration = 0;
  let playGeneration = 0;

  /** @type {any} */
  let audioEl = null;
  /** @type {(() => void) | null} */
  let activeRevoke = null;
  /** @type {(() => void) | null} */
  let activePlaybackCleanup = null;

  let batchRunning = false;
  let batchProgress = '';
  /** @type {string | null} */
  let activeEmotion = null;
  /** @type {'idle' | 'synthesizing' | 'playing'} */
  let activePhase = 'idle';
  /** @type {Set<string>} */
  const skippedEmotions = new Set();
  /** @type {Map<string, string>} */
  const rowErrors = new Map();

  /** @type {any} */
  let controlsWrap = null;
  /** @type {any} */
  let sampleInput = null;
  /** @type {any} */
  let playAllBtn = null;
  /** @type {any} */
  let progressEl = null;
  /** @type {any} */
  let engineHintEl = null;
  /** @type {any} */
  let listWrap = null;
  /** @type {any} */
  let noticeEl = null;

  const editor = createEmotionEditor({
    requestJson, showToast, onSaved: () => { void load({ force: true }); }, onChange: () => render(),
  });
  const canEdit = () => currentData?.kind === 'package' && currentData.is_builtin !== true;

  function ensureScaffold() {
    if (!panel || controlsWrap) return;
    panel.replaceChildren();
    noticeEl = makeEl('p', 'redeem-status audition-notice hidden');
    controlsWrap = makeEl('div', 'audition-controls hidden');

    const sampleRow = makeEl('div', 'field audition-sample-row');
    sampleInput = makeEl('input', 'audition-sample-input');
    sampleInput.type = 'text';
    sampleInput.maxLength = MAX_SAMPLE_CHARS;
    sampleInput.placeholder = `输入要试听的短句（最多 ${MAX_SAMPLE_CHARS} 字）`;
    sampleInput.value = sampleText;
    sampleInput.addEventListener('input', () => {
      sampleText = sampleInput.value;
      sampleEditedByUser = true;
    });
    sampleRow.append(makeEl('label', 'audition-sample-label', '试听样句'), sampleInput);

    const toolbar = makeEl('div', 'status-card-act audition-toolbar');
    toolbar.style.alignItems = 'center';
    playAllBtn = makeEl('button', 'btn ghost audition-play-all-btn', '▶ 全部试听');
    playAllBtn.type = 'button';
    playAllBtn.addEventListener('click', () => {
      if (batchRunning) stopPlayback();
      else void playAllEmotions();
    });
    progressEl = makeEl('span', 'rel-lv audition-progress hidden');
    engineHintEl = makeEl('span', 'redeem-status audition-engine-hint hidden');
    engineHintEl.style.color = 'var(--warn)';
    engineHintEl.setAttribute('role', 'status');
    toolbar.append(playAllBtn, progressEl, engineHintEl);

    controlsWrap.append(sampleRow, toolbar);
    listWrap = makeEl('div', 'memory-list audition-list');
    listWrap.style.maxHeight = '340px';
    listWrap.style.overflowY = 'auto';
    panel.append(noticeEl, controlsWrap, listWrap);
  }

  function releaseAudioMedia() {
    if (activePlaybackCleanup) {
      const cleanup = activePlaybackCleanup;
      activePlaybackCleanup = null;
      cleanup();
    }
    if (audioEl) {
      try { audioEl.pause?.(); } catch (_) { /* ignore */ }
      try { audioEl.currentTime = 0; } catch (_) { /* ignore */ }
      try { audioEl.removeAttribute?.('src'); } catch (_) { /* ignore */ }
      if ('src' in audioEl) audioEl.src = '';
    }
    if (activeRevoke) {
      const revoke = activeRevoke;
      activeRevoke = null;
      revoke();
    }
  }

  function stopPlayback({ keepSkipped = false } = {}) {
    playGeneration += 1;
    if (playAbort) { playAbort.abort(); playAbort = null; }
    releaseAudioMedia();
    batchRunning = false;
    batchProgress = '';
    activeEmotion = null;
    activePhase = 'idle';
    if (!keepSkipped) skippedEmotions.clear();
    render();
  }

  function abortLoad() {
    loadGeneration += 1;
    if (loadAbort) { loadAbort.abort(); loadAbort = null; }
    loading = false;
  }

  function stop() {
    abortLoad();
    stopPlayback();
  }

  function syncToggleUi() {
    panel?.classList.toggle('hidden', !isOpen);
    if (toggleBtn) {
      toggleBtn.setAttribute('aria-expanded', String(isOpen));
      toggleBtn.classList.toggle('is-active', isOpen);
    }
  }

  function renderToolbarState() {
    if (!controlsWrap) return;
    const emotions = Array.isArray(currentData?.emotions) ? currentData.emotions : [];
    const hasEmotions = Boolean(currentData && !currentData.text_only && emotions.length > 0);
    controlsWrap.classList.toggle('hidden', !hasEmotions || loading || Boolean(loadError));
    if (!hasEmotions) return;
    if (sampleInput && sampleInput.value !== sampleText) sampleInput.value = sampleText;
    if (playAllBtn) {
      playAllBtn.textContent = batchRunning ? '■ 停止' : '▶ 全部试听';
      playAllBtn.disabled = !batchRunning && !emotions.some((item) => item.playable);
    }
    if (progressEl) {
      progressEl.textContent = batchProgress;
      progressEl.classList.toggle('hidden', !batchProgress);
    }
    if (engineHintEl) {
      engineHintEl.textContent = engineOfflineMessage;
      engineHintEl.classList.toggle('hidden', !engineOfflineMessage);
    }
  }

  /** @param {any} item */
  function buildEmotionRow(item) {
    const isTextOnly = Boolean(currentData?.text_only);
    const issues = Array.isArray(item.issues) ? item.issues : [];
    const hasBlockingIssue = issues.some((issue) => issue?.severity !== 'warning');
    const canPlay = !isTextOnly && Boolean(item.playable);
    const row = makeEl('div', 'rel-card audition-row');
    if (hasBlockingIssue || (!isTextOnly && !item.playable)) row.style.borderColor = 'rgba(255, 107, 107, .28)';
    if (activeEmotion === item.emotion) row.style.borderColor = 'var(--brand-line)';
    if (skippedEmotions.has(item.emotion)) row.classList.add('is-skipped');

    const titleWrap = makeEl('div', 'rel-stage audition-emo-title');
    titleWrap.appendChild(makeEl('strong', '', formatEmotionLabel(item.emotion)));
    if (item.description) titleWrap.appendChild(makeEl('span', 'memory-layer-count audition-emo-desc', item.description));

    const meta = makeEl('div', 'rel-meta audition-row-meta');
    const durText = typeof item.duration_s === 'number' ? `${item.duration_s.toFixed(1)}s` : '--';
    meta.appendChild(makeEl('span', 'memory-layer-count audition-duration', durText));

    const badges = makeEl('span', 'rel-meta audition-badges');
    if (issues.length === 0) {
      badges.appendChild(makeEl('span', 'badge-status-pill badge-pill-green audition-badge', '正常'));
    } else {
      for (const issue of issues) {
        const label = issue.label || ISSUE_BADGE_LABELS[issue.code] || issue.code;
        const isWarn = issue.severity === 'warning';
        const badge = makeEl('span', `badge-status-pill ${isWarn ? 'badge-pill-yellow' : ''} audition-badge`, label);
        if (!isWarn) badge.style.setProperty('--dot', 'var(--bad)');
        if (issue.message) badge.title = issue.message;
        badges.appendChild(badge);
      }
    }
    if (skippedEmotions.has(item.emotion)) {
      badges.appendChild(makeEl('span', 'badge-status-pill badge-pill-gray audition-badge', '已跳过'));
    }
    meta.appendChild(badges);

    const isThisActive = activeEmotion === item.emotion;
    const btnLabel = isThisActive && activePhase === 'synthesizing' ? '■ 合成中…'
      : isThisActive && activePhase === 'playing' ? '■ 停止' : '▶ 试听';
    const playBtn = makeEl('button', 'memory-act audition-play-btn', btnLabel);
    playBtn.type = 'button';
    playBtn.style.padding = '0 10px';
    playBtn.disabled = !canPlay;
    if (!canPlay) playBtn.style.opacity = '0.45';
    if (!canPlay) {
      if (hasBlockingIssue || (!isTextOnly && issues.length)) {
        playBtn.title = issues.map((i) => i.message || i.label).join('；');
      } else if (isTextOnly) {
        playBtn.title = currentData?.message || UNWEIGHTED_PACK_FALLBACK;
      }
    }
    playBtn.addEventListener('click', () => {
      if (activeEmotion === item.emotion && activePhase !== 'idle') stopPlayback();
      else void playSingleEmotion(item);
    });
    meta.appendChild(playBtn);
    if (canEdit()) {
      const editBtn = makeEl('button', 'memory-act audition-edit-btn', '修改');
      editBtn.type = 'button';
      editBtn.style.padding = '0 10px';
      editBtn.title = '更换参考音频，或改正参考文本';
      editBtn.addEventListener('click', () => { stopPlayback(); editor.open(Number(loadedCharacterId), item); });
      meta.appendChild(editBtn);
    }

    const head = makeEl('div', 'rel-head audition-row-head');
    head.append(titleWrap, meta);
    const refText = makeEl('div', 'memory-panel-note audition-ref-text', (item.text || '').trim() ? item.text : '（参考文本为空）');
    row.append(head, refText);

    const rowError = rowErrors.get(item.emotion);
    const issueMessages = issues.map((i) => i.message).filter(Boolean);
    if (rowError || issueMessages.length) {
      const isErr = Boolean(rowError || hasBlockingIssue || (!isTextOnly && !item.playable));
      const detail = makeEl('div', 'memory-panel-note audition-issue-detail', rowError || issueMessages.join('；'));
      detail.style.color = isErr ? 'var(--danger)' : 'var(--warn)';
      row.appendChild(detail);
    }
    const form = editor.formFor(item.emotion);
    if (form) row.appendChild(form);
    return row;
  }

  function render() {
    if (!panel || !isOpen) return;
    ensureScaffold();
    renderToolbarState();
    if (!noticeEl || !listWrap) return;
    listWrap.replaceChildren();

    const charId = getCharacterId();
    let notice = '';
    if (!charId) notice = '请先在上方选择一个已保存的角色或自定义音色，再查看试听台。';
    else if (loading) notice = '正在检查参考音频…';
    else if (loadError) notice = loadError;
    else if (currentData?.text_only) {
      const isBuiltin = currentData.is_builtin === true
        || (currentData.is_builtin == null && currentData.kind === 'builtin');
      notice = currentData.message || (isBuiltin ? BUILTIN_TEXT_ONLY_FALLBACK : UNWEIGHTED_PACK_FALLBACK);
    } else if (currentData && !(Array.isArray(currentData.emotions) && currentData.emotions.length)) {
      notice = currentData.message || '当前音色没有可检查的参考音频。';
    }
    noticeEl.textContent = notice;
    noticeEl.classList.toggle('hidden', !notice);
    if (!charId || loading || loadError || !currentData) return;

    const emotions = Array.isArray(currentData.emotions) ? currentData.emotions : [];
    // The form needs more room than the scrolling list has.
    listWrap.style.maxHeight = editor.isOpen() ? 'none' : '340px';
    for (const item of emotions) listWrap.appendChild(buildEmotionRow(item));
    const missing = canEdit() ? missingEmotions(emotions) : [];
    if (!missing.length) return;
    const addForm = editor.formFor(null);
    if (addForm) { listWrap.appendChild(addForm); return; }
    const addBtn = makeEl('button', 'btn ghost audition-add-btn', '+ 添加情绪');
    addBtn.type = 'button';
    addBtn.title = `还没有音频：${missing.map(formatEmotionLabel).join('、')}。这些情绪现在用默认情绪的声音。`;
    addBtn.addEventListener('click', () => { stopPlayback(); editor.open(Number(loadedCharacterId), null, missing); });
    listWrap.appendChild(addBtn);
  }

  async function probeEngineStatus(gen, signal) {
    try {
      const status = await requestJson('/api/system/engine-status', { signal }, { timeoutMs: 5000 });
      if (disposed || gen !== loadGeneration) return;
      const st = status?.state;
      engineOfflineMessage = st && st !== 'ready' && st !== 'starting' ? ENGINE_OFFLINE_HINT : '';
      renderToolbarState();
    } catch (_) { /* Static check remains usable even if status probe fails. */ }
  }

  async function load({ force = false } = {}) {
    if (disposed) return;
    const charId = getCharacterId();
    if (!charId) {
      stop();
      loadedCharacterId = null;
      currentData = null;
      loadError = '';
      render();
      return;
    }
    if (!force && loadedCharacterId === charId && currentData && !loading) {
      render();
      return;
    }
    stop();
    editor.close();
    rowErrors.clear();
    skippedEmotions.clear();
    const gen = ++loadGeneration;
    const controller = new AbortController();
    loadAbort = controller;
    loading = true;
    loadError = '';
    currentData = null;
    render();

    const engineProbe = probeEngineStatus(gen, controller.signal);
    try {
      const data = await requestJson(
        `/api/characters/${encodeURIComponent(charId)}/voice-audition`,
        { signal: controller.signal },
        { timeoutMs: 15000 },
      );
      if (disposed || gen !== loadGeneration) return;
      loadedCharacterId = charId;
      currentData = data;
      loading = false;
      if (!sampleEditedByUser) sampleText = sampleForLanguage(data?.default_lang || 'ja');
      render();
      await engineProbe;
    } catch (err) {
      if (disposed || gen !== loadGeneration || isAbortError(err)) return;
      loading = false;
      loadedCharacterId = null;
      currentData = null;
      loadError = getErrorMessage(err?.data, err?.message || '读取试听列表失败，请稍后重试。');
      render();
    } finally {
      if (loadAbort === controller) loadAbort = null;
    }
  }

  function validateSampleText() {
    const raw = sampleInput ? sampleInput.value : sampleText || '';
    sampleText = raw;
    const text = raw.trim();
    if (!text) { showToast('请先输入试听样句。', 'info'); return null; }
    if ([...text].length > MAX_SAMPLE_CHARS) {
      showToast(`试听样句最多 ${MAX_SAMPLE_CHARS} 字，请缩短后再试听。`, 'error');
      return null;
    }
    return text;
  }

  /**
   * @param {string} url
   * @param {AbortSignal} signal
   * @param {number} gen
   */
  async function playAudioFromUrl(url, signal, gen) {
    releaseAudioMedia();
    const media = await loadAudioSrc(url, signal);
    if (disposed || signal.aborted || gen !== playGeneration) {
      media.revoke();
      throw Object.assign(new Error('Aborted'), { name: 'AbortError' });
    }
    activeRevoke = media.revoke;
    if (!audioEl) audioEl = createAudioElement();
    const audio = audioEl;
    audio.src = media.src;

    await new Promise((resolve, reject) => {
      let settled = false;
      const done = (fn, arg) => {
        if (settled) return;
        settled = true;
        cleanup();
        fn(arg);
      };
      const onEnded = () => done(resolve, undefined);
      const onError = () => done(reject, new Error('音频播放失败'));
      const onAbort = () => done(reject, Object.assign(new Error('Aborted'), { name: 'AbortError' }));
      const cleanup = () => {
        audio.removeEventListener('ended', onEnded);
        audio.removeEventListener('error', onError);
        signal.removeEventListener?.('abort', onAbort);
        if (activePlaybackCleanup === cleanup) activePlaybackCleanup = null;
      };
      activePlaybackCleanup = cleanup;
      audio.addEventListener('ended', onEnded);
      audio.addEventListener('error', onError);
      signal.addEventListener?.('abort', onAbort);
      Promise.resolve(audio.play()).catch((err) => done(reject, err));
    });
  }

  /**
   * @param {any} item
   * @param {string} text
   * @param {AbortSignal} signal
   * @param {number} gen
   * @returns {Promise<'played' | 'offline' | 'error' | 'aborted'>}
   */
  async function synthesizeAndPlayEmotion(item, text, signal, gen) {
    const charId = getCharacterId();
    if (!charId) return 'aborted';
    activeEmotion = item.emotion;
    activePhase = 'synthesizing';
    rowErrors.delete(item.emotion);
    render();
    try {
      const res = await requestJson(
        `/api/characters/${encodeURIComponent(charId)}/voice-audition`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ emotion: item.emotion, text }),
          signal,
        },
        { timeoutMs: 120000 },
      );
      if (disposed || signal.aborted || gen !== playGeneration) return 'aborted';
      engineOfflineMessage = '';
      activePhase = 'playing';
      render();
      await playAudioFromUrl(res.audio_url, signal, gen);
      return disposed || signal.aborted || gen !== playGeneration ? 'aborted' : 'played';
    } catch (err) {
      if (disposed || signal.aborted || gen !== playGeneration || isAbortError(err)) return 'aborted';
      if (err?.status === 503) {
        engineOfflineMessage = getErrorMessage(err?.data, err?.message || ENGINE_OFFLINE_HINT) || ENGINE_OFFLINE_HINT;
        renderToolbarState();
        return 'offline';
      }
      rowErrors.set(item.emotion, getErrorMessage(err?.data, err?.message || '试听合成失败，请稍后重试。'));
      render();
      return 'error';
    }
  }

  /** @param {any} item */
  async function playSingleEmotion(item) {
    if (!item?.playable || currentData?.text_only) return;
    const text = validateSampleText();
    if (!text) return;
    stopPlayback();
    const gen = playGeneration;
    const controller = new AbortController();
    playAbort = controller;
    await synthesizeAndPlayEmotion(item, text, controller.signal, gen);
    if (gen === playGeneration) {
      if (playAbort === controller) playAbort = null;
      releaseAudioMedia();
      activeEmotion = null;
      activePhase = 'idle';
      render();
    }
  }

  async function playAllEmotions() {
    if (currentData?.text_only) return;
    const emotions = Array.isArray(currentData?.emotions) ? currentData.emotions : [];
    if (!emotions.length) return;
    const text = validateSampleText();
    if (!text) return;
    stopPlayback();
    const gen = playGeneration;
    const controller = new AbortController();
    playAbort = controller;
    batchRunning = true;
    skippedEmotions.clear();
    rowErrors.clear();

    for (let idx = 0; idx < emotions.length; idx += 1) {
      if (disposed || controller.signal.aborted || gen !== playGeneration) break;
      const item = emotions[idx];
      batchProgress = `${idx + 1}/${emotions.length} · ${formatEmotionLabel(item.emotion)}`;
      if (!item.playable) {
        skippedEmotions.add(item.emotion);
        render();
        continue;
      }
      const outcome = await synthesizeAndPlayEmotion(item, text, controller.signal, gen);
      if (outcome === 'aborted' || outcome === 'offline') break;
    }

    if (gen === playGeneration) {
      if (playAbort === controller) playAbort = null;
      releaseAudioMedia();
      batchRunning = false;
      batchProgress = '';
      activeEmotion = null;
      activePhase = 'idle';
      render();
    }
  }

  function handleToggleClick() {
    isOpen = !isOpen;
    syncToggleUi();
    if (isOpen) void load({ force: true });
    else { editor.close(); stop(); }
  }

  toggleBtn?.addEventListener?.('click', handleToggleClick);
  syncToggleUi();

  /**
   * @param {number | null} [nextCharId]
   * @param {{ force?: boolean }} [opts]
   */
  async function onCharacterChange(nextCharId, { force = false } = {}) {
    const resolvedId = nextCharId === undefined ? getCharacterId() : nextCharId;
    if (!force && resolvedId === loadedCharacterId && currentData) return;
    stop();
    loadedCharacterId = null;
    currentData = null;
    rowErrors.clear();
    skippedEmotions.clear();
    if (isOpen) await load({ force: true });
  }

  function dispose() {
    disposed = true;
    stop();
    toggleBtn?.removeEventListener?.('click', handleToggleClick);
    isOpen = false;
    syncToggleUi();
  }

  return { toggle: handleToggleClick, load, stop, onCharacterChange, isOpen: () => isOpen, dispose };
}
