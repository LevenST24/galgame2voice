// @ts-check
// Export panel in 「角色与会话」, next to the import buttons: check the selected character, then download its pack.
import { requestJson as defaultRequestJson } from '../api.js';
import { showToast as defaultShowToast } from '../ui.js';
import { isBuiltinCharacter } from '../adv/shiori_chat.js';
import { createPackCheckController, renderPackCheckPanel } from './pack_check.js';
import { renderLightPackOption } from './behavior_pack_export.js';

export const EXPORT_SAVED_NOTE = '把这个角色打包成 .zip，发给别人就能导入。不含聊天记录、记忆和密钥。导出的是已保存的内容，刚改过人设、权重或行为配置的话先保存。';

/**
 * @param {{
 *   toggleBtn: any,
 *   panel: any,
 *   getProfile: () => any,
 *   requestJson?: typeof defaultRequestJson,
 *   fetchImpl?: typeof fetch,
 *   showToast?: typeof defaultShowToast,
 * }} options
 */
export function createVoiceExport({
  toggleBtn, panel, getProfile, requestJson = defaultRequestJson,
  fetchImpl = (...args) => globalThis.fetch(...args), showToast = defaultShowToast,
}) {
  const doc = panel.ownerDocument || globalThis.document;
  let open = false;
  let busy = false;
  let disposed = false;
  let generation = 0;
  let errorText = '';
  /** @type {any} */
  let profile = null;
  let shownKey = '';
  /** @type {AbortController | null} */
  let running = null;

  const pack = createPackCheckController({
    doc, requestJson, fetchImpl, showToast,
    getContext: () => ({
      characterId: profile?.id ?? null, characterName: profile?.name || '', busy, disposed, generation,
    }),
    setBusy: (value) => { busy = value; },
    setController: (controller) => { running = controller; },
    clearController: (controller) => { if (running === controller) running = null; },
    setErrorText: (message) => { errorText = message; },
    render,
  });

  /** Drops a check or download that belongs to another character or a closed panel. */
  function cancel() {
    generation += 1;
    running?.abort();
    running = null;
    busy = false;
    errorText = '';
    pack.resetFlags();
    pack.clearResult();
  }

  /** @param {string} action @param {string} label @param {string} className @param {() => void} onClick */
  function button(action, label, className, onClick) {
    const el = doc.createElement('button');
    el.type = 'button';
    el.className = className;
    el.textContent = label;
    el.disabled = busy;
    el.setAttribute('data-export-action', action);
    el.addEventListener('click', onClick);
    return el;
  }

  function render() {
    if (disposed) return;
    toggleBtn.hidden = !profile;
    toggleBtn.setAttribute('aria-expanded', String(open));
    panel.classList.toggle('hidden', !open);
    if (!open) { panel.replaceChildren(); return; }
    const focused = panel.contains?.(doc.activeElement) ? doc.activeElement.getAttribute('data-export-action') : null;
    const note = doc.createElement('p');
    note.className = 'field-tip';
    note.textContent = EXPORT_SAVED_NOTE;
    const actions = doc.createElement('div');
    actions.className = 'status-card-act';
    actions.append(
      button('download', pack.isExporting() ? '导出中…' : '导出 .zip', 'btn primary', () => { void pack.runExport(); }),
      button('check', pack.isChecking() ? '检查中…' : '只检查', 'btn ghost', () => { void pack.runCheck(); }),
    );
    const parts = [note, renderLightPackOption(doc, {
      checked: pack.isLightPack(), disabled: busy, onChange: (next) => pack.setLightPack(next),
    }), actions];
    if (errorText) {
      const error = doc.createElement('p');
      error.className = 'settings-error';
      error.setAttribute('role', 'alert');
      error.textContent = errorText;
      parts.push(error);
    }
    const report = pack.getResult();
    if (report) parts.push(renderPackCheckPanel(doc, report));
    panel.replaceChildren(...parts);
    if (focused) panel.querySelector?.(`[data-export-action="${focused}"]`)?.focus?.();
  }

  /** Follows the character picked in the list; built-in and unselected characters have nothing to export. */
  function sync() {
    if (disposed) return;
    const picked = getProfile();
    const next = picked && !isBuiltinCharacter(picked) ? picked : null;
    // New weights change what a full pack contains, so an earlier check no longer applies.
    const key = next ? [next.id, next.gpt_weights_path, next.sovits_weights_path].join('|') : '';
    if (key !== shownKey) cancel();
    if (next?.id !== profile?.id) pack.resetForLoad();
    if (!next) open = false;
    shownKey = key;
    profile = next;
    render();
  }

  function toggle() {
    if (!profile) return;
    open = !open;
    if (!open) cancel();
    render();
  }

  toggleBtn.addEventListener('click', toggle);
  sync();

  return {
    sync,
    dispose() {
      cancel();
      disposed = true;
      toggleBtn.removeEventListener('click', toggle);
      panel.replaceChildren();
      panel.classList.add('hidden');
    },
  };
}
