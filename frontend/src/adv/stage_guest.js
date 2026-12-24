// @ts-check
/**
 * stage_guest.js - the character from 「请人来」 stands beside the chat's own. Whoever speaks is lit and the
 * other one dims; a phone held upright has room for one, so there only the speaker is seen.
 */
import { normalizePortrait, resolveSpriteState } from '../sprite_state.js';
import { createSpriteView } from './sprite.js';

const LEAVE_MS = 400;
// A failed picture is most often an address that ran out; asking again more often than this will not help.
const RELOAD_MS = 30000;
const DIMMED = 0.62;
const GUEST_PLACE = { x: 1.8, depth: 1 };

/**
 * @param {{
 *   layer: HTMLElement,
 *   host: any,
 *   view: Record<string, any>,
 *   loadPortrait?: (id: number, options: { refresh: boolean }) => Promise<any>,
 *   isNarrow: () => boolean,
 *   onChange: () => void,
 * }} options `host` is the sprite view of the chat's own character, `view` what a sprite view is made with;
 *   `onChange`: the guest has come or gone, so the other one has to move.
 */
export function createStageGuest({ layer, host, view, loadPortrait, isNarrow, onChange }) {
  const doc = layer.ownerDocument, { clock, now } = view;
  const place = doc.createElement('div');
  place.className = 'adv-sprite-guest';
  Object.assign(place.style, { position: 'absolute', inset: '0' });
  layer.insertBefore(place, layer.firstChild);
  /** @type {number | null} */
  let id = null;
  let name = '', revision = 0, loadedAt = -Infinity, destroyed = false;
  /** @type {'host' | 'guest' | ''} */
  let speaking = '';
  /** @type {any} */
  let model = null;
  /** @type {any} */
  let resolved = null;
  /** @type {any} */
  let leaving = null;
  const sprite = createSpriteView({ ...view, spriteLayer: place, fxLayer: place, faceSlot: doc.createElement('div'),
    onStatus: () => { if (id !== null && now() - loadedAt > RELOAD_MS) load(id, true); } });

  function light() {
    const alone = isNarrow();
    // Upright, each layer is centred on its own character; this one lies inside the other's.
    place.style.translate = alone
      ? `calc((${layer.style.getPropertyValue?.('--sprite-cx') || 1100} - ${place.style.getPropertyValue?.('--sprite-cx') || 1100}) * var(--u))` : '';
    host.setLight(!model || speaking !== 'guest' ? 1 : alone ? 0 : DIMMED);
    sprite.setLight(!model ? 0 : speaking === 'guest' ? 1 : alone ? 0 : speaking ? DIMMED : 1);
  }

  /** @param {any} line @param {Record<string, any>} [options] */
  function paint(line, options = {}) {
    if (!model) return;
    resolved = resolveSpriteState(model, resolved, { emotion: line.emotion, act: {} }, { costume: model.defaultCostume });
    if (resolved) sprite.apply(resolved, options).then(light);
  }

  async function load(/** @type {number} */ guest, refresh = false) {
    const mine = ++revision;
    loadedAt = now();
    try {
      const payload = await loadPortrait?.(guest, { refresh });
      if (destroyed || mine !== revision) return;
      model = normalizePortrait(payload);
    } catch {
      return; // The guest still speaks, only without a picture.
    }
    sprite.setModel(model, { preserveCurrent: refresh });
    sprite.setStaging(GUEST_PLACE, { instant: true });
    if (!refresh) { resolved = null; onChange(); }
    paint({ emotion: 'gentle' });
  }

  function gone() {
    if (leaving !== null) clock.clearTimeout(leaving);
    leaving = null;
    sprite.setModel(null);
  }

  return {
    /** Who is here now. @param {{ id: number, name: string } | null} guest @param {{ instant?: boolean }} [options] */
    set(guest, { instant = false } = {}) {
      name = guest?.name?.trim() || '';
      if (id === (guest?.id ?? null)) return;
      id = guest?.id ?? null;
      ++revision; model = null; resolved = null; speaking = '';
      light();
      if (leaving !== null || instant || id !== null) gone();
      else leaving = clock.setTimeout(gone, LEAVE_MS);
      onChange();
      if (id !== null) load(id);
    },
    /** The line on stage; null when nobody speaks. @param {any} line @param {Record<string, any>} [options] */
    show(line, options) {
      speaking = !line ? '' : name && line.act?.by === name ? 'guest' : 'host';
      if (speaking === 'guest') paint(line, options); else if (!line) sprite.suspend();
      light();
    },
    /** Whose mouth moves for a line, or null when they are not on stage. @param {string | undefined} by */
    mouth: by => (!by ? host : by === name && model ? sprite : null),
    /** Where the chat's own character stands while there are two. @param {{ x: number, depth: number }} at */
    beside: at => (model ? { x: -2 + Math.max(-1, Math.min(1, at.x)) * 0.3, depth: Math.min(at.depth, 2) } : at),
    light,
    setAnimationOptions: sprite.setAnimationOptions,
    stopLipSync: () => sprite.stopLipSync(),
    destroy() { destroyed = true; ++revision; if (leaving !== null) clock.clearTimeout(leaving); sprite.destroy(); place.remove(); },
  };
}
