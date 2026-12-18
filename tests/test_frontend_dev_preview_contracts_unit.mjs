import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const DEV_DIR = fileURLToPath(new URL('../frontend/dev/', import.meta.url));
const SRC_DIR = fileURLToPath(new URL('../frontend/src/', import.meta.url));

function extractHtmlRefs(html) {
  const refs = [];
  const linkRe = /<link\b[^>]*\bhref=["']([^"']+)["']/gi;
  const scriptRe = /<script\b[^>]*\bsrc=["']([^"']+)["']/gi;
  for (const re of [linkRe, scriptRe]) {
    let match;
    while ((match = re.exec(html)) !== null) {
      refs.push(match[1]);
    }
  }
  return refs;
}

function extractJsImports(js) {
  const imports = [];
  const fromRe = /^\s*import\s+[\s\S]*?\s+from\s+['"]([^'"]+)['"]\s*;/gm;
  const sideEffectRe = /^\s*import\s+['"]([^'"]+)['"]\s*;/gm;
  for (const re of [fromRe, sideEffectRe]) {
    let match;
    while ((match = re.exec(js)) !== null) {
      imports.push(match[1]);
    }
  }
  return imports;
}

function assertRelativeRefsResolve(baseFile, refs, { requireSrcPrefix = false } = {}) {
  assert.ok(refs.length > 0, `Expected at least one reference in ${path.basename(baseFile)}`);
  const baseDir = path.dirname(baseFile);
  for (const ref of refs) {
    assert.equal(
      ref.startsWith('.'),
      true,
      `Expected relative reference in ${path.basename(baseFile)}, got: ${ref}`
    );
    if (requireSrcPrefix) {
      assert.equal(
        ref.startsWith('../src/'),
        true,
        `Expected ../src/ reference in ${path.basename(baseFile)}, got: ${ref}`
      );
    }
    const resolved = path.resolve(baseDir, ref);
    assert.equal(
      fs.existsSync(resolved),
      true,
      `Broken reference ${ref} in ${path.basename(baseFile)} (resolved to ${resolved})`
    );
    if (ref.startsWith('../src/')) {
      assert.equal(
        resolved.startsWith(SRC_DIR),
        true,
        `Reference ${ref} escaped frontend/src/: ${resolved}`
      );
    }
  }
}

test('adv-preview.html and sprite-preview.html script/CSS references resolve cleanly', () => {
  const advHtmlPath = path.join(DEV_DIR, 'adv-preview.html');
  const advHtml = fs.readFileSync(advHtmlPath, 'utf8');
  const advRefs = extractHtmlRefs(advHtml);
  assert.deepEqual(advRefs, ['../src/adv/adv.css', './adv-preview.js']);
  assertRelativeRefsResolve(advHtmlPath, advRefs);
  assert.equal(advHtml.includes('id="adv-root"'), true);

  const spriteHtmlPath = path.join(DEV_DIR, 'sprite-preview.html');
  const spriteHtml = fs.readFileSync(spriteHtmlPath, 'utf8');
  const spriteRefs = extractHtmlRefs(spriteHtml);
  assert.deepEqual(spriteRefs, ['../src/adv/sprite.css', './sprite-preview.js']);
  assertRelativeRefsResolve(spriteHtmlPath, spriteRefs);
  assert.equal(spriteHtml.includes('class="adv-stage"'), true);
});

test('adv-preview.js and sprite-preview.js module imports resolve cleanly to frontend/src/', () => {
  const advJsPath = path.join(DEV_DIR, 'adv-preview.js');
  const advImports = extractJsImports(fs.readFileSync(advJsPath, 'utf8'));
  assertRelativeRefsResolve(advJsPath, advImports, { requireSrcPrefix: true });

  const spriteJsPath = path.join(DEV_DIR, 'sprite-preview.js');
  const spriteImports = extractJsImports(fs.readFileSync(spriteJsPath, 'utf8'));
  assertRelativeRefsResolve(spriteJsPath, spriteImports, { requireSrcPrefix: true });
});
