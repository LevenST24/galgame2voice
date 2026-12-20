// @ts-check
// Character pack export helpers for the behavior editor: download filenames and the
// unsaved-changes prompt shown before 「导出角色包」.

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
 * Asks what to do when 「导出角色包」 is pressed with unsaved behavior edits: the server
 * packs the saved behavior.json, so exporting straight away would leave the edits out.
 * @param {Document | any} doc
 * @param {{ writable: boolean, onSaveAndExport: () => void, onExportSaved: () => void, onCancel: () => void }} handlers
 */
export function renderExportPackPrompt(doc, { writable, onSaveAndExport, onExportSaved, onCancel }) {
  const prompt = doc.createElement('div');
  prompt.className = 'settings-note';
  prompt.setAttribute('role', 'group');
  prompt.setAttribute('data-behavior-prompt', 'export-pack');
  const title = doc.createElement('strong');
  title.textContent = '行为配置还有未保存的修改';
  const note = doc.createElement('p');
  note.textContent = writable
    ? '角色包只会带上已保存的版本。'
    : '这个角色包不能写入，导出的是已保存的版本。';
  prompt.setAttribute('aria-label', `${title.textContent}，${note.textContent}`);
  const row = doc.createElement('div');
  row.className = 'status-card-act';
  prompt.append(title, note, row);
  /**
   * @param {string} action
   * @param {string} label
   * @param {string} className
   * @param {() => void} onClick
   */
  const choice = (action, label, className, onClick) => {
    const button = doc.createElement('button');
    button.type = 'button';
    button.className = className;
    button.setAttribute('data-behavior-action', action);
    button.textContent = label;
    button.addEventListener('click', onClick);
    return button;
  };
  if (writable) {
    row.appendChild(choice('export-pack-save', '保存并导出', 'btn primary', onSaveAndExport));
  }
  row.appendChild(choice('export-pack-saved', '导出上次保存版本', 'btn ghost', onExportSaved));
  row.appendChild(choice('export-pack-cancel', '取消', 'btn ghost', onCancel));
  return prompt;
}

export const LIGHT_PACK_OPTION_LABEL = '轻量包（不含语音权重，体积小；对方需要自己配置 GPT/SoVITS 权重）';

/**
 * Renders the light character pack export checkbox using existing CSS classes only.
 * @param {Document | any} doc
 * @param {{ checked: boolean, disabled: boolean, onChange: (next: boolean) => void }} options
 */
export function renderLightPackOption(doc, { checked, disabled, onChange }) {
  const wrap = doc.createElement('div');
  wrap.className = 'settings-note';
  wrap.setAttribute('data-behavior-export-options', 'true');
  const label = doc.createElement('label');
  label.className = 'check-line';
  label.style.margin = '0';
  const input = doc.createElement('input');
  input.type = 'checkbox';
  input.checked = Boolean(checked);
  input.disabled = Boolean(disabled);
  input.setAttribute('data-behavior-field', 'export_light_pack');
  input.addEventListener('change', () => onChange(Boolean(input.checked)));
  const span = doc.createElement('span');
  span.textContent = LIGHT_PACK_OPTION_LABEL;
  label.append(input, span);
  wrap.appendChild(label);
  return wrap;
}
