import { SHORTCUTS } from '../frontend/src/adv/shortcut_list.js';
import assert from 'node:assert/strict';
import test from 'node:test';
import { countGraphemes } from '../frontend/src/adv/graphemes.js';
import { pairSubtitle, pairToFit, paginate } from '../frontend/src/adv/paginate.js';
import { createShortcuts, decide } from '../frontend/src/adv/shortcuts.js';
import { createTextbox } from '../frontend/src/adv/textbox.js';
import { fakeClock, fakeDocument } from './helpers/adv_dom.mjs';

const doc = fakeDocument();
globalThis.document = doc;

function box({ settings = {}, ...options } = {}) {
  const container = doc.createElement('div'), sent = [], notices = [], clock = fakeClock();
  const current = { primary: 'zh', subtitle: 'ja', ...settings };
  const tb = createTextbox(container, { clock, getSettings: () => current, onNotice: text => notices.push(text),
    onSend: text => Boolean(sent.push(text)),
    onAction: (action, data) => action === 'swap_languages' && Object.assign(current, data), ...options });
  const q = selector => container.querySelector(selector), textarea = q('.adv-player-textarea');
  return { tb, clock, sent, notices, q, textarea, sendBtn: q('.adv-player-send-btn'),
    hidden: selector => q(selector).classList.contains('is-hidden'),
    text: () => [q('.adv-primary-text').textContent, q('.adv-subtitle-text').textContent],
    // Returns true when the browser must not do anything with the key itself.
    key: (key, extra = {}) => !textarea.dispatchEvent({ type: 'keydown', key, code: key, ...extra }),
    write(text) {
      textarea.value = text;
      textarea.dispatchEvent({ type: 'input' });
    } };
}
const page = (pageIndex, pageCount, durationMs = 0) => ({ durationMs, pageIndex, pageCount });
const LONG = {
  zh: '我昨天在车站前面那家咖啡店里坐了整整一个下午，一直在想你说过的那句话到底是什么意思，想来想去也想不明白，结果不知不觉天就黑了。',
  ja: '昨日は駅前のあのカフェで午後ずっと座ってあなたが言ったあの言葉の意味を考えていたの。でも分からなくて、気づいたら暗くなってた。' };
const within = max => text => countGraphemes(text) <= max;

// What the player reads on each page of one line: [primary, subtitle].
function pagesOf(line, primary, subtitle, settings) {
  const h = box({ settings, fits: within(primary), fitsSubtitle: within(subtitle) });
  const pages = h.tb.paginate(line, line.zh || line.ja);
  h.tb.activate(line);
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
  assert.deepEqual([h.q('.adv-name-text').textContent, h.text()[0]], ['菲莉', '「']);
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
  assert.deepEqual([h.text()[0], h.clock.timers.size], ['「二つ目。」', 0]);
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
    ['你好', '「你好」'], ['（小声）你好', '「（小声）你好」'],
    ['我最讨厌的词就是「笨蛋」', '「我最讨厌的词就是「笨蛋」」'],
    ['他只说了"好"', '「他只说了"好"」'], ['说完了"。', '"说完了"。'],
    ['「还没说完', '「还没说完」'], ['说完了”。', '“说完了”。'],
  ]) assert.equal(shown(said), expected);
  for (const quoted of ['「你好呀」', '「等等！」「听我说！」', '"Wait!" "Listen!"', '「好啊」。', '（转过身去）']) {
    assert.equal(shown(quoted), quoted);
  }
  assert.equal(shown('她走了。', 'narration'), '她走了。');
});

test('long text is cut into pages at marks, losing nothing and breaking no character', () => {
  for (const [text, max, expected] of [
    ['', 5, ['']], ['嗯，今天天气真好。', 4, ['嗯，', '今天天气', '真好。']],
    ['第一段话很长很长，第二段话也很长很长。', 12, ['第一段话很长很长，', '第二段话也很长很长。']],
    ['今天天气真好。', 6, ['今天天气真', '好。']], ['今天天气真好。……', 7, ['今天天气真', '好。……']],
    ['我知道，……但是我做不到。', 4, ['我知道，', '……但是', '我做不', '到。']],
    ['欢迎👨‍👩‍👧‍👦！东京🇯🇵。cafe\u0301好', 5],
    ['   多余的空格   \n\n以及换行。\t制表符也保留。', 8],
    ['ねえねえ、聞いてよ〜もう本当だよ！', 8, ['ねえねえ、', '聞いてよ〜', 'もう本当だよ！']],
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
    ['', 3, ['', '', '']], ['……嗯。', 3, ['……嗯。', '', '']],
    ['什么？！好。', 3, ['什么？！', '好。', '']], ['那个，……没事。', 3, ['那个，', '……没事。', '']],
    ['他说：「真的吗？」我点了点头。', 2, ['他说：「真的吗？」', '我点了点头。']],
  ]) assert.deepEqual(pairSubtitle(text, count, within(36)), expected);
  for (const text of [LONG.ja, 'きょうはとてもたのしかったねまたあそぼう']) {
    const pages = pairToFit(text, 4, within(38));
    assert.deepEqual([pages.length, pages.join('')], [4, text]);
    assert.ok(pages.every(within(38)), JSON.stringify(pages));
  }
});

test('both languages turn their pages together and each fits its box', () => {
  const together = pagesOf({ zh: '那个啊，今天啊，能和你一起去看烟花，真的好开心！',
    ja: 'あのね、今日はね、あなたと一緒に花火を見に行けて、本当にすっごく楽しかったんだよ！' }, 27, 35);
  assert.deepEqual(together, [
    ['「那个啊，今天啊，能和你一起去看烟花，」', '「あのね、今日はね、あなたと一緒に花火を見に行けて、」'],
    ['「真的好开心！」', '「本当にすっごく楽しかったんだよ！」'],
  ]);
  const rows = pagesOf(LONG, 32, 40), whole = side => rows.map(row => row[side].slice(1, -1)).join('');
  assert.deepEqual([rows.length, whole(0), whole(1)], [3, LONG.zh, LONG.ja]);
  assert.ok(rows.every(row => within(32)(row[0]) && within(40)(row[1])), JSON.stringify(rows));
  const inner = { ja: 'だって私はずっと前から「好きだよ」って言いたかったんだもん', zh: '' };
  const cut = pagesOf(inner, 12, 36, { primary: 'ja', subtitle: 'none' });
  assert.ok(cut.length > 1 && cut.every(row => !row[0].includes('「」')), JSON.stringify(cut));
  const quoted = pagesOf({ zh: '', ja: '「第一页内容，第二页内容。」' }, 10, 10);
  assert.deepEqual(quoted.map(row => row[0]), ['「第一页内容，」', '「第二页内容。」']);
});

test('dots, a quiet note and the empty box tell what is being waited for, and a draft stays', () => {
  const h = box(), normal = h.textarea.placeholder;
  const hint = () => (h.hidden('.adv-wait-hint') ? '' : h.q('.adv-wait-hint').textContent);
  const seen = () => [h.hidden('.adv-thinking-dots'), hint()];
  h.tb.retrying();
  h.tb.thinking(true);
  assert.deepEqual(seen(), [false, '']);
  h.tb.retrying();
  assert.match(hint(), /自动重试/);
  h.tb.activate({ index: 0, zh: '你好。', ja: '' });
  h.tb.waitingForAudio(true);
  assert.match(hint(), /语音还在准备/);
  h.tb.reveal('你好。', page(0, 1));
  assert.deepEqual(seen(), [true, '']);
  h.write('先写好的下一句');
  for (const [canSend, said] of [[false, /先写下一句/], [true, /跳过剩余语音/]]) {
    h.tb.enterInput({ canSend, voicePending: true });
    h.tb.setCanSend(canSend);
    assert.match(h.textarea.placeholder, said);
  }
  h.tb.setCanSend(true, { voicePending: false });
  assert.deepEqual([h.textarea.placeholder, h.textarea.value], [normal, '先写好的下一句']);
  const phone = box({ matchMedia: () => ({ matches: true }) }).textarea.placeholder;
  assert.deepEqual([normal, phone].map(text => /Shift\+Enter/.test(text)), [true, false]);
});

test('Enter sends; Shift+Enter, a key held from reading on and picking a Chinese candidate do not', () => {
  let accepts = false;
  const sent = [], h = box({ settings: { playerName: '勇者' }, onSend: text => accepts && Boolean(sent.push(text)) });
  const compose = (keys, text) => {
    h.textarea.dispatchEvent({ type: 'compositionstart' });
    h.write(keys);
    h.key('Enter', { isComposing: true, keyCode: 229 });
    h.write(text);
    h.textarea.dispatchEvent({ type: 'compositionend' });
  };
  h.tb.enterInput({ canSend: true });
  assert.equal(h.q('.adv-name-text').textContent, '勇者');
  h.write('还没想好');
  assert.deepEqual([h.key('Enter', { repeat: true }), h.key(' ', { repeat: true })], [true, true]);
  h.key('a');
  assert.equal(h.key('a', { repeat: true }), false, 'a key first pressed in the box repeats as usual');
  h.key('Enter');
  assert.equal(h.textarea.value, '还没想好', 'words that could not be sent stay');
  accepts = true;
  compose('ceshi', '测试');
  for (const keyCode of [229, 13]) h.key('Enter', { keyCode });
  h.clock.tick(0);
  assert.deepEqual([h.key('Enter', { shiftKey: true }), sent], [false, []]);
  assert.equal(h.key('Enter'), true, 'no newline is left behind');
  assert.deepEqual([sent, h.textarea.value], [['测试'], '']);
  // Picking the word with the mouse ends the composition without a key; the button must send at once.
  compose('nihao', '你好世界');
  h.sendBtn.click();
  assert.deepEqual(sent, ['测试', '你好世界']);
});

test('words sent while a reply is on its way go out by themselves once it is done', () => {
  let followOn = true;
  const h = box({ canFollowOn: () => followOn });
  const finish = () => {
    h.tb.setCanSend(true);
    h.clock.tick(0);
  };
  h.tb.enterInput({ canSend: false });
  h.write('还有一件事');
  h.tb.setCanSend(false);
  h.sendBtn.click();
  assert.deepEqual([h.sent, h.notices.length, h.textarea.value], [[], 1, '还有一件事'], 'a phone has only this button');
  assert.ok(h.sendBtn.classList.contains('is-queued'));
  finish();
  assert.deepEqual([h.sent, h.textarea.value], [['还有一件事'], '']);
  for (const [change, left] of [[() => h.write('改一改'), '改一改'], [() => h.tb.setDraft('别的聊天的话'), '别的聊天的话'],
    [() => { followOn = false; }, '写错了']]) {
    h.write('写错了');
    h.tb.setCanSend(false);
    h.key('Enter');
    change();
    finish();
    assert.deepEqual([h.sent.length, h.textarea.value], [1, left], 'nor edited, for another chat or after a failure');
  }
});

test('silence, ideas and the microphone leave the draft alone, and send only when a line could be sent', () => {
  const actions = [];
  const h = box({ onIdeas: () => actions.push('ideas'), onAction: action => action === 'mic' && actions.push(action) });
  h.write('写到一半');
  for (const canSend of [true, false]) {
    h.tb.setCanSend(canSend);
    for (const button of ['silent', 'ideas']) h.q(`.adv-player-${button}-btn`).click();
  }
  h.tb.micButton.click();
  assert.deepEqual([h.sent, actions, h.textarea.value], [['……'], ['ideas', 'mic'], '写到一半']);
});

test('the input box shows the line it answers, but not one still waiting for its voice', () => {
  const h = box({ getLastLine: () => ({ line: { zh: '早点休息吧。', ja: '早く休んで。' }, speaker: '栞' }) });
  const recall = () => (h.hidden('.adv-name-recall') ? null : h.q('.adv-name-recall').textContent);
  h.tb.enterInput({ canSend: true });
  assert.equal(recall(), '栞：早点休息吧。');
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' });
  h.tb.activate({ index: 0, zh: '还没念出来。' });
  for (const shown of [null, '菲莉：还没念出来。']) {
    h.tb.prepareInput();
    assert.deepEqual([recall(), h.hidden('.adv-speech-view')], [shown, true]);
    h.tb.reveal('还没念出来。', page(0, 1));
    assert.equal(h.tb.releaseInput(), shown === null, 'whether the line came up behind the box');
  }
});

test('the input box offers another answer only for a reply it shows, and not while one is on its way', () => {
  let can = true, asked = 0;
  const h = box({ getLastLine: () => ({ line: { zh: '早点休息吧。' }, speaker: '栞' }), canRedo: () => can, onRedo: () => { asked += 1; } });
  const button = h.q('.adv-name-plate').querySelectorAll('button').find(b => b.textContent === '换个回答');
  const offered = () => !button.classList.contains('is-hidden');
  h.tb.enterInput({ canSend: true }); button.click();
  h.tb.setCanSend(false); button.click();
  assert.deepEqual([offered(), asked], [true, 1]);
  h.tb.setSpeaker({ name: '栞', mode: 'character' });
  assert.equal(offered(), false);
  can = false; h.tb.enterInput({ canSend: true });
  assert.equal(offered(), false);
});

test('a chat nobody has spoken in offers to let the character begin', () => {
  let opener = '菲莉', asked = 0;
  const h = box({ getOpener: () => opener, onOpening: () => { asked += 1; } }), offer = h.q('.adv-name-opener'), offered = () => !h.hidden('.adv-name-opener');
  h.tb.enterInput({ canSend: true });
  assert.deepEqual([offer.textContent, offered()], ['让菲莉先开口', true]);
  const begin = h.q('.adv-name-plate').querySelectorAll('button').find(button => button.textContent === '设个开场');
  begin.click();
  assert.equal(asked, 1);
  offer.click(); h.tb.setCanSend(false); offer.click();
  assert.deepEqual(h.sent, ['……'], 'once, not while a reply is on its way');
  h.tb.setSpeaker({ name: '菲莉', mode: 'character' });
  assert.equal(offered(), false);
  opener = ''; h.tb.enterInput({ canSend: true });
  assert.deepEqual([offered(), begin.classList.contains('is-hidden')], [false, true], 'the player has spoken');
});

const key = (name, extra = {}) => ({ type: 'keydown', key: name, ...extra });
const click = { type: 'click', button: 0 }, rightClick = { type: 'contextmenu' };
const wheelUp = { type: 'wheel', deltaY: -100 };

test('every shortcut does its own thing on the stage', () => {
  for (const [event, action, context] of [
    [key('a'), 'toggle_auto'], [key('A'), 'toggle_auto'], [key('F6'), 'toggle_auto'],
    [key('f'), 'toggle_skip'], [key('F7'), 'toggle_skip'],
    [key('r'), 'log'], [key('F5'), 'log'], [key('F5'), null, { stageFocused: false }],
    [key('h'), 'toggle_hide'], [key('s'), 'save_moment'], [key('l'), 'saves'], [key('t'), 'input'], [key('F8'), 'settings'], [key('F9'), 'replay_voice'],
    [key('x'), 'swap_languages'], [key('x'), null, { subtitleNone: true }],
    [key('Enter'), 'advance'], [key(' '), 'advance'], [click, 'advance'], [rightClick, 'toggle_hide'],
    [key('k', { ctrlKey: true }), 'new_session'], [key('K', { metaKey: true }), 'new_session'],
    [key('Escape'), 'stop'], [key('Escape'), 'close_overlay', { overlayOpen: true }],
    [wheelUp, 'log'], [{ type: 'wheel', deltaY: 100 }, null], [{ ...wheelUp, ctrlKey: true }, null],
    [key('b'), null], [key('Tab'), null], [key('a', { ctrlKey: true }), null], [{ ...click, button: 1 }, null],
  ]) assert.equal(decide(event, { stageFocused: true, ...context }), action, JSON.stringify([event, context]));
});

test('typing, choosing a Chinese candidate and an open window keep their keys to themselves', () => {
  const letters = ['a', 'f', 'r', 'h', 'x', 't', 'F6', 'F7', 'F9', 'Enter', ' ', 'Control'].map(name => key(name));
  for (const event of [...letters, click, rightClick, wheelUp]) {
    for (const context of [{ inInput: true }, { overlayOpen: true }]) {
      assert.equal(decide(event, { stageFocused: true, ...context }), null, JSON.stringify([event, context]));
    }
  }
  assert.equal(decide(key('F8'), { inInput: true }), 'settings');
  for (const composing of [{ isComposing: true }, { keyCode: 229 }]) {
    for (const name of ['Enter', 'a', 'F8', 'Escape']) assert.equal(decide(key(name, composing), {}), null);
  }
  for (const [tag, attribute] of [['button'], ['a', 'href'], ['select'], ['div', 'contenteditable']]) {
    const control = doc.createElement(tag), child = control.appendChild(doc.createElement('span'));
    if (attribute) control.setAttribute(attribute, '');
    for (const name of ['Enter', ' ']) assert.equal(decide(key(name, { target: child }), {}), null, tag);
  }
});

test('any of the usual ways brings a hidden window back', () => {
  const back = [click, rightClick, key('Enter'), key(' '), key('h'), key('Escape')];
  assert.ok(back.every(event => decide(event, { hidden: true, playerInput: true }) === 'unhide'));
  assert.equal(decide(key('t'), { hidden: true }), null);
});

test('a held key switches once, but holding Enter reads on', () => {
  const focused = { stageFocused: true }, covered = { overlayOpen: true }, ctrl = { ctrlKey: true };
  for (const [name, context, action, swallowed, extra] of [
    ['a', focused, null, true], ['F5', focused, null, true], ['Escape', focused, null, true],
    ['F5', { ...focused, ...covered }, null, true], ['F5', covered, null, false], // the browser may still reload
    ['k', {}, null, true, ctrl], ['k', covered, null, true, { ...ctrl, repeat: false }],
    ['Enter', {}, 'advance', false],
  ]) {
    let prevented = false;
    const event = key(name, { repeat: true, preventDefault: () => { prevented = true; }, ...extra });
    assert.deepEqual([decide(event, context), prevented], [action, swallowed], JSON.stringify([name, context]));
  }
});

function stageShortcuts() {
  const page = fakeDocument(), clock = fakeClock(), actions = [], context = { stageFocused: true };
  const add = (to, className, tag = 'div') => Object.assign(to.appendChild(page.createElement(tag)), { className });
  const shell = add(page.body, 'adv-shell'), stage = add(shell, 'adv-stage');
  const onAction = action => actions.push(action);
  createShortcuts(shell, { clock, getContext: () => context, onAction });
  const send = (type, extra, target = stage) => !target.dispatchEvent({ type, ...extra });
  return { body: page.body, clock, actions, context, shell, stage, add, send };
}

test('a click on the stage reads on once; menus, the input box and the black border do not', () => {
  const h = stageShortcuts();
  for (const target of [h.shell, h.add(h.stage, 'adv-quick-menu'), h.add(h.stage, 'adv-player-textarea', 'textarea')]) {
    h.send('click', click, target);
    assert.deepEqual(h.actions, []);
  }
  assert.equal(h.send('click', click, h.add(h.stage, 'adv-layer-bg')), true);
  assert.deepEqual(h.actions, ['advance']);
  assert.equal(h.send('keydown', { key: 'b' }), false, 'other keys stay with the browser');
});

test('a long touch hides the window without reading on', () => {
  const h = stageShortcuts(), touch = { pointerType: 'touch', clientX: 5, clientY: 5 };
  h.send('pointerdown', touch);
  h.send('pointermove', { ...touch, clientX: 50 });
  h.clock.tick(600);
  assert.deepEqual(h.actions, [], 'a swipe is not a long touch');
  h.send('pointerdown', touch);
  h.clock.tick(500);
  h.send('pointerup', touch);
  h.send('click', click);
  assert.deepEqual(h.actions, ['toggle_hide']);
  h.send('pointerdown', touch);
  h.send('contextmenu');
  h.send('click', click);
  h.clock.tick(500);
  assert.deepEqual(h.actions, ['toggle_hide', 'toggle_hide'], 'nor when the browser opens its menu first');
});

test('Ctrl held alone fast-forwards; as part of a shortcut or behind a window it does not', () => {
  const h = stageShortcuts(), ctrl = { key: 'Control', ctrlKey: true };
  h.send('keydown', ctrl);
  h.clock.tick(280);
  h.send('keydown', { key: 'c', ctrlKey: true });
  assert.deepEqual(h.actions, ['skip-hold-start', 'skip-hold-end']);
  for (const cancel of [
    () => h.send('keydown', { key: '=', ctrlKey: true }),
    () => h.send('wheel', { deltaY: 100, ctrlKey: true }, h.body),
    () => h.send('keyup', { key: 'Control' }), () => h.send('blur'),
    () => { h.context.overlayOpen = true; },
  ]) {
    h.send('keydown', ctrl);
    h.clock.tick(100);
    cancel();
    h.clock.tick(1000);
    h.context.overlayOpen = false;
    h.send('keyup', { key: 'Control' });
  }
  h.send('keydown', { ...ctrl, shiftKey: true });
  h.clock.tick(1000);
  assert.equal(h.actions.filter(action => action === 'skip-hold-start').length, 1);
});

test('every key listed in the settings does something on the stage', () => {
  const keys = SHORTCUTS.flatMap(([names]) => names.split(' / ')).filter(name => /^([A-Z]|F\d|Esc|Enter)$/.test(name));
  assert.ok(keys.length >= 13);
  for (const name of keys) {
    const key = { Esc: 'Escape' }[name] || name;
    assert.ok(decide({ type: 'keydown', key }, { stageFocused: true }), name);
  }
});
