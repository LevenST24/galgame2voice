import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeClock, fakeDocument, Element, microtasks } from './helpers/adv_dom.mjs';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { buildRecallScript, startRecall } from '../frontend/src/adv/recall_runner.js';

const line = (index, zh, extra = {}) => ({
  index, zh, ja: `${zh}ja`, emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] }, ...extra,
});
const voiced = url => ({ status: 'ready', chunks: [{ index: 0, audio_url: url }] });
const chat = () => [
  { id: 'u1', role: 'user', content: '早' },
  { id: 'a1', role: 'assistant', lines: [line(0, '早安', { act: { scene: 'town/school' } })] },
  { id: 'u2', role: 'user', content: '去海边吧' },
  { id: 'a2', role: 'assistant', lines: [
    line(0, '好呀', { audio: voiced('/api/audio/a.wav') }),
    line(1, '出发', { act: { scene: 'town/sea', place: '月球', pose: 'b' } }),
  ] },
];

test('the script holds both sides of the chat, opens at the place of that time and skips what never happened', () => {
  const messages = chat();
  messages.splice(3, 0, { id: 'ux', role: 'user', content: '没发出去', failed: { error: 'x' } });
  messages.push({ id: 'a3', role: 'assistant', content: '旧的回答', japanese: '古い', audioUrls: ['/api/audio/o.wav'] });
  const before = structuredClone(messages);
  const { history, lines } = buildRecallScript(messages, 2);
  assert.deepEqual(history.map(m => m.id), ['u1', 'a1']);
  assert.deepEqual(lines.map(l => [l.index, l.role ?? 'her', l.zh]),
    [[0, 'user', '去海边吧'], [1, 'her', '好呀'], [2, 'her', '出发'], [3, 'her', '旧的回答']]);
  assert.equal(lines[0].act.scene, 'town/school');
  assert.deepEqual(lines[2].act, { scene: 'town/sea', pose: 'b' });
  assert.equal(lines[3].audio.status, 'ready');
  assert.equal(lines[3].audio.chunks[0].audio_url, '/api/audio/o.wav');
  assert.deepEqual(messages, before);
});

function mount(t, { playLine, picture } = {}) {
  const doc = fakeDocument();
  const previous = { document: globalThis.document, fetch: globalThis.fetch };
  globalThis.document = doc;
  const requests = [];
  globalThis.fetch = async (url) => { requests.push(String(url)); return new Response('{}', { status: 404 }); };
  class FakeImage extends Element {
    constructor() { super('img', doc); }
    decode() { return Promise.resolve(); }
  }
  const root = doc.createElement('div');
  doc.body.appendChild(root);
  const played = [];
  const audio = {
    ctx: null, isPaused: false, ensureContext() {}, lineProgress: () => null, getRms: () => 0, stopLine() {},
    playLine: (index, chunks) => { played.push(chunks[0].audio_url); return playLine ? playLine() : Promise.resolve('ended'); },
  };
  const session = { id: 's1', title: '海', settings: { advPrimaryLanguage: 'zh', advSubtitleLanguage: 'none', advTextCps: 0 }, messages: chat() };
  if (picture) session.messages[2].picture = picture;
  const before = structuredClone(session);
  const saved = [], exits = [], restarted = [];
  const handle = startRecall({
    messages: session.messages, from: 2, root, audio, documentObj: doc, auto: false,
    clock: fakeClock(), raf: () => 1, cancelRaf() {}, viewport: doc.createElement('div'), ImageClass: FakeImage,
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    onExit: () => exits.push('exit'), onRestart: next => restarted.push(next),
    stage: {
      getSession: () => session, getCharacter: () => ({ id: 7, name: '栞', work: 'town' }), voiceEnabled: () => true,
      loadPortrait: async () => null, saveSettings: patch => saved.push(patch),
      fetchBackgrounds: async () => ({ works: [], backgrounds: [] }),
    },
  });
  t.after(() => { handle.stop(); restarted.at(-1)?.stop(); Object.assign(globalThis, previous); });
  return { root, handle, played, session, before, saved, exits, restarted, requests };
}

test('it acts the stretch out line by line with the stored voice, and leaves the chat alone', async (t) => {
  const env = mount(t);
  const adv = await env.handle.ready;
  const shown = () => [env.root.querySelector('.adv-name-text')?.textContent, env.root.querySelector('.adv-primary-text').textContent];
  const seen = [];
  for (let i = 0; i < 40 && !env.root.querySelector('.adv-demo-end-actions')?.children.length; i++) {
    adv.action('advance'); // one press shows the whole line, the next moves on to a line still being typed
    const now = shown().join('：');
    if (adv.player.state !== 'input' && !now.endsWith('「') && !seen.includes(now)) seen.push(now);
    await microtasks();
  }
  assert.deepEqual(seen, ['我：去海边吧', '栞：「好呀」', '栞：「出发」']);
  assert.deepEqual(env.played, ['/api/audio/a.wav']);
  assert.deepEqual(env.session, env.before);
  assert.deepEqual(env.saved, []);
  assert.deepEqual(env.requests.filter(url => !url.includes('/portrait')), []);
  const labels = env.root.querySelectorAll('button').map(button => button.textContent);
  assert.ok(labels.includes('再看一遍') && labels.includes('回到记录') && labels.includes('退出重温'));
  assert.ok(!labels.some(label => label.includes('体验')));

  env.root.querySelectorAll('button').find(button => button.textContent === '再看一遍').click();
  await env.restarted[0].ready;
  assert.equal(env.restarted.length, 1);
  assert.deepEqual(env.exits, []);
  // 记录 goes back to the chat's own record, which is still open underneath.
  env.restarted[0].adv.action('log');
  assert.deepEqual(env.exits, ['exit']);
});

test('a picture shown back then stands on the stage again until the next thing the player says', async (t) => {
  const env = mount(t, { picture: 'abc.jpg' });
  const adv = await env.handle.ready;
  const card = () => env.root.querySelector('.adv-stage-picture');
  assert.equal(card()?.querySelector('img').src, '/audio/pictures/abc.jpg');
  adv.action('advance'); adv.action('advance');
  assert.ok(card(), 'it stays while the character answers');
  card().onclick({ stopPropagation() {} });
  assert.equal(card(), null);
  adv.textbox.showPicture('abc.jpg'); adv.textbox.showPicture('');
  assert.equal(card(), null);
});

test('记录 offers 「重温」 where an exchange begins, and hands over only what was already read', (t) => {
  const doc = fakeDocument();
  const previous = globalThis.document;
  globalThis.document = doc;
  t.after(() => { globalThis.document = previous; });
  const messages = chat();
  messages.unshift({ id: 'a0', role: 'assistant', lines: [line(0, '你来啦'), line(1, '坐')] });
  messages.push({ id: 'u3', role: 'user', content: '没人回' });
  const asked = [];
  const overlay = doc.createElement('div');
  createBacklog(overlay, {
    getSession: () => ({ id: 's1', messages, settings: {} }), getSettings: () => ({}), getCharacter: () => ({ name: '栞' }),
    getHiddenFrom: () => ({ messageIds: ['a2'], after: 0 }), controller: { on: () => () => {} },
    onRecall: request => asked.push(request),
  });
  const buttons = overlay.querySelectorAll('button').filter(button => button.textContent === '重温');
  assert.equal(buttons.length, 3, 'the greeting, 早 and 去海边吧; not a question without a reply');
  buttons[2].onclick({ stopPropagation() {} });
  assert.equal(asked[0].messages[asked[0].from].id, 'u2');
  assert.deepEqual(asked[0].messages.find(m => m.id === 'a2').lines.map(l => l.zh), ['好呀']);
});
