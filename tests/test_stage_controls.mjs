// Buttons, keys, panels and what the end of a reply brings: choices, notices and timings.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createChoiceOverlay } from '../frontend/src/adv/choice_overlay.js';
import { createGuestVisit } from '../frontend/src/adv/guest_visit.js';
import { createTimeSkip, timeOfDay } from '../frontend/src/adv/time_skip.js';
import { createReplyIdeas } from '../frontend/src/adv/reply_ideas.js';
import { createPlayerActions } from '../frontend/src/adv/player_actions.js';
import { createStageRedo } from '../frontend/src/adv/stage_redo.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { setupStage, wideGlyphs } from './helpers/stage.mjs';

const tool = (h, action) => h.all('button').find(button => button.dataset.action === action);
const mouse = button => { button.focus(); button.dispatchEvent({ type: 'click', button: 0, detail: 1 }); };
const reading = (t, options = {}) => {
  const h = setupStage(t, options);
  h.reply(3, options.voice === false ? '' : 'ready');
  return h;
};

test('the buttons on stage do what they say and leave the line where it is', t => {
  let homes = 0;
  const h = reading(t, { deps: { onHome: () => { homes++; } } });
  tool(h, 'home').click(); tool(h, 'input').click();
  h.app.textbox.micButton.click(); h.q('.adv-qm-status').click();
  assert.deepEqual([homes, h.calls.mic, h.calls.models, h.hidden('.adv-player-input-wrap')], [1, 1, 1, false]);
  h.start('turn_1'); h.line(); h.voiced();
  h.q('.adv-qm-btn-config').click();
  assert.deepEqual([h.app.configPanel.isOpen, h.app.player.state], [true, 'suspended']);
  const { advPrimaryLanguage: language, advWindowOpacity: opacity } = h.app.configPanel.controls;
  const look = () => [h.text(), ...[h.stage, h.q('.adv-band')].map(el => el.style['--adv-window-opacity'])];
  const tryOut = () => {
    opacity.value = '30'; opacity.dispatchEvent({ type: 'input' });
    language.value = 'ja'; language.dispatchEvent({ type: 'change' });
  };
  tryOut();
  assert.deepEqual(look(), ['「こんにちは。」', '30', '30'], 'seen while the panel is open');
  h.key('Escape');
  h.app.action('hide'); h.app.action('settings'); tryOut();
  h.key('Escape'); h.app.action('unhide');
  assert.deepEqual([h.app.configPanel.isOpen, h.app.stage.textbox.inert, ...look()],
    [false, false, '「你好世界。」', '75', '75']);
  assert.deepEqual([h.app.player.currentIndex, h.saves], [0, []], 'settings only looked at are not kept');
  const voice = tool(h, 'voice_mode'), shown = () => [voice.textContent, voice.getAttribute('aria-pressed')];
  assert.deepEqual(shown(), ['语音：开', 'true']);
  mouse(voice);
  assert.deepEqual([...shown(), h.doc.activeElement], ['语音：关', 'false', h.stage]);
  for (const isBuiltin of [true, false]) {
    h.switchCharacter({ id: 1, name: '夏目', textOnly: true, isBuiltin });
    assert.deepEqual([voice.textContent, voice.disabled], [isBuiltin ? '内置 · 文字角色' : '文字角色', true]);
  }
  const center = setupStage(t, { deps: { onOpenSettings: () => { homes++; } } });
  center.app.action('log'); center.app.action('settings');
  assert.deepEqual([center.app.backlog, homes], [null, 2], 'the settings center opens in place of 记录');
});

test('after a mouse click on a button Space goes on with the reply; a key press keeps the button', t => {
  const h = reading(t, { voice: false }), auto = h.q('.adv-qm-btn-auto'), hide = h.q('.adv-qm-btn-hide');
  const now = () => [h.app.player.auto, auto.classList.contains('is-active'), h.doc.activeElement];
  mouse(auto);
  assert.deepEqual(now(), [true, true, h.stage]);
  h.key(' ');
  assert.equal(h.app.player.currentIndex, 1);
  auto.focus(); auto.dispatchEvent({ type: 'click', button: 0, detail: 0 });
  assert.deepEqual(now(), [false, false, auto]);
  hide.focus(); hide.click();
  assert.deepEqual([h.hidden('.adv-quick-menu-strip'), h.q('.adv-app-tools').hidden, h.doc.activeElement],
    [true, true, h.stage], 'and hears the keys');
});

test('sending hands the keyboard to the stage; a click beside the stage gives it back without going on', t => {
  const h = setupStage(t, { voice: false }), { shell } = h.app.stage;
  assert.equal(h.doc.activeElement, h.app.textbox.inputElement);
  h.audio.ctx = { state: 'suspended', async resume() { this.state = 'running'; } };
  h.start(); h.line(0); h.line(1); h.key('Shift');
  assert.deepEqual([h.audio.ctx.state, h.doc.activeElement], ['running', h.stage], 'a first key unlocks the sound');
  h.doc.activeElement = h.doc.body;
  const down = { type: 'mousedown', button: 0 };
  shell.dispatchEvent(down); shell.dispatchEvent({ type: 'click', button: 0 });
  assert.deepEqual([down.defaultPrevented, h.doc.activeElement, h.app.player.currentIndex], [true, h.stage, 0]);
});

test('Ctrl held alone skips until it is let go; zooming with Ctrl does not', t => {
  const h = reading(t), stopped = h.audio.stopped.length;
  const ctrl = () => h.key('Control', { ctrlKey: true });
  const letGo = () => h.stage.dispatchEvent({ type: 'keyup', key: 'Control' });
  const zoom = () => h.app.stage.shell.dispatchEvent({ type: 'wheel', deltaY: 100, ctrlKey: true });
  h.app.action('auto');
  ctrl(); h.clock.tick(100); zoom(); h.clock.tick(500); letGo();
  assert.deepEqual([h.audio.stopped.length, h.app.player.auto, h.app.player.currentIndex], [stopped, true, 0]);
  for (const end of [letGo, zoom]) {
    ctrl(); h.clock.tick(300);
    assert.equal(h.app.player.skip, true);
    end();
    assert.equal(h.app.player.skip, false);
  }
});

test('记录 and the chat list hold the reply, give the keyboard back, and closing them does not go on', t => {
  const h = reading(t);
  const texts = () => h.app.backlog.element.querySelectorAll('.adv-log-primary').map(el => el.textContent);
  const locked = () => h.app.stage.textbox.inert && h.app.stage.quickmenu.inert;
  const at = () => [h.app.player.state, h.app.player.currentIndex, h.doc.activeElement === h.stage, locked()];
  h.app.action('log');
  assert.deepEqual(texts(), ['问题', '第0句'], 'lines the stage has not shown are not given away');
  assert.deepEqual([h.app.player.state, h.audio.stopped.length > 0, locked()], ['suspended', true, true]);
  h.key('Escape');
  assert.deepEqual([h.app.backlog, ...at()], [null, 'waiting_advance', 0, true, false]);
  h.app.action('sessions');
  const drawer = h.dom.sidebar.parentNode, close = drawer.children[0];
  assert.equal(h.doc.activeElement, close);
  const row = h.dom.sidebar.appendChild(h.doc.createElement('button'));
  for (const [shiftKey, target] of [[true, row], [false, close]]) {
    h.key('Tab', { shiftKey });
    assert.equal(h.doc.activeElement, target);
  }
  close.click();
  assert.deepEqual([h.dom.sidebar.parentNode === drawer, ...at()], [false, 'waiting_advance', 0, true, false]);
  h.app.action('settings'); h.app.action('sessions'); h.app.action('close_overlay');
  assert.equal(h.app.player.state, 'waiting_advance');
  h.app.action('log'); h.app.action('sessions');
  row.className = 'session-item'; row.click();
  assert.notEqual(h.dom.sidebar.parentNode, drawer, 'choosing a chat closes the list');
  h.overlay(true); h.clock.tick(9999);
  assert.equal(h.app.player.state, 'suspended');
  h.overlay(false);
  for (let i = 0; i < 3; i++) h.app.action('advance');
  h.done(); h.app.action('log');
  assert.deepEqual(texts(), ['问题', '第0句', '第1句', '第2句']);
  h.sessions[0].messages = [{ id: 'u2', role: 'user', content: '手机上说的话' }]; h.app.update();
  assert.deepEqual(texts(), ['手机上说的话']);
});

test('a new language, window size or reduced motion lays the line out again without saying it twice', async t => {
  const h = setupStage(t, { settings: { advTextIntervalMs: 30 } });
  wideGlyphs(h, 30);
  h.start(); h.line(); h.voiced();
  const live = h.q('.adv-live-region'), said = live.textWrites.length;
  h.clock.tick(30); h.motion(true);
  assert.equal(h.text(), '「你好世界。」');
  h.key('x');
  assert.deepEqual([h.text(), h.saves], ['「こんにちは。」', [{ advPrimaryLanguage: 'ja', advSubtitleLanguage: 'zh' }]]);
  const resize = async width => {
    for (const now of [50, width]) { wideGlyphs(h, now); h.viewport.dispatchEvent({ type: 'resize' }); }
    await h.paint();
    return h.text().length;
  };
  assert.deepEqual([await resize(200) < 8, await resize(30)], [true, 8], 'a narrow window splits the line');
  for (const [away, back] of [['log', 'close_overlay'], ['hide', 'unhide']]) {
    h.app.action(away); await resize(200);
    h.app.action(back); await microtasks();
    assert.ok(h.text().length < 8, `a window that changed size behind ${away}`);
    await resize(30);
  }
  assert.deepEqual([live.textWrites.length, h.audio.played.length], [said, 1]);
  h.app.action('hide'); h.sessions[0].settings.advPrimaryLanguage = 'zh'; h.app.update();
  h.app.action('unhide'); await microtasks();
  assert.equal(h.text(), '「你好世界。」', 'a language changed behind a hidden window');
  h.motion(false); h.start(); h.line(); h.voiced(); h.clock.tick(30);
  await resize(30);
  assert.equal(h.text(), '「你好世界。」', 'a line still typing itself out is shown whole');
});

const visibleChoices = h => (h.app.choiceOverlay.isVisible()
  ? h.all('.adv-choice-btn').map(button => button.textContent) : []);

test('choices appear once the reply is read; a click or its number says one, and anything else puts them away', t => {
  const h = setupStage(t, { voice: false });
  h.start(); h.line(); h.done({ choices: [' 去海边 ', '去海边', '', 3, '去咖啡馆'] });
  assert.deepEqual(visibleChoices(h), []);
  h.app.action('advance');
  assert.deepEqual(visibleChoices(h), ['1. 去海边', '2. 去咖啡馆']);
  h.all('.adv-choice-btn')[0].click();
  assert.deepEqual([h.controller.sent, visibleChoices(h)], [['去海边'], []]);
  h.app.textbox.setDraft('写到一半'); h.done({ choices: ['左边', '右边'] });
  assert.deepEqual(visibleChoices(h), [], 'not over words being typed');
  h.app.textbox.setDraft(''); h.done({ choices: ['左边', '右边'] });
  const input = h.app.textbox.inputElement;
  h.key('2', { target: input }); h.key('3'); h.key('2', { ctrlKey: true }); h.key('2', { repeat: true });
  assert.equal(h.controller.sent.length, 1, 'a digit typed into the box is only text');
  h.doc.activeElement = h.doc.body;
  h.doc.dispatchEvent({ type: 'keydown', key: '2', target: h.doc.body });
  assert.deepEqual(h.controller.sent, ['去海边', '右边']);
  for (const away of [
    () => { input.value = '自己打字'; input.dispatchEvent({ type: 'keydown', key: 'Enter' }); },
    () => h.app.action('stop'), () => h.start('next'), () => h.switchSession(1), () => h.app.prepareHome(),
  ]) {
    h.done({ choices: ['甲', '乙', '丙', '丁', '戊'] });
    assert.equal(visibleChoices(h).length, 4);
    away();
    assert.deepEqual(visibleChoices(h), [], String(away));
  }
  h.done({ choices: ['只有一个'] }); h.done({ truncated: true, choices: ['甲', '乙'] });
  assert.deepEqual(visibleChoices(h), []);
});

test('affection, story events and memories are announced one after another, and not in another chat', t => {
  const h = setupStage(t), notice = () => (h.q('.adv-stage-notice').hidden ? null
    : h.q('.adv-stage-notice').children.map(node => node.textContent).join(' '));
  h.done({ affection: { level: 3, level_name: '亲近', score: 80, level_up: true, easter_egg: { title: '红茶暗号' },
    new_milestones: [{ title: '初次同行' }, { title: ' 初次同行 ' }, { title: ' ' }] },
  storyEvent: { title: '黄昏重逢' }, remembered: ['宠物：叫年糕', 3] });
  const seen = [];
  for (; notice(); h.clock.tick(3600)) seen.push(notice());
  assert.deepEqual(seen, ['好感提升 Lv.3 亲近', '解锁里程碑 初次同行', '触发彩蛋 红茶暗号', '剧情事件 黄昏重逢', '记住了 宠物：叫年糕']);
  h.done({ remembered: Array.from({ length: 9 }, (_, i) => `记忆${i}`) });
  assert.deepEqual([notice(), h.app.stageNotice.pending], ['记住了 记忆0', 5], 'it does not go on for ever');
  h.switchSession(1); h.clock.tick(3600);
  assert.equal(notice(), null);
});

test('想话题: one tap says a line, 换一批 asks for others, 自己写 and moving on put them away, a failure says why', async () => {
  const doc = fakeDocument(), sent = [], notices = [], requests = [];
  const stage = doc.body.appendChild(doc.createElement('div'));
  const overlay = createChoiceOverlay(stage, { onSelect: text => sent.push(text) });
  const session = { id: 'a/b', settings: { voiceProfileId: 7 }, messages: [{}] };
  const ideas = createReplyIdeas({ overlay, getSession: () => session, onNotice: message => notices.push(message),
    request: (url, { body }) => new Promise((resolve, reject) => {
      requests.push({ url, avoid: JSON.parse(body).avoid, voice: JSON.parse(body).voice_profile_id, resolve, reject });
    }) });
  const click = label => overlay.element.querySelectorAll('button').find(b => b.textContent.includes(label))
    .onclick({ stopPropagation() {} });
  const answer = async list => { requests.at(-1).resolve({ ideas: list }); await microtasks(); };
  ideas.ask(); ideas.ask();
  assert.deepEqual(requests.map(({ url, voice }) => [url, voice]), [['/api/chat/sessions/a%2Fb/reply-ideas', 7]]);
  await answer(['甲', '乙']); click('换一批');
  await answer(['丙', '丁']); click('丁');
  assert.deepEqual([sent, overlay.isVisible()], [['丁'], false]);
  session.messages.push({}); ideas.ask();
  await answer(['戊', '己']); click('自己写');
  assert.deepEqual([overlay.isVisible(), overlay.element.hidden, sent.length], [false, true, 1]);
  assert.deepEqual(requests.map(request => request.avoid), [[], ['甲', '乙'], []]);
  ideas.ask(); overlay.clear(); await answer(['旧', '旧的']);
  assert.equal(overlay.isVisible(), false, 'an answer that comes too late');
  ideas.ask(); requests.at(-1).reject(new Error('密钥无效。')); await microtasks();
  ideas.ask(); await answer(['只有一句']);
  assert.deepEqual(notices, ['密钥无效。', '这次没想出合适的话，再点一次试试。']);
  assert.deepEqual([overlay.isWaiting(), overlay.element.hidden], [false, true]);
});

test('每次给我选项: thought of while the player reads, shown once at the player\'s turn, and silent when it fails', async () => {
  const doc = fakeDocument(), notices = [], requests = [];
  const overlay = createChoiceOverlay(doc.body.appendChild(doc.createElement('div')));
  const session = { id: 'a', messages: [{ role: 'assistant', content: '早' }] };
  let free = false;
  const ideas = createReplyIdeas({ overlay, getSession: () => session, onNotice: message => notices.push(message), isFree: () => free,
    request: () => new Promise((resolve, reject) => { requests.push({ resolve, reject }); }) });
  const answer = async list => { requests.at(-1).resolve({ ideas: list }); await microtasks(); };
  ideas.prepare(); await answer(['甲', '乙']);
  assert.equal(overlay.isVisible() || overlay.isWaiting(), false, 'the player is still reading');
  free = true; ideas.offer();
  assert.deepEqual(overlay.choices, ['甲', '乙']);
  overlay.clear(); ideas.offer();
  assert.equal(overlay.isVisible(), false, 'put away once, they stay away');

  ideas.prepare(); await answer(['丙', '丁']);
  ideas.putAway(); ideas.putAway();
  session.id = 'b'; ideas.offer();
  assert.equal(overlay.isVisible(), false, 'they belong to the other chat');
  session.id = 'a'; ideas.offer();
  assert.deepEqual([overlay.choices, requests.length], [['丙', '丁'], 2], 'back from the home page');
  overlay.clear(); ideas.putAway(); ideas.offer();
  assert.equal(overlay.isVisible(), false, 'the player had turned them down');

  ideas.prepare(); await answer(['丙', '丁']);
  assert.deepEqual(overlay.choices, ['丙', '丁'], 'late ones appear on their own');
  overlay.clear(); ideas.prepare(); ideas.ask();
  assert.deepEqual([requests.length, overlay.isWaiting()], [4, true], 'the button waits for the request already made');
  await answer(['戊', '己']);
  assert.deepEqual(overlay.choices, ['戊', '己']);

  overlay.clear(); ideas.prepare(); session.messages.push({ role: 'user', content: '嗯' }); await answer(['庚', '辛']);
  assert.equal(overlay.isVisible(), false, 'the chat has moved on');
  ideas.prepare(); requests.at(-1).reject(new Error('余额不足')); await microtasks();
  assert.deepEqual([notices, overlay.element.hidden], [[], true]);
  ideas.ask();
  assert.equal(requests.length, 7, 'the button asks again');
});

test('做个动作: a click on the character offers things to do, but not while clicking through lines or typing on a phone', async () => {
  const doc = fakeDocument(), sent = [];
  let time = 0, ready = true, where = 'face', draft = '';
  const stage = doc.body.appendChild(doc.createElement('div'));
  const overlay = createChoiceOverlay(stage, { onSelect: () => assert.fail('an action is no line') });
  const inputElement = doc.body.appendChild(doc.createElement('textarea'));
  const actions = createPlayerActions({ stage, overlay, hit: () => where, isReady: () => ready, send: text => sent.push(text), now: () => time,
    input: { inputElement, get draft() { return draft; }, setDraft: text => { draft = text; } } });
  const fire = (type, more) => stage.dispatchEvent({ type, target: stage, button: 0, clientX: 1, clientY: 1, preventDefault() {}, stopPropagation() {}, ...more });
  const tap = (after = 1000, more) => { time += after; fire('pointerdown', more); fire('click', more); return overlay.isVisible(); };
  const click = label => overlay.element.querySelectorAll('button').find(b => b.textContent.includes(label)).onclick({ stopPropagation() {} });

  assert.equal(tap(), true); click('摸摸你的头');
  where = 'body'; tap(); click('牵起你的手');
  tap(); click('照我写的做');
  assert.equal(overlay.isVisible(), true, 'nothing was written yet');
  overlay.element.querySelector('textarea').value = '（把外套披在你肩上）'; click('照我写的做');
  assert.deepEqual(sent, ['（摸摸你的头）', '（牵起你的手）', '（把外套披在你肩上）']);
  draft = '冷不冷？'; tap(); click('轻轻抱住你');
  assert.deepEqual([sent.length, draft], [3, '（轻轻抱住你）冷不冷？'], 'what was being written goes along');

  ready = false; assert.equal(tap(), false);
  ready = true; assert.equal(tap(300), false, 'one click too many after the last line');
  where = null; assert.equal(tap(), false);
  where = 'body'; inputElement.focus();
  assert.equal(tap(1000, { pointerType: 'touch' }), false, 'only puts the keyboard away');
  assert.equal(tap(1000, { pointerType: 'mouse' }), true);
  overlay.clear(); actions.destroy();
  assert.equal(tap(), false);
});

test('跳到之后: the stage takes the time of day first, then the words go out', async () => {
  const doc = fakeDocument(), done = [];
  const overlay = createChoiceOverlay(doc.body.appendChild(doc.createElement('div')));
  let session = {}, fail = false;
  const skip = createTimeSkip({ overlay, getSession: () => session, focusInput() {}, send: text => done.push(text), pass: text => done.push(`→${text}`),
    setTime: async time => { if (fail) throw new Error('断网'); done.push(time); }, onNotice: text => done.push(text) });
  const click = async label => {
    overlay.element.querySelectorAll('button').find(b => b.textContent.includes(label)).onclick({ stopPropagation() {} });
    await microtasks();
  };
  const write = async text => { skip.ask(); overlay.element.querySelector('textarea').value = text; await click('跳到我写的时候'); };
  skip.ask(); await click('第二天早上');
  skip.ask(); await click('过了一会儿');
  await write('  ');
  assert.equal(overlay.isVisible(), true, 'nothing was written yet');
  await write('【三天后的放学路上】');
  assert.deepEqual(done.splice(0), ['day', '→第二天早上', '【第二天早上】', '→过了一会儿', '【过了一会儿】', 'evening', '→三天后的放学路上',
    '【三天后的放学路上】']);
  fail = true; skip.ask(); await click('当天夜里');
  assert.deepEqual(done.splice(0), ['没有跳过去：断网']);
  fail = false; skip.ask(); const leaving = click('当天夜里'); session = {}; await leaving;
  assert.deepEqual(done, ['night'], 'another chat was opened meanwhile');
  assert.deepEqual(['凌晨两点', '第二天早晨', '夕阳西下', '一年后'].map(timeOfDay), ['night', 'day', 'evening', '']);
});

test('换个回答: as it comes, with a wish picked or written, and never for a reply that is no longer the last', async () => {
  const doc = fakeDocument(), said = [], redone = [], shown = [];
  let replaced = false;
  const overlay = createChoiceOverlay(doc.body.appendChild(doc.createElement('div')), { onSelect: text => said.push(text) });
  const session = { id: 's', messages: [{ role: 'user' }, { role: 'assistant' }] };
  const redo = createStageRedo({ overlay, getSession: () => session, focusInput() {}, showSession: id => shown.push(id),
    controller: { canSwap: () => replaced, swap: async msg => msg, canRedo: msg => msg?.role === 'assistant', redo: (msg, wish) => redone.push([session.messages.indexOf(msg), wish]) } });
  const click = label => overlay.element.querySelectorAll('button').find(b => b.textContent.includes(label)).onclick({ stopPropagation() {} });
  redo.ask(); click('随便换一个');
  redo.ask(); click('温柔一点');
  redo.ask(); click('照我写的');
  assert.equal(overlay.isVisible(), true, 'nothing was written yet');
  overlay.element.querySelector('textarea').value = ' 先逗我 '; click('照我写的');
  assert.deepEqual([redone, said, overlay.isVisible()], [[[1, ''], [1, '温柔一点'], [1, '先逗我']], [], false]);
  const labels = () => overlay.element.querySelectorAll('button').map(b => b.textContent);
  redo.ask(); assert.equal(labels().includes('换回上一个'), false);
  replaced = true; redo.ask(); click('换回上一个'); await microtasks();
  assert.deepEqual([shown, overlay.isVisible()], [['s'], false]);
  redo.ask(); session.messages.push({ role: 'user' }); click('说短一点');
  assert.deepEqual([redone.length, redo.can()], [3, false]);
  redo.ask();
  assert.equal(overlay.isVisible(), false);
});

test('请人来: who comes is stored before anyone is told, and the one here can leave', async () => {
  const doc = fakeDocument(), done = [];
  const overlay = createChoiceOverlay(doc.body.appendChild(doc.createElement('div')));
  const session = { settings: { voiceProfileId: 1, advGuest: null } };
  let characters = [{ id: 1, name: '栞' }], fail = false;
  const visit = createGuestVisit({ overlay, getSession: () => session, listCharacters: () => characters, focusInput() {},
    save: async id => { if (fail) throw new Error('断网'); session.settings.advGuest = id; done.push(id); },
    send: text => done.push(text), onNotice: text => done.push(text) });
  const press = async label => { visit.tools().find(tool => tool.label === label).run(); await microtasks(); };
  assert.deepEqual(visit.tools(), [], 'nobody else to ask');
  characters = [...characters, { id: 2, name: '夏目' }];
  await press('请夏目来'); await press('听你们聊'); await press('让夏目先走');
  assert.deepEqual(done.splice(0), [2, '【夏目来了】', '【我先不说话，听你们聊】', null, '【夏目先走了】']);
  characters = [...characters, ...['宁宁', '芳乃', '丛雨', '茉子'].map((name, i) => ({ id: 3 + i, name }))];
  await press('请人来');
  assert.deepEqual(overlay.choices, ['夏目', '宁宁', '芳乃', '丛雨']);
  const box = overlay.element.querySelector('textarea');
  box.value = '茉'; fail = true;
  box.dispatchEvent({ type: 'keydown', key: 'Enter', preventDefault() {}, stopPropagation() {} }); await microtasks();
  assert.deepEqual([done, session.settings.advGuest], [['没有成功：断网'], null]);
});
