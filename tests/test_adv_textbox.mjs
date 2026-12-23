import assert from 'node:assert/strict';
import test from 'node:test';
import { countGraphemes } from '../frontend/src/adv/graphemes.js';
import { pairSubtitle, pairToFit, paginate } from '../frontend/src/adv/paginate.js';
import { createTextbox } from '../frontend/src/adv/textbox.js';
import { fakeClock, fakeDocument } from './helpers/adv_dom.mjs';

const doc = fakeDocument();
globalThis.document = doc;

function box({ settings = {}, ...options } = {}) {
  const container = doc.createElement('div'), sent = [], notices = [], clock = fakeClock();
  const current = { primary: 'zh', subtitle: 'ja', ...settings };
  const tb = createTextbox(container, { clock, getSettings: () => current, onNotice: text => notices.push(text),
    onSend: text => { sent.push(text); return true; },
    onAction: (action, data) => { if (action === 'swap_languages') Object.assign(current, data); }, ...options });
  const q = selector => container.querySelector(selector), textarea = q('.adv-player-textarea');
  return { tb, clock, sent, notices, q, textarea, sendBtn: q('.adv-player-send-btn'),
    hidden: selector => q(selector).classList.contains('is-hidden'),
    text: () => [q('.adv-primary-text').textContent, q('.adv-subtitle-text').textContent],
    click: selector => q(selector).dispatchEvent({ type: 'click', stopPropagation() {} }),
    // Returns true when the browser must not do anything with the key itself.
    key: (key, extra = {}) => !textarea.dispatchEvent({ type: 'keydown', key, code: key, ...extra }),
    write(text) {
      textarea.value = text;
      textarea.dispatchEvent({ type: 'input' });
    } };
}
const page = (pageIndex, pageCount, durationMs = 0) => ({ durationMs, pageIndex, pageCount });
const within = max => text => countGraphemes(text) <= max;

// What the player reads on each page of one line: [primary, subtitle].
function pagesOf(line, { primary = 30, subtitle = 36, settings } = {}) {
  const h = box({ settings, fits: within(primary), fitsSubtitle: within(subtitle) });
  const pages = h.tb.paginate(line, line.zh || line.ja);
  h.tb.activate({ ...line, speaker: '菲莉' });
  return pages.map((text, index) => {
    h.tb.reveal(text, page(index, pages.length));
    return h.text();
  });
}

test('a line types itself out inside its quotes, and a click or reduced motion shows it whole', () => {
  const media = { matches: false, addEventListener: (_, fn) => { media.changed = fn; }, removeEventListener() {} };
  const h = box({ matchMedia: () => media });
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' });
  h.tb.activate({ index: 0, zh: '你好，世界！', ja: 'こんにちは' });
  h.tb.reveal('你好，世界！', page(0, 1, 80));
  assert.equal(h.text()[0], '「');
  h.clock.tick(20);
  assert.equal(h.text()[0], '「你好');
  assert.equal(h.q('.adv-live-region').textContent, '菲莉：你好，世界！', 'a screen reader hears it once, whole');
  h.tb.completeReveal();
  assert.deepEqual(h.text(), ['「你好，世界！」', '「こんにちは」']);
  h.tb.swapLanguages();
  assert.deepEqual(h.text(), ['「こんにちは」', '「你好，世界！」']);
  h.tb.activate({ index: 1, zh: '第二句。', ja: '二つ目。' });
  assert.deepEqual(h.text(), ['', ''], 'the last line is gone while the next one waits for its voice');
  h.tb.reveal('二つ目。', page(0, 1, 200));
  media.matches = true;
  media.changed(media);
  assert.equal(h.text()[0], '「二つ目。」');
  assert.equal(h.clock.timers.size, 0);
});

test('a spoken line gets the quotes it lacks and never a second pair', () => {
  const h = box({ settings: { subtitle: 'none' } });
  const shown = (zh, mode = 'character') => {
    h.tb.setSpeaker({ name: '角色', mode });
    h.tb.activate({ index: 0, zh });
    h.tb.reveal(zh, page(0, 1));
    return h.text()[0];
  };
  for (const [said, expected] of [
    ['你好', '「你好」'],
    ['我最讨厌的词就是「笨蛋」', '「我最讨厌的词就是「笨蛋」」'],
    ['「还没说完', '「还没说完」'],
    ['说完了”。', '“说完了”。'],
    ['（小声）你好', '「（小声）你好」'],
  ]) assert.equal(shown(said), expected);
  for (const quoted of ['「你好呀」', '「等等！」「听我说！」', '"Wait!" "Listen!"', '「好啊」。', '（转过身去）']) {
    assert.equal(shown(quoted), quoted);
  }
  assert.equal(shown('她走了。', 'narration'), '她走了。');
});

test('long text is cut into pages at marks, losing nothing and breaking no character', () => {
  for (const [text, max, expected] of [
    ['', 5, ['']],
    ['第一段话很长很长，第二段话也很长很长。', 12, ['第一段话很长很长，', '第二段话也很长很长。']],
    ['嗯，今天天气真好。', 4, ['嗯，', '今天天气', '真好。']],
    ['今天天气真好。', 6, ['今天天气真', '好。']],
    ['今天天气真好。……', 7, ['今天天气真', '好。……']],
    ['我知道，……但是我做不到。', 4, ['我知道，', '……但是', '我做不', '到。']],
    ['欢迎👨‍👩‍👧‍👦！东京🇯🇵。cafe\u0301好', 5],
    ['   多余的空格   \n\n以及换行。\t制表符也保留。', 8],
    ['ねえねえ、聞いてよ〜もう本当だよ！', 8, ['ねえねえ、', '聞いてよ〜', 'もう本当だよ！']],
    ['あのね〜〜〜、今日はね〜', 6],
    ['这是一串完全没有任何标点符号的极其漫长的一长串文本内容', 8],
  ]) {
    const pages = paginate(text, within(max));
    if (expected) assert.deepEqual(pages, expected);
    assert.equal(pages.join(''), text);
    assert.ok(pages.every(within(max)), JSON.stringify(pages));
    assert.ok(!text || pages.every(p => /[^〜、。！…\s]/u.test(p)), `a page of only marks: ${JSON.stringify(pages)}`);
  }
});

test('a subtitle is shared out over the pages of its line at marks, never as a page of only marks', () => {
  for (const [text, count, expected] of [
    ['', 3, ['', '', '']],
    ['……嗯。', 3, ['……嗯。', '', '']],
    ['什么？！好。', 3, ['什么？！', '好。', '']],
    ['那个，……没事。', 3, ['那个，', '……没事。', '']],
    ['他说：「真的吗？」我点了点头。', 2, ['他说：「真的吗？」', '我点了点头。']],
  ]) assert.deepEqual(pairSubtitle(text, count, within(36)), expected);
  const ja = '昨日は駅前のあのカフェで午後ずっと座ってあなたが言ったあの言葉の意味を考えていたの。でも分からなくて、気づいたら暗くなってた。';
  for (const text of [ja, 'きょうはとてもたのしかったねまたあそぼう']) {
    const pages = pairToFit(text, 4, within(38));
    assert.deepEqual([pages.length, pages.join('')], [4, text]);
    assert.ok(pages.every(within(38)), JSON.stringify(pages));
  }
});

test('both languages turn their pages together and each fits its box', () => {
  const together = pagesOf({ index: 0, zh: '那个啊，今天啊，能和你一起去看烟花，真的好开心！',
    ja: 'あのね、今日はね、あなたと一緒に花火を見に行けて、本当にすっごく楽しかったんだよ！' }, { primary: 27, subtitle: 35 });
  assert.deepEqual(together, [
    ['「那个啊，今天啊，能和你一起去看烟花，」', '「あのね、今日はね、あなたと一緒に花火を見に行けて、」'],
    ['「真的好开心！」', '「本当にすっごく楽しかったんだよ！」'],
  ]);
  const zh = '我昨天在车站前面那家咖啡店里坐了整整一个下午，一直在想你说过的那句话到底是什么意思，想来想去也想不明白，结果不知不觉天就黑了。';
  const ja = '昨日は駅前のあのカフェで午後ずっと座ってあなたが言ったあの言葉の意味を考えていたの。でも分からなくて、気づいたら暗くなってた。';
  const rows = pagesOf({ index: 0, zh, ja }, { primary: 32, subtitle: 40 });
  assert.equal(rows.length, 3);
  const whole = [0, 1].map(side => rows.map(row => row[side].slice(1, -1)).join(''));
  assert.deepEqual(whole, [zh, ja]);
  assert.ok(rows.every(row => within(32)(row[0]) && within(40)(row[1])), JSON.stringify(rows));
  const aside = '（她把脸埋进围巾里，耳朵红得像要滴血一样，过了好一会儿才小声开口）笨蛋。';
  const short = pagesOf({ index: 0, zh: aside, ja: '……バカ。' }, { primary: 31 });
  assert.deepEqual(short.map(row => row[1]), ['「……バカ。」', '']);
  const run = 'だって私はずっと前から「好きだよ」って言いたかったんだもん';
  const cut = pagesOf({ index: 0, ja: run, zh: '' }, { primary: 12, settings: { primary: 'ja', subtitle: 'none' } });
  assert.ok(cut.length > 1 && cut.every(row => !row[0].includes('「」')), JSON.stringify(cut));
  const quoted = pagesOf({ index: 0, zh: '', ja: '「第一页内容，第二页内容。」' }, { primary: 10, subtitle: 10 });
  assert.deepEqual(quoted.map(row => row[0]), ['「第一页内容，」', '「第二页内容。」']);
});

test('dots and a quiet note tell what is being waited for', () => {
  const h = box(), note = () => (h.hidden('.adv-wait-hint') ? '' : h.q('.adv-wait-hint').textContent);
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' });
  h.tb.retrying();
  h.tb.thinking(true);
  assert.deepEqual([h.hidden('.adv-thinking-dots'), note(), h.q('.adv-name-text').textContent], [false, '', '菲莉']);
  h.tb.retrying();
  assert.match(note(), /自动重试/);
  h.tb.thinking(false);
  h.tb.activate({ index: 0, zh: '你好。', ja: '' });
  h.tb.waitingForAudio(true);
  assert.match(note(), /语音还在准备/);
  h.tb.reveal('你好。', page(0, 1));
  assert.deepEqual([h.hidden('.adv-thinking-dots'), note()], [true, '']);
});

test('Enter sends and Shift+Enter does not; an Enter that picks a Chinese candidate never sends', () => {
  const h = box({ settings: { playerName: '勇者' } });
  h.tb.enterInput({ canSend: true });
  assert.equal(h.q('.adv-name-text').textContent, '勇者');
  h.textarea.dispatchEvent({ type: 'compositionstart' });
  h.write('ceshi');
  h.key('Enter', { isComposing: true, keyCode: 229 });
  h.write('测试');
  h.textarea.dispatchEvent({ type: 'compositionend' });
  h.key('Enter', { keyCode: 229 });
  h.key('Enter', { keyCode: 13 });
  assert.deepEqual(h.sent, []);
  h.clock.tick(0);
  assert.equal(h.key('Enter', { shiftKey: true }), false);
  assert.deepEqual(h.sent, []);
  assert.equal(h.key('Enter'), true, 'no newline is left behind');
  assert.deepEqual([h.sent, h.textarea.value], [['测试'], '']);
  // Picking the word with the mouse ends the composition without a key; the button must send at once.
  h.textarea.dispatchEvent({ type: 'compositionstart' });
  h.write('你好世界');
  h.textarea.dispatchEvent({ type: 'compositionend' });
  h.click('.adv-player-send-btn');
  assert.deepEqual(h.sent, ['测试', '你好世界']);
  h.tb.destroy();
  assert.equal(h.clock.timers.size, 0);
});

test('a key still held from reading on neither sends nor types when the input box opens', () => {
  const h = box();
  h.tb.enterInput({ canSend: true });
  h.write('还没想好');
  assert.deepEqual([h.key('Enter', { repeat: true }), h.key(' ', { repeat: true }), h.sent], [true, true, []]);
  h.key('a');
  assert.equal(h.key('a', { repeat: true }), false, 'a key first pressed in the box repeats as usual');
  h.textarea.dispatchEvent({ type: 'keyup', key: 'Enter', code: 'Enter' });
  h.key('Enter');
  assert.deepEqual(h.sent, ['还没想好']);
});

test('words sent while a reply is on its way go out by themselves once it is done', () => {
  let followOn = true;
  const h = box({ canFollowOn: () => followOn });
  const queue = text => {
    h.write(text);
    h.tb.setCanSend(false);
    h.key('Enter');
  };
  const finish = () => {
    h.tb.setCanSend(true);
    h.clock.tick(0);
  };
  h.tb.enterInput({ canSend: false });
  assert.equal(h.sendBtn.disabled, true, 'nothing to send yet');
  h.write('还有一件事');
  h.tb.setCanSend(false);
  assert.equal(h.sendBtn.disabled, false, 'a phone has only this button');
  h.click('.adv-player-send-btn');
  assert.deepEqual([h.sent, h.notices.length, h.textarea.value], [[], 1, '还有一件事']);
  assert.ok(h.sendBtn.classList.contains('is-queued'));
  finish();
  assert.deepEqual([h.sent, h.textarea.value], [['还有一件事'], '']);
  queue('写错了');
  h.write('改一改');
  finish();
  queue('这个聊天的话');
  h.tb.setDraft('别的聊天的话');
  finish();
  queue('接着说');
  followOn = false;
  finish();
  assert.deepEqual([h.sent.length, h.textarea.value], [1, '接着说'], 'nor edited, for another chat or after a failure');
});

test('while the last voices are made the box says so and keeps the draft', () => {
  const h = box(), normal = h.textarea.placeholder;
  h.tb.enterInput({ canSend: false, voicePending: true });
  assert.match(h.textarea.placeholder, /语音还在准备/);
  h.write('先写好的下一句');
  h.tb.enterInput({ canSend: true, voicePending: true });
  h.tb.setCanSend(true);
  assert.match(h.textarea.placeholder, /跳过剩余语音/);
  h.tb.setCanSend(true, { voicePending: false });
  assert.deepEqual([h.textarea.placeholder, h.textarea.value], [normal, '先写好的下一句']);
  assert.match(normal, /Shift\+Enter/);
  const touch = box({ matchMedia: () => ({ matches: true }) });
  assert.doesNotMatch(touch.textarea.placeholder, /Enter/);
});

test('silence, ideas and the microphone leave the draft alone, and send only when a line could be sent', () => {
  const actions = [];
  const h = box({ onIdeas: () => actions.push('ideas'), onAction: action => action === 'mic' && actions.push(action) });
  h.write('写到一半');
  for (const canSend of [true, false]) {
    h.tb.setCanSend(canSend);
    for (const button of ['silent', 'ideas']) h.click(`.adv-player-${button}-btn`);
  }
  h.tb.micButton.dispatchEvent({ type: 'click', stopPropagation() {} });
  assert.deepEqual([h.sent, actions, h.textarea.value], [['……'], ['ideas', 'mic'], '写到一半']);
});

test('pasting past 4000 characters tells the player the rest was cut', () => {
  const h = box();
  for (const [text, selected, told] of [['字'.repeat(3996), 0, 0], ['字'.repeat(4000), 4, 0], ['😀'.repeat(1999), 0, 1]]) {
    Object.assign(h.textarea, { value: '前面写的', selectionStart: 4 - selected, selectionEnd: 4 });
    h.textarea.dispatchEvent({ type: 'paste', clipboardData: { getData: () => text } });
    h.textarea.dispatchEvent({ type: 'input', inputType: 'insertFromPaste' });
    assert.equal(h.notices.length, told);
  }
  assert.match(h.notices[0], /4000/);
});

test('the input box shows the line it answers, but not one still waiting for its voice', () => {
  const h = box({ getLastLine: () => ({ line: { zh: '早点休息吧。', ja: '早く休んで。' }, speaker: '栞' }) });
  const recall = () => (h.hidden('.adv-name-recall') ? null : h.q('.adv-name-recall').textContent);
  h.tb.enterInput({ canSend: true });
  assert.equal(recall(), '栞：早点休息吧。');
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' });
  h.tb.activate({ index: 0, zh: '还没念出来。' });
  h.tb.prepareInput();
  assert.equal(recall(), null);
  h.tb.releaseInput();
  h.tb.reveal('还没念出来。', page(0, 1));
  h.tb.prepareInput();
  assert.equal(recall(), '菲莉：还没念出来。');
});

test('an error covers the input, hands the keyboard to the stage, and is gone when writing again', () => {
  const stage = doc.createElement('div');
  stage.className = 'adv-stage';
  doc.body.appendChild(stage);
  const tb = createTextbox(stage, { clock: fakeClock(), getSettings: () => ({}) });
  const seen = () => [doc.activeElement, stage.querySelector('.adv-error-message').textContent];
  tb.prepareInput({ canSend: true });
  let again = 0;
  tb.showError({ message: '网络错误，请稍后重试', actions: [{ label: '重新发送', run: () => { again += 1; } }] });
  stage.querySelector('.adv-error-btn').click();
  assert.equal(again, 1);
  assert.deepEqual(seen(), [stage, '网络错误，请稍后重试']);
  tb.inputElement.focus();
  assert.equal(doc.activeElement, stage);
  tb.prepareInput({ canSend: true });
  assert.deepEqual(seen(), [tb.inputElement, '']);
});
