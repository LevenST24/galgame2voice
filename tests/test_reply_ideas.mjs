import assert from 'node:assert/strict';
import test from 'node:test';
import { createChoiceOverlay } from '../frontend/src/adv/choice_overlay.js';
import { createReplyIdeas } from '../frontend/src/adv/reply_ideas.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';

function setup() {
  const doc = fakeDocument(), stage = doc.createElement('div');
  doc.body.appendChild(stage);
  const sent = [], notices = [], requests = [];
  const overlay = createChoiceOverlay(stage, { onSelect: text => sent.push(text) });
  const session = { id: 'a/b', settings: { voiceProfileId: 7 }, messages: [{}] };
  const ideas = createReplyIdeas({
    overlay, getSession: () => session, onNotice: (...notice) => notices.push(notice),
    request: (url, options) => new Promise((resolve, reject) => {
      requests.push({ url, body: JSON.parse(options.body), answer: list => resolve({ ideas: list }), fail: m => reject(new Error(m)) });
    }),
  });
  const button = label => overlay.element.querySelectorAll('button').find(b => b.textContent.includes(label));
  return { overlay, ideas, session, sent, notices, requests, click: label => button(label).onclick({ stopPropagation() {} }) };
}

test('reply ideas: a note stands in until the lines arrive, and one tap says the line', async () => {
  const h = setup();
  h.ideas.ask(); h.ideas.ask();
  assert.equal(h.requests.length, 1, 'a second press while waiting asks nothing');
  assert.equal(h.requests[0].url, '/api/chat/sessions/a%2Fb/reply-ideas');
  assert.deepEqual(h.requests[0].body, { voice_profile_id: 7, avoid: [] });
  assert.match(h.overlay.element.children[0].textContent, /正在想/);
  h.requests[0].answer(['甲', '乙', '丙']); await microtasks();
  assert.deepEqual(h.overlay.choices, ['甲', '乙', '丙']);
  h.click('乙');
  assert.deepEqual(h.sent, ['乙']);
  assert.equal(h.overlay.isVisible(), false);
});

test('reply ideas: 换一批 leaves out what was offered for this moment only, 自己写 puts them away', async () => {
  const h = setup();
  h.ideas.ask(); h.requests[0].answer(['甲', '乙']); await microtasks();
  h.click('换一批');
  assert.deepEqual(h.requests[1].body.avoid, ['甲', '乙']);
  h.requests[1].answer(['丙', '丁']); await microtasks();
  h.click('换一批');
  assert.deepEqual(h.requests[2].body.avoid, ['甲', '乙', '丙', '丁']);
  h.requests[2].answer(['戊', '己']); await microtasks();
  h.click('自己写');
  assert.deepEqual([h.overlay.isVisible(), h.overlay.element.hidden, h.sent], [false, true, []]);
  h.session.messages.push({});
  h.ideas.ask();
  assert.deepEqual(h.requests[3].body.avoid, []);
});

test('reply ideas: an answer that comes after the player moved on is dropped', async () => {
  const h = setup();
  h.ideas.ask(); h.overlay.clear();
  h.ideas.ask();
  h.requests[0].answer(['旧', '旧的']); await microtasks();
  assert.equal(h.overlay.isWaiting(), true, 'the newer request still stands');
  h.overlay.clear();
  h.requests[1].fail('断了'); await microtasks();
  assert.deepEqual([h.overlay.isVisible(), h.notices], [false, []]);
});

test('reply ideas: a failure puts the note away and says why', async () => {
  const h = setup();
  h.ideas.ask(); h.requests[0].fail('没能想出来：密钥无效。'); await microtasks();
  h.ideas.ask(); h.requests[1].answer(['只有一句']); await microtasks();
  assert.deepEqual(h.notices, [['没能想出来：密钥无效。', 'error'], ['这次没想出合适的话，再点一次试试。', 'error']]);
  assert.deepEqual([h.overlay.isWaiting(), h.overlay.element.hidden], [false, true]);
});
