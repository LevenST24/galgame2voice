import test from 'node:test';
import assert from 'node:assert/strict';

import {
  SEVEN_DAYS_MS,
  searchText,
  hasPlayableAudio,
  audioKey,
  regenerationKey,
  entryKey,
  resolveLogTexts,
  extractLegacyChunks,
  entryMatches,
  updateReplayButtonState,
  extractPersistedMessageId,
  buildEntriesForMessage,
} from '../frontend/src/adv/backlog_render.js';

function createMockDoc() {
  const makeNode = (tag) => {
    const attrs = new Map();
    const classSet = new Set();
    const node = {
      tagName: tag.toUpperCase(),
      type: '',
      className: '',
      textContent: '',
      title: '',
      hidden: false,
      disabled: false,
      dataset: {},
      children: [],
      onclick: null,
      classList: {
        toggle(cls, force) {
          if (force === undefined) {
            if (classSet.has(cls)) classSet.delete(cls);
            else classSet.add(cls);
          } else if (force) {
            classSet.add(cls);
          } else {
            classSet.delete(cls);
          }
        },
        contains(cls) { return classSet.has(cls); },
      },
      setAttribute(k, v) { attrs.set(k, String(v)); },
      getAttribute(k) { return attrs.get(k) ?? null; },
      removeAttribute(k) { attrs.delete(k); },
      appendChild(child) {
        node.children.push(child);
        return child;
      },
    };
    return node;
  };
  return { createElement: (tag) => makeNode(tag) };
}

test('basic pure helpers: searchText, hasPlayableAudio, audioKey, regenerationKey, entryKey', () => {
  assert.equal(searchText('Hello', null, 'WORLD'), 'hello\n\nworld');
  assert.equal(hasPlayableAudio({ chunks: [{ url: 'a' }], status: 'ready' }), true);
  assert.equal(hasPlayableAudio({ chunks: [{ url: 'a' }], status: 'failed' }), true);
  assert.equal(hasPlayableAudio({ chunks: [{ url: 'a' }], status: 'pending' }), false);
  assert.equal(hasPlayableAudio({ chunks: [], status: 'ready' }), false);
  assert.equal(hasPlayableAudio(null), false);

  assert.equal(audioKey({ audio: { chunks: ['a'] } }), '["a"]');
  assert.equal(audioKey(null), '[]');
  assert.equal(regenerationKey('m1', 2), 'm1:2');
  assert.equal(entryKey(null, 0), ':0');
});

test('resolveLogTexts handles language settings, fallback, none, and deduplication', () => {
  assert.deepEqual(resolveLogTexts({ zh: '你好', ja: 'こんにちは' }), {
    primary: '你好',
    subtitle: 'こんにちは',
  });
  assert.deepEqual(resolveLogTexts({ zh: '', ja: 'こんにちは' }, { advPrimaryLanguage: 'zh', advSubtitleLanguage: 'ja' }), {
    primary: 'こんにちは',
    subtitle: '',
  });
  assert.deepEqual(resolveLogTexts({ zh: 'same', ja: 'same' }), {
    primary: 'same',
    subtitle: '',
  });
  assert.deepEqual(resolveLogTexts({ zh: '你好', ja: 'こんにちは' }, { advSubtitleLanguage: 'none' }), {
    primary: '你好',
    subtitle: '',
  });
});

test('extractLegacyChunks normalizes audioChunks, audioUrls, audio_url, and audio.chunks', () => {
  assert.deepEqual(extractLegacyChunks({ audioChunks: ['u1', { audio_url: 'u2', sentence: 's2' }, {}], japanese: 'jp' }), [
    { index: 0, url: 'u1', audio_url: 'u1', sentence: 'jp' },
    { index: 1, url: 'u2', audio_url: 'u2', sentence: 's2' },
  ]);
  assert.deepEqual(extractLegacyChunks({ audioUrls: ['u1', 'u2'], japanese: 'jp' }), [
    { index: 0, url: 'u1', audio_url: 'u1', sentence: 'jp' },
    { index: 1, url: 'u2', audio_url: 'u2', sentence: '' },
  ]);
  assert.deepEqual(extractLegacyChunks({ audio_url: 'u0', japanese: 'jp' }), [
    { index: 0, url: 'u0', audio_url: 'u0', sentence: 'jp' },
  ]);
  assert.deepEqual(extractLegacyChunks({ audio: { chunks: [{ url: 'u3' }] } }), [
    { index: 0, url: 'u3', audio_url: 'u3', sentence: '' },
  ]);
  assert.deepEqual(extractLegacyChunks(null), []);
});

test('entryMatches filters by role, voiced, favorites, and searchQuery', () => {
  assert.equal(entryMatches({}, 'favorites', 'abc'), true);

  const assistantVoicedFav = {
    _search: () => ({ role: 'assistant', voiced: true, favorite: true, text: 'hello world' }),
  };
  const userEntry = {
    _search: () => ({ role: 'user', voiced: false, favorite: false, text: 'hello user' }),
  };

  assert.equal(entryMatches(userEntry, 'all', 'user'), true);
  assert.equal(entryMatches(userEntry, 'assistant', ''), false);
  assert.equal(entryMatches(assistantVoicedFav, 'voiced', 'world'), true);
  assert.equal(entryMatches(assistantVoicedFav, 'favorites', 'missing'), false);
});

test('updateReplayButtonState handles unavailable, pending, expired, partial failed, and ready states', () => {
  const doc = createMockDoc();
  const makeCtx = (overrides = {}) => ({
    isVoiceEnabled: () => true,
    getNow: () => 10_000_000_000,
    failedAudio: new Set(),
    loadNotes: new Map(),
    ...overrides,
  });

  const btn = doc.createElement('button');
  const statusSpan = doc.createElement('span');
  const line = { audio: { chunks: ['c1'], status: 'ready', generated_at: 10_000_000_000 } };

  // Unavailable via failedAudio
  updateReplayButtonState(btn, line, {}, statusSpan, makeCtx({ failedAudio: new Set([audioKey(line)]) }));
  assert.equal(btn.disabled, true);
  assert.equal(statusSpan.hidden, false);
  assert.equal(statusSpan.textContent, '语音已过期或不可用');

  // Pending without playable chunks
  updateReplayButtonState(btn, { audio: { chunks: [], status: 'pending' } }, {}, statusSpan, makeCtx());
  assert.equal(btn.disabled, true);
  assert.equal(btn.title, '语音生成中');

  // Expired (> 7 days)
  updateReplayButtonState(
    btn,
    { audio: { chunks: ['c1'], status: 'ready', generated_at: 10_000_000_000 - SEVEN_DAYS_MS - 1 } },
    {},
    statusSpan,
    makeCtx(),
  );
  assert.equal(btn.disabled, true);
  assert.equal(btn.title, '语音已过期（超过7天）');

  // Partial failed
  updateReplayButtonState(btn, { audio: { chunks: ['c1'], status: 'failed', generated_at: 10_000_000_000 } }, {}, statusSpan, makeCtx());
  assert.equal(btn.disabled, false);
  assert.equal(statusSpan.hidden, false);
  assert.equal(statusSpan.textContent, '部分语音未生成，可重新生成');
});

test('extractPersistedMessageId parses serverMessageId, numeric id, and m_ prefix', () => {
  assert.equal(extractPersistedMessageId({ serverMessageId: 12 }), 12);
  assert.equal(extractPersistedMessageId({ id: '34' }), null);
  assert.equal(extractPersistedMessageId({ id: 'm_56' }), 56);
  assert.equal(extractPersistedMessageId({ id: 'local_abc' }), null);
  assert.equal(extractPersistedMessageId(null), null);
});

test('buildEntriesForMessage builds user and assistant entries', () => {
  const doc = createMockDoc();
  const ctx = {
    doc,
    getPlayerName: () => 'Player',
    isVoiceEnabled: () => false,
    getNow: () => 1000,
    failedAudio: new Set(),
    loadNotes: new Map(),
    regeneratingKeys: new Set(),
    regeneratingRecent: new Map(),
    playingEntryKey: null,
    favoriteKeys: new Set(),
    forkingMessageIds: new Set(),
    isHiddenLine: () => false,
    deps: { getCharacter: () => ({ name: 'Char' }) },
    state: { activeRegeneration: null },
    regenerationFeedback: new Map(),
    favorites: new Set(),
  };

  const userEntries = buildEntriesForMessage({ id: 'u1', role: 'user', content: 'Hi' }, {}, new Set(), ctx);
  assert.equal(userEntries.length, 1);
  assert.equal(userEntries[0].className.includes('is-user'), true);

  const assistantEntries = buildEntriesForMessage(
    {
      id: 'a1',
      role: 'assistant',
      lines: [
        { zh: '第一句', ja: '1' },
        { zh: '   ', ja: '' },
        { zh: '第二句', ja: '2' },
      ],
    },
    {},
    new Set(),
    ctx,
  );
  assert.equal(assistantEntries.length, 3);
});
