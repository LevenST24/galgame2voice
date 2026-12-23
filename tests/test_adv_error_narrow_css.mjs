import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { createShortcuts } from '../frontend/src/adv/shortcuts.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const advCss = readFileSync(new URL('../frontend/src/adv/adv.css', import.meta.url), 'utf8');
const interfaceCss = readFileSync(new URL('../frontend/src/interface.css', import.meta.url), 'utf8');

// Declarations of the rules whose selector is exactly one of `selectors`, later rules winning.
function decls(...selectors) {
  const out = {};
  for (const css of [advCss, interfaceCss]) {
    for (const [, raw, body] of css.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}@]+)\{([^{}]*)\}/g)) {
      if (!raw.split(/,(?![^()]*\))/).some(s => selectors.includes(s.trim()))) continue;
      for (const part of body.split(';')) { const i = part.indexOf(':'); if (i > 0) out[part.slice(0, i).trim()] = part.slice(i + 1).trim(); }
    }
  }
  return out;
}

const stage = sel => [sel, `.adv-stage:not(.is-home) ${sel}`];
const sendBtns = ['.adv-player-mic-btn', '.adv-player-send-btn', '.adv-stage:not(.is-home) :is(.adv-player-mic-btn, .adv-player-send-btn)'];

// Evaluates a CSS length such as max(13px, calc(20 * var(--u))) to px at one --u, with lines of the usual size (--t = --u).
function px(value, u, em = 16) {
  const js = value.replace(/var\(--[ut]\)/g, String(u)).replace(/([\d.]+)em\b/g, `($1 * ${em})`).replace(/(\d)px/g, '$1')
    .replace(/\bcalc\(/g, '(').replace(/\bmax\(/g, 'Math.max(').replace(/\bmin\(/g, 'Math.min(');
  assert.match(js, /^[\d\s.()*+\-/,Mathaxinm]+$/, `cannot evaluate ${value}`);
  return Function(`return ${js}`)();
}

// 800x360 and 667x375 held sideways
const PHONES = [360 / 1080, 375 / 1080];

test('failed-reply text, its buttons and the send / mic buttons have phone floors', () => {
  assert.match(decls(...stage('.adv-error-wrap'))['font-size'] || '', /^max\(13px,\s*calc\(20 \* var\(--u\)\)\)$/);
  assert.match(decls(...stage('.adv-error-btn'))['font-size'] || '', /^max\(12px,\s*calc\(16 \* var\(--u\)\)\)$/);
  const send = decls(...sendBtns);
  for (const side of ['width', 'height']) assert.match(send[side] || '', /^max\(32px,\s*calc\(48 \* var\(--u\)\)\)$/);
  // The LOG's own copy keeps its rule.
  assert.equal(decls('.adv-stage:not(.is-home) .adv-log-text-wrap .adv-error-btn')['font-size'], 'max(12px, calc(18 * var(--u)))');
});

test('a long failed-reply message wraps beside buttons that stay on one line', () => {
  const message = decls(...stage('.adv-error-message'));
  assert.equal(message['min-width'], '0');
  assert.equal(message['overflow-wrap'], 'anywhere');
  assert.equal(decls(...stage('.adv-error-actions')).flex, 'none');
  assert.equal(decls(...stage('.adv-error-btn'))['white-space'], 'nowrap');
});

test('two lines of the failed-reply message fit above the quick menu on a sideways phone', () => {
  const wrap = decls(...stage('.adv-error-wrap'));
  const message = decls(...stage('.adv-error-message'));
  const top = decls('.adv-text-column').top;
  const menu = decls(...stage('.adv-quick-menu-strip')).height;
  const border = Number(/^([\d.]+)px/.exec(wrap.border)[1]);
  const [padY] = wrap.padding.match(/[a-z-]*\((?:[^()]|\([^()]*\))*\)|[^\s()]+/g);
  assert.ok(['auto', 'scroll'].includes(message['overflow-y']), 'a longer message scrolls instead of being cut off');
  for (const u of PHONES) {
    const font = px(wrap['font-size'], u);
    const line = font * Number(message['line-height']);
    const shown = px(message['max-height'], u, font);
    assert.ok(shown >= 2 * line - 0.01, `only ${(shown / line).toFixed(2)} lines show at --u=${u.toFixed(3)}`);
    const box = shown + 2 * px(padY, u) + 2 * border;
    const room = 1080 * u - px(menu, u) - px(top, u);
    assert.ok(box <= room, `error box ${box.toFixed(1)}px > ${room.toFixed(1)}px at --u=${u.toFixed(3)}`);
  }
});

test('wheeling up inside a scrollable failed-reply message scrolls it instead of opening LOG', () => {
  const doc = fakeDocument();
  const stage = doc.createElement('div'); stage.className = 'adv-stage';
  const wrap = doc.createElement('div'); wrap.className = 'adv-error-wrap';
  const msg = doc.createElement('span'); msg.className = 'adv-error-message';
  wrap.appendChild(msg);
  stage.appendChild(wrap);
  const actions = [];
  const shortcuts = createShortcuts(stage, {
    getContext: () => ({ stage, overlayOpen: false, hidden: false }),
    onAction: a => actions.push(a),
  });
  try {
    // Overflowing message: wheeling up stays native whether scrolled down or at the top.
    msg.clientHeight = 34; msg.scrollHeight = 85; msg.scrollTop = 30;
    let prevented = false;
    msg.dispatchEvent({ type: 'wheel', deltaY: -40, target: msg, preventDefault() { prevented = true; } });
    assert.equal(prevented, false);
    assert.deepEqual(actions, []);

    msg.scrollTop = 0;
    msg.dispatchEvent({ type: 'wheel', deltaY: -40, target: msg, preventDefault() { prevented = true; } });
    assert.equal(prevented, false);
    assert.deepEqual(actions, []);

    // A short message that does not scroll still opens LOG on wheel-up.
    msg.scrollHeight = 34;
    msg.dispatchEvent({ type: 'wheel', deltaY: -40, target: msg, preventDefault() { prevented = true; } });
    assert.equal(prevented, true);
    assert.deepEqual(actions, ['log']);
  } finally {
    shortcuts.destroy();
  }
});
