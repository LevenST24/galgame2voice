// @ts-check
/**
 * stage_picture.js - The picture the player has just shown, standing on the stage while the character talks about it.
 */
import { showStoredPicture } from './picture_pick.js';

const CARD_STYLE = 'position:absolute;top:calc(130 * var(--u));left:calc(60 * var(--u));padding:max(4px, calc(10 * var(--u)));'
  + 'border:0;border-radius:4px;background:#fff;box-shadow:0 4px 24px #0009;transform:rotate(-2deg);cursor:pointer';
// Small enough on a phone to stay clear of the character's face.
const PICTURE_STYLE = 'display:block;max-width:min(calc(420 * var(--u)), 36vmin);max-height:min(calc(420 * var(--u)), 36vmin)';

/**
 * @param {HTMLElement} root
 * @param {{ onDismiss: () => void }} options
 */
export function createStagePicture(root, { onDismiss }) {
  const card = document.createElement('button');
  card.type = 'button';
  card.className = 'adv-stage-picture';
  card.title = '收起照片';
  card.setAttribute('aria-label', '收起照片');
  card.style.cssText = CARD_STYLE;
  const image = document.createElement('img');
  image.alt = '';
  image.style.cssText = PICTURE_STYLE;
  card.appendChild(image);

  const hide = () => card.remove();
  card.onclick = event => {
    event.stopPropagation();
    hide();
    onDismiss();
  };

  /** @param {string | null | undefined} name nothing puts the last picture away */
  return function show(name) {
    hide();
    if (!name) return;
    showStoredPicture(image, name, { onGone: hide });
    root.appendChild(card);
  };
}
