import assert from 'node:assert/strict';
import test from 'node:test';
import { countAutoGraphemes, countGraphemes, splitGraphemes } from '../frontend/src/adv/graphemes.js';
import { createLinePlayer } from '../frontend/src/adv/line_player.js';
import { computeAutoDelayMs } from '../frontend/src/adv/line_player_audio.js';
import { fakeClock, microtasks } from './helpers/adv_dom.mjs';

const LINES = [{ index: 0, zh: '你好，世界！', ja: 'こんにちは', act: {} }, { index: 1, zh: '今天天气真好。', ja: 'いい天気', act: {} }];
const ready = index => ({ status: 'ready', chunks: [{ audio_url: `/${index}.wav` }] });
const SKIPPED = { status: 'skipped' };

// A player on a fake clock. The voice plays until the test ends it, and says when its sound starts.
function setup({ voice: voiceExtra, settings, ...options } = {}) {
  const clock = fakeClock(), calls = [], pending = [];
  const voice = { supportsStartNotification: true, played: [], stops: 0,
    play(index, chunks, { onStart }) {
      this.played.push(index);
      return new Promise(resolve => pending.push({ start: onStart, resolve }));
    },
    stop() {
      this.stops += 1;
      pending.at(-1)?.resolve('interrupted');
    }, ...voiceExtra };
  const render = {};
  for (const name of ['thinking', 'activate', 'reveal', 'glyph', 'enterInput', 'showError', 'logOnly']) {
    render[name] = (...args) => calls.push([name, ...args]);
  }
  const player = createLinePlayer({ clock, voice, render, ...options,
    settings: { revealMsPerGrapheme: 0, autoBaseMs: 2000, autoPerCharMs: 0, ...settings } });
  const of = name => calls.filter(call => call[0] === name);
  return { player, clock, voice, calls, pending, of, shown: () => of('reveal').map(call => call[1]),
    begin(audio = [ready(0)], lines = LINES, turn = 't') {
      player.startTurn(turn);
      audio.forEach((info, index) => player.setLineAudio(turn, index, info));
      lines.forEach(line => player.pushLine(turn, line));
    },
    hear: () => pending.at(-1).start(),
    async end(result = 'ended') {
      pending.at(-1).resolve(result);
      await microtasks();
    } };
}
const where = ({ player }) => [player.state, player.currentIndex];

test('a reply is typed out line by line as it comes, then the player may answer', () => {
  const h = setup({ settings: { revealMsPerGrapheme: 30, autoMode: 'normal' } });
  h.begin([ready(0), SKIPPED], [LINES[0]]);
  assert.deepEqual([where(h), h.voice.played], [['revealing', 0], [0]]);
  assert.deepEqual(h.of('reveal')[0], ['reveal', LINES[0].zh, { durationMs: 180, pageIndex: 0, pageCount: 1 }]);
  h.clock.tick(180);
  assert.deepEqual([where(h), h.calls.at(-1)], [['waiting_advance', 0], ['glyph', true]]);
  h.player.advance();
  assert.deepEqual([where(h), h.calls.at(-1), h.voice.stops], [['waiting_line', 0], ['thinking', true], 1]);
  h.player.pushLine('t', LINES[1]);
  assert.deepEqual(where(h), ['revealing', 1]);
  h.player.advance();
  assert.equal(h.player.state, 'waiting_advance', 'a click while typing shows the whole line first');
  h.player.settle('t', { ok: true });
  h.player.advance();
  assert.deepEqual([h.player.state, h.calls.at(-1)], ['input', ['enterInput', { canSend: true }]]);
});

test('a reply that starts over replaces what was shown, and a failed one can be dismissed', () => {
  const h = setup({ settings: { voiceEnabled: false, revealMsPerGrapheme: 30 } });
  h.begin([], [LINES[0]]);
  h.player.setSettings({ reducedMotion: true });
  assert.equal(h.player.state, 'waiting_advance', 'less motion shows the whole line at once');
  h.player.pushLine('t', { index: 0, zh: '重新说' });
  assert.deepEqual([where(h), h.shown().at(-1)], [['waiting_advance', 0], '重新说']);
  h.player.settle('t', { ok: false, kind: 'error', error: 'boom' });
  assert.deepEqual([h.player.state, h.calls.at(-1), h.player.isPresenting()], ['error', ['showError', 'boom'], false]);
  h.player.dismissError();
  assert.deepEqual([h.player.state, h.calls.at(-1)], ['input', ['enterInput', { canSend: true }]]);
});

test('synchronized text waits for its own sound, and AUTO moves on only after it has ended', async () => {
  const h = setup();
  h.player.setAuto(true);
  h.begin([]);
  for (const index of [0, 1]) {
    h.clock.tick(30000);
    assert.deepEqual([where(h), h.shown().length], [['waiting_audio', index], index]);
    h.player.setLineAudio('t', index, ready(index));
    if (index === 1) h.player.settle('t', { ok: true });
    h.clock.tick(5000);
    assert.equal(h.shown().length, index, 'neither the download nor the finished reply shows the text early');
    h.hear();
    assert.equal(h.shown().at(-1), LINES[index].zh);
    h.clock.tick(200);
    await h.end();
    h.clock.tick(1799);
    assert.equal(h.player.currentIndex, index, 'listening counts as reading time');
    h.clock.tick(1);
  }
  assert.deepEqual([h.player.state, h.voice.played], ['input', [0, 1]]);
});

test('a line whose voice cannot come is shown, and AUTO goes on', async () => {
  const covered = act => h => {
    h.player.suspend('settings');
    act(h);
    h.player.resume('settings');
  };
  const fails = h => h.player.setLineAudio('t', 0, { status: 'failed', chunks: [] });
  const voiceOff = h => h.player.setSettings({ voiceEnabled: false });
  for (const release of [fails, covered(fails), voiceOff, covered(voiceOff),
    h => h.player.settle('t', { ok: true }),
    h => {
      h.player.advance();
      h.player.settle('t', { ok: true });
    },
    h => {
      h.player.advance();
      fails(h);
    },
    h => {
      h.player.setLineAudio('t', 0, ready(0));
      return h.end('failed');
    },
    h => {
      h.voice.play = () => { throw new Error('boom'); };
      h.player.setLineAudio('t', 0, ready(0));
      return microtasks();
    },
  ]) {
    const h = setup();
    h.player.setAuto(true);
    h.begin([]);
    await release(h);
    assert.deepEqual(h.shown(), [LINES[0].zh], String(release));
    h.clock.tick(2000);
    assert.equal(h.player.currentIndex, 1, String(release));
  }
});

test('reading mode shows the text after a short wait, and a voice that comes late or in part is still heard', () => {
  const h = setup();
  h.begin([]);
  h.player.setSettings({ autoMode: 'normal' });
  h.clock.tick(1499);
  assert.deepEqual(h.shown(), []);
  h.clock.tick(1);
  assert.deepEqual([h.shown(), h.voice.played], [[LINES[0].zh], []]);
  h.player.setLineAudio('t', 0, { status: 'failed', chunks: ready(0).chunks });
  assert.deepEqual(h.voice.played, [0]);
  h.player.setAuto(true);
  h.clock.tick(2000);
  assert.equal(h.player.currentIndex, 1, 'reading mode does not wait for the voice');
});

test('a late voice stays silent under an overlay, while the player writes, and after an error', () => {
  for (const [shown, quiet, plays] of [
    [true, player => player.suspend(), 1],
    [false, player => player.suspend(), 1],
    [true, player => player.beginPlayerEdit(), 0],
    [true, player => player.settle('t', { ok: false, kind: 'error' }), 0],
  ]) {
    const h = setup();
    h.begin([]);
    if (shown) h.player.advance();
    quiet(h.player);
    h.player.setLineAudio('t', 0, ready(0));
    assert.deepEqual(h.voice.played, []);
    h.player.resume();
    assert.equal(h.voice.played.length, plays, 'a voice held back by an overlay is heard after it');
  }
});

test('without 点击打断语音 a click waits for the voice, once, and AUTO off drops only its own move', async () => {
  for (const [act, after] of [
    [player => [1, 2].forEach(() => player.advance()), 1],
    [(player, clock) => {
      player.setAuto(true);
      clock.tick(6000);
      player.setAuto(false);
    }, 0],
    [player => {
      player.advance();
      player.setSettings({ voiceEnabled: false });
    }, 1],
  ]) {
    const h = setup({ settings: { interruptVoice: false, autoMode: 'normal' } });
    h.begin([ready(0), SKIPPED], [...LINES, { ...LINES[1], index: 2 }]);
    act(h.player, h.clock);
    await h.end();
    assert.equal(h.player.currentIndex, after, String(act));
  }
});

test('a long line turns its pages with the voice, by itself or by click, without cutting it', async () => {
  let heard = 0;
  const paginate = (_line, text) => [text.slice(0, 3), text.slice(3, 5), text.slice(5)];
  const h = setup({ paginate, voice: { progress: () => heard } });
  h.begin([ready(0), ready(1)]);
  h.hear();
  h.clock.tick(500);
  assert.deepEqual(h.shown(), ['你好，']);
  h.player.hide();
  heard = 0.5;
  h.clock.tick(100);
  assert.equal(h.shown().length, 1);
  h.player.unhide();
  h.clock.tick(100);
  assert.deepEqual(h.shown(), ['你好，', '世界']);
  await h.end();
  assert.equal(h.shown().at(-1), '！', 'once the voice is over the rest is shown');
  // F9 reads the line again from its first page; if it cannot be heard, the page stays where it was.
  for (const outcome of [{ silent: true }, { ended: true }]) {
    h.player.replay();
    assert.equal(h.shown().at(-1), '你好，');
    if (outcome.ended) h.clock.tick(100);
    h.player.resume('replay', outcome);
    assert.deepEqual([h.player.state, h.shown().at(-1)], ['waiting_advance', '！']);
  }
  h.player.advance();
  h.hear();
  for (let page = 1; page < 3; page += 1) h.player.advance();
  assert.deepEqual([h.player.currentIndex, h.player.page, h.voice.stops], [1, 2, 0]);
  h.player.advance();
  assert.equal(h.voice.stops, 1);
});

test('AUTO waits between 1.2 and 6 seconds depending on the text', () => {
  const wait = (text, autoBaseMs, autoPerCharMs) => computeAutoDelayMs(text, { autoBaseMs, autoPerCharMs });
  assert.deepEqual([wait('「」', 500, 10), wait('「你好世界」♪', 1000, 100), wait('一二三四五六七八九十一', 5000, 100)],
    [1200, 1400, 6000]);
});

test('SKIP runs through the lines without a voice and stops at the player', () => {
  const h = setup({ settings: { revealMsPerGrapheme: 30, autoMode: 'normal' } });
  h.player.setAuto(true);
  h.begin([ready(0), ready(1)]);
  h.player.settle('t', { ok: true });
  h.player.setSkip(true);
  assert.deepEqual([h.voice.stops, h.player.auto, h.player.state], [1, false, 'waiting_advance']);
  h.clock.tick(80);
  assert.deepEqual([where(h), h.of('activate').at(-1)[2].skipping], [['waiting_advance', 1], true]);
  h.clock.tick(80);
  assert.deepEqual([h.player.state, h.player.skip, h.voice.played], ['input', false, [0]]);
});

test('hiding the window or an overlay stops the story; on return all that came meanwhile is there', () => {
  for (const [leave, back] of [['hide', 'unhide'], ['suspend', 'resume']]) {
    const h = setup();
    h.player.setAuto(true);
    h.player.startTurn('t');
    h.player[leave]();
    h.player.setLineAudio('t', 0, SKIPPED);
    LINES.forEach(line => h.player.pushLine('t', line));
    h.player.settle('t', { ok: true });
    assert.deepEqual(h.shown(), []);
    h.player[back]();
    assert.deepEqual(h.shown(), [LINES[0].zh]);
    h.clock.tick(1500);
    h.player[leave]();
    h.clock.tick(60000);
    h.player[back]();
    h.clock.tick(1999);
    assert.equal(h.player.currentIndex, 0, 'AUTO waits its full time again');
    h.clock.tick(1);
    assert.equal(h.player.currentIndex, 1);
    h.player.startTurn('empty');
    h.player[leave]();
    h.player.settle('empty', { ok: true });
    h.player[back]();
    assert.deepEqual([h.player.state, h.player.canSend], ['input', true]);
  }
  const h = setup();
  h.player.startTurn('t');
  for (const reason of ['overlay', 'dialog']) h.player.suspend(reason);
  h.player.resume('overlay');
  assert.deepEqual([h.player.state, h.player.isPresenting()], ['suspended', true]);
  h.player.resume('dialog');
  assert.equal(h.player.state, 'waiting_line');
});

test('starting to write logs the unread lines, and sending waits only for the text, not for the last voices', () => {
  const h = setup(), late = { index: 2, zh: '第三句', ja: '' };
  h.player.setAuto(true);
  h.begin();
  h.player.beginPlayerEdit();
  h.player.suspend('log');
  h.player.resume('log');
  assert.deepEqual([h.player.state, h.player.auto, h.player.isPresenting()], ['input', false, false]);
  assert.deepEqual(h.calls.at(-1), ['enterInput', { canSend: false, voicePending: false }]);
  h.player.pushLine('t', late);
  assert.deepEqual(h.of('logOnly').map(call => call[1]), [LINES[1], late]);
  h.player.textComplete('t');
  assert.deepEqual(h.calls.at(-1), ['enterInput', { canSend: true, voicePending: true }]);
  h.player.settle('t', { ok: true });
  assert.deepEqual(h.calls.at(-1), ['enterInput', { canSend: true }]);
  for (const early of [true, false]) {
    const reader = setup();
    reader.begin([SKIPPED, SKIPPED]);
    if (early) reader.player.textComplete('t');
    reader.player.advance();
    assert.deepEqual(where(reader), ['waiting_advance', 1], 'an unread line is never skipped');
    reader.player.advance();
    assert.equal(reader.player.state, early ? 'input' : 'waiting_line');
    reader.player.textComplete('t');
    assert.deepEqual([reader.player.state, reader.player.canSend, reader.player.inVoiceTail], ['input', true, true]);
    assert.deepEqual(reader.calls.at(-1), ['enterInput', { canSend: true, voicePending: true }]);
  }
});

test('nothing of an earlier turn reaches the next one', async () => {
  const h = setup();
  h.player.setAuto(true);
  h.begin([ready(0)], LINES, 'old');
  h.player.textComplete('old');
  const old = h.pending[0];
  h.begin([ready(0)], [{ index: 0, zh: '新一轮', ja: '' }, LINES[1]], 'new');
  old.start();
  old.resolve('ended');
  await microtasks();
  h.player.pushLine('old', LINES[1]);
  h.player.textComplete('old');
  h.player.settle('old', { ok: false, kind: 'cancelled' });
  h.clock.tick(6000);
  assert.deepEqual([where(h), h.shown(), h.player.inVoiceTail], [['waiting_audio', 0], [], false]);
  h.hear();
  assert.deepEqual(h.shown(), ['新一轮']);
  h.player.settle('new', { ok: false, kind: 'cancelled' });
  assert.deepEqual([h.player.state, h.player.canSend, h.voice.stops], ['input', true, 2]);
  h.player.reset();
  h.player.pushLine('new', LINES[0]);
  assert.deepEqual([h.player.state, h.clock.timers.size], ['idle', 0]);
});

test('a resized window or another language keeps the place in the line', () => {
  let size = 2;
  const settings = { voiceEnabled: false, reducedMotion: true, revealMsPerGrapheme: 30 };
  const h = setup({ settings, paginate: (_line, text) => text.match(new RegExp(`.{1,${size}}`, 'gu')) });
  h.begin([], [{ index: 0, zh: 'abcdefghijkl', ja: '一二三四五六' }]);
  for (let i = 0; i < 3; i += 1) h.player.advance();
  assert.equal(h.shown().at(-1), 'gh');
  for (const [primary, letters] of [['zh', 4], ['ja', 3]]) {
    size = letters;
    h.player.setSettings({ primary });
    h.player.repaginate();
    assert.equal(h.player.page, 1);
  }
  h.begin([], [{ index: 0, zh: '只有中文', ja: ' ' }], 'zh');
  assert.equal(h.shown().at(-1), '只有中');
});

test('the next line’s voice is fetched ahead once, and dropped when the turn ends', () => {
  const fetched = [];
  const h = setup({ voice: { prefetchAudio: async (url, { signal }) => fetched.push([url, signal]) } });
  h.begin([ready(0), ready(1)]);
  h.player.setLineAudio('t', 1, ready(1));
  h.player.settle('t', { ok: false, kind: 'cancelled' });
  assert.deepEqual(fetched.map(([url, signal]) => [url, signal.aborted]), [['/1.wav', true]]);
});

test('emoji and combining marks count as one character, and AUTO leaves out decoration', () => {
  assert.deepEqual(splitGraphemes('好👨‍👩‍👧‍👦！'), ['好', '👨‍👩‍👧‍👦', '！']);
  assert.deepEqual([countGraphemes('👍🏽e\u0301'), countAutoGraphemes('「（你好）」♪ ')], [2, 2]);
  assert.equal(countAutoGraphemes('「你好」', { useSegmenter: false }), 2);
});
