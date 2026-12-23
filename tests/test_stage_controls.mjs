// Buttons, keys, panels and what the end of a reply brings: choices, notices and timings.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { createChoiceOverlay } from '../frontend/src/adv/choice_overlay.js';
import { createReplyIdeas } from '../frontend/src/adv/reply_ideas.js';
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
  const h = reading(t);
  tool(h, 'input').click();
  assert.equal(h.hidden('.adv-player-input-wrap'), false);
  h.app.textbox.micButton.click();
  assert.deepEqual([h.calls.mic, h.app.player.state], [1, 'input']);
  h.q('.adv-qm-status').click();
  assert.equal(h.calls.models, 1);
  h.start('turn_1'); h.line(); h.voiced();
  h.q('.adv-qm-btn-config').click();
  assert.deepEqual([h.app.configPanel.isOpen, h.app.player.state], [true, 'suspended']);
  const { advPrimaryLanguage: language, advWindowOpacity: opacity } = h.app.configPanel.controls;
  opacity.value = '30'; opacity.dispatchEvent({ type: 'input' });
  language.value = 'ja'; language.dispatchEvent({ type: 'change' });
  h.key('Escape');
  assert.deepEqual([h.app.configPanel.isOpen, h.app.player.currentIndex, h.text()], [false, 0, '「你好世界。」']);
  assert.deepEqual(h.saves, [], 'settings only looked at are not kept');
  const voice = tool(h, 'voice_mode');
  assert.deepEqual([voice.textContent, voice.getAttribute('aria-pressed')], ['语音：开', 'true']);
  mouse(voice);
  assert.deepEqual([voice.textContent, voice.getAttribute('aria-pressed')], ['语音：关', 'false']);
  assert.equal(h.doc.activeElement, h.stage);
});

test('after a mouse click on a button Space goes on with the reply; a key press keeps the button', t => {
  const h = reading(t, { voice: false }), auto = h.q('.adv-qm-btn-auto');
  mouse(auto);
  assert.deepEqual([h.app.player.auto, h.doc.activeElement], [true, h.stage]);
  h.key(' ');
  assert.deepEqual([h.app.player.currentIndex, h.app.player.auto], [1, true]);
  auto.focus(); auto.dispatchEvent({ type: 'click', button: 0, detail: 0 });
  assert.deepEqual([h.app.player.auto, h.doc.activeElement], [false, auto]);
  h.q('.adv-qm-btn-hide').focus(); h.q('.adv-qm-btn-hide').click();
  assert.equal(h.doc.activeElement, h.stage, 'a hidden window still hears the keys');
  h.key('h');
  assert.equal(h.app.player.hidden, false);
});

test('sending hands the keyboard to the stage; a click beside the stage gives it back without going on', t => {
  const h = setupStage(t, { voice: false });
  assert.equal(h.doc.activeElement, h.app.textbox.inputElement);
  h.audio.ctx = { state: 'suspended', async resume() { this.state = 'running'; } };
  h.start(); h.line(0); h.line(1); h.key('Shift');
  assert.equal(h.audio.ctx.state, 'running', 'a first key press or tap unlocks the sound');
  assert.equal(h.doc.activeElement, h.stage);
  const press = el => {
    const down = { type: 'mousedown', button: 0 };
    el.dispatchEvent(down); el.dispatchEvent({ type: 'click', button: 0 });
    return down.defaultPrevented;
  };
  h.doc.activeElement = h.doc.body;
  assert.equal(press(h.app.stage.shell), true);
  assert.deepEqual([h.doc.activeElement, h.app.player.currentIndex], [h.stage, 0]);
});

test('Ctrl held alone skips until it is let go; zooming with Ctrl does not', t => {
  const h = reading(t);
  h.app.action('auto');
  const stopped = h.audio.stopped.length, ctrl = () => h.key('Control', { ctrlKey: true });
  const zoom = () => h.app.stage.shell.dispatchEvent({ type: 'wheel', deltaY: 100, ctrlKey: true });
  ctrl(); h.clock.tick(100); zoom(); h.clock.tick(500);
  h.stage.dispatchEvent({ type: 'keyup', key: 'Control' });
  assert.deepEqual([h.audio.stopped.length, h.app.player.auto, h.app.player.currentIndex], [stopped, true, 0]);
  ctrl(); h.clock.tick(300);
  assert.equal(h.app.player.skip, true);
  h.stage.dispatchEvent({ type: 'keyup', key: 'Control' });
  assert.equal(h.app.player.skip, false);
  ctrl(); h.clock.tick(300); zoom();
  assert.equal(h.app.player.skip, false);
});

test('记录 and the chat list hold the reply, give the keyboard back, and closing them does not go on', t => {
  const h = reading(t);
  const texts = () => h.app.backlog.element.querySelectorAll('.adv-log-primary').map(el => el.textContent);
  h.app.action('log');
  assert.deepEqual(texts(), ['问题', '第0句'], 'lines the stage has not shown are not given away');
  assert.deepEqual([h.app.player.state, h.audio.stopped.length > 0], ['suspended', true]);
  h.key('Escape');
  assert.deepEqual([h.app.backlog, h.doc.activeElement], [null, h.stage]);
  h.app.action('sessions');
  const drawer = h.dom.sidebar.parentNode, close = drawer.children[0];
  assert.equal(h.doc.activeElement, close);
  const row = h.dom.sidebar.appendChild(h.doc.createElement('button'));
  h.key('Tab', { shiftKey: true });
  assert.equal(h.doc.activeElement, row);
  h.key('Tab');
  assert.equal(h.doc.activeElement, close);
  close.click();
  assert.notEqual(h.dom.sidebar.parentNode, drawer);
  assert.deepEqual([h.app.player.currentIndex, h.app.player.state], [0, 'waiting_advance']);
  assert.equal(h.doc.activeElement, h.stage);
  h.app.action('settings'); h.app.action('sessions'); h.app.action('close_overlay');
  assert.equal(h.app.player.state, 'waiting_advance');
  h.app.action('log'); h.app.action('sessions');
  row.className = 'session-item'; row.click();
  assert.notEqual(h.dom.sidebar.parentNode, drawer, 'choosing a chat closes the list');
  h.overlay(true); h.clock.tick(9999);
  assert.equal(h.app.player.state, 'suspended');
  h.overlay(false);
  assert.equal(h.app.player.state, 'waiting_advance');
  for (let i = 0; i < 3; i++) h.app.action('advance');
  h.done(); h.app.action('log');
  assert.deepEqual(texts(), ['问题', '第0句', '第1句', '第2句']);
});

test('a new language, window size or reduced motion lays the line out again without saying it twice', async t => {
  const h = setupStage(t, { settings: { advTextIntervalMs: 30 } });
  wideGlyphs(h, 30);
  h.start(); h.line(); h.voiced();
  const live = h.q('.adv-live-region'), said = live.textWrites.length;
  h.clock.tick(30); h.motion(true);
  assert.equal(h.text(), '「你好世界。」');
  h.key('x');
  assert.equal(h.text(), '「こんにちは。」');
  assert.equal(h.saves.at(-1).advPrimaryLanguage, 'ja');
  const resize = async width => {
    wideGlyphs(h, width); h.viewport.dispatchEvent({ type: 'resize' });
    await h.paint();
    return h.text().length;
  };
  assert.ok(await resize(200) < 8, 'a narrow window splits the line');
  assert.equal(await resize(30), 8);
  for (const [away, back] of [['log', 'close_overlay'], ['hide', 'unhide']]) {
    h.app.action(away); await resize(200);
    h.app.action(back); await microtasks();
    assert.ok(h.text().length < 8, `a window that changed size behind ${away}`);
    await resize(30);
  }
  assert.deepEqual([live.textWrites.length, h.audio.played.length], [said, 1]);
  h.motion(false); h.start(); h.line(); h.voiced(); h.clock.tick(30);
  await resize(30);
  assert.equal(h.text(), '「こんにちは。」', 'a line still typing itself out is shown whole');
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

  h.done({ choices: ['左边', '右边'] });
  const input = h.app.textbox.inputElement;
  input.focus(); h.key('2', { target: input });
  assert.equal(h.controller.sent.length, 1, 'a digit typed into the box is only text');
  h.doc.activeElement = h.doc.body;
  h.key('3'); h.key('2', { ctrlKey: true }); h.key('2', { repeat: true });
  assert.equal(h.controller.sent.length, 1);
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
  h.done({ affection: { level: 2, level_up: true }, storyEvent: { title: '新剧情' } });
  assert.equal(notice(), '好感提升 Lv.2');
  h.switchSession(1); h.clock.tick(3600);
  assert.equal(notice(), null);
  h.done({ remembered: Array.from({ length: 9 }, (_, i) => `记忆${i}`) });
  assert.equal(h.app.stageNotice.pending, 5, 'one reply does not keep announcing for ever');
});

test('想话题: one tap says a line, 换一批 asks for others, 自己写 and moving on put them away, a failure says why', async () => {
  const doc = fakeDocument(), stage = doc.body.appendChild(doc.createElement('div'));
  const sent = [], notices = [], requests = [];
  const overlay = createChoiceOverlay(stage, { onSelect: text => sent.push(text) });
  const session = { id: 'a/b', settings: { voiceProfileId: 7 }, messages: [{}] };
  const ideas = createReplyIdeas({ overlay, getSession: () => session, onNotice: message => notices.push(message),
    request: (url, options) => new Promise((resolve, reject) => {
      requests.push({ url, body: JSON.parse(options.body), resolve, reject });
    }) });
  const click = label => overlay.element.querySelectorAll('button').find(b => b.textContent.includes(label))
    .onclick({ stopPropagation() {} });
  const answer = async list => { requests.at(-1).resolve({ ideas: list }); await microtasks(); };
  ideas.ask(); ideas.ask();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, '/api/chat/sessions/a%2Fb/reply-ideas');
  assert.deepEqual(requests[0].body, { voice_profile_id: 7, avoid: [] });
  assert.match(overlay.element.children[0].textContent, /正在想/);
  await answer(['甲', '乙']); click('换一批');
  assert.deepEqual(requests[1].body.avoid, ['甲', '乙']);
  await answer(['丙', '丁']); click('丁');
  assert.deepEqual([sent, overlay.isVisible()], [['丁'], false]);
  session.messages.push({}); ideas.ask();
  assert.deepEqual(requests[2].body.avoid, []);
  await answer(['戊', '己']); click('自己写');
  assert.deepEqual([overlay.isVisible(), overlay.element.hidden, sent.length], [false, true, 1]);
  ideas.ask(); overlay.clear(); await answer(['旧', '旧的']);
  assert.equal(overlay.isVisible(), false, 'an answer that comes too late');
  ideas.ask(); requests.at(-1).reject(new Error('密钥无效。')); await microtasks();
  ideas.ask(); await answer(['只有一句']);
  assert.deepEqual(notices, ['密钥无效。', '这次没想出合适的话，再点一次试试。']);
  assert.deepEqual([overlay.isWaiting(), overlay.element.hidden], [false, true]);
});

test('the dashboard shows how long the last five replies took, also when the voice starts after the end', t => {
  const h = setupStage(t, { startNotification: true });
  const rows = () => h.dom.gDashPerfSummary.textContent.split('\n');
  h.reply(1); h.clock.tick(620);
  h.audio.played[0].opts.onStart({ fetchDecodeMs: 38.4 });
  h.done({ telemetry: { t1_ttft_ms: 145.2, t2_first_sentence_ms: 230.6, t5_app_ttfa_ms: 460.1,
    first_tts_queue_wait_ms: 14.3, first_tts_synth_ms: 215.7, first_tts_cached: false } });
  assert.deepEqual(rows(), ['#1 首字: 145ms | 首句切出: 231ms | 首音就绪: 460ms | 首音播放: 620ms'
    + ' | 语音排队: 14ms | 语音生成: 216ms(合成) | 下载解码: 38ms']);
  for (let i = 2; i < 7; i++) {
    h.reply(1);
    h.done({ telemetry: { marks: { llm_first_token: 120, first_sentence_parsed: 180, first_tts_ready: 310 } } });
  }
  assert.equal(rows()[0], '#6 首字: 120ms | 首句切出: 180ms | 首音就绪: 310ms | 首音播放: --');
  h.clock.tick(350); h.audio.played.at(-1).opts.onStart();
  assert.match(rows()[0], /首音播放: 350ms$/);
  assert.equal(rows().length, 5);
});

test('the stage has a size in browsers that do not know dvh, like older Android ones', () => {
  const css = readFileSync(new URL('../frontend/src/adv/adv.css', import.meta.url), 'utf8');
  const plain = css.replace(/@supports \(height: 100dvh\) \{[\s\S]*?\n\}/g, '');
  const units = [...plain.matchAll(/--u:([^;]+);/g)].map(match => match[1]);
  assert.ok(units.length > 0 && units.every(unit => unit.includes('100vh') && !/\ddvh/.test(unit)), units.join());
});
