// Safari before 16.4 (iPhones that stay on iOS 15) cannot parse a regex lookbehind: one leaves the whole page blank.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

test('the page opens on old iPhones: no script it ships uses a regex lookbehind', () => {
  const assets = new URL('../galgame2voice/static/assets/', import.meta.url);
  const scripts = fs.readdirSync(assets).filter(name => name.endsWith('.js'));
  assert.ok(scripts.length > 0);
  const broken = scripts.filter(name => /\(\?<[=!]/.test(fs.readFileSync(new URL(name, assets), 'utf8')));
  assert.deepEqual(broken, []);
});
