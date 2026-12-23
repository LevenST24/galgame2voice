// The home screen: continue, preview, listen, new chat, all chats, first-use steps and status.
import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument, fakeClock, microtasks } from './helpers/adv_dom.mjs';
import { hasFocus, textOf } from './helpers/app_page.mjs';
import { createTitleScreen, formatHomeTime } from '../frontend/src/adv/title.js';
import { showTitle } from '../frontend/src/adv/title_hook.js';

const NOW = new Date(2026, 9, 24, 22, 30), DAY = 86400000;
const READY = { modelLoaded: true, hasModel: true, model: { state: 'ok', label: '测试模型', connection: 'ok' },
  engine: { state: 'ready', base_url: 'http://127.0.0.1:9880' } };
const NO_MODEL = { modelLoaded: true, hasModel: false, model: { state: 'error', label: '未配置对话模型' },
  engine: { state: 'unavailable' } };
const LINE = { index: 1, zh: '去海边吧。', audio: { status: 'ready', chunks: [{ audio_url: '/fake.wav' }] } };
const session = (id, n = 0, extra) => ({ id, title: `对话${id}`, characterName: `角色${id}`, updatedAt: NOW - n * DAY,
  hasUserMessages: true, settings: { voiceProfileId: 7, advBackground: 'w/sea', advBgTime: 'night' },
  excerpt: { zh: `台词${id}` }, lastLine: `台词${id}`, background: '/fake.webp', ...extra });
const spoken = { excerpt: { zh: '去海边吧。', ja: '海へ。', user: '想去哪里？', messageId: 'm9', ts: +NOW, line: LINE } };
const CONTROLS = ['adv-layer-textbox', 'adv-layer-quickmenu', 'adv-app-tools', 'adv-art-status'];

async function openHome(t, { status = READY, active = 'a', now = () => NOW, hook, actions: extra, voice = true,
  sessions = [...'abcdefgh'].map((id, n) => session(id, n, n ? {} : spoken)) } = {}) {
  const doc = fakeDocument(), clock = fakeClock(), calls = [];
  const box = (parent, className) => Object.assign(parent.appendChild(doc.createElement('div')), { className });
  const stage = box(doc.body, 'adv-stage');
  for (const name of CONTROLS) box(stage, name);
  const root = box(stage, 'adv-layer-overlay');
  const h = { doc, clock, calls, stage, sessions, status, voice,
    characters: [{ id: 7, name: '角色甲' }, { id: 8, name: '角色乙' }],
    backgrounds: [{ key: 'w/sea', name: '海边' }, { key: 'w/room', name: '房间' }] };
  const log = name => (...args) => { calls.push([name, ...args]); };
  h.actions = { listSessions: () => sessions, getActiveId: () => active, listCharacters: () => h.characters,
    getBackgrounds: () => h.backgrounds, getStatus: async () => { calls.push(['status']); return h.status; },
    loadSession: log('load'), startNew: log('new'), startNewWith: log('newWith'), openSettings: log('settings'),
    openCharacters: log('characters'), stopExcerpt: log('stop'), chatWithShiori: log('shiori'),
    previewSession: async id => { calls.push(['preview', id]); active = id; },
    voiceEnabled: () => h.voice, setVoiceEnabled: on => { h.voice = on; calls.push(['voice', on]); },
    playExcerpt: e => {
      calls.push(['play', e.messageId, e.line.index]);
      return new Promise(done => { h.finish = done; });
    },
    startDemo: options => { h.demo = options; return {}; },
    subscribeSettings: fn => { h.settingsOpen = fn; return () => { h.settingsOpen = null; }; }, ...extra };
  const ui = hook ? showTitle(h.actions, { documentObj: doc, matchMedia: () => ({ matches: hook.reduced }) })
    : createTitleScreen(root, { actions: h.actions, documentObj: doc, clock, now });
  t.after(() => ui.destroy());
  const all = selector => ui.element.querySelectorAll(selector);
  Object.assign(h, { ui, all, q: selector => all(selector)[0] || null,
    text: selector => all(selector).map(textOf).join('|'),
    click: (selector, n = 0) => all(selector)[n].click(), last: () => calls.at(-1),
    recents: () => all('.home-recent').map(n => n.dataset.session),
    popover: pill => { h.click('.home-pill', pill); return h.text('.home-popover'); },
    pick(key, n) {
      h.click(`.home-pick-${key}`);
      const labels = all('.home-option').map(textOf);
      h.click('.home-option', n);
      return labels;
    },
    press: (key, extraKeys) => doc.activeElement.dispatchEvent({ type: 'keydown', key, ...extraKeys }),
    async poll(next = h.status) {
      h.status = next;
      clock.tick(5000); await microtasks();
    } });
  if (!hook) ui.open();
  await microtasks();
  return h;
}

test('home shows the last exchange, continues it and gives the stage back', async t => {
  const h = await openHome(t);
  assert.equal(h.text('.home-meta'), '角色a · 对话a · 今天 22:30');
  assert.deepEqual(['.home-you', '.home-quote', '.home-ja', '.home-continue'].map(h.text),
    ['你：想去哪里？', '「去海边吧。」', '海へ。', '接着聊 →']);
  hasFocus(h.q('.home-continue'));
  const inert = () => CONTROLS.map(name => h.stage.querySelector(`.${name}`).inert);
  assert.deepEqual([h.stage.classList.contains('is-home'), ...inert()], Array(5).fill(true));
  h.click('.home-continue');
  assert.deepEqual(h.last(), ['load', 'a']);
  assert.deepEqual([h.ui.isOpen, h.stage.classList.contains('is-home'), ...inert()], Array(6).fill(false));
  assert.equal(h.clock.timers.size, 0);
});

test('home names chats by character and title, leaving out placeholders and repeats', async t => {
  const h = await openHome(t, { active: null, sessions: [
    session('a', 0, { title: '一起去神社吧…', excerpt: { ja: '行こう', user: '一起去神社吧，明天早上' } }),
    session('b', 1, { title: '期末复习' }), session('c', 2, { title: '新对话' }),
    session('d', 3, { characterName: '', title: '🌙夜聊' }), session('e', 4)] });
  assert.deepEqual(h.calls.find(([name]) => name === 'preview'), ['preview', 'a'], 'the newest chat goes on stage');
  assert.deepEqual([h.text('.home-meta'), h.text('.home-quote'), h.text('.home-ja')], ['角色a · 今天 22:30', '「行こう」', '']);
  assert.deepEqual(h.all('.home-recent').map(n => n.getAttribute('aria-label')),
    ['切换到角色b：期末复习', '切换到角色c', '切换到🌙夜聊']);
  assert.deepEqual(h.all('.home-avatar').map(n => n.textContent), ['角', '角', '🌙']);
  const quiet = await openHome(t, { sessions: [session('a', 0, { excerpt: {} })] });
  assert.deepEqual([quiet.text('.home-quote'), quiet.q('.home-recents').hidden], ['「从这一刻，开始你们的故事。」', true]);
  const empty = await openHome(t, { sessions: [] });
  empty.click('.home-continue');
  assert.deepEqual(empty.last(), ['new']);
});

test('times read as today, yesterday, weekday or date', () => {
  for (const [args, expected] of [[[2026, 9, 24, 2, 4], '今天 02:04'], [[2026, 9, 23, 22, 14], '昨天 22:14'],
    [[2026, 9, 18], '周日'], [[2026, 9, 17], '10月17日'], [[2025, 9, 3], '2025年10月3日'], [[NaN], '']]) {
    assert.equal(formatHomeTime(new Date(...args), NOW), expected);
  }
  assert.equal(formatHomeTime(new Date(2025, 11, 31, 23), new Date(2026, 0, 1)), '昨天 23:00');
  assert.equal(formatHomeTime(null), '');
});

test('a recent chat is previewed in place, swapping with the one shown, and a failure swaps back', async t => {
  let settlePreview;
  const h = await openHome(t, { actions: { previewSession: id => (id === 'a' ? null
    : new Promise(resolve => { settlePreview = resolve; })) } });
  assert.deepEqual(h.recents(), ['b', 'c', 'd']);
  h.click('.home-recent');
  assert.deepEqual([h.ui.isOpen, h.text('.home-quote'), ...h.recents()], [true, '「台词b」', 'a', 'c', 'd']);
  assert.equal(h.ui.element.getAttribute('aria-busy'), 'true');
  settlePreview(false); await microtasks();
  assert.deepEqual([h.ui.element.getAttribute('aria-busy'), h.text('.home-quote'), ...h.recents()],
    [null, '「去海边吧。」', 'b', 'c', 'd']);
  h.click('.home-recent');
  h.click('.home-new');
  settlePreview(); await microtasks();
  assert.ok(h.q('.home-start'), 'a late preview does not close the new-chat page');
  h.click('.home-cancel');
  h.click('.home-recent');
  h.click('.home-all');
  settlePreview(); await microtasks();
  assert.deepEqual([h.ui.loadScreen.hidden, h.q('.home-recents').hidden], [false, true]);
  h.click('.adv-title-back');
  h.click('.home-recent', 1);
  h.click('.home-continue');
  assert.deepEqual(h.last(), ['load', 'c'], 'continue enters the clicked chat before its preview is done');
  settlePreview(false); await microtasks();
  assert.equal(h.ui.isOpen, false);
});

test('the line can be heard and stopped, and falls silent when settings open or home closes', async t => {
  const h = await openHome(t);
  const label = () => h.text('.home-listen');
  const listen = () => { h.click('.home-listen'); assert.deepEqual([label(), h.last()], ['■ 停止', ['play', 'm9', 1]]); };
  for (const stop of [() => h.click('.home-listen'), () => h.click('.home-gear'), () => h.settingsOpen(true),
    () => { h.popover(0); h.click('.home-link'); }]) {
    listen();
    stop();
    assert.ok(h.calls.slice(-2).some(([name]) => name === 'stop'));
    assert.equal(label(), '▶ 试听这句');
  }
  h.finish('failed'); await microtasks();
  assert.equal(label(), '▶ 试听这句', 'an old replay that ends late changes nothing');
  listen();
  h.finish('ended'); await microtasks();
  assert.equal(label(), '▶ 试听这句');
  listen();
  h.finish('failed'); await microtasks();
  assert.deepEqual([h.text('.home-listen'), h.text('.home-listen-note')], ['', '这句语音已过期或不可用']);
  for (const [voice, excerpt] of [[false, {}], [true, { ts: NOW - 7 * DAY - 1 }],
    [true, { line: { ...LINE, audio: { status: 'ready', chunks: [] } } }]]) {
    const sessions = [session('a', 0, { excerpt: { ...spoken.excerpt, ...excerpt } })];
    const silent = await openHome(t, { voice, sessions });
    assert.equal(silent.text('.home-listen'), '');
  }
  const closing = await openHome(t);
  closing.click('.home-listen');
  closing.ui.close();
  assert.deepEqual(closing.last(), ['stop']);
});

test('a new chat starts with the picked character, place and time', async t => {
  const h = await openHome(t);
  h.click('.home-new');
  assert.deepEqual(h.pick('voiceProfileId', 1), ['角色甲', '角色乙']);
  assert.deepEqual(h.pick('advBackground', 2), ['默认背景', '海边', '房间']);
  assert.deepEqual(h.pick('advBgTime', 1), ['自动（跟随时间）', '白天', '傍晚', '夜晚']);
  h.click('.home-start');
  assert.deepEqual(h.last(), ['newWith', { voiceProfileId: 8, advBackground: 'w/room', advBgTime: 'day' }]);
  assert.equal(h.ui.isOpen, false);
});

test('a new chat offers the places of the character\'s work and drops picks that no longer fit', async t => {
  const h = await openHome(t);
  h.characters = [{ id: 7, name: '甲', work: 'a' }, { id: 8, name: '乙', work: 'b' }, { id: 9, name: '丙', work: 'none' }];
  h.backgrounds = [{ key: 'w/sea', name: '甲海边', work: 'a' }, { key: 'b/sea', name: '乙海边', work: 'b' }];
  h.click('.home-new');
  assert.deepEqual(h.pick('advBackground', 1), ['默认背景', '甲海边']);
  h.pick('voiceProfileId', 1);
  assert.deepEqual([h.text('.home-pick-advBackground'), ...h.pick('advBackground', 1)], ['默认背景 ▾', '默认背景', '乙海边']);
  h.pick('voiceProfileId', 2);
  assert.deepEqual([h.text('.home-pick-advBackground'), ...h.pick('advBackground', 0)],
    ['默认背景 ▾', '默认背景', '甲海边', '乙海边']);
  h.characters = h.characters.slice(0, 1);
  h.settingsOpen(false); await microtasks();
  assert.equal(h.text('.home-pick-voiceProfileId'), '选择角色 ▾');
  h.click('.home-start');
  assert.deepEqual(h.last(), ['newWith', { voiceProfileId: null, advBackground: '', advBgTime: 'night' }]);
});

test('Escape closes one layer per press, not while composing, and polling keeps an open list', async t => {
  const h = await openHome(t);
  h.click('.home-new');
  h.click('.home-pick-voiceProfileId');
  const option = h.all('.home-option')[1];
  option.focus();
  await h.poll({ ...READY, engine: { state: 'starting' } });
  hasFocus(option, 'a status change does not rebuild the page under the player');
  h.press('Escape', { isComposing: true });
  h.press('Escape', { keyCode: 229 });
  assert.ok(h.q('.home-dropdown'));
  h.press('Escape');
  h.press('Escape', { repeat: true });
  assert.equal(h.text('.home-dropdown'), '');
  hasFocus(h.q('.home-pick-voiceProfileId'));
  h.popover(0);
  h.press('Escape');
  assert.equal(h.text('.home-popover'), '');
  assert.ok(h.q('.home-start'));
  h.click('.home-pick-advBgTime');
  h.popover(1);
  h.ui.element.click();
  assert.deepEqual([h.text('.home-dropdown'), h.text('.home-popover')], ['', ''], 'a click outside closes them too');
  h.q('.home-start').focus();
  h.press('Escape');
  assert.ok(h.q('.home-continue'));
  h.press('Escape');
  assert.equal(h.ui.isOpen, true);
});

test('all chats are shown six to a page and keep the player\'s place while the list changes', async t => {
  let now = NOW;
  const h = await openHome(t, { now: () => now });
  h.click('.home-all');
  const slots = () => h.all('.adv-title-slot').map(n => n.getAttribute('data-session')).join('');
  assert.deepEqual([slots(), textOf(h.q('.adv-title-slot'))], ['abcdef', '对话a角色a台词a今天 22:30角']);
  const first = h.q('.adv-title-slot');
  hasFocus(first);
  now = new Date(+NOW + DAY); await h.poll();
  hasFocus(first, 'an unchanged list keeps its buttons');
  assert.equal(first.querySelector('.adv-title-slot-date').textContent, '昨天 22:30');
  h.sessions[0].title = '改了名'; await h.poll();
  assert.deepEqual([h.doc.activeElement.getAttribute('data-session'), first.isConnected], ['a', false]);
  h.sessions.shift(); await h.poll();
  assert.equal(slots(), 'bcdefg');
  h.click('.adv-title-page-next');
  assert.deepEqual([slots(), h.text('.adv-title-page-info')], ['h', '第 2 / 2 页 · 共 7 个会话']);
  h.sessions.pop(); await h.poll();
  assert.deepEqual([slots(), h.text('.adv-title-page-info')], ['bcdefg', '第 1 / 1 页 · 共 6 个会话']);
  const pictures = h.all('.adv-title-thumb-image');
  assert.equal(pictures[0].src, '/fake.webp');
  h.click('.adv-title-slot', 2);
  assert.deepEqual([h.last(), h.ui.isOpen, pictures[0].src], [['load', 'd'], false, '']);
});

test('late pictures and names appear without taking focus from a recent chat', async t => {
  let picture = null, now = NOW;
  const h = await openHome(t, { now: () => now, sessions: ['a', 'b'].map(id => session(id, 0, { characterName: '' })),
    actions: { getAvatar: async () => picture } });
  const recent = h.q('.home-recent');
  recent.focus();
  picture = { rect: { x: 200, y: 100, width: 400, height: 360 }, crop: { left: 100, top: 50 },
    layers: [{ file: '/face.webp', rect: { x: 300, y: 150, width: 400, height: 300 } }] };
  now = new Date(+NOW + DAY); await h.poll();
  assert.deepEqual([h.text('.home-time'), h.text('.home-recent-time')], [' · 昨天 22:30', '昨天 22:30'], 'after midnight');
  const img = h.q('.home-avatar').querySelector('img');
  assert.deepEqual([img.src, img.style.left, img.style.top, img.style.width], ['/face.webp', '0%', '0%', '100%']);
  hasFocus(recent);
  img.onerror();
  assert.equal(h.q('.home-avatar').textContent, '对');
  h.sessions[0].characterName = '白雪乃爱'; await h.poll();
  assert.equal(h.text('.home-meta'), '白雪乃爱 · 对话a · 昨天 22:30');
});

const fresh = extra => session('a', 0, { hasUserMessages: false, settings: { voiceProfileId: null }, ...extra });

test('first use walks through model, voice and character, and text only can be undone', async t => {
  const h = await openHome(t, { status: NO_MODEL, sessions: [fresh()] });
  const done = () => h.all('.home-step').map(n => Number(n.classList.contains('is-done'))).join('');
  assert.deepEqual([h.text('.home-first-title'), done(), h.text('.home-continue')],
    ['配好一个对话模型，就能开始聊天', '000', '']);
  hasFocus(h.q('.home-step-pending'));
  for (const [i, call] of [[0, ['settings', 'models']], [1, ['settings', 'inference']], [2, ['characters']]]) {
    h.click('.home-step-button', i);
    assert.deepEqual(h.last(), call);
  }
  h.click('.home-text-only');
  assert.deepEqual([h.last(), done(), h.text('.home-text-only')], [['voice', false], '010', '✓ 暂时只用文字']);
  await h.poll({ ...READY, model: { state: 'ok', label: 'x' } });
  assert.deepEqual([h.text('.home-first-title'), done(), h.text('.home-continue')],
    ['对话模型已配好，可以开始聊天了', '110', '开始聊天']);
  h.click('.home-text-only');
  assert.deepEqual([h.last(), done(), h.text('.home-text-only')], [['voice', true], '110', '']);
  h.characters = []; await h.poll();
  assert.match(h.text('.home-step'), /还没有角色/);
  assert.equal(h.text('.home-step-button'), '去设置|去设置|去导入');
  h.sessions[0].settings.voiceProfileId = 9;
  h.characters = [{ id: 7, name: '甲' }]; await h.poll();
  assert.equal(done(), '110', 'a character id left from an earlier install is not a choice');
  h.sessions[0].settings.voiceProfileId = 7; await h.poll();
  assert.deepEqual([h.text('.home-first-title'), h.text('.home-continue')], ['', '开始聊天']);
});

test('first use offers the built-in character and the demo until a character is chosen', async t => {
  const engine = { state: 'unavailable', directory_configured: true };
  const h = await openHome(t, { status: { ...READY, engine }, sessions: [fresh()] });
  h.characters = [{ id: 1, name: '澄川 栞', isBuiltin: true, textOnly: true }]; await h.poll();
  h.click('.home-step-button', 1);
  assert.deepEqual(h.last(), ['settings', 'dashboard'], 'an engine folder that is set only needs starting');
  assert.deepEqual([h.q('.home-demo-showcase').hidden, h.q('.home-demo-btn').hidden], [false, true]);
  for (const button of ['.home-demo-chat', '.home-continue']) {
    h.click(button);
    assert.equal(h.last()[0], 'shiori');
    assert.equal(h.ui.isOpen, true);
  }
  h.click('.home-demo-start');
  const reads = h.calls.length;
  await h.poll();
  await h.ui.refresh();
  assert.equal(h.calls.length, reads, 'home rests while the demo plays');
  h.demo.onExit(); await h.poll();
  hasFocus(h.q('.home-demo-start'));
  assert.ok(h.calls.length > reads);
  h.sessions[0].settings.voiceProfileId = 1; await h.poll();
  assert.deepEqual([h.q('.home-demo-showcase').hidden, h.q('.home-demo-btn').hidden], [true, false]);
  h.click('.home-demo-btn');
  h.demo.onEnterChat();
  assert.equal(h.ui.isOpen, false);
});

test('a key that can no longer be read asks to be entered again and keeps the old chat within reach', async t => {
  const h = await openHome(t, { status: { ...NO_MODEL, model: { state: 'error', apiKeyUnreadable: true } } });
  assert.match(h.text('.home-first-title'), /换了电脑或账户.*密钥需要重新填写/);
  assert.match(h.popover(0), /密钥需要重新填写/);
  h.click('.home-existing');
  assert.deepEqual(h.last(), ['load', 'a']);
});

test('the chat and voice pills say what is wrong and lead to the right settings', async t => {
  const h = await openHome(t);
  const model = extra => ({ ...READY, model: { ...READY.model, ...extra } });
  const engine = (state, extra) => ({ ...READY, engine: { state, ...extra } });
  for (const [pill, status, dot, label, detail, tab, notice = ''] of [
    [0, READY, 'ok', '对话 可用', /测试模型/, 'models'],
    [0, model({ connection: null }), 'ok', '对话 已配置', /还没测试过连通性/, 'models'],
    [0, model({ connection: 'checking' }), 'warn', '对话 检查中', /测试模型/, 'models'],
    [0, model({ state: 'error', connection: 'failed', title: '上次测试未通过' }), 'bad', '对话 连接失败', /上次测试未通过/, 'models'],
    [0, model({ readFailed: true }), 'warn', '对话 状态未确认', /测试模型/, 'models'],
    [0, NO_MODEL, 'bad', '对话 未设置', /未配置对话模型/, 'models'],
    [1, READY, 'ok', '语音 可用', /127\.0\.0\.1:9880/, 'inference'],
    [1, engine('starting'), 'warn', '语音 启动中', /先用文字/, 'inference', /正在启动/],
    [1, engine('loading_slow', { message: '无需反复重启' }), 'warn', '语音 加载较慢', /无需反复重启/, 'inference', /加载较慢/],
    [1, engine('checking'), 'warn', '语音 待确认', /先用文字/, 'inference', /正在核对/],
    [1, engine('failed', { message: '显存不足', directory_configured: true }), 'bad', '语音 未连接', /显存不足/, 'dashboard', /未连接/],
    ['off', READY, 'warn', '语音 已关闭', /自动播放语音（全局）/, 'experience', /已关闭语音播放/],
    ['off', engine('failed'), 'bad', '语音 未连接', /已关闭自动播放语音/, 'inference', /未连接/],
  ]) {
    h.voice = pill !== 'off';
    await h.poll(status);
    const n = pill === 0 ? 0 : 1, node = h.all('.home-pill')[n];
    assert.equal(node.getAttribute('aria-label'), label);
    assert.equal(node.querySelector('.home-dot').className, `home-dot ${dot}`);
    if (notice) assert.match(h.text('.home-notice'), notice); else if (pill) assert.equal(h.text('.home-notice'), '');
    assert.match(h.popover(n), detail);
    h.click('.home-link');
    assert.deepEqual(h.last(), ['settings', tab], label);
  }
});

test('home checks every five seconds while visible, and late answers never change a newer view', async t => {
  const h = await openHome(t);
  const reads = () => h.calls.filter(([name]) => name === 'status').length;
  h.clock.tick(4999); await microtasks();
  assert.equal(reads(), 1);
  h.clock.tick(1); await microtasks();
  assert.equal(reads(), 2);
  h.doc.hidden = true; await h.poll();
  assert.equal(reads(), 2);
  h.doc.hidden = false;
  h.doc.dispatchEvent({ type: 'visibilitychange' }); await microtasks();
  assert.equal(reads(), 3);
  const answers = [];
  h.actions.getStatus = () => new Promise(resolve => answers.push(resolve));
  h.ui.refresh();
  h.ui.close();
  h.ui.open();
  h.ui.refresh();
  assert.equal(answers.length, 2, 'one check for each time home opened');
  assert.match(h.text('.home-pill'), /检查中.*待确认/);
  answers[0](NO_MODEL); await microtasks();
  h.ui.refresh();
  assert.equal(answers.length, 2);
  answers[1](READY); await microtasks();
  assert.match(h.text('.home-pill'), /对话 可用.*语音 可用/);
  h.ui.refresh();
  h.ui.close();
  answers[2](NO_MODEL); await microtasks();
  assert.deepEqual([h.ui.isOpen, h.ui.element.hidden, h.clock.timers.size], [false, true, 0]);
});

test('entering chat fades home out and frees its pictures afterwards; reduced motion skips the fade', async t => {
  const picture = { rect: { x: 0, y: 0, width: 9, height: 9 }, layers: [{ file: '/a.webp', width: 9 }] };
  for (const reduced of [false, true]) {
    const h = await openHome(t, { hook: { reduced }, actions: { getAvatar: async () => picture } });
    const fades = [];
    h.ui.element.animate = () => ({ finished: new Promise(resolve => fades.push(resolve)), cancel() {} });
    h.click('.home-recent'); await microtasks();
    assert.equal(fades.length, 0, 'a preview does not fade');
    const image = h.q('.home-avatar').querySelector('img');
    h.click('.home-continue');
    assert.deepEqual(h.last(), ['load', 'b']);
    if (!reduced) {
      assert.deepEqual([h.ui.element.hidden, h.ui.element.inert, image.src], [false, true, '/a.webp']);
      fades[0](); await microtasks();
    }
    assert.deepEqual([fades.length, h.ui.element.hidden, image.src], [reduced ? 0 : 1, true, '']);
    h.ui.open(); await microtasks();
    assert.deepEqual([h.ui.element.hidden, Boolean(h.ui.element.inert)], [false, false]);
  }
});
