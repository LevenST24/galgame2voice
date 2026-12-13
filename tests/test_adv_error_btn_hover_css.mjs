import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';

// Stylesheets in the order frontend/index.html loads them (adv.css @imports title, config, background first).
const files = ['styles.css', 'adv/title.css', 'adv/config.css', 'adv/background.css', 'adv/adv.css', 'adv/sprite.css', 'adv/app.css', 'interface.css'];
const rules = files.flatMap(f => [...readFileSync(new URL(`../frontend/src/${f}`, import.meta.url), 'utf8')
  .replace(/\/\*[\s\S]*?\*\//g, '')
  .matchAll(/([^{}@]+)\{([^{}]*)\}/g)]
  .map(([, sel, body]) => ({ f, sels: sel.split(/,(?![^()]*\))/).map(s => s.trim()), body })));

function background(body) {
  let out;
  for (const part of body.split(';')) {
    const i = part.indexOf(':');
    if (i > 0 && /^background(-color)?$/.test(part.slice(0, i).trim())) out = part.slice(i + 1).trim();
  }
  return out;
}

// Before #1286 the stage dressing `.adv-stage:not(.is-home) .adv-error-btn` (0,3,0) outranked the legacy
// `.adv-error-btn:hover { background: rgba(180, 30, 40, 1) }` (0,2,0), so the secondary button of a failed
// reply ("去设置") kept its quiet glass pill on hover. Flattening the dressing to `.adv-error-btn` (0,1,0)
// let the old crimson hover through.
test('secondary failed-reply button keeps its night-glass pill on hover (no crimson flash)', () => {
  const base = rules.filter(r => r.sels.includes('.adv-error-btn')).map(r => background(r.body)).filter(Boolean).at(-1);
  assert.equal(base, 'rgba(12, 14, 24, .55)');
  for (const r of rules) {
    if (!r.sels.some(s => /(^|\s)\.adv-error-btn:hover\b/.test(s) && !s.includes('.adv-log-text-wrap'))) continue;
    const bg = background(r.body);
    if (bg === undefined) continue;
    assert.doesNotMatch(bg, /rgba\(\s*180,\s*30,\s*40/, `${r.f}: ${r.sels.join(', ')} paints the stage error button crimson on hover`);
  }
});
