import test from 'node:test';
import assert from 'node:assert/strict';

import { fakeDocument, fakeClock } from './helpers/adv_dom.mjs';
import { formatDisplayQuote, createTextbox } from '../frontend/src/adv/textbox.js';
import { formatTurnTimelineEntry, mountAdv } from '../frontend/src/adv/adv_app.js';

function withFakeDoc(fn) {
  const prevDoc = globalThis.document;
  const doc = fakeDocument();
  globalThis.document = doc;
  try {
    return fn(doc);
  } finally {
    globalThis.document = prevDoc;
  }
}

test('formatDisplayQuote wraps character speech and preserves quotes and stage directions', () => {
  assert.equal(formatDisplayQuote('', 'character'), '');
  assert.equal(formatDisplayQuote(null, 'character'), '');
  assert.equal(formatDisplayQuote('你好', 'character'), '「你好」');
  assert.equal(formatDisplayQuote('「你好」', 'character'), '「你好」');
  assert.equal(formatDisplayQuote('“你好”', 'character'), '“你好”');
  assert.equal(formatDisplayQuote('「你好', 'character'), '「你好」');
  assert.equal(formatDisplayQuote('你好」', 'character'), '「你好」');
  assert.equal(formatDisplayQuote('（转过身去）', 'character'), '（转过身去）');
  assert.equal(formatDisplayQuote('旁白内容', 'narration'), '旁白内容');
  assert.equal(formatDisplayQuote('玩家台词', 'player'), '玩家台词');
});

test('createTextbox public lifecycle: mount, speaker, reveal, input, error, hidden, destroy', () => {
  withFakeDoc((doc) => {
    const container = doc.createElement('div');
    const clock = fakeClock();
    const tb = createTextbox(container, {
      clock,
      getSettings: () => ({ advPrimaryLanguage: 'zh', advBilingual: true, advWindowOpacity: 0.9 }),
    });

    assert.equal(container.children.length, 1);
    assert.equal(tb.rootEl.parentNode, container);

    tb.setSpeaker({ name: '凌', mode: 'character' });
    assert.deepEqual(tb.currentSpeaker, { name: '凌', mode: 'character' });

    tb.activate({ zh: '测试台词', ja: 'テスト', mode: 'character' }, { reducedMotion: true });
    tb.reveal('测试台词', { durationMs: 0, pageIndex: 0, pageCount: 1 });
    tb.completeReveal();
    assert.equal(tb.currentPrimaryText, '测试台词');

    tb.enterInput();
    tb.setDraft('hello');
    assert.equal(tb.draft, 'hello');
    tb.setCanSend(false);
    tb.setCanSend(true);
    tb.releaseInput();

    tb.showError('网络错误');
    tb.clearError();

    tb.setHidden(true);
    assert.equal(tb.isHidden, true);
    tb.setHidden(false);
    assert.equal(tb.isHidden, false);

    tb.destroy();
    assert.equal(tb.rootEl.parentNode, null);
  });
});

test('formatTurnTimelineEntry formats telemetry entry', () => {
  const formatted = formatTurnTimelineEntry({
    turnId: 't1',
    totalMs: 123.4,
    firstTokenMs: 45.2,
    firstAudioMs: 88.9,
  });
  assert.equal(typeof formatted, 'string');
  assert.ok(formatted.length > 0);
});

test('mountAdv mounts into fakeDocument and unmount is idempotent', () => {
  withFakeDoc((doc) => {
    const root = doc.createElement('div');
    const clock = fakeClock();
    const controller = {
      getState: () => ({}),
      subscribe: () => () => {},
      on: () => () => {},
    };
    const audio = {
      stopLine: () => {},
      playLine: async () => {},
    };

    const app = mountAdv(
      { root },
      {
        controller,
        audio,
        clock,
        raf: (fn) => clock.setTimeout(fn, 16),
        cancelRaf: (id) => clock.clearTimeout(id),
        getSession: () => ({ id: 's1', character_id: 1, messages: [], settings: {} }),
        voiceEnabled: () => false,
        loadPortrait: async () => null,
        getCharacter: () => ({ id: 1, name: '凌' }),
      },
    );

    assert.equal(typeof app.update, 'function');
    assert.equal(typeof app.prepareHome, 'function');
    assert.equal(typeof app.reloadCharacters, 'function');
    assert.equal(typeof app.getRecentTurnTimelines, 'function');
    assert.equal(typeof app.unmount, 'function');
    assert.deepEqual(app.getRecentTurnTimelines(), []);

    app.prepareHome();
    app.unmount();
    // Second unmount should be a safe no-op
    app.unmount();
  });
});
