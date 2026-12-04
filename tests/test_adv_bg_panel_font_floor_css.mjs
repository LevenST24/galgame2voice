import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';

const sheets = ['../frontend/src/adv/background.css', '../frontend/src/interface.css']
  .map(file => readFileSync(new URL(file, import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, ''));

// The last font-size a selector gets, background.css first and interface.css overriding it.
function fontSize(selector) {
  let value = null;
  for (const css of sheets) {
    for (const [, raw, body] of css.matchAll(/([^{}@]+)\{([^{}]*)\}/g)) {
      if (!raw.split(',').some(s => s.trim().replace(/^:is\(|\)$/g, '').split(/[\s>+~]+/).at(-1) === selector)) continue;
      const match = /font-size:\s*([^;]+)/.exec(body);
      if (match) value = match[1].trim();
    }
  }
  return value;
}

// At 1920x1080 with 150% scaling (a 1280x603 stage) --u is about 0.56, which shrank this text to 7.8-9.5 px.
test('背景 panel text keeps the same px floors as LOG and the quick menu', () => {
  const floors = { '.adv-bg-subtitle': 13, '.adv-bg-section-title': 13, '.adv-bg-time': 13, '.adv-bg-name': 13,
    '.adv-bg-show-others': 12, '.adv-bg-group-title': 12, '.adv-bg-hint': 12 };
  for (const [selector, floor] of Object.entries(floors)) {
    const value = fontSize(selector);
    const match = /^max\(\s*(\d+(?:\.\d+)?)px,\s*calc\(\s*(\d+(?:\.\d+)?)\s*\*\s*var\(--u\)\s*\)\s*\)$/.exec(value || '');
    assert.ok(match, `${selector} font-size ${value} has a px floor`);
    assert.ok(Number(match[1]) >= floor, `${selector} floor ${match[1]}px is at least ${floor}px`);
  }
});
