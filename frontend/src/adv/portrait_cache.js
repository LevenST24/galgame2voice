// @ts-check
import { normalizePortrait, resolveSpriteState } from '../sprite_state.js';
import { planLayers } from './sprite.js';

/**
 * Where the head is in a standing picture that does not say: a character made in the app has only its pictures.
 * Wide enough for a waist-up picture, narrower as the picture gets taller and the head smaller.
 * @param {number} [width] @param {number} [height]
 */
function guessedFaceRect(width, height) {
  if (!width || !height) return null;
  const size = Math.round(Math.min(width * .8, height * .5));
  return { x: Math.round((width - size) / 2), y: Math.round(height * .05), width: size, height: size };
}

/** Share the stage's signed manifests with home avatars; refresh stale URLs. */
export function createPortraitCache(load, now = () => Date.now()) {
  const cache = new Map();
  /** @type {WeakMap<object, ReturnType<typeof normalizePortrait>>} */
  const normalized = new WeakMap();
  function normalizeCached(raw) {
    if (!raw || typeof raw !== 'object') return normalizePortrait(raw);
    if (normalized.has(raw)) return normalized.get(raw) ?? null;
    const model = normalizePortrait(raw);
    normalized.set(raw, model);
    return model;
  }
  async function get(id, { refresh = false } = {}) {
    const entry = cache.get(id);
    if (!refresh && entry && entry.until > now()) return entry.promise;
    const next = { until: now() + 60000 };
    next.promise = Promise.resolve().then(() => load(id)).then(payload => {
      for (const match of JSON.stringify(payload).matchAll(/(?:expires|exp)=(\d+)/g)) {
        next.until = Math.min(next.until, Number(match[1]) * 1000 - 10000);
      }
      return payload;
    }).catch(error => { if (cache.get(id) === next) cache.delete(id); throw error; });
    cache.set(id, next);
    if (cache.size > 16) cache.delete(cache.keys().next().value);
    return next.promise;
  }
  async function avatar(session) {
    const id = session.settings?.voiceProfileId;
    if (!id) return null;
    const model = normalizeCached(await get(id));
    const frame = resolveSpriteState(model, null, { emotion: 'gentle', act: {} }, { costume: session.settings.advOutfit });
    const costume = model?.costumes.find(c => c.id === frame?.state.outfit);
    if (!frame) return null;
    if (frame.isV3) {
      const plan = planLayers(model, frame.lookKey, frame.state);
      if (!plan?.look.faceRect) return null;
      return { rect: plan.look.faceRect, crop: plan.crop,
        layers: plan.items.filter(item => !item.fx && (item.group === null || item.group === plan.base))
          .sort((a, b) => a.rank - b.rank)
          .map(item => ({ file: item.file, rect: item.rect, opacity: item.opacity })) };
    }
    const sprite = /** @type {NonNullable<typeof model>} */ (model).sprites?.[frame.state.outfit]?.[frame.state.face];
    const rect = costume?.faceRect || guessedFaceRect(sprite?.width, sprite?.height);
    if (!rect) return null;
    return { rect, layers: [{ file: frame.faceUrl, width: sprite?.width, height: sprite?.height }] };
  }
  /**
   * Drop cached manifests after a pack changed on disk: the given ids, or all of them.
   * @param {Array<number|string> | null} [ids]
   */
  function forget(ids = null) {
    if (!ids) cache.clear();
    else for (const id of ids) cache.delete(id);
  }
  return { get, avatar, forget };
}
