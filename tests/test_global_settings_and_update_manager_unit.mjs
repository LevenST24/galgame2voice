import assert from 'node:assert/strict';
import test from 'node:test';

import {
  createUpdateManagerController,
  initUpdateManager,
  loadSystemVersionInfo,
  handleCheckUpdate,
} from '../frontend/src/controllers/update_manager.js';
import {
  readRetentionMinutes,
  getCurrentActiveProvider,
  haveProvidersLoaded,
  hasProviderReadError,
  initGlobalSettings,
} from '../frontend/src/controllers/global_settings.js';

function makeElement(initial = {}) {
  const listeners = new Map();
  const classes = new Set(initial.classes || []);
  return {
    value: '',
    textContent: '',
    innerHTML: '',
    href: '',
    disabled: false,
    hidden: false,
    className: '',
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      contains: (c) => classes.has(c),
    },
    ...initial,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of [...(listeners.get(type) || [])]) {
        fn(event);
      }
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    setAttribute() {},
  };
}

function makeJsonResponse(body, { ok = true, status = 200 } = {}) {
  return {
    ok,
    status,
    headers: { get: () => 'application/json' },
    async json() {
      return body;
    },
    async text() {
      return JSON.stringify(body);
    },
  };
}

function withMockedGlobals(stubs, fn) {
  const originals = new Map();
  for (const [key, val] of Object.entries(stubs)) {
    originals.set(key, key in globalThis ? globalThis[key] : undefined);
    globalThis[key] = val;
  }
  return Promise.resolve()
    .then(fn)
    .finally(() => {
      for (const [key, orig] of originals.entries()) {
        if (orig === undefined) delete globalThis[key];
        else globalThis[key] = orig;
      }
    });
}

// ============================================================================
// update_manager.js tests
// ============================================================================

test('update_manager: loadSystemVersionInfo renders UI, sanitizes release_url, and preserves remote check', async () => {
  const dom = {
    gDashVersionCommit: makeElement({ textContent: '版本: -' }),
    gDashVersionBranch: makeElement(),
    gDashVersionBadge: makeElement(),
    gCurrentCommit: makeElement({ textContent: '-' }),
    gCurrentBranch: makeElement(),
    gReleaseDownloadLink: makeElement(),
    gRemoteStatusTag: makeElement(),
    gUpdateNoticeBox: makeElement(),
    gUpdateNoticeTitle: makeElement(),
    gUpdateNoticeDesc: makeElement(),
    gUpdateNoticeIcon: makeElement(),
  };

  let call = 0;
  await withMockedGlobals(
    {
      document: { getElementById: () => null },
      fetch: async () => {
        call += 1;
        if (call === 1) {
          return makeJsonResponse({
            current_version: '3.11.0',
            current_branch: 'portable',
            has_update: true,
            latest_version: '3.11.1',
            release_url: 'https://evil.example.com/phish',
          });
        }
        return makeJsonResponse({
          current_version: '3.11.0',
          current_branch: 'portable',
          has_update: false,
        });
      },
    },
    async () => {
      const ctrl = createUpdateManagerController(dom);
      const first = await ctrl.loadSystemVersionInfo(true);
      assert.equal(first.has_update, true);
      assert.equal(dom.gDashVersionCommit.textContent, '版本: v3.11.0');
      assert.equal(dom.gDashVersionBranch.textContent, '便携版');
      assert.equal(dom.gReleaseDownloadLink.href, 'https://github.com/LevenST24/galgame2voice/releases');
      assert.equal(dom.gUpdateNoticeIcon.textContent, '🚀');

      // Local-only read preserves previous remote check result for same version.
      const second = await ctrl.loadSystemVersionInfo(false);
      assert.equal(second.has_update, true);
      assert.equal(second.latest_version, '3.11.1');
    },
  );
});

test('update_manager: loadSystemVersionInfo error handling and handleCheckUpdate button lifecycle', async () => {
  const dom = {
    gBtnCheckUpdate: makeElement(),
    gBtnCheckUpdateText: makeElement({ textContent: '检查新版本' }),
    gRemoteStatusTag: makeElement(),
    gUpdateNoticeBox: makeElement(),
  };

  let shouldFail = true;
  await withMockedGlobals(
    {
      document: { getElementById: () => null },
      fetch: async () => {
        if (shouldFail) throw new Error('network down');
        return makeJsonResponse({
          current_version: '3.11.1',
          current_branch: 'source',
          has_update: false,
          latest_version: '3.11.1',
        });
      },
    },
    async () => {
      initUpdateManager(dom);
      const localErr = await loadSystemVersionInfo(false);
      assert.equal(localErr, null);
      assert.equal(dom.gRemoteStatusTag.textContent, '读取受阻');

      await assert.rejects(() => loadSystemVersionInfo(true), /无法连接本机服务/);
      assert.equal(dom.gUpdateNoticeBox.classList.contains('hidden'), true);

      shouldFail = false;
      await handleCheckUpdate();
      assert.equal(dom.gBtnCheckUpdate.disabled, false);
      assert.equal(dom.gBtnCheckUpdateText.textContent, '检查新版本');
    },
  );
});

// ============================================================================
// global_settings.js tests
// ============================================================================

test('global_settings: readRetentionMinutes validates integer range 1..10080', () => {
  assert.equal(readRetentionMinutes('1'), 1);
  assert.equal(readRetentionMinutes(10080), 10080);
  assert.equal(readRetentionMinutes(' 60 '), 60);

  for (const bad of ['', '   ', '0', '-5', '10081', '1.5', 'abc', null, undefined]) {
    assert.throws(() => readRetentionMinutes(bad), /1 到 10080/);
  }
});

test('global_settings: facade defaults and initGlobalSettings initialization', () => {
  assert.equal(getCurrentActiveProvider(), null);
  assert.equal(haveProvidersLoaded(), false);
  assert.equal(hasProviderReadError(), false);

  const dom = {
    globalModal: makeElement({ hidden: true }),
    gTabs: makeElement(),
    gBtnCloseGlobal: makeElement(),
  };
  initGlobalSettings(dom, {});
  assert.equal(getCurrentActiveProvider(), null);
});
