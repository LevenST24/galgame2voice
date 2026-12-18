import assert from 'node:assert/strict';
import test from 'node:test';
import { createDemoController, DEMO_SCRIPT_URL, startOfflineDemo } from '../frontend/src/adv/demo_runner.js';

function createMinimalDoc() {
  const listeners = new Map();
  const makeNode = (tag) => {
    const nodeListeners = new Map();
    const attrs = new Map();
    const children = [];
    const node = {
      tagName: tag.toUpperCase(),
      id: '',
      className: '',
      hidden: false,
      disabled: false,
      tabIndex: 0,
      textContent: '',
      innerHTML: '',
      value: '',
      src: '',
      style: { setProperty() {}, removeProperty() {} },
      dataset: {},
      children,
      isConnected: true,
      parentNode: null,
      classList: {
        add() {},
        remove() {},
        toggle() { return false; },
        contains() { return false; },
      },
      setAttribute(k, v) { attrs.set(k, String(v)); if (k === 'hidden') node.hidden = true; },
      getAttribute(k) { return attrs.get(k) ?? null; },
      removeAttribute(k) { attrs.delete(k); if (k === 'hidden') node.hidden = false; },
      appendChild(c) { c.parentNode = node; children.push(c); return c; },
      replaceChildren(...ns) { children.length = 0; children.push(...ns); },
      remove() {
        if (!node.parentNode) return;
        const i = node.parentNode.children.indexOf(node);
        if (i >= 0) node.parentNode.children.splice(i, 1);
        node.parentNode = null;
      },
      contains(t) { return t === node || children.some((c) => c.contains(t)); },
      querySelectorAll() { return []; },
      querySelector() { return null; },
      addEventListener(t, fn) {
        if (!nodeListeners.has(t)) nodeListeners.set(t, new Set());
        nodeListeners.get(t).add(fn);
      },
      removeEventListener(t, fn) { nodeListeners.get(t)?.delete(fn); },
      focus() {},
    };
    return node;
  };
  const body = makeNode('body');
  const doc = {
    body,
    activeElement: null,
    visibilityState: 'visible',
    createElement: (tag) => makeNode(tag),
    addEventListener(t, fn) {
      if (!listeners.has(t)) listeners.set(t, new Set());
      listeners.get(t).add(fn);
    },
    removeEventListener(t, fn) { listeners.get(t)?.delete(fn); },
    dispatch(t, ev) {
      for (const fn of [...(listeners.get(t) || [])]) fn(ev);
    },
  };
  return doc;
}

test('createDemoController emits events, clones lines, handles stop mid-run and listener errors', () => {
  const session = { id: 'demo_session', messages: [{ id: 'old' }] };
  const ctrl = createDemoController(
    {
      lines: [
        { text: 'first', audio: { status: 'ready', chunks: ['a.wav'] } },
        { index: 7, text: 'second' },
      ],
    },
    { session, now: () => 12345 },
  );

  assert.equal(ctrl.busy, false);
  assert.equal(ctrl.send(), false);
  assert.equal(ctrl.canRetry(), false);
  assert.equal(ctrl.retry(), undefined);

  const events = [];
  const offLine = ctrl.on('line', (e) => events.push(['line', e.line.index, e.line.text]));
  ctrl.on('line_audio', (e) => events.push(['audio', e.line, e.status, e.chunks]));
  ctrl.on('turnstart', () => events.push(['turnstart']));
  ctrl.on('text_complete', () => events.push(['text_complete']));
  ctrl.on('done', () => events.push(['done']));
  // Throwing listener should not break subsequent listeners.
  ctrl.on('turnstart', () => { throw new Error('boom'); });

  const origErr = console.error;
  console.error = () => {};
  try {
    ctrl.start();
  } finally {
    console.error = origErr;
  }

  assert.equal(session.messages.length, 1);
  assert.equal(session.messages[0].ts, 12345);
  assert.deepEqual(events, [
    ['turnstart'],
    ['line', 0, 'first'],
    ['audio', 0, 'ready', ['a.wav']],
    ['line', 7, 'second'],
    ['audio', 7, 'skipped', []],
    ['text_complete'],
    ['done'],
  ]);

  // Unsubscribe and stop() mid-flight.
  offLine();
  events.length = 0;
  ctrl.on('line_audio', () => { ctrl.stop(); });
  ctrl.start();
  assert.equal(events.some((e) => e[0] === 'done'), false);
});

test('startOfflineDemo aborts fetch on early stop and reports fetch HTTP/network errors', async () => {
  const doc = createMinimalDoc();
  let abortedSignal = null;
  let beforeStartCalled = 0;
  let stopLineCalls = 0;
  let ensureCtxCalls = 0;

  const baseAudio = {
    onError: () => {},
    stopLine: () => { stopLineCalls += 1; },
    ensureContext: () => { ensureCtxCalls += 1; },
  };

  // Case 1: stop() before fetch resolves aborts fetch and cleans up created #demoRoot.
  const demo1 = startOfflineDemo({
    documentObj: doc,
    audio: baseAudio,
    onBeforeStart: () => { beforeStartCalled += 1; },
    fetchImpl: (url, opts) => {
      assert.equal(url, DEMO_SCRIPT_URL);
      abortedSignal = opts.signal;
      return new Promise(() => {}); // never resolves
    },
  });
  assert.equal(stopLineCalls, 1);
  assert.equal(ensureCtxCalls, 1);
  assert.equal(beforeStartCalled, 1);
  assert.equal(doc.body.children.length, 1);
  assert.equal(doc.body.children[0].id, 'demoRoot');

  demo1.stop();
  assert.equal(demo1.active, false);
  assert.equal(abortedSignal.aborted, true);
  assert.equal(doc.body.children.length, 0);

  // Case 2: HTTP error calls onError and onExit.
  const errors = [];
  let exited = 0;
  const demo2 = startOfflineDemo({
    documentObj: doc,
    audio: baseAudio,
    fetchImpl: async () => ({ ok: false, status: 503 }),
    onError: (msg) => errors.push(msg),
    onExit: () => { exited += 1; },
  });
  const adv2 = await demo2.ready;
  assert.equal(adv2, null);
  assert.equal(errors.length, 1);
  assert.equal(exited, 1);
  assert.equal(demo2.active, false);
});

test('startOfflineDemo wraps audio.onError once, handles Escape, and restores focus on exit', async () => {
  const doc = createMinimalDoc();
  const root = doc.createElement('div');
  const trigger = doc.createElement('button');
  let triggerFocused = 0;
  trigger.focus = () => { triggerFocused += 1; };

  const origOnError = () => {};
  const baseAudio = {
    onError: origOnError,
    stopLine: () => {},
    ensureContext: () => {},
    playLine: async () => 'ok',
  };
  const notices = [];
  let exits = 0;

  const demo = startOfflineDemo({
    root,
    documentObj: doc,
    audio: baseAudio,
    triggerElement: trigger,
    auto: false,
    script: {
      character: { id: 'c1', name: 'Test', work: 'w1' },
      lines: [{ text: 'hello' }],
    },
    onError: (m) => notices.push(m),
    onExit: () => { exits += 1; },
  });

  // audio.onError wrapper formats blocked vs generic and fires only once.
  baseAudio.onError(new Error('浏览器限制'));
  baseAudio.onError(new Error('other'));
  assert.equal(notices.length, 1);
  assert.match(notices[0], /浏览器/);

  // Ignored Escape events (repeat, defaultPrevented, composing, keyCode 229).
  doc.dispatch('keydown', { key: 'Escape', repeat: true, preventDefault() {} });
  doc.dispatch('keydown', { key: 'Escape', defaultPrevented: true, preventDefault() {} });
  doc.dispatch('keydown', { key: 'Escape', isComposing: true, preventDefault() {} });
  doc.dispatch('keydown', { key: 'Escape', keyCode: 229, preventDefault() {} });
  assert.equal(demo.active, true);

  // Real Escape exits demo, restores baseAudio.onError, and focuses triggerElement.
  let prevented = false;
  doc.dispatch('keydown', { key: 'Escape', preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(demo.active, false);
  assert.equal(exits, 1);
  assert.equal(baseAudio.onError, origOnError);
  assert.equal(triggerFocused, 1);
  await demo.ready;
});
