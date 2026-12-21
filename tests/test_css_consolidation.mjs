import assert from 'node:assert/strict';
import test from 'node:test';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const SRC = join(ROOT, 'frontend', 'src');
const STATIC_ASSETS = join(ROOT, 'galgame2voice', 'static', 'assets');

function cssFiles(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap(entry => {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) return cssFiles(full);
    return entry.name.endsWith('.css') ? [full] : [];
  });
}

function stripComments(css) {
  return css.replace(/\/\*[\s\S]*?\*\//g, '');
}

test('verified dead CSS selectors stay removed across frontend/src', () => {
  const deadSelectors = [
    '.live-dot',
    '.settings-shortcuts',
    '.radio-cards',
    '.radio-card',
    '.inline-link',
    '.status-line',
    '.status-row',
    '.st-dot',
    '.st-label',
    '.st-value',
    '.adv-settings-preview',
  ];
  const allCss = cssFiles(SRC).map(p => stripComments(readFileSync(p, 'utf8'))).join('\n');
  for (const sel of deadSelectors) {
    const escaped = sel.replace('.', '\\.');
    assert.doesNotMatch(
      allCss,
      new RegExp(`${escaped}(?![a-zA-Z0-9_-])`),
      `dead selector ${sel} should not exist in frontend/src CSS`,
    );
  }
});

test('styles.css uses canonical dark theme without duplicate .test-result-head or legacy Inkwell light tokens', () => {
  const styles = stripComments(readFileSync(join(SRC, 'styles.css'), 'utf8'));
  const testResultHeadMatches = styles.match(/\.test-result-head\s*\{/g) || [];
  assert.equal(testResultHeadMatches.length, 1, 'expected exactly one .test-result-head rule');
  for (const legacyLightHex of ['#f6f8f9', '#eef0fd', '#d8dcf8', '#6c7ce0']) {
    assert.equal(
      styles.toLowerCase().includes(legacyLightHex),
      false,
      `legacy light Inkwell color ${legacyLightHex} should not remain in styles.css`,
    );
  }
});

test('index.html does not double-load adv/config.css already imported by adv.css', () => {
  const html = readFileSync(join(ROOT, 'frontend', 'index.html'), 'utf8');
  assert.doesNotMatch(html, /href="\/src\/adv\/config\.css"/);
  const advCss = readFileSync(join(SRC, 'adv', 'adv.css'), 'utf8');
  assert.match(advCss, /@import\s+['"]\.\/config\.css['"];/);
});

test('interface.css stays minimal instead of re-growing into a full theme override layer', () => {
  const raw = readFileSync(join(SRC, 'interface.css'), 'utf8');
  const lines = raw.replace(/\r?\n$/, '').split(/\r?\n/).length;
  assert.ok(lines <= 60, `expected interface.css <= 60 lines, got ${lines}`);
  assert.ok(Buffer.byteLength(raw) <= 2500, `expected interface.css <= 2500 bytes, got ${Buffer.byteLength(raw)}`);
});

test('no bare dvh units appear without a preceding vh fallback or @supports gate', () => {
  const dvhRe = /\d(?:dvh|svh|lvh)\b/;
  const gateRe = /@supports\s*\(\s*height\s*:\s*100dvh\s*\)\s*\{/g;
  for (const path of cssFiles(SRC)) {
    const raw = stripComments(readFileSync(path, 'utf8'));
    let outside = '';
    let last = 0;
    for (const m of raw.matchAll(gateRe)) {
      if (m.index < last) continue;
      outside += raw.slice(last, m.index);
      let depth = 1;
      let i = m.index + m[0].length;
      while (depth && i < raw.length) {
        if (raw[i] === '{') depth += 1;
        if (raw[i] === '}') depth -= 1;
        i += 1;
      }
      last = i;
    }
    outside += raw.slice(last);
    for (const [, , body] of outside.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
      const seen = new Set();
      for (const part of body.split(';')) {
        const idx = part.indexOf(':');
        if (idx <= 0) continue;
        const prop = part.slice(0, idx).trim();
        const val = part.slice(idx + 1).trim();
        if (dvhRe.test(val)) {
          assert.ok(!prop.startsWith('--'), `${path}: custom property ${prop} uses dvh outside @supports`);
          assert.ok(!/\bvar\s*\(/.test(val), `${path}: ${prop} mixes var() with dvh outside @supports`);
          assert.ok(seen.has(prop), `${path}: ${prop}: ${val} must follow a vh fallback`);
        } else {
          seen.add(prop);
        }
      }
    }
  }
});

test('consolidated CSS source and built static CSS bundle stay significantly lighter than legacy dual-theme baseline', () => {
  const totalLines = cssFiles(SRC).reduce(
    (sum, p) => sum + readFileSync(p, 'utf8').replace(/\r?\n$/, '').split(/\r?\n/).length,
    0,
  );
  // Legacy baseline was 3,999 LOC across 8 CSS files; consolidated should stay well under 2,600 LOC.
  assert.ok(totalLines < 2600, `expected total CSS source < 2600 LOC, got ${totalLines}`);

  const builtCssFiles = readdirSync(STATIC_ASSETS).filter(name => name.endsWith('.css'));
  assert.equal(builtCssFiles.length, 1, `expected exactly one built CSS bundle, got ${builtCssFiles.join(', ')}`);
  const builtBytes = statSync(join(STATIC_ASSETS, builtCssFiles[0])).size;
  // Legacy dual-theme bundle was 107,865 bytes; consolidated bundle should stay well under 85,000 bytes.
  assert.ok(builtBytes < 85_000, `expected built CSS bundle < 85000 bytes, got ${builtBytes}`);
});

test('interface.css covers #portraitTunerModal across all shared dialog rules while keeping ID specificity', () => {
  const raw = stripComments(readFileSync(join(SRC, 'interface.css'), 'utf8'));
  const ruleHeads = [...raw.matchAll(/^\s*(:is\([^{]+)\{/gm)]
    .map(m => m[1].trim());
  assert.equal(ruleHeads.length, 5, `expected 5 dialog rule blocks in interface.css, got ${ruleHeads.length}`);
  const expectedIds = ['#globalModal', '#sessionModal', '#tokenModal', '#ownVoiceClashModal', '#portraitTunerModal'];
  for (const sel of ruleHeads) {
    assert.ok(sel.includes('#'), `expected ID-level specificity in selector: ${sel}`);
    const coversAll = sel.includes('[id$=Modal]') || expectedIds.every(id => sel.includes(id));
    assert.ok(coversAll, `expected selector to cover all 5 *Modal dialogs including #portraitTunerModal: ${sel}`);
  }
});
