// @ts-check
// Whole-image portraits in the portrait dialog: one card for the default picture and one per emotion.
import { formatEmotionLabel } from './behavior_schema.js';
import { WIZARD_EMOTION_OPTIONS, validateImageFile } from './character_maker_helpers.js';
import { makeEl } from './portrait_tuner_ui.js';

/**
 * What each card shows, read from the portrait payload the stage uses.
 * @param {any} payload
 * @returns {{ emotion: string, label: string, src: string, own: boolean }[]}
 */
export function portraitCards(payload) {
  const sprites = payload?.sprites?.[payload?.default_costume] || {};
  const pools = payload?.expression_sets || {};
  /** @param {string} emotion */
  const top = (emotion) => (Array.isArray(pools[emotion]) ? pools[emotion] : [])
    .filter((/** @type {any} */ entry) => sprites[entry?.id])
    .sort((/** @type {any} */ a, /** @type {any} */ b) => (b.strength || 0) - (a.strength || 0))[0]?.id;
  const base = sprites.default ? 'default' : top('gentle') || Object.keys(sprites)[0];
  const cards = [{ emotion: '', label: '默认立绘', src: sprites[base]?.file || '', own: Boolean(base) }];
  for (const [emotion] of WIZARD_EMOTION_OPTIONS) {
    const face = top(emotion);
    const own = Boolean(face) && face !== base;
    cards.push({ emotion, label: formatEmotionLabel(emotion), src: own ? sprites[face].file : '', own });
  }
  return cards;
}

/**
 * @param {any} doc
 * @param {{
 *   payload: any,
 *   busy: string | null,
 *   onPick: (emotion: string, file: File) => void,
 *   onInvalid: (message: string) => void,
 * }} options `busy` is the emotion being uploaded ('' for the default picture), or null
 */
export function buildPortraitImages(doc, { payload, busy, onPick, onInvalid }) {
  const wrap = makeEl(doc, 'div', { attrs: { 'data-portrait-images': '' } });
  const hasDefault = Boolean(payload?.enabled);
  wrap.append(makeEl(doc, 'p', {
    className: 'field-tip',
    text: hasDefault
      ? '选好图片后马上保存并生效，换下来的旧图会从角色包里删掉。没有单独立绘的情绪显示默认立绘。支持 PNG、JPG、WebP，每张不超过 10 MiB。'
      : '这个角色还没有立绘。先选一张默认立绘，再给各种情绪配单独的立绘。支持 PNG、JPG、WebP，每张不超过 10 MiB。',
  }));
  const grid = makeEl(doc, 'div', {
    style: { display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(150px, 1fr))', gap: '12px', marginTop: '12px' },
  });
  for (const card of portraitCards(payload)) {
    const box = makeEl(doc, 'div', { className: 'rel-card', attrs: { 'data-portrait-card': card.emotion || 'default' } });
    const frame = makeEl(doc, 'div', {
      style: { height: '170px', display: 'flex', alignItems: 'center', justifyContent: 'center' },
    });
    if (card.src) {
      const img = makeEl(doc, 'img', { attrs: { alt: card.label }, style: { maxWidth: '100%', maxHeight: '100%', objectFit: 'contain' } });
      img.src = card.src;
      frame.append(img);
    } else {
      frame.append(makeEl(doc, 'span', { className: 'memory-panel-note', text: card.emotion ? '用默认立绘' : '还没有立绘' }));
    }
    const input = makeEl(doc, 'input', { attrs: { 'aria-label': `${card.label}的图片` } });
    input.type = 'file';
    input.accept = '.png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp';
    input.hidden = true;
    input.addEventListener('change', () => {
      const file = input.files?.[0];
      input.value = '';
      if (!file) return;
      const problem = validateImageFile(file, file.name, card.label);
      if (problem) onInvalid(problem);
      else onPick(card.emotion, file);
    });
    const uploading = busy === card.emotion;
    const button = makeEl(doc, 'button', {
      className: 'btn ghost',
      text: uploading ? '正在保存…' : (card.own ? '换一张' : '选择图片'),
      attrs: { type: 'button', 'data-portrait-pick': card.emotion || 'default', 'aria-label': `${card.label}：${card.own ? '换一张' : '选择图片'}` },
    });
    button.disabled = busy !== null || (!hasDefault && Boolean(card.emotion));
    button.addEventListener('click', () => input.click());
    box.append(makeEl(doc, 'strong', { text: card.label }), frame, button, input);
    grid.append(box);
  }
  wrap.append(grid);
  return wrap;
}
