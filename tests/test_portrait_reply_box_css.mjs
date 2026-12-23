import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';

// On an upright phone the reply box takes the whole row and its buttons sit on a row below it.
// Everything above them is placed by hand, so the heights have to add up.
const css = readFileSync(new URL('../frontend/src/adv/app.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
const start = css.indexOf('@media (orientation: portrait)');
const portrait = css.slice(start, css.indexOf('@media (max-width: 720px)', start));
const rule = selector => {
  const at = portrait.indexOf(`${selector} {`);
  assert.ok(at >= 0, `no portrait rule for ${selector}`);
  return portrait.slice(at, portrait.indexOf('}', at));
};
const pixels = (selector, name) => Number(new RegExp(`${name}:\\s*(\\d+)px`).exec(rule(selector))?.[1]);

const ROOT = '.adv-textbox-root:has(.adv-player-input-wrap:not(.is-hidden))';
const BOX = 48; // two 18px rows, padding and border on a phone

test('the reply box gets a full row and finger-sized buttons', () => {
  assert.match(rule('.adv-player-input-wrap'), /flex-wrap:\s*wrap/);
  assert.match(rule('.adv-player-textarea'), /flex-basis:\s*100%/);
  assert.ok(pixels('.adv-player-controls button', 'height') >= 40);
});

test('the name, the picked picture and the suggested lines stay clear of the reply box', () => {
  const controls = pixels('.adv-player-controls button', 'height');
  const gap = pixels('.adv-player-input-wrap', 'gap');
  const column = pixels('.adv-shell .adv-stage .adv-layer-textbox .adv-textbox-root .adv-text-column', 'bottom');
  const boxTop = column + controls + gap + BOX;
  const name = pixels(ROOT, '--name-y');
  assert.ok(name >= boxTop, `name at ${name}px, box top at ${boxTop}px`);
  assert.match(rule('.adv-shell .adv-stage .adv-layer-textbox .adv-textbox-root .adv-name-plate'), /bottom:\s*var\(--name-y,/);
  assert.ok(pixels('.adv-choices', 'bottom') >= name + 28);
  // The picture hangs from its button.
  assert.ok(column + controls + pixels(ROOT, '--pic-y') >= name + 28);
  assert.match(readFileSync(new URL('../frontend/src/adv/picture_pick.js', import.meta.url), 'utf8'), /var\(--pic-y,\s*10px\)/);
});

test('「全部会话」 lies over the home page\'s top bar, whose buttons would cover 返回', () => {
  const title = readFileSync(new URL('../frontend/src/adv/title.css', import.meta.url), 'utf8');
  const phone = title.slice(title.indexOf('@media (orientation: portrait)'));
  const above = Number(/\.adv-title-load \{[^}]*z-index:\s*(\d+)/.exec(phone)?.[1]);
  assert.ok(above > Number(/\.home-topbar \{[^}]*z-index:\s*(\d+)/.exec(title)[1]));
});
