// Safari before 16.4 (iOS 15-16.3, and iPhones/iPads that stay on iOS 15) has no regex
// lookbehind. The build turns such a literal into `new RegExp(...)`, and one runs at module
// load, so a single lookbehind leaves the whole web UI blank on those devices.
import assert from 'node:assert/strict';
import test from 'node:test';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { wellFormed, wellFormedText } from '../frontend/src/session_data.js';

const repo = fileURLToPath(new URL('..', import.meta.url));
const LOOKBEHIND = /\(\?<[=!]/;

function jsFiles(dir) {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap(entry => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return jsFiles(full);
    return /\.(?:js|mjs)$/.test(entry.name) ? [full] : [];
  });
}

test('frontend source uses no regex lookbehind (Safari < 16.4 cannot parse it)', () => {
  const offenders = jsFiles(path.join(repo, 'frontend/src'))
    .flatMap(file => fs.readFileSync(file, 'utf8').split('\n')
      .map((line, i) => LOOKBEHIND.test(line) ? `${path.relative(repo, file)}:${i + 1}` : null)
      .filter(Boolean));
  assert.deepEqual(offenders, []);
});

test('the shipped bundle uses no regex lookbehind', () => {
  const assets = path.join(repo, 'galgame2voice/static/assets');
  if (!fs.existsSync(assets)) return;
  const offenders = jsFiles(assets)
    .filter(file => LOOKBEHIND.test(fs.readFileSync(file, 'utf8')))
    .map(file => path.relative(repo, file));
  assert.deepEqual(offenders, []);
});

test('lone surrogates are still replaced and whole emoji kept', () => {
  const high = '\uD83D', low = '\uDE00', pair = high + low;
  assert.equal(wellFormed(`a${high}b`), 'a�b');
  assert.equal(wellFormed(`a${low}b`), 'a�b');
  assert.equal(wellFormed(`a${pair}b`), `a${pair}b`);
  assert.equal(wellFormed(`${low}${high}${pair}${high}`), `��${pair}�`);
  assert.equal(wellFormedText(`${high}x${pair}${low}`), `x${pair}`);
  assert.equal(wellFormed(42), 42);
});
