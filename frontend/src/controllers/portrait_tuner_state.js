// @ts-check
/**
 * Pure state, offset normalization, and preview planning helpers for the layered portrait tuner.
 * Reuses planLayers, resolveVisibleFaceId, and computeLayerStyle from adv/sprite_layers.js
 * so preview geometry matches the live ADV stage pixel-for-pixel.
 */

import { isExpressionFace, normalizePortrait } from '../sprite_state.js';
import {
  blushLayerIds,
  computeLayerStyle,
  faceLayerIds,
  planLayers,
  resolveVisibleFaceId,
} from '../adv/sprite_layers.js';

export const LAYER_OFFSET_MIN = -200;
export const LAYER_OFFSET_MAX = 200;

export const ROLE_LABELS = Object.freeze({
  body: '身体',
  face: '表情',
  blink: '眨眼',
  mouth: '口型',
  blush: '腮红',
});

/**
 * Clamps a numeric input to an integer within [LAYER_OFFSET_MIN, LAYER_OFFSET_MAX].
 * @param {any} value
 * @returns {number}
 */
export function clampOffset(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return 0;
  const rounded = Math.trunc(num);
  return Math.max(LAYER_OFFSET_MIN, Math.min(LAYER_OFFSET_MAX, rounded));
}

/**
 * Normalizes an offsets dictionary by clamping integers and dropping (0, 0) entries.
 * @param {Record<string, { dx?: any, dy?: any }> | null | undefined} raw
 * @returns {Record<string, { dx: number, dy: number }>}
 */
export function normalizeOffsetsMap(raw) {
  /** @type {Record<string, { dx: number, dy: number }>} */
  const clean = {};
  if (!raw || typeof raw !== 'object') return clean;
  for (const [layerId, entry] of Object.entries(raw)) {
    if (!entry || typeof entry !== 'object') continue;
    const dx = clampOffset(entry.dx);
    const dy = clampOffset(entry.dy);
    if (dx !== 0 || dy !== 0) clean[layerId] = { dx, dy };
  }
  return clean;
}

/**
 * Returns true when draft offsets differ from saved offsets (ignoring zero entries).
 * @param {Record<string, { dx: number, dy: number }>} draft
 * @param {Record<string, { dx: number, dy: number }>} saved
 */
export function hasUnsavedOffsets(draft, saved) {
  const a = normalizeOffsetsMap(draft);
  const b = normalizeOffsetsMap(saved);
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return true;
  for (const key of keysA) {
    if (!b[key] || a[key].dx !== b[key].dx || a[key].dy !== b[key].dy) return true;
  }
  return false;
}

/**
 * Recovers the un-offset base v3 portrait model from a GET /portrait response by subtracting
 * the currently saved layer_offsets from each layer's rect.
 * @param {any} payload
 */
export function buildBaseModel(payload) {
  const normalized = normalizePortrait(payload);
  if (!normalized || !normalized.isV3) {
    return { baseModel: null, savedOffsets: {} };
  }
  const savedOffsets = normalizeOffsetsMap(payload?.layer_offsets);
  /** @type {Record<string, any>} */
  const baseLayers = {};
  for (const [lid, layer] of Object.entries(normalized.layers || {})) {
    if (!layer || typeof layer !== 'object') continue;
    const rect = layer.rect && typeof layer.rect === 'object' ? { ...layer.rect } : layer.rect;
    const off = savedOffsets[lid];
    if (rect && off) {
      rect.x -= off.dx;
      rect.y -= off.dy;
    }
    baseLayers[lid] = { ...layer, rect };
  }
  return {
    baseModel: { ...normalized, layers: baseLayers },
    savedOffsets,
  };
}

/**
 * Lists valid look options with human-readable Chinese labels.
 * @param {any} baseModel
 */
export function listLookOptions(baseModel) {
  if (!baseModel?.looks) return [];
  return Object.entries(baseModel.looks).map(([lookKey, look]) => {
    const poseName = baseModel.poses?.[look.pose]?.name || look.pose;
    const outfitName = baseModel.outfits?.[look.outfit]?.name || look.outfit;
    return { key: lookKey, label: `${poseName} · ${outfitName}` };
  });
}

/**
 * Lists selectable (non-frameOnly) face options for a look.
 * @param {any} baseModel
 * @param {string} lookKey
 */
export function listFaceOptions(baseModel, lookKey) {
  const look = baseModel?.looks?.[lookKey];
  if (!look?.faces) return [];
  return Object.keys(look.faces)
    .filter((fid) => isExpressionFace(look.faces, fid))
    .map((fid) => ({
      id: fid,
      label: baseModel.faces?.[fid]?.label ? `${baseModel.faces[fid].label} (${fid})` : fid,
    }));
}

/**
 * Returns default selection state for a base v3 model.
 * @param {any} baseModel
 */
export function initialSelection(baseModel) {
  const looks = listLookOptions(baseModel);
  const preferredLook = `${baseModel?.defaultPose}/${baseModel?.defaultCostume}`;
  const lookKey = baseModel?.looks?.[preferredLook] ? preferredLook : (looks[0]?.key || '');
  const look = baseModel?.looks?.[lookKey];
  const faces = listFaceOptions(baseModel, lookKey);
  const faceId = (look?.defaultFace && isExpressionFace(look?.faces, look.defaultFace))
    ? look.defaultFace
    : (faces[0]?.id || '');
  return {
    lookKey,
    faceId,
    eyeState: /** @type {'open' | 'half' | 'closed'} */ ('open'),
    mouthState: /** @type {'closed' | 'half' | 'open'} */ ('closed'),
    blush: false,
  };
}

/**
 * Sanitizes eye/mouth/blush toggles against the selected look/face capabilities.
 * @param {any} baseModel
 * @param {{ lookKey: string, faceId: string, eyeState: 'open'|'half'|'closed', mouthState: 'closed'|'half'|'open', blush: boolean }} selection
 */
export function reconcileSelection(baseModel, selection) {
  const lookKeys = Object.keys(baseModel?.looks || {});
  const lookKey = baseModel?.looks?.[selection.lookKey] ? selection.lookKey : (lookKeys[0] || '');
  const look = baseModel?.looks?.[lookKey];
  const faces = listFaceOptions(baseModel, lookKey);
  const faceId = isExpressionFace(look?.faces, selection.faceId)
    ? selection.faceId
    : (look?.defaultFace && isExpressionFace(look?.faces, look.defaultFace) ? look.defaultFace : (faces[0]?.id || ''));
  const entry = look?.faces?.[faceId];
  const hasBlinkHalf = Boolean(entry && entry.eyesClosed !== true && entry.blink?.half);
  const hasBlinkClosed = Boolean(entry && entry.eyesClosed !== true && entry.blink?.closed);
  const hasMouthHalf = Boolean(entry?.mouth?.half);
  const hasMouthOpen = Boolean(entry?.mouth?.open);
  const hasBlush = Boolean(look && faceId && blushLayerIds(look, faceId, true).length > 0);

  let eyeState = selection.eyeState;
  if (eyeState === 'half' && !hasBlinkHalf) eyeState = 'open';
  if (eyeState === 'closed' && !hasBlinkClosed) eyeState = 'open';

  let mouthState = selection.mouthState;
  if (mouthState === 'half' && !hasMouthHalf) mouthState = 'closed';
  if (mouthState === 'open' && !hasMouthOpen) mouthState = 'closed';

  const blush = hasBlush ? Boolean(selection.blush) : false;

  return {
    selection: { lookKey, faceId, eyeState, mouthState, blush },
    capabilities: { hasBlinkHalf, hasBlinkClosed, hasMouthHalf, hasMouthOpen, hasBlush },
  };
}

/**
 * Determines the display role for a face-group layer item.
 * @param {any} look
 * @param {string} baseFaceId
 * @param {string} visibleFaceId
 * @param {string} layerId
 * @param {'open'|'half'|'closed'} eyeState
 * @param {'closed'|'half'|'open'} mouthState
 * @returns {'face' | 'blink' | 'mouth'}
 */
function classifyFaceLayerRole(look, baseFaceId, visibleFaceId, layerId, eyeState, mouthState) {
  if (visibleFaceId === baseFaceId) return 'face';
  const baseLayers = new Set(faceLayerIds(look, baseFaceId));
  if (baseLayers.has(layerId)) return 'face';

  const entry = look?.faces?.[baseFaceId];
  const blinkTarget = eyeState === 'half' ? entry?.blink?.half : (eyeState === 'closed' ? entry?.blink?.closed : null);
  const mouthTarget = mouthState === 'open'
    ? entry?.mouth?.open
    : (mouthState === 'half' ? (entry?.mouth?.half || entry?.mouth?.open) : null);

  if (blinkTarget && visibleFaceId === blinkTarget) return 'blink';
  if (mouthTarget && visibleFaceId === mouthTarget) return 'mouth';
  if (blinkTarget && faceLayerIds(look, blinkTarget).includes(layerId)) return 'blink';
  if (mouthTarget && faceLayerIds(look, mouthTarget).includes(layerId)) return 'mouth';
  return blinkTarget ? 'blink' : 'mouth';
}

/**
 * Computes the exact preview layer stack (styles + role metadata) using sprite_layers.js.
 * @param {any} baseModel
 * @param {{ lookKey: string, faceId: string, eyeState: 'open'|'half'|'closed', mouthState: 'closed'|'half'|'open', blush: boolean }} rawSelection
 * @param {Record<string, { dx: number, dy: number }>} draftOffsets
 */
export function computeTunerPreview(baseModel, rawSelection, draftOffsets = {}) {
  const { selection, capabilities } = reconcileSelection(baseModel, rawSelection);
  const plan = planLayers(baseModel, selection.lookKey, { face: selection.faceId, blush: selection.blush });
  if (!plan) return null;

  const blinkPhase = selection.eyeState === 'open' ? null : selection.eyeState;
  const mouthLevel = capabilities.hasMouthOpen ? selection.mouthState : null;
  const visibleFaceId = resolveVisibleFaceId(plan.look, plan.base, { blinkPhase, mouthLevel });

  const bodyCount = (Array.isArray(plan.look.body) ? plan.look.body : [])
    .filter((id) => baseModel.layers?.[id]?.file && baseModel.layers?.[id]?.rect).length;

  /** @type {Array<{
   *   id: string,
   *   file: string,
   *   rect: { x: number, y: number, width: number, height: number },
   *   z: number,
   *   rank: number,
   *   opacity: number,
   *   role: 'body' | 'face' | 'blink' | 'mouth' | 'blush',
   *   roleLabel: string,
   *   offset: { dx: number, dy: number },
   *   style: ReturnType<typeof computeLayerStyle>,
   * }>} */
  const visibleLayers = [];

  plan.items.forEach((item, index) => {
    if (item.fx) return;
    if (item.group !== null && item.group !== visibleFaceId) return;

    /** @type {'body' | 'face' | 'blink' | 'mouth' | 'blush'} */
    let role;
    if (item.group === null) {
      role = index < bodyCount ? 'body' : 'blush';
    } else {
      role = classifyFaceLayerRole(
        plan.look,
        plan.base,
        visibleFaceId,
        item.id,
        selection.eyeState,
        selection.mouthState,
      );
    }

    const rawOff = draftOffsets?.[item.id];
    const offset = { dx: clampOffset(rawOff?.dx), dy: clampOffset(rawOff?.dy) };
    visibleLayers.push({
      id: item.id,
      file: item.file,
      rect: item.rect,
      z: item.z,
      rank: item.rank,
      opacity: item.opacity,
      role,
      roleLabel: ROLE_LABELS[role],
      offset,
      style: computeLayerStyle(item, plan.crop, offset),
    });
  });

  return {
    plan,
    crop: plan.crop,
    selection,
    capabilities,
    visibleFaceId,
    visibleLayers,
  };
}
