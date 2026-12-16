import assert from 'node:assert/strict';
import test from 'node:test';

import { connectionMessage, getErrorMessage } from '../frontend/src/request.js';
import {
  needsModelSettings,
  needsSessionSettings,
  showToast,
  voiceErrorGuidance,
} from '../frontend/src/ui.js';
import {
  MAX_NOTICES_PER_TURN,
  collectTurnStageNotices,
  createStageNotice,
} from '../frontend/src/adv/stage_notice.js';

function createClassList(el) {
  const set = new Set();
  const syncFromClassName = () => {
    set.clear();
    for (const part of String(el._className || '').split(/\s+/).filter(Boolean)) set.add(part);
  };
  return {
    add(...names) {
      syncFromClassName();
      for (const n of names) set.add(n);
      el._className = [...set].join(' ');
    },
    remove(...names) {
      syncFromClassName();
      for (const n of names) set.delete(n);
      el._className = [...set].join(' ');
    },
    contains(name) {
      syncFromClassName();
      return set.has(name);
    },
  };
}

function createFakeElement(tagName, ownerDocument) {
  const listeners = new Map();
  const el = {
    tagName: String(tagName).toUpperCase(),
    ownerDocument,
    _className: '',
    get className() {
      return this._className;
    },
    set className(v) {
      this._className = String(v || '');
    },
    dataset: {},
    children: [],
    parentNode: null,
    hidden: false,
    textContent: '',
    type: '',
    attributes: new Map(),
    setAttribute(k, v) {
      this.attributes.set(k, String(v));
    },
    getAttribute(k) {
      return this.attributes.get(k) ?? null;
    },
    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    append(...nodes) {
      for (const n of nodes) this.appendChild(n);
    },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    click() {
      for (const fn of listeners.get('click') || []) {
        fn({ stopPropagation() {} });
      }
    },
    querySelectorAll(selector) {
      if (selector === '.toast') {
        return this.children.filter((c) => c.classList.contains('toast'));
      }
      return [];
    },
  };
  el.classList = createClassList(el);
  return el;
}

function createFakeDocument() {
  const doc = {
    toastRoot: null,
    createElement(tag) {
      return createFakeElement(tag, doc);
    },
    getElementById(id) {
      return id === 'toastRoot' ? doc.toastRoot : null;
    },
  };
  doc.toastRoot = createFakeElement('div', doc);
  return doc;
}

test('getErrorMessage normalizes Chinese messages, validation arrays, and HTTP status fallbacks', () => {
  assert.equal(getErrorMessage({ detail: '模型密钥无效' }), '模型密钥无效');
  assert.equal(getErrorMessage({ error: { message: '服务暂不可用' } }), '服务暂不可用');
  assert.equal(
    getErrorMessage({ detail: [{ loc: ['body', 'prompt'], type: 'string_too_long' }] }),
    '单次发送内容不能超过 4000 字，请删减后再发送。',
  );
  assert.equal(
    getErrorMessage({ detail: [{ loc: ['body', 'prompt'], type: 'string_too_short' }] }),
    '请输入要发送的对话内容。',
  );
  assert.equal(
    getErrorMessage({ detail: [{ loc: ['body', 'temperature'], type: 'less_than_equal' }] }),
    '配置不完整或数值超出范围，请检查填写内容后重新保存。',
  );
  assert.equal(
    getErrorMessage({}, 'HTTP 401'),
    '需要访问令牌，请在弹出的验证窗口中输入启动目录 data/.console_token 中的令牌。',
  );
  assert.equal(getErrorMessage({}, '自定义失败'), '自定义失败');
});

test('connectionMessage distinguishes timeout, local network error, and remote device', () => {
  const prevLocation = globalThis.location;
  try {
    globalThis.location = { hostname: 'localhost' };
    assert.equal(connectionMessage({ code: 'REQUEST_TIMEOUT', message: '请求超时' }), '请求超时');
    assert.match(connectionMessage(new TypeError('Failed to fetch')), /启动\.bat/);

    globalThis.location = { hostname: '192.168.1.50' };
    assert.match(connectionMessage(new TypeError('Failed to fetch')), /Wi-Fi/);
    assert.equal(connectionMessage(new Error('发生未知错误')), '发生未知错误');
    assert.equal(connectionMessage(new Error('socket hang up')), '连接中断，请检查服务与网络后再试。');
  } finally {
    globalThis.location = prevLocation;
  }
});

test('showToast deduplicates active messages, caps visible toasts, and handles action click', () => {
  const prevDoc = globalThis.document;
  const doc = createFakeDocument();
  globalThis.document = doc;
  try {
    showToast('第一条提示', 'info');
    showToast('第一条提示', 'info');
    assert.equal(doc.toastRoot.children.length, 1);

    let acted = false;
    showToast('需要处理', 'error', {
      actionLabel: '去设置',
      onAction: () => { acted = true; },
    });
    assert.equal(doc.toastRoot.children.length, 2);

    // Adding a 3rd toast drops the non-action toast first, keeping the action toast.
    showToast('第三条提示', 'info');
    assert.equal(doc.toastRoot.children.length, 2);
    const actionToast = doc.toastRoot.children.find((el) => el.classList.contains('toast-with-action'));
    assert.ok(actionToast);
    const btn = actionToast.children.find((c) => c.className === 'toast-action-btn');
    assert.ok(btn);
    btn.click();
    assert.equal(acted, true);
    assert.equal(doc.toastRoot.children.length, 1);
  } finally {
    globalThis.document = prevDoc;
  }
});

test('voiceErrorGuidance, needsSessionSettings, and needsModelSettings classify diagnostic codes', () => {
  assert.deepEqual(voiceErrorGuidance('语音服务未启动'), { page: 'inference', actionLabel: '去语音服务' });
  assert.deepEqual(voiceErrorGuidance('请先在角色与会话选择音色'), { page: 'session', actionLabel: '去选择角色' });
  assert.deepEqual(voiceErrorGuidance('语音服务运行状态异常'), { page: 'dashboard', actionLabel: '检查运行状态' });

  assert.equal(needsSessionSettings('CONTEXT_LENGTH_EXCEEDED'), true);
  assert.equal(needsSessionSettings('MAX_TOKENS_TOO_LARGE'), true);
  assert.equal(needsSessionSettings('UNKNOWN_CODE'), false);

  assert.equal(needsModelSettings(null, 'VOICE_PROFILE_MISSING'), false);
  assert.equal(needsModelSettings(null, 'TURN_UNAVAILABLE'), false);
  assert.equal(needsModelSettings(null, 'PROVIDER_RATE_LIMIT'), false);
  assert.equal(needsModelSettings(null, 'INVALID_API_KEY'), true);
});

test('collectTurnStageNotices and createStageNotice queue and display turn notices', () => {
  const notices = collectTurnStageNotices({
    affection: {
      level_up: true,
      level: 3,
      level_name: '心意相通',
      new_milestones: [{ title: '初次约会' }, { title: '初次约会' }],
      easter_egg: { title: '深夜彩蛋' },
    },
    storyEvent: { title: '新的篇章' },
  });
  assert.equal(notices.length, 4);
  assert.equal(MAX_NOTICES_PER_TURN, 6);
  assert.deepEqual(notices[0], { kind: 'level_up', badge: '好感提升', title: 'Lv.3 心意相通' });

  const doc = createFakeDocument();
  const stageEl = createFakeElement('div', doc);
  const timers = [];
  const clock = {
    setTimeout(fn, ms) {
      const id = timers.length + 1;
      timers.push({ id, fn, ms, cleared: false });
      return id;
    },
    clearTimeout(id) {
      const t = timers.find((item) => item.id === id);
      if (t) t.cleared = true;
    },
  };

  const controller = createStageNotice(stageEl, { durationMs: 1000, clock });
  controller.enqueue(notices.slice(0, 2));
  assert.equal(stageEl.children.length, 1);
  const pill = stageEl.children[0];
  assert.equal(pill.hidden, false);
  assert.equal(pill.children[0].textContent, '好感提升');
  assert.equal(pill.children[1].textContent, 'Lv.3 心意相通');

  // Advance timer to show second notice.
  timers[0].fn();
  assert.equal(pill.children[0].textContent, '解锁里程碑');
  assert.equal(pill.children[1].textContent, '初次约会');

  // Advance timer to hide pill when queue is empty.
  timers[1].fn();
  assert.equal(pill.hidden, true);
  controller.dispose();
});
