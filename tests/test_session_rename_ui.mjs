import assert from 'node:assert/strict';
import test from 'node:test';
import { renameSession } from '../frontend/src/api.js';
import { createSessionRenamer, renamePersistedSession } from '../frontend/src/session_api.js';
import { renderSessionList } from '../frontend/src/ui.js';
import { Element, fakeDocument } from './helpers/adv_dom.mjs';

test('renameSession and renamePersistedSession send PATCH /api/chat/sessions/{id} with trimmed title', async (t) => {
  const calls = [];
  const prevFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return {
      ok: true,
      status: 200,
      async json() {
        return { id: 's 1', title: '新标题' };
      },
    };
  };
  t.after(() => { globalThis.fetch = prevFetch; });

  const r1 = await renameSession('s 1', '  新标题  ');
  assert.equal(r1.title, '新标题');
  assert.equal(calls[0].url, '/api/chat/sessions/s%201');
  assert.equal(calls[0].init.method, 'PATCH');
  assert.deepEqual(JSON.parse(calls[0].init.body), { title: '新标题' });

  const r2 = await renamePersistedSession('s 1', '  星海之约  ');
  assert.equal(r2.title, '新标题');
  assert.equal(calls[1].url, '/api/chat/sessions/s%201');
  assert.equal(calls[1].init.method, 'PATCH');
  assert.deepEqual(JSON.parse(calls[1].init.body), { title: '星海之约' });
});

test('renderSessionList inline rename commits on Enter, cancels on Escape, and ignores blank titles', (t) => {
  const doc = fakeDocument();
  const create = doc.createElement.bind(doc);
  const baseHtml = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
  const baseText = Object.getOwnPropertyDescriptor(Element.prototype, 'textContent');
  doc.createDocumentFragment = () => Object.assign(create('fragment'), { nodeType: 11 });
  doc.createElement = (tag) => {
    const el = create(tag);
    Object.defineProperty(el, 'innerHTML', {
      get: baseHtml.get,
      set(html) {
        baseHtml.set.call(el, html);
        const text = String(html);
        if (text.includes('si-del')) {
          const titleDiv = Object.assign(create('div'), { className: 'si-title' });
          Object.defineProperty(titleDiv, 'textContent', {
            get: baseText.get,
            set(val) {
              for (const child of [...titleDiv.children]) titleDiv.removeChild(child);
              baseText.set.call(titleDiv, val);
            },
          });
          el.append(
            titleDiv,
            Object.assign(create('div'), { className: 'si-preview' }),
            ...(text.includes('si-rename') ? [Object.assign(create('button'), { className: 'si-rename' })] : []),
            Object.assign(create('button'), { className: 'si-del' }),
          );
        }
      },
    });
    return el;
  };
  const prevDoc = globalThis.document;
  globalThis.document = doc;
  t.after(() => { globalThis.document = prevDoc; });

  const container = doc.createElement('div');
  const origAppend = container.appendChild.bind(container);
  container.appendChild = (node) => {
    if (node?.nodeType === 11) {
      for (const child of [...node.children]) origAppend(child);
      return node;
    }
    return origAppend(node);
  };
  doc.body.appendChild(container);
  const renamed = [];
  const selected = [];
  const sessions = [
    { id: 's1', title: '旧对话', updatedAt: Date.now(), messages: [] },
  ];

  renderSessionList(container, {
    sessions,
    activeId: 's1',
    onSelect: id => selected.push(id),
    onDelete: () => {},
    onRename: (id, title) => renamed.push({ id, title }),
  });

  const renameBtn = container.querySelector('.si-rename');
  assert.ok(renameBtn, 'expected .si-rename button');

  // Escape cancels without calling onRename
  renameBtn.click();
  let input = container.querySelector('.si-rename-input');
  assert.ok(input, 'expected inline rename input');
  assert.equal(input.value, '旧对话');
  input.value = '放弃修改';
  input.dispatchEvent({ type: 'keydown', key: 'Escape', preventDefault() {}, stopPropagation() {} });
  assert.equal(renamed.length, 0);
  assert.equal(container.querySelector('.si-title')?.textContent, '旧对话');

  // Blank title restores without calling onRename
  renameBtn.click();
  input = container.querySelector('.si-rename-input');
  input.value = '   ';
  input.dispatchEvent({ type: 'keydown', key: 'Enter', preventDefault() {}, stopPropagation() {} });
  assert.equal(renamed.length, 0);
  assert.equal(container.querySelector('.si-title')?.textContent, '旧对话');

  // Valid new title commits via onRename
  renameBtn.click();
  input = container.querySelector('.si-rename-input');
  input.value = '  樱花树下的回忆  ';
  input.dispatchEvent({ type: 'keydown', key: 'Enter', isComposing: true, preventDefault() {}, stopPropagation() {} });
  assert.equal(renamed.length, 0, 'IME composing Enter must not commit');
  input.dispatchEvent({ type: 'keydown', key: 'Enter', preventDefault() {}, stopPropagation() {} });
  assert.deepEqual(renamed, [{ id: 's1', title: '樱花树下的回忆' }]);
  assert.equal(selected.length, 0, 'renaming must not trigger session selection');
});

test('createSessionRenamer falls back to persistSession when PATCH returns 404', async (t) => {
  const prevFetch = globalThis.fetch;
  globalThis.fetch = async () => ({
    ok: false,
    status: 404,
    async json() { return { detail: 'Session not found' }; },
  });
  t.after(() => { globalThis.fetch = prevFetch; });

  const sess = { id: 's_local_only', title: '新对话', settings: {} };
  const persisted = [];
  const toasts = [];
  const rename = createSessionRenamer({
    getSession: (id) => (id === sess.id ? sess : null),
    saveState() {},
    onUpdated() {},
    onRevert() {},
    showToast: (msg, type) => toasts.push({ msg, type }),
    persistSession: async (s) => {
      persisted.push(s);
      return { id: s.id, title: s.title };
    },
  });

  const ok = await rename('s_local_only', '我的新标题');
  assert.equal(ok, true);
  assert.equal(sess.title, '我的新标题');
  assert.equal(persisted.length, 1);
  assert.equal(persisted[0].title, '我的新标题');
  assert.deepEqual(toasts, [{ msg: '已重命名为「我的新标题」', type: 'success' }]);
});
