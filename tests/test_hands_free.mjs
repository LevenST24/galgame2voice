import assert from 'node:assert/strict';
import test from 'node:test';
import { createHandsFree, getHandsFree, setHandsFree, SILENCE_NOTICE } from '../frontend/src/adv/hands_free.js';
import { fakeClock, fakeDocument } from './helpers/adv_dom.mjs';

const TICK = 250;

function talk({ on = true } = {}) {
  const clock = fakeClock(), input = fakeDocument().createElement('textarea');
  input.value = '';
  const world = { listening: false, busy: false, away: false, opened: 0, notices: [], session: { id: 's1', messages: [] } };
  const player = { state: 'input', auto: false, turned: 0, setAuto(value) { this.auto = value; this.turned += 1; } };
  const mic = createHandsFree({
    clock, player, input, isOn: () => on, getSession: () => world.session, notice: text => world.notices.push(text),
    isListening: () => world.listening, mayListen: () => !world.busy, isAway: () => world.away,
    listen: () => { world.opened += 1; world.listening = true; return true; },
  });
  /** The player taps the microphone, says something, and it is sent. */
  const say = () => {
    world.listening = false;
    world.busy = true;
    player.state = 'waiting_line';
    clock.tick(TICK);
  };
  const replyEnds = () => { player.state = 'input'; player.auto = false; clock.tick(TICK); };
  world.listening = true;
  mic.pressed(true);
  return { clock, input, world, player, mic, say, replyEnds };
}

test('the reply turns its own pages, and the microphone opens again once the voice has ended', () => {
  const { clock, world, player, say, replyEnds } = talk();
  for (let turn = 1; turn <= 3; turn += 1) {
    say();
    assert.equal(player.auto, true);
    replyEnds();
    assert.equal(world.opened, turn - 1, 'the last line is still being spoken');
    world.busy = false;
    clock.tick(TICK);
    assert.equal(world.opened, turn);
  }
});

test('automatic play turned off by hand stays off for that reply', () => {
  const { clock, player, say } = talk();
  say();
  player.auto = false;
  clock.tick(10 * TICK);
  assert.equal(player.turned, 1);
});

test('silence is waited out three times, and then the microphone stays closed', () => {
  const { clock, world, mic } = talk();
  for (let round = 0; round < 6; round += 1) {
    if (round < 3) assert.equal(mic.trouble('no-speech'), true, 'no error is shown between the rounds');
    world.listening = false;
    clock.tick(TICK);
  }
  assert.equal(world.opened, 2);
  assert.deepEqual(world.notices, [SILENCE_NOTICE]);
  assert.equal(mic.trouble('no-speech'), false);
});

test('it ends when the player types, taps the microphone in silence, leaves, or something goes wrong', () => {
  const ends = {
    typing: ({ input }) => input.dispatchEvent({ type: 'input' }),
    tap: ({ mic }) => mic.pressed(false),
    away: ({ world, clock }) => { world.away = true; clock.tick(TICK); world.away = false; },
    'another chat': ({ world }) => { world.session = { id: 's2', messages: [] }; },
    'a failed reply': ({ world }) => { world.session.messages.push({ role: 'user', failed: {} }); },
    'no permission': ({ mic }) => assert.equal(mic.trouble('not-allowed'), false),
    closing: ({ mic }) => mic.destroy(),
  };
  for (const [name, end] of Object.entries(ends)) {
    const stage = talk();
    end(stage);
    stage.world.listening = false;
    stage.clock.tick(20 * TICK);
    assert.equal(stage.world.opened, 0, name);
  }
});

test('a tap that only finishes the sentence goes on, and words waiting in the box are left alone', () => {
  const { clock, input, world, mic, say, replyEnds } = talk();
  input.value = '今天好累';
  mic.pressed(false);
  world.listening = false;
  clock.tick(4 * TICK);
  assert.equal(world.opened, 0);
  input.value = '';
  say();
  world.busy = false;
  replyEnds();
  assert.equal(world.opened, 1);
});

test('it is off unless chosen, and the choice is kept', t => {
  const off = talk({ on: false });
  off.world.listening = false;
  off.clock.tick(20 * TICK);
  assert.equal(off.world.opened, 0);
  const kept = new Map(), before = globalThis.localStorage;
  globalThis.localStorage = { getItem: key => kept.get(key) ?? null, setItem: (key, value) => kept.set(key, value) };
  t.after(() => { globalThis.localStorage = before; });
  assert.equal(getHandsFree(), false);
  setHandsFree(true);
  assert.equal(getHandsFree(), true);
});
