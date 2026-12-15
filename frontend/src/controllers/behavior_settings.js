// @ts-check
// Visual Character Behavior Pack Editor controller (lazy-loaded inside #gp-memory).
// Edits basic affection bounds, positive_keywords, easter_eggs, story_events, and raw JSON
// while preserving untouched config fields (negative_keywords, relationship_stages, custom_stages, milestones).
import { getConsoleToken, isUsableConsoleToken } from '../auth.js';
import { connectionMessage, getErrorMessage, requestJson as defaultRequestJson } from '../request.js';
import {
  BEHAVIOR_EMOTION_OPTIONS,
  BEHAVIOR_SOURCE_META,
  MAX_BEHAVIOR_JSON_BYTES,
  RESET_CONFIRM_MS,
  UNBOUND_CHARACTER_HINT,
  UNSUPPORTED_BEHAVIOR_API_HINT,
  buildGuidedPayload,
  extractErrorDetail,
  formatKeywordList,
  formatStoryEventChoices,
  isPlainObject,
  nextUniqueId,
  normalizeCharacterId,
  normalizeDraftConfig,
  parseBehaviorJsonDraft,
  parseKeywordList,
  parseStoryEventChoices,
  safeBehaviorFilename,
  validateBehaviorDraft,
} from './behavior_schema.js';
import {
  createBehaviorFormHelpers,
  renderBasicSection,
  renderEasterEggsSection,
  renderPositiveSection,
  renderStoryEventsSection,
} from './behavior_sections.js';

export {
  BEHAVIOR_EMOTION_OPTIONS,
  BEHAVIOR_SOURCE_META,
  MAX_BEHAVIOR_JSON_BYTES,
  UNBOUND_CHARACTER_HINT,
  UNSUPPORTED_BEHAVIOR_API_HINT,
  formatKeywordList,
  formatStoryEventChoices,
  nextUniqueId,
  parseKeywordList,
  parseStoryEventChoices,
  safeBehaviorFilename,
};

/**
 * Builds a filesystem-safe `<name>.zip` fallback filename for character pack exports.
 * @param {unknown} rawName
 * @returns {string}
 */
export function safePackFilename(rawName) {
  const cleaned = String(rawName ?? '')
    .trim()
    .replace(/[\\/:*?"<>|\u0000-\u001f\s]+/g, '_')
    .replace(/^[_.-]+|[_.-]+$/g, '');
  return `${cleaned || 'character'}.zip`;
}

/**
 * Extracts a safe download filename from a Content-Disposition header (RFC 5987 `filename*` or `filename`).
 * @param {string | null | undefined} headerValue
 * @param {string} [fallback]
 * @returns {string}
 */
export function parseContentDispositionFilename(headerValue, fallback = 'character.zip') {
  const raw = String(headerValue || '');
  let candidate = '';
  const extMatch = /filename\*\s*=\s*(?:UTF-8|utf-8)?'[^']*'([^;\r\n]+)/i.exec(raw);
  if (extMatch && extMatch[1]) {
    const encoded = extMatch[1].trim().replace(/^"(.*)"$/, '$1');
    try {
      candidate = decodeURIComponent(encoded);
    } catch {
      candidate = encoded;
    }
  } else {
    const quotedMatch = /filename\s*=\s*"([^"\r\n]+)"/i.exec(raw);
    const bareMatch = quotedMatch || /filename\s*=\s*([^;\r\n]+)/i.exec(raw);
    if (bareMatch && bareMatch[1]) {
      candidate = bareMatch[1].trim();
    }
  }
  const base = candidate.replace(/^.*[\\/]/, '').replace(/[\u0000-\u001f<>:"|?*]+/g, '_').trim();
  return base || fallback;
}

/**
 * @param {{
 *   detailsEl: HTMLDetailsElement | any,
 *   bodyEl: HTMLElement | any,
 *   getCharacterId: () => number | string | null | undefined,
 *   getCharacterName?: () => string | null | undefined,
 *   requestJson?: typeof defaultRequestJson,
 *   fetchImpl?: typeof fetch,
 *   showToast?: (message: string, kind?: string) => void,
 * }} options
 */
export function createBehaviorSettings({
  detailsEl,
  bodyEl,
  getCharacterId,
  getCharacterName = () => '',
  requestJson = defaultRequestJson,
  fetchImpl = (...args) => globalThis.fetch(...args),
  showToast = () => {},
}) {
  const doc = bodyEl?.ownerDocument || detailsEl?.ownerDocument || globalThis.document;
  let disposed = false;
  let loadGeneration = 0;
  /** @type {AbortController | null} */
  let loadController = null;
  /** @type {number | null} */
  let loadedCharacterId = null;
  let characterName = '';
  let source = 'default';
  let writable = false;
  /** @type {string | null} */
  let validationWarning = null;
  /** @type {Record<string, any> | null} */
  let draftConfig = null;
  let jsonMode = false;
  let jsonDraftText = '';
  let dirty = false;
  let busy = false;
  let exportingPack = false;
  let errorText = '';
  let resetConfirmArmed = false;
  /** @type {ReturnType<typeof setTimeout> | null} */
  let resetConfirmTimer = null;
  /** @type {HTMLElement | null} */
  let errorEl = null;

  const isOpen = () => Boolean(detailsEl && detailsEl.open);

  function disarmResetConfirm() {
    if (resetConfirmTimer !== null) {
      clearTimeout(resetConfirmTimer);
      resetConfirmTimer = null;
    }
    resetConfirmArmed = false;
  }

  function resetInFlight({ rerender = true } = {}) {
    const wasBusy = busy || exportingPack;
    busy = false;
    exportingPack = false;
    disarmResetConfirm();
    loadGeneration += 1;
    loadController?.abort();
    loadController = null;
    if (rerender && wasBusy && !disposed && draftConfig && isOpen()) {
      render();
    }
  }

  function cancelLoad() {
    resetInFlight({ rerender: true });
  }

  function setError(message) {
    errorText = message || '';
    if (errorEl) {
      errorEl.textContent = errorText;
      errorEl.classList.toggle('hidden', !errorText);
    }
  }

  function renderNotice(text, { isError = false, allowRetry = false } = {}) {
    if (!bodyEl || !doc) return;
    disarmResetConfirm();
    errorEl = null;
    bodyEl.innerHTML = '';
    const box = doc.createElement('p');
    box.className = isError ? 'settings-error' : 'memory-empty';
    box.textContent = text;
    bodyEl.appendChild(box);
    if (allowRetry) {
      const bar = doc.createElement('div');
      bar.className = 'status-card-act';
      const retryBtn = doc.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'btn ghost';
      retryBtn.setAttribute('data-behavior-action', 'retry');
      retryBtn.textContent = '重试';
      retryBtn.addEventListener('click', () => { void load(); });
      bar.appendChild(retryBtn);
      bodyEl.appendChild(bar);
    }
  }

  function toggleMode() {
    if (busy || !draftConfig) return;
    if (!jsonMode) {
      draftConfig = buildGuidedPayload(draftConfig);
      jsonDraftText = JSON.stringify(draftConfig, null, 2);
      jsonMode = true;
      errorText = '';
      render();
      return;
    }
    const parsed = parseBehaviorJsonDraft(jsonDraftText);
    if (!parsed.ok) {
      setError(parsed.error);
      return;
    }
    draftConfig = normalizeDraftConfig(parsed.config);
    jsonMode = false;
    errorText = '';
    render();
  }

  /**
   * Builds the current draft BehaviorConfig from either JSON mode or guided mode.
   * @returns {{ ok: true, config: Record<string, any> } | { ok: false, error: string }}
   */
  function buildDraftConfig() {
    if (!draftConfig) return { ok: false, error: '当前没有可导出的行为配置。' };
    const built = jsonMode ? parseBehaviorJsonDraft(jsonDraftText) : { ok: /** @type {const} */ (true), config: buildGuidedPayload(draftConfig) };
    if (!built.ok) return built;
    return validateBehaviorDraft(built.config);
  }

  function handleExport() {
    if (busy || !draftConfig) return;
    const built = buildDraftConfig();
    if (!built.ok) {
      setError(built.error);
      showToast(built.error, 'error');
      return;
    }
    const content = `${JSON.stringify(built.config, null, 2)}\n`;
    const filename = safeBehaviorFilename(characterName || getCharacterName?.());
    try {
      const url = URL.createObjectURL(new Blob([content], { type: 'application/json;charset=utf-8' }));
      const link = doc.createElement('a');
      link.href = url;
      link.download = filename;
      doc.body?.appendChild?.(link);
      link.click();
      link.remove?.();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showToast('已导出角色行为配置 JSON', 'success');
    } catch (err) {
      const msg = `导出失败：${err?.message || '请稍后重试'}`;
      setError(msg);
      showToast(msg, 'error');
    }
  }

  async function handleExportPack() {
    if (busy || exportingPack || loadedCharacterId === null || disposed) return;
    const gen = loadGeneration;
    const targetId = loadedCharacterId;
    const fallbackName = safePackFilename(characterName || getCharacterName?.());
    busy = true;
    exportingPack = true;
    errorText = '';
    render();

    const controller = new AbortController();
    loadController = controller;
    try {
      const headers = new Headers();
      const token = getConsoleToken();
      if (token && isUsableConsoleToken(token)) {
        headers.set('Authorization', `Bearer ${token}`);
      }
      const encodedId = encodeURIComponent(String(targetId));
      const ticketResp = await fetchImpl(
        `/api/characters/${encodedId}/export-ticket`,
        { method: 'POST', headers, signal: controller.signal },
      );
      if (disposed || gen !== loadGeneration || controller.signal.aborted) return;

      if (ticketResp.ok) {
        const ticketData = await ticketResp.json().catch(() => null);
        const signedUrl = ticketData?.url || ticketData?.download_url || '';
        if (signedUrl) {
          const filename = safePackFilename(ticketData?.filename || fallbackName);
          const link = doc.createElement('a');
          link.href = signedUrl;
          link.download = filename;
          doc.body?.appendChild?.(link);
          link.click();
          link.remove?.();
          showToast(`已导出角色包：${filename}`, 'success');
          return;
        }
      } else if (ticketResp.status !== 404 && ticketResp.status !== 405 && ticketResp.status !== 501) {
        const data = await ticketResp.json().catch(() => null);
        const msg = getErrorMessage(data, `HTTP ${ticketResp.status}`);
        setError(msg);
        showToast(msg, 'error');
        return;
      }

      const response = await fetchImpl(
        `/api/characters/${encodedId}/export`,
        { method: 'GET', headers, signal: controller.signal },
      );
      if (disposed || gen !== loadGeneration || controller.signal.aborted) return;
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        const msg = getErrorMessage(data, `HTTP ${response.status}`);
        setError(msg);
        showToast(msg, 'error');
        return;
      }
      const blob = await response.blob();
      if (disposed || gen !== loadGeneration || controller.signal.aborted) return;
      const disposition = response.headers?.get?.('Content-Disposition');
      const filename = parseContentDispositionFilename(disposition, fallbackName);
      const url = URL.createObjectURL(blob);
      const link = doc.createElement('a');
      link.href = url;
      link.download = filename;
      doc.body?.appendChild?.(link);
      link.click();
      link.remove?.();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showToast(`已导出角色包：${filename}`, 'success');
    } catch (err) {
      if (disposed || gen !== loadGeneration || controller.signal.aborted || err?.name === 'AbortError') return;
      const msg = connectionMessage(err);
      setError(msg);
      showToast(msg, 'error');
    } finally {
      if (loadController === controller) loadController = null;
      if (!disposed && gen === loadGeneration) {
        exportingPack = false;
        busy = false;
        render();
      }
    }
  }

  /** @param {File | { size?: number, text?: () => Promise<string> } | null | undefined} file */
  async function handleImportFile(file) {
    if (!file || !writable || busy || disposed) return;
    const sizeErr = '导入失败：行为配置文件不能超过 512 KiB。';
    if (typeof file.size === 'number' && file.size > MAX_BEHAVIOR_JSON_BYTES) {
      setError(sizeErr);
      showToast(sizeErr, 'error');
      return;
    }
    const gen = loadGeneration;
    let raw = '';
    try {
      raw = typeof file.text === 'function' ? await file.text() : String(file);
    } catch (err) {
      if (disposed || gen !== loadGeneration) return;
      const msg = `导入失败：无法读取文件（${err?.message || '未知错误'}）。`;
      setError(msg);
      showToast(msg, 'error');
      return;
    }
    if (disposed || gen !== loadGeneration) return;
    if (new TextEncoder().encode(raw).byteLength > MAX_BEHAVIOR_JSON_BYTES) {
      setError(sizeErr);
      showToast(sizeErr, 'error');
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (err) {
      const msg = `导入失败：JSON 格式无效（${err?.message || '请检查文件内容'}）。`;
      setError(msg);
      showToast(msg, 'error');
      return;
    }
    if (!isPlainObject(parsed)) {
      const msg = '导入失败：JSON 根节点必须是对象（{ ... }）。';
      setError(msg);
      showToast(msg, 'error');
      return;
    }
    disarmResetConfirm();
    draftConfig = normalizeDraftConfig(parsed);
    jsonDraftText = JSON.stringify(draftConfig, null, 2);
    dirty = true;
    errorText = '';
    render();
    showToast('已导入行为配置草稿，请核对后点击「保存至角色包」', 'info');
  }

  async function handleSave() {
    if (busy || !writable || !loadedCharacterId || !draftConfig) return;
    const built = buildDraftConfig();
    if (!built.ok) {
      setError(built.error);
      return;
    }
    const payload = built.config;

    disarmResetConfirm();
    const gen = loadGeneration;
    const targetId = loadedCharacterId;
    busy = true;
    errorText = '';
    render();

    try {
      const res = await requestJson(`/api/characters/${encodeURIComponent(String(targetId))}/behavior`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (disposed || gen !== loadGeneration) return;
      characterName = res?.character_name || characterName;
      source = res?.source || 'pack';
      writable = res?.writable !== false;
      validationWarning = res?.validation_warning || null;
      draftConfig = normalizeDraftConfig(res?.config || payload);
      if (jsonMode) jsonDraftText = JSON.stringify(draftConfig, null, 2);
      dirty = false;
      busy = false;
      errorText = '';
      render();
      showToast('已保存角色行为配置到角色包', 'success');
    } catch (err) {
      if (disposed || gen !== loadGeneration || err?.name === 'AbortError') return;
      busy = false;
      errorText = extractErrorDetail(err);
      render();
    }
  }

  async function handleReset() {
    if (busy || !writable || !loadedCharacterId) return;
    if (!resetConfirmArmed) {
      resetConfirmArmed = true;
      resetConfirmTimer = setTimeout(() => {
        resetConfirmTimer = null;
        if (!resetConfirmArmed || disposed) return;
        resetConfirmArmed = false;
        render();
      }, RESET_CONFIRM_MS);
      render();
      return;
    }

    disarmResetConfirm();
    const gen = loadGeneration;
    const targetId = loadedCharacterId;
    busy = true;
    errorText = '';
    render();

    try {
      const res = await requestJson(`/api/characters/${encodeURIComponent(String(targetId))}/behavior`, {
        method: 'DELETE',
      });
      if (disposed || gen !== loadGeneration) return;
      characterName = res?.character_name || characterName;
      source = res?.source || 'default';
      writable = res?.writable !== false;
      validationWarning = res?.validation_warning || null;
      draftConfig = normalizeDraftConfig(res?.config);
      if (jsonMode) jsonDraftText = JSON.stringify(draftConfig, null, 2);
      dirty = false;
      busy = false;
      errorText = '';
      render();
      showToast(res?.removed === false ? '当前已是默认行为配置' : '已恢复默认行为配置', 'success');
    } catch (err) {
      if (disposed || gen !== loadGeneration || err?.name === 'AbortError') return;
      busy = false;
      errorText = extractErrorDetail(err);
      render();
    }
  }

  function render() {
    if (!bodyEl || !doc || !draftConfig) return;
    bodyEl.innerHTML = '';

    const helpers = createBehaviorFormHelpers({
      doc,
      isDisabled: () => !writable || busy,
      onDirty: () => { dirty = true; setError(''); },
      onRerender: render,
    });

    const container = doc.createElement('div');
    container.className = 'memory-list';

    const head = doc.createElement('div');
    head.className = 'rel-head';
    const titleWrap = doc.createElement('div');
    titleWrap.className = 'rel-stage';
    const nameEl = doc.createElement('strong');
    nameEl.textContent = characterName || getCharacterName?.() || '当前角色';
    const meta = BEHAVIOR_SOURCE_META[source] || BEHAVIOR_SOURCE_META.default;
    const badge = doc.createElement('span');
    badge.className = `badge-status-pill ${meta.pillClass}`;
    badge.setAttribute('data-behavior-source', source);
    badge.textContent = meta.label;
    titleWrap.append(nameEl, badge);

    const modeBtn = doc.createElement('button');
    modeBtn.type = 'button';
    modeBtn.className = `memory-layer-pill${jsonMode ? ' is-active' : ''}`;
    modeBtn.setAttribute('data-behavior-action', 'toggle-mode');
    modeBtn.setAttribute('aria-pressed', String(jsonMode));
    modeBtn.textContent = jsonMode ? '返回引导编辑' : '高级 JSON 模式';
    modeBtn.disabled = busy;
    modeBtn.addEventListener('click', toggleMode);
    head.append(titleWrap, modeBtn);
    container.appendChild(head);

    if (validationWarning) {
      const warn = doc.createElement('div');
      warn.className = 'settings-note';
      warn.setAttribute('data-behavior-warning', 'true');
      const strong = doc.createElement('strong');
      strong.textContent = '现有 behavior.json 校验异常，已回退默认行为';
      const p = doc.createElement('p');
      p.textContent = validationWarning;
      warn.append(strong, p);
      container.appendChild(warn);
    }

    if (!writable) {
      const note = doc.createElement('div');
      note.className = 'settings-note';
      note.setAttribute('data-behavior-readonly', 'true');
      const strong = doc.createElement('strong');
      strong.textContent = '只读模式（自定义音色）';
      const p = doc.createElement('p');
      p.textContent = '该音色未关联本地角色包目录，仅可查看默认行为，无法保存或重置。';
      note.append(strong, p);
      container.appendChild(note);
    }

    const errNode = doc.createElement('p');
    errNode.className = `settings-error${errorText ? '' : ' hidden'}`;
    errNode.setAttribute('role', 'status');
    errNode.setAttribute('data-behavior-error', 'true');
    errNode.textContent = errorText;
    errorEl = errNode;
    container.appendChild(errNode);

    if (jsonMode) {
      const jsonCard = doc.createElement('div');
      jsonCard.className = 'rel-card';
      const ta = helpers.makeTextarea(jsonDraftText, {
        rows: 14,
        class: 'font-mono',
        spellcheck: 'false',
        'data-behavior-field': 'raw_json',
      }, (val) => { jsonDraftText = val; });
      ta.className = 'font-mono';
      jsonCard.appendChild(helpers.makeField(
        '完整 behavior.json（支持编辑 negative_keywords、relationship_stages、milestones 等全部字段）',
        ta,
      ));
      container.appendChild(jsonCard);
    } else {
      container.appendChild(renderBasicSection(draftConfig, helpers));
      container.appendChild(renderPositiveSection(draftConfig, helpers));
      container.appendChild(renderEasterEggsSection(draftConfig, helpers));
      container.appendChild(renderStoryEventsSection(draftConfig, helpers));
    }

    const actions = doc.createElement('div');
    actions.className = 'status-card-act';
    const saveBtn = doc.createElement('button');
    saveBtn.type = 'button';
    saveBtn.className = 'btn primary';
    saveBtn.setAttribute('data-behavior-action', 'save');
    saveBtn.textContent = busy ? '处理中…' : '保存至角色包';
    saveBtn.disabled = !writable || busy;
    saveBtn.addEventListener('click', () => { void handleSave(); });

    const resetBtn = doc.createElement('button');
    resetBtn.type = 'button';
    resetBtn.className = `btn ghost danger${resetConfirmArmed ? ' si-del-confirm' : ''}`;
    resetBtn.setAttribute('data-behavior-action', 'reset');
    resetBtn.textContent = resetConfirmArmed ? '确认恢复默认' : '恢复默认';
    resetBtn.disabled = !writable || busy;
    resetBtn.addEventListener('click', () => { void handleReset(); });

    const exportBtn = doc.createElement('button');
    exportBtn.type = 'button';
    exportBtn.className = 'btn ghost';
    exportBtn.setAttribute('data-behavior-action', 'export');
    exportBtn.textContent = '导出 JSON';
    exportBtn.disabled = busy;
    exportBtn.addEventListener('click', handleExport);

    const exportPackBtn = doc.createElement('button');
    exportPackBtn.type = 'button';
    exportPackBtn.className = 'btn ghost';
    exportPackBtn.setAttribute('data-behavior-action', 'export-pack');
    exportPackBtn.textContent = exportingPack ? '导出中…' : '导出角色包';
    exportPackBtn.disabled = busy || loadedCharacterId === null;
    exportPackBtn.addEventListener('click', () => { void handleExportPack(); });

    const importInput = doc.createElement('input');
    importInput.type = 'file';
    importInput.accept = '.json,application/json';
    importInput.hidden = true;
    importInput.setAttribute('data-behavior-field', 'import_file');
    importInput.addEventListener('change', () => {
      const file = importInput.files?.[0];
      importInput.value = '';
      if (file) void handleImportFile(file);
    });

    const importBtn = doc.createElement('button');
    importBtn.type = 'button';
    importBtn.className = 'btn ghost';
    importBtn.setAttribute('data-behavior-action', 'import');
    importBtn.textContent = '导入 JSON';
    importBtn.disabled = !writable || busy;
    importBtn.addEventListener('click', () => {
      if (!writable || busy) return;
      importInput.value = '';
      importInput.click();
    });

    actions.append(saveBtn, resetBtn, exportBtn, exportPackBtn, importBtn, importInput);
    container.appendChild(actions);
    bodyEl.appendChild(container);
  }

  async function load() {
    if (disposed || !detailsEl || !bodyEl || !isOpen()) return;
    resetInFlight({ rerender: false });
    const gen = loadGeneration;
    const charId = normalizeCharacterId(getCharacterId?.());
    loadedCharacterId = charId;
    draftConfig = null;
    jsonMode = false;
    jsonDraftText = '';
    dirty = false;
    busy = false;
    errorText = '';
    validationWarning = null;

    if (charId === null) {
      renderNotice(UNBOUND_CHARACTER_HINT);
      return;
    }

    renderNotice('正在读取角色行为配置…');
    const controller = new AbortController();
    loadController = controller;

    try {
      const data = await requestJson(
        `/api/characters/${encodeURIComponent(String(charId))}/behavior`,
        { signal: controller.signal },
      );
      if (disposed || gen !== loadGeneration || !isOpen()) return;
      characterName = data?.character_name || getCharacterName?.() || '当前角色';
      source = typeof data?.source === 'string' ? data.source : 'default';
      writable = Boolean(data?.writable);
      validationWarning = typeof data?.validation_warning === 'string' && data.validation_warning.trim()
        ? data.validation_warning.trim()
        : null;
      draftConfig = normalizeDraftConfig(data?.config);
      jsonDraftText = JSON.stringify(draftConfig, null, 2);
      render();
    } catch (err) {
      if (disposed || gen !== loadGeneration || err?.name === 'AbortError' || !isOpen()) return;
      if (err?.status === 404) {
        renderNotice(UNSUPPORTED_BEHAVIOR_API_HINT);
        return;
      }
      renderNotice(extractErrorDetail(err), { isError: true, allowRetry: true });
    } finally {
      if (loadController === controller) loadController = null;
    }
  }

  function onToggle() {
    if (disposed) return;
    if (isOpen()) {
      void load();
    } else {
      cancelLoad();
    }
  }

  /**
   * Called when switching settings tabs. Never fetches when <details> is closed,
   * and preserves unsaved edits when returning to the same character.
   * @param {string} tabName
   */
  function onTabChange(tabName) {
    if (disposed) return;
    if (tabName === 'memory') {
      if (!isOpen()) return;
      const currentId = normalizeCharacterId(getCharacterId?.());
      if (dirty && !busy && draftConfig && currentId === loadedCharacterId) return;
      void load();
    } else {
      cancelLoad();
    }
  }

  /**
   * Called when the active character or session changes; only reloads when <details> is open.
   */
  function refreshIfOpen() {
    if (disposed || !isOpen()) return;
    const currentId = normalizeCharacterId(getCharacterId?.());
    if (currentId !== loadedCharacterId || (!draftConfig && !dirty)) {
      void load();
    }
  }

  function refresh() {
    if (disposed || !isOpen()) return Promise.resolve();
    const currentId = normalizeCharacterId(getCharacterId?.());
    if (dirty && !busy && draftConfig && currentId === loadedCharacterId) return Promise.resolve();
    return load();
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    resetInFlight({ rerender: false });
    detailsEl?.removeEventListener?.('toggle', onToggle);
  }

  detailsEl?.addEventListener?.('toggle', onToggle);

  return {
    load,
    refresh,
    refreshIfOpen,
    onTabChange,
    cancelLoad,
    dispose,
  };
}
