// @ts-check
/**
 * redo_wish.js - 「提个要求」 on the last reply in 记录: asks for another answer to the same message,
 * with a word on how it should be. The wish goes along with that one request and is stored nowhere.
 */

export const MAX_WISH_CHARS = 200;
export const WISHES = ['说短一点', '多说几句', '温柔一点', '更像平时的样子'];

/**
 * @param {any} msg
 * @param {HTMLElement} textWrap where the reply's text stands; the wish is written under it
 * @param {any} ctx
 */
export function createRedoWishButton(msg, textWrap, { doc, deps, state }) {
  const { controller } = deps;
  if (!controller?.canRedo?.(msg)) return null;
  const makeButton = (/** @type {string} */ label, /** @type {string} */ className, /** @type {() => void} */ run) => {
    const button = doc.createElement('button');
    button.type = 'button';
    button.className = className;
    button.textContent = label;
    button.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); if (!state.destroyed) run(); };
    return button;
  };
  const editor = doc.createElement('div');
  editor.className = 'adv-log-edit';
  if (editor.style) editor.style.marginTop = '8px';
  const input = doc.createElement('textarea');
  input.className = 'adv-player-textarea';
  input.rows = 2;
  input.maxLength = MAX_WISH_CHARS;
  input.placeholder = '想要什么样的回答？例如：别急着答应，先逗我一下';
  input.setAttribute('aria-label', '对新回答的要求');
  const close = () => {
    editor.remove();
    opener.hidden = false;
    opener.focus?.();
  };
  const ask = (/** @type {string} */ wish) => {
    if (!wish.trim()) input.focus?.();
    else if (controller.redo(msg, wish.trim())) deps.onClose?.();
  };
  input.onkeydown = (/** @type {KeyboardEvent} */ event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key !== 'Escape' && (event.key !== 'Enter' || event.shiftKey)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.key === 'Escape') close();
    else ask(input.value);
  };
  editor.append(
    input,
    ...WISHES.map(wish => makeButton(wish, 'adv-error-btn', () => ask(wish))),
    makeButton('重新回答', 'adv-error-btn', () => ask(input.value)),
    makeButton('取消', 'adv-error-btn', close),
  );
  const opener = makeButton('提个要求', 'adv-log-fork', () => {
    textWrap.appendChild(editor);
    opener.hidden = true;
    input.focus?.();
  });
  opener.title = '说说想要什么样的回答，让角色照着重新回答这一句';
  return opener;
}
