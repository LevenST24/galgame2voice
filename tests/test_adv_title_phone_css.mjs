import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';

const css = readFileSync(new URL('../frontend/src/adv/title.css', import.meta.url), 'utf8')
  .replace(/\/\*[\s\S]*?\*\//g, '');

// Declarations of every rule that lists `selector`, later rules winning.
function decls(selector) {
  const out = {};
  for (const [, raw, body] of css.matchAll(/([^{}@]+)\{([^{}]*)\}/g)) {
    if (!raw.split(/,(?![^()]*\))/).some(s => s.trim() === selector)) continue;
    for (const part of body.split(';')) {
      const i = part.indexOf(':');
      if (i > 0) out[part.slice(0, i).trim()] = part.slice(i + 1).trim();
    }
  }
  return out;
}

// Evaluates values like max(12px, calc(22 * var(--u))) to px at one --u.
function px(value, u) {
  const js = value.replace(/var\(--u\)/g, String(u)).replace(/(\d)px/g, '$1')
    .replace(/\bcalc\(/g, '(').replace(/\bmax\(/g, 'Math.max(').replace(/\bmin\(/g, 'Math.min(');
  assert.match(js, /^[\d\s.()*+\-/,Mathaxinm]+$/, `cannot evaluate ${value}`);
  return Function(`return ${js}`)();
}

// --u is min(100vw / 1920, 100vh / 1080).
const DESKTOP = 1;
const PHONES = {
  'Android 800x360 sideways': 360 / 1080,
  'iPhone SE 667x375 sideways': 375 / 1080,
};

// selector, property, size at 1920x1080, smallest size on a phone
const ROWS = [
  ['.adv-title-screen .home-pill', 'font-size', 22, 12],
  ['.adv-title-screen .home-gear', 'font-size', 29, 16],
  ['.adv-title-screen .home-popover', 'font-size', 24, 12],
  ['.adv-title-screen .home-dropdown', 'font-size', 24, 12],
  ['.adv-title-screen .home-label', 'font-size', 22, 11],
  ['.adv-title-screen .home-primary', 'font-size', 30, 13],
  ['.home-recent-text', 'font-size', 26, 12],
  ['.home-recent-text > span', 'font-size', 22, 11],
  ['.adv-title-screen .adv-title-slot-meta', 'font-size', 24, 12],
  ['.adv-title-slot-title', 'font-size', 21, 11],
  ['.adv-title-slot-date', 'font-size', 21, 11],
  ['.adv-title-screen .home-link', 'font-size', 26, 12],
  ['.adv-title-screen .home-option', 'font-size', 26, 12],
  ['.home-step-copy b', 'font-size', 32, 13],
  ['.home-step-copy p', 'font-size', 23, 12],
  ['.adv-title-screen .home-step-button', 'font-size', 24, 12],
  ['.adv-title-screen .home-text-only', 'font-size', 23, 12],
  ['.adv-title-screen .home-pill', 'height', 44, 32],
  ['.adv-title-screen .home-gear', 'height', 44, 32],
  ['.adv-title-screen .home-gear', 'width', 44, 32],
  ['.adv-title-screen .home-demo-btn', 'font-size', 22, 12],
  ['.adv-title-screen .home-demo-btn', 'height', 44, 32],
  ['.adv-title-screen .home-demo-tag', 'font-size', 20, 11],
  ['.adv-title-screen .home-demo-quote', 'font-size', 28, 12],
  ['.adv-title-screen .home-demo-note', 'font-size', 21, 11],
];

const HIERARCHY_PAIRS = [
  ['.adv-title-screen .home-primary', '.adv-title-screen .home-link'],
  ['.home-recent-text', '.home-recent-text > span'],
  ['.adv-title-screen .adv-title-slot-meta', '.adv-title-slot-title'],
  ['.adv-title-screen .adv-title-slot-meta', '.adv-title-slot-date'],
  ['.home-step-copy b', '.home-step-copy p'],
];

test('home screen text and buttons stay readable and tappable on a phone held sideways', () => {
  const problems = [];
  for (const [phone, u] of Object.entries(PHONES)) {
    for (const [selector, prop, , floor] of ROWS) {
      const value = decls(selector)[prop];
      assert.ok(value, `no ${prop} for ${selector}`);
      const size = px(value, u);
      if (size < floor) problems.push(`${phone}: ${selector} ${prop} ${size.toFixed(1)}px < ${floor}px`);
    }
  }
  assert.deepEqual(problems, []);
});

test('phone floors keep primary titles and actions at least as large as paired secondary text', () => {
  const inversions = [];
  for (const [phone, u] of Object.entries(PHONES)) {
    for (const [primary, secondary] of HIERARCHY_PAIRS) {
      const primarySize = px(decls(primary)['font-size'], u);
      const secondarySize = px(decls(secondary)['font-size'], u);
      if (primarySize < secondarySize) {
        inversions.push(`${phone}: ${primary} (${primarySize.toFixed(1)}px) < ${secondary} (${secondarySize.toFixed(1)}px)`);
      }
    }
  }
  assert.deepEqual(inversions, []);
});

test('home screen keeps its desktop sizes at 1920x1080', () => {
  for (const [selector, prop, desktop] of ROWS) {
    assert.equal(px(decls(selector)[prop], DESKTOP), desktop, `${selector} ${prop}`);
  }
});
