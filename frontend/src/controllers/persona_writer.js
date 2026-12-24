// @ts-check
/**
 * persona_writer.js - 「帮我写」 under a persona box: a few words in, a whole persona out. It only
 * fills the box; saving stays with the page the box is on.
 */
import { requestJson } from '../request.js';

// The server gives the model 90 s, and answers with the reason when that is not enough.
const TIMEOUT_MS = 105000;

/**
 * @param {{
 *   textarea: any,
 *   getName: () => string,
 *   showToast: (message: string, kind?: string) => void,
 *   doc?: any,
 *   request?: typeof requestJson,
 * }} options
 * @returns {{ element: any, destroy: () => void }}
 */
export function createPersonaWriter({ textarea, getName, showToast, doc = textarea.ownerDocument, request = requestJson }) {
  const row = doc.createElement('div');
  Object.assign(row.style, { display: 'flex', flexWrap: 'wrap', gap: '8px', marginTop: '8px' });
  const idea = doc.createElement('input');
  idea.type = 'text';
  idea.maxLength = 1000;
  idea.placeholder = '写几个词，例如：青梅竹马，毒舌但心软，开咖啡店';
  idea.setAttribute('aria-label', '想要什么样的角色');
  Object.assign(idea.style, { flex: '1 1 240px', width: 'auto', minWidth: '0' });
  const write = doc.createElement('button');
  write.type = 'button';
  write.className = 'btn ghost';
  const undo = doc.createElement('button');
  undo.type = 'button';
  undo.className = 'btn ghost';
  undo.textContent = '换回原来的';
  undo.hidden = true;
  row.append(idea, write, undo);

  let before = '';
  let written = '';
  let busy = false;
  let destroyed = false;

  function sync() {
    write.disabled = busy;
    write.textContent = busy ? '正在写…' : '帮我写';
    write.title = '让对话模型按这几个词写一份完整的人设；框里已有内容时会在它的基础上改';
  }

  /** @param {string} text */
  function put(text) {
    textarea.value = text;
    textarea.dispatchEvent(new Event('input', { bubbles: true }));
  }

  async function run() {
    if (busy) return;
    if (textarea.disabled) return showToast('请先在上面选择一个角色。', 'info');
    const current = textarea.value;
    if (!idea.value.trim() && !current.trim()) {
      showToast('先写几个词说说这个角色是什么样的人。', 'info');
      idea.focus?.();
      return;
    }
    const name = getName();
    busy = true; sync();
    let persona = '', problem = '';
    try {
      ({ persona } = await request('/api/characters/persona-draft', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, idea: idea.value.trim(), current }),
      }, { timeoutMs: TIMEOUT_MS }));
    } catch (error) {
      problem = /** @type {Error} */ (error).message;
    }
    busy = false; sync();
    if (destroyed) return;
    if (problem || !persona) return showToast(problem || '这次没写好，再点一次试试。', 'error');
    // Another character may have been picked, or the player went on writing.
    if (textarea.value !== current || getName() !== name) {
      return showToast('人设框里的内容已经变了，写好的没有放进去。', 'info');
    }
    before = current;
    written = persona;
    put(persona);
    textarea.rows = Math.max(textarea.rows || 0, 12); // A whole persona is meant to be read through.
    undo.hidden = !before.trim();
    showToast('写好了，看看哪里要改；保存后才会生效。', 'success');
  }

  const onUndo = () => { undo.hidden = true; if (textarea.value === written) put(before); };
  // Once edited or replaced by another character's, the old text no longer belongs here.
  const onInput = () => { if (textarea.value !== written) undo.hidden = true; };
  /** @param {any} e */
  const onKey = (e) => {
    if (e.key !== 'Enter' || e.isComposing) return;
    e.preventDefault();
    void run();
  };
  write.addEventListener('click', run);
  undo.addEventListener('click', onUndo);
  idea.addEventListener('keydown', onKey);
  textarea.addEventListener('input', onInput);
  sync();

  return {
    element: row,
    destroy() {
      destroyed = true;
      textarea.removeEventListener('input', onInput);
      row.remove();
    },
  };
}
