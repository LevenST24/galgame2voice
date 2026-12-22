import assert from 'node:assert/strict';
import test from 'node:test';
import { collectTurnStageNotices, createStageNotice, MAX_NOTICES_PER_TURN } from '../frontend/src/adv/stage_notice.js';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { streamChat } from '../frontend/src/ai.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, fakeClock, microtasks } from './helpers/adv_dom.mjs';

test('collectTurnStageNotices extracts ordered, deduplicated notices capped at 6 per turn', () => {
  assert.deepEqual(collectTurnStageNotices(null), []);
  assert.deepEqual(collectTurnStageNotices({}), []);
  assert.deepEqual(collectTurnStageNotices({ affection: { level: 2, level_up: false, new_milestones: [], easter_egg: null } }), []);

  const notices = collectTurnStageNotices({
    affection: {
      level: 3,
      level_name: '亲近',
      score: 120,
      level_up: true,
      new_milestones: [
        { id: 'ms_1', title: '初次同行', level: 2 },
        { id: 'ms_dup', title: '初次同行', level: 2 },
        { id: 'ms_blank', title: '   ', level: 3 },
        { id: 'ms_2', title: '雨夜伞下', level: 3 },
      ],
      easter_egg: { id: 'egg_1', title: '红茶暗号' },
    },
    storyEvent: { id: 'ev_1', title: '夕阳告白' },
  });

  assert.deepEqual(notices, [
    { kind: 'level_up', badge: '好感提升', title: 'Lv.3 亲近' },
    { kind: 'milestone', badge: '解锁里程碑', title: '初次同行' },
    { kind: 'milestone', badge: '解锁里程碑', title: '雨夜伞下' },
    { kind: 'easter_egg', badge: '触发彩蛋', title: '红茶暗号' },
    { kind: 'story_event', badge: '剧情事件', title: '夕阳告白' },
  ]);

  // level_up without level_name falls back to Lv.<n>
  assert.deepEqual(
    collectTurnStageNotices({ affection: { level: 2, level_up: true } }),
    [{ kind: 'level_up', badge: '好感提升', title: 'Lv.2' }],
  );

  // Same title with different kinds is preserved; total is capped at MAX_NOTICES_PER_TURN (6)
  const capped = collectTurnStageNotices({
    affection: {
      level: 5,
      level_name: '羁绊',
      level_up: true,
      new_milestones: [1, 2, 3, 4, 5, 6].map((n) => ({ id: `m${n}`, title: `里程碑${n}`, level: 5 })),
      easter_egg: { id: 'egg', title: '不应溢出' },
    },
    storyEvent: { id: 'ev', title: '也不应溢出' },
  });
  assert.equal(capped.length, MAX_NOTICES_PER_TURN);
  assert.equal(capped[0].kind, 'level_up');
  assert.equal(capped.at(-1).title, '里程碑5');
});

test('createStageNotice lazily mounts an accessible pill, cycles queue on timers, and clears/disposes cleanly', () => {
  const doc = fakeDocument();
  const stageEl = doc.createElement('div');
  doc.body.appendChild(stageEl);
  const clock = fakeClock();

  const notice = createStageNotice(stageEl, { durationMs: 3600, clock });
  assert.equal(notice.element, null, 'does not mount DOM before first notice');
  notice.enqueue([]);
  assert.equal(notice.element, null);

  notice.enqueue([
    { kind: 'level_up', badge: '好感提升', title: 'Lv.2 熟络' },
    { kind: 'story_event', badge: '剧情事件', title: '海边夕阳' },
  ]);

  const el = notice.element;
  assert.ok(el, 'lazily created notice pill');
  assert.equal(el.className, 'adv-stage-notice');
  assert.equal(el.getAttribute('role'), 'status');
  assert.equal(el.getAttribute('aria-live'), 'polite');
  assert.equal(el.hidden, false);
  assert.equal(el.dataset.kind, 'level_up');
  assert.equal(el.children[0].textContent, '好感提升');
  assert.equal(el.children[1].textContent, 'Lv.2 熟络');
  assert.equal(notice.pending, 1);

  // Advance to next queued notice
  clock.tick(3600);
  assert.equal(el.hidden, false);
  assert.equal(el.dataset.kind, 'story_event');
  assert.equal(el.children[0].textContent, '剧情事件');
  assert.equal(el.children[1].textContent, '海边夕阳');
  assert.equal(notice.pending, 0);

  // Advance past second notice -> auto-hides
  clock.tick(3600);
  assert.equal(el.hidden, true);
  assert.equal(notice.current, null);

  // clear() cancels timers and hides immediately
  notice.enqueue([
    { kind: 'milestone', badge: '解锁里程碑', title: '深夜茶话' },
    { kind: 'easter_egg', badge: '触发彩蛋', title: '秘密口令' },
  ]);
  assert.equal(el.hidden, false);
  assert.equal(clock.timers.size, 1);
  notice.clear();
  assert.equal(el.hidden, true);
  assert.equal(notice.pending, 0);
  assert.equal(clock.timers.size, 0);

  // dispose() removes element and ignores future notices
  notice.dispose();
  assert.equal(stageEl.children.length, 0);
  notice.enqueue([{ kind: 'story_event', badge: '剧情事件', title: '销毁后忽略' }]);
  assert.equal(notice.element, null);
  assert.equal(clock.timers.size, 0);
});

test('createStageNotice tolerates null or minimal mock stage elements without throwing', () => {
  const clock = fakeClock();
  const prevDoc = globalThis.document;
  globalThis.document = undefined;
  try {
    const nullNotice = createStageNotice(null, { durationMs: 1000, clock });
    nullNotice.enqueue([{ kind: 'story_event', badge: '剧情事件', title: '无 DOM 事件' }]);
    assert.equal(nullNotice.current?.title, '无 DOM 事件');
    clock.tick(1000);
    assert.equal(nullNotice.current, null);
    nullNotice.dispose();

    const minimalStage = /** @type {any} */ ({});
    const minNotice = createStageNotice(minimalStage, { durationMs: 1000, clock });
    minNotice.enqueue([{ kind: 'milestone', badge: '解锁里程碑', title: '极简节点' }]);
    assert.equal(minNotice.element, null);
    minNotice.clear();
    minNotice.dispose();
  } finally {
    globalThis.document = prevDoc;
  }
});

test('streamChat forwards done.story_event as meta.storyEvent alongside affection', async () => {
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

  let receivedMeta = null;
  await new Promise((resolve) => {
    streamChat({
      prompt: '你好',
      sessionId: 's_notice',
      fetch: makeSseFetch({
        content: '你好呀',
        affection: { level: 2, level_name: '熟络', score: 35, level_up: true, new_milestones: [{ id: 'm1', title: '相识', level: 2 }] },
        story_event: { id: 'ev_rain', title: '雨夜谈心' },
      }),
      onEnd: (_text, meta) => { receivedMeta = meta; resolve(); },
    });
  });
  assert.deepEqual(receivedMeta.storyEvent, { id: 'ev_rain', title: '雨夜谈心' });
  assert.equal(receivedMeta.affection.level_up, true);
  assert.deepEqual(receivedMeta.affection.new_milestones, [{ id: 'm1', title: '相识', level: 2 }]);

  let omittedMeta = null;
  await new Promise((resolve) => {
    streamChat({
      prompt: '再见',
      sessionId: 's_notice',
      fetch: makeSseFetch({ content: '再见' }),
      onEnd: (_text, meta) => { omittedMeta = meta; resolve(); },
    });
  });
  assert.equal(omittedMeta.storyEvent, null);
});

test('mountAdv displays stage notices on done, skips in demoMode, and clears on session switch/home/unmount', async (t) => {
  const setupStage = (demoMode = null) => {
    const doc = fakeDocument();
    const prevDoc = globalThis.document;
    globalThis.document = doc;
    t.after(() => { globalThis.document = prevDoc; });
    const clock = fakeClock();
    const listeners = new Map();
    const controller = {
      busy: false,
      on(type, fn) {
        if (!listeners.has(type)) listeners.set(type, new Set());
        listeners.get(type).add(fn);
        return () => listeners.get(type)?.delete(fn);
      },
      send() { return true; },
      stop() {},
    };
    const emit = (type, event) => { for (const fn of [...(listeners.get(type) || [])]) fn(event); };
    const sessions = [
      { id: 's1', title: '会话1', settings: { ...DEFAULT_SESSION_SETTINGS }, messages: [] },
      { id: 's2', title: '会话2', settings: { ...DEFAULT_SESSION_SETTINGS }, messages: [] },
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
    return { app, clock, emit, sessions, setActive: (s) => { active = s; } };
  };

  const live = setupStage(null);
  live.emit('done', {
    originId: 's1',
    message: { id: 'm1', role: 'assistant', content: '嗨' },
    meta: {
      affection: { level: 3, level_name: '亲近', score: 80, level_up: true, new_milestones: [{ id: 'ms1', title: '海风之约', level: 3 }] },
      storyEvent: { id: 'ev1', title: '黄昏重逢' },
    },
  });
  await microtasks();
  const pill = live.app.stage.stage.querySelector('.adv-stage-notice');
  assert.ok(pill);
  assert.equal(pill.hidden, false);
  assert.equal(pill.children[0].textContent, '好感提升');
  assert.equal(pill.children[1].textContent, 'Lv.3 亲近');

  // Switching session clears active & queued notices immediately
  live.setActive(live.sessions[1]);
  live.app.update();
  assert.equal(pill.hidden, true);
  assert.equal(live.app.stageNotice.pending, 0);

  // prepareHome() also clears notices
  live.emit('done', {
    originId: 's2',
    message: { id: 'm2', role: 'assistant', content: '好' },
    meta: { storyEvent: { id: 'ev2', title: '新剧情' } },
  });
  assert.equal(pill.hidden, false);
  live.app.prepareHome();
  assert.equal(pill.hidden, true);

  // demoMode never triggers stage notices
  const demo = setupStage({ onReplay() {}, onExit() {}, onImportCharacter() {} });
  demo.emit('done', {
    originId: 's1',
    message: { id: 'm_demo', role: 'assistant', content: '演示' },
    meta: { affection: { level: 2, level_up: true }, storyEvent: { id: 'ev_d', title: '不应显示' } },
  });
  assert.equal(demo.app.stage.stage.querySelector('.adv-stage-notice'), null);
});

test('what the character will remember is announced once each, and only as text', () => {
  assert.deepEqual(collectTurnStageNotices({ remembered: ['宠物：叫年糕', ' 宠物：叫年糕 ', '', 3] }),
    [{ kind: 'memory', badge: '记住了', title: '宠物：叫年糕' }]);
  assert.deepEqual(collectTurnStageNotices({ remembered: null }), []);
});
