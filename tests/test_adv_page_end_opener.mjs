import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { createTextbox } from '../frontend/src/adv/textbox.js';

globalThis.document = fakeDocument();

function showPages(line, settings, fits, fitsSubtitle) {
  const container = document.createElement('div');
  const tb = createTextbox(container, { getSettings: () => ({ reducedMotion: true, ...settings }), fits, fitsSubtitle });
  tb.setSpeaker({ name: '菲莉', mode: 'character' });
  const pages = tb.paginate(line, line[settings.primary]);
  tb.activate(line);
  const primary = container.querySelector('.adv-primary-text');
  const sub = container.querySelector('.adv-subtitle-text');
  return pages.map((page, pageIndex) => {
    tb.reveal(page, { durationMs: 0, pageIndex, pageCount: pages.length });
    return { primary: primary.textContent, sub: sub.textContent };
  });
}

test('a long run with no break never ends a page on an opening quote (no empty 「」 shown)', () => {
  const ja = 'だって私はずっと前から「好きだよ」って言いたかったんだもん';
  const rows = showPages({ index: 0, ja, zh: '' }, { primary: 'ja', subtitle: 'none' }, text => [...text].length <= 12);
  assert.ok(rows.length >= 2);
  for (const row of rows) assert.doesNotMatch(row.primary, /「」/, JSON.stringify(rows));
});
