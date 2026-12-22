// @ts-check
/**
 * Portrait dialog controller: whole-image portraits are replaced here, layered ones are tuned.
 * Previews v3 layered portraits using the live sprite_layers.js composition math,
 * allows per-layer dx/dy nudging, and persists offsets to portrait/layer_offsets.json.
 */

import { requestJson as defaultRequestJson } from '../request.js';
import { closeModal as defaultCloseModal, openModal as defaultOpenModal } from '../settings_ui.js';
import {
  buildBaseModel,
  clampOffset,
  computeTunerPreview,
  hasUnsavedOffsets,
  initialSelection,
  normalizeOffsetsMap,
} from './portrait_tuner_state.js';
import {
  buildControlsCard,
  buildLayerListCard,
  buildOffsetEditorCard,
  buildUnsavedPrompt,
  formatOffsetBadge,
  makeEl,
} from './portrait_tuner_ui.js';
import { buildPortraitImages } from './portrait_images.js';

/**
 * @param {any} raw
 * @returns {number | null}
 */
function normalizeCharacterId(raw) {
  const num = Number(raw);
  return Number.isInteger(num) && num > 0 ? num : null;
}

/**
 * @param {{
 *   documentObj?: any,
 *   getCharacterId: () => number | string | null | undefined,
 *   getCharacterName?: () => string | null | undefined,
 *   requestJson?: typeof defaultRequestJson,
 *   showToast?: (message: string, kind?: string) => void,
 *   onSaved?: (characterId: number) => void,
 *   openModalFn?: typeof defaultOpenModal,
 *   closeModalFn?: typeof defaultCloseModal,
 * }} options
 */
export function createPortraitTuner({
  documentObj = globalThis.document,
  getCharacterId,
  getCharacterName = () => '',
  requestJson = defaultRequestJson,
  showToast = () => {},
  onSaved = () => {},
  openModalFn = defaultOpenModal,
  closeModalFn = defaultCloseModal,
}) {
  const doc = documentObj;
  let disposed = false;
  let loadGen = 0;
  /** @type {AbortController | null} */
  let abortCtl = null;
  /** @type {any} */
  let overlayEl = null;
  /** @type {any} */
  let titleSubEl = null;
  /** @type {any} */
  let bodyEl = null;
  /** @type {any} */
  let statusEl = null;
  /** @type {any} */
  let saveBtnEl = null;
  /** @type {any} */
  let previewStageEl = null;
  /** @type {Map<string, any>} */
  let previewImgMap = new Map();
  let previewKey = '';

  /** @type {number | null} */
  let characterId = null;
  let characterName = '';
  /** @type {any} */
  let baseModel = null;
  /** Set for a whole-image character whose pictures can be replaced. @type {any} */
  let imagePayload = null;
  /** @type {string | null} */
  let imageBusy = null;
  let writable = false;
  let isBuiltin = false;
  /** @type {Record<string, { dx: number, dy: number }>} */
  let savedOffsets = {};
  /** @type {Record<string, { dx: number, dy: number }>} */
  let draftOffsets = {};
  let selection = {
    lookKey: '',
    faceId: '',
    eyeState: /** @type {'open' | 'half' | 'closed'} */ ('open'),
    mouthState: /** @type {'closed' | 'half' | 'open'} */ ('closed'),
    blush: false,
  };
  let selectedLayerId = '';
  let loading = false;
  let saving = false;
  let noticeText = '';
  let errorText = '';
  let unsavedPromptOpen = false;

  const isDirty = () => Boolean(baseModel) && hasUnsavedOffsets(draftOffsets, savedOffsets);

  function getLayerOffset(layerId) {
    const entry = draftOffsets[layerId];
    return entry ? { dx: entry.dx, dy: entry.dy } : { dx: 0, dy: 0 };
  }

  function setLayerOffset(layerId, dx, dy) {
    if (!layerId) return;
    const cur = getLayerOffset(layerId);
    const nextDx = clampOffset(dx);
    const nextDy = clampOffset(dy);
    if (nextDx === cur.dx && nextDy === cur.dy) return;
    if (nextDx === 0 && nextDy === 0) delete draftOffsets[layerId];
    else draftOffsets[layerId] = { dx: nextDx, dy: nextDy };
    unsavedPromptOpen = false;
    updateOffsetViewsOnly();
  }

  function ensureOverlay() {
    if (overlayEl || !doc?.body) return overlayEl;
    overlayEl = makeEl(doc, 'div', {
      className: 'overlay hidden',
      attrs: { id: 'portraitTunerModal' },
      style: { zIndex: '70' },
    });
    overlayEl.hidden = true;
    overlayEl.addEventListener('click', (event) => {
      if (event.target === overlayEl) requestClose();
    });

    const modal = makeEl(doc, 'div', {
      className: 'modal',
      attrs: { role: 'dialog', 'aria-modal': 'true', 'aria-label': '编辑立绘' },
      style: { width: 'min(980px, 95vw)', maxWidth: '980px', maxHeight: '90vh' },
    });

    const head = makeEl(doc, 'header', { className: 'modal-head' });
    const titleWrap = makeEl(doc, 'div');
    const h2 = makeEl(doc, 'h2', { text: '编辑立绘' });
    titleSubEl = makeEl(doc, 'span', { className: 'modal-sub', text: '分层立绘实时预览与图层偏移微调' });
    titleWrap.append(h2, titleSubEl);
    const closeX = makeEl(doc, 'button', {
      className: 'icon-btn',
      text: '✕',
      attrs: { type: 'button', 'data-close': '', 'data-tuner-action': 'close-icon', 'aria-label': '关闭编辑立绘' },
    });
    closeX.addEventListener('click', () => requestClose());
    head.append(titleWrap, closeX);

    bodyEl = makeEl(doc, 'div', { className: 'modal-body' });

    const foot = makeEl(doc, 'footer', { className: 'modal-foot' });
    statusEl = makeEl(doc, 'span', {
      className: 'status-card-meta-tag',
      attrs: { 'data-tuner-status': '' },
      text: '',
    });
    const spacer = makeEl(doc, 'span', { className: 'foot-spacer' });
    const closeBtn = makeEl(doc, 'button', {
      className: 'btn ghost',
      text: '关闭',
      attrs: { type: 'button', 'data-tuner-action': 'close' },
    });
    closeBtn.addEventListener('click', () => requestClose());
    saveBtnEl = makeEl(doc, 'button', {
      className: 'btn primary',
      text: '保存',
      attrs: { type: 'button', 'data-tuner-action': 'save' },
    });
    saveBtnEl.addEventListener('click', () => { void handleSave(); });

    foot.append(statusEl, spacer, closeBtn, saveBtnEl);
    modal.append(head, bodyEl, foot);
    overlayEl.appendChild(modal);
    doc.body.appendChild(overlayEl);
    return overlayEl;
  }

  function updateFooterStatus() {
    if (!statusEl || !saveBtnEl) return;
    const canSave = Boolean(baseModel) && writable && !loading && !saving;
    saveBtnEl.disabled = !canSave;
    saveBtnEl.textContent = saving ? '正在保存…' : '保存';
    saveBtnEl.hidden = Boolean(imagePayload);

    if (loading) {
      statusEl.textContent = '正在加载立绘清单…';
    } else if (imagePayload) {
      statusEl.textContent = imageBusy === null ? '选好图片就会保存' : '正在保存…';
    } else if (!baseModel) {
      statusEl.textContent = '非分层立绘';
    } else if (!writable) {
      statusEl.textContent = '只读角色包';
    } else if (isDirty()) {
      const count = Object.keys(normalizeOffsetsMap(draftOffsets)).length;
      statusEl.textContent = `有未保存的偏移修改（当前 ${count} 层有偏移）`;
    } else {
      const count = Object.keys(savedOffsets).length;
      statusEl.textContent = count > 0 ? `已生效 ${count} 个图层偏移` : '所有图层均为默认位置';
    }
  }

  function syncPreviewImages(preview) {
    if (!previewStageEl) return;
    const nextKey = `${preview.selection.lookKey}|${preview.visibleFaceId}|${preview.selection.blush ? '1' : '0'}`;
    if (previewKey !== nextKey || previewImgMap.size !== preview.visibleLayers.length) {
      previewKey = nextKey;
      previewImgMap = new Map();
      previewStageEl.style.aspectRatio = `${preview.crop.width} / ${preview.crop.height}`;
      const imgs = preview.visibleLayers.map((layer) => {
        const img = makeEl(doc, 'img', {
          className: 'adv-sprite-layer',
          attrs: { alt: '', 'data-tuner-preview-layer': layer.id },
        });
        img.src = layer.file;
        Object.assign(img.style, layer.style);
        img.style.outline = layer.id === selectedLayerId ? '1px dashed rgba(124, 165, 255, 0.9)' : '';
        previewImgMap.set(layer.id, img);
        return img;
      });
      previewStageEl.replaceChildren(...imgs);
      return;
    }

    for (const layer of preview.visibleLayers) {
      const img = previewImgMap.get(layer.id);
      if (!img) continue;
      Object.assign(img.style, layer.style);
      img.style.outline = layer.id === selectedLayerId ? '1px dashed rgba(124, 165, 255, 0.9)' : '';
    }
  }

  function updateOffsetViewsOnly() {
    if (!baseModel || !bodyEl) return;
    const preview = computeTunerPreview(baseModel, selection, draftOffsets);
    if (!preview) return;
    syncPreviewImages(preview);

    const dxInput = bodyEl.querySelector('[data-tuner-input="dx"]');
    const dyInput = bodyEl.querySelector('[data-tuner-input="dy"]');
    const curOff = getLayerOffset(selectedLayerId);
    if (dxInput && String(dxInput.value) !== String(curOff.dx)) dxInput.value = String(curOff.dx);
    if (dyInput && String(dyInput.value) !== String(curOff.dy)) dyInput.value = String(curOff.dy);

    const selectedLayer = preview.visibleLayers.find((l) => l.id === selectedLayerId) || null;
    const coordEl = bodyEl.querySelector('[data-tuner-coord-summary]');
    if (coordEl && selectedLayer) {
      coordEl.textContent = `原始 (${selectedLayer.rect.x}, ${selectedLayer.rect.y}) → 当前 (${selectedLayer.rect.x + curOff.dx}, ${selectedLayer.rect.y + curOff.dy})`;
    }

    const badgesByLayerId = new Map();
    for (const badge of bodyEl.querySelectorAll('[data-tuner-layer-badge]')) {
      const lid = badge.getAttribute('data-tuner-layer-badge');
      if (lid !== null) badgesByLayerId.set(lid, badge);
    }
    for (const layer of preview.visibleLayers) {
      const badge = badgesByLayerId.get(layer.id);
      if (badge) badge.textContent = formatOffsetBadge(layer.offset);
    }

    const resetLayerBtn = bodyEl.querySelector('[data-tuner-action="reset-layer"]');
    if (resetLayerBtn) resetLayerBtn.disabled = curOff.dx === 0 && curOff.dy === 0;
    const resetAllBtn = bodyEl.querySelector('[data-tuner-action="reset-all"]');
    if (resetAllBtn) resetAllBtn.disabled = Object.keys(normalizeOffsetsMap(draftOffsets)).length === 0;

    updateFooterStatus();
  }

  function render() {
    if (disposed || !bodyEl) return;
    bodyEl.innerHTML = '';
    previewStageEl = null;
    previewImgMap = new Map();
    previewKey = '';

    if (titleSubEl) {
      const what = imagePayload ? '更换立绘图片' : '分层立绘实时预览与图层偏移微调';
      titleSubEl.textContent = characterName ? `${characterName} · ${what}` : what;
    }

    if (unsavedPromptOpen) {
      bodyEl.appendChild(buildUnsavedPrompt(doc, {
        onCancel: () => { unsavedPromptOpen = false; render(); },
        onDiscard: () => forceClose(),
      }));
    }

    if (errorText) {
      bodyEl.appendChild(makeEl(doc, 'p', {
        className: 'settings-error',
        attrs: { role: 'status', 'data-tuner-error': '' },
        text: errorText,
      }));
    }

    if (loading) {
      bodyEl.appendChild(makeEl(doc, 'p', {
        className: 'memory-panel-note',
        attrs: { 'data-tuner-notice': '' },
        text: '正在读取当前角色的立绘清单…',
      }));
      updateFooterStatus();
      return;
    }

    if (imagePayload) {
      bodyEl.appendChild(buildPortraitImages(doc, {
        payload: imagePayload,
        busy: imageBusy,
        onPick: (emotion, file) => { void saveImage(emotion, file); },
        onInvalid: (message) => { errorText = message; render(); },
      }));
      updateFooterStatus();
      return;
    }

    if (!baseModel) {
      bodyEl.appendChild(makeEl(doc, 'div', {
        className: 'settings-note',
        attrs: { 'data-tuner-notice': '' },
        text: noticeText || '当前角色不是分层立绘格式，不支持图层偏移调试。',
      }));
      updateFooterStatus();
      return;
    }

    const preview = computeTunerPreview(baseModel, selection, draftOffsets);
    if (!preview) {
      bodyEl.appendChild(makeEl(doc, 'div', {
        className: 'settings-note',
        attrs: { 'data-tuner-notice': '' },
        text: '当前分层立绘缺少可预览的表情或画布配置。',
      }));
      updateFooterStatus();
      return;
    }

    selection = preview.selection;
    if (!preview.visibleLayers.some((l) => l.id === selectedLayerId)) {
      const preferred = preview.visibleLayers.find((l) => l.role !== 'body') || preview.visibleLayers[0];
      selectedLayerId = preferred?.id || '';
    }

    if (!writable) {
      bodyEl.appendChild(makeEl(doc, 'div', {
        className: 'settings-note',
        attrs: { 'data-tuner-readonly-note': '' },
        text: isBuiltin
          ? '内置角色不可写，不支持保存立绘图层偏移（仍可预览）。'
          : '该角色包不可写（未关联本地角色包目录），保存按钮已禁用。',
        style: { marginBottom: '12px' },
      }));
    }

    const grid = makeEl(doc, 'div', {
      style: {
        display: 'grid',
        gridTemplateColumns: 'minmax(240px, 1fr) minmax(300px, 1.15fr)',
        gap: '16px',
        alignItems: 'start',
      },
    });

    const previewFrame = makeEl(doc, 'div', {
      style: {
        position: 'sticky',
        top: '0',
        background: 'rgba(12, 14, 22, 0.72)',
        border: '1px solid rgba(255, 255, 255, 0.12)',
        borderRadius: '10px',
        padding: '12px',
        display: 'flex',
        justifyContent: 'center',
        alignItems: 'center',
        minHeight: '360px',
      },
    });
    previewStageEl = makeEl(doc, 'div', {
      className: 'adv-layer-buffer',
      attrs: { 'data-tuner-preview': '' },
      style: {
        position: 'relative',
        height: 'min(520px, 60vh)',
        maxWidth: '100%',
        aspectRatio: `${preview.crop.width} / ${preview.crop.height}`,
      },
    });
    previewFrame.appendChild(previewStageEl);
    syncPreviewImages(preview);

    const selectedLayer = preview.visibleLayers.find((l) => l.id === selectedLayerId) || preview.visibleLayers[0] || null;
    const controlsCol = makeEl(doc, 'div', { style: { display: 'grid', gap: '12px' } });
    controlsCol.append(
      buildControlsCard(doc, {
        baseModel,
        preview,
        onSelectionChange: (patch) => { selection = { ...selection, ...patch }; render(); },
      }),
      buildLayerListCard(doc, {
        preview,
        selectedLayerId,
        onSelectLayer: (lid) => { selectedLayerId = lid; render(); },
      }),
      buildOffsetEditorCard(doc, {
        selectedLayer,
        offset: getLayerOffset(selectedLayer?.id || ''),
        draftOffsets,
        getLayerOffset,
        setLayerOffset,
        onResetAll: () => { draftOffsets = {}; unsavedPromptOpen = false; updateOffsetViewsOnly(); },
      }),
    );

    grid.append(previewFrame, controlsCol);
    bodyEl.appendChild(grid);
    updateFooterStatus();
  }

  async function handleSave() {
    if (disposed || saving || !baseModel || !writable || characterId === null) return;
    const targetId = characterId;
    const payloadOffsets = normalizeOffsetsMap(draftOffsets);
    const hadBanner = Boolean(
      unsavedPromptOpen
      || errorText
      || bodyEl?.querySelector('[data-tuner-unsaved-prompt]')
      || bodyEl?.querySelector('[data-tuner-error]'),
    );
    saving = true;
    errorText = '';
    unsavedPromptOpen = false;
    updateFooterStatus();
    try {
      const res = await requestJson(
        `/api/characters/${encodeURIComponent(String(targetId))}/portrait/layer-offsets`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ version: 1, offsets: payloadOffsets }),
        },
      );
      if (disposed || characterId !== targetId) return;
      const nextSaved = normalizeOffsetsMap(res?.layer_offsets ?? payloadOffsets);
      savedOffsets = nextSaved;
      if (!hasUnsavedOffsets(draftOffsets, payloadOffsets)) {
        draftOffsets = normalizeOffsetsMap(nextSaved);
      }
      onSaved(targetId);
      showToast('已保存立绘图层偏移，游戏画面已立即更新生效', 'success');
      if (hadBanner) render();
      else updateOffsetViewsOnly();
    } catch (err) {
      if (disposed || characterId !== targetId) return;
      errorText = err?.message || '保存图层偏移失败，请稍后重试';
      showToast(errorText, 'error');
      render();
    } finally {
      if (!disposed && characterId === targetId) {
        saving = false;
        updateFooterStatus();
      }
    }
  }

  /** @param {string} emotion @param {File} file */
  async function saveImage(emotion, file) {
    if (disposed || imageBusy !== null || characterId === null) return;
    const targetId = characterId;
    const gen = loadGen;
    const url = `/api/characters/${encodeURIComponent(String(targetId))}/portrait`;
    const body = new FormData();
    body.append('emotion', emotion);
    body.append('image', file, file.name);
    imageBusy = emotion;
    errorText = '';
    render();
    try {
      await requestJson(`${url}/image`, { method: 'PUT', body }, { timeoutMs: 120000 });
      onSaved(targetId);
      showToast('立绘已保存', 'success');
      const payload = await requestJson(url);
      if (!disposed && gen === loadGen) imagePayload = payload;
    } catch (err) {
      if (disposed || gen !== loadGen) return;
      errorText = err?.message || '保存立绘失败，请稍后重试';
    } finally {
      if (!disposed && gen === loadGen) {
        imageBusy = null;
        render();
        if (bodyEl) (bodyEl.querySelector('[data-tuner-error]') || bodyEl.querySelector(`[data-portrait-pick="${emotion || 'default'}"]`))?.scrollIntoView?.({ block: 'nearest' });
      }
    }
  }

  function forceClose() {
    abortCtl?.abort();
    abortCtl = null;
    unsavedPromptOpen = false;
    if (overlayEl) closeModalFn(overlayEl);
  }

  function requestClose() {
    if (saving) return;
    if (isDirty()) {
      unsavedPromptOpen = true;
      render();
      if (bodyEl) bodyEl.scrollTop = 0;
      const promptEl = bodyEl?.querySelector('[data-tuner-unsaved-prompt]');
      promptEl?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
      const keepBtn = bodyEl?.querySelector('[data-tuner-action="cancel-close"]');
      keepBtn?.focus?.();
      return;
    }
    forceClose();
  }

  async function open() {
    if (disposed) return;
    ensureOverlay();
    if (!overlayEl) return;

    const gen = ++loadGen;
    abortCtl?.abort();
    abortCtl = null;
    characterId = normalizeCharacterId(getCharacterId());
    characterName = String(getCharacterName?.() || '');
    baseModel = null;
    imagePayload = null;
    imageBusy = null;
    writable = false;
    isBuiltin = false;
    savedOffsets = {};
    draftOffsets = {};
    selectedLayerId = '';
    noticeText = '';
    errorText = '';
    unsavedPromptOpen = false;

    if (characterId === null) {
      loading = false;
      noticeText = '请先选择一个角色，再打开编辑立绘。';
      render();
      openModalFn(overlayEl);
      return;
    }

    loading = true;
    render();
    openModalFn(overlayEl);

    const ctl = new AbortController();
    abortCtl = ctl;
    try {
      const payload = await requestJson(
        `/api/characters/${encodeURIComponent(String(characterId))}/portrait`,
        { signal: ctl.signal },
      );
      if (disposed || gen !== loadGen || ctl.signal.aborted) return;
      loading = false;
      if (payload?.character_name) characterName = String(payload.character_name);
      isBuiltin = Boolean(payload?.is_builtin);
      writable = Boolean(payload?.writable);

      if (writable && !isBuiltin && payload.version !== 3 && !(payload.costumes?.length > 1)) {
        imagePayload = payload;
        render();
        return;
      }
      if (!payload || !payload.enabled) {
        noticeText = '当前角色暂无立绘，无需进行图层偏移调试。';
        render();
        return;
      }
      if (payload.version !== 3) {
        noticeText = payload.costumes?.length > 1
          ? '这个角色的整图立绘有多套服装，暂时不能在网页里更换。图层微调只适用于分层立绘。'
          : '当前角色使用的是整图立绘，不是分层立绘格式，不支持图层偏移调试。';
        render();
        return;
      }

      const built = buildBaseModel(payload);
      if (!built.baseModel) {
        noticeText = '当前角色的分层立绘清单无效，无法预览。';
        render();
        return;
      }

      baseModel = built.baseModel;
      savedOffsets = built.savedOffsets;
      draftOffsets = normalizeOffsetsMap(savedOffsets);
      selection = initialSelection(baseModel);
      selectedLayerId = '';
      render();
    } catch (err) {
      if (disposed || gen !== loadGen || ctl.signal.aborted || err?.name === 'AbortError') return;
      loading = false;
      errorText = err?.message || '读取立绘清单失败，请稍后重试';
      noticeText = '暂时无法加载立绘信息。';
      render();
    } finally {
      if (abortCtl === ctl) abortCtl = null;
    }
  }

  function dispose() {
    disposed = true;
    abortCtl?.abort();
    abortCtl = null;
    if (overlayEl) {
      overlayEl.remove?.();
      overlayEl = null;
    }
  }

  return {
    open,
    close: requestClose,
    forceClose,
    dispose,
    hasUnsavedChanges: isDirty,
  };
}
