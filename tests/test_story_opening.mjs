import assert from 'node:assert/strict';
import test from 'node:test';
import { createChoiceOverlay } from '../frontend/src/adv/choice_overlay.js';
import { createStoryOpening, OPENINGS } from '../frontend/src/adv/story_opening.js';
import { MAX_OPENING_CHARS, pickSettings } from '../frontend/src/session_data.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';

function setup({ opening = '', save, request } = {}) {
  const doc = fakeDocument(), stage = doc.createElement('div');
  doc.body.appendChild(stage);
  const sent = [], log = [], notices = [];
  const overlay = createChoiceOverlay(stage, { onSelect: text => sent.push(text) });
  const h = { session: { id: 'a', settings: { advOpening: opening }, messages: [] } };
  const story = createStoryOpening({
    overlay, request, getSession: () => h.session, onNotice: (...notice) => notices.push(notice),
    save: save || (async text => { log.push(`save ${text}`); }),
    begin: () => log.push('begin'), focusInput: () => log.push('focus'),
  });
  const click = label => overlay.element.querySelectorAll('button').find(b => b.textContent.includes(label)).onclick({ stopPropagation() {} });
  return Object.assign(h, { overlay, story, sent, log, notices, click, box: () => overlay.element.querySelector('textarea') });
}

test('story opening: picking one stores it before the character speaks, and says nothing as the player', async () => {
  const h = setup();
  h.story.ask();
  h.click(OPENINGS[1]); await microtasks();
  assert.deepEqual(h.log, [`save ${OPENINGS[1]}`, 'begin']);
  assert.deepEqual([h.sent, h.overlay.isVisible()], [[], false]);
  h.overlay.show(['甲', '乙']); h.click('甲');
  assert.deepEqual(h.sent, ['甲'], 'ordinary choices are still said');
});

test('story opening: the player writes one and speaks first, or takes it back', async () => {
  const h = setup({ opening: '旧的' });
  h.story.ask();
  assert.equal(h.box().value, '旧的');
  h.box().value = ' 在天台 '; h.click('我先说'); await microtasks();
  assert.deepEqual(h.log, ['save 在天台', 'focus']);
  h.story.ask(); h.box().value = ''; h.click('从这里开始'); await microtasks();
  assert.equal(h.log.length, 2, 'nothing to begin with');
  h.click('我先说'); await microtasks();
  assert.deepEqual(h.log.slice(2), ['save ', 'focus']);
});

test('story opening: a failed save or another chat does not start anything', async () => {
  const failed = setup({ save: async () => { throw new Error('断网了'); } });
  failed.story.ask(); failed.click(OPENINGS[0]); await microtasks();
  assert.match(failed.notices[0][0], /断网了/);
  let stored;
  const moved = setup({ save: () => new Promise(resolve => { stored = resolve; }) });
  moved.story.ask(); moved.click(OPENINGS[0]);
  moved.session = { id: 'b', settings: {}, messages: [] };
  stored(); await microtasks();
  assert.deepEqual([failed.log, moved.log], [[], []]);
});

test('story opening: the model thinks of some for this character, and others when asked again', async () => {
  const asked = [], answers = [['在图书馆', '在天台'], new Error('断网了'), ['在海边', '在车站']];
  const h = setup({ request: async (url, options) => {
    asked.push([url, JSON.parse(options.body).avoid]);
    const answer = answers.shift();
    if (answer instanceof Error) throw answer;
    return { ideas: answer };
  } });
  h.story.ask();
  h.box().value = '写了一半';
  h.click('按角色想几个');
  assert.equal(h.overlay.isWaiting(), true);
  await microtasks();
  assert.deepEqual([h.overlay.choices, h.box().value], [['在图书馆', '在天台'], '写了一半']);
  h.click('换几个'); await microtasks();
  assert.match(h.notices[0][0], /断网了/);
  assert.deepEqual([h.overlay.choices, h.box().value], [['在图书馆', '在天台'], '写了一半'], 'a failure loses nothing');
  h.click('换几个'); await microtasks();
  assert.deepEqual(asked.map(([, avoid]) => avoid), [[], ['在图书馆', '在天台'], ['在图书馆', '在天台']]);
  assert.equal(asked[0][0], '/api/chat/sessions/a/opening-ideas');
  h.click('在车站'); await microtasks();
  assert.deepEqual(h.log, ['save 在车站', 'begin']);
});

test('story opening: those in the character pack come first, and are stored whole', async () => {
  const first = '放学后下起了雨。我抱着书包站在天台门口，看见玩家也没带伞，忍不住笑了。「……你也被困住了？真是没办法呢。」'.repeat(8);
  const pack = [{ title: '', text: first }, { title: '海边', text: '海风很大。' }];
  let answer = async () => ({ config: { openings: pack } });
  const h = setup({ request: async url => (h.asked = url, answer()) });
  h.session.settings.voiceProfileId = 7;
  await h.story.ask();
  assert.equal(h.asked, '/api/characters/7/behavior');
  assert.deepEqual(h.overlay.choices, [`${[...first].slice(0, 40).join('')}…`, '海边', ...OPENINGS.slice(0, 2)]);
  h.box().value = '写了一半';
  h.click('看别的');
  assert.deepEqual([h.overlay.choices, h.box().value], [OPENINGS.slice(2), '写了一半']);
  h.click('看别的');
  h.click('放学后'); await microtasks();
  assert.deepEqual(h.log, [`save ${first}`, 'begin']);
  h.session.settings.advOpening = first;
  await h.story.ask();
  assert.equal(h.box().value, '', 'a whole scene is not put in the small box');

  answer = async () => { throw new Error('断网了'); };
  await h.story.ask();
  assert.deepEqual([h.overlay.choices, h.notices], [OPENINGS, []]);
  answer = async () => { h.session = { id: 'b', settings: {}, messages: [] }; return { config: {} }; };
  h.overlay.clear();
  await h.story.ask();
  assert.equal(h.overlay.isVisible(), false, 'another chat was opened meanwhile');
});

test('story opening: ideas that arrive after leaving are dropped', async () => {
  let arrive;
  const h = setup({ request: () => new Promise(resolve => { arrive = resolve; }) });
  h.story.ask(); h.click('按角色想几个');
  h.overlay.clear();
  arrive({ ideas: ['在图书馆', '在天台'] }); await microtasks();
  assert.deepEqual([h.overlay.isVisible(), h.notices], [false, []]);
});

test('story opening: it is a setting of the chat with a bounded length', () => {
  const pick = advOpening => pickSettings({ advOpening }, { advOpening: '' }).advOpening;
  assert.deepEqual([pick('在躲雨'), pick(3), pick('雨'.repeat(MAX_OPENING_CHARS + 1))], ['在躲雨', '', '']);
});
