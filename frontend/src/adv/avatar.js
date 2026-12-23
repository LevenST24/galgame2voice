// @ts-check
/**
 * avatar.js - Draws a character's head, cut out of their standing picture, into a round frame.
 * The frame shows the first letter of the name until the picture is there, and again if it fails.
 */

/**
 * @param {HTMLElement} frame a `.home-avatar`
 * @param {any} data from the portrait cache's `avatar()`
 * @param {string} initial
 */
export function drawAvatar(frame, data, initial) {
  const key = JSON.stringify(data);
  if (frame.dataset.art === key) return;
  const { rect, layers } = data;
  const images = layers.map(layer => {
    const image = frame.ownerDocument.createElement('img'); image.alt = ''; image.src = layer.file;
    const r = layer.rect || { x: 0, y: 0, width: layer.width, height: layer.height };
    const crop = data.crop || { left: 0, top: 0 };
    image.style.left = `${(r.x - crop.left - rect.x) / rect.width * 100}%`;
    image.style.top = `${(r.y - crop.top - rect.y) / rect.width * 100}%`;
    image.style.width = r.width ? `${r.width / rect.width * 100}%` : 'auto';
    image.style.height = r.height ? `${r.height / rect.width * 100}%` : 'auto';
    if (!r.width) { image.style.height = 'auto'; image.style.width = 'auto'; image.onload = () => { image.style.width = `${image.naturalWidth / rect.width * 100}%`; }; }
    image.style.opacity = String(layer.opacity ?? 1);
    image.onerror = () => { delete frame.dataset.art; frame.replaceChildren(); frame.textContent = initial; };
    return image;
  });
  frame.dataset.art = key; frame.textContent = ''; frame.replaceChildren(...images);
}

/** @type {WeakMap<Element, () => void>} */
const waiting = new WeakMap();
/** @type {IntersectionObserver | null} */
let observer = null;

/** Runs `load` once `frame` is on screen: a closed or long list asks for no pictures. */
function whenSeen(frame, load) {
  if (typeof globalThis.IntersectionObserver !== 'function') { load(); return; }
  observer ||= new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      observer?.unobserve(entry.target);
      waiting.get(entry.target)?.();
      waiting.delete(entry.target);
    }
  });
  waiting.set(frame, load);
  observer.observe(frame);
}

/**
 * The avatar of one row in the chat list. Passing the row's previous one keeps its picture while the list is redrawn.
 * @param {{ initial: string, who: string, previous?: HTMLElement | null, load: () => Promise<any> | any }} options
 */
export function createListAvatar({ initial, who, previous, load }) {
  const kept = previous?.dataset.who === who ? previous : null;
  const frame = kept || document.createElement('span');
  if (!kept) {
    frame.className = 'home-avatar';
    frame.setAttribute('aria-hidden', 'true');
    frame.dataset.who = who;
    frame.textContent = initial;
    Object.assign(frame.style, { width: '38px', height: '38px', borderWidth: '1px', fontSize: '15px' });
  }
  whenSeen(frame, () => Promise.resolve(load()).then(data => { if (data && frame.isConnected) drawAvatar(frame, data, initial); }).catch(() => {}));
  return frame;
}
