import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';

const read = path => readFileSync(new URL(`../frontend/src/${path}`, import.meta.url), 'utf8');
const [stylesCss, appCss, advCss, interfaceCss] = ['styles.css', 'adv/app.css', 'adv/adv.css', 'interface.css'].map(read);

// Last-wins declarations of every rule whose raw selector list `keep` accepts.
function decls(sheets, keep) {
  const out = {};
  for (const css of sheets) {
    for (const [, raw, body] of css.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}@]+)\{([^{}]*)\}/g)) {
      if (!keep(raw)) continue;
      for (const part of body.split(';')) {
        const i = part.indexOf(':');
        if (i > 0) out[part.slice(0, i).trim()] = part.slice(i + 1).trim();
      }
    }
  }
  return out;
}
const anySelector = matcher => raw => raw.split(',').some(sel => matcher(sel.trim()));
const lastPartIs = (s, selector) => !s.replace(/:not\([^)]*\)/g, '').includes('.is-home') && s.replace(/:not\([^)]*\)/g, '').split(/[\s>+~]+/).at(-1) === selector;
// Rules whose selector ends in `selector`, ignoring :not() and the home screen.
const outsideHome = selector => anySelector(s => lastPartIs(s, selector));

test('session drawer keeps a positive min-height on .session-list inside narrow/short stages', () => {
  const sheets = [stylesCss, appCss, interfaceCss];
  const sidebar = decls(sheets, anySelector(sel => sel.endsWith('.adv-drawer .sidebar')));
  const list = decls(sheets, anySelector(sel => sel === '.session-list' || sel.endsWith('.adv-drawer .session-list')));
  assert.equal(sidebar['overflow-y'], 'auto');
  const minHeightPx = /^(\d+(?:\.\d+)?)px$/.exec(list['min-height'] || '');
  assert.ok(minHeightPx && Number(minHeightPx[1]) >= 80, `expected .adv-drawer .session-list min-height >= 80px, got "${list['min-height'] || ''}"`);
});

test('session drawer inset scales down on short portrait stages instead of locking 48px vertical chrome', () => {
  assert.match(decls([appCss, interfaceCss], anySelector(sel => sel.endsWith('.adv-drawer'))).inset || '', /min\(\s*24px\s*,/);
});

function expandSelectors(raw) {
  const m = raw.match(/:is\(([^()]*)\)/);
  if (!m) return raw.split(',').map(s => s.trim());
  const head = raw.slice(0, m.index), tail = raw.slice(m.index + m[0].length);
  return m[1].split(',').flatMap(part => expandSelectors(`${head}${part.trim()}${tail}`));
}
const measured = selector => raw => raw.includes(selector)
  && expandSelectors(raw).some(s => !s.replace(/:not\([^)]*\)/g, '').includes('.is-home') && s.split(/[\s>+~]+/).at(-1) === selector);
const BASE_KEYS = ['font-size', 'line-height', 'font-weight', 'letter-spacing', 'white-space'];
for (const [label, sheets, keys] of [['adv.css', [advCss], BASE_KEYS], ['adv.css + interface.css', [advCss, interfaceCss], ['font-family', ...BASE_KEYS]]]) {
  for (const [measurer, row] of [['.adv-text-measurer', '.adv-primary-text'], ['.adv-subtitle-measurer', '.adv-subtitle-text']]) {
    test(`${label}: ${measurer} measures text the way ${row} draws it`, () => {
      const m = decls(sheets, measured(measurer)), drawn = decls(sheets, measured(row));
      for (const key of keys) {
        assert.ok(drawn[key], `${label}: missing ${key} on ${row}`);
        assert.equal(m[key], drawn[key], `${label}: ${measurer} ${key} differs from ${row}`);
      }
    });
  }
}

const quickMenu = (...selectors) => selectors.map(s => decls([advCss, interfaceCss], outsideHome(s)));

test('quick menu stays inside stage height and scrolls horizontally on narrow viewports', () => {
  const [strip, menu, track] = quickMenu('.adv-quick-menu-strip', '.adv-quick-menu', '.adv-qm-track');
  assert.match(strip.height || '', /^max\(/);
  assert.match(menu.height || '', /^max\(/);
  assert.equal(menu.left, '0');
  assert.equal(menu['overflow-x'], 'auto');
  assert.equal(track['margin-left'], 'auto');
});

test('quick menu buttons stay single-line and fit within strip height on narrow viewports', () => {
  const [btn, status, strip] = quickMenu('.adv-qm-btn', '.adv-qm-status', '.adv-quick-menu-strip');
  assert.equal(btn['white-space'], 'nowrap');
  assert.equal(btn.flex, 'none');
  const statusMin = /^max\(\s*(\d+(?:\.\d+)?)px/.exec(status['min-height'] || '');
  const stripMin = /^max\(\s*(\d+(?:\.\d+)?)px/.exec(strip.height || '');
  assert.ok(statusMin && stripMin && Number(statusMin[1]) <= Number(stripMin[1]));
});
