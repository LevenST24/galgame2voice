// What the player sees and hears of a reply: line by line with its voice, AUTO, SKIP, stop, errors and drafts.
import assert from 'node:assert/strict';
import test from 'node:test';
import { setup as setupMain } from './helpers/adv_main.mjs';
import { microtasks } from './helpers/adv_dom.mjs';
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
  h.start(); h.line(); h.voiced();
  assert.deepEqual(h.audio.played[0].urls, ['/audio/0.wav']);
  h.clock.tick(2000);
  assert.equal(h.app.player.state, 'waiting_audio', 'text does not run ahead of a voice that has not started');
  h.audio.played[0].opts.onStart();
  assert.equal(h.app.player.state, 'revealing');
  const before = h.text();
  h.clock.tick(60);
  assert.notEqual(h.text(), before);
  assert.equal(h.q('.adv-name-text').textContent, '夏目');
  h.app.action('advance');
  assert.equal(h.text(), '「你好世界。」');
  assert.equal(h.audio.stopped.length, 0, 'completing the text keeps the voice');
  h.done();
  assert.equal(h.app.player.state, 'waiting_advance', 'the end of the reply never skips unread text');
  h.app.action('advance');
  assert.equal(h.app.player.state, 'input');
  assert.equal(h.q('.adv-name-text').textContent, '我');
});

test('late audio plays only on the line it belongs to, never for a line passed or an earlier reply', async t => {
  const h = setupStage(t, { settings: { advAutoMode: 'normal' } });
  h.start(); h.line(); h.line(1);
  h.clock.tick(1500);
  assert.equal(h.app.player.state, 'waiting_advance', 'the text shows without waiting for ever');
  h.voiced(0);
  assert.equal(h.audio.played.length, 1);
  assert.equal(h.hidden('.adv-voice-display'), false);
  h.app.action('advance'); h.voiced(0);
  assert.equal(h.audio.played.length, 1);
  h.voiced(1);
  assert.deepEqual(h.audio.played[1].urls, ['/audio/1.wav']);
  await microtasks();
  assert.equal(h.hidden('.adv-voice-display'), false, 'the voice of line 0 ending does not hide the mark of line 1');
  h.endVoice('failed'); await microtasks();
  assert.equal(h.hidden('.adv-voice-display'), true);
  h.app.action('log'); h.start('turn_1'); h.line();
  assert.equal(h.app.player.state, 'suspended', 'a reply that starts behind the log waits');
  h.app.action('close_overlay'); h.voiced(0, 'ready', 'turn_0');
  h.emit('line', { messageId: 'turn_0', line: { index: 0, zh: '上一轮的话。', ja: '', emotion: 'gentle', act: {} } });
  assert.equal(h.app.player.state, 'waiting_audio');
  h.voiced(0, 'failed');
  assert.equal(h.text(), '「你好世界。」', 'a line without voice still shows');
});

for (const mode of ['normal', 'voice-priority']) test(`AUTO in ${mode} mode goes on by itself`, async t => {
  const h = setupStage(t, { settings: { advAutoMode: mode, advAutoBaseMs: 0, advAutoPerCharMs: 0 } });
  h.reply(2);
  h.q('.adv-qm-btn-auto').click();
  h.clock.tick(1200);
  assert.equal(h.app.player.currentIndex, mode === 'normal' ? 1 : 0, 'voice-priority waits for the voice');
  h.endVoice('ended'); await microtasks(); h.clock.tick(700);
  assert.equal(h.app.player.currentIndex, 1);
});

test('SKIP runs through lines without voice; a hidden window holds them, and showing it is not an advance', t => {
  const h = setupStage(t);
  h.reply(2);
  h.app.action('hide'); h.stage.click();
  assert.deepEqual([h.app.player.hidden, h.app.player.currentIndex], [false, 0]);
  h.app.action('skip'); h.clock.tick(80);
  assert.equal(h.app.player.currentIndex, 1);
  assert.equal(h.audio.played.length, 1);
  h.app.action('hide'); h.line(2); h.line(3);
  h.app.action('skip'); h.clock.tick(1000);
  assert.deepEqual([h.app.player.skip, h.app.player.currentIndex], [false, 1]);
  h.app.action('hide'); h.app.action('advance');
  assert.equal(h.app.player.currentIndex, 2);
  h.app.action('skip'); h.app.action('input'); h.clock.tick(1000);
  assert.deepEqual([h.app.player.currentIndex, h.hidden('.adv-player-input-wrap')], [2, false], 'the box stays');
});

test('opening the input box keeps the reply waiting; typing puts it away but loses no line and no letter', t => {
  const h = setupStage(t, { settings: { advTextIntervalMs: 30 } });
  h.reply(2);
  h.app.action('auto'); h.app.action('input');
  assert.equal(h.app.player.auto, false, 'AUTO would close the box');
  assert.equal(h.app.player.state, 'revealing');
  const input = h.app.textbox.inputElement;
  input.value = '草稿'; input.dispatchEvent({ type: 'compositionstart' });
  assert.equal(h.app.player.state, 'input');
  h.line(2); h.voiced(2);
  assert.equal(h.audio.played.length, 1);
  input.dispatchEvent({ type: 'keydown', key: 'Enter', keyCode: 229 });
  input.dispatchEvent({ type: 'compositionend' }); h.done(); enter(h);
  assert.deepEqual(h.controller.sent, [], 'the Enter that ends an input method does not send');
  input.dispatchEvent({ type: 'keyup', key: 'Enter' }); enter(h);
  assert.deepEqual(h.controller.sent, ['草稿']);
  assert.equal(input.value, '');
  h.controller.busy = true; type(h, '还没回完'); enter(h);
  assert.equal(input.value, '还没回完', 'a send that is refused keeps the text');
});

test('each chat keeps its own unsent text, and a reply of the chat left behind is not shown or played', t => {
  const h = setupStage(t);
  h.reply(1); type(h, '写给甲');
  const played = h.audio.played.length;
  h.switchSession(1);
  assert.equal(h.app.textbox.draft, '');
  h.emit('line', { messageId: 'turn_0', line: { index: 1, zh: '旧对话的话。', ja: '', emotion: 'gentle', act: {} } });
  h.emit('line_audio', { messageId: 'turn_0', line: 1, status: 'ready', chunks: [{ audio_url: '/audio/old.wav' }] });
  h.emit('done', { originId: 's_0', meta: { choices: ['旧甲', '旧乙'], remembered: ['旧事'] } });
  assert.equal(h.app.player.state, 'input');
  assert.deepEqual([h.app.choiceOverlay.isVisible(), h.app.stageNotice.current], [false, null]);
  assert.equal(h.audio.played.length, played);
  assert.doesNotMatch(h.text(), /旧对话/);
  h.app.action('log');
  assert.equal(h.q('.adv-log-primary'), null, '记录 shows the chat that is open');
  type(h, '写给乙');
  h.switchSession(0);
  assert.equal(h.app.textbox.draft, '写给甲');
  h.switchSession(1);
  assert.equal(h.app.textbox.draft, '写给乙');
});

test('a reply that failed offers another try and the settings; a reply cut half-way only goes on', t => {
  const h = setupStage(t);
  h.start(); const user = h.fail();
  assert.equal(h.q('.adv-error-message').textContent, '测试故障');
  assert.deepEqual(labels(h), ['重新发送', '去设置']);
  press(h, '重新发送'); press(h, '去设置');
  assert.deepEqual([h.controller.retried, h.calls.settings, h.calls.models], [[user], 1, 0]);
  h.start('turn_1'); h.fail('密钥无效', 'API_KEY_MISSING'); press(h, '去设置');
  assert.equal(h.calls.models, 1, 'a model error opens the model settings');
  h.start('turn_2'); h.line(); h.fail();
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
  const failed = { id: 'u', role: 'user', content: '在吗', failed: { error: '离线' } };
  const h = setupStage(t, { messages: [[], [failed]] });
  h.switchSession(1);
  assert.deepEqual([h.app.player.state, h.q('.adv-error-message').textContent], ['error', '离线']);
  press(h, '重新发送');
  assert.deepEqual(h.controller.retried, [failed]);
  h.sessions[1].messages.push({ id: 'a', role: 'assistant', content: '在的' }); h.app.update();
  assert.equal(h.app.player.state, 'input', 'an answer that arrives after all takes the offer away');
  h.switchSession(0); h.sessions[1].messages = [failed]; h.switchSession(1);
  h.app.action('input'); type(h, '算了'); h.app.update();
  assert.deepEqual([h.app.player.state, h.app.textbox.draft], ['input', '算了']);
});

test('choosing another character after a missing voice offers the question again, but not over new text', t => {
  for (const draft of ['', '这条新草稿需要保留']) {
    const h = setupStage(t);
    h.start(); const user = h.fail('所选音色已不存在', 'VOICE_PROFILE_NOT_FOUND');
    h.app.action('input'); h.app.textbox.setDraft(draft);
    h.switchCharacter({ id: 2, name: '栞' });
    assert.equal(h.app.player.state, draft ? 'input' : 'error');
    assert.equal(h.app.textbox.draft, draft);
    assert.equal(h.controller.retried.length, 0, 'nothing is sent by itself');
    if (!draft) { press(h, '重新发送'); assert.deepEqual(h.controller.retried, [user]); }
  }
});

test('a real reply that replaces a draft stops the replay of the draft and shows its own words', async t => {
  const h = setupStage(t);
  h.start(); h.line(0, { zh: '草稿句。' }); h.voiced(0);
  h.endVoice('ended'); await microtasks();
  h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 2);
  h.line(0, { zh: '正式第一句。' });
  assert.equal(h.audio.stopped.length, 1);
  h.voiced(0);
  assert.equal(h.text(), '「正式第一句。」');
});

test('重播 plays the line again until its end or a click, and is off without voice', async t => {
  let others = 0;
  const h = setupStage(t, { deps: { stopOtherVoice: () => { others++; } } });
  const replay = h.q('.adv-qm-btn-voice');
  h.reply(2);
  h.endVoice('ended'); await microtasks();
  replay.click();
  assert.deepEqual([h.audio.played.map(item => item.index), others], [[0, 0], 2], 'one voice at a time');
  h.stage.click();
  assert.equal(h.audio.stopped.length, 1);
  assert.equal(h.app.player.currentIndex, 1);
  h.endVoice('ended'); await microtasks();
  h.key('F9'); h.endVoice('ended'); await microtasks();
  assert.deepEqual(h.audio.played.map(item => item.index), [0, 0, 1, 1]);
  assert.equal(h.app.player.state, 'waiting_advance');
  h.key('F9'); h.app.action('voice_mode');
  assert.equal(h.audio.stopped.length, 2, 'turning the voice off ends the replay');
  h.key('F9');
  assert.equal(h.audio.played.length, 5);
  assert.equal(replay.disabled, true);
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

test('a long line turns its pages with the voice, and a replay starts from its first page', async t => {
  const h = setupStage(t);
  wideGlyphs(h);
  let heard = 0.2;
  h.audio.lineProgress = () => heard;
  h.start(); h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' }); h.voiced(0);
  h.clock.tick(1000);
  assert.equal(h.app.player.page, 0);
  heard = 0.6; h.clock.tick(200);
  assert.equal(h.app.player.page, 1);
  assert.match(h.text(), /散步/);
  h.endVoice('ended'); await microtasks();
  heard = 0; h.app.action('replay_voice');
  assert.doesNotMatch(h.text(), /散步/);
  h.endVoice('failed'); await microtasks();
  assert.match(h.text(), /散步/, 'a replay without sound puts back the page being read');
});

// The next tests run the real conversation and stream (main.js wiring).
function streaming(t) {
  const h = setupMain(t), stage = h.app.adv.stage.stage;
  let end = null;
  h.audio.stopped = 0;
  h.audio.playLine = (index, chunks) => {
    h.audio.played.push(chunks.map(chunk => chunk.audio_url));
    return new Promise(resolve => { end = resolve; });
  };
  h.audio.stopLine = () => { h.audio.stopped++; end?.('interrupted'); };
  const line = index => ['line', { index, zh: `第${index}句。`, ja: `文${index}。`, emotion: 'gentle', act: {} }];
  const voiced = index => ['line_audio', { line: index, status: 'ready',
    chunks: [{ index: 0, line: index, audio_url: `/audio/${index}.wav` }] }];
  const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };
  return { ...h, adv: h.app.adv, stage, line, voiced, settle,
    endVoice: async outcome => { end(outcome); await microtasks(); },
    lines: () => h.getActive().messages.filter(m => m.role === 'assistant').map(m => m.lines.map(l => l.zh)),
    sendable: () => !stage.querySelector('.adv-player-send-btn').disabled };
}

test('停止 ends the voice at once, keeps every line that arrived and cancels a reply still coming', async t => {
  const h = streaming(t);
  h.app.sendMessage('讲三句话'); await tick();
  const lines = [0, 1, 2].map(i => ({ ...h.line(i)[1], audio: h.voiced(i)[1] }));
  await h.stream.requests[0].packet([0, 1, 2].flatMap(i => [h.line(i), h.voiced(i)]));
  await h.stream.requests[0].onEnd('第0句。第1句。第2句。', { message_id: 201, lines });
  await h.settle();
  h.stage.dispatchEvent({ type: 'keydown', key: 'Escape' }); await microtasks();
  assert.deepEqual([h.audio.stopped > 0, h.adv.player.state, h.sendable()], [true, 'input', true]);
  await h.settle();
  assert.deepEqual(h.audio.played, [['/audio/0.wav']], 'the unread lines stay silent');
  assert.deepEqual(h.lines(), [['第0句。', '第1句。', '第2句。']]);

  h.app.sendMessage('再来一轮'); await tick();
  await h.stream.requests[1].packet([h.line(0), h.voiced(0)]);
  assert.equal(h.stream.requests[1].options.signal.aborted, false);
  h.stage.querySelector('.adv-app-tools').children.find(button => button.dataset.action === 'stop').click();
  await microtasks();
  assert.equal(h.stream.requests[1].options.signal.aborted, true);
  assert.deepEqual([h.adv.player.state, h.sendable()], ['input', true]);
  assert.deepEqual(h.lines()[1], ['第0句。']);
});

test('lines that arrived before a cut are still read and heard; a lost connection lets the player go on', async t => {
  const h = streaming(t);
  h.app.sendMessage('讲个长故事'); await tick();
  await h.stream.requests[0].packet([h.line(0), h.voiced(0)]);
  await h.stream.requests[0].packet([h.line(1), h.voiced(1), ['error', { error: '模型输出达到最大长度限制，回复未能完整生成。',
    error_code: 'stream_truncated_on_length', summary_zh: '达到最大长度' }]]);
  await h.settle();
  assert.deepEqual([h.audio.stopped, h.adv.player.state], [0, 'waiting_advance']);
  await h.endVoice('ended'); h.adv.action('advance'); await microtasks();
  assert.deepEqual(h.audio.played, [['/audio/0.wav'], ['/audio/1.wav']]);
  await h.endVoice('ended'); h.adv.action('advance');
  assert.equal(h.adv.player.state, 'input');

  h.app.sendMessage('继续'); await tick();
  await h.stream.requests[1].packet([h.line(0)]);
  await h.stream.requests[1].drop(); await h.settle();
  h.adv.action('advance'); h.adv.action('advance');
  const buttons = h.stage.querySelectorAll('.adv-error-btn');
  assert.deepEqual(buttons.map(b => b.textContent), ['继续', '去设置']);
  assert.match(h.stage.querySelector('.adv-error-message').textContent, /已收到的台词保留在「对话记录」/);
  buttons[0].click();
  assert.deepEqual([h.adv.player.state, h.sendable(), h.lines()[1]], ['input', true, ['第0句。']]);
});

test('while only the last voice is still being made, the next question can be sent and skips it', async t => {
  const h = streaming(t);
  h.app.sendMessage('说两句'); await tick();
  await h.stream.requests[0].packet([h.line(0), ['line_audio', { line: 0, status: 'failed', chunks: [] }]]);
  h.adv.action('advance');
  assert.equal(h.sendable(), false);
  await h.stream.requests[0].event('progress', { stage: 'voice' });
  assert.deepEqual([h.adv.player.state, h.sendable()], ['input', true]);
  h.adv.textbox.inputElement.value = '下一句';
  h.adv.textbox.inputElement.dispatchEvent({ type: 'keydown', key: 'Enter' }); await tick();
  assert.deepEqual([h.stream.requests[1].prompt, h.stream.requests[1].interrupt_voice_tail], ['下一句', true]);
});
