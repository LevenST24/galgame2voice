import assert from 'node:assert/strict';
import test from 'node:test';
import { createIdleOpening } from '../frontend/src/adv/idle_opening.js';
import { fakeClock, fakeDocument } from './helpers/adv_dom.mjs';

const MINUTE = 60000;

function quiet(setting = '2') {
  const doc = fakeDocument(), clock = fakeClock(), said = [];
  const stage = { ready: true, messages: [{ role: 'user', content: '早' }, { role: 'assistant', content: '早安' }] };
  const idle = createIdleOpening({ doc, clock, isReady: () => stage.ready, getMessages: () => stage.messages, now: () => clock.now(),
    speak: text => { said.push(text); stage.messages.push({ role: 'user', content: text }, { role: 'assistant', content: '在想什么？' }); } });
  idle.configure(setting);
  return { doc, clock, said, stage, idle };
}

test('the character speaks once after the chosen quiet time, then waits for the player', () => {
  const { clock, said, stage } = quiet();
  clock.tick(2 * MINUTE - 1);
  assert.deepEqual(said, []);
  clock.tick(1);
  assert.deepEqual(said, ['……']);
  clock.tick(60 * MINUTE);
  assert.equal(said.length, 1, 'a page left open must not go on asking the model');
  stage.messages.push({ role: 'user', content: '没什么' }, { role: 'assistant', content: '嗯' });
  clock.tick(2 * MINUTE);
  assert.equal(said.length, 2);
});

test('it is off unless chosen, and stops when turned off or closed', () => {
  const off = quiet('off');
  off.clock.tick(60 * MINUTE);
  assert.deepEqual(off.said, []);
  for (const end of [idle => idle.configure('off'), idle => idle.destroy()]) {
    const on = quiet('2');
    on.clock.tick(MINUTE);
    end(on.idle);
    on.clock.tick(60 * MINUTE);
    assert.deepEqual(on.said, []);
  }
});

test('typing starts the wait over, and nothing is said while the stage is busy, hidden or unanswered', () => {
  const { doc, clock, said, stage } = quiet();
  clock.tick(MINUTE);
  doc.dispatchEvent({ type: 'keydown', key: 'a' });
  clock.tick(MINUTE);
  assert.deepEqual(said, []);
  stage.ready = false;
  clock.tick(10 * MINUTE);
  stage.ready = true;
  doc.visibilityState = 'hidden';
  clock.tick(10 * MINUTE);
  doc.visibilityState = 'visible';
  stage.messages.push({ role: 'user', content: '在吗', failed: { error: '断开' } });
  clock.tick(10 * MINUTE);
  assert.deepEqual(said, []);
  stage.messages.pop();
  clock.tick(2 * MINUTE);
  assert.deepEqual(said, ['……']);
});

test('back after hours, the character says hello within seconds, once', () => {
  const HOUR = 60 * MINUTE;
  const { doc, clock, said, stage } = quiet();
  // The last visit ended with the character's own unanswered words.
  stage.messages = [{ role: 'user', content: '……', ts: -5 * HOUR }, { role: 'assistant', content: '在吗？', ts: -5 * HOUR }];
  doc.dispatchEvent({ type: 'pointerdown' });
  clock.tick(4000);
  doc.dispatchEvent({ type: 'input' });
  clock.tick(4999);
  assert.deepEqual(said, [], 'typing first keeps the character quiet');
  clock.tick(1);
  assert.deepEqual(said, ['……']);
  clock.tick(3 * HOUR);
  assert.equal(said.length, 1);
});

test('a hello that could not be sent is not tried over and over', () => {
  const { doc, clock, said, stage } = quiet();
  const old = [{ role: 'user', content: '……', ts: -300 * MINUTE }, { role: 'assistant', content: '在吗？', ts: -300 * MINUTE }];
  stage.messages = old;
  doc.dispatchEvent({ type: 'pointerdown' });
  clock.tick(5000);
  stage.messages = old.slice(0, 2);
  clock.tick(10 * MINUTE);
  assert.deepEqual(said, ['……']);
});

test('a short break, an unanswered question or the setting being off brings no hello', () => {
  for (const [setting, message] of [
    ['2', { role: 'assistant', content: '嗯', ts: -3 * 60 * MINUTE }],
    ['2', { role: 'user', content: '在吗', ts: -9 * 60 * MINUTE }],
    ['off', { role: 'assistant', content: '嗯', ts: -9 * 60 * MINUTE }],
  ]) {
    const { doc, clock, said, stage } = quiet(setting);
    stage.messages = [message];
    doc.dispatchEvent({ type: 'pointerdown' });
    clock.tick(MINUTE);
    assert.deepEqual(said, []);
  }
});
