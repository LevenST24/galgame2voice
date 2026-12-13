import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { createTextbox } from '../frontend/src/adv/textbox.js';

globalThis.document = fakeDocument();

// What the player reads on each page of one line: the Chinese row and the Japanese row.
function showPages(line) {
  const container = document.createElement('div');
  const tb = createTextbox(container, {
    getSettings: () => ({ primary: 'zh', subtitle: 'ja', reducedMotion: true }),
    fits: text => [...text].length <= 27,
    fitsSubtitle: text => [...text].length <= 35,
  });
  tb.setSpeaker({ name: '菲莉', mode: 'character' });
  const pages = tb.paginate(line, line.zh);
  tb.activate(line);
  const primary = container.querySelector('.adv-primary-text');
  const sub = container.querySelector('.adv-subtitle-text');
  return pages.map((page, pageIndex) => {
    tb.reveal(page, { durationMs: 0, pageIndex, pageCount: pages.length });
    return { zh: primary.textContent, ja: sub.textContent };
  });
}

test('a one-page Chinese line turns its page where the two-page Japanese line does', () => {
  // The Chinese fits one page; the Japanese needs two and breaks after 見に行けて、.
  const rows = showPages({
    index: 0,
    zh: '那个啊，今天啊，能和你一起去看烟花，真的好开心！',
    ja: 'あのね、今日はね、あなたと一緒に花火を見に行けて、本当にすっごく楽しかったんだよ！',
  });
  assert.equal(rows.length, 2);
  assert.equal(rows[0].ja, '「あのね、今日はね、あなたと一緒に花火を見に行けて、」');
  // 能和你一起去看烟花 is 一緒に花火を見に行けて: it belongs beside the first Japanese page,
  // not on the second page beside 本当にすっごく楽しかったんだよ.
  assert.deepEqual(rows.map(row => row.zh), ['「那个啊，今天啊，能和你一起去看烟花，」', '「真的好开心！」'], JSON.stringify(rows));
});
