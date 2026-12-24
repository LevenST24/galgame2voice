import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fakeDocument, fakeClock } from './helpers/adv_dom.mjs';
import { createTextbox } from '../frontend/src/adv/textbox.js';
import { splitGraphemes } from '../frontend/src/adv/graphemes.js';

const doc = fakeDocument();
globalThis.document = doc;

// A textbox with its own container; `settings` may be an object or a getter.
function box(options = {}) {
  const container = doc.createElement('div'), sent = [], clock = options.clock || fakeClock();
  const { settings = {}, ...rest } = options;
  const tb = createTextbox(container, { clock, getSettings: typeof settings === 'function' ? settings : () => settings,
    onSend: text => { sent.push(text); return true; }, ...rest });
  const q = selector => container.querySelector(selector);
  return { tb, clock, sent, q, primary: q('.adv-primary-text'), sub: q('.adv-subtitle-text'),
    textarea: q('.adv-player-textarea'), sendBtn: q('.adv-player-send-btn'),
    hidden: selector => q(selector).classList.contains('is-hidden') };
}
const enterKey = (textarea, extra = {}) => {
  let prevented = false;
  textarea.dispatchEvent({ type: 'keydown', key: 'Enter', shiftKey: false, ...extra, preventDefault() { prevented = true; } });
  return prevented;
};
const page = (pageIndex, pageCount) => ({ durationMs: 0, pageIndex, pageCount });

test('textbox: progressive reveal with fake clock, completeReveal shows everything immediately', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'ja', reducedMotion: false } });
  h.tb.activate({ index: 0, zh: '你好，世界！', ja: 'こんにちは、世界！', speaker: '菲莉' });
  // '「你好，世界！」' is 8 graphemes, so 80ms is 10ms each and the first shows at once.
  h.tb.reveal('你好，世界！', { durationMs: 80, pageIndex: 0, pageCount: 1 });
  assert.equal(h.primary.textContent, '「');
  h.clock.tick(10); assert.equal(h.primary.textContent, '「你');
  h.clock.tick(10); assert.equal(h.primary.textContent, '「你好');
  h.tb.completeReveal(); assert.equal(h.primary.textContent, '「你好，世界！」');
});

test('textbox: reduced motion makes reveal instant', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'none', reducedMotion: true } });
  h.tb.activate({ index: 0, zh: '即时显示。', speaker: '菲莉' });
  h.tb.reveal('即时显示。', { durationMs: 200, pageIndex: 0, pageCount: 1 });
  assert.equal(h.primary.textContent, '「即时显示。」');
  assert.equal(h.clock.timers.size, 0);
});

test('textbox: thinking indicator shows character name and dots, hides on thinking(false)', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'ja' } });
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' }); h.tb.thinking(true);
  assert.equal(h.hidden('.adv-thinking-dots'), false);
  assert.equal(h.q('.adv-name-text').textContent, '菲莉');
  h.tb.thinking(false); assert.equal(h.hidden('.adv-thinking-dots'), true);
});

test('textbox: a voice wait shows the dots, not a sentence, and a separate quiet note', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'ja' } });
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' });
  h.tb.activate({ index: 0, zh: '你好。', ja: 'こんにちは。' });
  h.tb.waitingForAudio(true);
  assert.equal(h.q('.adv-thinking-dots').textContent, '……');
  assert.deepEqual([h.hidden('.adv-thinking-dots'), h.hidden('.adv-wait-hint')], [false, false]);
  h.tb.reveal('你好。');
  assert.deepEqual([h.hidden('.adv-thinking-dots'), h.hidden('.adv-wait-hint')], [true, true]);
  h.tb.thinking(true);
  assert.equal(h.hidden('.adv-wait-hint'), true, 'the note is only for a voice wait');
});

test('textbox: a retry note shows only while the reply is still awaited, and a later voice wait has its own words', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'ja' } });
  h.tb.retrying();
  assert.equal(h.hidden('.adv-wait-hint'), true, 'nothing is being waited for');
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' }); h.tb.thinking(true);
  h.tb.retrying();
  assert.equal(h.hidden('.adv-wait-hint'), false);
  assert.match(h.q('.adv-wait-hint').textContent, /自动重试/);
  h.tb.thinking(false);
  h.tb.activate({ index: 0, zh: '你好。', ja: 'こんにちは。' });
  h.tb.waitingForAudio(true);
  assert.match(h.q('.adv-wait-hint').textContent, /语音还在准备/);
});

test('textbox: player input behavior (Enter sends, Shift+Enter newline, IME guards, canSend disabled)', () => {
  const h = box({ settings: { playerName: '勇者' }, onAction() {} });
  const { textarea, sent } = h;
  h.tb.enterInput({ canSend: false });
  assert.equal(h.q('.adv-name-text').textContent, '勇者');
  assert.equal(h.hidden('.adv-face-slot'), true);
  assert.equal(h.sendBtn.disabled, true);
  textarea.value = '测试回答'; enterKey(textarea);
  assert.equal(sent.length, 0, 'Should not send when canSend is false');
  h.tb.enterInput({ canSend: true });
  assert.equal(h.sendBtn.disabled, false);
  textarea.value = 'ceshi';
  textarea.dispatchEvent({ type: 'compositionstart' });
  enterKey(textarea, { keyCode: 229, isComposing: true });
  assert.equal(sent.length, 0, 'IME composition Enter must not send');
  textarea.dispatchEvent({ type: 'compositionend' });
  enterKey(textarea, { keyCode: 229 });
  assert.equal(sent.length, 0, 'Enter committing candidate must not send');
  textarea.dispatchEvent({ type: 'keyup' });
  textarea.value = '第一行\n第二行';
  assert.equal(enterKey(textarea, { shiftKey: true }), false, 'Shift+Enter should not preventDefault');
  assert.equal(sent.length, 0, 'Shift+Enter must not send');
  textarea.value = '正式回复！'; enterKey(textarea);
  assert.deepEqual(sent, ['正式回复！']);
  assert.equal(textarea.value, '', 'Textarea should be cleared after send');
});

test('textbox: Send click right after compositionend sends without a keyup', () => {
  const h = box();
  h.tb.enterInput({ canSend: true });
  // Picking a candidate with the mouse, or clicking Send mid-composition, ends the composition with no keyup.
  h.textarea.dispatchEvent({ type: 'compositionstart' });
  h.textarea.value = '你好世界';
  h.textarea.dispatchEvent({ type: 'compositionend' });
  h.sendBtn.dispatchEvent({ type: 'click', stopPropagation() {} });
  assert.deepEqual(h.sent, ['你好世界']);
  assert.equal(h.textarea.value, '');
  assert.equal(h.clock.timers.size, 0);
});

test('textbox: Enter one task after compositionend sends and blocks the newline', () => {
  const h = box();
  h.tb.enterInput({ canSend: true });
  const enter = () => enterKey(h.textarea, { keyCode: 13, isComposing: false });
  h.textarea.dispatchEvent({ type: 'compositionstart' });
  h.textarea.value = '你好';
  h.textarea.dispatchEvent({ type: 'compositionend' });
  enter();
  assert.deepEqual(h.sent, [], 'an Enter in the same task as compositionend only commits the candidate');
  h.clock.tick(0);
  assert.equal(enter(), true, 'the next Enter must not insert a newline');
  assert.deepEqual(h.sent, ['你好']);
  h.textarea.dispatchEvent({ type: 'compositionend' });
  h.tb.destroy();
  assert.equal(h.clock.timers.size, 0);
});

test('textbox: aria-live region announces full text exactly once on activate', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'ja' } });
  h.tb.setSpeaker({ name: '艾尔', mode: 'character' });
  h.tb.activate({ index: 0, zh: '第一句很长的台词内容。', ja: '一言目。', speaker: '艾尔' });
  const live = h.q('.adv-live-region'), full = '艾尔：第一句很长的台词内容。';
  assert.equal(live.textContent, full);
  // Neither a typewriter character nor a page reveal changes the announcement.
  h.tb.reveal('第一句', page(0, 2)); assert.equal(live.textContent, full);
  h.tb.reveal('很长的台词内容。', page(1, 2)); assert.equal(live.textContent, full);
});

test('textbox: language swap reflows current page without mutating line', () => {
  let current = { primary: 'zh', subtitle: 'ja' };
  const h = box({ settings: () => current, onAction: (act, data) => { if (act === 'swap_languages') current = { ...current, ...data }; } });
  const line = { index: 0, zh: '中文你好', ja: 'こんにちは日本語' };
  h.tb.activate(line); h.tb.reveal('中文你好', page(0, 1));
  assert.deepEqual([h.primary.textContent, h.sub.textContent], ['「中文你好」', '「こんにちは日本語」']);
  h.tb.swapLanguages();
  assert.deepEqual([h.primary.textContent, h.sub.textContent], ['「こんにちは日本語」', '「中文你好」']);
  assert.deepEqual([line.zh, line.ja], ['中文你好', 'こんにちは日本語'], 'the stored line is never mutated');
});

test('textbox: live prefers-reduced-motion change immediately completes active typewriter', () => {
  const original = globalThis.matchMedia, listeners = [];
  let matches = false;
  globalThis.matchMedia = () => ({ get matches() { return matches; },
    addEventListener(event, fn) { if (event === 'change') listeners.push(fn); },
    removeEventListener(event, fn) { const i = listeners.indexOf(fn); if (i !== -1) listeners.splice(i, 1); } });
  try {
    const h = box({ settings: { primary: 'zh', subtitle: 'ja' } });
    h.tb.activate({ index: 0, zh: '测试动态切换打字机完成。', speaker: '艾尔' });
    h.tb.reveal('测试动态切换打字机完成。', { durationMs: 200, pageIndex: 0, pageCount: 1 });
    assert.notEqual(h.primary.textContent, '「测试动态切换打字机完成。」');
    matches = true; for (const fn of [...listeners]) fn({ matches });
    assert.equal(h.primary.textContent, '「测试动态切换打字机完成。」', 'finishes without waiting for the clock');
  } finally { globalThis.matchMedia = original; }
});

test('textbox: multi-page quotation wrapping does not double-wrap on split pages', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'none' } });
  h.tb.activate({ index: 0, zh: '「第一页内容，第二页内容。」', speaker: '艾尔' });
  h.tb.reveal('「第一页内容，', page(0, 2));
  assert.equal(h.primary.textContent, '「第一页内容，」', 'Page 0 should have single closing quote, no double opening quote');
  h.tb.reveal('第二页内容。」', page(1, 2));
  assert.equal(h.primary.textContent, '「第二页内容。」', 'Page 1 should have single opening quote, no double closing quote');
});

test('textbox: paginate computes max page count for bilingual lines and respects box bounds', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'ja' }, fits: text => text.length <= 30, fitsSubtitle: text => text.length <= 35 });
  // zh fits one page (26 chars), ja needs two (41 chars).
  const line = { index: 0, zh: '你好！欢迎来到视觉小说 ADV 文本框与舞台组件预览。',
    ja: 'こんにちは！ADVテキストボックスとステージコンポーネントのプレビューへようこそ。', speaker: '菲莉' };
  const pages = h.tb.paginate(line, line.zh);
  assert.equal(pages.length, 2, 'Should paginate to max of primary and subtitle (2 pages)');
  assert.equal(pages.join(''), line.zh, 'Primary text losslessness preserved');
  assert.ok(pages[0].endsWith('！'), 'Primary breaks at punctuation');
  h.tb.activate(line); h.tb.reveal(pages[0], page(0, pages.length));
  assert.deepEqual([h.primary.textContent, h.sub.textContent], ['「你好！」', '「こんにちは！」']);
});

test('textbox: activating the next line clears the previous line until its own text is revealed', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'ja', reducedMotion: true } });
  h.tb.activate({ index: 0, zh: '第一句。', ja: '一つ目。', speaker: '菲莉' });
  h.tb.reveal('第一句。', page(0, 1));
  assert.deepEqual([h.primary.textContent, h.sub.textContent], ['「第一句。」', '「一つ目。」']);
  // The line player may hold the next line until its voice starts.
  h.tb.activate({ index: 1, zh: '第二句。', ja: '二つ目。', speaker: '菲莉' });
  assert.deepEqual([h.primary.textContent, h.sub.textContent], ['', '']);
});

test('textbox: prepareInput clears errors and hides the click-wait glyph', () => {
  const h = box({ settings: { playerName: '勇者' } });
  h.tb.showError({ message: '网络错误，请稍后重试' });
  assert.equal(h.hidden('.adv-error-wrap'), false);
  assert.equal(h.q('.adv-error-message').textContent, '网络错误，请稍后重试');
  h.tb.glyph(true); assert.equal(h.hidden('.adv-click-glyph'), false);
  h.tb.prepareInput({ canSend: true });
  assert.equal(h.hidden('.adv-click-glyph'), true);
  assert.equal(h.hidden('.adv-error-wrap'), true);
  assert.equal(h.q('.adv-error-message').textContent, '');
});

test('graphemes: splitGraphemes splits correctly and caches Intl.Segmenter instance', () => {
  const clusters = splitGraphemes('你好世界👨‍👩‍👧‍👦！');
  assert.ok(clusters.length > 0);
  assert.equal(clusters.join(''), '你好世界👨‍👩‍👧‍👦！');
  assert.equal(splitGraphemes('第二句台词').join(''), '第二句台词');
  const NativeSegmenter = Intl.Segmenter;
  let created = 0;
  Intl.Segmenter = class extends NativeSegmenter { constructor(...args) { super(...args); created++; } };
  try { splitGraphemes('第三句'); splitGraphemes('第四句'); } finally { Intl.Segmenter = NativeSegmenter; }
  assert.equal(created, 0);
});

test('textbox: long Japanese line pagination strictly confines every page within single-line bounds without clipping or wrapping', () => {
  const h = box({ settings: { primary: 'zh', subtitle: 'ja' }, fits: text => text.length <= 32, fitsSubtitle: text => text.length <= 37 });
  const line = { index: 1, speaker: '菲莉', mode: 'character',
    zh: '在漫长的黄昏里，夕阳的余晖悄悄穿透了活动室的窗棂，将整个房间染成一片温柔的淡金与青蓝交融之色；这正是我们在此相遇的初衷，无论前路多么漫长，故事也一定会继续向前延伸。',
    ja: '長い夕暮れの中、茜色の光がゆっくりと部室の窓を染め上げ、淡い黄金色と青が溶け合う世界が広がっていく。これが私たちの物語の始まりであり、どこまでも続いていく未来への約束なのだ。' };
  const pages = h.tb.paginate(line, line.zh);
  assert.ok(pages.length >= 3, `Expected at least 3 pages, got ${pages.length}`);
  assert.equal(pages.join(''), line.zh, 'Primary text losslessness preserved');
  h.tb.activate(line);
  pages.forEach((text, p) => {
    h.tb.reveal(text, page(p, pages.length));
    assert.ok(text.length <= 32, `Primary page ${p} exceeds 32 chars: ${text}`);
    assert.ok(h.primary.textContent.length > 0, `Primary page ${p} should not be empty`);
    assert.ok(h.sub.textContent.length > 0, `Subtitle page ${p} should not be empty`);
    assert.ok(h.sub.textContent.startsWith('「') && h.sub.textContent.endsWith('」'), 'Subtitle wrapped in quotes');
  });
});

test('textbox: the voice tail lets the player write, says why send waits, and keeps the draft', () => {
  const h = box(), { textarea, sendBtn, sent } = h, normal = textarea.placeholder, waiting = '语音还在准备，可以先写下一句';
  h.tb.enterInput({ canSend: false, voicePending: true });
  assert.equal(sendBtn.disabled, true);
  assert.equal(textarea.placeholder, waiting);
  h.tb.setCanSend(false);
  assert.equal(textarea.placeholder, waiting, 'the app re-syncing controls keeps the note');
  textarea.value = '先写好的下一句'; enterKey(textarea);
  assert.deepEqual(sent, []);
  h.tb.enterInput({ canSend: true });
  assert.equal(sendBtn.disabled, false);
  assert.equal(textarea.placeholder, normal);
  assert.equal(textarea.value, '先写好的下一句', 'settling does not clear the draft');
  enterKey(textarea); assert.deepEqual(sent, ['先写好的下一句']);
});

test('textbox: interruptible voice tail enables immediate send, keeps skip-voice hint across syncControls, and resets on settle', () => {
  const h = box(), { textarea, sendBtn, sent } = h, normal = textarea.placeholder;
  const interruptHint = '语音还在准备，可直接发送下一句（发送将跳过剩余语音）';
  h.tb.enterInput({ canSend: true, voicePending: true });
  assert.equal(sendBtn.disabled, false);
  assert.equal(textarea.placeholder, interruptHint);
  assert.equal(sendBtn.title, '发送并跳过剩余语音 (Enter)');
  h.tb.setCanSend(true);
  assert.equal(textarea.placeholder, interruptHint, 'plain setCanSend(true) keeps voicePending hint');
  textarea.value = '直接跳过尾句'; enterKey(textarea);
  assert.deepEqual(sent, ['直接跳过尾句']);
  h.tb.enterInput({ canSend: true, voicePending: true });
  h.tb.setCanSend(true, { voicePending: false });
  assert.equal(textarea.placeholder, normal);
  assert.equal(sendBtn.title, '发送 (Enter)');
});

test('textbox: re-paired subtitle pages still fit the box', () => {
  const fitsSubtitle = text => [...text].length <= 38;
  const h = box({ settings: { primary: 'zh', subtitle: 'ja' }, fits: text => [...text].length <= 30, fitsSubtitle });
  const line = { index: 0, speaker: '菲莉',
    zh: '我昨天在车站前面那家咖啡店里坐了整整一个下午，一直在想你说过的那句话到底是什么意思，想来想去也想不明白，结果不知不觉天就黑了。',
    ja: '昨日は駅前のあのカフェで午後ずっと座ってあなたが言ったあの言葉の意味を考えていたの。でも分からなくて、気づいたら暗くなってた。' };
  const pages = h.tb.paginate(line, line.zh);
  assert.equal(pages.length, 3);
  h.tb.activate(line);
  const shown = pages.map((text, p) => { h.tb.reveal(text, page(p, pages.length)); return h.sub.textContent.replace(/^「|」$/g, ''); });
  assert.equal(shown.join(''), line.ja);
  for (const text of shown) assert.ok(fitsSubtitle(text), `subtitle page too long: ${text}`);
});

test('textbox: a short line paired with a two-page line never shows a page of only a mark', () => {
  const loneMark = /^「[。！？、，…]+」$/u;
  const show = (line) => {
    const container = doc.createElement('div');
    const tb = createTextbox(container, {
      getSettings: () => ({ primary: 'zh', subtitle: 'ja' }),
      fits: (text) => [...text].length <= 31,
      fitsSubtitle: (text) => [...text].length <= 36,
    });
    tb.setSpeaker({ name: '菲莉', mode: 'character' });
    const pages = tb.paginate(line, line.zh);
    tb.activate(line);
    const primaryEl = container.querySelector('.adv-primary-text');
    const subEl = container.querySelector('.adv-subtitle-text');
    return pages.map((page, pageIndex) => {
      tb.reveal(page, { durationMs: 0, pageIndex, pageCount: pages.length });
      return { primary: primaryEl.textContent, sub: subEl.classList.contains('is-hidden') ? '' : subEl.textContent };
    });
  };

  const zh = '（她把脸埋进围巾里，耳朵红得像要滴血一样，过了好一会儿才小声开口）笨蛋。';
  for (const ja of ['うん。', 'バカ。', 'ふん！']) {
    const rows = show({ index: 0, zh, ja });
    assert.equal(rows.length, 2);
    assert.deepEqual(rows.map(row => row.sub), [`「${ja}」`, ''], JSON.stringify(rows));
  }

  const rows = show({ index: 0, zh: '笨蛋。', ja: '（マフラーに顔をうずめて、耳まで真っ赤にしながら、しばらくしてから小さな声で）……バカ。' });
  assert.equal(rows.length, 2);
  for (const row of rows) assert.doesNotMatch(row.primary, loneMark, JSON.stringify(rows));
  assert.equal(rows[0].primary, '「笨蛋。」');
});

test('textbox: leading pauses and punctuation runs never leave a page of only marks', () => {
  const onlyMarks = /^「[。！？、，…—」』）]+」$/u;
  const show = (line) => {
    const container = doc.createElement('div');
    const tb = createTextbox(container, {
      getSettings: () => ({ primary: 'zh', subtitle: 'ja' }),
      fits: (text) => [...text].length <= 31,
      fitsSubtitle: (text) => [...text].length <= 36,
    });
    tb.setSpeaker({ name: '菲莉', mode: 'character' });
    const pages = tb.paginate(line, line.zh);
    tb.activate(line);
    const primaryEl = container.querySelector('.adv-primary-text');
    const subEl = container.querySelector('.adv-subtitle-text');
    return pages.map((page, pageIndex) => {
      tb.reveal(page, { durationMs: 0, pageIndex, pageCount: pages.length });
      return { primary: primaryEl.textContent, sub: subEl.classList.contains('is-hidden') ? '' : subEl.textContent };
    });
  };

  const zhTwoPages = '（她把脸埋进围巾里，耳朵红得像要滴血一样，过了好一会儿才小声开口）笨蛋。';
  const rows1 = show({ index: 0, zh: zhTwoPages, ja: '……バカ。' });
  assert.equal(rows1.length, 2);
  assert.deepEqual(rows1.map(row => row.sub), ['「……バカ。」', ''], JSON.stringify(rows1));

  const zhThreePages = '（她把脸埋进围巾里，耳朵红得像要滴血一样，低着头犹豫了好久好久，才终于鼓起勇气轻轻拉住你的袖子）……那、那个……其实我一直想问你一件事。';
  const rows2 = show({ index: 1, zh: zhThreePages, ja: 'えっ……うそ。' });
  assert.equal(rows2.length, 3);
  for (const row of rows2) {
    assert.doesNotMatch(row.primary, onlyMarks, JSON.stringify(rows2));
    assert.doesNotMatch(row.sub, onlyMarks, JSON.stringify(rows2));
  }
  assert.deepEqual(rows2.map(row => row.sub), ['「えっ……」', '「うそ。」', ''], JSON.stringify(rows2));
});

test('textbox: pasting past the 4000-character limit tells the player the rest was cut', () => {
  const container = doc.createElement('div');
  const notices = [];
  createTextbox(container, {
    getSettings: () => ({ primary: 'zh', subtitle: 'ja' }),
    onNotice: message => notices.push(message),
  });
  const textarea = container.querySelector('.adv-player-textarea');
  assert.equal(textarea.maxLength, 4000);
  const paste = text => textarea.dispatchEvent({
    type: 'paste',
    clipboardData: { getData: type => (type === 'text/plain' || type === 'text' ? text : '') },
  });

  textarea.value = '前面写的';
  textarea.selectionStart = textarea.selectionEnd = 4;
  paste('字'.repeat(3996));
  assert.deepEqual(notices, [], 'a paste that fits exactly stays quiet');

  // Selected text is replaced, so it frees room.
  textarea.selectionStart = 0;
  textarea.selectionEnd = 4;
  paste('字'.repeat(4000));
  assert.deepEqual(notices, []);

  textarea.selectionStart = textarea.selectionEnd = 4;
  paste('😀'.repeat(1999));
  textarea.value = '前面写的' + '😀'.repeat(1998);
  textarea.dispatchEvent({ type: 'input', inputType: 'insertFromPaste' });
  assert.equal(notices.length, 1, 'emoji count as two UTF-16 units, as the browser counts them');
  assert.match(notices[0], /4000/);
  assert.match(notices[0], /粘贴/);
});

test('textbox: a key held since before the input box opened neither sends nor types there', () => {
  const h = box({ onAction() {} });
  const { textarea, sent } = h;
  h.tb.enterInput({ canSend: true });
  textarea.value = '还没想好要不要发';
  // Enter held on the stage to rush through the lines keeps repeating into the box.
  assert.equal(enterKey(textarea, { code: 'Enter', repeat: true }), true);
  assert.deepEqual(sent, [], 'a carried-over repeat must not send the draft');
  assert.equal(enterKey(textarea, { key: ' ', code: 'Space', repeat: true }), true, 'nor type spaces');
  textarea.dispatchEvent({ type: 'keyup', key: ' ', code: 'Space' });
  // A key pressed in the box behaves as usual, held or not.
  assert.equal(enterKey(textarea, { key: 'a', code: 'KeyA' }), false);
  assert.equal(enterKey(textarea, { key: 'a', code: 'KeyA', repeat: true }), false);
  textarea.dispatchEvent({ type: 'keyup', key: 'Enter', code: 'Enter' });
  assert.equal(enterKey(textarea, { code: 'Enter' }), true);
  assert.deepEqual(sent, ['还没想好要不要发']);
});

test('textbox: the silent button lets the character speak and keeps a half-written line', () => {
  const h = box();
  const silent = h.q('.adv-player-silent-btn');
  h.tb.setCanSend(true);
  h.textarea.value = '写到一半';
  silent.dispatchEvent({ type: 'click', stopPropagation() {} });
  assert.deepEqual(h.sent, ['……']);
  assert.equal(h.textarea.value, '写到一半');
  h.tb.setCanSend(false);
  assert.equal(silent.disabled, true);
  silent.dispatchEvent({ type: 'click', stopPropagation() {} });
  assert.equal(h.sent.length, 1, 'nothing is sent while a reply is on its way');
  assert.notEqual(h.tb.micButton, silent);
});

test('textbox: the ideas button asks only when a line could be sent', () => {
  let asked = 0;
  const h = box({ onIdeas: () => { asked += 1; } });
  const ideas = h.q('.adv-player-ideas-btn');
  for (const canSend of [true, false]) {
    h.tb.setCanSend(canSend);
    assert.equal(ideas.disabled, !canSend);
    ideas.dispatchEvent({ type: 'click', stopPropagation() {} });
  }
  assert.equal(asked, 1);
});

test('textbox: words sent while a reply is on its way go out by themselves once it is done', () => {
  const notices = [];
  let followOn = true;
  const h = box({ onNotice: text => notices.push(text), canFollowOn: () => followOn });
  const type = text => { h.textarea.value = text; h.textarea.dispatchEvent({ type: 'input' }); h.tb.setCanSend(false); };
  const finish = () => { h.tb.setCanSend(true); h.clock.tick(0); };
  h.tb.enterInput({ canSend: false });
  assert.equal(h.sendBtn.disabled, true, 'nothing to send yet');
  type('还有一件事');
  assert.equal(h.sendBtn.disabled, false, 'a phone has only this button');
  h.sendBtn.dispatchEvent({ type: 'click', stopPropagation() {} });
  enterKey(h.textarea);
  assert.deepEqual([h.sent, notices.length, h.textarea.value], [[], 1, '还有一件事']);
  assert.ok(h.sendBtn.classList.contains('is-queued'));
  finish();
  assert.deepEqual([h.sent, h.textarea.value], [['还有一件事'], '']);
  assert.equal(h.sendBtn.classList.contains('is-queued'), false);

  type('写错了'); enterKey(h.textarea); type('改一改'); finish();
  assert.equal(h.sent.length, 1, 'editing calls it off');
  type('接着说'); enterKey(h.textarea); followOn = false; finish();
  assert.deepEqual([h.sent.length, h.textarea.value], [1, '接着说'], 'a failed reply keeps the words in the box');
  followOn = true;
  type('这个聊天的话'); enterKey(h.textarea); h.tb.setDraft('别的聊天的话'); finish();
  assert.equal(h.sent.length, 1, 'another chat does not send them');
});

test('textbox: focus goes to the stage when an error hides the input, so shortcuts keep working', () => {
  const stage = doc.createElement('div'); stage.className = 'adv-stage'; doc.body.appendChild(stage);
  let stageFocus = 0; stage.focus = () => { stageFocus++; doc.activeElement = stage; };
  const container = doc.createElement('div'); stage.appendChild(container);
  const tb = createTextbox(container, { clock: fakeClock(), getSettings: () => ({}), onSend: () => true });
  tb.prepareInput({ canSend: true });
  assert.equal(doc.activeElement, tb.inputElement);
  tb.showError({ message: '对话已中断，未收到回复' });
  assert.equal(stageFocus, 1);
  // Opening the chat asks for the input, which the error is still covering.
  tb.inputElement.focus();
  assert.equal(stageFocus, 2);
  tb.prepareInput({ canSend: true });
  assert.equal(doc.activeElement, tb.inputElement);
  tb.destroy(); stage.remove();
});

test('textbox: the input box keeps the line it answers in the name row', () => {
  let last = { line: { zh: '那你早点休息吧。', ja: '早く休んでね。' }, speaker: '菲莉' };
  const h = box({ settings: { primary: 'zh', subtitle: 'ja' }, getLastLine: () => last });
  const recall = h.q('.adv-name-recall');
  h.tb.enterInput({ canSend: true });
  assert.equal(recall.textContent, '菲莉：那你早点休息吧。');
  assert.equal(h.hidden('.adv-name-recall'), false);
  last = null; h.tb.enterInput({ canSend: true });
  assert.equal(h.hidden('.adv-name-recall'), true);

  // Opened over a line: that line, but not one still waiting for its voice.
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' });
  h.tb.activate({ index: 0, zh: '还没念出来。' });
  h.tb.prepareInput(); assert.equal(h.hidden('.adv-name-recall'), true);
  h.tb.releaseInput();
  h.tb.reveal('还没念出来。', page(0, 1));
  h.tb.prepareInput(); assert.equal(recall.textContent, '菲莉：还没念出来。');
  assert.equal(h.hidden('.adv-name-recall'), false);
  h.tb.releaseInput(); assert.equal(h.hidden('.adv-name-recall'), true);
});

test('textbox: a chat nobody has spoken in offers to let the character begin', () => {
  let opener = '菲莉'; let last = null; const sent = [];
  const h = box({ getOpener: () => opener, getLastLine: () => last, onSend: (...args) => { sent.push(args); return true; } });
  h.tb.enterInput({ canSend: true });
  assert.equal(h.q('.adv-name-opener').textContent, '让菲莉先开口');
  assert.equal(h.hidden('.adv-name-opener'), false);
  h.q('.adv-name-opener').click();
  assert.deepEqual(sent, [['……', null]], 'the same as the 「…」 button');
  h.tb.setCanSend(false); h.q('.adv-name-opener').click();
  assert.equal(sent.length, 1, 'not while a reply is on its way');
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' });
  assert.equal(h.hidden('.adv-name-opener'), true);
  opener = ''; last = { line: { zh: '你来啦。' }, speaker: '菲莉' };
  h.tb.enterInput({ canSend: true });
  assert.equal(h.hidden('.adv-name-opener'), true);
});

test('the line above the input is read again once the character list has loaded', () => {
  let speaker = '角色';
  const h = box({ settings: { primary: 'zh', subtitle: 'ja' }, getLastLine: () => ({ line: { zh: '早点休息吧。', ja: '早く休んで。' }, speaker }) });
  h.tb.enterInput();
  speaker = '菲莉';
  h.tb.refreshSettings();
  assert.equal(h.q('.adv-name-recall').textContent, '菲莉：早点休息吧。');
});

test('textbox: the keyboard note is left out on touch screens', () => {
  const media = coarse => query => ({ matches: coarse && query === '(pointer: coarse)' });
  assert.equal(box({ matchMedia: media(true) }).textarea.placeholder, '请输入你的回答');
  assert.match(box({ matchMedia: media(false) }).textarea.placeholder, /Shift\+Enter/);
});
