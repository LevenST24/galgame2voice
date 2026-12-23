import assert from 'node:assert/strict';
import test from 'node:test';
import { buildRecallScript, startRecall } from '../frontend/src/adv/recall_runner.js';
import { Element, fakeClock, fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { openLog, ready } from './helpers/adv_log_app.mjs';

const line = (index, zh, extra = {}) => ({
  index, zh, ja: `${zh}ja`, emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] }, ...extra });
const chat = () => [
  { id: 'u1', role: 'user', content: '早' },
  { id: 'a1', role: 'assistant', lines: [line(0, '早安', { act: { scene: 'town/school' } })] },
  { id: 'u2', role: 'user', content: '去海边吧', picture: 'abc.jpg' },
  { id: 'a2', role: 'assistant', lines: [
    line(0, '好呀', { audio: ready(0, '/api/audio/a.wav') }),
    line(1, '出发', { act: { scene: 'town/sea', place: '月球', pose: 'b' } }),
  ] },
];

test('the script holds both sides of the chat, opens at the place of that time and skips what never happened', () => {
  const messages = chat();
  messages.splice(3, 0, { id: 'ux', role: 'user', content: '没发出去', failed: { error: 'x' } });
  messages.push({ id: 'a3', role: 'assistant', content: '旧的回答', japanese: '古い', audioUrls: ['/api/audio/o.wav'] });
  const { history, lines } = buildRecallScript(messages, 2);
  assert.deepEqual(history.map(m => m.id), ['u1', 'a1']);
  assert.deepEqual(lines.map(l => [l.index, l.role ?? 'her', l.zh]),
    [[0, 'user', '去海边吧'], [1, 'her', '好呀'], [2, 'her', '出发'], [3, 'her', '旧的回答']]);
  assert.equal(lines[0].act.scene, 'town/school');
  assert.deepEqual(lines[2].act, { scene: 'town/sea', pose: 'b' });
  assert.equal(lines[3].audio.chunks[0].audio_url, '/api/audio/o.wav');
});

test('it acts the stretch out line by line with the stored voice, and leaves the chat alone', async t => {
  const doc = fakeDocument(), root = doc.createElement('div'), { document, fetch } = globalThis;
  const played = [], saved = [], exits = [], restarted = [], requests = [], seen = [];
  doc.body.appendChild(root);
  globalThis.document = doc;
  globalThis.fetch = async url => {
    requests.push(String(url));
    return new Response('{}', { status: 404 });
  };
  class ImageClass extends Element {
    constructor() { super('img', doc); }
    decode() { return Promise.resolve(); }
  }
  const settings = { advPrimaryLanguage: 'zh', advSubtitleLanguage: 'none', advTextCps: 0 };
  const session = { id: 's1', title: '海', messages: chat(), settings }, before = structuredClone(session);
  const playLine = async (_index, chunks) => {
    played.push(chunks[0].audio_url);
    return 'ended';
  };
  const handle = startRecall({ messages: session.messages, from: 2, root, documentObj: doc, auto: false, ImageClass,
    audio: { ensureContext() {}, lineProgress: () => null, getRms: () => 0, stopLine() {}, playLine },
    clock: fakeClock(), raf: () => 1, cancelRaf() {}, viewport: doc.createElement('div'),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    onExit: () => exits.push('exit'), onRestart: next => restarted.push(next),
    stage: { getSession: () => session, getCharacter: () => ({ id: 7, name: '栞' }), voiceEnabled: () => true,
      loadPortrait: async () => null, saveSettings: patch => saved.push(patch),
      fetchBackgrounds: async () => ({ works: [], backgrounds: [] }) } });
  t.after(() => {
    handle.stop();
    restarted.at(-1)?.stop();
    Object.assign(globalThis, { document, fetch });
  });
  const adv = await handle.ready, text = selector => root.querySelector(selector)?.textContent;
  assert.equal(root.querySelector('.adv-stage-picture').querySelector('img').src, '/audio/pictures/abc.jpg');
  for (let i = 0; i < 40 && !root.querySelector('.adv-demo-end-actions')?.children.length; i += 1) {
    adv.action('advance');
    const now = `${text('.adv-name-text')}：${text('.adv-primary-text')}`;
    if (adv.player.state !== 'input' && !now.endsWith('「') && !seen.includes(now)) seen.push(now);
    await microtasks();
  }
  assert.deepEqual(seen, ['我：去海边吧', '栞：「好呀」', '栞：「出发」']);
  assert.deepEqual([played, session, saved], [['/api/audio/a.wav'], before, []]);
  const asked = requests.filter(url => !url.includes('/portrait'));
  assert.deepEqual(asked, [], 'neither the model nor the voice engine is asked');
  root.querySelectorAll('button').find(button => button.textContent === '再看一遍').click();
  await restarted[0].ready;
  assert.deepEqual(exits, []);
  restarted[0].adv.action('log');
  assert.deepEqual(exits, ['exit'], '记录 goes back to the record of the chat');
});

test('记录 offers 「重温」 where an exchange begins, and hands over only what was already read', t => {
  const messages = [{ id: 'a0', role: 'assistant', lines: [line(0, '你来啦'), line(1, '坐')] }, ...chat(),
    { id: 'u3', role: 'user', content: '没人回' }];
  const asked = [];
  const { all } = openLog(t, { id: 's1', messages }, { getHiddenFrom: () => ({ messageIds: ['a2'], after: 0 }),
    onRecall: request => asked.push(request) });
  const buttons = all('button').filter(button => button.textContent === '重温');
  assert.equal(buttons.length, 3, 'the greeting, 早 and 去海边吧; not a question without a reply');
  buttons[2].click();
  assert.equal(asked[0].messages[asked[0].from].id, 'u2');
  assert.deepEqual(asked[0].messages.find(m => m.id === 'a2').lines.map(l => l.zh), ['好呀']);
});
