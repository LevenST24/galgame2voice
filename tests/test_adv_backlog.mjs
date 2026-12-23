import assert from 'node:assert/strict';
import test from 'node:test';
import { GREETING } from '../frontend/src/store.js';
import { microtasks } from './helpers/adv_dom.mjs';
import { mountApp, openLog, ready } from './helpers/adv_log_app.mjs';
import { setup as mountMain } from './helpers/adv_main.mjs';
import { tick } from './helpers/chat_stream.mjs';

const DAY = 24 * 60 * 60 * 1000, NOW = Date.UTC(2026, 11, 20);
const VOICE = { id: 7, name: '角色A' };
const line = (index, zh, ja, audio = ready(index), extra) => ({ index, zh, ja, act: {}, audio, ...extra });
const said = (id, lines, extra = {}) => ({ id, role: 'assistant', ts: NOW, lines, ...extra });
const asked = (id, content, extra = {}) => ({ id, role: 'user', content, ts: NOW, ...extra });

const old = extra => ({ id: 'a', role: 'assistant', content: '好', japanese: 'はい', ts: NOW, ...extra });

// 「记录」 with a remake of a voice that the test answers.
function open(t, messages, deps) {
  const remakes = [], clock = { now: NOW };
  const h = openLog(t, { id: 's', messages }, { wallNow: () => clock.now, getRecoveryVoice: () => VOICE,
    regenerateLineAudio: ({ signal, messageId, lineIndex }) => new Promise((resolve, reject) => {
      remakes.push({ signal, of: [messageId, lineIndex], resolve, reject });
    }), ...deps });
  const entry = index => h.all('.adv-log-entry')[index];
  const part = (index, selector) => entry(index).querySelector(selector);
  const replay = index => part(index, '.adv-log-replay-btn'), remake = index => part(index, '.adv-log-regenerate-btn');
  return { ...h, remakes, clock, entry, part, replay, remake,
    emit: h.controller.emit, finish: result => h.audio.finish(result),
    note: index => part(index, '.adv-log-audio-status').hidden ? '' : part(index, '.adv-log-audio-status').textContent,
    playing: () => h.all('.is-playing').map(button => button.closest('.adv-log-entry').dataset.msgId),
    async make(answer) {
      remake(0).click();
      answer?.(remakes.at(-1));
      await microtasks();
    } };
}

test('the log lists all that was said, by whom, in the chosen languages, with markup shown as text', t => {
  const settings = {}, evil = '<img src=x onerror=alert(1)>', none = { status: 'skipped', chunks: [] };
  const greeting = { id: 'g', role: 'assistant', content: GREETING, noVoice: true };
  const h = open(t, [greeting, asked('u1', '早', { picture: 'abc.jpg' }),
    said('a1', [line(0, '早安', 'おはよう'), line(1, evil, `${evil}ja`, none), line(2, '嗯', 'うん', none, { noVoice: true })]),
    { id: 'old', role: 'assistant', content: '旧的回复', japanese: '古い返事' },
    asked('u2', evil, { failed: { error: '连接超时' } }),
  ], { getSettings: () => settings });
  const seen = () => h.all('.adv-log-entry').map(entry => ['.adv-log-speaker', '.adv-log-primary', '.adv-log-subtitle']
    .map(selector => entry.querySelector(selector)?.textContent));
  assert.deepEqual(seen(), [['我', '早', undefined], ['栞', '早安', 'おはよう'], ['栞', evil, `${evil}ja`],
    ['栞', '嗯', 'うん'], ['栞', '旧的回复', '古い返事'], ['我', evil, undefined]]);
  assert.ok(h.all('div').every(element => !element.innerHTML));
  assert.equal(h.part(0, 'img').src, '/audio/pictures/abc.jpg');
  assert.equal(h.part(5, '.adv-log-failure').textContent, '未收到回复：连接超时');
  assert.deepEqual([h.replay(3), h.remake(3)], [null, null], 'a line that never had a voice offers none');
  Object.assign(settings, { advPlayerName: '旅人', advPrimaryLanguage: 'ja', advSubtitleLanguage: 'none' });
  h.log.renderAll();
  assert.deepEqual(seen().slice(0, 2), [['旅人', '早', undefined], ['栞', 'おはよう', undefined]]);
  const fresh = open(t, [greeting]);
  assert.deepEqual(fresh.texts(), [GREETING], 'a new chat shows the how-to line');
  assert.equal(fresh.replay(0), null);
});

test('a failed message can be sent again or leads to the settings that help', t => {
  for (const [failed, buttons, calls] of [
    [{ error: '提供商调用异常', code: 'PROVIDER_ERROR' }, ['重新发送', '去设置'], [1, 0]],
    [{ error: '太频繁', code: 'OPENAI_RATE_LIMIT' }, ['重新发送', '去设置'], [0, 1]],
    [{ error: '已停止', code: 'cancelled' }, ['重新发送'], [0, 0]],
  ]) {
    const h = mountApp(t, { messages: [asked('u', '在吗', { failed })] });
    const actions = () => h.app.backlog.element.querySelectorAll('.adv-error-btn');
    h.app.action('log');
    assert.deepEqual(actions().map(button => button.textContent), buttons);
    if (buttons[1]) actions()[1].click();
    assert.deepEqual([h.calls.models, h.calls.settings], calls);
    h.app.action('close_overlay');
    h.app.action('log');
    actions()[0].click();
    assert.deepEqual([h.controller.retried[0].id, h.app.backlog], ['u', null]);
  }
});

test('every line tells whether its voice can be heard and offers what helps', t => {
  const failed = chunks => ({ status: 'failed', chunks }), chunk = { audio_url: '/x.wav' };
  for (const [what, message, title, offer, note = ''] of [
    ['ready', said('a', [line(0, '好', 'はい')]), '播放语音', '重念'],
    ['none', said('a', [line(0, '好', 'はい', { status: 'skipped', chunks: [] })]), '无语音', '用当前音色重新生成'],
    ['being made', said('a', [line(0, '好', 'はい', { status: 'pending', chunks: [] })]), '语音生成中', null],
    ['in part', said('a', [line(0, '好', 'はい', failed([chunk]))]), '播放语音', '用当前音色重新生成', '部分语音未生成，可重新生成'],
    ['expired', said('a', [line(0, '好', 'はい')], { ts: NOW - 8 * DAY }), '语音已过期（超过7天）', '用当前音色重新生成'],
    ['old: list', old({ audioChunks: [{ url: '/x.wav' }, '/y.wav'] }), '播放语音', '重念'],
    ['old: one', old({ audio_url: '/x.wav' }), '播放语音', '重念'],
    ['old: nested', old({ audio: { chunks: [chunk] } }), '播放语音', '重念'],
    ['old: none', old({}), '无语音', '用当前音色重新生成'],
  ]) {
    const h = open(t, [message]);
    const button = h.replay(0), offered = () => h.remake(0).hidden ? null : h.remake(0).textContent;
    const playable = title === '播放语音';
    assert.deepEqual([button.title, button.disabled, offered(), h.note(0)], [title, !playable, offer, note], what);
    if (!playable) continue;
    button.click();
    assert.deepEqual(h.audio.played.map(([id, index]) => [id, index]), [['a', 0]], what);
  }
  let voiceOn = false, voice = null, chosen = 0;
  const wordless = line(1, '无', ' ', failed([])), long = line(2, '长', 'あ'.repeat(2001), failed([]));
  const h = open(t, [said('a', [line(0, '好', 'はい'), wordless, long])],
    { voiceEnabled: () => voiceOn, getRecoveryVoice: () => voice, onChooseVoice: () => { chosen += 1; } });
  assert.deepEqual([h.replay(0).title, h.remake(0).hidden], ['语音已关闭', true]);
  voiceOn = true;
  h.session.messages[0].ts = NOW - 8 * DAY;
  h.log.renderAll();
  assert.equal(h.remake(0).textContent, '选择音色');
  h.remake(0).click();
  assert.deepEqual([chosen, h.remakes.length], [1, 0]);
  voice = VOICE;
  h.log.renderAll();
  assert.deepEqual([1, 2].map(i => [h.remake(i).disabled, h.remake(i).title]),
    [[true, '这句缺少可配音的日文台词'], [true, '这句台词过长，暂时无法单句重新生成']]);
});

test('语音 plays exactly that line, one at a time, and shows which until it ends', async t => {
  let others = 0;
  const h = open(t, [asked('u', '听', { voiceKey: 'rec' }), said('a', [line(0, '一', 'いち'), line(1, '二', 'に')]),
    old({ id: 'old', audioUrls: ['/old.wav'] })],
  { stopOtherVoice: () => { others += 1; }, playUserVoice: (msg, control) => { h.recording = [msg.id, control]; } });
  const first = ['a', 0, '/audio/0.wav'], second = ['a', 1, '/audio/1.wav'];
  for (const [index, played] of [[1, first], [1, first], [2, second], [3, ['old', 0, '/old.wav']]]) {
    h.replay(index).click();
    await microtasks();
    assert.deepEqual([h.audio.played.at(-1), h.playing()], [played, [played[0]]]);
    assert.ok(h.replay(index).classList.contains('is-playing'));
    h.log.renderAll();
    assert.ok(h.replay(index).classList.contains('is-playing'), 'also after the list was drawn again');
  }
  await h.finish('ended');
  assert.deepEqual([h.playing(), others], [[], 4]);
  h.part(0, '.adv-log-user-recording-btn').click();
  h.log.renderAll();
  h.recording[1].setPlaying(true);
  assert.deepEqual([h.recording[0], h.playing()], ['u', ['u']]);
  h.recording[1].setPlaying(false);
  assert.deepEqual(h.playing(), []);
  h.replay(1).click();
  h.log.closeButton.click();
  await microtasks();
  assert.deepEqual(h.playing(), [], 'closing the log ends the voice');
});

test('a voice that would not load can be tried again; one that is gone can be made anew', async t => {
  for (const [outcome, disabled, note] of [['failed', true, /^语音已过期或不可用$/], ['blocked', false, /^$/],
    ['network', false, /加载失败，请稍后/], ['timeout', false, /加载超时，请稍后/]]) {
    const h = open(t, [said('a', [line(0, '一', 'いち')]), old({ id: 'old', audioUrls: ['/old.wav'] })]);
    for (const index of [0, 1]) {
      h.replay(index).click();
      h.log.renderAll();
      await h.finish(outcome);
      h.log.renderAll();
      assert.equal(h.replay(index).disabled, disabled, outcome);
      assert.match(h.note(index), note);
      assert.equal(h.remake(index).textContent, disabled ? '用当前音色重新生成' : '重念');
      if (disabled) continue;
      h.replay(index).click();
      await h.finish('ended');
      assert.equal(h.note(index), '');
    }
  }
});

const made = (url, extra) => ({ persisted: true, saved: true, ...extra,
  audio: { status: 'ready', generated_at: NOW, chunks: [{ index: 0, line: 0, audio_url: url }] } });
const reports = [
  [{}, /已生成，点语音播放/], [{ persisted: false }, /修复记录保存在本浏览器/], [{ saved: false }, /浏览器记录未更新/],
  [{ saved: false, persisted: false }, /导出聊天备份/], [{ remoteUpdated: true }, /已更新/],
  [{ remoteUpdated: true, saved: false }, /本地缓存未更新/],
];

test('a line without its voice can be made again, stopped on the way, and heard', async t => {
  for (const message of [said('a', [line(0, '好', 'はい', { status: 'failed', chunks: [] })]), old({})]) {
    const h = open(t, [message, said('b', [line(0, '好', 'はい')])]);
    await h.make();
    h.log.renderAll();
    assert.deepEqual([h.remakes[0].of, h.remake(0).textContent, h.note(0)], [['a', 0], '取消生成', '正在生成这句语音…']);
    h.replay(1).click();
    await h.make();
    assert.equal(h.remakes[0].signal.aborted, false, 'neither hearing another line nor a double click stops it');
    h.clock.now += 500;
    await h.make();
    assert.deepEqual([h.remakes[0].signal.aborted, h.note(0)], [true, '已取消本次生成，原音频已保留。']);
    for (const [error, note] of [['语音引擎未就绪', /^语音引擎未就绪$/], ['ECONNRESET', /未能生成，原音频已保留/]]) {
      await h.make(take => take.reject(new Error(error)));
      assert.match(h.note(0), note);
      assert.equal(h.replay(0).disabled, true);
    }
    for (const [result, note] of reports) {
      await h.make(take => take.resolve(made('/new.wav', result)));
      assert.match(h.note(0), note);
      h.replay(0).click();
      assert.deepEqual(h.audio.played.at(-1), ['a', 0, '/new.wav']);
      await h.finish('failed');
    }
  }
});

test('重念 replaces the voice of a line and plays it, but not over a new reply', async t => {
  const h = open(t, [said('a', [line(0, '早上好', 'おはよう')])]);
  await h.make(take => take.resolve(made('/take1.wav')));
  assert.deepEqual(h.audio.played, [['a', 0, '/take1.wav']]);
  await h.make(take => take.reject(new Error('语音引擎未就绪')));
  assert.equal(h.replay(0).disabled, false, 'the last good take is still there');
  await h.make(take => {
    h.controller.busy = true;
    take.resolve(made('/take2.wav'));
  });
  assert.equal(h.audio.played.length, 1);
  h.log.renderAll();
  assert.deepEqual([h.remake(0).disabled, h.remake(0).title], [true, '请等待当前回复完成后再重新生成']);
  h.controller.busy = false;
  h.log.renderAll();
  await h.make();
  h.log.closeButton.click();
  assert.equal(h.remakes.at(-1).signal.aborted, true, 'closing the log stops the work');
});

test('an open log follows a streaming reply without giving away lines the stage has not shown', async t => {
  let hidden = { messageIds: ['live'], after: 0 };
  let live = said('live', [line(0, '第0句', ''), line(1, '第1句', 'に')]);
  const question = asked('u', '提问'), saved = { ...live, id: 'm_2' };
  const h = open(t, [question], { getHiddenFrom: () => hidden, getLiveMessage: () => live });
  assert.deepEqual(h.texts(), ['提问', '第0句']);
  h.emit('line', { messageId: 'live', line: live.lines[1] });
  assert.deepEqual(h.texts(), ['提问', '第0句']);
  hidden = { messageIds: ['live'], after: 1 };
  const unvoiced = { ...live.lines[1], audio: { status: 'pending', chunks: [] } };
  for (let i = 0; i < 2; i += 1) h.emit('line', { messageId: 'live', line: unvoiced });
  assert.deepEqual([h.texts(), h.replay(2).title], [['提问', '第0句', '第1句'], '语音生成中']);
  h.emit('line_audio', { messageId: 'other', line: 1, ...ready(1) });
  assert.equal(h.replay(2).disabled, true);
  h.emit('line_audio', { messageId: 'live', line: 1, ...ready(1) });
  assert.equal(h.replay(2).disabled, false);
  assert.equal(h.remake(2).title, '请等待历史记录保存完成');
  h.replay(1).click();
  h.session.messages = [question, saved];
  hidden = null;
  live = null;
  h.emit('done', { originId: 's', message: saved });
  assert.equal(h.texts().length, 3);
  assert.deepEqual(h.playing(), ['m_2'], 'the voice goes on under the saved reply');
  await h.finish('failed');
  assert.equal(h.replay(1).disabled, true);
  h.session.messages.push(asked('u2', '再问'));
  h.emit('turnstart', { originId: 'another chat' });
  assert.equal(h.texts().length, 3);
  h.emit('turnstart', { originId: 's' });
  assert.equal(h.texts().at(-1), '再问');
});

test('opening the log stops the story; closing it goes back to the same line, focus and draft', t => {
  const h = mountApp(t, { settings: { advTextIntervalMs: 0 }, voice: false });
  const now = () => [h.app.player.state, h.doc.activeElement], button = h.q('.adv-qm-btn-log');
  h.start();
  h.line(0);
  h.app.action('skip');
  button.focus();
  button.click();
  assert.deepEqual([now(), h.app.player.skip], [['suspended', h.app.backlog.closeButton], false]);
  assert.equal(h.app.backlog.element.getAttribute('role'), 'dialog');
  h.line(1);
  const listed = h.app.backlog.element.querySelectorAll('.is-assistant');
  assert.equal(listed.length, 1, 'a line not read yet is not given away');
  h.app.action('close_overlay');
  assert.deepEqual([now(), h.app.player.currentIndex], [['waiting_advance', button], 0]);
  h.app.action('input');
  const input = h.app.textbox.inputElement;
  input.value = '未提交的草稿';
  input.dispatchEvent({ type: 'input' });
  for (const [kind, state] of [['done', 'input'], ['cancelled', 'input'], ['error', 'error']]) {
    h.app.action('log');
    h.done(kind, { error: '断开' });
    assert.deepEqual(now(), ['suspended', h.app.backlog.closeButton]);
    h.app.action('close_overlay');
    assert.equal(h.app.player.state, state);
    if (kind === 'done') assert.deepEqual([h.doc.activeElement, h.app.textbox.draft], [input, '未提交的草稿']);
    h.start(kind);
    h.line(0);
  }
});

test('加载更早的记录 keeps the place and the focus, and closing meanwhile is fine', async t => {
  let release;
  const h = open(t, [asked('m1', '新消息')], { loadOlderHistory: async session => {
    await new Promise(resolve => { release = resolve; });
    session.messages = [asked('m0', '更早的'), ...session.messages];
  } });
  const { moreButton: more, listElement: list } = h.log;
  const loaded = async () => {
    release();
    await microtasks();
    return h.texts();
  };
  h.session.hasMoreHistory = true;
  h.log.renderAll();
  Object.defineProperty(list, 'scrollHeight', { get: () => list.children.length * 100 });
  list.scrollTop = 70;
  more.focus();
  more.click();
  assert.deepEqual([more.disabled, more.textContent], [true, '正在加载更早的记录…']);
  assert.deepEqual([await loaded(), list.scrollTop, more.disabled], [['更早的', '新消息'], 170, false]);
  assert.equal(h.doc.activeElement, more, 'the next Enter loads the next page');
  more.click();
  h.log.destroy();
  assert.equal((await loaded()).length, 2);
});

test('when older history cannot be loaded the button stays, and the next click gets it', async t => {
  const toasts = [], messages = [{ id: 10, role: 'user', content_chinese: '更早消息' }];
  const page = { messages, has_more: false, oldest_id: 10 };
  let online = false;
  const h = mountMain(t, { callbacks: { showToast: text => toasts.push(text) },
    fetchPage: async () => online ? page : Promise.reject(new Error('offline')) });
  Object.assign(h.getActive(), { messages: [asked('m_20', '已有消息')], oldestMessageId: 20, hasMoreHistory: true });
  h.app.adv.action('log');
  const { moreButton: more, element } = h.app.adv.backlog;
  for (online of [false, true]) {
    more.click();
    await tick();
    assert.equal(more.hidden, online);
  }
  assert.match(toasts[0], /点「加载更早的记录」重试/);
  assert.deepEqual(element.querySelectorAll('.adv-log-primary').map(e => e.textContent), ['更早消息', '已有消息']);
});

test('search and filters narrow the list down, and Esc clears them before it closes the log', async t => {
  const h = open(t, [asked('u', '今天的红茶很好喝', { voiceKey: 'rec' }),
    said('a', [line(0, '海边咖啡馆', '海辺のカフェ'), line(1, '抹茶', 'まっちゃ', { status: 'failed', chunks: [] })]),
    { id: 'old', role: 'assistant', content: '旧台词', japanese: 'Legacy Voice', ts: NOW, audioUrls: ['/old.wav'] }],
  { getSettings: () => ({ advPlayerName: '旅人' }) });
  const count = () => h.one('#advLogFilterCount').hidden ? null : h.one('#advLogFilterCount').textContent;
  for (const [query, found] of [['红茶', ['今天的红茶很好喝']], ['legacy VOICE', ['旧台词']], ['カフェ', ['海边咖啡馆']],
    ['旅人', ['今天的红茶很好喝']], ['栞', ['海边咖啡馆', '抹茶', '旧台词']]]) {
    h.search(query);
    assert.deepEqual([h.texts(), count()], [found, `匹配 ${found.length} / 4`]);
  }
  h.search('没有这句');
  assert.equal(h.empty(), '没有找到匹配的对话记录');
  const escape = () => h.log.searchInput.dispatchEvent({ type: 'keydown', key: 'Escape' });
  escape();
  assert.deepEqual([h.calls.closed, h.texts().length, count(), h.empty()], [0, 4, null, undefined]);
  h.tab('assistant');
  assert.deepEqual(h.texts(), ['海边咖啡馆', '抹茶', '旧台词']);
  h.tab('voiced');
  assert.deepEqual(h.texts(), ['海边咖啡馆', '旧台词']);
  h.emit('line_audio', { messageId: 'a', line: 1, ...ready(1) });
  assert.deepEqual(h.texts(), ['海边咖啡馆', '抹茶', '旧台词']);
  h.log.resetFilter();
  assert.deepEqual([h.texts().length, h.one('[data-log-filter="all"]').getAttribute('aria-pressed')], [4, 'true']);
  escape();
  assert.equal(h.calls.closed, 1);
});

test('the keyboard scrolls the list and never leaves the open log', t => {
  const h = open(t, [asked('u', '红茶', { voiceKey: 'rec' }), said('a', [line(0, '咖啡', 'コーヒー')])]);
  const { closeButton: close, listElement: list } = h.log;
  const press = (key, target = close, extra = {}) => !target.dispatchEvent({ type: 'keydown', key, ...extra });
  Object.assign(list, { scrollHeight: 1000, clientHeight: 200, scrollTop: 800 });
  const tops = ['ArrowUp', 'PageUp', 'Home', 'ArrowUp', 'ArrowDown', 'PageDown', 'End', 'ArrowDown'].map(key => {
    assert.equal(press(key), true);
    return list.scrollTop;
  });
  assert.ok(tops[0] < 800 && tops[1] < tops[0] - 100 && tops[4] > 0 && tops[5] > tops[4] + 100, String(tops));
  assert.deepEqual([tops[2], tops[3], tops[6], tops[7]], [0, 0, 800, 800]);
  for (const [target, extra] of [[list], [h.log.searchInput], [close, { ctrlKey: true }]]) {
    assert.equal(press('Home', target, extra), false, 'left to the browser');
  }
  h.search('红茶');
  const recording = h.part(0, '.adv-log-user-recording-btn');
  for (const [from, shiftKey, to] of [[close, true, recording], [recording, false, close], [list, true, close]]) {
    from.focus();
    assert.equal(press('Tab', from, { shiftKey }), true);
    assert.equal(h.doc.activeElement, to);
  }
});
