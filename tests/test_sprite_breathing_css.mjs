import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { MOTIONS } from '../frontend/src/adv/sprite_layers.js';

const css = readFileSync(new URL('../frontend/src/adv/sprite.css', import.meta.url), 'utf8');

// An `animation` declaration of its own would replace the breathing, so the breath would stop
// and the body jump when the motion ends. A motion only names itself in --adv-motion.
test('every body motion plays beside the breathing animation', () => {
  assert.match(css, /animation: adv-breathe \d+ms ease-in-out infinite, var\(--adv-motion, none\) ease-in-out forwards;/);
  for (const motion of MOTIONS) {
    assert.match(css, new RegExp(`\\.adv-motion-${motion} \\{ --adv-motion: adv-${motion} \\d+ms; \\}`), motion);
  }
});

test('breathing leaves transform to the body motions', () => {
  const [, frames] = css.match(/@keyframes adv-breathe \{(.*)\}/);
  assert.match(frames, /scale: /);
  assert.doesNotMatch(frames, /transform/);
});
