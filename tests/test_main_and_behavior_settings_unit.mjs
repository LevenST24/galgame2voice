import test from 'node:test';
import assert from 'node:assert/strict';

import { fakeDocument } from './helpers/adv_dom.mjs';
import { advActions, mapBackendMessage, initApp } from '../frontend/src/main.js';
import {
  safePackFilename,
  parseContentDispositionFilename,
  createBehaviorSettings,
} from '../frontend/src/controllers/behavior_settings.js';

function withFakeDoc(fn) {
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  const doc = fakeDocument();
  globalThis.document = doc;
  globalThis.window = doc.defaultView || { addEventListener: () => {}, removeEventListener: () => {} };
  try {
    return fn(doc);
  } finally {
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
  }
}

test('advActions and mapBackendMessage expose stable public contracts', () => {
  assert.equal(typeof advActions, 'object');
  assert.ok(advActions !== null);

  const mapped = mapBackendMessage({
    id: 42,
    role: 'assistant',
    content: '你好',
    ja_content: 'こんにちは',
    created_at: '2026-01-01T00:00:00Z',
  });
  assert.equal(typeof mapped, 'object');
  assert.ok(mapped !== null);
  assert.equal(mapped.role, 'assistant');
});

test('initApp with initialize: false returns without throwing on minimal injected dom', () => {
  withFakeDoc((doc) => {
    const dom = {
      advRoot: doc.createElement('div'),
      chatArea: doc.createElement('div'),
      composerInput: doc.createElement('textarea'),
      sendBtn: doc.createElement('button'),
      sessionList: doc.createElement('div'),
      sidebar: doc.createElement('aside'),
    };
    const app = initApp({ dom, initialize: false });
    assert.equal(typeof app, 'object');
    assert.ok(app !== null);
  });
});

test('safePackFilename sanitizes unsafe characters and falls back to character.zip', () => {
  assert.equal(safePackFilename('凌'), '凌.zip');
  assert.equal(safePackFilename('  ../a:b*c?  '), 'a_b_c.zip');
  assert.equal(safePackFilename(''), 'character.zip');
  assert.equal(safePackFilename(null), 'character.zip');
  assert.equal(safePackFilename('...---...'), 'character.zip');
});

test('parseContentDispositionFilename handles RFC 5987, quoted, bare, and fallback', () => {
  assert.equal(
    parseContentDispositionFilename("attachment; filename*=UTF-8''%E5%87%8C.zip"),
    '凌.zip',
  );
  assert.equal(
    parseContentDispositionFilename('attachment; filename="pack_1.zip"'),
    'pack_1.zip',
  );
  assert.equal(
    parseContentDispositionFilename('attachment; filename=../../evil.zip'),
    'evil.zip',
  );
  assert.equal(parseContentDispositionFilename('', 'fallback.zip'), 'fallback.zip');
  assert.equal(parseContentDispositionFilename(null), 'character.zip');
});

test('createBehaviorSettings mounts and disposes cleanly', () => {
  withFakeDoc((doc) => {
    const detailsEl = doc.createElement('details');
    const bodyEl = doc.createElement('div');
    const bs = createBehaviorSettings({
      detailsEl,
      bodyEl,
      getCharacterId: () => null,
      requestJson: async () => ({}),
    });

    assert.equal(typeof bs, 'object');
    assert.ok(bs !== null);
    if (typeof bs.dispose === 'function') {
      bs.dispose();
      bs.dispose();
    }
  });
});
