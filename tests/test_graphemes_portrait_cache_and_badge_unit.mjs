import assert from 'node:assert/strict';
import test from 'node:test';

import { countAutoGraphemes, countGraphemes, splitGraphemes } from '../frontend/src/adv/graphemes.js';
import { createPortraitCache } from '../frontend/src/adv/portrait_cache.js';
import { getModelStatus } from '../frontend/src/model_badge.js';

// --- model_badge.js ---

function baseDeps(overrides = {}) {
  return {
    getCurrentActiveProvider: () => null,
    getActive: () => ({ settings: {} }),
    getVoiceProfiles: () => [],
    haveProvidersLoaded: () => true,
    hasProviderReadError: () => false,
    getActiveProviderCheck: () => null,
    ...overrides,
  };
}

test('getModelStatus returns readFailed error when provider read fails', () => {
  const res = getModelStatus(baseDeps({ hasProviderReadError: () => true }));
  assert.equal(res.state, 'error');
  assert.equal(res.readFailed, true);
});

test('getModelStatus handles unloaded vs loaded empty provider states', () => {
  const loading = getModelStatus(baseDeps({ haveProvidersLoaded: () => false }));
  assert.equal(loading.state, 'error');
  assert.equal(loading.label, '正在读取模型配置…');

  const empty = getModelStatus(baseDeps({ haveProvidersLoaded: () => true }));
  assert.equal(empty.state, 'error');
  assert.equal(empty.label, '未配置对话模型');
});

test('getModelStatus flags unreadable or missing API key and includes bound voice profile', () => {
  const unreadable = getModelStatus(baseDeps({
    getCurrentActiveProvider: () => ({ id: 'openai', name: 'OpenAI', api_key_unreadable: true, api_key: '' }),
    getActive: () => ({ settings: { voiceProfileId: 'v1' } }),
    getVoiceProfiles: () => [{ id: 'v1', name: 'Sakura' }],
  }));
  assert.equal(unreadable.state, 'error');
  assert.equal(unreadable.apiKeyUnreadable, true);
  assert.equal(unreadable.label, '需重填 API Key');
  assert.equal(unreadable.title.includes('Sakura'), true);

  const missing = getModelStatus(baseDeps({
    getCurrentActiveProvider: () => ({ id: 'openai', name: 'OpenAI', api_key: '   ' }),
  }));
  assert.equal(missing.state, 'error');
  assert.equal(missing.label, '未填写 API Key');
});

test('getModelStatus allows custom provider without key and reports failed/ok connectivity', () => {
  const customOk = getModelStatus(baseDeps({
    getCurrentActiveProvider: () => ({ id: 'custom', name: 'Local', chat_model: 'llama3' }),
    getActiveProviderCheck: () => 'ok',
  }));
  assert.equal(customOk.state, 'ok');
  assert.equal(customOk.label, 'llama3');
  assert.equal(customOk.connection, 'ok');

  const failed = getModelStatus(baseDeps({
    getCurrentActiveProvider: () => ({ id: 'openai', name: 'OpenAI', api_key: 'sk-1', chat_model: 'gpt-4o' }),
    getActiveProviderCheck: () => 'failed',
  }));
  assert.equal(failed.state, 'error');
  assert.equal(failed.label, '连接失败');
  assert.equal(failed.connection, 'failed');
});

// --- adv/graphemes.js ---

test('splitGraphemes and countGraphemes handle empty, CJK, combining marks, and fallback mode', () => {
  assert.deepEqual(splitGraphemes(''), []);
  assert.equal(countGraphemes(''), 0);

  assert.deepEqual(splitGraphemes('你好a'), ['你', '好', 'a']);
  assert.equal(countGraphemes('👨‍👩‍👧'), 1);
  assert.equal(countGraphemes('e\u0301'), 1);

  assert.deepEqual(splitGraphemes('e\u0301', { useSegmenter: false }), ['e', '\u0301']);
  assert.equal(countGraphemes('e\u0301', { useSegmenter: false }), 2);
});

test('countAutoGraphemes excludes decorative marks and whitespace', () => {
  assert.equal(countAutoGraphemes(''), 0);
  assert.equal(countAutoGraphemes('「こんにちは♪」\n\t（笑）'), 6);
  assert.equal(countAutoGraphemes('『【】』 ～〜 '), 0);
});

// --- adv/portrait_cache.js ---

test('createPortraitCache caches within TTL, deduplicates, and supports refresh/forget', async () => {
  let clock = 10000;
  let calls = 0;
  const cache = createPortraitCache(async (id) => {
    calls++;
    return { id, calls };
  }, () => clock);

  const [a, b] = await Promise.all([cache.get('p1'), cache.get('p1')]);
  assert.equal(calls, 1);
  assert.deepEqual(a, b);

  clock += 30000;
  await cache.get('p1');
  assert.equal(calls, 1);

  await cache.get('p1', { refresh: true });
  assert.equal(calls, 2);

  cache.forget(['p1']);
  await cache.get('p1');
  assert.equal(calls, 3);

  cache.forget();
  await cache.get('p1');
  assert.equal(calls, 4);
});

test('createPortraitCache shortens TTL from signed URL exp/expires and evicts on error or >16 entries', async () => {
  let clock = 100000;
  let failNext = false;
  let calls = 0;
  const cache = createPortraitCache(async (id) => {
    calls++;
    if (failNext) throw new Error('boom');
    return { url: `https://example.com/${id}.png?exp=120` }; // 120s -> 120000ms - 10000ms = 110000ms
  }, () => clock);

  await cache.get('signed');
  assert.equal(calls, 1);
  clock = 110001; // past shortened TTL
  await cache.get('signed');
  assert.equal(calls, 2);

  failNext = true;
  await assert.rejects(() => cache.get('err-id'), /boom/);
  failNext = false;
  await cache.get('err-id');
  assert.equal(calls, 4);

  for (let i = 0; i < 18; i++) {
    await cache.get(`k-${i}`);
  }
  const before = calls;
  await cache.get('k-0'); // evicted by LRU > 16
  assert.equal(calls, before + 1);
});

test('createPortraitCache.avatar returns null when voiceProfileId or portrait is missing', async () => {
  const cache = createPortraitCache(async () => null);
  assert.equal(await cache.avatar({ settings: {} }), null);
  assert.equal(await cache.avatar({ settings: { voiceProfileId: 'p1' } }), null);
});
