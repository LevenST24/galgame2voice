import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { DEFAULT_SETTINGS, createLinePlayer } from '../frontend/src/adv/line_player.js';
import {
  computeAutoDelayMs,
  computePageGraphemes,
  extractChunkUrls,
  isAudioPlayable,
  resolvePagesForLine,
  resolveRepaginatedPage,
} from '../frontend/src/adv/line_player_audio.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

test('line_player.js stays modular under 900 LOC and exports its public API', () => {
  const src = fs.readFileSync(path.join(ROOT, 'frontend/src/adv/line_player.js'), 'utf8');
  const lines = src.split(/\r?\n/).length;
  assert.ok(lines <= 900, `expected line_player.js <= 900 LOC, got ${lines}`);
  assert.equal(typeof createLinePlayer, 'function');
  assert.equal(DEFAULT_SETTINGS.primary, 'zh');
});

test('line_player_audio pure helpers handle playability, URLs, pagination, and auto delay', () => {
  assert.equal(isAudioPlayable('ready', [{ audio_url: '/a.wav' }]), true);
  assert.equal(isAudioPlayable('failed', [{ audio_url: '/a.wav' }]), true);
  assert.equal(isAudioPlayable('skipped', [{ audio_url: '/a.wav' }]), false);
  assert.equal(isAudioPlayable('ready', []), false);

  assert.deepEqual(
    extractChunkUrls(['/1.wav', { audio_url: '/2.wav' }, { url: '/3.wav' }, {}]),
    ['/1.wav', '/2.wav', '/3.wav'],
  );

  assert.deepEqual(computePageGraphemes(['你好', '世界!']), { cumulative: [2, 5], total: 5 });
  assert.deepEqual(
    resolvePagesForLine({ zh: '   ', ja: 'こんにちは' }, { primary: 'zh' }, (_l, text) => [text]),
    ['こんにちは'],
  );
  assert.equal(resolveRepaginatedPage(['aaaa', 'bbbb', 'cccc'], 0, ['xxxxxx', 'yyyyyy']), 0);
  assert.equal(resolveRepaginatedPage(['aaaa', 'bbbb', 'cccc'], 1, ['xxxxxx', 'yyyyyy']), 1);
  assert.equal(resolveRepaginatedPage(['aaaa', 'bbbb', 'cccc'], 2, ['xxxxxx', 'yyyyyy']), 1);

  assert.equal(computeAutoDelayMs('a', { autoBaseMs: 500, autoPerCharMs: 10 }), 1200);
  assert.equal(computeAutoDelayMs('x'.repeat(500), { autoBaseMs: 1500, autoPerCharMs: 45 }), 6000);
});
