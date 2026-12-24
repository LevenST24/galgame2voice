import assert from 'node:assert/strict';
import test from 'node:test';
import { lastCharacterLine, resolveHistoryHitLine } from '../frontend/src/adv/backlog_global_search.js';
import { buildRecallScript, startRecall } from '../frontend/src/adv/recall_runner.js';
import { GREETING } from '../frontend/src/store.js';
import { fakeClock, fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { imageClass, mountApp, openLog, ready } from './helpers/adv_log_app.mjs';
import { conversationHarness } from './helpers/js_a_cases.mjs';

const NOW = Date.UTC(2026, 11, 20), LONG_AGO = NOW - 8 * 24 * 60 * 60 * 1000, VOICE = { id: 7, name: '角色A' };
const NONE = { status: 'skipped', chunks: [] }, FAILED = { status: 'failed', chunks: [] };
const evil = '<img src=x onerror=alert(1)>';
const line = (index, zh, ja, audio = ready(index), extra) => ({ index, zh, ja, act: {}, audio, ...extra });
const said = (id, lines, extra) => ({ id, role: 'assistant', ts: NOW, lines, ...extra });
const asked = (id, content, extra) => ({ id, role: 'user', content, ts: NOW, ...extra });
const old = extra => said('old', undefined, { content: '旧台词', japanese: 'Legacy Voice', ...extra });

// 「记录」 with a remake of a voice that the test answers.
function open(t, messages, deps) {
  const remakes = [];
  const h = openLog(t, { id: 's', messages }, { wallNow: () => NOW + 1000 * remakes.length,
    getRecoveryVoice: () => VOICE,
    regenerateLineAudio: ({ signal, messageId, lineIndex }) => new Promise((resolve, reject) => {
      remakes.push({ signal, of: [messageId, lineIndex], resolve, reject });
    }), ...deps });
  const part = (index, selector) => h.all('.adv-log-entry')[index].querySelector(selector);
  const remake = index => part(index, '.adv-log-regenerate-btn');
  const status = index => part(index, '.adv-log-audio-status');
  return { ...h, remakes, part, remake, replay: index => part(index, '.adv-log-replay-btn'),
    emit: h.controller.emit, finish: result => h.audio.finish(result),
    note: index => status(index).hidden ? '' : status(index).textContent,
    playing: () => h.all('.is-playing').map(button => button.closest('.adv-log-entry').dataset.msgId),
    async make(answer) {
      remake(0).click();
      answer?.(remakes.at(-1));
      await microtasks();
    } };
}

test('the log lists all that was said, by whom, in the chosen languages, with markup shown as text', t => {
  const settings = {}, greeting = said('g', null, { content: GREETING, noVoice: true });
  const h = open(t, [greeting, asked('u1', '早', { picture: 'abc.jpg' }),
    said('a1', [line(0, '早安', 'おはよう'), line(1, evil, `${evil}ja`, NONE), line(2, '嗯', ' ', NONE, { noVoice: true }), line(3, '她笑了。', '', NONE, { act: { aside: true } }), line(4, '打扰了', '', NONE, { act: { by: '宁宁' } })]),
    old(), asked('u2', evil, { failed: { error: '连接超时' } }),
  ], { getSettings: () => settings });
  const seen = () => h.all('.adv-log-entry').map(entry => ['.adv-log-speaker', '.adv-log-primary', '.adv-log-subtitle']
    .map(selector => entry.querySelector(selector)?.textContent));
  assert.deepEqual(seen(), [['我', '早', undefined], ['栞', '早安', 'おはよう'], ['栞', evil, `${evil}ja`],
    ['栞', '嗯', undefined], ['旁白', '她笑了。', undefined], ['宁宁', '打扰了', undefined], ['栞', '旧台词', 'Legacy Voice'], ['我', evil, undefined]]);
  assert.ok(h.all('div').every(element => !element.innerHTML));
  assert.equal(h.part(0, 'img').src, '/audio/pictures/abc.jpg');
  assert.equal(h.part(7, '.adv-log-failure').textContent, '未收到回复：连接超时');
  assert.deepEqual([h.replay(3), h.remake(3), h.replay(4), h.part(4, '.adv-log-fav')], [null, null, null, null], 'a line that never had a voice offers none');
  Object.assign(settings, { advPlayerName: '旅人', advPrimaryLanguage: 'ja', advSubtitleLanguage: 'none' });
  h.log.renderAll();
  assert.deepEqual(seen().map(entry => entry[1]), ['早', 'おはよう', `${evil}ja`, '嗯', '她笑了。', '打扰了', 'Legacy Voice', evil]);
  assert.deepEqual([seen()[0][0], open(t, [greeting]).texts()], ['旅人', [GREETING]], 'a new chat shows the how-to');
});

test('a failed message can be sent again or leads to the settings that help', t => {
  for (const [code, buttons, calls] of [['PROVIDER_ERROR', ['重新发送', '去设置'], { models: 1, settings: 0 }],
    ['OPENAI_RATE_LIMIT', ['重新发送', '去设置'], { models: 0, settings: 1 }],
    ['cancelled', ['重新发送'], { models: 0, settings: 0 }]]) {
    const h = mountApp(t, { messages: [asked('u', '在吗', { failed: { error: '出错了', code } })] });
    const actions = () => h.app.backlog.element.querySelectorAll('.adv-error-btn');
    h.app.action('log');
    assert.deepEqual(actions().map(button => button.textContent), buttons);
    actions()[1]?.click();
    assert.deepEqual(h.calls, calls);
    h.app.action('close_overlay');
    h.app.action('log');
    actions()[0].click();
    assert.deepEqual([h.controller.retried[0].id, h.app.backlog], ['u', null]);
  }
});

test('every line tells whether its voice can be heard and offers what helps', t => {
  const PLAY = '播放语音', ANEW = '用当前音色重新生成', chunk = { audio_url: '/x.wav' };
  const one = (audio, ja = 'はい', extra) => said('a', [line(0, '好', ja, audio)], extra);
  for (const [message, title, offer, note = ''] of [
    [one(ready(0)), PLAY, '重念'], [one(NONE), '无语音', ANEW],
    [one({ status: 'pending', chunks: [] }), '语音生成中', null],
    [one({ status: 'failed', chunks: [chunk] }), PLAY, ANEW, '部分语音未生成，可重新生成'],
    [one(FAILED, ' '), '无语音', '这句缺少可配音的日文台词'], [old(), '无语音', ANEW],
    [one(FAILED, 'あ'.repeat(2001)), '无语音', '这句台词过长，暂时无法单句重新生成'],
    [one(ready(0), 'はい', { ts: LONG_AGO }), '语音已过期（超过7天）', ANEW],
    [old({ audioChunks: [{ url: '/x.wav' }, '/y.wav'] }), PLAY, '重念'],
    [old({ audio_url: '/x.wav' }), PLAY, '重念'], [old({ audio: { chunks: [chunk] } }), PLAY, '重念'],
  ]) {
    const h = open(t, [message]), button = h.replay(0), remake = h.remake(0);
    const offered = remake.hidden ? null : remake.disabled ? remake.title : remake.textContent;
    assert.deepEqual([button.title, button.disabled, offered, h.note(0)], [title, title !== PLAY, offer, note]);
    button.click();
    assert.deepEqual(h.audio.played.map(([id, index]) => [id, index]), title === PLAY ? [[message.id, 0]] : []);
  }
  let voiceOn = false, chosen = 0;
  const h = open(t, [one(ready(0))],
    { voiceEnabled: () => voiceOn, getRecoveryVoice: () => null, onChooseVoice: () => { chosen += 1; } });
  assert.deepEqual([h.replay(0).title, h.remake(0).hidden], ['语音已关闭', true]);
  voiceOn = true;
  h.session.messages[0].ts = LONG_AGO;
  h.log.renderAll();
  assert.equal(h.remake(0).textContent, '选择音色');
  h.remake(0).click();
  assert.deepEqual([chosen, h.remakes.length], [1, 0]);
});

test('语音 plays exactly that line, one at a time, and shows which until it ends', async t => {
  let others = 0, recording;
  const h = open(t, [asked('u', '听', { voiceKey: 'rec' }), said('a', [line(0, '一', 'いち'), line(1, '二', 'に')]),
    old({ audioUrls: ['/old.wav'] })],
  { stopOtherVoice: () => { others += 1; }, playUserVoice: (msg, control) => { recording = control; } });
  const first = ['a', 0, '/audio/0.wav'];
  for (const [index, played] of [[1, first], [1, first], [2, ['a', 1, '/audio/1.wav']], [3, ['old', 0, '/old.wav']]]) {
    h.replay(index).click();
    await microtasks();
    for (let i = 0; i < 2; i += 1) {
      assert.deepEqual([h.audio.played.at(-1), h.playing()], [played, [played[0]]]);
      assert.ok(h.replay(index).classList.contains('is-playing'));
      h.log.renderAll(); // still so after the list was drawn again
    }
  }
  await h.finish('ended');
  assert.deepEqual([h.playing(), others], [[], 4]);
  h.part(0, '.adv-log-user-recording-btn').click();
  for (const on of [true, false]) {
    recording.setPlaying(on);
    assert.deepEqual(h.playing(), on ? ['u'] : []);
  }
  h.replay(1).click();
  h.log.closeButton.click();
  await microtasks();
  assert.deepEqual(h.playing(), [], 'closing the log ends the voice');
});

test('a voice that would not load can be tried again; one that is gone can be made anew', async t => {
  for (const [outcome, gone, note] of [['failed', true, /^语音已过期或不可用$/], ['blocked', false, /^$/],
    ['network', false, /加载失败，请稍后/], ['timeout', false, /加载超时，请稍后/]]) {
    const h = open(t, [said('a', [line(0, '一', 'いち')]), old({ audioUrls: ['/old.wav'] })]);
    for (const index of [0, 1]) {
      h.replay(index).click();
      await h.finish(outcome);
      h.log.renderAll();
      const offer = gone ? '用当前音色重新生成' : '重念';
      assert.deepEqual([h.replay(index).disabled, h.remake(index).textContent], [gone, offer], outcome);
      assert.match(h.note(index), note);
      h.replay(index).click();
      await h.finish('ended');
      if (!gone) assert.equal(h.note(index), '');
    }
  }
});

const made = (url, extra) => ({ persisted: true, saved: true, ...extra,
  audio: { status: 'ready', generated_at: NOW, chunks: [{ index: 0, line: 0, audio_url: url }] } });

test('a line without its voice can be made again, stopped on the way, and heard', async t => {
  for (const message of [said('a', [line(0, '好', 'はい', FAILED)]), old()]) {
    const h = open(t, [message, said('b', [line(0, '好', 'はい')])]);
    await h.make();
    h.log.renderAll();
    assert.deepEqual(h.remakes[0].of, [message.id, 0]);
    assert.deepEqual([h.remake(0).textContent, h.note(0)], ['取消生成', '正在生成这句语音…']);
    h.replay(1).click();
    assert.equal(h.remakes[0].signal.aborted, false, 'hearing another line does not stop it');
    await h.make();
    assert.deepEqual([h.remakes[0].signal.aborted, h.note(0)], [true, '已取消本次生成，原音频已保留。']);
    for (const [error, note] of [['语音引擎未就绪', /^语音引擎未就绪$/], ['ECONNRESET', /未能生成，原音频已保留/]]) {
      await h.make(take => take.reject(new Error(error)));
      assert.match(h.note(0), note);
      assert.equal(h.replay(0).disabled, true);
    }
    for (const [result, note] of [[{}, /已生成，点语音播放/], [{ persisted: false }, /修复记录保存在本浏览器/],
      [{ saved: false }, /浏览器记录未更新/], [{ saved: false, persisted: false }, /导出聊天备份/],
      [{ remoteUpdated: true }, /已更新/], [{ remoteUpdated: true, saved: false }, /本地缓存未更新/]]) {
      await h.make(take => take.resolve(made('/new.wav', result)));
      assert.match(h.note(0), note);
      h.replay(0).click();
      assert.deepEqual(h.audio.played.at(-1), [message.id, 0, '/new.wav']);
      await h.finish('failed');
    }
  }
});

test('重念 replaces the voice of a line and plays it, but not over a new reply', async t => {
  const h = open(t, [said('a', [line(0, '早上好', 'おはよう')])]);
  await h.make(take => take.resolve(made('/take1.wav')));
  await h.make(take => take.reject(new Error('语音引擎未就绪')));
  assert.equal(h.replay(0).disabled, false, 'the last good take is still there');
  await h.make(take => {
    h.controller.busy = true;
    take.resolve(made('/take2.wav'));
  });
  assert.deepEqual(h.audio.played, [['a', 0, '/take1.wav']]);
  for (const busy of [true, false]) {
    h.controller.busy = busy;
    h.log.renderAll();
    assert.deepEqual([h.remake(0).disabled, h.remake(0).title === '请等待当前回复完成后再重新生成'], [busy, busy]);
  }
  for (let i = 0; i < 3; i += 1) await h.make();
  h.remakes.at(-2).reject(new Error('停'));
  await microtasks();
  assert.equal(h.remake(0).textContent, '取消生成', 'the one stopped before does not end the new one');
  h.log.closeButton.click();
  assert.equal(h.remakes.at(-1).signal.aborted, true, 'closing the log stops the work');
});

test('an open log follows a streaming reply without giving away lines the stage has not shown', async t => {
  let hidden = { messageIds: ['live'], after: 0 };
  let live = said('live', [line(0, '第0句', ''), line(1, '第1句', 'に')]);
  const question = asked('u', '提问'), saved = { ...live, id: 'm_2' };
  const h = open(t, [question], { getHiddenFrom: () => hidden, getLiveMessage: () => live });
  assert.deepEqual(h.texts(), ['提问', '第0句']);
  const unvoiced = { ...live.lines[1], audio: { status: 'pending', chunks: [] } };
  for (const after of [0, 1, 1]) {
    hidden = { messageIds: ['live'], after };
    h.emit('line', { messageId: 'live', line: unvoiced });
    assert.deepEqual(h.texts(), ['提问', '第0句', '第1句'].slice(0, 2 + after));
  }
  assert.equal(h.replay(2).title, '语音生成中');
  for (const messageId of ['other', 'live']) {
    h.emit('line_audio', { messageId, line: 1, ...ready(1) });
    assert.equal(h.replay(2).disabled, messageId === 'other');
  }
  assert.equal(h.remake(2).title, '请等待历史记录保存完成');
  h.replay(1).click();
  h.session.messages = [question, saved];
  hidden = live = null;
  h.emit('done', { originId: 's', message: saved });
  assert.deepEqual([h.texts().length, h.playing()], [3, ['m_2']], 'the voice goes on under the saved reply');
  await h.finish('failed');
  assert.equal(h.replay(1).disabled, true);
  h.session.messages.push(asked('u2', '再问'));
  for (const [originId, count] of [['another chat', 3], ['s', 4]]) {
    h.emit('turnstart', { originId });
    assert.equal(h.texts().length, count);
  }
});

test('记录 stops the story however it is opened, and closing it goes back to the same line, focus and draft', t => {
  const h = mountApp(t, { settings: { advTextIntervalMs: 0 }, voice: false });
  const button = h.q('.adv-qm-btn-log'), input = h.app.textbox.inputElement, log = () => h.app.backlog;
  const now = () => [log(), h.app.player.state, h.app.player.currentIndex, h.doc.activeElement];
  const press = (key, extra) => !h.doc.activeElement.dispatchEvent({ type: 'keydown', key, ...extra });
  const wheel = (target, deltaY, ctrlKey = false) => target.dispatchEvent({ type: 'wheel', deltaY, ctrlKey });
  h.start();
  h.line(0);
  h.app.action('skip');
  button.focus();
  button.click();
  assert.deepEqual([now(), h.app.player.skip], [[log(), 'suspended', 0, log().closeButton], false]);
  log().closeButton.click();
  assert.deepEqual(now(), [null, 'waiting_advance', 0, button]);
  h.stage.focus();
  assert.deepEqual([press('F5'), press('F5', { repeat: true }), press('F5')], [true, true, false], 'a new F5 reloads');
  press('Escape');
  wheel(h.stage, -100);
  const list = Object.assign(log().listElement, { scrollHeight: 200, clientHeight: 100, scrollTop: 100 });
  for (const zooming of [true, false]) {
    wheel(list, 50, zooming);
    assert.equal(Boolean(log()), zooming, 'scrolling on past the end closes it');
  }
  assert.deepEqual(now(), [null, 'waiting_advance', 0, h.stage]);
  h.app.action('input');
  input.value = '未提交的草稿';
  input.dispatchEvent({ type: 'input' });
  for (const [kind, state] of [['done', 'input'], ['cancelled', 'input'], ['error', 'error']]) {
    h.app.action('log');
    h.done(kind, { error: '断开' });
    assert.equal(h.app.player.state, 'suspended');
    h.app.action('close_overlay');
    assert.equal(h.app.player.state, state);
    if (kind === 'done') assert.deepEqual([h.doc.activeElement, h.app.textbox.draft], [input, '未提交的草稿']);
    h.start(kind);
    h.line(0);
  }
  h.app.action('input');
  h.done('error', { error: '断开' });
  assert.equal(h.doc.activeElement, h.stage, 'after an error the shortcuts work');
});

test('加载更早的记录 keeps the place and the focus', async t => {
  const h = open(t, [asked('m1', '新消息')], { loadOlderHistory: async session => {
    await microtasks();
    session.messages = [asked('m0', '更早的'), ...session.messages];
  } });
  const { moreButton: more, listElement: list } = h.log;
  h.session.hasMoreHistory = true;
  h.log.renderAll();
  Object.defineProperty(list, 'scrollHeight', { get: () => list.children.length * 100 });
  list.scrollTop = 70;
  more.focus();
  more.click();
  assert.deepEqual([more.disabled, more.textContent], [true, '正在加载更早的记录…']);
  await new Promise(setImmediate);
  assert.deepEqual([h.texts(), list.scrollTop, more.disabled], [['更早的', '新消息'], 170, false]);
  assert.equal(h.doc.activeElement, more, 'the next Enter loads the next page');
});

test('Esc still closes the log when the button that was pressed is gone', async t => {
  const h = open(t, [said('a', [line(0, '海边', '海辺')])]);
  h.doc.dispatchEvent({ type: 'keydown', key: 'Escape', target: h.doc.body });
  assert.equal(h.calls.closed, 1);
});

test('search and filters narrow the list down, and Esc clears them before it closes the log', async t => {
  const h = open(t, [asked('u', '今天的红茶很好喝', { voiceKey: 'rec' }),
    said('a', [line(0, '海边咖啡馆', '海辺のカフェ'), line(1, '抹茶', 'まっちゃ', FAILED)]), old({ audioUrls: ['/old.wav'] })],
  { getSettings: () => ({ advPlayerName: '旅人' }) });
  const count = () => h.one('#advLogFilterCount').hidden ? null : h.one('#advLogFilterCount').textContent;
  const escape = () => h.log.searchInput.dispatchEvent({ type: 'keydown', key: 'Escape' });
  const mine = ['今天的红茶很好喝'], hers = ['海边咖啡馆', '抹茶', '旧台词'];
  for (const [query, found] of [['红茶', mine], ['legacy VOICE', ['旧台词']], ['カフェ', ['海边咖啡馆']],
    ['旅人', mine], ['栞', hers], ['没有这句', []]]) {
    h.search(query);
    assert.deepEqual([h.texts(), count()], [found, `匹配 ${found.length} / 4`]);
  }
  assert.equal(h.empty(), '没有找到匹配的对话记录');
  escape();
  assert.deepEqual([h.calls.closed, h.texts().length, count(), h.empty()], [0, 4, null, undefined]);
  h.tab('assistant');
  assert.deepEqual(h.texts(), hers);
  h.tab('voiced');
  assert.deepEqual(h.texts(), ['海边咖啡馆', '旧台词']);
  h.emit('line_audio', { messageId: 'a', line: 1, ...ready(1) });
  assert.deepEqual(h.texts(), hers);
  h.log.resetFilter();
  assert.deepEqual([h.texts().length, h.pressed()], [4, ['all']]);
  escape();
  assert.equal(h.calls.closed, 1);
});

test('the keyboard scrolls the list and never leaves the open log', t => {
  const h = open(t, [asked('u', '红茶', { voiceKey: 'rec' }), said('a', [line(0, '咖啡', 'コーヒー')])]);
  const { closeButton: close, listElement: list, searchInput } = h.log;
  const press = (key, target = close, extra = {}) => !target.dispatchEvent({ type: 'keydown', key, ...extra });
  Object.assign(list, { scrollHeight: 1000, clientHeight: 200, scrollTop: 800 });
  const tops = ['ArrowUp', 'PageUp', 'ArrowDown', 'PageDown', 'Home', 'ArrowUp', 'End', 'ArrowDown']
    .map(key => press(key) && list.scrollTop);
  assert.ok(tops[0] < 800 && tops[1] < tops[0] - 100 && tops[2] > tops[1] && tops[3] > tops[2] + 100, String(tops));
  assert.deepEqual(tops.slice(4), [0, 0, 800, 800]);
  assert.equal(press('Home', searchInput), false, 'left to the text being typed');
  const recording = h.part(0, '.adv-log-user-recording-btn'), first = h.one('.adv-log-title');
  h.search('红茶');
  for (const [from, shiftKey, to] of [[first, true, recording], [recording, false, first], [list, true, first]]) {
    from.focus();
    assert.deepEqual([press('Tab', from, { shiftKey }), h.doc.activeElement === to], [true, true]);
  }
});

test('跨会话 asks the server once typing stops, shows hits as plain text and opens their chat', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const requests = [];
  const h = openLog(t, { id: 's', messages: [asked('u', '本地消息')] }, { getSettings: () => ({ advPlayerName: '旅人' }),
    searchChatMessages: params => new Promise((resolve, reject) => requests.push({ ...params, resolve, reject })) });
  const type = query => {
    h.search(query);
    t.mock.timers.tick(250);
  };
  const answer = async (outcome, value) => {
    requests.at(-1)[outcome](value);
    await microtasks();
  };
  const hit = (id, snippet, extra) => ({ message_id: id, session_id: 's_other', role: 'assistant', snippet, ...extra });
  const more = () => h.one('.adv-log-more-btn'), created_at = new Date(2026, 4, 1, 12, 30).toISOString();
  h.tab('global');
  h.search('T');
  t.mock.timers.tick(249);
  type('Tea');
  assert.equal(h.empty(), '正在搜索全部会话…');
  h.tab('assistant');
  assert.equal(requests[0].signal.aborted, true);
  t.mock.timers.tick(250);
  assert.deepEqual(requests.map(({ q, role }) => [q, role]), [['Tea', null], ['Tea', 'assistant']]);
  requests[0].resolve({ results: [hit('m_0', '旧的答案')] });
  const found = [hit('m_1', `${evil} tea 和 TEA`, { session_title: evil, role: 'user', created_at }), hit('m_2', '没有')];
  await answer('resolve', { total: 7, results: found, has_more: true, next_cursor: 'after-m_2' });
  const [first] = h.all('.adv-log-hit'), text = selector => first.querySelector(selector).textContent;
  assert.deepEqual([text('.adv-log-speaker'), text('.adv-log-hit-title')], ['旅人', evil]);
  assert.match(text('.adv-log-hit-meta'), /12:30/);
  assert.deepEqual(first.querySelectorAll('mark').map(mark => mark.textContent), ['tea', 'TEA']);
  assert.deepEqual([h.texts()[1], h.one('#advLogFilterCount').textContent], ['没有', '共 7 条匹配']);
  more().click();
  await answer('reject', new Error('offline'));
  assert.match(more().textContent, /重试/);
  more().click();
  assert.equal(requests.at(-1).cursor, 'after-m_2');
  await answer('resolve', { results: [hit('m_3', '第二页')], has_more: false });
  assert.deepEqual([h.texts().length, more()], [3, undefined]);
  first.click();
  assert.deepEqual([h.calls.closed, h.calls.jumps], [1, [['s_other', 'm_1']]]);
  for (const [outcome, value, said] of [['resolve', { total: 0, results: [] }, '没有找到匹配的对话记录'],
    ['reject', new Error('服务暂时不可用'), '搜索失败：服务暂时不可用']]) {
    type(outcome);
    await answer(outcome, value);
    assert.equal(h.empty(), said);
  }
  h.log.resetFilter();
  assert.deepEqual(h.texts(), ['本地消息']);
});

test('a hit opens on the very line that was found, or on the newest one', () => {
  const lines = [{ zh: '藏着关键词的台词', ja: '一' }, { zh: '第二句' }];
  const history = [{ id: 'm_1', role: 'assistant', content: GREETING, noVoice: true }, asked('m_10', '你还记得吗'),
    said('local', lines, { serverMessageId: 42 }), { id: 'm_30', role: 'assistant', content: '   ' }];
  for (const [message_id, snippet, role, zh] of [
    [42, '…藏着关键词…', 'assistant', '藏着关键词的台词'],
    ['42', '', 'assistant', '第二句'],
    [42, '…一', 'assistant', '藏着关键词的台词'],
    ['10', undefined, 'user', '你还记得吗'],
    ['m_999', '更早的话', 'user', '更早的话'],
  ]) {
    const { line, role: speaker } = resolveHistoryHitLine(history, { message_id, role, snippet });
    assert.deepEqual([speaker, line.zh], [role, zh]);
  }
  assert.equal(resolveHistoryHitLine(history, null).line.zh, '第二句');
  assert.equal(lastCharacterLine(history.slice(0, 2)), null, 'the how-to line was never said');
});

const chat = () => [
  asked('u1', '早'), said('a1', [line(0, '早安', 'x', NONE, { act: { scene: 'town/school' } })]),
  asked('u2', '去海边吧', { picture: 'abc.jpg' }),
  said('a2', [line(0, '好呀', 'x', ready(0, '/api/audio/a.wav')),
    line(1, '出发', 'x', NONE, { act: { scene: 'town/sea', place: '月球', pose: 'b' } })]),
];

test('the script holds both sides of the chat, opens at the place of that time and skips what never happened', () => {
  const messages = chat();
  messages.splice(3, 0, asked('ux', '没发出去', { failed: { error: 'x' } }));
  messages.push(old({ audioUrls: ['/api/audio/o.wav'] }));
  const { history, lines } = buildRecallScript(messages, 2);
  assert.deepEqual(history.map(m => m.id), ['u1', 'a1']);
  assert.deepEqual(lines.map(l => [l.index, l.role ?? 'her', l.zh]),
    [[0, 'user', '去海边吧'], [1, 'her', '好呀'], [2, 'her', '出发'], [3, 'her', '旧台词']]);
  assert.deepEqual([lines[0].act.scene, lines[2].act], ['town/school', { scene: 'town/sea', pose: 'b' }]);
  assert.equal(lines[3].audio.chunks[0].audio_url, '/api/audio/o.wav');
});

test('it acts the stretch out line by line with the stored voice, and leaves the chat alone', async t => {
  const doc = fakeDocument(), root = doc.body.appendChild(doc.createElement('div')), { document, fetch } = globalThis;
  const played = [], saved = [], exits = [], restarted = [], requests = [], seen = [];
  globalThis.document = doc;
  globalThis.fetch = async url => {
    if (!String(url).includes('/portrait')) requests.push(String(url));
    return new Response('{}', { status: 404 });
  };
  const settings = { advPrimaryLanguage: 'zh', advSubtitleLanguage: 'none', advTextCps: 0 };
  const session = { id: 's1', title: '海', messages: chat(), settings }, before = structuredClone(session);
  const handle = startRecall({ messages: session.messages, from: 2, root, documentObj: doc, auto: false,
    ImageClass: imageClass(doc), clock: fakeClock(), raf: () => 1, cancelRaf() {}, viewport: doc.createElement('div'),
    audio: { ensureContext() {}, lineProgress: () => null, getRms: () => 0, stopLine() {},
      playLine: async (_index, chunks) => played.push(chunks[0].audio_url) && 'ended' },
    onExit: () => exits.push('exit'), onRestart: next => restarted.push(next),
    stage: { getSession: () => session, getCharacter: () => ({ id: 7, name: '栞' }), voiceEnabled: () => true,
      loadPortrait: async () => null, saveSettings: patch => saved.push(patch),
      fetchBackgrounds: async () => ({ works: [], backgrounds: [] }) } });
  t.after(() => {
    [handle, ...restarted].forEach(show => show.stop());
    Object.assign(globalThis, { document, fetch });
  });
  const adv = await handle.ready, text = selector => root.querySelector(selector)?.textContent;
  for (let i = 0; i < 40 && !root.querySelector('.adv-demo-end-actions')?.children.length; i += 1) {
    adv.action('advance');
    const now = `${text('.adv-name-text')}：${text('.adv-primary-text')}`;
    if (adv.player.state !== 'input' && !now.endsWith('「') && !seen.includes(now)) seen.push(now);
    await microtasks();
  }
  assert.deepEqual(seen, ['我：去海边吧', '栞：「好呀」', '栞：「出发」']);
  assert.deepEqual([played, session, saved, requests], [['/api/audio/a.wav'], before, [], []], 'nothing is asked anew');
  root.querySelectorAll('button').find(button => button.textContent === '再看一遍').click();
  await restarted[0].ready;
  restarted[0].adv.action('log');
  assert.deepEqual(exits, ['exit'], '记录 goes back to the record of the chat');
});

test('记录 offers 「重温」 where an exchange begins, and hands over only what was already read', t => {
  const messages = [said('a0', [line(0, '你来啦'), line(1, '坐')]), ...chat(), asked('u3', '没人回')], requests = [];
  const { all } = openLog(t, { id: 's1', messages }, { getHiddenFrom: () => ({ messageIds: ['a2'], after: 0 }),
    onRecall: request => requests.push(request) });
  const buttons = all('button').filter(button => button.textContent === '重温');
  assert.equal(buttons.length, 3, 'the greeting, 早 and 去海边吧; not a question without a reply');
  buttons[2].click();
  assert.equal(requests[0].messages[requests[0].from].id, 'u2');
  assert.deepEqual(requests[0].messages.find(m => m.id === 'a2').lines.map(l => l.zh), ['好呀']);
});

const exchange = () => [asked('m_1', '一'), old({ id: 'm_2' }),
  asked('m_3', '二'), said('m_4', [line(0, '乙'), line(1, '丙')]), said('live', [line(0, '还没存')])];

test('only the last exchange can be changed, once it is saved or got no reply', () => {
  const { conversation, session } = conversationHarness(), [q1, a1, q2, a2, unsaved] = exchange();
  const failed = asked('local', '三', { failed: { error: '中断' } });
  for (const [messages, expected] of [[[q1, a1, q2, a2], '00 00 01 10'], [[q1, a1, q2, unsaved], '00 00 00 00'],
    [[q1, a1, failed], '00 00 01']]) {
    session.messages = messages;
    const can = messages.map(msg => [conversation.canRedo(msg), conversation.canEdit(msg)].map(Number).join(''));
    assert.equal(can.join(' '), expected);
  }
});

test('the log offers each change once, where it belongs, and shows the reply that came back', async t => {
  const messages = exchange(), forks = [], last = msg => msg === messages[3];
  let running = true;
  const h = openLog(t, { id: 's', messages }, {
    onForkFromMessage: async ({ sessionId, messageId }) => forks.push([sessionId, messageId]),
    controller: { canRedo: last, redo: () => !running, canSwap: last, swap: async msg => (running ? null : msg) } });
  const closed = [];
  for (const [label, offered] of [['换个回答', 1], ['换回上一个', 1], ['换个回答', 1], ['换回上一个', 1], ['分支', 2]]) {
    const buttons = h.all('button').filter(button => button.textContent === label);
    assert.equal(buttons.length, offered);
    buttons[0].click();
    await microtasks();
    running = closed.push(h.calls.closed) < 2;
  }
  assert.deepEqual(closed, [0, 0, 1, 2, 3], 'the log stays open while a reply is running');
  assert.deepEqual([h.calls.jumps, forks], [[['s', undefined]], [['s', 2]]]);
  const fork = h.all('button').filter(button => button.textContent === '分支')[1], more = fork.closest('.adv-log-entry').querySelector('.adv-log-line-more');
  const seen = () => [fork.parentNode.hidden, more.textContent];
  assert.deepEqual(seen(), [true, '更多'], 'what is seldom needed waits behind one button');
  more.click();
  assert.deepEqual(seen(), [false, '收起']);
});

test('taking a message back needs a second click and leaves the log', async t => {
  const messages = exchange(), taken = [], told = [];
  const h = openLog(t, { id: 's', messages }, { onTakenBack: msg => told.push(msg.id),
    controller: { canTakeBack: msg => msg === messages[2], takeBack: async msg => Boolean(taken.push(msg.id)) } });
  const button = h.button('收回');
  button.click(); await microtasks();
  assert.deepEqual([taken, button.textContent], [[], '确定收回？']);
  button.onblur();
  assert.equal(button.textContent, '收回', 'doing something else first calls it off');
  button.click(); button.click(); await microtasks();
  assert.deepEqual([taken, told, h.calls.closed], [['m_3'], ['m_3'], 1]);
});

test('a line can be reworded in place, and is read again when a voice is chosen', async t => {
  const messages = exchange(), edits = [], told = [], read = [];
  messages[3].lines = [{ index: 0, zh: '早安。', ja: 'おはよう。', emotion: 'gentle', act: {}, audio: { status: 'ready', chunks: [] } }];
  let answer = null;
  const h = openLog(t, { id: 's', messages }, { onLineEdited: (id, line) => told.push([id, line.zh]),
    getRecoveryVoice: () => ({ id: 1, name: '栞' }),
    regenerateLineAudio: async request => { read.push(request.lineIndex); return { audio: { status: 'ready', chunks: [] } }; },
    controller: { canEditLine: msg => msg === messages[3], editLine: async (msg, index, text) => {
      edits.push([msg.id, index, text]);
      if (answer) msg.lines = [answer];
      return answer;
    } } });
  assert.equal(h.all('button').filter(button => button.textContent === '改台词').length, 1);
  const save = async text => { h.one('textarea').value = text; h.button('改好了').click(); await microtasks(); };
  h.button('改台词').click();
  assert.equal(h.one('textarea').value, '早安。');
  await save(' ');
  await save('晚安。');
  assert.equal(h.one('textarea').value, '晚安。', 'what was typed stays when it could not be saved');
  answer = { ...messages[3].lines[0], zh: '晚安。', ja: 'おやすみ。', audio: { status: 'skipped', chunks: [] } };
  await save('晚安。');
  assert.deepEqual([edits, told, read], [[['m_4', 0, '晚安。'], ['m_4', 0, '晚安。']], [['m_4', '晚安。']], [0]]);
  assert.ok(h.all('.adv-log-primary').some(el => el.textContent === '晚安。'));
  h.button('改台词').click();
  await save('晚安。');
  assert.equal(edits.length, 2, 'the same words ask for nothing');
});

test('the player can say how the new answer should be', t => {
  const messages = exchange(), asked = [];
  let running = true;
  const h = openLog(t, { id: 's', messages }, { controller: {
    canRedo: msg => msg === messages[3], redo: (msg, wish) => { asked.push([msg.id, wish]); return !running; } } });
  h.button('提个要求').click();
  const key = name => h.one('textarea').onkeydown({ key: name, preventDefault() {}, stopPropagation() {} });
  key('Enter');
  assert.deepEqual(asked, [], 'nothing was asked for yet');
  h.one('textarea').value = ' 先逗我 ';
  key('Enter');
  assert.deepEqual([asked, h.calls.closed, h.one('textarea').value], [[['m_4', '先逗我']], 0, ' 先逗我 '], 'kept while a reply is running');
  key('Escape');
  assert.equal(h.all('textarea').length, 0);
  running = false;
  h.button('提个要求').click(); h.button('说短一点').click();
  assert.deepEqual([asked.at(-1), h.calls.closed], [['m_4', '说短一点'], 1]);
});

test('the log opens the last question for editing in place', t => {
  const messages = exchange(), sent = [];
  const h = openLog(t, { id: 's', messages }, {
    controller: { canEdit: msg => msg === messages[2], edit: (msg, text) => sent.push([msg.id, text]) } });
  assert.equal(h.all('.adv-log-edit-btn').length, 1);
  const key = (key, more) => h.one('textarea').onkeydown({ key, preventDefault() {}, stopPropagation() {}, ...more });
  for (let i = 0; i < 2; i += 1) {
    h.button('改这句').click();
    assert.equal(h.one('textarea').value, '二');
    if (i === 0) key('Escape');
  }
  assert.deepEqual([h.all('textarea').length, h.calls.closed], [1, 0], 'Esc closes the editor, not the log');
  h.one('textarea').value = '三';
  for (const other of [{ isComposing: true }, { shiftKey: true }]) key('Enter', other);
  assert.deepEqual(sent, []);
  key('Enter');
  assert.deepEqual([sent, h.calls.closed], [[['m_3', '三']], 1]);
});
