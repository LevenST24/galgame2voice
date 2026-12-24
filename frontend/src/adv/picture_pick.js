// @ts-check
/**
 * picture_pick.js - 「给对方看照片」: one picture, picked, pasted or dropped, that goes out with the next message.
 * It is made smaller here first, since photos from a phone are far larger than a model looks at.
 */
import { getConsoleToken } from '../auth.js';
import { requestJson } from '../request.js';

const LONGEST_SIDE = 1280;
const PICK_TITLE = '给对方看照片';
const REMOVE_TITLE = '去掉这张照片';
const ICON = '<svg viewBox="0 0 24 24" class="adv-icon"><path d="M21 19V5c0-1.1-.9-2-2-2H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2zM8.5 13.5l2.5 3 3.5-4.5 4.5 6H5l3.5-4.5z" fill="currentColor"/></svg>';
const REMOVE_ICON = '<svg viewBox="0 0 24 24" class="adv-icon"><path d="M19 6.4 17.6 5 12 10.6 6.4 5 5 6.4 10.6 12 5 17.6 6.4 19 12 13.4 17.6 19 19 17.6 13.4 12z" fill="currentColor"/></svg>';

// Stands above the button, where it covers neither the words nor the other buttons.
const PREVIEW_STYLE = 'position:absolute;left:0;bottom:calc(100% + var(--pic-y,10px));max-width:140px;height:96px;object-fit:cover;border-radius:8px;box-shadow:0 2px 12px #0008';

/** What is sent when the picture comes without a word. */
export const PICTURE_ONLY = '（给你看一张照片）';

/** Pictures fetched with the access token, by name; 记录 draws the same ones again and again. @type {Map<string, Promise<string>>} */
const fetched = new Map();

/** @param {string} name @param {string} url */
function fetchPicture(name, url) {
  const known = fetched.get(name);
  if (known) return known;
  const loading = fetch(url).then(async response => {
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return URL.createObjectURL(await response.blob());
  });
  fetched.set(name, loading);
  loading.catch(() => fetched.delete(name));
  return loading;
}

/**
 * Shows a stored picture. An <img> cannot send the access token another device needs, so there it is fetched first.
 * @param {HTMLImageElement} image
 * @param {string} name
 * @param {{ onGone?: () => void, link?: HTMLAnchorElement, folder?: 'pictures' | 'album' }} [options] `link` opens the picture on its own
 */
export function showStoredPicture(image, name, { onGone, link, folder = 'pictures' } = {}) {
  const url = `/audio/${folder}/${encodeURIComponent(name)}`;
  const use = (/** @type {string} */ address) => {
    image.src = address;
    if (link) link.href = address;
  };
  image.onerror = () => onGone?.();
  image.dataset.picture = name;
  if (!getConsoleToken()) return use(url);
  // The same <img> may have moved on to another picture by the time this one arrives.
  const current = () => image.dataset.picture === name;
  fetchPicture(name, url).then(address => { if (current()) use(address); }, () => { if (current()) onGone?.(); });
}

/** @param {File} file @returns {Promise<Blob>} */
async function shrinkPicture(file) {
  const source = await createImageBitmap(file);
  const scale = Math.min(1, LONGEST_SIDE / Math.max(source.width, source.height));
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(source.width * scale));
  canvas.height = Math.max(1, Math.round(source.height * scale));
  const context = /** @type {CanvasRenderingContext2D} */ (canvas.getContext('2d'));
  // JPEG has no transparency; without this a cut-out picture gets a black background.
  context.fillStyle = '#fff';
  context.fillRect(0, 0, canvas.width, canvas.height);
  context.drawImage(source, 0, 0, canvas.width, canvas.height);
  source.close();
  return new Promise((resolve, reject) => canvas.toBlob(
    blob => (blob ? resolve(blob) : reject(new Error('empty'))), 'image/jpeg', 0.85,
  ));
}

/** @param {DataTransfer | null | undefined} data @returns {File | undefined} */
const pictureIn = data => [...(data?.files || [])].find(file => file.type.startsWith('image/'));

/** Files dragged over the page, except onto a field that takes them itself. @param {DragEvent} event */
const dragsFiles = event => Boolean(event.dataTransfer?.types?.includes('Files'))
  && !/** @type {HTMLElement | null} */ (event.target)?.closest?.('input[type="file"]');

/**
 * @param {{
 *   listen: (target: any, type: string, handler: (event: any) => void) => void,
 *   onNotice: (message: string) => void,
 *   onChange: () => void,
 *   isOpen: () => boolean,
 *   isAway: () => boolean,
 *   shrink?: (file: File) => Promise<Blob>,
 *   request?: typeof requestJson,
 * }} options `isOpen`: the player can write now; `isAway`: the home page or a dialog is in front
 */
export function createPicturePick({ listen, onNotice, onChange, isOpen, isAway, shrink = shrinkPicture, request = requestJson }) {
  let name = '';
  let loading = false;
  let latest = 0;

  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'adv-player-mic-btn adv-player-picture-btn';
  button.style.position = 'relative';
  const input = document.createElement('input');
  input.type = 'file';
  input.accept = 'image/*';
  input.hidden = true;

  function show() {
    const title = name ? REMOVE_TITLE : PICK_TITLE;
    button.title = title;
    button.setAttribute('aria-label', title);
    button.innerHTML = name ? REMOVE_ICON : ICON;
    if (name) {
      const preview = document.createElement('img');
      preview.alt = '';
      preview.style.cssText = PREVIEW_STYLE;
      showStoredPicture(preview, name);
      button.appendChild(preview);
    }
    button.disabled = loading;
  }

  function clear() {
    latest += 1;
    name = '';
    loading = false;
    show();
  }

  /** @param {File} file */
  async function add(file) {
    const mine = ++latest;
    loading = true;
    show();
    let added = '', problem = '';
    try {
      const picture = await shrink(file).catch(() => null);
      if (picture) {
        ({ name: added } = await request('/api/chat/pictures', {
          method: 'POST', headers: { 'Content-Type': picture.type }, body: picture,
        }));
      } else {
        problem = '这张图片打不开，请换一张 JPG、PNG 或 WebP 图片。';
      }
    } catch (error) {
      problem = /** @type {Error} */ (error).message;
    }
    if (mine !== latest) return;
    loading = false;
    if (added) name = added;
    show();
    if (problem) onNotice(problem);
    else onChange();
  }

  listen(button, 'click', event => {
    event.stopPropagation();
    if (!name) return input.click();
    clear();
    onChange();
  });
  listen(input, 'click', event => event.stopPropagation());
  listen(input, 'change', () => {
    const file = input.files?.[0];
    // The same file can be picked again after it was taken off.
    input.value = '';
    if (file) add(file);
  });
  // Wherever a file is let go, the browser would otherwise open it and leave the chat.
  listen(document, 'dragover', event => { if (dragsFiles(event)) event.preventDefault(); });
  listen(document, 'drop', event => {
    if (event.defaultPrevented || !dragsFiles(event)) return;
    event.preventDefault();
    if (isAway()) return;
    // Windows names no type for some photos (HEIC); trying to open those says what to do instead.
    const file = pictureIn(event.dataTransfer) || event.dataTransfer.files[0];
    if (!isOpen()) onNotice('轮到你说话时，再把照片拖进来');
    else if (file) add(file);
  });

  show();
  return {
    button,
    input,
    clear,
    /** Takes a pasted picture. Text copied together with one (from Word, say) is pasted as text. */
    paste(/** @type {ClipboardEvent} */ event) {
      const file = pictureIn(event.clipboardData);
      if (!file || event.clipboardData?.getData('text/plain')) return false;
      event.preventDefault();
      add(file);
      return true;
    },
    get name() { return name; },
    get loading() { return loading; },
  };
}
