import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';

// iOS Safari zooms the page in when a field whose text is under 16px gets focus, and stays zoomed.
// On touch screens the fields a player types into must reach 16px; desktop sizes stay as they are.
const strip = css => css.replace(/\/\*[\s\S]*?\*\//g, '');
const advCss = strip(readFileSync(new URL('../frontend/src/adv/adv.css', import.meta.url), 'utf8'));
const interfaceCss = strip(readFileSync(new URL('../frontend/src/interface.css', import.meta.url), 'utf8'));

// Splits a stylesheet into top-level rules and the bodies of its @media blocks.
function split(css) {
  const top = [];
  const media = [];
  let i = 0;
  while (i < css.length) {
    const open = css.indexOf('{', i);
    if (open < 0) break;
    const head = css.slice(i, open).trim();
    let depth = 1;
    let j = open + 1;
    while (depth && j < css.length) {
      if (css[j] === '{') depth++;
      else if (css[j] === '}') depth--;
      j++;
    }
    const body = css.slice(open + 1, j - 1);
    if (head.startsWith('@media')) media.push({ query: head.slice(6).trim(), body });
    else if (!head.startsWith('@')) top.push(`${head}{${body}}`);
    i = j;
  }
  return { top: top.join('\n'), media };
}

function decls(css, matches) {
  const out = {};
  for (const [, raw, body] of css.matchAll(/([^{}@]+)\{([^{}]*)\}/g)) {
    if (!raw.split(/,(?![^()]*\))/).some(s => matches(s.trim()))) continue;
    for (const part of body.split(';')) {
      const k = part.indexOf(':');
      if (k > 0) out[part.slice(0, k).trim()] = part.slice(k + 1).trim();
    }
  }
  return out;
}

const lastPart = sel => s => {
  const c = s.replace(/:not\([^)]*\)/g, '');
  return !c.includes('.is-home') && c.split(/[\s>+~]+/).at(-1) === sel;
};

const sheets = [advCss, interfaceCss].map(split);
const plain = sel => Object.assign({}, ...sheets.map(s => decls(s.top, lastPart(sel))));
const coarseCss = sheets.flatMap(s => s.media.filter(m => m.query === '(pointer: coarse)').map(m => m.body)).join('\n');
const coarse = (matches) => decls(coarseCss, matches);

// Evaluates a CSS length such as max(16px, calc(24 * var(--u))) to px at one --u, with lines of the usual size (--t = --u).
function px(value, u) {
  const js = value.replace(/var\(--[ut]\)/g, String(u)).replace(/(\d)px/g, '$1')
    .replace(/\bcalc\(/g, '(').replace(/\bmax\(/g, 'Math.max(').replace(/\bmin\(/g, 'Math.min(');
  assert.match(js, /^[\d\s.()*+\-/,Mathaxinm]+$/, `cannot evaluate ${value}`);
  return Function(`return ${js}`)();
}

test('reply box reaches 16px on touch screens and keeps its desktop size', () => {
  assert.equal(plain('.adv-player-textarea')['font-size'], 'calc(24 * var(--u))');
  const touch = coarse(s => s === '.adv-player-textarea');
  assert.match(touch['font-size'] || '', /^max\(16px,\s*calc\(24 \* var\(--u\)\)\)$/);
  for (const u of [0.205, 0.334, 0.427, 0.615]) assert.ok(px(touch['font-size'], u) >= 16);
  assert.equal(px(touch['font-size'], 0.897), 24 * 0.897);
});

test('two rows of the reply box still fit above the quick menu on a sideways phone', () => {
  const base = plain('.adv-player-textarea');
  const touch = { ...base, ...coarse(s => s === '.adv-player-textarea') };
  const top = plain('.adv-text-column').top;
  const menu = plain('.adv-quick-menu-strip').height;
  const border = Number(/^([\d.]+)px/.exec(touch.border)[1]);
  const [padTop, , padBottom = padTop] = touch.padding.match(/[a-z-]*\((?:[^()]|\([^()]*\))*\)|[^\s()]+/g);
  // 800x360 and 667x375 held sideways
  for (const u of [360 / 1080, 375 / 1080]) {
    const lineHeight = px(touch['line-height'], u);
    assert.ok(lineHeight >= px(touch['font-size'], u), 'rows must not be shorter than the text');
    const box = 2 * lineHeight + px(padTop, u) + px(padBottom, u) + 2 * border;
    const room = 1080 * u - px(menu, u) - px(top, u);
    assert.ok(box <= room, `reply box ${box.toFixed(1)}px > ${room.toFixed(1)}px at --u=${u.toFixed(3)}`);
  }
});

test('reply box and its send/mic buttons stay above the quick menu on portrait and short-landscape phones', () => {
  const base = plain('.adv-player-textarea');
  const touch = { ...base, ...coarse(s => s === '.adv-player-textarea') };
  const rootVars = coarse(s => s === '.adv-textbox-root:has(.adv-player-input-wrap:not(.is-hidden))');
  const colTouch = coarse(s => s === '.adv-textbox-root:has(.adv-player-input-wrap:not(.is-hidden)) .adv-text-column');
  const nameTouch = coarse(s => s === '.adv-textbox-root:has(.adv-player-input-wrap:not(.is-hidden)) .adv-name-plate');
  const resolveVars = value => value.replace(/var\((--[a-z0-9-]+)\)/g, (m, k) => (rootVars[k] ? `(${rootVars[k]})` : m));
  const topExpr = resolveVars(colTouch.top || plain('.adv-text-column').top);
  const nameTopExpr = resolveVars(nameTouch.top || plain('.adv-name-plate').top);
  const menu = plain('.adv-quick-menu-strip').height;
  const border = Number(/^([\d.]+)px/.exec(touch.border)[1]);
  const [padTop, , padBottom = padTop] = touch.padding.match(/[a-z-]*\((?:[^()]|\([^()]*\))*\)|[^\s()]+/g);
  const btnHeight = plain('.adv-player-send-btn').height;

  // Portrait phones (375x667, 390x844, 430x932) and landscape phones with Safari toolbar (667x325, 844x330)
  for (const u of [375 / 1920, 390 / 1920, 430 / 1920, 325 / 1080, 330 / 1080]) {
    const topPx = px(topExpr, u);
    const nameTopPx = px(nameTopExpr, u);
    const lineHeight = px(touch['line-height'], u);
    const box = 2 * lineHeight + px(padTop, u) + px(padBottom, u) + 2 * border;
    const stripTop = 1080 * u - px(menu, u);
    assert.ok(topPx + box <= stripTop, `reply box bottom ${(topPx + box).toFixed(1)}px > quick menu top ${stripTop.toFixed(1)}px at --u=${u.toFixed(3)}`);
    const btnBottom = topPx + box / 2 + px(btnHeight, u) / 2;
    assert.ok(btnBottom <= stripTop, `send/mic button bottom ${btnBottom.toFixed(1)}px > quick menu top ${stripTop.toFixed(1)}px at --u=${u.toFixed(3)}`);
    assert.ok(nameTopPx + 48 * u <= topPx, `name plate overlaps reply box at --u=${u.toFixed(3)}`);
  }

  // Larger touch viewports keep the normal stage positions
  for (const u of [375 / 1080, 820 / 1920, 1180 / 1920]) {
    assert.ok(Math.abs(px(topExpr, u) - 884 * u) < 0.01, `expected unchanged text column top at --u=${u.toFixed(3)}`);
    assert.ok(Math.abs(px(nameTopExpr, u) - 822 * u) < 0.01, `expected unchanged name plate top at --u=${u.toFixed(3)}`);
  }
});

test('settings and token fields reach 16px on touch screens, check boxes and sliders untouched', () => {
  const field = s => s.startsWith(":is([id$=Modal], #_) :is(input:not(");
  const touch = coarse(field);
  assert.equal(touch['font-size'], '16px');
  const rule = [...coarseCss.matchAll(/([^{}]+)\{[^{}]*font-size:\s*16px/g)].map(m => m[1]).find(s => field(s.trim()));
  for (const kind of ['checkbox', 'radio', 'range']) assert.ok(rule.includes(`:not([type=${kind}])`));
  for (const tag of ['select', 'textarea']) assert.ok(rule.includes(tag));
  assert.equal(decls(split(interfaceCss).top, field)['font-size'], '14px');
});

test('quick taps through lines do not double-tap zoom the stage', () => {
  assert.equal(plain('.adv-shell')['touch-action'], 'manipulation');
});
