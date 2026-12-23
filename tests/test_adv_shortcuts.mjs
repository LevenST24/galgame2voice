import assert from 'node:assert/strict';
import test from 'node:test';
import { createShortcuts, decide } from '../frontend/src/adv/shortcuts.js';
import { fakeClock, fakeDocument } from './helpers/adv_dom.mjs';
import { mountApp } from './helpers/adv_log_app.mjs';

const key = (name, extra = {}) => ({ type: 'keydown', key: name, ...extra });
const click = { type: 'click', button: 0 }, rightClick = { type: 'contextmenu' };
const wheelUp = { type: 'wheel', deltaY: -100 };

test('every shortcut does its own thing on the stage', () => {
  for (const [event, action, context] of [
    [key('a'), 'toggle_auto'], [key('A'), 'toggle_auto'], [key('F6'), 'toggle_auto'],
    [key('f'), 'toggle_skip'], [key('F7'), 'toggle_skip'],
    [key('r'), 'log'], [key('F5'), 'log'], [key('F5'), null, { stageFocused: false }],
    [key('h'), 'toggle_hide'], [key('t'), 'input'], [key('F8'), 'settings'], [key('F9'), 'replay_voice'],
    [key('x'), 'swap_languages'], [key('x'), null, { subtitleNone: true }],
    [key('Enter'), 'advance'], [key(' '), 'advance'], [click, 'advance'], [rightClick, 'toggle_hide'],
    [key('k', { ctrlKey: true }), 'new_session'], [key('K', { metaKey: true }), 'new_session'],
    [key('Escape'), 'stop'], [key('Escape'), 'close_overlay', { overlayOpen: true }],
    [wheelUp, 'log'], [{ type: 'wheel', deltaY: 100 }, null], [{ ...wheelUp, ctrlKey: true }, null],
    [key('b'), null], [key('Tab'), null], [key('a', { ctrlKey: true }), null], [{ ...click, button: 1 }, null],
  ]) assert.equal(decide(event, { stageFocused: true, ...context }), action, JSON.stringify([event, context]));
});

test('typing, choosing a Chinese candidate and an open window keep their keys to themselves', () => {
  const letters = ['a', 'f', 'r', 'h', 'x', 't', 'F6', 'F7', 'F9', 'Enter', ' ', 'Control'].map(name => key(name));
  for (const event of [...letters, click, rightClick, wheelUp]) {
    for (const context of [{ inInput: true }, { overlayOpen: true }]) {
      assert.equal(decide(event, { stageFocused: true, ...context }), null, JSON.stringify([event, context]));
    }
  }
  assert.equal(decide(key('F8'), { inInput: true }), 'settings');
  for (const composing of [{ isComposing: true }, { keyCode: 229 }]) {
    for (const name of ['Enter', 'a', 'F8', 'Escape']) assert.equal(decide(key(name, composing), {}), null);
  }
  const doc = fakeDocument();
  for (const [tag, attribute] of [['button'], ['a', 'href'], ['select'], ['div', 'contenteditable']]) {
    const control = doc.createElement(tag), child = doc.createElement('span');
    if (attribute) control.setAttribute(attribute, '');
    control.appendChild(child);
    for (const name of ['Enter', ' ']) assert.equal(decide(key(name, { target: child }), {}), null, tag);
  }
});

test('any of the usual ways brings a hidden window back', () => {
  for (const event of [click, rightClick, key('Enter'), key(' '), key('h'), key('Escape')]) {
    assert.equal(decide(event, { hidden: true, playerInput: true }), 'unhide', JSON.stringify(event));
  }
  assert.equal(decide(key('t'), { hidden: true }), null);
});

test('a held key switches once, but holding Enter reads on', () => {
  const held = (name, context, extra) => {
    let swallowed = false;
    const action = decide(key(name, { repeat: true, preventDefault: () => { swallowed = true; }, ...extra }), context);
    return [action, swallowed];
  };
  for (const name of ['a', 'F5', 'F7', 'Escape']) {
    assert.deepEqual(held(name, { stageFocused: true }), [null, true], name);
  }
  assert.deepEqual(held('F5', { stageFocused: true, overlayOpen: true }), [null, true]);
  assert.deepEqual(held('F5', { overlayOpen: true }), [null, false], 'the browser may still reload');
  assert.deepEqual(held('k', {}, { ctrlKey: true }), [null, true]);
  assert.deepEqual(held('k', { overlayOpen: true }, { ctrlKey: true, repeat: false }), [null, true]);
  assert.deepEqual(held('Enter', {}), ['advance', false]);
});

function stageShortcuts() {
  const doc = fakeDocument(), clock = fakeClock(), actions = [], context = { stageFocused: true };
  const add = (parent, className, tag = 'div') => {
    const element = doc.createElement(tag);
    element.className = className;
    return parent.appendChild(element);
  };
  const shell = add(doc.body, 'adv-shell'), stage = add(shell, 'adv-stage');
  const onAction = action => actions.push(action);
  const shortcuts = createShortcuts(shell, { clock, getContext: () => context, onAction });
  const send = (type, extra, target = stage) => !target.dispatchEvent({ type, ...extra });
  return { doc, clock, actions, context, shell, stage, add, shortcuts, send };
}

test('a click on the stage reads on once; menus, the input box and the black border do not', () => {
  const h = stageShortcuts();
  h.send('click', click, h.shell);
  h.send('click', click, h.add(h.stage, 'adv-quick-menu'));
  h.send('click', click, h.add(h.stage, 'adv-player-textarea', 'textarea'));
  assert.deepEqual(h.actions, []);
  assert.equal(h.send('click', click, h.add(h.stage, 'adv-layer-bg')), true);
  assert.deepEqual(h.actions, ['advance']);
  assert.equal(h.send('keydown', { key: 'b' }), false, 'other keys stay with the browser');
  h.shortcuts.destroy();
  h.send('click', click);
  assert.deepEqual(h.actions, ['advance']);
});

test('a long touch hides the window without reading on', () => {
  const h = stageShortcuts();
  const touch = { pointerType: 'touch', clientX: 5, clientY: 5 };
  h.send('pointerdown', touch);
  h.send('pointermove', { ...touch, clientX: 50 });
  h.clock.tick(600);
  assert.deepEqual(h.actions, [], 'a swipe is not a long touch');
  h.send('pointerdown', touch);
  h.clock.tick(500);
  h.send('pointerup', touch);
  h.send('click', click);
  assert.deepEqual(h.actions, ['toggle_hide']);
  h.send('pointerdown', touch);
  h.send('contextmenu');
  h.send('click', click);
  h.clock.tick(500);
  assert.deepEqual(h.actions, ['toggle_hide', 'toggle_hide'], 'nor when the browser opens its menu first');
});

test('Ctrl held alone fast-forwards; as part of a shortcut or behind a window it does not', () => {
  const h = stageShortcuts();
  const ctrl = extra => h.send('keydown', { key: 'Control', ctrlKey: true, ...extra });
  ctrl();
  h.clock.tick(279);
  assert.deepEqual(h.actions, []);
  h.clock.tick(1);
  h.send('keydown', { key: 'c', ctrlKey: true });
  assert.deepEqual(h.actions, ['skip-hold-start', 'skip-hold-end']);
  h.actions.length = 0;
  for (const cancel of [
    () => h.send('keydown', { key: '=', ctrlKey: true }),
    () => h.send('wheel', { deltaY: 100, ctrlKey: true }, h.doc.body),
    () => h.send('keyup', { key: 'Control' }),
    () => h.send('blur'),
    () => { h.context.overlayOpen = true; },
  ]) {
    ctrl();
    h.clock.tick(100);
    cancel();
    h.clock.tick(1000);
    h.context.overlayOpen = false;
    h.send('keyup', { key: 'Control' });
  }
  ctrl({ shiftKey: true });
  h.clock.tick(1000);
  assert.ok(!h.actions.includes('skip-hold-start'));
});

test('F5, R and the wheel open 记录 on the real stage; leaving it reads nothing on', t => {
  const h = mountApp(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  h.start();
  h.line(0);
  h.line(1);
  h.stage.focus();
  const press = (name, target = h.stage, extra = {}) => !target.dispatchEvent(key(name, extra));
  assert.equal(press('F5'), true);
  assert.equal(press('F5', h.doc.activeElement, { repeat: true }), true, 'a held F5 is swallowed');
  assert.equal(press('F5', h.doc.activeElement), false, 'a fresh one still reloads');
  press('Escape');
  assert.equal(h.app.backlog, null);
  h.stage.dispatchEvent({ ...wheelUp });
  const list = h.app.backlog.listElement;
  Object.assign(list, { scrollHeight: 200, clientHeight: 100, scrollTop: 100 });
  list.dispatchEvent({ type: 'wheel', deltaY: 50, ctrlKey: true });
  assert.ok(h.app.backlog, 'zooming leaves it open');
  list.dispatchEvent({ type: 'wheel', deltaY: 50 });
  assert.equal(h.app.backlog, null);
  press('r');
  h.app.backlog.closeButton.click();
  assert.deepEqual([h.app.backlog, h.app.player.state, h.app.player.currentIndex], [null, 'waiting_advance', 0]);
  press('x');
  assert.equal(h.q('.adv-primary-text').textContent, '「こんにちは。」');
  h.done('error', { error: '断开' });
  const message = h.q('.adv-error-message');
  message.scrollHeight = message.clientHeight + 1;
  message.dispatchEvent({ ...wheelUp });
  assert.equal(h.app.backlog, null, 'a long error is scrolled instead');
});
