// @ts-check
/**
 * DOM card builders for the Layered Portrait Tuner modal.
 * Reuses existing CSS classes + inline layout styles (zero new CSS rules).
 */

import {
  LAYER_OFFSET_MAX,
  LAYER_OFFSET_MIN,
  listFaceOptions,
  listLookOptions,
  normalizeOffsetsMap,
} from './portrait_tuner_state.js';

/**
 * @param {any} doc
 * @param {string} tag
 * @param {{ className?: string, text?: string, attrs?: Record<string, string>, style?: Record<string, string> }} [opts]
 */
export function makeEl(doc, tag, opts = {}) {
  const el = doc.createElement(tag);
  if (opts.className) el.className = opts.className;
  if (opts.text !== undefined) el.textContent = opts.text;
  if (opts.attrs) {
    for (const [k, v] of Object.entries(opts.attrs)) el.setAttribute(k, v);
  }
  if (opts.style) Object.assign(el.style, opts.style);
  return el;
}

/**
 * Formats a concise offset badge string for a layer list row.
 * @param {{ dx: number, dy: number }} offset
 */
export function formatOffsetBadge(offset) {
  if (!offset || (offset.dx === 0 && offset.dy === 0)) return '默认';
  const sx = offset.dx >= 0 ? `+${offset.dx}` : String(offset.dx);
  const sy = offset.dy >= 0 ? `+${offset.dy}` : String(offset.dy);
  return `dx ${sx}, dy ${sy}`;
}

/**
 * Builds the unsaved-changes confirmation banner when closing with dirty offsets.
 * @param {any} doc
 * @param {{ onCancel: () => void, onDiscard: () => void }} callbacks
 */
export function buildUnsavedPrompt(doc, { onCancel, onDiscard }) {
  const prompt = makeEl(doc, 'div', {
    className: 'settings-note',
    attrs: { 'data-tuner-unsaved-prompt': '', role: 'alert' },
    style: {
      display: 'flex',
      flexWrap: 'wrap',
      alignItems: 'center',
      justifyContent: 'space-between',
      gap: '10px',
      marginBottom: '12px',
    },
  });
  const msg = makeEl(doc, 'span', { text: '有未保存的图层偏移修改，直接关闭将丢失本次调整。' });
  const actions = makeEl(doc, 'div', { style: { display: 'flex', gap: '8px' } });
  const keepBtn = makeEl(doc, 'button', {
    className: 'btn ghost',
    text: '继续编辑',
    attrs: { type: 'button', 'data-tuner-action': 'cancel-close' },
  });
  keepBtn.addEventListener('click', onCancel);
  const discardBtn = makeEl(doc, 'button', {
    className: 'btn primary',
    text: '放弃并关闭',
    attrs: { type: 'button', 'data-tuner-action': 'confirm-close' },
  });
  discardBtn.addEventListener('click', onDiscard);
  actions.append(keepBtn, discardBtn);
  prompt.append(msg, actions);
  return prompt;
}

/**
 * Builds the preview state controls card (look, face, eye, mouth, blush).
 * @param {any} doc
 * @param {{ baseModel: any, preview: any, onSelectionChange: (patch: Record<string, any>) => void }} ctx
 */
export function buildControlsCard(doc, { baseModel, preview, onSelectionChange }) {
  const card = makeEl(doc, 'div', {
    className: 'rel-card',
    style: { display: 'grid', gap: '10px', padding: '12px' },
  });

  const topRow = makeEl(doc, 'div', {
    style: { display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px' },
  });

  const lookField = makeEl(doc, 'div', { className: 'field', style: { marginBottom: '0' } });
  lookField.appendChild(makeEl(doc, 'label', { text: '姿势与服装' }));
  const lookSelect = makeEl(doc, 'select', { attrs: { 'data-tuner-control': 'look' } });
  for (const opt of listLookOptions(baseModel)) {
    const o = makeEl(doc, 'option', { text: opt.label, attrs: { value: opt.key } });
    o.value = opt.key;
    if (opt.key === preview.selection.lookKey) o.selected = true;
    lookSelect.appendChild(o);
  }
  lookSelect.value = preview.selection.lookKey;
  lookSelect.addEventListener('change', () => onSelectionChange({ lookKey: lookSelect.value }));
  lookField.appendChild(lookSelect);

  const faceField = makeEl(doc, 'div', { className: 'field', style: { marginBottom: '0' } });
  faceField.appendChild(makeEl(doc, 'label', { text: '表情' }));
  const faceSelect = makeEl(doc, 'select', { attrs: { 'data-tuner-control': 'face' } });
  for (const opt of listFaceOptions(baseModel, preview.selection.lookKey)) {
    const o = makeEl(doc, 'option', { text: opt.label, attrs: { value: opt.id } });
    o.value = opt.id;
    if (opt.id === preview.selection.faceId) o.selected = true;
    faceSelect.appendChild(o);
  }
  faceSelect.value = preview.selection.faceId;
  faceSelect.addEventListener('change', () => onSelectionChange({ faceId: faceSelect.value }));
  faceField.appendChild(faceSelect);
  topRow.append(lookField, faceField);

  const animRow = makeEl(doc, 'div', {
    style: { display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px' },
  });

  const eyeField = makeEl(doc, 'div', { className: 'field', style: { marginBottom: '0' } });
  eyeField.appendChild(makeEl(doc, 'label', { text: '眼睛' }));
  const eyeSelect = makeEl(doc, 'select', { attrs: { 'data-tuner-control': 'eye' } });
  /** @type {Array<{ value: 'open'|'half'|'closed', label: string, disabled: boolean }>} */
  const eyeOpts = [
    { value: 'open', label: '睁开', disabled: false },
    { value: 'half', label: preview.capabilities.hasBlinkHalf ? '半闭' : '半闭（无数据）', disabled: !preview.capabilities.hasBlinkHalf },
    { value: 'closed', label: preview.capabilities.hasBlinkClosed ? '闭上' : '闭上（无数据）', disabled: !preview.capabilities.hasBlinkClosed },
  ];
  for (const opt of eyeOpts) {
    const o = makeEl(doc, 'option', { text: opt.label, attrs: { value: opt.value } });
    o.value = opt.value;
    o.disabled = opt.disabled;
    if (opt.value === preview.selection.eyeState) o.selected = true;
    eyeSelect.appendChild(o);
  }
  eyeSelect.value = preview.selection.eyeState;
  eyeSelect.addEventListener('change', () => onSelectionChange({ eyeState: eyeSelect.value }));
  eyeField.appendChild(eyeSelect);

  const mouthField = makeEl(doc, 'div', { className: 'field', style: { marginBottom: '0' } });
  mouthField.appendChild(makeEl(doc, 'label', { text: '嘴' }));
  const mouthSelect = makeEl(doc, 'select', { attrs: { 'data-tuner-control': 'mouth' } });
  /** @type {Array<{ value: 'closed'|'half'|'open', label: string, disabled: boolean }>} */
  const mouthOpts = [
    { value: 'closed', label: '闭', disabled: false },
    ...(preview.capabilities.hasMouthHalf ? [{ value: /** @type {const} */ ('half'), label: '半张', disabled: false }] : []),
    { value: 'open', label: preview.capabilities.hasMouthOpen ? '张' : '张（无数据）', disabled: !preview.capabilities.hasMouthOpen },
  ];
  for (const opt of mouthOpts) {
    const o = makeEl(doc, 'option', { text: opt.label, attrs: { value: opt.value } });
    o.value = opt.value;
    o.disabled = opt.disabled;
    if (opt.value === preview.selection.mouthState) o.selected = true;
    mouthSelect.appendChild(o);
  }
  mouthSelect.value = preview.selection.mouthState;
  mouthSelect.addEventListener('change', () => onSelectionChange({ mouthState: mouthSelect.value }));
  mouthField.appendChild(mouthSelect);
  animRow.append(eyeField, mouthField);

  const blushLabel = makeEl(doc, 'label', {
    className: 'check-line',
    style: { display: 'flex', alignItems: 'center', gap: '8px', margin: '0' },
  });
  const blushCheck = makeEl(doc, 'input', {
    attrs: { type: 'checkbox', 'data-tuner-control': 'blush' },
  });
  blushCheck.checked = preview.selection.blush;
  blushCheck.disabled = !preview.capabilities.hasBlush;
  blushCheck.addEventListener('change', () => onSelectionChange({ blush: Boolean(blushCheck.checked) }));
  blushLabel.append(
    blushCheck,
    makeEl(doc, 'span', { text: preview.capabilities.hasBlush ? '开启腮红' : '腮红（当前表情无腮红图层）' }),
  );

  card.append(topRow, animRow, blushLabel);
  return card;
}

/**
 * Builds the visible layers list card with role tags and offset badges.
 * @param {any} doc
 * @param {{ preview: any, selectedLayerId: string, onSelectLayer: (layerId: string) => void }} ctx
 */
export function buildLayerListCard(doc, { preview, selectedLayerId, onSelectLayer }) {
  const card = makeEl(doc, 'div', {
    className: 'rel-card',
    style: { display: 'grid', gap: '8px', padding: '12px' },
  });
  card.appendChild(makeEl(doc, 'div', {
    text: `当前可见图层（${preview.visibleLayers.length} 层）`,
    style: { fontWeight: '600', fontSize: '13px' },
  }));

  const list = makeEl(doc, 'div', {
    style: { display: 'grid', gap: '6px', maxHeight: '160px', overflowY: 'auto' },
  });
  for (const layer of preview.visibleLayers) {
    const selected = layer.id === selectedLayerId;
    const btn = makeEl(doc, 'button', {
      className: 'btn ghost',
      attrs: {
        type: 'button',
        'data-tuner-layer': layer.id,
        'data-tuner-role': layer.role,
        'aria-pressed': String(selected),
      },
      style: {
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        gap: '8px',
        width: '100%',
        padding: '6px 10px',
        textAlign: 'left',
        borderColor: selected ? 'rgba(255, 157, 135, 0.9)' : '',
        background: selected ? 'rgba(255, 157, 135, 0.14)' : '',
      },
    });
    const left = makeEl(doc, 'span', {
      style: { display: 'flex', alignItems: 'center', gap: '6px', minWidth: '0' },
    });
    left.append(
      makeEl(doc, 'span', { className: 'status-card-meta-tag', text: layer.roleLabel }),
      makeEl(doc, 'span', { className: 'font-mono', text: layer.id }),
    );
    const badge = makeEl(doc, 'span', {
      className: 'font-mono hint',
      attrs: { 'data-tuner-layer-badge': layer.id },
      text: formatOffsetBadge(layer.offset),
      style: { fontSize: '12px' },
    });
    btn.append(left, badge);
    btn.addEventListener('click', () => onSelectLayer(layer.id));
    list.appendChild(btn);
  }
  card.appendChild(list);
  return card;
}

/**
 * Builds the dx/dy nudge & numeric input card for the currently selected layer.
 * @param {any} doc
 * @param {{
 *   selectedLayer: any,
 *   offset: { dx: number, dy: number },
 *   draftOffsets: Record<string, { dx: number, dy: number }>,
 *   getLayerOffset: (id: string) => { dx: number, dy: number },
 *   setLayerOffset: (id: string, dx: number, dy: number) => void,
 *   onResetAll: () => void,
 * }} ctx
 */
export function buildOffsetEditorCard(doc, {
  selectedLayer,
  offset,
  draftOffsets,
  getLayerOffset,
  setLayerOffset,
  onResetAll,
}) {
  const card = makeEl(doc, 'div', {
    className: 'rel-card',
    style: { display: 'grid', gap: '10px', padding: '12px' },
  });
  if (!selectedLayer) {
    card.appendChild(makeEl(doc, 'p', { className: 'memory-panel-note', text: '当前预览没有可调整的图层。' }));
    return card;
  }

  const head = makeEl(doc, 'div', {
    style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px', flexWrap: 'wrap' },
  });
  head.append(
    makeEl(doc, 'span', {
      className: 'font-mono',
      text: `调整图层：${selectedLayer.id}（${selectedLayer.roleLabel}）`,
      style: { fontWeight: '600', fontSize: '13px' },
    }),
    makeEl(doc, 'span', {
      className: 'font-mono hint',
      attrs: { 'data-tuner-coord-summary': '' },
      text: `原始 (${selectedLayer.rect.x}, ${selectedLayer.rect.y}) → 当前 (${selectedLayer.rect.x + offset.dx}, ${selectedLayer.rect.y + offset.dy})`,
      style: { fontSize: '12px' },
    }),
  );

  const nudgeRow = makeEl(doc, 'div', {
    style: { display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' },
  });
  const nudgeSpecs = [
    { dir: 'left', label: '← 左', ddx: -1, ddy: 0 },
    { dir: 'up', label: '↑ 上', ddx: 0, ddy: -1 },
    { dir: 'down', label: '↓ 下', ddx: 0, ddy: 1 },
    { dir: 'right', label: '→ 右', ddx: 1, ddy: 0 },
  ];
  for (const spec of nudgeSpecs) {
    const btn = makeEl(doc, 'button', {
      className: 'btn ghost',
      text: spec.label,
      attrs: { type: 'button', 'data-tuner-nudge': spec.dir, title: '点击移动 1 px，按住 Shift 移动 10 px' },
    });
    btn.addEventListener('click', (event) => {
      const step = event?.shiftKey ? 10 : 1;
      const cur = getLayerOffset(selectedLayer.id);
      setLayerOffset(selectedLayer.id, cur.dx + spec.ddx * step, cur.dy + spec.ddy * step);
    });
    nudgeRow.appendChild(btn);
  }

  const inputRow = makeEl(doc, 'div', {
    style: { display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px' },
  });
  const makeNumField = (axis, labelText, initialVal) => {
    const field = makeEl(doc, 'div', { className: 'field', style: { marginBottom: '0' } });
    field.appendChild(makeEl(doc, 'label', { text: labelText }));
    const input = makeEl(doc, 'input', {
      attrs: {
        type: 'number',
        min: String(LAYER_OFFSET_MIN),
        max: String(LAYER_OFFSET_MAX),
        step: '1',
        'data-tuner-input': axis,
      },
    });
    input.value = String(initialVal);
    const applyInput = () => {
      const raw = String(input.value ?? '').trim();
      if (raw === '' || raw === '-') return;
      const parsed = Number(raw);
      if (!Number.isFinite(parsed)) return;
      const cur = getLayerOffset(selectedLayer.id);
      if (axis === 'dx') setLayerOffset(selectedLayer.id, parsed, cur.dy);
      else setLayerOffset(selectedLayer.id, cur.dx, parsed);
    };
    input.addEventListener('input', applyInput);
    input.addEventListener('change', () => {
      const cur = getLayerOffset(selectedLayer.id);
      const raw = String(input.value ?? '').trim();
      const parsed = raw === '' ? 0 : Number(raw);
      if (axis === 'dx') setLayerOffset(selectedLayer.id, parsed, cur.dy);
      else setLayerOffset(selectedLayer.id, cur.dx, parsed);
    });
    field.appendChild(input);
    return field;
  };
  inputRow.append(
    makeNumField('dx', '水平偏移 dx (px)', offset.dx),
    makeNumField('dy', '垂直偏移 dy (px)', offset.dy),
  );

  const actionRow = makeEl(doc, 'div', {
    style: { display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' },
  });
  const resetLayerBtn = makeEl(doc, 'button', {
    className: 'btn ghost',
    text: '重置这一层',
    attrs: { type: 'button', 'data-tuner-action': 'reset-layer' },
  });
  resetLayerBtn.disabled = offset.dx === 0 && offset.dy === 0;
  resetLayerBtn.addEventListener('click', () => setLayerOffset(selectedLayer.id, 0, 0));

  const resetAllBtn = makeEl(doc, 'button', {
    className: 'btn ghost',
    text: '全部重置',
    attrs: { type: 'button', 'data-tuner-action': 'reset-all' },
  });
  resetAllBtn.disabled = Object.keys(normalizeOffsetsMap(draftOffsets)).length === 0;
  resetAllBtn.addEventListener('click', onResetAll);
  actionRow.append(resetLayerBtn, resetAllBtn);

  const tip = makeEl(doc, 'small', {
    className: 'hint',
    text: `方向按钮每次移动 1 px，按住 Shift 每次移动 10 px（允许范围 ${LAYER_OFFSET_MIN} ~ ${LAYER_OFFSET_MAX} px）。`,
  });

  card.append(head, nudgeRow, inputRow, actionRow, tip);
  return card;
}
