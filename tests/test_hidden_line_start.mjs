import assert from 'node:assert/strict';
import { test, afterEach } from 'node:test';
import { StreamAudioController } from '../frontend/src/audio_player.js';
import { clearMemAudioCache } from '../frontend/src/cache.js';

const blob = () => new Blob([new Uint8Array([1, 2, 3])], { type: 'audio/wav' });
class AudioContextMock {
  state = 'running'; currentTime = 0; destination = {}; sources = []; resumes = 0; listeners = [];
  addEventListener(type, fn) { if (type === 'statechange') this.listeners.push(fn); }
  setState(state) { this.state = state; this.listeners.forEach(fn => fn({ type: 'statechange' })); }
  createGain() { return { gain: { value: 1, setValueAtTime() {}, cancelScheduledValues() {}, linearRampToValueAtTime() {} }, connect() {}, disconnect() {} }; }
  createBufferSource() {
    const source = { connect() {}, disconnect() {}, start(time) { this.time = time; }, stop() {}, finish() { this.onended?.(); } };
    this.sources.push(source); return source;
  }
  async decodeAudioData() { return { duration: 1 }; }
  async suspend() { this.state = 'suspended'; }
  // iOS: resume() does not settle while the page is in the background.
  resume() { this.resumes++; if (this.backgrounded) return new Promise(() => {}); this.state = 'running'; return Promise.resolve(); }
  async close() { this.state = 'closed'; }
}
const players = [];
afterEach(async () => {
  for (const p of players.splice(0)) await p.close();
  clearMemAudioCache(); delete globalThis.document; delete globalThis.window;
});

test('a line that starts while the phone screen is off waits for the page to come back instead of being reported blocked', async t => {
  const docListeners = [];
  globalThis.document = { hidden: false, visibilityState: 'visible',
    addEventListener(type, fn) { if (type === 'visibilitychange') docListeners.push(fn); }, removeEventListener() {} };
  globalThis.window = { AudioContext: AudioContextMock };
  globalThis.fetch = async () => new Response(blob());
  const errors = [];
  const p = new StreamAudioController({ fetchTimeoutMs: 500, onError: e => errors.push(e) });
  players.push(p); p.ensureContext();

  // Player sent a message, then locked the phone while waiting. iOS interrupts the context.
  globalThis.document.hidden = true; globalThis.document.visibilityState = 'hidden';
  docListeners.forEach(fn => fn());
  p.ctx.backgrounded = true; p.ctx.setState('interrupted');

  t.mock.timers.enable({ apis: ['setTimeout'] });
  let outcome;
  p.playLine(0, ['/first-line.wav']).then(v => { outcome = v; }); // first line of the reply arrives
  t.mock.timers.tick(1500);
  for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r));

  assert.equal(outcome, undefined, `line settled as "${outcome}" while the page was hidden`);
  assert.equal(errors.length, 0, `showed: ${errors[0]?.message}`);
  assert.equal(p.ctx.resumes, 0, 'no wake-up tried while the screen is off');

  // The player unlocks the phone: audio wakes and the line plays.
  p.ctx.backgrounded = false;
  globalThis.document.hidden = false; globalThis.document.visibilityState = 'visible';
  docListeners.forEach(fn => fn());
  for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r));
  assert.equal(p.ctx.state, 'running');
  assert.ok(p.ctx.sources.length > 0, 'the line is scheduled once the page is back');
  assert.equal(errors.length, 0);
});

test('stopping a line while the screen is off ends the wait', async () => {
  const docListeners = [];
  globalThis.document = { hidden: true, visibilityState: 'hidden',
    addEventListener(type, fn) { if (type === 'visibilitychange') docListeners.push(fn); },
    removeEventListener(type, fn) { const i = docListeners.indexOf(fn); if (i !== -1) docListeners.splice(i, 1); } };
  globalThis.window = { AudioContext: AudioContextMock };
  globalThis.fetch = async () => new Response(blob());
  const errors = [];
  const p = new StreamAudioController({ fetchTimeoutMs: 500, onError: e => errors.push(e) });
  players.push(p); p.ensureContext();
  p.ctx.backgrounded = true; p.ctx.setState('interrupted');
  const pending = p.playLine(0, ['/first-line.wav']);
  await new Promise(r => setImmediate(r));
  p.stopLine({ fadeMs: 0 });
  const outcome = await pending;
  assert.notEqual(outcome, 'blocked');
  assert.equal(errors.length, 0);
  assert.equal(p.ctx.resumes, 0);
});
