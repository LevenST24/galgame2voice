import assert from 'node:assert/strict';
import test from 'node:test';

import { paginate, pairSubtitle, pairToFit } from '../frontend/src/adv/paginate.js';
import { createStage } from '../frontend/src/adv/stage.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

test('createStage builds ordered layer hierarchy and handles letterbox clicks and destroy', () => {
  const prevDocument = globalThis.document;
  const document = fakeDocument();
  globalThis.document = document;
  try {
    const root = document.createElement('div');
    let letterboxClicks = 0;
    const handles = createStage(root, {
      onLetterboxClick: () => {
        letterboxClicks += 1;
      },
    });

    assert.equal(root.children.length, 1);
    assert.equal(handles.shell.className, 'adv-shell');
    assert.equal(handles.stage.getAttribute('role'), 'region');
    assert.equal(handles.stage.getAttribute('tabindex'), '-1');

    assert.equal(handles.background.dataset.layer, '10');
    assert.equal(handles.sprite.dataset.layer, '20');
    assert.equal(handles.fx.dataset.layer, '30');
    assert.equal(handles.textbox.dataset.layer, '40');
    assert.equal(handles.quickmenu.dataset.layer, '50');
    assert.equal(handles.overlay.dataset.layer, '60');

    // Clicking shell directly triggers onLetterboxClick
    handles.shell.dispatchEvent({ type: 'click', target: handles.shell, stopPropagation() {} });
    assert.equal(letterboxClicks, 1);

    // Clicking inside stage does not trigger onLetterboxClick
    handles.shell.dispatchEvent({ type: 'click', target: handles.textbox, stopPropagation() {} });
    assert.equal(letterboxClicks, 1);

    handles.destroy();
    assert.equal(root.children.length, 0);
  } finally {
    globalThis.document = prevDocument;
  }
});

test('paginate handles empty text, single-page fit, and multi-page splits', () => {
  assert.deepEqual(paginate('', () => true), ['']);

  const single = paginate('Hello world', () => true);
  assert.deepEqual(single, ['Hello world']);

  const multi = paginate('First sentence. Second sentence. Third sentence.', (candidate) => candidate.length <= 20);
  assert.ok(multi.length >= 2);
  for (const page of multi) {
    assert.ok(page.length > 0);
  }
});

test('pairSubtitle and pairToFit align subtitle pages with primary page count', () => {
  assert.deepEqual(pairSubtitle('', 3, () => true, [0.5, 0.5]), ['', '', '']);

  const paired = pairToFit('Line one. Line two. Line three.', 2, (s) => s.length <= 25);
  assert.equal(paired.length, 2);
  assert.ok(paired.every((p) => typeof p === 'string'));
});
