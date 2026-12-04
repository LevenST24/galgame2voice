import assert from 'node:assert/strict';
import test from 'node:test';
import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';

// Chromium 98-107 (including some Android built-in browsers) and Safari < 15.4 have vh but no dvh.
const SRC = fileURLToPath(new URL('../frontend/src', import.meta.url));
const DYNAMIC = /\d(?:dvh|svh|lvh)\b/;
const GATE = /@supports\s*\(\s*height\s*:\s*100dvh\s*\)\s*\{/g;

function cssFiles(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap(entry => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return cssFiles(path);
    return entry.name.endsWith('.css') ? [path] : [];
  });
}

function strip(path) {
  return readFileSync(path, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
}

// Removes every @supports (height: 100dvh) { ... } block; those only run where dvh works.
function outsideGates(css) {
  let out = '';
  let last = 0;
  for (const match of css.matchAll(GATE)) {
    if (match.index < last) continue;
    out += css.slice(last, match.index);
    let depth = 1;
    let i = match.index + match[0].length;
    while (depth && i < css.length) {
      if (css[i] === '{') depth += 1;
      if (css[i] === '}') depth -= 1;
      i += 1;
    }
    last = i;
  }
  return out + css.slice(last);
}

function declarations(body) {
  return body.split(';').map(part => {
    const i = part.indexOf(':');
    return i > 0 ? [part.slice(0, i).trim(), part.slice(i + 1).trim()] : null;
  }).filter(Boolean);
}

test('--u, the stage unit, has a value without dvh, and uses dvh only where it works', () => {
  const css = strip(join(SRC, 'adv/adv.css'));
  const plain = [...outsideGates(css).matchAll(/--u:\s*([^;]+);/g)].map(m => m[1].trim());
  assert.ok(plain.length, 'no --u outside @supports');
  // A custom property is not checked when declared: a dvh value would leave every
  // calc(N * var(--u)) invalid on a browser without dvh, so it must sit behind @supports.
  assert.deepEqual(plain.filter(v => DYNAMIC.test(v)), []);
  assert.ok(plain.some(v => /100vh/.test(v)), `--u ${plain.join(' | ')}`);
  const gated = [...css.matchAll(GATE)].length;
  assert.ok(gated, 'no @supports (height: 100dvh) block for the dvh --u');
});

test('.toast-root gates its var()+dvh bottom behind @supports so browsers without dvh keep the vh offset', () => {
  const css = strip(join(SRC, 'adv/app.css'));
  const plain = [...outsideGates(css).matchAll(/\.toast-root\s*\{([^}]*)\}/g)]
    .flatMap(([, body]) => declarations(body))
    .filter(([prop]) => prop === 'bottom')
    .map(([, value]) => value);
  assert.ok(plain.length, 'no .toast-root bottom outside @supports');
  assert.deepEqual(plain.filter(v => DYNAMIC.test(v)), []);
  assert.ok(plain.some(v => /100vh/.test(v)), `.toast-root bottom: ${plain.join(' | ')}`);
  assert.match(css, /@supports\s*\(\s*height\s*:\s*100dvh\s*\)\s*\{\s*\.toast-root\s*\{[^}]*bottom:\s*[^;]*100dvh/);
});

test('every dvh size has a vh value first for browsers without dvh', () => {
  const problems = [];
  for (const path of cssFiles(SRC)) {
    const css = outsideGates(strip(path));
    const file = relative(SRC, path);
    for (const [, raw, body] of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
      const selector = raw.split(';').at(-1).trim();
      const seen = new Map();
      for (const [prop, value] of declarations(body)) {
        if (DYNAMIC.test(value)) {
          if (prop.startsWith('--')) problems.push(`${file}: ${selector} ${prop} uses dvh outside @supports`);
          else if (/\bvar\s*\(/.test(value)) problems.push(`${file}: ${selector} ${prop} mixes var() and dvh outside @supports`);
          else if (!seen.has(prop)) problems.push(`${file}: ${selector} ${prop}: ${value} has no vh value before it`);
        } else {
          seen.set(prop, value);
        }
      }
    }
  }
  assert.deepEqual(problems, []);
});
