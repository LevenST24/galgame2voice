// One turn of the chat, from the message the player sends to the reply kept in the session.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { conversationHarness as setup } from './helpers/js_a_cases.mjs';
import { tick } from './helpers/chat_stream.mjs';

const TYPES = ['turnstart', 'text', 'line', 'line_audio', 'audio_chunk', 'text_complete', 'done', 'error', 'cancelled'];

// A conversation that records its events, with `prompt` already on its way.
function ask(prompt, options) {
  const app = setup(options), events = [];
  for (const type of TYPES) app.conversation.on(type, event => events.push({ type, ...event }));
  const types = () => events.map(event => event.type);
  const of = type => events.filter(event => event.type === type);
  const said = () => app.session.messages.map(message => message.content);
  if (prompt) assert.equal(app.conversation.send(prompt), true);
  return Object.assign(app, { events, types, of, said, first: app.stream.requests[0] });
}

const line = (index, status = 'ready') => ({
  index, zh: `第${index}句`, ja: `${index}番。`, emotion: 'gentle', act: {},
  audio: { status, chunks: status === 'ready' ? [{ index: 0, audio_url: `/audio/${index}.wav` }] : [] },
});
const lineAudio = index => ['line_audio', { line: index, ...line(index).audio }];
const voiceChunk = (index, url) => ['audio_chunk', { index, line: index, audio_url: url, sentence: `${index}番。` }];
const failure = { error: '请求过于频繁', errorCode: 'RATE_LIMIT' };

test('a turn goes out once and is saved before the next message is allowed', async () => {
  const app = ask('  你好  '), { first, events } = app;
  assert.deepEqual([first.url, first.prompt, first.session_id, first.preset, first.resend],
    ['/api/chat/stream', '你好', 's', 'balanced', undefined]);
  await first.onChunk('你好');
  assert.deepEqual([app.conversation.send('第二条'), app.conversation.originId], [false, 's']);
  await first.onEnd('你好！', { tts_params: { speed: 1.1 }, message_id: 7 });
  const [user, reply] = app.session.messages;
  assert.deepEqual([events[0].userMessage === user, events.at(-1).message === reply], [true, true]);
  assert.deepEqual([app.said(), reply.ttsParams, reply.serverMessageId], [['你好', '你好！'], { speed: 1.1 }, 7]);
  assert.deepEqual(app.saves.map(save => [save.busy, save.messages.length]), [[false, 1], [true, 2]]);
  assert.deepEqual([app.persisted, app.stream.requests.length, app.conversation.originId], [['s'], 1, null]);
});

const text = (zh, ja, extra) => ({ chinese: zh, japanese: ja, ...extra });
const sameVoice = voiceChunk(undefined, '/audio/same.wav');
for (const [name, received, final, voices, kept] of [
  ['lines only the final frame has arrive in order', [], { lines: [line(1), line(0)] }, ['ready', 'ready'], 2],
  ['lines and voices already received are not repeated', [['line', line(0)], lineAudio(0)],
    { lines: [line(0), line(1)] }, ['ready', 'ready'], 2],
  ['a voice still pending becomes a failure', [['line', line(0)]], { lines: [line(0, 'pending')] }, ['failed'], 1],
  ['a reply without lines is shown as one', [], text('全文', 'ぜんぶ。', { total_audio_url: '/audio/a.wav' }), ['ready']],
  ['a reply with Japanese only is kept', [], text('', '日本語だけ。'), ['skipped']],
  ['a reply without lines whose voice failed says so', [['audio_chunk_error', { error: 'busy' }]], text('全文', 'ぜんぶ。'),
    ['failed']],
  ['equal sentences are both spoken', [sameVoice, sameVoice], text('是的。是的。', 'はい。はい。'), ['ready']],
  ['a reply in an unknown format keeps no lines', [['line', line(0)]], text('全文', '', { reply_format: 'unknown' }), []],
]) {
  test(`final reply: ${name}`, async () => {
    const app = ask('问');
    for (const event of received) await app.first.event(...event);
    await app.first.onEnd('', final);
    const reply = app.session.messages.at(-1);
    assert.deepEqual([app.said().length, reply.role, reply.lines?.length], [2, 'assistant', kept]);
    assert.deepEqual(app.of('line').map(event => event.line.index), kept === 2 ? [0, 1] : [0]);
    assert.deepEqual(app.of('line_audio').map(event => event.status), voices);
    assert.equal(app.types().at(-1), 'done');
    const words = kept && ['zh', 'ja'].map(key => reply.lines.map(item => item[key]).join(''));
    assert.deepEqual([reply.content, reply.japanese], words || [final.chinese, final.japanese]);
    if (received[1] === sameVoice) assert.equal(app.of('line_audio')[0].chunks.length, 2);
  });
}

test('a message that cannot be sent now is refused with the reason, and nothing is lost', () => {
  let taken = 0;
  const app = setup({ takePendingVoice: () => { taken++; } }), { conversation, session } = app;
  for (const [text, reason, code, block] of [
    ['  ', /^$/, null],
    [`${'测'.repeat(4001)} `, /不能超过 4000 字/, null],
    ['问', /正在加载更早的聊天记录/, 'loading_older', on => { session.loadingOlder = on; }],
    ['问', /正在删除这个对话/, 'deleting', app.setDeleting],
  ]) {
    block?.(true);
    assert.equal(conversation.send(text), false);
    assert.match(app.blocked.splice(0).join(), reason);
    assert.deepEqual([conversation.busyReason, conversation.busy, conversation.canSend], [code, Boolean(code), !code]);
    block?.(false);
  }
  assert.deepEqual([session.messages.length, app.stream.requests.length, taken], [0, 0, 0]);
  assert.equal(conversation.send(` ${'测'.repeat(4000)} `), true);
  assert.deepEqual([app.stream.requests.length, taken, conversation.busyReason], [1, 1, 'replying']);
  conversation.stop();
});

test('stopping keeps the words received so far and nothing that comes later', async () => {
  const app = ask('等一下');
  app.conversation.on('text', () => app.conversation.stop());
  await app.first.packet([['text', { delta_chinese: '部分' }], lineAudio(0), ['done', { chinese: '部分之后' }]]);
  app.conversation.stop();
  assert.deepEqual(app.types(), ['turnstart', 'text', 'cancelled']);
  assert.deepEqual([app.first.options.signal.aborted, app.conversation.busy], [true, false]);
  assert.deepEqual([app.said(), app.session.messages[0].failed], [['等一下', '部分'], undefined]);
});

test('stopping before the first word marks the question, which can then be sent again', async () => {
  const app = ask();
  const off = app.conversation.on('turnstart', () => app.conversation.stop());
  app.conversation.send('还没发出');
  off();
  assert.equal(app.stream.requests.length, 0, 'stopped before the request');
  const [question] = app.session.messages;
  question.serverMessageId = 101;
  assert.equal(app.conversation.retry(question), true);
  await app.stream.requests[0].event('turn_started', { session_id: 's', user_message_id: 101 });
  app.conversation.stop();
  assert.deepEqual(app.of('cancelled').map(event => [event.message, event.failedInline]), [[null, true], [null, true]]);
  assert.deepEqual(question.failed, { error: '对话已中断，未收到回复', code: 'cancelled' });
  assert.equal(question.serverMessageId, undefined, 'the server drops the row of a question stopped this early');
});

test('an error without a reply stays on the question; with one, every received word is kept', async () => {
  const said = ['text', { delta_chinese: '早上好。' }], making = ['progress', { stage: 'voice' }];
  for (const [frames, meta, kind, error, kept] of [
    [[], { error: '尚未填写', errorCode: 'API_KEY_MISSING' }, 'API_KEY_MISSING', /^尚未填写$/],
    [[], {}, 'empty_reply', /没有返回内容.*「重新发送」/],
    [[said, voiceChunk(0, '/audio/a.wav')], { error: '中断' }, null, /^中断$/, ['早上好。', '0番。']],
    // Only the first line had its voice made, but the Japanese of both was received.
    [[['line', line(0)], ['line', line(1)], making, voiceChunk(0, '/audio/a.wav')], { error: '中断' }, null, /^中断$/,
      ['第0句第1句', '0番。1番。']],
  ]) {
    const app = ask('提问');
    app.state.activeId = 'other'; // The player may be in another chat by now.
    for (const frame of frames) await app.first.event(...frame);
    await app.first.onEnd('', meta);
    const [shown] = app.of('error');
    assert.deepEqual([shown.kind, shown.failedInline], [kind, !kept]);
    assert.deepEqual(shown.message && [shown.message.content, shown.message.japanese], kept || null);
    assert.match(shown.error, error);
    assert.equal(app.types().includes('line_audio'), false, 'a part of a reply is not played');
    const saved = app.saves.at(-1).messages;
    assert.deepEqual([saved.length, saved[0].failed], kept ? [2, undefined] : [1, { error: shown.error, code: kind }]);
    assert.equal(app.conversation.canRetry(app.session.messages[0]), !kept);
  }
});

test('a chat deleted on another device gives the question back for the input box', async () => {
  const app = ask('还在吗');
  await app.first.onEnd('', { error: '已删除', errorCode: 'session_deleted' });
  const [{ withdrawnText, failedInline }] = app.of('error');
  assert.deepEqual([withdrawnText, failedInline, app.said()], ['还在吗', false, []]);
});

test('sending again keeps the question, its place and its recording', async () => {
  const blob = new Blob(['recording']);
  const recordings = [{ url: 'blob:mic', dur: 3, blob }];
  let late;
  const takePendingVoice = deliver => {
    late = deliver;
    return recordings.shift();
  };
  const app = ask('保留录音', { takePendingVoice });
  await app.first.onEnd('', failure);
  const [question] = app.session.messages;
  assert.equal(app.conversation.retry(question), true);
  assert.equal(app.conversation.retry(question), false);
  assert.deepEqual([question.failed, question.dur, question.voiceKey], [undefined, 3, `user_${question.id}`]);
  assert.deepEqual(app.recordings, [[`user_${question.id}`, blob]]);
  await app.stream.requests[1].onEnd('恢复了');
  assert.deepEqual(app.said(), ['保留录音', '恢复了']);
  app.conversation.send('录音还没好');
  late({ url: 'blob:late', dur: 5 });
  assert.deepEqual(app.audioStore.get(app.session.messages.at(-1).id), { url: 'blob:late', dur: 5 });
  app.conversation.stop();
});

test('only 重新发送 asks to answer an earlier question, and never that of a reply the server did not save', async () => {
  const app = setup();
  const send = () => app.conversation.send('继续');
  const retry = () => app.conversation.retry(app.session.messages.at(-1));
  const turn = (start, ...reply) => start() && app.stream.requests.at(-1).onEnd(...reply);
  await turn(send, '', failure);
  await turn(retry, '门开了。');
  send(); // A new question in the same words. The server starts the turn and dies before saving the reply.
  await app.stream.requests.at(-1).event('turn_started', { session_id: 's', user_message_id: 11 });
  await app.stream.requests.at(-1).onChunk('她推开了门。');
  await app.stream.requests.at(-1).onEnd('', { error: '中断' });
  await turn(send, '', failure);
  await turn(retry, '门外有人。', { message_id: 14 });
  await turn(send, '', failure);
  await turn(retry, '他开口了。', { message_id: 16 });
  assert.deepEqual(app.stream.requests.map(request => Number(request.resend || 0)), [0, 1, 0, 0, 0, 0, 1]);
});

const savedReply = { id: 42, role: 'assistant', content_chinese: '第0句', content_japanese: '0番。', audio_url: '',
  lines: [line(0)], reply_to_message_id: 41 };
for (const [name, messages, requests, contents, errors] of [
  ['takes the reply the server saved meanwhile', [{ id: 41, role: 'user' }, savedReply], 1, ['去哪？', '第0句'], 1],
  ['asks once more when there is none', [{ id: 41, role: 'user' }], 2, ['去哪？', '第0句'], 1],
  ['keeps the question while still offline', null, 1, ['去哪？'], 2],
]) {
  test(`after a dropped connection, 重新发送 ${name}`, async () => {
    const reads = [];
    const app = ask('去哪？', { fetchHistory: async id => {
      reads.push(id);
      if (!messages) throw new Error('仍然离线');
      return { messages };
    } });
    await app.first.event('turn_started', { session_id: 's', user_message_id: 41 });
    await app.first.drop();
    const [question] = app.session.messages;
    assert.match(question.failed.error, /无法连接本机服务/);
    app.conversation.retry(question);
    await tick();
    assert.deepEqual([reads, app.stream.requests.length], [['s'], requests]);
    if (requests === 2) {
      assert.equal(app.stream.requests[1].retry_of_message_id, 41);
      await app.stream.requests[1].onEnd('第0句', { japanese: '0番。', lines: [line(0)], message_id: 42 });
    }
    assert.deepEqual([app.said(), app.of('error').length, app.conversation.busy], [contents, errors, false]);
    if (!messages) return assert.equal(app.conversation.canRetry(question), true);
    assert.deepEqual(app.types().slice(-3), ['line', 'line_audio', 'done']);
    const reply = app.session.messages[1];
    assert.deepEqual([reply.serverMessageId, reply.japanese, reply.lines], [42, '0番。', [line(0)]]);
  });
}

test('a message sent while only voice is left ends that voice and keeps the reply', async () => {
  const app = ask('你好'), { first } = app;
  await first.packet([['line', line(0)], lineAudio(0), ['line', line(1)], ['progress', { stage: 'thinking' }]]);
  assert.deepEqual([app.conversation.inVoiceTail, app.conversation.canSend], [false, false]);
  await first.event('progress', { stage: 'voice' });
  assert.deepEqual([app.conversation.inVoiceTail, app.conversation.canSend, app.conversation.busy], [true, true, true]);
  app.session.loadingOlder = true;
  assert.equal(app.conversation.send('太早'), false);
  assert.deepEqual([first.options.signal.aborted, app.conversation.inVoiceTail], [false, false]);
  app.session.loadingOlder = false;
  app.audioPlayer.isPlaying = true;
  assert.equal(app.conversation.send('下一句'), true);
  assert.equal(app.conversation.send('连点'), false);
  assert.deepEqual([first.options.signal.aborted, app.audioPlayer.isPlaying], [true, false]);
  assert.deepEqual(app.said(), ['你好', '第0句第1句', '下一句']);
  assert.deepEqual(app.session.messages[1].lines.map(item => item.audio.status), ['ready', 'failed']);
  assert.deepEqual(app.stream.requests.map(request => request.interrupt_voice_tail), [undefined, true]);
  assert.deepEqual([app.of('line_audio').length, app.of('text_complete').length], [1, 1]);
  app.conversation.stop();
});

test('voices are fetched one at a time in line order, and dropped when they are no longer wanted', async () => {
  const started = [], aborted = [], finish = [];
  const app = ask('问', { fetchAndCacheAudio: (url, { signal }) => {
    started.push(url);
    signal.addEventListener('abort', () => aborted.push(url));
    return new Promise(resolve => { finish.push(resolve); });
  } });
  await app.first.packet([['line', line(0)], voiceChunk(0, '/audio/draft.wav'), voiceChunk(1, '/audio/no.wav')]);
  await app.first.packet([['line', line(0)], ...[0, 2, 1].map(i => voiceChunk(i, `/audio/${i}.wav`))]);
  assert.deepEqual([started, aborted], [['/audio/draft.wav', '/audio/0.wav'], ['/audio/draft.wav']]);
  finish[1]();
  await tick();
  app.conversation.stop();
  await tick();
  assert.deepEqual([started.slice(2), aborted.slice(1)], [['/audio/1.wav'], ['/audio/1.wav']]);
});

test('the last message is taken back with its reply once the server has removed both', async () => {
  const app = ask();
  app.session.messages.push({ id: 'm_1', role: 'user', content: '早' }, { id: 'm_2', role: 'assistant', content: '早安' },
    { id: 'm_3', role: 'user', content: '说错了' }, { id: 'm_4', role: 'assistant', content: '嗯？' });
  const wrong = app.session.messages[2];
  assert.deepEqual(app.session.messages.map(m => app.conversation.canTakeBack(m)), [false, false, true, false]);
  for (const [status, taken, left] of [[409, false, 4], [200, true, 2]]) {
    const going = app.conversation.takeBack(wrong);
    assert.match(app.swaps.at(-1).url, /take-back$/);
    app.swaps.at(-1).answer(status, {});
    assert.deepEqual([await going, app.session.messages.length], [taken, left]);
  }
  assert.match(app.blocked.join(), /刷新页面/);
  assert.equal(await app.conversation.takeBack(wrong), false);
});

test('a line gets other words, and keeps no voice that says the old ones', async () => {
  const app = ask();
  const said = (index, zh) => ({ index, zh, ja: `J${index}`, emotion: 'happy', act: {}, audio: { status: 'ready', chunks: [] } });
  app.session.messages.push({ id: 'm_1', role: 'user', content: '早' }, { id: 'm_2', role: 'assistant', content: '早。困', lines: [said(0, '早。'), said(1, '困')],
    audioChunks: [{ index: 0, line: 0, url: '/a' }, { index: 1, line: 1, url: '/b' }] }, { id: 'm_3', role: 'assistant', content: '旧' });
  const reply = app.session.messages[1];
  assert.deepEqual(app.session.messages.map(m => app.conversation.canEditLine(m)), [false, true, false]);
  const line = { ...said(0, '晚上好。'), ja: 'こんばんは。', audio: { status: 'skipped', chunks: [] } };
  for (const [status, body, result] of [[502, { detail: '模型没有给出能用的日语' }, null], [200, { line, content_chinese: '晚上好。困', content_japanese: 'こんばんは。J1' }, line]]) {
    const going = app.conversation.editLine(reply, 0, '晚上好。');
    const request = app.swaps.at(-1);
    assert.match(request.url, /messages\/2\/lines\/0$/);
    request.answer(status, body);
    assert.deepEqual(await going, result);
    assert.equal(reply.content, result ? '晚上好。困' : '早。困');
  }
  assert.deepEqual([reply.lines.map(l => l.zh), reply.audioUrls, reply.audioChunks[0].index], [['晚上好。', '困'], ['/b'], 0]);
  assert.match(app.blocked.join(), /能用的日语/);
});

// The player asks for another answer to the last question, or writes the question anew.
for (const [name, start, prompt, edited, wish] of [
  ['another answer', app => app.conversation.redo(app.session.messages[1]), '吃什么', undefined],
  ['an answer as the player wants it', app => app.conversation.redo(app.session.messages[1], '说短一点'), '吃什么', undefined, '说短一点'],
  ['another question', app => app.conversation.edit(app.session.messages[0], ' 喝什么 '), '喝什么', true],
]) {
  test(`${name} replaces the last one only when its reply is there, and the old reply can come back`, async () => {
    const pair = [{ id: 'm_1', role: 'user', content: '吃什么', ts: 1, picture: 'a.jpg' },
      { id: 'm_2', role: 'assistant', content: '吃面吧', ts: 2 }];
    const app = ask();
    app.session.messages.push(...pair);
    for (const end of [() => app.conversation.stop(), request => request.onEnd('')]) {
      assert.equal(start(app), true);
      const request = app.stream.requests.at(-1);
      assert.deepEqual([request.prompt, request.redo_reply_id, request.redo_edited, request.resend, request.picture],
        [prompt, 2, edited, undefined, 'a.jpg']);
      assert.equal(request.redo_wish, wish);
      await end(request);
      assert.deepEqual(app.session.messages, pair);
      assert.equal(app.conversation.editText(pair[0]), prompt, 'the new words are not lost');
    }
    assert.match(app.of('error')[0].error, edited ? /原来那条还在.*「改这句」/ : /原来那条还在.*「换个回答」/);
    start(app);
    assert.equal(start(app), false);
    await app.stream.requests.at(-1).onEnd('寿司', { message_id: 3 });
    assert.deepEqual(app.said(), [prompt, '寿司']);
    assert.equal(app.conversation.canSwap(app.session.messages[1]), !edited);
    if (edited) return;
    for (const [status, id, shown] of [[409, 0, '寿司'], [200, 2, '吃面吧'], [200, 3, '寿司']]) {
      const swapping = app.conversation.swap(app.session.messages[1]);
      app.swaps.at(-1).answer(status, { message_id: id });
      await swapping;
      assert.deepEqual(app.said(), [prompt, shown]);
    }
    assert.match(app.blocked.join(), /已经找不到了，现在这条还在/);
  });
}
