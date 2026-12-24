// @ts-check
/**
 * stage_photo.js - 「留影」: saves what is on the stage (place, character, the line being said) as a
 * picture, without the buttons around it. Drawn from the elements on screen, so it always matches them.
 */
import { requestJson } from '../request.js';
import { voiceFilename } from './voice_file.js';

const LONG_EDGE = 1920;
const SHADOW = 'rgba(0, 0, 0, .9)';

/** The colours and places of a computed gradient. Browsers leave out a 0% at the start and a 100% at the end. @param {string} list */
function colourStops(list) {
  return [...list.matchAll(/(rgba?\([^)]*\))(?:\s+(-?[\d.]+)(?:%|px))?/g)]
    .map(([, colour, at], index) => /** @type {[number, string]} */ (
      [Math.min(1, Math.max(0, at === undefined ? Math.min(index, 1) : Number(at) / 100)), colour]));
}

/**
 * Paints the gradients of a computed background-image, the last one first as a browser does. Knows the two
 * kinds the stage uses: top to bottom, and a circle reaching to the farthest corner.
 * @param {any} ctx @param {string} css @param {{ x: number, y: number, width: number, height: number }} box
 */
export function paintGradients(ctx, css, { x, y, width, height }) {
  for (const layer of css.split(/,\s*(?=(?:linear|radial)-gradient\()/).reverse()) {
    const circle = /circle at ([\d.]+)% ([\d.]+)%/.exec(layer);
    const stops = colourStops(layer);
    if (!stops.length) continue;
    let gradient;
    if (circle) {
      const cx = width * Number(circle[1]) / 100, cy = height * Number(circle[2]) / 100;
      const radius = Math.hypot(Math.max(cx, width - cx), Math.max(cy, height - cy));
      gradient = ctx.createRadialGradient(x + cx, y + cy, 0, x + cx, y + cy, radius);
    } else gradient = ctx.createLinearGradient(0, y, 0, y + height);
    for (const [at, colour] of stops) gradient.addColorStop(at, colour);
    ctx.fillStyle = gradient;
    ctx.fillRect(x, y, width, height);
  }
}

/** Where a picture that fills the box (object-fit: cover, centred) is cut. @param {any} image @param {{ width: number, height: number }} box */
export function coverCrop(image, { width, height }) {
  const scale = Math.max(width / image.naturalWidth, height / image.naturalHeight);
  const w = width / scale, h = height / scale;
  return [(image.naturalWidth - w) / 2, (image.naturalHeight - h) / 2, w, h];
}

/** Card art and photos fade out at the sides and the top, as sprite_edges.js does on the stage. @param {any} ctx @param {any} box */
function softenEdges(ctx, { x, y, width, height }) {
  ctx.globalCompositeOperation = 'destination-in';
  const sides = ctx.createLinearGradient(x, 0, x + width, 0);
  for (const [at, alpha] of [[0, 0], [0.2, 1], [0.8, 1], [1, 0]]) sides.addColorStop(at, `rgba(0, 0, 0, ${alpha})`);
  const top = ctx.createLinearGradient(0, y, 0, y + height * 0.12);
  top.addColorStop(0, 'rgba(0, 0, 0, 0)'); top.addColorStop(1, '#000');
  for (const fill of [sides, top]) { ctx.fillStyle = fill; ctx.fillRect(x, y, width, height); }
}

/** @param {any} image */
const ready = image => Boolean(image?.getAttribute?.('src')) && image.naturalWidth > 0;

/**
 * @param {HTMLElement} stage
 * @param {{ words?: boolean }} [options] `words`: with the line being said.
 * @returns {HTMLCanvasElement}
 */
export function drawStage(stage, { words: withWords = true } = {}) {
  const doc = stage.ownerDocument, view = /** @type {Window} */ (doc.defaultView);
  const frame = stage.getBoundingClientRect();
  const scale = Math.max(1, LONG_EDGE / Math.max(frame.width, frame.height));
  const style = (/** @type {Element} */ el) => view.getComputedStyle(el);
  const box = (/** @type {Element} */ el) => {
    const rect = el.getBoundingClientRect();
    return { x: rect.left - frame.left, y: rect.top - frame.top, width: rect.width, height: rect.height };
  };
  const sheet = () => {
    const canvas = doc.createElement('canvas');
    canvas.width = Math.round(frame.width * scale); canvas.height = Math.round(frame.height * scale);
    const ctx = /** @type {CanvasRenderingContext2D} */ (canvas.getContext('2d'));
    ctx.imageSmoothingQuality = 'high';
    ctx.scale(scale, scale);
    return { canvas, ctx };
  };
  const { canvas, ctx } = sheet();
  const whole = { x: 0, y: 0, width: frame.width, height: frame.height };
  ctx.fillStyle = '#050d1a';
  ctx.fillRect(0, 0, frame.width, frame.height);

  const place = /** @type {any} */ (stage.querySelector('.adv-bg-image.is-visible'));
  const sky = stage.querySelector('.adv-bg-sky');
  if (ready(place)) {
    const [sx, sy, sw, sh] = coverCrop(place, whole);
    ctx.drawImage(place, sx, sy, sw, sh, 0, 0, frame.width, frame.height);
  } else if (sky) paintGradients(ctx, style(sky).backgroundImage, whole);

  /** The picture that is staying, not the one fading out under it. @param {Element | null} buffer */
  const paintCharacter = buffer => {
    if (!buffer) return;
    const layered = buffer.classList.contains('adv-layer-buffer');
    const images = /** @type {HTMLImageElement[]} */ (layered ? [...buffer.children] : [buffer])
      .filter(image => ready(image) && (!layered || image.style.visibility !== 'hidden'))
      .sort((a, b) => Number(a.style.zIndex) - Number(b.style.zIndex));
    const own = sheet(), area = box(buffer);
    if (layered) { own.ctx.beginPath(); own.ctx.rect(area.x, area.y, area.width, area.height); own.ctx.clip(); }
    for (const image of images) {
      const at = box(image);
      own.ctx.globalAlpha = layered ? Number(image.style.opacity || 1) : 1;
      own.ctx.drawImage(image, at.x, at.y, at.width, at.height);
    }
    own.ctx.globalAlpha = 1;
    if (/** @type {HTMLElement} */ (buffer).style.maskImage) softenEdges(own.ctx, area);
    ctx.drawImage(own.canvas, 0, 0, frame.width, frame.height);
  };
  for (const buffer of stage.querySelectorAll('.adv-sprite-buffer.is-visible')) {
    if (/** @type {HTMLElement | null} */ (buffer.parentElement)?.style.opacity !== '0') paintCharacter(buffer);
  }

  const weather = /** @type {any} */ (stage.querySelector('.adv-weather'));
  if (weather?.width) ctx.drawImage(weather, 0, 0, frame.width, frame.height);

  // While the player types, the picture is of the character alone.
  const speech = stage.querySelector('.adv-speech-view');
  const words = stage.querySelector('.adv-primary-text');
  if (!withWords || !speech || speech.classList.contains('is-hidden') || !words?.textContent) return canvas;
  const band = stage.querySelector('.adv-band');
  if (band) paintGradients(ctx, style(band).backgroundImage, box(band));
  const face = stage.querySelector('.adv-face-slot:not(.is-hidden) .adv-face-buffer.is-visible');
  if (face) paintCharacter(face);
  const bar = stage.querySelector('.adv-text-column');
  if (bar) {
    const mark = view.getComputedStyle(bar, '::before'), at = box(bar);
    ctx.fillStyle = mark.backgroundColor;
    ctx.fillRect(at.x + parseFloat(mark.left), at.y + parseFloat(mark.top), parseFloat(mark.width), parseFloat(mark.height));
  }
  ctx.textBaseline = 'middle';
  for (const el of stage.querySelectorAll('.adv-name-bracket, .adv-name-text, .adv-primary-text, .adv-subtitle-text')) {
    const type = style(el), node = el.firstChild;
    if (node?.nodeType !== 3 || type.display === 'none' || el.closest('.is-hidden')) continue;
    const range = doc.createRange();
    ctx.font = `${type.fontWeight} ${type.fontSize} ${type.fontFamily}`;
    ctx.fillStyle = type.color;
    ctx.shadowColor = SHADOW; ctx.shadowBlur = 8 * scale; ctx.shadowOffsetY = 2 * scale;
    // One character at a time, each where the browser put it: that keeps the spacing and the line breaks.
    let at = 0;
    for (const character of node.textContent || '') {
      range.setStart(node, at); range.setEnd(node, at += character.length);
      const rect = range.getBoundingClientRect();
      if (rect.width) ctx.fillText(character, rect.left - frame.left, rect.top - frame.top + rect.height / 2);
    }
  }
  return canvas;
}

/** @param {HTMLElement} stage */
export function photoFilename(stage) {
  const said = (/** @type {string} */ selector) => stage.querySelector(selector)?.textContent || '';
  const speaking = !stage.querySelector('.adv-speech-view')?.classList.contains('is-hidden');
  const now = new Date(), two = (/** @type {number} */ n) => String(n).padStart(2, '0');
  return voiceFilename({
    character_name: speaking ? said('.adv-name-text') : '留影',
    zh: speaking && said('.adv-primary-text').replace(/[「」『』]/g, '')
      || `${now.getFullYear()}-${two(now.getMonth() + 1)}-${two(now.getDate())} ${two(now.getHours())}${two(now.getMinutes())}${two(now.getSeconds())}`,
    audio_url: '.png',
  });
}

/**
 * Safari on a phone puts a download among the files; its share sheet can put it among the photos.
 * @param {any} view
 */
const isApplePhone = view => /iPad|iPhone|iPod/.test(view.navigator?.userAgent || '')
  || (/Macintosh/.test(view.navigator?.userAgent || '') && view.navigator.maxTouchPoints > 1);

/**
 * @param {HTMLElement} stage
 * @param {{ onToast: (message: string, kind?: string) => void, draw?: (stage: HTMLElement) => HTMLCanvasElement,
 *   keep?: (photo: Blob) => Promise<any> }} options `keep` puts a copy in 「相册」
 */
export async function takeStagePhoto(stage, { onToast, draw = drawStage, keep = photo => requestJson('/api/album', { method: 'POST', body: photo }) }) {
  const doc = stage.ownerDocument, view = /** @type {any} */ (doc.defaultView);
  try {
    const canvas = draw(stage);
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
    if (!blob) throw new Error('empty picture');
    const name = photoFilename(stage);
    const kept = new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.9)).then(keep)
      .then(() => true, error => { console.warn('The photo is not in the album:', error); return false; });
    if (isApplePhone(view)) {
      const files = [new view.File([blob], name, { type: 'image/png' })];
      if (view.navigator.canShare?.({ files })) { await view.navigator.share({ files }); return; }
    }
    const url = view.URL.createObjectURL(blob);
    const link = doc.createElement('a');
    link.href = url; link.download = name;
    doc.body.appendChild(link);
    link.click();
    link.remove();
    view.setTimeout(() => view.URL.revokeObjectURL(url), 30000);
    onToast(await kept ? '这一幕已存成图片，「记录」的相册里也有一张' : '这一幕已存成图片', 'success');
  } catch (error) {
    if (/** @type {any} */ (error)?.name === 'AbortError') return; // The share sheet was closed.
    onToast('这一幕没有存成图片，请再试一次', 'error');
  }
}
