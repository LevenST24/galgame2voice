// @ts-check
/**
 * line_edit.js - 「改台词」 on a character's line in 记录: other words for it, right where it stands.
 * The Japanese follows on the server, and the line is read again when a voice is there to read it.
 */

export const MAX_LINE_CHARS = 500;

/**
 * @param {any} msg
 * @param {any} line
 * @param {HTMLElement} textEl the line's words, which make room for the editor
 * @param {any} ctx
 */
export function createLineEditButton(msg, line, textEl, ctx) {
  const { doc, deps, state } = ctx;
  const { controller } = deps;
  if (!controller?.canEditLine?.(msg) || !line.zh?.trim()) return null;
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
  const input = doc.createElement('textarea');
  input.className = 'adv-player-textarea';
  input.rows = 2;
  input.maxLength = MAX_LINE_CHARS;
  input.setAttribute('aria-label', '修改这句台词');
  const close = () => {
    editor.remove();
    textEl.hidden = false;
    opener.disabled = false;
    opener.focus?.();
  };
  const save = async () => {
    const text = input.value.trim();
    if (saveBtn.disabled) return;
    if (!text) { input.focus?.(); return; }
    if (text === line.zh.trim()) { close(); return; }
    saveBtn.disabled = input.disabled = true;
    saveBtn.textContent = '正在改…';
    const sessionId = deps.getSession?.()?.id;
    ctx.stopReplay?.();
    const edited = await controller.editLine(msg, line.index, text);
    saveBtn.disabled = input.disabled = false;
    saveBtn.textContent = '改好了';
    if (!edited) return;
    deps.onLineEdited?.(msg.id, edited);
    if (state.destroyed || deps.getSession?.()?.id !== sessionId) return;
    ctx.rerender?.();
    // Without a voice to read it, the button offers to pick one; that is the player's to press.
    if (!deps.getRecoveryVoice?.(line)) return;
    const entry = ctx.assistantLineEntries?.get(`${msg.id}:${line.index}`);
    const read = entry?.querySelector?.('.adv-log-regenerate-btn');
    if (read && !read.hidden && !read.disabled) read.click();
  };
  input.onkeydown = (/** @type {KeyboardEvent} */ event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key !== 'Escape' && (event.key !== 'Enter' || event.shiftKey)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.key === 'Escape') close();
    else save();
  };
  const saveBtn = makeButton('改好了', 'adv-error-btn', save);
  editor.append(input, saveBtn, makeButton('取消', 'adv-error-btn', close));
  const opener = makeButton('改台词', 'adv-log-fork', () => {
    input.value = line.zh;
    textEl.hidden = true;
    textEl.parentNode?.insertBefore(editor, textEl);
    opener.disabled = true; // Hidden, it would put 「换个回答」 under a double click.
    input.focus?.();
  });
  opener.title = '这句说得不对？改成你想要的说法，日语和语音会跟着换，角色之后也按改过的记';
  return opener;
}
