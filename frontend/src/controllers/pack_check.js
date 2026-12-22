// @ts-check
// Pre-export character package check controller, checklist renderer, and ZIP download helper.
import { getConsoleToken, isUsableConsoleToken } from '../auth.js';
import { connectionMessage, getErrorMessage } from '../request.js';
import { extractErrorDetail } from './behavior_schema.js';
import { parseContentDispositionFilename, safePackFilename } from './behavior_pack_export.js';

/**
 * @typedef {{ severity: 'error' | 'warning', code: string, message: string, path: string | null }} PackCheckIssue
 * @typedef {{
 *   ok: boolean,
 *   errors: number,
 *   warnings: number,
 *   errorIssues: PackCheckIssue[],
 *   warningIssues: PackCheckIssue[],
 *   issues: PackCheckIssue[],
 *   weightsBytes: number,
 * }} PackCheckReport
 */

export const UNSAVED_EXPORT_ISSUE = Object.freeze(/** @type {PackCheckIssue} */ ({
  severity: 'warning',
  code: 'unsaved_behavior_changes',
  message: '有未保存的修改，没有包含在导出里',
  path: 'behavior.json',
}));

/**
 * Normalizes a `/check` API response (or structured 422 issues list) into a renderable report.
 * @param {any} raw
 * @param {{ unsavedExcluded?: boolean }} [options]
 * @returns {PackCheckReport}
 */
export function normalizePackCheckReport(raw, { unsavedExcluded = false } = {}) {
  const rawList = Array.isArray(raw?.issues) ? raw.issues : (Array.isArray(raw) ? raw : []);
  /** @type {PackCheckIssue[]} */
  const errorIssues = [];
  /** @type {PackCheckIssue[]} */
  const warningIssues = [];

  for (const item of rawList) {
    if (!item || typeof item !== 'object') continue;
    const message = typeof item.message === 'string' ? item.message.trim() : '';
    if (!message) continue;
    const severity = item.severity === 'error' ? 'error' : 'warning';
    const path = typeof item.path === 'string' && item.path.trim() ? item.path.trim() : null;
    const code = typeof item.code === 'string' && item.code.trim() ? item.code.trim() : severity;
    /** @type {PackCheckIssue} */
    const normalized = { severity, code, message, path };
    if (severity === 'error') errorIssues.push(normalized);
    else warningIssues.push(normalized);
  }

  if (unsavedExcluded) {
    warningIssues.unshift({ ...UNSAVED_EXPORT_ISSUE });
  }

  const issues = [...errorIssues, ...warningIssues];
  return {
    ok: errorIssues.length === 0,
    errors: errorIssues.length,
    warnings: warningIssues.length,
    errorIssues,
    warningIssues,
    issues,
    weightsBytes: Number(raw?.weights_bytes) || 0,
  };
}

/**
 * Fetches `/api/characters/{characterId}/check` and returns a normalized report.
 * @param {number} characterId
 * @param {{
 *   requestJson: (url: string, init?: RequestInit) => Promise<any>,
 *   signal?: AbortSignal,
 *   unsavedExcluded?: boolean,
 *   includeWeights?: boolean,
 * }} options
 * @returns {Promise<PackCheckReport>}
 */
export async function fetchPackCheck(characterId, { requestJson, signal, unsavedExcluded = false, includeWeights = true }) {
  const qs = includeWeights ? '' : '?include_weights=false';
  const data = await requestJson(
    `/api/characters/${encodeURIComponent(String(characterId))}/check${qs}`,
    { signal },
  );
  return normalizePackCheckReport(data, { unsavedExcluded });
}

/**
 * Downloads `/api/characters/{characterId}/export` as a `.zip` file via Blob URL.
 * @param {number} characterId
 * @param {{
 *   doc: Document | any,
 *   fetchImpl: typeof fetch,
 *   fallbackName: string,
 *   signal?: AbortSignal,
 *   includeWeights?: boolean,
 * }} options
 * @returns {Promise<{ ok: true, filename: string } | { ok: false, message: string, issues?: PackCheckIssue[] }>}
 */
export async function downloadCharacterPack(characterId, { doc, fetchImpl, fallbackName, signal, includeWeights = true }) {
  try {
    const headers = new Headers();
    const token = getConsoleToken();
    if (token && isUsableConsoleToken(token)) {
      headers.set('Authorization', `Bearer ${token}`);
    }
    const qs = includeWeights ? '' : '?include_weights=false';
    const response = await fetchImpl(
      `/api/characters/${encodeURIComponent(String(characterId))}/export${qs}`,
      { method: 'GET', headers, signal },
    );
    if (!response.ok) {
      const data = await response.json().catch(() => null);
      const message = getErrorMessage(data, `HTTP ${response.status}`);
      const detailIssues = Array.isArray(data?.detail?.issues) ? data.detail.issues : undefined;
      return detailIssues ? { ok: false, message, issues: detailIssues } : { ok: false, message };
    }
    const blob = await response.blob();
    if (signal?.aborted) return { ok: false, message: '' };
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
    return { ok: true, filename };
  } catch (err) {
    if (err?.name === 'AbortError' || signal?.aborted) throw err;
    return { ok: false, message: connectionMessage(err) };
  }
}

/**
 * Builds a status pill (red dot with `tag-unconfigured`, green with `tag-configured`, amber by default)
 * from existing classes only: the built CSS bundle has almost no room left under the size budget in
 * tests/test_css_consolidation.mjs, so the checklist adds no CSS of its own.
 * @param {Document | any} doc
 * @param {string} tag
 * @param {string} text
 * @param {string} className
 */
function statusPill(doc, tag, text, className) {
  const pill = doc.createElement(tag);
  pill.className = `${className} provider-status-tag`;
  const dot = doc.createElement('span');
  dot.className = 'status-indicator-dot';
  dot.setAttribute('aria-hidden', 'true');
  const label = doc.createElement('span');
  label.textContent = text;
  pill.append(dot, label);
  return pill;
}

/**
 * Renders one grouped section (errors or warnings) inside the checklist panel.
 * @param {Document | any} doc
 * @param {{ title: string, kind: 'error' | 'warning', items: PackCheckIssue[] }} section
 */
function renderIssueSection(doc, { title, kind, items }) {
  const wrap = doc.createElement('div');
  wrap.className = `pack-check-section pack-check-section-${kind}`;
  wrap.setAttribute('data-pack-check-group', kind);

  const variant = kind === 'error' ? ' tag-unconfigured' : '';
  wrap.appendChild(statusPill(doc, 'strong', title, `pack-check-heading pack-check-heading-${kind}${variant}`));

  const list = doc.createElement('ul');
  list.className = 'pack-check-list memory-panel-note';
  list.style.paddingLeft = '18px';
  for (const item of items) {
    const li = doc.createElement('li');
    li.className = 'pack-check-item';
    li.setAttribute('data-pack-check-code', item.code);

    const msg = doc.createElement('span');
    msg.className = 'pack-check-msg';
    msg.textContent = item.message;
    li.appendChild(msg);

    if (item.path) {
      const pathEl = doc.createElement('code');
      pathEl.className = 'pack-check-path status-card-meta-tag font-mono';
      pathEl.style.marginLeft = '6px';
      pathEl.textContent = item.path;
      li.appendChild(pathEl);
    }
    list.appendChild(li);
  }
  wrap.appendChild(list);
  return wrap;
}

/**
 * Renders the character package check result checklist inside the behavior editor.
 * @param {Document | any} doc
 * @param {PackCheckReport} report
 */
export function renderPackCheckPanel(doc, report) {
  const panel = doc.createElement('div');
  panel.className = 'rel-card pack-check-panel';
  panel.setAttribute('role', 'region');
  panel.setAttribute('aria-label', '角色包检查结果');
  panel.setAttribute('data-pack-check-result', 'true');

  if (report.errorIssues.length === 0 && report.warningIssues.length === 0) {
    // The wrapper keeps the pill its own width inside the flex-column card.
    const okRow = doc.createElement('div');
    okRow.appendChild(statusPill(doc, 'p', '没有发现问题', 'pack-check-ok tag-configured'));
    panel.appendChild(okRow);
  }

  if (report.errorIssues.length > 0) {
    panel.appendChild(renderIssueSection(doc, {
      title: `必须先改（${report.errorIssues.length}）`,
      kind: 'error',
      items: report.errorIssues,
    }));
  }
  if (report.warningIssues.length > 0) {
    panel.appendChild(renderIssueSection(doc, {
      title: `提示（${report.warningIssues.length}）`,
      kind: 'warning',
      items: report.warningIssues,
    }));
  }
  // Hundreds of megabytes and the character's voice go out with the pack: say so before it is sent on.
  if (report.weightsBytes > 0 && !report.issues.some((item) => item.code === 'weight_bundled')) {
    const note = doc.createElement('p');
    note.className = 'memory-panel-note';
    const size = Math.max(1, Math.round(report.weightsBytes / 1024 ** 2));
    note.textContent = `导出会带上语音权重（约 ${size} MB），对方导入后就能出声。不想分享声音，请勾选「轻量包」。`;
    panel.appendChild(note);
  }
  return panel;
}

/**
 * Stateful pack-check & check-before-export coordinator wired into behavior_settings.js.
 * @param {{
 *   doc: Document | any,
 *   requestJson: (url: string, init?: RequestInit) => Promise<any>,
 *   fetchImpl: typeof fetch,
 *   showToast: (message: string, kind?: string) => void,
 *   getContext: () => {
 *     characterId: number | null,
 *     characterName: string,
 *     busy: boolean,
 *     disposed: boolean,
 *     generation: number,
 *   },
 *   setBusy: (value: boolean) => void,
 *   setController: (ctrl: AbortController | null) => void,
 *   clearController: (ctrl: AbortController) => void,
 *   setErrorText: (msg: string) => void,
 *   render: () => void,
 * }} deps
 */
export function createPackCheckController(deps) {
  let checking = false;
  let exporting = false;
  let lightPack = false;
  /** @type {PackCheckReport | null} */
  let result = null;

  const isStale = (gen, controller) => {
    const ctx = deps.getContext();
    return ctx.disposed || gen !== ctx.generation || controller.signal.aborted;
  };

  async function runCheck() {
    const ctx = deps.getContext();
    if (ctx.busy || checking || exporting || ctx.characterId === null || ctx.disposed) return;
    const gen = ctx.generation;
    const targetId = ctx.characterId;
    deps.setBusy(true);
    checking = true;
    deps.setErrorText('');
    deps.render();

    const controller = new AbortController();
    deps.setController(controller);
    try {
      const report = await fetchPackCheck(targetId, {
        requestJson: deps.requestJson,
        signal: controller.signal,
        includeWeights: !lightPack,
      });
      if (isStale(gen, controller)) return;
      result = report;
    } catch (err) {
      if (isStale(gen, controller) || err?.name === 'AbortError') return;
      result = null;
      const msg = extractErrorDetail(err);
      deps.setErrorText(msg);
      deps.showToast(msg, 'error');
    } finally {
      deps.clearController(controller);
      const after = deps.getContext();
      if (!after.disposed && gen === after.generation) {
        checking = false;
        deps.setBusy(false);
        deps.render();
      }
    }
  }

  async function runExport({ unsavedExcluded = false } = {}) {
    const ctx = deps.getContext();
    if (ctx.busy || checking || exporting || ctx.characterId === null || ctx.disposed) return;
    const gen = ctx.generation;
    const targetId = ctx.characterId;
    const fallbackName = safePackFilename(ctx.characterName);
    deps.setBusy(true);
    checking = true;
    deps.setErrorText('');
    deps.render();

    const controller = new AbortController();
    deps.setController(controller);
    try {
      const report = await fetchPackCheck(targetId, {
        requestJson: deps.requestJson,
        signal: controller.signal,
        unsavedExcluded,
        includeWeights: !lightPack,
      });
      if (isStale(gen, controller)) return;
      result = report;
      checking = false;
      if (!report.ok) {
        deps.showToast('检查发现必须先改的问题，已取消导出', 'error');
        return;
      }
      exporting = true;
      deps.render();
      const dl = await downloadCharacterPack(targetId, {
        doc: deps.doc,
        fetchImpl: deps.fetchImpl,
        fallbackName,
        signal: controller.signal,
        includeWeights: !lightPack,
      });
      if (isStale(gen, controller)) return;
      if (!dl.ok) {
        if (dl.issues) result = normalizePackCheckReport(dl.issues, { unsavedExcluded });
        deps.setErrorText(dl.message);
        deps.showToast(dl.message, 'error');
        return;
      }
      deps.showToast(`已导出角色包：${dl.filename}`, 'success');
    } catch (err) {
      if (isStale(gen, controller) || err?.name === 'AbortError') return;
      result = null;
      const msg = extractErrorDetail(err);
      deps.setErrorText(msg);
      deps.showToast(msg, 'error');
    } finally {
      deps.clearController(controller);
      const after = deps.getContext();
      if (!after.disposed && gen === after.generation) {
        checking = false;
        exporting = false;
        deps.setBusy(false);
        deps.render();
      }
    }
  }

  return {
    isChecking: () => checking,
    isExporting: () => exporting,
    isActive: () => checking || exporting,
    isLightPack: () => lightPack,
    setLightPack: (value) => {
      lightPack = Boolean(value);
      result = null;
      deps.render();
    },
    getResult: () => result,
    clearResult: () => { result = null; },
    resetForLoad: () => { result = null; lightPack = false; },
    resetFlags: () => { checking = false; exporting = false; },
    runCheck,
    runExport,
  };
}
