import { describe, it } from 'node:test';
import assert from 'node:assert/strict';

import { homeExcerpt, createTitleActions } from '../frontend/src/adv/actions.js';
import { GREETING } from '../frontend/src/store.js';
import { lastCharacterLine } from '../frontend/src/adv/backlog_global_search.js';
import { ADV_LABELS, validateAdvField, validateAdvLanguages } from '../frontend/src/adv/settings.js';

describe('adv/actions.js: homeExcerpt', () => {
  it('returns empty excerpt for empty or missing messages', () => {
    assert.deepEqual(homeExcerpt(), { zh: '', ja: '', user: '', line: null });
    assert.deepEqual(homeExcerpt([]), { zh: '', ja: '', user: '', line: null });
  });

  it('skips assistant messages with only whitespace content or lines', () => {
    const messages = [
      { role: 'user', content: 'early' },
      { role: 'assistant', id: 'a1', ts: 100, content: 'valid zh', japanese: 'valid ja' },
      { role: 'user', content: 'late' },
      { role: 'assistant', id: 'a2', ts: 200, content: '   ', lines: [{ zh: '  ', ja: '' }] },
    ];
    const res = homeExcerpt(messages);
    assert.equal(res.zh, 'valid zh');
    assert.equal(res.ja, 'valid ja');
    assert.equal(res.user, 'early');
    assert.equal(res.messageId, 'a1');
    assert.equal(res.ts, 100);
    assert.equal(res.line, null);
  });

  it('clones the matched line and finds preceding user turn', () => {
    const line = { zh: '你好', ja: 'こんにちは', speaker: 'A' };
    const messages = [
      { role: 'user', content: 'hi' },
      { role: 'assistant', id: 'm1', ts: 500, lines: [line, { zh: '   ', ja: '  ' }] },
      { role: 'user', content: 'afterwards' },
    ];
    const res = homeExcerpt(messages);
    assert.equal(res.zh, '你好');
    assert.equal(res.ja, 'こんにちは');
    assert.equal(res.user, 'hi');
    assert.deepEqual(res.line, line);
    assert.notEqual(res.line, line);
  });

  it('quotes the last line with words, not a trailing silence', () => {
    const lines = [{ zh: '电车已经开走了。', ja: '電車、行っちゃったね。' }, { zh: '……', ja: '……' }];
    const messages = [{ role: 'assistant', id: 'm3', ts: 1, lines }];
    assert.equal(homeExcerpt(messages).zh, '电车已经开走了。');
    assert.equal(lastCharacterLine(messages).line.zh, '电车已经开走了。');
    // A reply that is nothing but silence is still that.
    assert.equal(homeExcerpt([{ role: 'assistant', lines: [lines[1]] }]).zh, '……');
  });

  it('does not quote the how-to text of an unused chat as her words', () => {
    const messages = [{ role: 'assistant', content: GREETING, noVoice: true, ts: 1 }];
    assert.equal(homeExcerpt(messages).zh, '');
    const { listSessions } = createTitleActions({ getSessions: () => [{ id: 's', messages }], getProfiles: () => [] });
    assert.equal(listSessions()[0].lastLine, '');
  });

  it('handles ja-only line without falling back to msg.japanese', () => {
    const messages = [
      { role: 'assistant', id: 'm2', ts: 1, japanese: 'ignored', lines: [{ zh: '', ja: 'はい' }] },
    ];
    const res = homeExcerpt(messages);
    assert.equal(res.zh, '');
    assert.equal(res.ja, 'はい');
    assert.equal(res.user, '');
  });
});

describe('adv/actions.js: createTitleActions', () => {
  function makeDeps(overrides = {}) {
    const calls = [];
    const deps = {
      getSessions: () => [
        {
          id: 's1',
          title: '',
          updatedAt: 100,
          settings: { voiceProfileId: 'p1', advBackground: 'bg1', advBgTime: 'night' },
          messages: [{ role: 'user', content: 'u1' }, { role: 'assistant', id: 'a1', ts: 100, content: 'c1' }],
        },
        {
          id: 's2',
          title: 'Second',
          updatedAt: 200,
          settings: { voiceProfileId: 'missing' },
          lastLine: 'server last',
          hasServerMessages: true,
          messages: [{ role: 'user', content: 'u2' }],
        },
      ],
      getProfiles: () => [{ id: 'p1', name: 'Alice', work: 'WorkA' }],
      startNew: (opts) => { calls.push(['startNew', opts]); return 'new-id'; },
      loadSession: (id) => { calls.push(['loadSession', id]); return id; },
      openCharacters: () => { calls.push(['openCharacters']); },
      openSettings: (page) => { calls.push(['openSettings', page]); },
      getBackgroundUrl: (id, time, work) => `${id}:${time}:${work}`,
      isBehindServer: (id) => id === 's2',
      ...overrides,
    };
    return { deps, calls };
  }

  it('sorts sessions by updatedAt desc and resolves profile, background, and behind-server state', () => {
    const { deps } = makeDeps();
    const actions = createTitleActions(deps);
    const list = actions.listSessions();
    assert.equal(list.length, 2);
    assert.equal(list[0].id, 's2');
    assert.equal(list[0].title, 'Second');
    assert.equal(list[0].characterName, '');
    assert.equal(list[0].lastLine, 'server last');
    assert.equal(list[0].excerpt.zh, 'server last');
    assert.equal(list[0].excerpt.user, 'u2');
    assert.equal(list[0].hasUserMessages, true);

    assert.equal(list[1].id, 's1');
    assert.equal(list[1].title, '新对话');
    assert.equal(list[1].characterName, 'Alice');
    assert.equal(list[1].background, 'bg1:night:WorkA');
  });

  it('continueLatest loads newest session or starts new when empty', () => {
    const { deps, calls } = makeDeps();
    const actions = createTitleActions(deps);
    assert.equal(actions.continueLatest(), 's2');
    assert.deepEqual(calls.at(-1), ['loadSession', 's2']);

    const empty = createTitleActions({ ...deps, getSessions: () => [] });
    assert.equal(empty.continueLatest(), 'new-id');
  });

  it('startNewWith forwards only voiceProfileId, advBackground, advBgTime', () => {
    const { deps, calls } = makeDeps();
    const actions = createTitleActions(deps);
    actions.startNewWith({ voiceProfileId: 'p1', advBackground: 'b', advBgTime: 'day', extra: 123 });
    assert.deepEqual(calls[0], ['startNew', { voiceProfileId: 'p1', advBackground: 'b', advBgTime: 'day' }]);
  });

  it('listCharacters maps id, name, work', () => {
    const { deps } = makeDeps();
    const actions = createTitleActions(deps);
    assert.deepEqual(actions.listCharacters(), [{ id: 'p1', name: 'Alice', work: 'WorkA' }]);
  });
});

describe('adv/settings.js: validateAdvField & validateAdvLanguages', () => {
  const defaults = {
    advPlayerName: 'Player',
    advPrimaryLanguage: 'zh',
    advSubtitleLanguage: 'ja',
    advWindowOpacity: 80,
    advTextIntervalMs: 30,
    advInterruptVoice: true,
    advAutoBaseMs: 1000,
    advAutoPerCharMs: 50,
    advAutoMode: 'voice-priority',
    advOutfit: '',
    advBlink: true,
    advLipSync: false,
  };

  it('exposes expected ADV_LABELS', () => {
    assert.equal(ADV_LABELS.true, '开启');
    assert.equal(ADV_LABELS.false, '关闭');
    assert.equal(ADV_LABELS.none, '无');
  });

  it('validates boolean fields from booleans and strings, rejecting invalid values', () => {
    assert.deepEqual(validateAdvField('advInterruptVoice', true, defaults), { valid: true, value: true });
    assert.deepEqual(validateAdvField('advBlink', 'false', defaults), { valid: true, value: false });
    const bad = validateAdvField('advLipSync', 'yes', defaults);
    assert.equal(bad.valid, false);
    assert.match(bad.error, /口型同步/);
  });

  it('validates numeric fields at boundaries and rejects NaN / out-of-range', () => {
    assert.deepEqual(validateAdvField('advWindowOpacity', '0', defaults), { valid: true, value: 0 });
    assert.deepEqual(validateAdvField('advWindowOpacity', 100, defaults), { valid: true, value: 100 });
    assert.equal(validateAdvField('advWindowOpacity', '', defaults).valid, false);
    assert.equal(validateAdvField('advWindowOpacity', 'abc', defaults).valid, false);
    assert.equal(validateAdvField('advWindowOpacity', 101, defaults).valid, false);
    assert.equal(validateAdvField('advWindowOpacity', -1, defaults).valid, false);
  });

  it('validates string/enum fields and unknown keys', () => {
    assert.deepEqual(validateAdvField('advPrimaryLanguage', 'ja', defaults), { valid: true, value: 'ja' });
    assert.equal(validateAdvField('advPrimaryLanguage', 'fr', defaults).valid, false);
    const unknown = validateAdvField('unknownKey', 'x', defaults);
    assert.equal(unknown.valid, false);
    assert.match(unknown.error, /unknownKey/);
  });

  it('validateAdvLanguages rejects identical non-empty languages and allows distinct/empty', () => {
    assert.equal(validateAdvLanguages('zh', 'zh'), '主要语言和字幕语言不能相同。');
    assert.equal(validateAdvLanguages('zh', 'ja'), null);
    assert.equal(validateAdvLanguages('zh', 'none'), null);
    assert.equal(validateAdvLanguages('', ''), null);
  });
});
