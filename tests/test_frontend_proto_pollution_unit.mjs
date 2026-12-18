import assert from 'node:assert/strict';
import test from 'node:test';
import {
  normalizeLines,
  normalizeSnapshot,
  pickSettings,
  portableSnapshot,
} from '../frontend/src/session_data.js';
import {
  DEFAULT_GLOBAL,
  DEFAULT_SESSION_SETTINGS,
  applySessionImport,
  prepareSessionImport,
} from '../frontend/src/store.js';

function assertCleanObjectPrototype() {
  assert.equal(({}).polluted, undefined);
  assert.equal(Object.prototype.polluted, undefined);
  assert.equal(Object.prototype.isAdmin, undefined);
}

test('pickSettings ignores __proto__, constructor, and prototype keys', () => {
  const malicious = JSON.parse(
    '{"__proto__":{"polluted":"yes"},"constructor":{"prototype":{"isAdmin":true}},"prototype":{"polluted":"yes"},"autoSpeak":false}',
  );
  const picked = pickSettings(malicious, DEFAULT_SESSION_SETTINGS);
  assertCleanObjectPrototype();
  assert.equal(Object.keys(picked).length > 0, true);
  assert.equal(Object.hasOwn(picked, '__proto__'), false);
  assert.equal(Object.hasOwn(picked, 'constructor'), false);
  assert.equal(Object.hasOwn(picked, 'prototype'), false);
});

test('normalizeSnapshot and portableSnapshot do not pollute Object.prototype', () => {
  const rawJson = JSON.parse(
    JSON.stringify({
      version: 1,
      activeId: 's1',
      global: {
        __proto__: { polluted: 'global' },
        constructor: { prototype: { isAdmin: true } },
        prototype: { polluted: 'global-proto' },
      },
      sessions: [
        {
          id: 's1',
          title: 'Test',
          settings: JSON.parse('{"__proto__":{"polluted":"sess"},"constructor":{"prototype":{"isAdmin":true}}}'),
          messages: [
            {
              id: 'm1',
              role: 'assistant',
              content: 'hello',
              lines: [
                {
                  index: 0,
                  zh: '你好',
                  ja: 'こんにちは',
                  __proto__: { polluted: 'line' },
                },
              ],
            },
          ],
        },
      ],
    }),
  );

  const normalized = normalizeSnapshot(rawJson, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL);
  assertCleanObjectPrototype();
  assert.equal(normalized.sessions.length, 1);

  const portable = portableSnapshot(normalized);
  assertCleanObjectPrototype();
  assert.equal(portable.sessions.length, 1);
});

test('normalizeLines does not pollute Object.prototype on malicious line payloads', () => {
  const maliciousLines = [
    JSON.parse('{"index":0,"zh":"a","ja":"b","emotion":"neutral","__proto__":{"polluted":"line"},"constructor":{"prototype":{"isAdmin":true}}}'),
  ];
  const lines = normalizeLines(maliciousLines);
  assertCleanObjectPrototype();
  assert.equal(lines.length, 1);
  assert.equal(lines[0].zh, 'a');
});

test('prepareSessionImport and applySessionImport do not pollute Object.prototype', () => {
  const maliciousImport = JSON.stringify({
    format: 'galgame2voice.chat',
    version: 1,
    activeId: 'imp-1',
    global: {
      __proto__: { polluted: 'imp-global' },
      constructor: { prototype: { isAdmin: true } },
    },
    sessions: [
      {
        id: 'imp-1',
        title: 'Imported',
        settings: {
          __proto__: { polluted: 'imp-sess' },
        },
        messages: [{ id: 'm1', role: 'user', content: 'hi', ts: Date.now() }],
      },
    ],
  });

  const prepared = prepareSessionImport(maliciousImport);
  assertCleanObjectPrototype();
  assert.equal(prepared.sessions.length, 1);

  applySessionImport(prepared, prepared.sessions);
  assertCleanObjectPrototype();
});
