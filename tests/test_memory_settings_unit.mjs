import test from 'node:test';
import assert from 'node:assert/strict';

function createClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...names) => names.forEach((n) => set.add(n)),
    remove: (...names) => names.forEach((n) => set.delete(n)),
    toggle: (name, force) => {
      if (force === undefined) {
        if (set.has(name)) set.delete(name);
        else set.add(name);
        return set.has(name);
      }
      if (force) set.add(name);
      else set.delete(name);
      return Boolean(force);
    },
    contains: (name) => set.has(name),
  };
}

function createElement(tagName = 'div') {
  const listeners = new Map();
  const attrs = new Map();
  const el = {
    tagName: tagName.toUpperCase(),
    className: '',
    classList: createClassList(),
    dataset: {},
    style: {},
    children: [],
    textContent: '',
    value: '',
    disabled: false,
    type: '',
    maxLength: 0,
    set innerHTML(val) {
      this._innerHTML = val;
      if (val === '') this.children = [];
    },
    get innerHTML() {
      return this._innerHTML || '';
    },
    append(...nodes) {
      for (const n of nodes) this.children.push(n);
    },
    appendChild(node) {
      this.children.push(node);
      return node;
    },
    setAttribute(k, v) {
      attrs.set(k, String(v));
    },
    getAttribute(k) {
      return attrs.has(k) ? attrs.get(k) : null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(evt) {
      const list = listeners.get(evt.type) || [];
      for (const fn of list) fn(evt);
    },
    focus() {
      el.focused = true;
    },
    select() {},
  };
  return el;
}

function installDomGlobals() {
  const prevDoc = globalThis.document;
  const prevFetch = globalThis.fetch;
  globalThis.document = {
    createElement: (tag) => createElement(tag),
  };
  return () => {
    globalThis.document = prevDoc;
    globalThis.fetch = prevFetch;
  };
}

function createMemoryDom() {
  return {
    gMemoryTitle: createElement('h4'),
    gMemoryNote: createElement('p'),
    gMemoryError: createElement('div'),
    gMemoryList: createElement('div'),
  };
}

function createCoordinator(toasts = []) {
  return {
    getActiveSession: () => ({
      id: 'sess-1',
      settings: { voiceProfileId: 'char-9' },
    }),
    showToast: (msg, type) => toasts.push({ msg, type }),
  };
}

const {
  EMPTY_MEMORY_MESSAGE,
  resolveMemoryLayer,
  createMemorySettingsController,
} = await import('../frontend/src/controllers/memory_settings.js');

test('resolveMemoryLayer resolves explicit layer, category, fact_key prefix, and default', () => {
  assert.equal(resolveMemoryLayer({ layer: ' Relationship ' }), 'relationship');
  assert.equal(resolveMemoryLayer({ layer: 'unknown', category: 'nickname' }), 'profile');
  assert.equal(resolveMemoryLayer({ category: 'bond' }), 'relationship');
  assert.equal(resolveMemoryLayer({ category: 'event' }), 'shared_event');
  assert.equal(resolveMemoryLayer({ category: 'todo' }), 'promise');
  assert.equal(resolveMemoryLayer({ category: 'mood' }), 'emotional');
  assert.equal(resolveMemoryLayer({ fact_key: 'promise_beach' }), 'promise');
  assert.equal(resolveMemoryLayer({ fact_key: 'shared_event_trip' }), 'shared_event');
  assert.equal(resolveMemoryLayer({ fact_key: 'emotional_rain' }), 'emotional');
  assert.equal(resolveMemoryLayer({ fact_key: 'bond_trust' }), 'relationship');
  assert.equal(resolveMemoryLayer(null), 'profile');
  assert.equal(resolveMemoryLayer({}), 'profile');
});

test('MemorySettingsController.load renders empty state and relationship card', async () => {
  const restore = installDomGlobals();
  try {
    globalThis.fetch = async (url) => {
      if (String(url).includes('/api/characters/memories')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            character_id: 'char-9',
            character_name: '小柔',
            memories: [],
          }),
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          affection: { level: 3, stage_name: '默契', progress_percent: 140, next_level_score: null },
          milestones: [{ level: 1, title: '初遇', unlocked: true }],
          promises: { active: 1, fulfilled: 2 },
        }),
      };
    };

    const dom = createMemoryDom();
    const ctrl = createMemorySettingsController(dom, createCoordinator());
    await ctrl.load();

    assert.equal(dom.gMemoryTitle.textContent, '小柔记住的事');
    assert.equal(ctrl.characterId, 'char-9');
    assert.equal(dom.gMemoryList.children.length, 2);
    assert.equal(dom.gMemoryList.children[0].className, 'rel-card');
    assert.equal(dom.gMemoryList.children[1].textContent, EMPTY_MEMORY_MESSAGE);
  } finally {
    restore();
  }
});

test('MemorySettingsController.load sets error on failure and ignores stale revisions', async () => {
  const restore = installDomGlobals();
  try {
    let rejectFirst;
    let callCount = 0;
    globalThis.fetch = () => {
      callCount += 1;
      if (callCount <= 2) {
        return new Promise((_, reject) => {
          rejectFirst = reject;
        });
      }
      return Promise.resolve({
        ok: false,
        status: 500,
        headers: { get: () => 'application/json' },
        json: async () => ({ detail: 'server boom' }),
      });
    };

    const dom = createMemoryDom();
    const ctrl = createMemorySettingsController(dom, createCoordinator());

    const firstLoad = ctrl.load();
    ctrl.cancelLoad();
    rejectFirst(new Error('late error'));
    await firstLoad;
    assert.equal(dom.gMemoryError.textContent, '');

    await ctrl.load();
    assert.ok(dom.gMemoryError.textContent.length > 0);
    assert.equal(dom.gMemoryError.classList.contains('hidden'), false);
  } finally {
    restore();
  }
});

test('MemorySettingsController._saveEdit validates empty, max length, unchanged, success, and 404', async () => {
  const restore = installDomGlobals();
  try {
    const toasts = [];
    const dom = createMemoryDom();
    const ctrl = createMemorySettingsController(dom, createCoordinator(toasts));
    ctrl.characterId = 'char-1';
    ctrl.sessionId = 'sess-1';
    const item = { id: 10, fact_key: 'k', fact_value: '旧内容', layer: 'profile' };
    ctrl.memories = [item];

    const input = createElement('input');
    const saveBtn = createElement('button');
    const cancelBtn = createElement('button');

    // Empty input
    input.value = '   ';
    await ctrl._saveEdit(item, input, saveBtn, cancelBtn);
    assert.equal(dom.gMemoryError.textContent, '记忆内容不能为空');

    // Too long (> 200 chars)
    input.value = 'a'.repeat(201);
    await ctrl._saveEdit(item, input, saveBtn, cancelBtn);
    assert.match(dom.gMemoryError.textContent, /最多 200 字/);

    // Unchanged
    input.value = '旧内容';
    await ctrl._saveEdit(item, input, saveBtn, cancelBtn);
    assert.equal(ctrl.editingId, null);

    // Success
    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      json: async () => ({ fact_value: '新内容' }),
    });
    input.value = '新内容';
    await ctrl._saveEdit(item, input, saveBtn, cancelBtn);
    assert.equal(item.fact_value, '新内容');
    assert.equal(toasts.at(-1)?.msg, '已更新这条记忆');

    // 404 triggers reload
    let reloaded = false;
    ctrl.load = async () => {
      reloaded = true;
    };
    globalThis.fetch = async () => ({
      ok: false,
      status: 404,
      headers: { get: () => 'application/json' },
      json: async () => ({ detail: 'not found' }),
    });
    input.value = '再改一次';
    saveBtn.disabled = false;
    await ctrl._saveEdit(item, input, saveBtn, cancelBtn);
    assert.equal(reloaded, true);
    assert.equal(toasts.at(-1)?.type, 'info');
  } finally {
    restore();
  }
});

test('MemorySettingsController._togglePromise and _deleteMemory update promise summary and handle errors', async () => {
  const restore = installDomGlobals();
  try {
    const toasts = [];
    const dom = createMemoryDom();
    const ctrl = createMemorySettingsController(dom, createCoordinator(toasts));
    ctrl.characterId = 'char-1';
    ctrl.relationship = { promises: { active: 2, fulfilled: 1 } };
    const item = { id: 22, fact_key: 'promise_walk', fact_value: '一起散步', layer: 'promise', fulfilled: false };
    ctrl.memories = [item];

    const toggleBtn = createElement('button');
    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      json: async () => ({ fulfilled: true }),
    });
    await ctrl._togglePromise(item, toggleBtn);
    assert.equal(item.fulfilled, true);
    assert.deepEqual(ctrl.relationship.promises, { active: 1, fulfilled: 2 });
    assert.equal(toasts.at(-1)?.msg, '已标记约定完成');

    const delBtn = createElement('button');
    globalThis.fetch = async () => ({
      ok: false,
      status: 500,
      headers: { get: () => 'application/json' },
      json: async () => ({ detail: 'delete failed' }),
    });
    await ctrl._deleteMemory(item, delBtn, ctrl.memories);
    assert.ok(dom.gMemoryError.textContent.length > 0);
    assert.equal(ctrl.memories.length, 1);

    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      json: async () => ({ ok: true }),
    });
    await ctrl._deleteMemory(item, delBtn, ctrl.memories);
    assert.equal(ctrl.memories.length, 0);
    assert.deepEqual(ctrl.relationship.promises, { active: 1, fulfilled: 1 });
  } finally {
    restore();
  }
});
