import assert from 'node:assert/strict';
import test from 'node:test';
import {
  LINE_FAVORITES_STORAGE_KEY,
  MAX_LINE_FAVORITES,
  createLineFavoritesStore,
  makeLineFavoriteKey,
  migrateFavoriteMessageKeys,
} from '../frontend/src/adv/line_favorites.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

function makeMemoryStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
    dump: () => map,
  };
}

test('makeLineFavoriteKey is deterministic and prefers serverId when present', () => {
  const srvKey1 = makeLineFavoriteKey({ sessionId: 's1', serverId: 42, messageId: 'm_local_1', lineIndex: 1, zh: '台词A', ja: 'A' });
  const srvKey2 = makeLineFavoriteKey({ sessionId: 's2', serverId: 42, messageId: 'm_local_9', lineIndex: 1, zh: '台词A', ja: 'A' });
  assert.equal(srvKey1, 'srv:42:1');
  assert.equal(srvKey1, srvKey2, 'serverId key stays stable across reloads');

  const srvLegacy = makeLineFavoriteKey({ serverId: 42, lineIndex: null });
  assert.equal(srvLegacy, 'srv:42:legacy');

  const localA = makeLineFavoriteKey({ sessionId: 's1', messageId: 'm1', lineIndex: 0, zh: '晚安', ja: 'おやすみ' });
  const localASame = makeLineFavoriteKey({ sessionId: 's1', messageId: 'm1', lineIndex: 0, zh: '晚安', ja: 'おやすみ' });
  const localB = makeLineFavoriteKey({ sessionId: 's1', messageId: 'm1', lineIndex: 1, zh: '晚安', ja: 'おやすみ' });
  const localDiffText = makeLineFavoriteKey({ sessionId: 's1', messageId: 'm1', lineIndex: 0, zh: '早安', ja: 'おはよう' });
  assert.equal(localA, localASame);
  assert.notEqual(localA, localB);
  assert.notEqual(localA, localDiffText);
  assert.equal(makeLineFavoriteKey(null), '');
});

test('createLineFavoritesStore persists toggles, enforces 200-item FIFO eviction, and falls back when storage throws', () => {
  const storage = makeMemoryStorage();
  const store = createLineFavoritesStore(storage);

  assert.equal(store.count(), 0);
  assert.equal(store.toggle('k1'), true);
  assert.equal(store.has('k1'), true);
  assert.equal(store.count(), 1);
  assert.deepEqual(JSON.parse(storage.getItem(LINE_FAVORITES_STORAGE_KEY)), ['k1']);

  // Reloading from the same storage preserves favorites
  const reloaded = createLineFavoritesStore(storage);
  assert.equal(reloaded.has('k1'), true);
  assert.equal(reloaded.toggle('k1'), false);
  assert.equal(reloaded.has('k1'), false);
  assert.equal(reloaded.count(), 0);

  // FIFO eviction at MAX_LINE_FAVORITES (200)
  for (let i = 1; i <= MAX_LINE_FAVORITES + 5; i += 1) {
    assert.equal(reloaded.toggle(`item_${i}`), true);
  }
  assert.equal(reloaded.count(), MAX_LINE_FAVORITES);
  assert.equal(reloaded.has('item_1'), false, 'oldest items evicted FIFO');
  assert.equal(reloaded.has('item_5'), false);
  assert.equal(reloaded.has('item_6'), true);
  assert.equal(reloaded.has(`item_${MAX_LINE_FAVORITES + 5}`), true);

  reloaded.clear();
  assert.equal(reloaded.count(), 0);
  assert.equal(storage.getItem(LINE_FAVORITES_STORAGE_KEY), null);

  // Storage throwing on read/write/remove falls back to in-memory Set cleanly
  const brokenStorage = {
    getItem() { throw new Error('SecurityError'); },
    setItem() { throw new Error('QuotaExceededError'); },
    removeItem() { throw new Error('SecurityError'); },
  };
  const fallback = createLineFavoritesStore(brokenStorage);
  assert.equal(fallback.toggle('mem_1'), true);
  assert.equal(fallback.has('mem_1'), true);
  assert.equal(fallback.count(), 1);
  fallback.clear();
  assert.equal(fallback.count(), 0);

  // Explicit null storage works purely in memory
  const inMem = createLineFavoritesStore(null);
  assert.equal(inMem.toggle('only_mem'), true);
  assert.equal(inMem.has('only_mem'), true);
});

test('LOG renders star bookmark button on assistant entries and filters with 已收藏 pill without closing LOG', (t) => {
  const doc = fakeDocument();
  const root = doc.createElement('div');
  doc.body.appendChild(root);

  const storage = makeMemoryStorage();
  const favoritesStore = createLineFavoritesStore(storage);
  const now = Date.now();
  let closed = 0;

  const session = {
    id: 's_fav',
    messages: [
      { id: 'u1', role: 'user', content: '你最喜欢哪句台词？', ts: now },
      {
        id: 'a1',
        serverMessageId: 101,
        role: 'assistant',
        ts: now,
        lines: [
          { index: 0, zh: '今晚的月色真美。', ja: '今夜の月は綺麗ですね。', audio: { status: 'ready', chunks: [{ index: 0, audio_url: '/a.wav' }] } },
          { index: 1, zh: '能遇见你真是太好了。', ja: '出会えてよかった。', audio: { status: 'skipped', chunks: [] } },
        ],
      },
      {
        id: 'a_legacy',
        role: 'assistant',
        content: '旧版经典台词',
        japanese: 'クラシック台詞',
        ts: now,
      },
    ],
  };

  const log = createBacklog(root, {
    getSession: () => session,
    getSettings: () => DEFAULT_SESSION_SETTINGS,
    getCharacter: () => ({ name: '澄川 栞' }),
    voiceEnabled: () => true,
    favoritesStore,
    onClose: () => { closed += 1; },
  });
  t.after(() => log.destroy());

  // Filter pills include 全部 / 仅角色 / 有语音 / 已收藏 / 跨会话
  const filterButtons = log.element.querySelectorAll('[data-log-filter]');
  assert.deepEqual(
    filterButtons.map((b) => [b.dataset.logFilter, b.textContent]),
    [['all', '全部'], ['assistant', '仅角色'], ['voiced', '有语音'], ['favorites', '已收藏'], ['global', '跨会话']],
  );

  const entries = log.listElement.querySelectorAll('.adv-log-entry');
  assert.equal(entries.length, 4);
  assert.equal(entries[0].querySelector('.adv-log-fav'), null, 'user entries have no favorite star');

  const fav0 = entries[1].querySelector('.adv-log-fav');
  const fav1 = entries[2].querySelector('.adv-log-fav');
  const favLegacy = entries[3].querySelector('.adv-log-fav');
  assert.ok(fav0 && fav1 && favLegacy);
  assert.equal(fav0.textContent, '☆');
  assert.equal(fav0.getAttribute('aria-pressed'), 'false');
  assert.equal(fav0.title, '收藏台词');

  // Toggle favorite on line 0 and legacy entry without closing LOG
  fav0.click();
  assert.equal(closed, 0);
  assert.equal(fav0.textContent, '★');
  assert.equal(fav0.getAttribute('aria-pressed'), 'true');
  assert.equal(fav0.title, '取消收藏');

  favLegacy.click();
  assert.equal(favLegacy.textContent, '★');
  assert.equal(favoritesStore.count(), 2);

  // Filter by 已收藏 shows only the 2 favorited assistant entries
  const favFilterBtn = log.element.querySelector('[data-log-filter="favorites"]');
  favFilterBtn.click();
  assert.equal(favFilterBtn.getAttribute('aria-pressed'), 'true');
  const visible = () => log.listElement.querySelectorAll('.adv-log-entry').filter((e) => !e.hidden);
  assert.equal(visible().length, 2);
  assert.deepEqual(
    visible().map((e) => `${e.dataset.msgId}:${e.dataset.lineIndex ?? 'legacy'}`),
    ['a1:0', 'a_legacy:legacy'],
  );

  // Unfavoriting while 已收藏 filter is active refreshes the list immediately
  visible()[0].querySelector('.adv-log-fav').click();
  assert.equal(visible().length, 1);
  assert.equal(visible()[0].dataset.msgId, 'a_legacy');

  // Unfavoriting the last favorite shows empty state
  visible()[0].querySelector('.adv-log-fav').click();
  assert.equal(visible().length, 0);
  assert.equal(log.listElement.querySelector('.adv-log-empty')?.textContent, '没有找到匹配的对话记录');
  assert.equal(closed, 0);
});

test('makeLineFavoriteKey normalizes m_<id> and migrateFavoriteMessageKeys preserves mid-stream favorites', () => {
  assert.equal(makeLineFavoriteKey({ sessionId: 's1', messageId: 'm_42', lineIndex: 1 }), 'srv:42:1');

  const store = createLineFavoritesStore(makeMemoryStorage());
  const localKey = makeLineFavoriteKey({ sessionId: 's1', messageId: 'm_live_1', lineIndex: 0, zh: '早安', ja: 'おはよう' });
  store.toggle(localKey);
  assert.equal(store.has(localKey), true);

  const migrated = migrateFavoriteMessageKeys(store, {
    sessionId: 's1',
    fromMessageId: 'm_live_1',
    toMessage: {
      id: 'm_99',
      serverMessageId: 99,
      lines: [{ index: 0, zh: '早安', ja: 'おはよう' }],
    },
  });
  assert.equal(migrated, 1);
  assert.equal(store.has(localKey), false);
  assert.equal(store.has('srv:99:0'), true);
});
