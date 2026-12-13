import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createLinePlayer, DEFAULT_SETTINGS } from '../frontend/src/adv/line_player.js';
import { countGraphemes, countAutoGraphemes } from '../frontend/src/adv/graphemes.js';

// Advances time by ms first, then fires every due timer (earliest first, ties by creation order).
function createFakeClock() {
  let currentTime = 0;
  let nextTimerId = 1;
  const timers = new Map();
  return {
    now: () => currentTime,
    setTimeout(fn, ms) { const id = nextTimerId++; timers.set(id, { fn, dueTime: currentTime + Math.max(0, ms) }); return id; },
    clearTimeout(id) { timers.delete(id); },
    tick(ms) {
      currentTime += ms;
      for (;;) {
        let earliest = null;
        for (const [id, t] of timers) {
          if (t.dueTime <= currentTime && (!earliest || t.dueTime < earliest.dueTime)) earliest = { id, ...t };
        }
        if (!earliest) break;
        timers.delete(earliest.id);
        earliest.fn();
      }
    },
    get activeTimerCount() { return timers.size; },
    get pendingDueTimes() { return [...timers.values()].map(t => t.dueTime); },
  };
}

function createFakeVoice() {
  const calls = [];
  const pending = [];
  return {
    calls, pending,
    play(lineIndex, chunks) {
      calls.push({ type: 'play', lineIndex, chunks });
      let resolve;
      const promise = new Promise(r => { resolve = r; });
      pending.push({ lineIndex, chunks, resolve, promise });
      return promise;
    },
    stop(options) {
      calls.push({ type: 'stop', options });
      while (pending.length > 0) pending.shift().resolve('interrupted');
    },
    resolveLast(result = 'ended') { pending.shift()?.resolve(result); },
  };
}

function createRecordingRender() {
  const calls = [];
  const render = { calls };
  for (const name of ['thinking', 'activate', 'reveal', 'completeReveal', 'glyph', 'enterInput', 'showError', 'logOnly']) {
    render[name] = (...args) => calls.push([name, ...args]);
  }
  return render;
}

function setup(options = {}) {
  const clock = createFakeClock();
  const voice = createFakeVoice();
  const render = createRecordingRender();
  const events = [];
  const player = createLinePlayer({ clock, voice, render, ...options });
  for (const ev of ['state', 'activate', 'logged', 'input']) player.on(ev, (...args) => events.push([ev, ...args]));
  return { clock, voice, render, player, events };
}

const sampleLine0 = { index: 0, zh: '你好，世界！', ja: 'こんにちは、世界！', emotion: 'gentle', act: {} };
const sampleLine1 = { index: 1, zh: '今天天气真好。', ja: 'いい天気ですね。', emotion: 'happy', act: {} };
const READY = { status: 'ready', chunks: [{ audio_url: '/a.wav' }] };
const SKIPPED = { status: 'skipped' };
const stops = (voice) => voice.calls.filter(c => c.type === 'stop').length;
const flushMicrotasks = () => new Promise(r => setImmediate(r));

// Starts turn, sets audio for line 0 (when given) and pushes the lines in order.
function play(player, turn, audio0, lines = [sampleLine0]) {
  player.startTurn(turn);
  if (audio0) player.setLineAudio(turn, 0, audio0);
  for (const line of lines) player.pushLine(turn, line);
}

test('settle retains undisplayed hidden queue until unhide activates it', () => {
  const player = createLinePlayer({ clock: createFakeClock(), settings: { voiceEnabled: false, revealMsPerGrapheme: 0 } });
  player.startTurn('hidden'); player.hide();
  player.pushLine('hidden', { index: 0, zh: '等我', ja: '', act: {} }); player.settle('hidden', { ok: true });
  assert.equal(player.state, 'waiting_line'); assert.equal(player.currentIndex, null);
  player.unhide(); assert.equal(player.currentIndex, 0);
});

test('named pause reasons cannot resume one another', () => {
  const player = createLinePlayer({ clock: createFakeClock() }); player.startTurn('paused');
  player.suspend('overlay'); player.suspend('dialog'); player.resume('overlay');
  assert.equal(player.state, 'suspended'); player.resume('dialog'); assert.equal(player.state, 'waiting_line');
});

test('grapheme counting: emoji, combining marks, decorative marks, and fallback', () => {
  for (const text of ['👍🏽', '👨‍👩‍👧‍👦', 'é']) assert.equal(countGraphemes(text), 1);
  assert.equal(countGraphemes('👍🏽', { useSegmenter: false }), 2);
  assert.equal(countGraphemes('é', { useSegmenter: false }), 2);

  const originalSegmenter = Intl.Segmenter;
  try {
    delete Intl.Segmenter;
    assert.equal(countGraphemes('👍🏽'), 2);
    assert.equal(countGraphemes('é'), 2);
    assert.equal(countAutoGraphemes('「你好」♪ '), 2);
  } finally {
    Intl.Segmenter = originalSegmenter;
  }
  // AUTO counts exclude decorative marks and whitespace.
  assert.equal(countAutoGraphemes('「（【♪～〜】）」'), 0);
  assert.equal(countAutoGraphemes('「你好」♪ '), 2);
  assert.equal(countGraphemes('「你好」♪'), 5);
  assert.equal(countAutoGraphemes('「你好」♪ ', { useSegmenter: false }), 2);
});

test('Table 4.1 Row 1: turn starts, no line yet -> thinking ellipsis', () => {
  const { player, render, events } = setup();
  assert.equal(player.state, 'idle');
  player.startTurn('turn-1');
  assert.equal(player.state, 'waiting_line');
  assert.deepEqual(events, [['state', 'waiting_line']]);
  assert.deepEqual(render.calls, [['glyph', false], ['thinking', true]]);
});

test('Table 4.1 Row 2 & 3: next line available, audio ready -> plays voice and reveals', async () => {
  const { player, clock, voice, render } = setup();
  player.startTurn('turn-1');
  render.calls.length = 0;
  player.setLineAudio('turn-1', 0, { status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/a.wav', sentence: 's' }] });
  player.pushLine('turn-1', sampleLine0);

  assert.equal(player.currentIndex, 0);
  assert.equal(player.page, 0);
  assert.equal(player.state, 'revealing');
  assert.equal(voice.calls.length, 1);
  assert.equal(voice.calls[0].type, 'play');
  assert.equal(voice.calls[0].lineIndex, 0);
  assert.deepEqual(render.calls.slice(0, 3), [['thinking', false], ['activate', sampleLine0, { skipping: false, reducedMotion: false }], ['glyph', false]]);
  assert.equal(render.calls[3][0], 'reveal');
  assert.equal(render.calls[3][1], sampleLine0.zh);

  clock.tick(countGraphemes(sampleLine0.zh) * 30);
  assert.equal(player.state, 'waiting_advance');
  assert.deepEqual(render.calls.slice(-2), [['completeReveal'], ['glyph', true]]);
});

test('Table 4.1 Row 7: advance after reveal moves to next line (single page)', async () => {
  const { player, clock, voice } = setup();
  play(player, 'turn-1', READY, [sampleLine0, sampleLine1]);
  clock.tick(500);
  assert.equal(player.state, 'waiting_advance');
  player.advance();
  assert.equal(player.currentIndex, 1);
  assert.equal(stops(voice), 1, 'interruptVoice stops line 0 voice');
});

test('Table 4.1 Row 8: last line exhausted but generation open -> waiting_line with thinking(true)', () => {
  const { player, clock, render } = setup();
  play(player, 'turn-1', SKIPPED);
  clock.tick(500);
  player.advance();
  assert.equal(player.state, 'waiting_line');
  assert.deepEqual(render.calls.at(-1), ['thinking', true]);
});

test('Table 4.1 Row 9: last line exhausted and turn settled -> enter player input mode', () => {
  const { player, clock, render, events } = setup();
  play(player, 'turn-1', SKIPPED);
  player.settle('turn-1', { ok: true });
  assert.equal(player.state, 'revealing', 'settle does not jump over an unread line');
  clock.tick(500);
  assert.equal(player.state, 'waiting_advance');
  player.advance();
  assert.equal(player.state, 'input');
  assert.deepEqual(render.calls.at(-1), ['enterInput', { canSend: true }]);
  assert.ok(events.some(([ev, payload]) => ev === 'input' && payload.canSend === true));
});

test('Table 4.1 Row 10: reset cancels owned timers and goes to idle', () => {
  const { player, clock } = setup({ settings: { autoMode: 'normal' } });
  play(player, 'turn-1');
  assert.ok(clock.activeTimerCount > 0);
  player.reset();
  assert.equal(player.state, 'idle');
  assert.equal(clock.activeTimerCount, 0);
  player.pushLine('turn-1', sampleLine1);
  assert.equal(player.state, 'idle');
});

test('multi-page line: advances through pages without stopping voice', () => {
  const { player, clock, voice } = setup({ paginate: (line, text) => [text.slice(0, 3), text.slice(3)] });
  play(player, 'turn-1', READY);
  assert.equal(player.page, 0);
  clock.tick(3 * 30);
  assert.equal(player.state, 'waiting_advance');
  player.advance();
  assert.equal(player.page, 1);
  assert.equal(stops(voice), 0, 'page advance does not stop voice');
  clock.tick(3 * 30);
  assert.equal(player.state, 'waiting_advance');
  player.advance();
  assert.equal(stops(voice), 1, 'final page advance stops voice');
});

test('interruptVoice: false waits for voice and collapses multiple advances', async () => {
  const { player, clock, voice } = setup({ settings: { interruptVoice: false } });
  play(player, 'turn-1', READY, [sampleLine0, sampleLine1]);
  clock.tick(500);
  assert.equal(player.state, 'waiting_advance');
  player.advance();
  assert.equal(player.currentIndex, 0, 'still on line 0 waiting for voice');
  assert.equal(stops(voice), 0);
  player.advance();
  player.advance();
  assert.equal(player.currentIndex, 0);
  voice.resolveLast('ended');
  await flushMicrotasks();
  assert.equal(player.currentIndex, 1);
});

const queuedSettings = { settings: { autoMode: 'normal', interruptVoice: false, revealMsPerGrapheme: 0 } };

test('turning AUTO off cancels a reading-speed advance queued behind the voice', async () => {
  const { player, clock, voice } = setup(queuedSettings);
  play(player, 'turn-1', READY, [sampleLine0, sampleLine1]);
  player.setAuto(true);
  clock.tick(6000); // reading timer fires while the voice is still playing
  assert.equal(player.currentIndex, 0);
  player.setAuto(false);
  voice.resolveLast('ended');
  await flushMicrotasks();
  assert.equal(player.currentIndex, 0, 'AUTO off: stay on the line until the user clicks');
});

test('turning AUTO off keeps a click queued behind the voice', async () => {
  const { player, voice } = setup(queuedSettings);
  play(player, 'turn-1', READY, [sampleLine0, sampleLine1]);
  player.setAuto(true);
  player.advance();
  player.setAuto(false);
  voice.resolveLast('ended');
  await flushMicrotasks();
  assert.equal(player.currentIndex, 1);
});

const waitVoice = { settings: { interruptVoice: false, revealMsPerGrapheme: 0 } };

test('disabling voice completes a pending advance exactly once', async () => {
  const { player, voice } = setup(waitVoice);
  play(player, 'turn-1', READY, [sampleLine0, sampleLine1]);
  player.advance();
  assert.equal(player.currentIndex, 0);
  player.setSettings({ voiceEnabled: false });
  assert.equal(player.currentIndex, 1, 'the queued next action must not be lost');
  assert.equal(stops(voice), 1);
  await flushMicrotasks();
  assert.equal(player.currentIndex, 1, 'the old playback completion must not advance again');
});

test('disabling voice without a pending advance keeps the current line', () => {
  const { player } = setup(waitVoice);
  play(player, 'turn-1', READY, [sampleLine0, sampleLine1]);
  player.setSettings({ voiceEnabled: false });
  assert.equal(player.currentIndex, 0);
});

test('AUTO formula clamps between 1200ms and 6000ms', () => {
  const clock = createFakeClock();
  // base 500 + 0 chars -> clamped up to 1200; base 5000 + 10 chars * 100 -> 6000 (the ceiling).
  for (const [settings, zh, due] of [
    [{ autoBaseMs: 500, autoPerCharMs: 10 }, '', [1200]],
    [{ autoBaseMs: 5000, autoPerCharMs: 100 }, '一二三四五六七八九十', [1200, 6000]],
  ]) {
    const player = createLinePlayer({ clock, voice: createFakeVoice(), settings: { ...settings, revealMsPerGrapheme: 0 } });
    player.setAuto(true);
    play(player, `t${zh}`, SKIPPED, [{ index: 0, zh }]);
    assert.equal(player.state, 'waiting_advance');
    assert.deepEqual(clock.pendingDueTimes, due);
  }
});

test('SKIP advances every skipIntervalMs, suppresses voice, and stops on input', () => {
  const { player, clock, voice, render } = setup({ settings: { skipIntervalMs: 80 } });
  player.startTurn('turn-1');
  player.setLineAudio('turn-1', 0, READY);
  player.setLineAudio('turn-1', 1, { status: 'ready', chunks: [{ audio_url: '/b.wav' }] });
  player.pushLine('turn-1', sampleLine0);
  player.pushLine('turn-1', sampleLine1);
  player.settle('turn-1', { ok: true });

  player.setSkip(true);
  assert.equal(stops(voice), 1);
  assert.equal(player.currentIndex, 0);
  clock.tick(80);
  assert.equal(player.currentIndex, 1);
  assert.ok(render.calls.some(([name, line, opt]) => name === 'activate' && line === sampleLine1 && opt.skipping === true));
  clock.tick(80);
  assert.equal(player.state, 'input');
  assert.equal(player.skip, false);
});

const fixedAuto = { settings: { autoBaseMs: 2000, autoPerCharMs: 0, revealMsPerGrapheme: 0 } };

test('hide/unhide pauses AUTO and restores full D without advancing', () => {
  const { player, clock } = setup(fixedAuto);
  player.setAuto(true);
  play(player, 't', SKIPPED);
  assert.equal(clock.activeTimerCount, 1);
  clock.tick(1000);
  player.hide();
  assert.equal(player.hidden, true);
  assert.equal(clock.activeTimerCount, 0, 'AUTO paused while hidden');
  player.unhide();
  assert.equal(player.hidden, false);
  assert.deepEqual(clock.pendingDueTimes, [3000], 'full D again from t=1000');
});

test('suspend/resume preserves line/page, stops voice, and restores full D', () => {
  const { player, clock, voice } = setup(fixedAuto);
  player.setAuto(true);
  play(player, 't', READY);
  player.suspend();
  assert.equal(player.state, 'suspended');
  assert.equal(stops(voice), 1);
  assert.equal(clock.activeTimerCount, 0);
  player.resume();
  assert.equal(player.state, 'waiting_advance');
  assert.equal(player.currentIndex, 0);
  assert.equal(clock.activeTimerCount, 1);
});

test('beginPlayerEdit cancels auto/skip, logs remaining lines, and routes future lines to logOnly', () => {
  const { player, render, events } = setup();
  player.setAuto(true);
  player.setSkip(true);
  play(player, 'turn-1', null, [sampleLine0, sampleLine1]);
  render.calls.length = 0;
  events.length = 0;

  player.beginPlayerEdit();
  assert.equal(player.auto, false);
  assert.equal(player.skip, false);
  assert.equal(player.state, 'input');
  assert.deepEqual(render.calls.find(([name]) => name === 'logOnly'), ['logOnly', sampleLine1]);
  assert.ok(events.some(([ev, payload]) => ev === 'logged' && payload === sampleLine1));
  assert.ok(events.some(([ev, payload]) => ev === 'input' && payload.canSend === false));

  const sampleLine2 = { index: 2, zh: '第三句', ja: '三つ目', emotion: 'cool', act: {} };
  player.pushLine('turn-1', sampleLine2);
  assert.deepEqual(render.calls.at(-1), ['logOnly', sampleLine2]);
  player.settle('turn-1', { ok: true });
  assert.deepEqual(render.calls.at(-1), ['enterInput', { canSend: true }]);
  assert.ok(events.some(([ev, payload]) => ev === 'input' && payload.canSend === true));
});

test('cancellation transitions to input with canSend: true', () => {
  const { player } = setup();
  play(player, 'turn-1');
  player.settle('turn-1', { ok: false, kind: 'cancelled' });
  assert.equal(player.state, 'input');
  assert.equal(player.canSend, true);
});

test('stale turnId calls are completely ignored', () => {
  const { player } = setup();
  player.startTurn('turn-1');
  player.startTurn('turn-2');
  player.pushLine('turn-1', sampleLine0);
  assert.equal(player.currentIndex, null);
  player.setLineAudio('turn-1', 0, { status: 'ready', chunks: [] });
  player.settle('turn-1', { ok: true });
  assert.equal(player.state, 'waiting_line');
});

test('reducedMotion makes reveals instant and passes reducedMotion to activate', () => {
  const { player, render } = setup({ settings: { reducedMotion: true } });
  player.startTurn('turn-1');
  render.calls.length = 0;
  player.setLineAudio('turn-1', 0, { status: 'ready', chunks: [] });
  player.pushLine('turn-1', sampleLine0);
  assert.equal(player.state, 'waiting_advance');
  assert.deepEqual(render.calls[1], ['activate', sampleLine0, { skipping: false, reducedMotion: true }]);
  assert.deepEqual(render.calls[3], ['reveal', sampleLine0.zh, { durationMs: 0, pageIndex: 0, pageCount: 1 }]);
});

test('settings.primary = ja reveals Japanese text', () => {
  const { player, render } = setup({ settings: { primary: 'ja', revealMsPerGrapheme: 0 } });
  play(player, 't', SKIPPED);
  assert.equal(render.calls.find(([name]) => name === 'reveal')?.[1], sampleLine0.ja);
});

test('Regression Fix 1: resume from waiting_line activates line or enters settled input', () => {
  // A line that arrives while suspended in waiting_line is activated on resume.
  const a = setup().player;
  a.startTurn('t');
  assert.equal(a.state, 'waiting_line');
  a.suspend();
  assert.equal(a.state, 'suspended');
  a.setLineAudio('t', 0, SKIPPED);
  a.pushLine('t', sampleLine0);
  a.resume();
  assert.equal(a.currentIndex, 0);
  assert.equal(a.state, 'revealing');

  // A settle that arrives while suspended in waiting_line enters input on resume.
  const b = setup().player;
  b.startTurn('t');
  b.suspend();
  b.settle('t', { ok: true });
  b.resume();
  assert.equal(b.state, 'input');
  assert.equal(b.canSend, true);
});

test('Regression Fix 2: failed status with non-empty chunks plays available chunks', () => {
  const partialChunks = [{ index: 0, line: 0, audio_url: '/partial.wav', sentence: 'こんにちは' }];
  const a = setup();
  play(a.player, 't', { status: 'failed', chunks: partialChunks });
  assert.equal(a.player.currentIndex, 0);
  assert.equal(a.voice.calls.length, 1);
  assert.equal(a.voice.calls[0].type, 'play');
  assert.deepEqual(a.voice.calls[0].chunks, partialChunks);

  // Late partial audio while waiting_audio.
  const b = setup();
  play(b.player, 't');
  assert.equal(b.player.state, 'waiting_audio');
  b.player.setLineAudio('t', 0, { status: 'failed', chunks: partialChunks });
  assert.equal(b.voice.calls.length, 1);
  assert.equal(b.voice.calls[0].type, 'play');

  // Failed with no chunks reveals without voice.
  const c = setup();
  play(c.player, 't', { status: 'failed', chunks: [] });
  assert.equal(c.voice.calls.length, 0);
});

test('Regression Fix 3: voice resolution from previous turn does not end current turn voice', async () => {
  const resolvers = [];
  // stop() deliberately does not resolve the pending plays.
  const customVoice = { play: () => new Promise(r => resolvers.push(r)), stop() {} };
  const { player, clock } = setup({ voice: customVoice, settings: { autoMode: 'voice-priority', ...fixedAuto.settings } });
  player.setAuto(true);
  play(player, 'turn-A', READY);
  assert.equal(resolvers.length, 1);
  play(player, 'turn-B', { status: 'ready', chunks: [{ audio_url: '/b.wav' }] });
  assert.equal(resolvers.length, 2);
  assert.equal(player.state, 'waiting_advance');
  assert.equal(clock.activeTimerCount, 0, 'Turn B voice is playing, AUTO timer not set');

  resolvers[0]('ended');
  await flushMicrotasks();
  assert.equal(clock.activeTimerCount, 0, 'Turn A late resolution must not start Turn B AUTO timer');
  resolvers[1]('ended');
  await flushMicrotasks();
  assert.equal(clock.activeTimerCount, 1, 'Turn B AUTO timer started after B voice resolved');
});

test('Regression Fix 4: suspend explicitly clears pendingAdvance without skipping lines or getting stuck', async () => {
  const { player, voice } = setup(waitVoice);
  play(player, 't', READY, [sampleLine0, sampleLine1]);
  assert.equal(player.state, 'waiting_advance');
  assert.equal(voice.pending.length, 1);
  const line0Voice = voice.pending[0];
  player.advance();
  assert.equal(player.currentIndex, 0);
  player.suspend();
  assert.equal(player.state, 'suspended');
  line0Voice.resolve('interrupted');
  await flushMicrotasks();
  player.resume();
  assert.equal(player.state, 'waiting_advance');
  assert.equal(player.currentIndex, 0, 'still on line 0, line 1 not skipped');
  player.advance();
  assert.equal(player.currentIndex, 1, 'advanced to line 1, not stuck');
});

test('late audio never plays while suspended, in player input, or in error', async () => {
  for (const enterQuietState of [
    (player) => player.suspend(),
    (player) => player.beginPlayerEdit(),
    (player) => player.settle('t1', { ok: false, kind: 'error', error: 'boom' }),
  ]) {
    const { clock, voice, player } = setup();
    play(player, 't1');
    clock.tick(DEFAULT_SETTINGS.audioWaitMs); // reveal without audio
    enterQuietState(player);
    player.setLineAudio('t1', 0, { status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/a.wav', sentence: 'x' }] });
    await flushMicrotasks();
    assert.equal(voice.calls.filter((c) => c.type === 'play').length, 0, `no voice in ${player.state}`);
  }
});

test('isPresenting is false unless the stage is showing or waiting for a line', () => {
  const { player } = setup({ settings: { voiceEnabled: false } });
  assert.equal(player.isPresenting(), false, 'idle');
  // Each state, and a suspend from it, keeps the expected answer.
  const check = (state, presenting) => {
    assert.equal(player.state, state);
    assert.equal(player.isPresenting(), presenting, state);
    player.suspend('overlay');
    assert.equal(player.state, 'suspended');
    assert.equal(player.isPresenting(), presenting, `suspended from ${state}`);
    player.resume('overlay');
  };
  player.startTurn('t');
  check('waiting_line', true);
  player.pushLine('t', sampleLine0);
  check('revealing', true);
  check('waiting_advance', true);
  player.beginPlayerEdit();
  check('input', false);
  player.settle('t', { ok: false, kind: 'error', error: 'boom' });
  assert.equal(player.state, 'error');
  assert.equal(player.isPresenting(), false, 'error');
});

test('repaginate preserves the raw text offset when viewport page widths change', () => {
  let wide = false;
  const { player, render } = setup({ settings: { voiceEnabled: false, revealMsPerGrapheme: 0 },
    paginate: () => wide ? ['abcd', 'efgh', 'ijkl'] : ['ab', 'cd', 'ef', 'gh', 'ij', 'kl'] });
  player.startTurn('resize'); player.pushLine('resize', { index: 0, zh: 'abcdefghijkl', ja: '' });
  player.advance(); player.advance(); player.advance();
  assert.equal(player.page, 3); // Offset 6, at "gh".
  wide = true; player.repaginate(); assert.equal(player.page, 1, 'new page contains offset 6');
  player.advance();
  assert.equal(render.calls.filter(call => call[0] === 'reveal').at(-1)[1], 'ijkl');
  player.reset();
});

test('voice.play returning failed or throwing reveals line and lets voice-priority AUTO continue', async () => {
  const settings = { autoMode: 'voice-priority', ...fixedAuto.settings };
  for (const [name, voice] of [
    ['failed', undefined],
    ['rejects', { play: () => Promise.reject(new Error('playback failed')), stop() {} }],
    ['throws', { play() { throw new Error('sync playback error'); }, stop() {} }],
  ]) {
    const ctx = setup({ ...(voice ? { voice } : {}), settings });
    ctx.player.setAuto(true);
    play(ctx.player, `t-${name}`, READY, [sampleLine0, sampleLine1]);
    assert.equal(ctx.player.state, 'waiting_advance');
    if (!voice) {
      assert.equal(ctx.clock.activeTimerCount, 0);
      ctx.voice.resolveLast('failed');
    }
    await flushMicrotasks();
    assert.equal(ctx.clock.activeTimerCount, 1, `AUTO timer starts after voice.play ${name}`);
    ctx.clock.tick(2000);
    assert.equal(ctx.player.currentIndex, 1, `AUTO advances to next line after voice.play ${name}`);
  }
});

// Once the server says the text is final, the voice tail opens input ready to send right away.
test('voice tail: text_complete after the last line opens the input with interruptible send enabled', () => {
  const { player, clock, render, events } = setup();
  play(player, 'tail', SKIPPED);
  clock.tick(500);
  player.advance();
  assert.equal(player.state, 'waiting_line');
  assert.deepEqual(render.calls.at(-1), ['thinking', true]);
  player.textComplete('tail');
  assert.equal(player.state, 'input');
  assert.equal(player.canSend, true);
  assert.equal(player.inVoiceTail, true);
  assert.deepEqual(render.calls.at(-1), ['enterInput', { canSend: true, voicePending: true }]);
  assert.ok(events.some(([ev, payload]) => ev === 'input' && payload.canSend === true && payload.voicePending === true));
  player.settle('tail', { ok: true });
  assert.equal(player.state, 'input');
  assert.equal(player.inVoiceTail, false);
  assert.deepEqual(render.calls.at(-1), ['enterInput', { canSend: true }]);
});

test('voice tail: text_complete that arrives early opens the input once the last line is read', () => {
  const { player, clock, render } = setup();
  play(player, 'early', SKIPPED);
  player.textComplete('early');
  assert.equal(player.state, 'revealing', 'unread text is never skipped');
  assert.equal(player.inVoiceTail, true);
  clock.tick(500);
  render.calls.length = 0;
  player.advance();
  assert.equal(player.state, 'input');
  assert.deepEqual(render.calls.at(-1), ['enterInput', { canSend: true, voicePending: true }]);
  assert.ok(!render.calls.some(([name, on]) => name === 'thinking' && on === true), 'no dots in the voice tail');
});

test('voice tail: text_complete unlocks send immediately when the player is already editing', () => {
  const { player, render } = setup();
  play(player, 'editing', SKIPPED);
  player.beginPlayerEdit();
  assert.equal(player.state, 'input');
  assert.equal(player.canSend, false);
  player.textComplete('editing');
  assert.equal(player.canSend, true);
  assert.equal(player.inVoiceTail, true);
  assert.deepEqual(render.calls.at(-1), ['enterInput', { canSend: true, voicePending: true }]);
});

test('voice tail: without text_complete the dots stay until the reply settles', () => {
  const { player, clock, render } = setup();
  play(player, 'dots', SKIPPED);
  clock.tick(500);
  player.advance();
  player.textComplete('another-turn');
  assert.equal(player.state, 'waiting_line');
  assert.deepEqual(render.calls.at(-1), ['thinking', true]);
});

test('voice tail: a line that is still unread keeps the player on the text', () => {
  const { player, clock } = setup();
  player.startTurn('more');
  player.setLineAudio('more', 0, SKIPPED);
  player.setLineAudio('more', 1, SKIPPED);
  player.pushLine('more', sampleLine0);
  player.pushLine('more', sampleLine1);
  player.textComplete('more');
  clock.tick(500);
  player.advance();
  assert.equal(player.currentIndex, 1);
  assert.notEqual(player.state, 'input');
});

test('voice tail: a new turn forgets the previous text_complete', () => {
  const { player, clock } = setup();
  player.startTurn('old');
  player.textComplete('old');
  player.settle('old', { ok: true });
  play(player, 'new', SKIPPED);
  clock.tick(500);
  player.advance();
  assert.equal(player.state, 'waiting_line');
});
