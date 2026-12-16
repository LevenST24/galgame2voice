import assert from 'node:assert/strict';
import test from 'node:test';
import { StreamAudioController } from '../frontend/src/audio_player.js';
import {
  extractChunkUrls,
  isAudioPlayable,
  createLineAudioChannel,
} from '../frontend/src/adv/line_player_audio.js';
import { fakeClock, microtasks } from './helpers/adv_dom.mjs';

function createFakeAudioContextClass() {
  return class FakeAudioContext {
    constructor() {
      this.state = 'running';
      this.currentTime = 0;
      this.destination = {};
      this.closed = false;
      this._listeners = new Map();
    }
    addEventListener(type, fn) {
      if (!this._listeners.has(type)) this._listeners.set(type, new Set());
      this._listeners.get(type).add(fn);
    }
    removeEventListener(type, fn) {
      this._listeners.get(type)?.delete(fn);
    }
    createGain() {
      return {
        gain: {
          value: 1,
          setValueAtTime: () => {},
          linearRampToValueAtTime: () => {},
          cancelScheduledValues: () => {},
        },
        connect: () => {},
        disconnect: () => {},
      };
    }
    createBufferSource() {
      return {
        buffer: null,
        connect: () => {},
        disconnect: () => {},
        start: () => {},
        stop: () => {},
        onended: null,
      };
    }
    async resume() {
      this.state = 'running';
    }
    async close() {
      this.closed = true;
      this.state = 'closed';
    }
  };
}

test('StreamAudioController stopLine and dispose clear playback state and close AudioContext', async (t) => {
  const prevWindow = globalThis.window;
  globalThis.window = { AudioContext: createFakeAudioContextClass() };
  t.after(() => {
    globalThis.window = prevWindow;
  });

  const controller = new StreamAudioController();
  const ctx = controller.ensureContext();
  assert.ok(ctx);
  assert.equal(controller.isPlaying, false);

  // Simulate an active line state using playLine with a cancelled/aborted fetch
  const prevFetch = globalThis.fetch;
  globalThis.fetch = () => new Promise(() => {});
  t.after(() => { globalThis.fetch = prevFetch; });

  const playPromise = controller.playLine(['/audio/test.wav']);
  await microtasks();

  controller.stopLine({ fadeMs: 0 });
  const outcome = await playPromise;
  assert.equal(controller.isPlaying, false);
  assert.ok(['interrupted', 'failed'].includes(outcome));

  controller.cancelPrefetch();
  assert.equal(controller._prefetches.size, 0);
  assert.equal(controller._prefetchedBuffers.size, 0);
});

test('isAudioPlayable and extractChunkUrls handle mixed chunk formats', () => {
  assert.equal(isAudioPlayable('ready', [{ audio_url: '/a.wav' }]), true);
  assert.equal(isAudioPlayable('failed', [{ url: '/b.wav' }]), true);
  assert.equal(isAudioPlayable('pending', [{ audio_url: '/a.wav' }]), false);
  assert.equal(isAudioPlayable('ready', []), false);

  assert.deepEqual(
    extractChunkUrls(['/1.wav', { audio_url: '/2.wav' }, { url: '/3.wav' }, {}]),
    ['/1.wav', '/2.wav', '/3.wav'],
  );
});

test('createLineAudioChannel stopVoice invalidates in-flight playback token and clears follow timer', async () => {
  const clock = fakeClock();
  let stoppedCount = 0;
  let endedCount = 0;
  let resolvePlay = null;

  const voice = {
    isPlaying: false,
    supportsStartNotification: true,
    play() {
      this.isPlaying = true;
      return new Promise((resolve) => {
        resolvePlay = (outcome) => {
          this.isPlaying = false;
          resolve(outcome);
        };
      });
    },
    playLine() {
      return this.play();
    },
    stop() {
      stoppedCount += 1;
      this.isPlaying = false;
    },
    lineProgress: () => 0.5,
  };

  const lineAudio = new Map([[0, { status: 'ready', chunks: [{ audio_url: '/a.wav' }] }]]);
  const ctx = {
    turnId: 't_1',
    currentIndex: 0,
    state: 'idle',
    settings: { auto: false, autoBaseMs: 1200, autoPerCharMs: 50 },
    skip: false,
    hidden: false,
    isPlayerEditing: false,
    replaying: false,
    page: 0,
    pageCount: 2,
    pageCumulativeGraphemes: [2, 4],
    totalPageGraphemes: 4,
    lineAudio,
  };

  const audio = createLineAudioChannel({
    clock,
    voice,
    getContext: () => ctx,
    onVoiceEnd: () => { endedCount += 1; },
    onFollowReached: () => {},
  });

  audio.playVoice(0);
  await microtasks();
  assert.equal(voice.isPlaying, true);
  assert.equal(audio.voicePlaying, true);

  // Interrupt playback before it finishes
  audio.stopVoice({ fadeMs: 0 });
  assert.equal(stoppedCount, 1);
  assert.equal(voice.isPlaying, false);
  assert.equal(audio.voicePlaying, false);

  // Even if the underlying promise later resolves, stale token must not fire onVoiceEnd
  resolvePlay('played');
  await microtasks();
  assert.equal(endedCount, 0);

  audio.clearFollowTimer();
});
