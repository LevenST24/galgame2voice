// What the player sees and hears of a reply: line by line with its voice, AUTO, SKIP, stop, errors and drafts.
import assert from 'node:assert/strict';
import test from 'node:test';
import { setup as setupMain } from './helpers/adv_main.mjs';
import { Element, microtasks } from './helpers/adv_dom.mjs';
import { tick } from './helpers/chat_stream.mjs';
import { setupStage, wideGlyphs } from './helpers/stage.mjs';

const type = (h, text) => {
  const input = h.app.textbox.inputElement;
  input.value = text; input.dispatchEvent({ type: 'input' });
  return input;
};
const enter = h => h.app.textbox.inputElement.dispatchEvent({ type: 'keydown', key: 'Enter' });
const labels = h => h.all('.adv-error-btn').map(button => button.textContent);
const press = (h, label) => h.all('.adv-error-btn').find(button => button.textContent === label).click();

test('line → voice → typewriter → click completes the text → click goes on to the input box', t => {
  const h = setupStage(t, { settings: { advTextIntervalMs: 30 }, startNotification: true });
  const now = () => [h.app.player.state, h.q('.adv-name-text').textContent];
  h.start(); h.line(); h.voiced(); h.clock.tick(2000);
  assert.deepEqual(h.audio.played[0].urls, ['/audio/0.wav']);
  assert.deepEqual(now(), ['waiting_audio', '夏目'], 'text does not run ahead of a voice that has not started');
  h.audio.played[0].opts.onStart();
  const before = h.text();
  h.clock.tick(60);
  assert.equal(h.app.player.state, 'revealing');
  assert.notEqual(h.text(), before);
  h.app.action('advance');
  assert.deepEqual([h.text(), h.audio.stopped.length], ['「你好世界。」', 0], 'completing the text keeps the voice');
  h.done();
  assert.equal(h.app.player.state, 'waiting_advance', 'the end of the reply never skips unread text');
  h.app.action('advance');
  assert.deepEqual([...now(), h.q('.adv-qm-btn-auto').disabled], ['input', '我', true]);
});

test('narration has no name or quotes, a guest has their own, and what was said last stays beside the input box', t => {
  const h = setupStage(t), now = () => [h.text(), h.hidden('.adv-name-plate')];
  h.start(); h.line(0, { ja: '' }); h.line(1, { zh: '她笑了。', ja: '', act: { aside: true } }); h.line(2, { zh: '打扰了。', ja: '', act: { by: '宁宁' } }); h.voiced(2, 'skipped');
  h.voiced(0, 'skipped'); h.voiced(1, 'skipped'); h.clock.tick(3000);
  assert.deepEqual(now(), ['「你好世界。」', false]);
  h.app.action('advance'); h.clock.tick(3000);
  assert.deepEqual(now(), ['她笑了。', true]);
  h.app.action('advance'); h.clock.tick(3000);
  assert.deepEqual([...now(), h.q('.adv-name-text').textContent], ['「打扰了。」', false, '宁宁']);
  h.done(); h.app.action('advance');
  assert.deepEqual([h.app.player.state, h.q('.adv-name-recall').textContent], ['input', '宁宁：打扰了。']);
});

test('late audio plays only on the line it belongs to, never for a line passed or an earlier reply', async t => {
  const h = setupStage(t, { settings: { advAutoMode: 'normal' } });
  h.start(); h.line(); h.line(1);
  h.clock.tick(1500);
  assert.equal(h.app.player.state, 'waiting_advance', 'the text shows without waiting for ever');
  h.voiced(0);
  assert.deepEqual([h.audio.played.length, h.hidden('.adv-voice-display')], [1, false]);
  h.app.action('advance'); h.voiced(0); h.voiced(1); await microtasks();
  assert.deepEqual(h.audio.played.map(({ urls }) => urls), [['/audio/0.wav'], ['/audio/1.wav']]);
  assert.equal(h.hidden('.adv-voice-display'), false, 'the end of voice 0 does not hide the mark of line 1');
  h.app.action('log'); h.start('turn_1'); h.line();
  const behind = h.app.player.state;
  h.app.action('close_overlay'); h.voiced(0, 'ready', 'turn_0');
  h.emit('line', { messageId: 'turn_0', line: { index: 0, zh: '上一轮的话。', ja: '', emotion: 'gentle', act: {} } });
  assert.deepEqual([behind, h.app.player.state], ['suspended', 'waiting_audio'], 'a reply behind the log waits');
  h.voiced(0, 'failed');
  assert.equal(h.text(), '「你好世界。」', 'a line without voice still shows');
});

test('SKIP runs through lines without voice; a hidden window holds them, and showing it is not an advance', t => {
  const h = setupStage(t);
  h.reply(2);
  h.app.action('hide'); h.stage.click();
  assert.deepEqual([h.app.player.hidden, h.app.player.currentIndex], [false, 0]);
  h.app.action('skip'); h.clock.tick(80);
  assert.deepEqual([h.app.player.currentIndex, h.audio.played.length], [1, 1]);
  h.app.action('hide'); h.line(2); h.line(3);
  h.app.action('skip'); h.clock.tick(1000);
  assert.deepEqual([h.app.player.skip, h.app.player.currentIndex], [false, 1]);
  h.app.action('hide'); h.app.action('advance');
  h.app.action('skip'); h.app.action('input'); h.clock.tick(1000);
  assert.deepEqual([h.app.player.currentIndex, h.hidden('.adv-player-input-wrap')], [2, false], 'the box stays');
});

test('opening the input box keeps the reply waiting; typing puts it away but loses no line and no letter', t => {
  const h = setupStage(t, { settings: { advTextIntervalMs: 30 } }), input = h.app.textbox.inputElement;
  h.reply(2);
  h.app.action('auto'); h.app.action('input');
  assert.deepEqual([h.app.player.auto, h.app.player.state], [false, 'revealing'], 'AUTO would close the box');
  input.value = '草稿';
  for (const event of ['compositionstart', 'compositionend']) input.dispatchEvent({ type: event });
  h.line(2); h.voiced(2);
  assert.deepEqual([h.app.player.state, h.audio.played.length], ['input', 1]);
  h.done(); input.dispatchEvent({ type: 'keyup', key: 'Enter' }); enter(h);
  assert.deepEqual([h.controller.sent, input.value], [['草稿'], '']);
  h.start('turn_1'); h.line(); h.voiced(0, 'failed'); type(h, '还没回完'); enter(h);
  assert.equal(input.value, '还没回完', 'a send that is refused keeps the text');
  const refused = () => h.q('.adv-player-send-btn').disabled;
  assert.equal(refused(), true);
  h.emit('text_complete', { messageId: 'turn_1' });
  assert.equal(refused(), false, 'only the last voice is still being made');
});

test('each chat keeps its own unsent text, and a reply of the chat left behind is not shown or played', t => {
  const h = setupStage(t);
  h.reply(1); type(h, '写给甲');
  h.switchSession(1);
  const quiet = [h.app.textbox.draft, h.text(), h.audio.played.length];
  h.emit('line', { messageId: 'turn_0', line: { index: 1, zh: '旧对话的话。', ja: '', emotion: 'gentle', act: {} } });
  h.emit('line_audio', { messageId: 'turn_0', line: 1, status: 'ready', chunks: [{ audio_url: '/audio/old.wav' }] });
  h.emit('done', { originId: 's_0', meta: { choices: ['旧甲', '旧乙'], remembered: ['旧事'] } });
  assert.deepEqual([h.app.textbox.draft, h.text(), h.audio.played.length], quiet);
  assert.equal(h.app.player.state, 'input');
  assert.deepEqual([h.app.choiceOverlay.isVisible(), h.app.stageNotice.current], [false, null]);
  h.app.action('log');
  assert.equal(h.q('.adv-log-primary'), null, '记录 shows the chat that is open');
  type(h, '写给乙');
  const drafts = [0, 1].map(n => { h.switchSession(n); return h.app.textbox.draft; });
  assert.deepEqual([quiet[0], ...drafts], ['', '写给甲', '写给乙']);
});

test('a reply that failed offers another try and the settings; a reply cut half-way only goes on', t => {
  const h = setupStage(t);
  h.start(); h.emit('progress', { stage: 'retrying' });
  assert.match(h.q('.adv-wait-hint').textContent, /正在自动重试/, 'a busy model');
  const user = h.fail();
  assert.deepEqual([h.q('.adv-error-message').textContent, ...labels(h)], ['测试故障', '重新发送', '去设置']);
  press(h, '重新发送'); press(h, '去设置');
  assert.deepEqual([h.controller.retried, h.calls.settings, h.calls.models], [[user], 1, 0]);
  for (const code of ['API_KEY_MISSING', 'NETWORK_TIMEOUT']) {
    h.start(code); h.fail('没有回复', code); press(h, '去设置');
  }
  assert.equal(h.calls.models, 2, 'a model error opens the model settings');
  h.start('deleted'); h.fail('对话已被删除或清空，本次回复未保存。', 'turn_unavailable'); press(h, '去设置');
  assert.equal(h.calls.models, 2, 'a deleted chat is not a problem of the model');
  type(h, '下一句'); h.start('turn_2', { retryOf: user });
  assert.equal(h.app.textbox.draft, '下一句', 'trying again keeps what was typed since');
  h.line(); h.fail();
  assert.deepEqual(labels(h), ['继续', '去设置']);
  for (const key of ['x', 'h', 'h']) h.key(key);
  assert.equal(h.hidden('.adv-error-wrap'), false, 'keys do not lose the error');
  press(h, '继续');
  assert.deepEqual([h.app.player.state, h.hidden('.adv-player-input-wrap')], ['input', false]);
  h.start('turn_3'); h.done({}, ' ');
  assert.match(h.q('.adv-error-message').textContent, /没有返回内容/);
  assert.deepEqual(labels(h), ['重新发送', '去设置'], 'an empty reply is no reply');
});

test('a question left without an answer is offered again when its chat opens, unless something is being typed', t => {
  const failed = { id: 'u', role: 'user', content: '在吗', failed: { error: '已停止', code: 'cancelled' } };
  const h = setupStage(t, { messages: [[], [failed]] });
  h.switchSession(1);
  assert.deepEqual([h.app.player.state, h.q('.adv-error-message').textContent, ...labels(h)], ['error', '已停止', '重新发送']);
  press(h, '重新发送');
  assert.deepEqual(h.controller.retried, [failed]);
  h.sessions[1].messages.push({ id: 'a', role: 'assistant', content: '在的' }); h.app.update();
  assert.equal(h.app.player.state, 'input', 'an answer that arrives after all takes the offer away');
  h.switchSession(0); h.sessions[1].messages = [failed]; h.switchSession(1);
  h.app.textbox.setDraft('算了'); h.app.update();
  assert.deepEqual([h.app.player.state, h.app.textbox.draft], ['input', '算了']);
});

test('choosing another character ends its reply and offers a question without voice again; an update does not', t => {
  for (const draft of ['', '这条新草稿需要保留']) {
    const h = setupStage(t);
    h.start(); const user = h.fail('所选音色已不存在', 'VOICE_PROFILE_NOT_FOUND');
    h.app.action('input'); h.app.textbox.setDraft(draft);
    h.switchCharacter({ id: 2, name: '栞' });
    assert.deepEqual([h.app.player.state, h.app.textbox.draft], [draft ? 'input' : 'error', draft]);
    if (!draft) press(h, '重新发送');
    assert.deepEqual(h.controller.retried, draft ? [] : [user], 'nothing is sent by itself');
  }
  const h = setupStage(t), now = () => [h.controller.stopped, h.app.player.state, h.q('.adv-name-text').textContent];
  h.reply(2);
  h.switchCharacter({ id: 2, name: '新夏目' });
  assert.deepEqual(now(), [0, 'waiting_advance', '新夏目'], 'the same character from an updated pack');
  h.sessions[0].settings.voiceProfileId = 3; h.switchCharacter({ id: 3, name: '栞' });
  assert.deepEqual(now(), [1, 'input', '我']);
});

test('重播 plays the line again until its end, a click or a new text, and is off without voice', async t => {
  let others = 0;
  const h = setupStage(t, { deps: { stopOtherVoice: () => { others++; } } }), replay = h.q('.adv-qm-btn-voice');
  const heard = () => h.audio.played.map(item => item.index).join('');
  const ended = async () => { h.endVoice('ended'); await microtasks(); };
  h.start(); h.line(0, { zh: '草稿句。' }); h.voiced(0); await ended();
  replay.click();
  assert.deepEqual([heard(), others], ['00', 2], 'one voice at a time');
  h.line(0, { zh: '正式第一句。' }); h.line(1);
  assert.equal(h.audio.stopped.length, 1, 'the replay of a draft ends with the draft');
  h.voiced(0); h.voiced(1);
  assert.equal(h.text(), '「正式第一句。」');
  await ended(); replay.click(); h.stage.click();
  assert.deepEqual([h.audio.stopped.length, h.app.player.currentIndex], [2, 1]);
  await ended(); h.key('F9'); await ended();
  assert.deepEqual([heard(), h.app.player.state], ['000011', 'waiting_advance']);
  h.key('F9'); h.app.action('voice_mode');
  assert.equal(h.audio.stopped.length, 3, 'turning the voice off ends the replay');
  h.key('F9');
  assert.deepEqual([heard().length, replay.disabled], [7, true]);
});

test('a voice made again in 记录 is the one 重播 plays on stage', async t => {
  const chunks = index => [{ index: 0, line: index, audio_url: `/audio/new_${index}.wav` }];
  const h = setupStage(t, { deps: { getRecoveryVoice: () => ({ id: 1, name: '夏目' }),
    regenerateLineAudio: async ({ lineIndex }) => ({ audio: { status: 'ready', chunks: chunks(lineIndex) } }) } });
  h.reply(2, 'failed');
  h.done(); h.app.action('advance'); h.app.action('log');
  for (const button of h.all('.adv-log-regenerate-btn')) await button.onclick({ stopPropagation() {} });
  assert.equal(h.audio.played.length, 0, 'nothing sounds behind the log');
  h.app.action('close_overlay'); h.key('F9'); await microtasks();
  assert.deepEqual(h.audio.played.map(item => item.urls), [['/audio/new_1.wav']]);
});

test('a long line turns its pages with the voice; a replay and a search hit start from its first page', async t => {
  const h = setupStage(t), long = { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' };
  const last = () => /散步/.test(h.text());
  wideGlyphs(h);
  let heard = 0.2;
  h.audio.lineProgress = () => heard;
  h.start(); h.line(0, long); h.voiced(0);
  h.clock.tick(1000);
  assert.deepEqual([h.app.player.page, last()], [0, false]);
  heard = 0.6; h.clock.tick(200);
  assert.deepEqual([h.app.player.page, last()], [1, true]);
  h.endVoice('ended'); await microtasks();
  heard = 0; h.app.action('replay_voice');
  assert.equal(last(), false);
  h.endVoice('failed'); await microtasks();
  assert.equal(last(), true, 'a replay without sound puts back the page being read');
  h.done(); h.app.action('advance');
  assert.equal(h.app.showHistoryMessage({ message_id: 'm_turn_0', snippet: '散步' }), true);
  const pages = [last(), h.q('.adv-name-text').textContent];
  const enter = () => h.stage.dispatchEvent({ type: 'keydown', key: 'Enter' });
  h.stage.focus(); enter();
  assert.deepEqual([...pages, last()], [false, '夏目', true]);
  enter();
  assert.equal(h.hidden('.adv-player-input-wrap'), false);
});

// The next tests run the real conversation and stream (main.js wiring).
function streaming(t) {
  const h = setupMain(t), { adv } = h.app, stage = adv.stage.stage;
  let end = null;
  Object.assign(h.audio, { stopped: 0,
    playLine(index, chunks) {
      this.played.push(chunks[0].audio_url);
      return new Promise(resolve => { end = resolve; });
    },
    stopLine() { this.stopped++; end?.('interrupted'); } });
  const chunks = index => [{ index: 0, line: index, audio_url: `/audio/${index}.wav` }];
  // Line `index` with its voice, as the server sends them.
  const spoken = index => [['line', { index, zh: `第${index}句。`, ja: `文${index}。`, emotion: 'gentle', act: {} }],
    ['line_audio', { line: index, status: 'ready', chunks: chunks(index) }]];
  const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };
  return { ...h, adv, stage, spoken, settle,
    ask: async text => { h.app.sendMessage(text); await tick(); return h.stream.requests.at(-1); },
    readOn: async () => { end('ended'); await microtasks(); adv.action('advance'); await microtasks(); },
    lines: () => h.getActive().messages.filter(m => m.role === 'assistant').map(m => m.lines.map(l => l.zh).join('')),
    state: () => [adv.player.state, !stage.querySelector('.adv-player-send-btn').disabled] };
}

test('停止 ends the voice at once, keeps every line that arrived and cancels a reply still coming', async t => {
  const h = streaming(t);
  const first = await h.ask('讲三句话'), events = [0, 1, 2].map(h.spoken);
  const lines = events.map(([[, line], [, audio]]) => ({ ...line, audio }));
  await first.packet(events.flat()); await first.onEnd('第0句。第1句。第2句。', { message_id: 201, lines });
  await h.settle();
  h.stage.dispatchEvent({ type: 'keydown', key: 'Escape' }); await h.settle();
  assert.deepEqual([h.audio.stopped > 0, ...h.state()], [true, 'input', true]);
  assert.deepEqual(h.audio.played, ['/audio/0.wav'], 'the unread lines stay silent');

  const second = await h.ask('再来一轮');
  await second.packet(h.spoken(0));
  h.stage.querySelector('.adv-app-tools').children.find(button => button.dataset.action === 'stop').click();
  await microtasks();
  assert.deepEqual([second.options.signal.aborted, ...h.state()], [true, 'input', true]);
  assert.deepEqual(h.lines(), ['第0句。第1句。第2句。', '第0句。']);
});

test('lines that arrived before the length limit cut the reply are still read and heard', async t => {
  const h = streaming(t);
  const cut = await h.ask('讲个长故事');
  await cut.packet(h.spoken(0));
  await cut.packet([...h.spoken(1), ['error', { error: '模型输出达到最大长度限制，回复未能完整生成。',
    error_code: 'stream_truncated_on_length', summary_zh: '达到最大长度' }]]);
  await h.settle();
  assert.deepEqual([h.audio.stopped, h.adv.player.state], [0, 'waiting_advance']);
  await h.readOn();
  assert.deepEqual(h.audio.played, ['/audio/0.wav', '/audio/1.wav']);
  await h.readOn();
  assert.equal(h.adv.player.state, 'input');
});

test('a reply that ends does not pull the keyboard into 聊天体验 while the settings center shows it', t => {
  const page = new Element('div');
  const h = setupStage(t, { deps: { readingSettingsContainer: page } });
  h.doc.body.appendChild(page);
  h.start(); h.line(); h.overlay(true);
  h.app.configPanel.open();
  const save = h.doc.body.appendChild(h.doc.createElement('button'));
  save.focus();
  h.done();
  assert.ok(h.doc.activeElement === save);
});
