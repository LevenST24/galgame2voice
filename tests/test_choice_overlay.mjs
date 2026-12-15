import assert from 'node:assert/strict';
import test from 'node:test';
import {
  MAX_CHOICE_TEXT_LENGTH,
  MAX_TURN_CHOICES,
  createChoiceOverlay,
  normalizeTurnChoices,
} from '../frontend/src/adv/choice_overlay.js';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { streamChat } from '../frontend/src/ai.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeClock, fakeDocument, microtasks } from './helpers/adv_dom.mjs';

test('normalizeTurnChoices enforces >=2 gate, trims, strips blanks, truncates <=80 chars, dedupes, and caps at 4', () => {
  assert.deepEqual(normalizeTurnChoices(null), []);
  assert.deepEqual(normalizeTurnChoices(undefined), []);
  assert.deepEqual(normalizeTurnChoices('not-array'), []);
  assert.deepEqual(normalizeTurnChoices([]), []);
  assert.deepEqual(normalizeTurnChoices(['只有一个选项']), []);
  assert.deepEqual(normalizeTurnChoices(['  ', 123, null, '唯一有效']), []);
  assert.deepEqual(normalizeTurnChoices(['重复项', '  重复项  ']), []);

  const longText = '很'.repeat(100);
  const normalized = normalizeTurnChoices([
    '  一起去海边  ',
    '',
    '去咖啡馆喝红茶',
    '一起去海边',
    longText,
    '回教室拿书包',
    '第五个应该被截断掉',
  ]);
  assert.equal(normalized.length, MAX_TURN_CHOICES);
  assert.deepEqual(normalized, [
    '一起去海边',
    '去咖啡馆喝红茶',
    '很'.repeat(MAX_CHOICE_TEXT_LENGTH),
    '回教室拿书包',
  ]);
});

test('createChoiceOverlay renders numbered Night-Glass buttons, handles click & 1..4 keys, and ignores typing targets', () => {
  const doc = fakeDocument();
  const stageEl = doc.createElement('div');
  doc.body.appendChild(stageEl);

  const selected = [];
  const overlay = createChoiceOverlay(stageEl, {
    onSelect: (text) => selected.push(text),
  });

  assert.equal(overlay.element, null, 'lazily creates DOM on first show');
  assert.equal(overlay.isVisible(), false);
  assert.equal(overlay.show(['单个选项']), false);
  assert.equal(overlay.element, null);

  assert.equal(overlay.show(['留在原地等她', '追上去叫住她', '发条消息问问']), true);
  const el = overlay.element;
  assert.ok(el);
  assert.equal(el.className, 'adv-choices');
  assert.equal(el.getAttribute('role'), 'group');
  assert.equal(el.getAttribute('aria-label'), '对话分支选项');
  assert.equal(el.hidden, false);
  assert.equal(overlay.isVisible(), true);

  const buttons = el.querySelectorAll('.adv-choice-btn');
  assert.equal(buttons.length, 3);
  assert.equal(buttons[0].textContent, '1. 留在原地等她');
  assert.equal(buttons[1].textContent, '2. 追上去叫住她');
  assert.equal(buttons[2].textContent, '3. 发条消息问问');

  // Clicking a choice clears overlay and fires onSelect with raw choice text
  buttons[1].click();
  assert.deepEqual(selected, ['追上去叫住她']);
  assert.equal(overlay.isVisible(), false);
  assert.equal(el.hidden, true);

  // Keyboard 1..4 selects when unfocused, ignored in input/textarea/contenteditable or out of range
  overlay.show(['继续聊天', '先休息一下']);
  const textarea = doc.createElement('textarea');
  const input = doc.createElement('input');
  const editable = doc.createElement('div');
  editable.isContentEditable = true;
  const ceAttr = doc.createElement('div');
  ceAttr.setAttribute('contenteditable', 'true');

  for (const typingTarget of [textarea, input, editable, ceAttr]) {
    const ev = { key: '1', target: typingTarget, prevented: false, preventDefault() { this.prevented = true; } };
    assert.equal(overlay.handleKey(ev), false);
    assert.equal(ev.prevented, false);
  }
  // Even when event.target is stageEl, focused activeElement <textarea> must block digit shortcuts
  const prevActive = doc.activeElement;
  doc.activeElement = textarea;
  const evFocused = { key: '1', target: stageEl, prevented: false, preventDefault() { this.prevented = true; } };
  assert.equal(overlay.handleKey(evFocused), false);
  assert.equal(evFocused.prevented, false);
  doc.activeElement = prevActive;
  assert.equal(overlay.handleKey({ key: '3', target: stageEl }), false, 'out-of-range digit ignored');
  assert.equal(overlay.handleKey({ key: '1', ctrlKey: true, target: stageEl }), false, 'modified digit ignored');
  assert.equal(overlay.handleKey({ key: '1', repeat: true, target: stageEl }), false, 'repeated digit ignored');

  const validKey = { key: '2', target: stageEl, prevented: false, preventDefault() { this.prevented = true; } };
  assert.equal(overlay.handleKey(validKey), true);
  assert.equal(validKey.prevented, true);
  assert.deepEqual(selected, ['追上去叫住她', '先休息一下']);
  assert.equal(overlay.isVisible(), false);

  // clear() & dispose()
  overlay.show(['选项A', '选项B']);
  overlay.clear();
  assert.equal(overlay.isVisible(), false);
  assert.equal(el.hidden, true);

  overlay.dispose();
  assert.equal(stageEl.children.length, 0);
  assert.equal(overlay.show(['选项C', '选项D']), false);
});

test('createChoiceOverlay tolerates null or minimal mock DOM without throwing', () => {
  const prevDoc = globalThis.document;
  globalThis.document = undefined;
  try {
    const selected = [];
    const overlay = createChoiceOverlay(null, { onSelect: (t) => selected.push(t) });
    assert.equal(overlay.show(['甲', '乙']), true);
    assert.equal(overlay.element, null);
    assert.equal(overlay.handleKey({ key: '1' }), true);
    assert.deepEqual(selected, ['甲']);
    overlay.clear();
    overlay.dispose();
  } finally {
    globalThis.document = prevDoc;
  }
});

test('streamChat forwards done.choices as meta.choices (array or null)', async () => {
  const makeSseFetch = (donePayload) => async () => {
    const bodyText = `event: done\ndata: ${JSON.stringify(donePayload)}\n\n`;
    const bytes = new TextEncoder().encode(bodyText);
    let sent = false;
    return {
      ok: true,
      status: 200,
      headers: { get: () => 'text/event-stream' },
      body: {
        getReader: () => ({
          read: async () => (sent ? { done: true, value: undefined } : (sent = true, { done: false, value: bytes })),
          cancel: async () => {},
        }),
      },
    };
  };

  let withChoices = null;
  await new Promise((resolve) => {
    streamChat({
      prompt: '去哪好？',
      sessionId: 's_choices',
      fetch: makeSseFetch({ content: '听你的。', choices: ['去海边', '去书店'] }),
      onEnd: (_text, meta) => { withChoices = meta; resolve(); },
    });
  });
  assert.deepEqual(withChoices.choices, ['去海边', '去书店']);

  let withoutChoices = null;
  await new Promise((resolve) => {
    streamChat({
      prompt: '晚安',
      sessionId: 's_choices',
      fetch: makeSseFetch({ content: '晚安。' }),
      onEnd: (_text, meta) => { withoutChoices = meta; resolve(); },
    });
  });
  assert.equal(withoutChoices.choices, null);
});

test('mountAdv shows turn choices once settled into input, sends on click/key, and clears on typing/stop/switch/home/demo', async (t) => {
  const setupStage = (demoMode = null) => {
    const doc = fakeDocument();
    const prevDoc = globalThis.document;
    globalThis.document = doc;
    t.after(() => { globalThis.document = prevDoc; });
    const clock = fakeClock();
    const listeners = new Map();
    const sent = [];
    const controller = {
      busy: false,
      on(type, fn) {
        if (!listeners.has(type)) listeners.set(type, new Set());
        listeners.get(type).add(fn);
        return () => listeners.get(type)?.delete(fn);
      },
      send(text) { sent.push(text); return true; },
      canRetry() { return false; },
      stop() {},
    };
    const emit = (type, event) => { for (const fn of [...(listeners.get(type) || [])]) fn(event); };
    const sessions = [
      { id: 's1', title: '会话1', settings: { ...DEFAULT_SESSION_SETTINGS, advTextIntervalMs: 0 }, messages: [] },
      { id: 's2', title: '会话2', settings: { ...DEFAULT_SESSION_SETTINGS, advTextIntervalMs: 0 }, messages: [] },
    ];
    let active = sessions[0];
    const root = doc.createElement('div');
    doc.body.appendChild(root);
    const app = mountAdv({ root }, {
      controller,
      audio: { playLine: async () => 'ended', stopLine() {} },
      clock,
      demoMode,
      getSession: () => active,
      voiceEnabled: () => false,
      getCharacter: () => ({ id: 1, name: '栞' }),
      raf: () => 1,
      cancelRaf() {},
      matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
      viewport: doc.createElement('div'),
    });
    t.after(() => app.unmount());
    return { app, doc, clock, emit, sent, sessions, setActive: (s) => { active = s; } };
  };

  const live = setupStage(null);

  // Full turn: turnstart -> line -> done(choices) -> advance into input -> choices appear
  live.emit('turnstart', {
    originId: 's1',
    userMessage: { id: 'u1', role: 'user', content: '接下来干嘛？' },
    assistantMessage: { id: 'a1', role: 'assistant', lines: [] },
  });
  live.emit('line', {
    messageId: 'a1',
    line: { index: 0, zh: '你想去哪里？', ja: 'どこ行く？', emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] } },
  });
  live.emit('done', {
    originId: 's1',
    message: { id: 'm1', role: 'assistant', content: '你想去哪里？' },
    meta: { choices: ['去海边看夕阳', '在咖啡馆坐会儿'] },
  });
  assert.equal(live.app.choiceOverlay.isVisible(), false, 'choices wait until player finishes reading the line');

  live.app.action('advance');
  await microtasks();
  assert.equal(live.app.player.state, 'input');
  assert.equal(live.app.choiceOverlay.isVisible(), true);

  // Clicking first choice sends it and clears choices
  live.app.stage.stage.querySelectorAll('.adv-choice-btn')[0].click();
  assert.deepEqual(live.sent, ['去海边看夕阳']);
  assert.equal(live.app.choiceOverlay.isVisible(), false);

  // Keyboard shortcut '2' on stage sends second choice when focus is outside textarea
  live.emit('done', {
    originId: 's1',
    message: { id: 'm2', role: 'assistant', content: '选一个吧' },
    meta: { choices: ['选项一', '选项二'] },
  });
  assert.equal(live.app.choiceOverlay.isVisible(), true);
  // Typing in textarea does not hijack digit or prematurely clear choices until sent
  live.app.textbox.inputElement.value = '自己打字';
  live.app.textbox.inputElement.dispatchEvent({ type: 'input' });
  assert.equal(live.app.choiceOverlay.isVisible(), true);
  // Sending clears choices
  live.app.textbox.inputElement.dispatchEvent({ type: 'keydown', key: 'Enter' });
  assert.equal(live.app.choiceOverlay.isVisible(), false);
  assert.deepEqual(live.sent, ['去海边看夕阳', '自己打字']);

  // Clear draft, emit done again, verify stage keydown '2' works when focus is outside textarea
  live.app.textbox.setDraft('');
  live.emit('done', {
    originId: 's1',
    message: { id: 'm3', role: 'assistant', content: '再选一个' },
    meta: { choices: ['左边', '右边'] },
  });
  assert.equal(live.app.choiceOverlay.isVisible(), true);
  live.doc.activeElement = live.app.textbox.inputElement;
  live.app.stage.stage.dispatchEvent({ type: 'keydown', key: '2' });
  assert.equal(live.app.choiceOverlay.isVisible(), true, 'focused textarea blocks stage keydown digit');
  live.doc.activeElement = live.app.stage.stage;
  live.app.stage.stage.dispatchEvent({ type: 'keydown', key: '2' });
  assert.deepEqual(live.sent, ['去海边看夕阳', '自己打字', '右边']);
  assert.equal(live.app.choiceOverlay.isVisible(), false);

  // Document-level keydown works when focus is on body (after textarea blur), yet stays blocked if textarea is focused
  live.emit('done', {
    originId: 's1',
    message: { id: 'm3b', role: 'assistant', content: '失焦按键测试' },
    meta: { choices: ['去天台', '留教室'] },
  });
  assert.equal(live.app.choiceOverlay.isVisible(), true);
  live.doc.activeElement = live.app.textbox.inputElement;
  live.doc.dispatchEvent({ type: 'keydown', key: '1', target: live.doc.body });
  assert.equal(live.app.choiceOverlay.isVisible(), true, 'focused textarea blocks document-level digit');
  live.doc.activeElement = live.doc.body;
  live.doc.dispatchEvent({ type: 'keydown', key: '1', target: live.doc.body });
  assert.deepEqual(live.sent, ['去海边看夕阳', '自己打字', '右边', '去天台']);
  assert.equal(live.app.choiceOverlay.isVisible(), false);

  // Truncated replies never display choices
  live.emit('done', {
    originId: 's1',
    message: { id: 'm_trunc', role: 'assistant', content: '被截断了' },
    meta: { truncated: true, choices: ['不该显示1', '不该显示2'] },
  });
  assert.equal(live.app.choiceOverlay.isVisible(), false);

  // Stop, session switch, and prepareHome immediately clear visible choices
  live.emit('done', {
    originId: 's1',
    message: { id: 'm4', role: 'assistant', content: '选吧' },
    meta: { choices: ['甲', '乙'] },
  });
  assert.equal(live.app.choiceOverlay.isVisible(), true);
  live.app.action('stop');
  assert.equal(live.app.choiceOverlay.isVisible(), false);

  live.emit('done', {
    originId: 's1',
    message: { id: 'm5', role: 'assistant', content: '选吧' },
    meta: { choices: ['丙', '丁'] },
  });
  assert.equal(live.app.choiceOverlay.isVisible(), true);
  live.setActive(live.sessions[1]);
  live.app.update();
  assert.equal(live.app.choiceOverlay.isVisible(), false);

  live.emit('done', {
    originId: 's2',
    message: { id: 'm6', role: 'assistant', content: '选吧' },
    meta: { choices: ['戊', '己'] },
  });
  assert.equal(live.app.choiceOverlay.isVisible(), true);
  live.app.prepareHome();
  assert.equal(live.app.choiceOverlay.isVisible(), false);

  // demoMode never displays choices
  const demo = setupStage({ onReplay() {}, onExit() {}, onImportCharacter() {} });
  demo.emit('done', {
    originId: 's1',
    message: { id: 'm_demo', role: 'assistant', content: '演示' },
    meta: { choices: ['演示选项1', '演示选项2'] },
  });
  assert.equal(demo.app.choiceOverlay.isVisible(), false);
  assert.equal(demo.app.stage.stage.querySelector('.adv-choices'), null);
});
