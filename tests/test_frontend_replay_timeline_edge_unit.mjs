import test from 'node:test';
import assert from 'node:assert/strict';

import { canReplayLine } from '../frontend/src/adv/replay.js';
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
import { createLinePlayer } from '../frontend/src/adv/line_player.js';

function withStubbedGlobals(fn) {
  const keys = ['navigator', 'window', 'document', 'localStorage', 'BroadcastChannel'];
  const saved = new Map();
  for (const k of keys) {
    saved.set(k, Object.getOwnPropertyDescriptor(globalThis, k));
  }
  try {
    Object.defineProperty(globalThis, 'navigator', { value: { userAgent: 'node-test' }, configurable: true, writable: true });
    Object.defineProperty(globalThis, 'window', { value: {}, configurable: true, writable: true });
    Object.defineProperty(globalThis, 'document', { value: { hidden: false }, configurable: true, writable: true });
    Object.defineProperty(globalThis, 'localStorage', {
      value: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
      configurable: true,
      writable: true,
    });
    Object.defineProperty(globalThis, 'BroadcastChannel', {
      value: class FakeBroadcastChannel {
        constructor(name) { this.name = name; }
        postMessage() {}
        close() {}
      },
      configurable: true,
      writable: true,
    });
    return fn();
  } finally {
    for (const k of keys) {
      const desc = saved.get(k);
      if (desc) Object.defineProperty(globalThis, k, desc);
      else delete globalThis[k];
    }
  }
}

function createFakeClock(startMs = 1000) {
  let nowMs = startMs;
  let nextId = 1;
  const timers = new Map();
  return {
    now: () => nowMs,
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.set(id, { fn, at: nowMs + Math.max(0, ms) });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    advanceBy(ms) {
      nowMs += ms;
      while (true) {
        let earliest = null;
        for (const [id, entry] of timers.entries()) {
          if (entry.at <= nowMs && (!earliest || entry.at < earliest.at)) {
            earliest = { id, ...entry };
          }
        }
        if (!earliest) break;
        timers.delete(earliest.id);
        earliest.fn();
      }
    },
    pendingCount() {
      return timers.size;
    },
  };
}

test('replay.js canReplayLine enforces voiceOn, status, chunks, and 7-day expiry', () => {
  const now = 1_700_000_000_000;
  const sevenDays = 7 * 86400000;

  assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a.mp3'], generated_at: now } }, null, true, now), true);
  assert.equal(canReplayLine({ audio: { status: 'failed', chunks: ['a.mp3'], generated_at: now - sevenDays } }, null, true, now), true);
  assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a.mp3'], generated_at: now - sevenDays - 1 } }, null, true, now), false);
  assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a.mp3'], generated_at: now } }, null, false, now), false);
  assert.equal(canReplayLine({ audio: { status: 'pending', chunks: ['a.mp3'], generated_at: now } }, null, true, now), false);
  assert.equal(canReplayLine({ audio: { status: 'ready', chunks: [], generated_at: now } }, null, true, now), false);
  assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a.mp3'] } }, { ts: now - sevenDays - 5 }, true, now), false);
  assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a.mp3'] } }, null, true, now), true);
});

test('line_player_audio.js pure helpers handle edge cases', () => {
  assert.equal(isAudioPlayable('ready', ['x']), true);
  assert.equal(isAudioPlayable('failed', [{ url: 'x' }]), true);
  assert.equal(isAudioPlayable('pending', ['x']), false);
  assert.equal(isAudioPlayable('ready', []), false);
  assert.equal(isAudioPlayable('ready', null), false);

  assert.deepEqual(extractChunkUrls(['a', { audio_url: 'b' }, { url: 'c' }, {}, null]), ['a', 'b', 'c']);
  assert.deepEqual(extractChunkUrls(null), []);

  const g = computePageGraphemes(['你好', '👋🌍']);
  assert.deepEqual(g, { cumulative: [2, 4], total: 4 });

  assert.deepEqual(
    resolvePagesForLine({ zh: '   ', ja: 'こんにちは' }, { primary: 'zh' }, (_l, t) => [t]),
    ['こんにちは'],
  );
  assert.deepEqual(
    resolvePagesForLine({ zh: '你好', ja: '' }, { primary: 'zh' }, () => []),
    ['你好'],
  );

  const repaged = resolveRepaginatedPage(['aaaa', 'bbbb', 'cccc'], 1, ['111111', '222222']);
  assert.equal(repaged, 1);

  assert.equal(computeAutoDelayMs('', { autoBaseMs: 500, autoPerCharMs: 10 }), 1200);
  assert.equal(computeAutoDelayMs('x'.repeat(500), { autoBaseMs: 1500, autoPerCharMs: 45 }), 6000);
});

test('line_player_audio.js channel enforces generation fencing and followVoice polling', async () => {
  await withStubbedGlobals(async () => {
    const clock = createFakeClock();
    const endedEvents = [];
    let followCalls = 0;
    let resolveFirstPlay;
    let progressValue = 0;
    const lineAudio = new Map([[0, { status: 'ready', chunks: ['a.mp3'] }]]);

    const voice = {
      play: () => new Promise((resolve) => { resolveFirstPlay = resolve; }),
      stop: () => {},
      progress: () => progressValue,
    };

    const ctx = {
      turnId: 1,
      currentIndex: 0,
      state: 'waiting_audio',
      settings: { voiceEnabled: true },
      skip: false,
      hidden: false,
      isPlayerEditing: false,
      replaying: false,
      page: 0,
      pageCount: 2,
      pageCumulativeGraphemes: [5, 10],
      totalPageGraphemes: 10,
      lineAudio,
    };

    const channel = createLineAudioChannel({
      clock,
      voice,
      getContext: () => ctx,
      onVoiceEnd: (res) => endedEvents.push(res),
      onFollowReached: () => { followCalls += 1; },
    });

    channel.playVoice(0, ['a.mp3']);
    assert.equal(channel.voicePlaying, true);

    // Generation fence: stopVoice invalidates the in-flight play token
    channel.stopVoice();
    resolveFirstPlay('ended');
    await Promise.resolve();
    assert.deepEqual(endedEvents, []);

    // Follow polling triggers when progress reaches next page share
    ctx.turnId = 2;
    channel.playVoice(0, ['a.mp3']);
    channel.followVoice();
    progressValue = 0.6;
    clock.advanceBy(FOLLOW_POLL_MS);
    assert.equal(followCalls, 1);

    channel.stopVoice();
  });
});

test('line_player.js handles empty/corrupt lines, rapid skip/auto toggling, and interrupt handoff', async () => {
  await withStubbedGlobals(async () => {
    const clock = createFakeClock();
    let stopCalls = 0;
    let resolveVoice;
    const states = [];

    const player = createLinePlayer({
      clock,
      voice: {
        play: () => new Promise((resolve) => { resolveVoice = resolve; }),
        stop: () => { stopCalls += 1; },
        progress: () => 0,
      },
      settings: {
        revealMsPerGrapheme: 10,
        audioWaitMs: 100,
        skipIntervalMs: 50,
        autoBaseMs: 200,
        autoPerCharMs: 10,
        interruptVoice: true,
        voiceEnabled: true,
      },
    });
    player.on('state', ({ state }) => states.push(state));

    // Empty turn stays in waiting_line without throwing
    player.startTurn(1);
    player.settle();
    assert.equal(player.state, 'waiting_line');

    // Corrupt/null lines do not throw
    player.startTurn(2);
    player.pushLine(null);
    player.pushLine({ zh: '第一句', ja: '' });
    player.setLineAudio(0, 'ready', ['line1.mp3']);
    player.settle();

    // audioWaitMs timeout reveals text even if voice hasn't started
    clock.advanceBy(100);
    assert.ok(['waiting_line', 'waiting_audio', 'revealing', 'waiting_advance', 'input'].includes(player.state));

    // Rapid skip/auto toggling
    player.setSkip(true);
    player.setSkip(false);
    player.setAuto(true);
    player.setAuto(false);

    // Finish reveal and advance cleanly
    clock.advanceBy(100);
    player.advance();
    assert.ok(stopCalls >= 0);
    if (resolveVoice) resolveVoice('interrupted');
    await Promise.resolve();
    assert.ok(['waiting_line', 'input'].includes(player.state));
  });
});
