import assert from 'node:assert/strict';
import test from 'node:test';

import { LINE_FAVORITES_STORAGE_KEY, createLineFavoritesStore, makeLineFavoriteKey } from '../frontend/src/adv/line_favorites.js';
import { createStageStar } from '../frontend/src/adv/stage_star.js';

const LINE = { index: 1, zh: '一起走吧', ja: '行こう' };

function setup(t, { fail = false } = {}) {
  const previous = globalThis.localStorage;
  const data = new Map();
  globalThis.localStorage = { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key) };
  t.after(() => { globalThis.localStorage = previous; });
  const turn = { sessionId: 's', turnId: 'live_1' };
  const seen = { requests: [], changes: 0, toasts: [] };
  const star = createStageStar({
    getTurn: () => turn, onToast: message => seen.toasts.push(message), onChange: () => { seen.changes += 1; },
    savedLines: { request: async (url, { method }) => {
      seen.requests.push(`${method} ${url}`);
      if (fail) throw new Error('断线');
      return {};
    } },
  });
  return { star, turn, seen, stored: () => JSON.parse(data.get(LINE_FAVORITES_STORAGE_KEY) || '[]') };
}
const settled = () => new Promise(resolve => { setTimeout(resolve, 5); });

test('a line starred while the reply is still written reaches the server once the reply is stored', async (t) => {
  const { star, turn, seen, stored } = setup(t);
  assert.equal(star.has(LINE), false);
  star.toggle(LINE);
  await settled();
  assert.equal(star.has(LINE), true);
  assert.deepEqual(seen.requests, []);

  star.settle({ id: 'm_7', serverMessageId: 7, lines: [{ index: 0, zh: '嗯', ja: 'うん' }, LINE] });
  await settled();
  assert.deepEqual(seen.requests, ['PUT /api/saved-lines/7/1']);
  assert.deepEqual(stored(), ['srv:7:1']);
  assert.equal(star.has(LINE), true);
  star.toggle(LINE);
  await settled();
  assert.equal(seen.requests.at(-1), 'DELETE /api/saved-lines/7/1');

  turn.turnId = 'live_2';
  assert.equal(star.has(LINE), false);
  turn.turnId = null;
  assert.equal(star.has(LINE), null);
  assert.equal(star.has(null), null);
});

test('the stage shows a star that LOG changed meanwhile', (t) => {
  const { star } = setup(t);
  const log = createLineFavoritesStore();
  log.toggle(makeLineFavoriteKey({ sessionId: 's', messageId: 'live_1', lineIndex: 1, zh: LINE.zh, ja: LINE.ja }));
  assert.equal(star.has(LINE), false);
  star.refresh();
  assert.equal(star.has(LINE), true);
});

test('a star the server did not take goes off again and says so', async (t) => {
  const { star, seen } = setup(t, { fail: true });
  star.settle({ id: 'm_7', serverMessageId: 7, lines: [LINE] });
  star.toggle(LINE);
  await settled();
  assert.equal(star.has(LINE), false);
  assert.equal(seen.changes, 1);
  assert.deepEqual(seen.toasts, ['没有收藏成功：断线']);
});
