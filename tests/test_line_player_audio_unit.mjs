import assert from 'node:assert/strict';
import test from 'node:test';

import {
  computeAutoDelayMs,
  computePageGraphemes,
  createLineAudioChannel,
  extractChunkUrls,
  FOLLOW_POLL_MS,
  isAudioPlayable,
  resolvePagesForLine,
  resolveRepaginatedPage,
} from '../frontend/src/adv/line_player_audio.js';

function makeFakeClock() {
  let nextId = 1;
  const timers = new Map();
  return {
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    runNext() {
      const entry = timers.entries().next().value;
      if (!entry) return false;
      const [id, { fn }] = entry;
      timers.delete(id);
      fn();
      return true;
    },
    get size() {
      return timers.size;
    },
  };
}

test('isAudioPlayable and extractChunkUrls handle boundary and malformed inputs', () => {
  assert.equal(isAudioPlayable('ready', ['a.mp3']), true);
  assert.equal(isAudioPlayable('failed', [{ url: 'b.mp3' }]), true);
  assert.equal(isAudioPlayable('pending', ['a.mp3']), false);
  assert.equal(isAudioPlayable('ready', []), false);
  assert.equal(isAudioPlayable('ready', null), false);

  assert.deepEqual(extractChunkUrls(null), []);
  assert.deepEqual(
    extractChunkUrls(['a.mp3', '', { audio_url: 'b.mp3' }, { url: 'c.mp3' }, {}, null]),
    ['a.mp3', 'b.mp3', 'c.mp3'],
  );
});

test('computePageGraphemes, resolvePagesForLine, resolveRepaginatedPage, and computeAutoDelayMs', () => {
  assert.deepEqual(computePageGraphemes([]), { cumulative: [], total: 0 });
  assert.deepEqual(computePageGraphemes(['你好', null, 'a👍']), { cumulative: [2, 2, 4], total: 4 });

  assert.deepEqual(
    resolvePagesForLine({ zh: '   ', ja: 'こんにちは' }, { primary: 'zh' }, () => []),
    ['こんにちは'],
  );
  assert.deepEqual(
    resolvePagesForLine({ zh: '中文', ja: '日本語' }, { primary: 'ja' }, (_l, t) => [t.slice(0, 2), t.slice(2)]),
    ['日本', '語'],
  );

  assert.equal(resolveRepaginatedPage(['aaaa', 'bbbb'], 1, ['aa', 'aabbbb']), 1);
  assert.equal(resolveRepaginatedPage(['aaaa', 'bbbb'], 1, ['123456', '789012']), 1);
  assert.equal(resolveRepaginatedPage([], 0, ['only']), 0);
  assert.equal(resolveRepaginatedPage(['abcd'], 0, []), 0);

  assert.equal(computeAutoDelayMs('', { autoBaseMs: 500, autoPerCharMs: 100 }), 1200);
  assert.equal(computeAutoDelayMs('a'.repeat(200), { autoBaseMs: 500, autoPerCharMs: 100 }), 6000);
  assert.equal(computeAutoDelayMs('你好世界', { autoBaseMs: 1000, autoPerCharMs: 100 }), 1400);
});

test('createLineAudioChannel handles play, stale tokens, rejections, and stopVoice', async () => {
  const clock = makeFakeClock();
  const ended = [];
  const started = [];
  const stopped = [];
  let resolvers = [];

  const ctx = {
    turnId: 't1',
    currentIndex: 0,
    state: 'revealing',
    settings: { voiceEnabled: false },
    skip: false,
    hidden: false,
    isPlayerEditing: false,
    replaying: false,
    page: 0,
    pageCount: 1,
    pageCumulativeGraphemes: [5],
    totalPageGraphemes: 5,
    lineAudio: new Map(),
  };

  const voice = {
    play(_idx, _chunks, { onStart }) {
      onStart();
      return new Promise((resolve) => resolvers.push(resolve));
    },
    stop(opts) {
      stopped.push(opts);
    },
  };

  const ch = createLineAudioChannel({
    clock,
    voice,
    getContext: () => ctx,
    onVoiceEnd: (r) => ended.push(r),
    onFollowReached: () => {},
  });

  // stopVoice when idle does not call voice.stop
  ch.stopVoice();
  assert.deepEqual(stopped, []);

  // First play superseded by second play
  ch.playVoice(0, ['1.mp3'], () => started.push('first'));
  assert.equal(ch.voicePlaying, true);
  ch.playVoice(1, ['2.mp3'], () => started.push('second'));

  resolvers[0]('ended');
  await Promise.resolve();
  assert.deepEqual(ended, []);
  assert.equal(ch.voicePlaying, true);

  resolvers[1]('ended');
  await Promise.resolve();
  assert.deepEqual(ended, ['ended']);
  assert.equal(ch.voicePlaying, false);
  assert.deepEqual(started, ['first', 'second']);

  // Synchronous throw from voice.play -> 'failed'
  voice.play = () => {
    throw new Error('boom');
  };
  ch.playVoice(2, ['3.mp3']);
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(ended, ['ended', 'failed']);
  assert.equal(ch.voicePlaying, false);
});

test('createLineAudioChannel followVoice advances pages and resetVoiceEnded clears timer', () => {
  const clock = makeFakeClock();
  let followCalls = 0;
  let progressVal = 0.2;
  const ctx = {
    turnId: 't1',
    currentIndex: 0,
    state: 'revealing',
    settings: { voiceEnabled: false },
    skip: false,
    hidden: false,
    isPlayerEditing: false,
    replaying: true,
    page: 0,
    pageCount: 2,
    pageCumulativeGraphemes: [5, 10],
    totalPageGraphemes: 10,
    lineAudio: new Map(),
  };

  const ch = createLineAudioChannel({
    clock,
    voice: { progress: () => progressVal },
    getContext: () => ctx,
    onVoiceEnd: () => {},
    onFollowReached: () => {
      followCalls += 1;
      ctx.page += 1;
    },
  });

  assert.equal(FOLLOW_POLL_MS, 100);
  ch.followVoice();
  assert.equal(clock.size, 1);

  // Progress 0.2 * 10 = 2 < 5 -> does not advance, reschedules
  clock.runNext();
  assert.equal(followCalls, 0);
  assert.equal(clock.size, 1);

  // voiceEnded forces heard = 1 -> advances to page 1 (last page) and clears voiceEnded
  ch.voiceEnded = true;
  clock.runNext();
  assert.equal(followCalls, 1);
  assert.equal(ch.voiceEnded, false);
  assert.equal(clock.size, 0);

  // resetVoiceEnded clears pending timer
  ctx.page = 0;
  ch.voiceEnded = true;
  ch.followVoice();
  assert.equal(clock.size, 1);
  ch.resetVoiceEnded();
  assert.equal(ch.voiceEnded, false);
  assert.equal(clock.size, 0);
});

test('createLineAudioChannel maybePrefetchNextAudio deduplicates and clearPrefetch aborts', () => {
  const clock = makeFakeClock();
  const prefetched = [];
  let cancelCount = 0;
  const ctx = {
    turnId: 't1',
    currentIndex: 0,
    state: 'revealing',
    settings: { voiceEnabled: true },
    skip: false,
    hidden: false,
    isPlayerEditing: false,
    replaying: false,
    page: 0,
    pageCount: 1,
    pageCumulativeGraphemes: [5],
    totalPageGraphemes: 5,
    lineAudio: new Map([
      [1, { status: 'ready', chunks: ['a.mp3', { url: 'b.mp3' }] }],
    ]),
  };

  const ch = createLineAudioChannel({
    clock,
    voice: {
      prefetchAudio(url, { signal }) {
        prefetched.push({ url, signal });
        return Promise.resolve();
      },
      cancelPrefetch() {
        cancelCount += 1;
      },
    },
    getContext: () => ctx,
    onVoiceEnd: () => {},
    onFollowReached: () => {},
  });

  ch.maybePrefetchNextAudio();
  ch.maybePrefetchNextAudio();
  assert.equal(prefetched.length, 2);
  assert.equal(prefetched[0].url, 'a.mp3');
  assert.equal(prefetched[1].url, 'b.mp3');
  assert.equal(prefetched[0].signal.aborted, false);

  ch.clearPrefetch();
  assert.equal(prefetched[0].signal.aborted, true);
  assert.equal(cancelCount, 1);

  // After clearPrefetch, same URLs can be prefetched again
  ch.maybePrefetchNextAudio();
  assert.equal(prefetched.length, 4);
});
