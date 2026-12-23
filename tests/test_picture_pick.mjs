import assert from 'node:assert/strict';
import test from 'node:test';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { createPicturePick, showStoredPicture } from '../frontend/src/adv/picture_pick.js';
import { mapBackendMessage } from '../frontend/src/session_sync.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { conversationHarness } from './helpers/js_a_cases.mjs';

const NAME = `${'a'.repeat(32)}.jpg`;
const photo = { type: 'image/png' };

function setup(t, { shrink = async () => ({ type: 'image/jpeg' }), where = 'open' } = {}) {
  const before = globalThis.document;
  const doc = globalThis.document = fakeDocument();
  t.after(() => { globalThis.document = before; });
  const handlers = new Map(), notices = [], uploads = [];
  let changes = 0;
  const pick = createPicturePick({
    shrink, isOpen: () => where === 'open', isAway: () => where === 'away', onNotice: m => notices.push(m), onChange: () => { changes += 1; },
    listen: (target, type, run) => handlers.set(`${target === doc ? 'page' : target.type}:${type}`, run),
    request: (url, options) => new Promise((resolve, reject) => uploads.push({ url, options, resolve, reject })),
  });
  const paste = (files, text = '') => {
    let kept = false;
    const taken = pick.paste({ clipboardData: { files, getData: () => text }, preventDefault() { kept = true; } });
    return taken && kept;
  };
  const drop = (files, event = {}) => {
    let kept = false;
    const dragged = { target: null, dataTransfer: { types: ['Files'], files }, preventDefault() { kept = true; }, ...event };
    handlers.get('page:dragover')(dragged);
    handlers.get('page:drop')(dragged);
    return kept;
  };
  return { drop, pick, handlers, notices, uploads, paste, changes: () => changes };
}

test('a pasted picture is stored first, and one tap takes it off', async t => {
  const h = setup(t);
  assert.equal(h.paste([photo]), true);
  await microtasks();
  assert.equal(h.pick.loading, true);
  assert.equal(h.uploads[0].url, '/api/chat/pictures');
  h.uploads[0].resolve({ name: NAME }); await microtasks();
  assert.deepEqual([h.pick.name, h.pick.loading, h.changes()], [NAME, false, 1]);
  assert.equal(h.pick.button.title, '去掉这张照片');
  h.handlers.get('button:click')({ stopPropagation() {} });
  assert.deepEqual([h.pick.name, h.pick.button.title], ['', '给对方看照片']);
});

test('copied text wins over the picture that comes with it, and other files are left alone', t => {
  const h = setup(t);
  assert.equal(h.paste([photo], '一段文字'), false);
  assert.equal(h.paste([{ type: 'application/pdf' }]), false);
  assert.equal(h.pick.loading, false);
});

test('a file that cannot be opened or stored says so and leaves nothing behind', async t => {
  const bad = setup(t, { shrink: async () => { throw new Error('decode'); } });
  bad.paste([photo]); await microtasks();
  assert.match(bad.notices[0], /打不开/);
  const full = setup(t);
  full.paste([photo]); await microtasks();
  full.uploads[0].reject(new Error('磁盘满了')); await microtasks();
  assert.deepEqual([full.notices, full.pick.name, full.pick.loading], [['磁盘满了'], '', false]);
});

test('a file dropped anywhere never takes the page away from the chat', async t => {
  const open = setup(t);
  assert.equal(open.drop([photo]), true); await microtasks();
  assert.equal(open.uploads.length, 1);
  // Text, a field that takes files itself, and a character pack another page has taken.
  assert.equal(open.drop([], { dataTransfer: { types: ['text/plain'], files: [] } }), false);
  assert.equal(open.drop([photo], { target: { closest: () => ({}) } }), false);
  open.drop([photo], { defaultPrevented: true }); await microtasks();
  assert.equal(open.uploads.length, 1);

  const heic = setup(t, { shrink: async () => { throw new Error('decode'); } });
  assert.equal(heic.drop([{ type: '', name: 'a.heic' }]), true); await microtasks();
  assert.match(heic.notices[0], /打不开/);

  const busy = setup(t, { where: 'busy' });
  assert.equal(busy.drop([photo]), true);
  assert.deepEqual([busy.notices, busy.uploads.length], [['轮到你说话时，再把照片拖进来'], 0]);
  const away = setup(t, { where: 'away' });
  assert.equal(away.drop([photo]), true);
  assert.deepEqual([away.notices, away.uploads.length], [[], 0]);
});

test('an upload that ends after switching chats is dropped', async t => {
  const h = setup(t);
  h.paste([photo]); await microtasks();
  h.pick.clear();
  h.uploads[0].resolve({ name: NAME }); await microtasks();
  assert.deepEqual([h.pick.name, h.changes()], ['', 0]);
});

test('the picture goes with the message, a retry and an edit', async () => {
  const app = conversationHarness();
  const body = i => JSON.parse(app.stream.requests[i].options.body);
  app.conversation.send('看', undefined, { picture: NAME });
  assert.equal(body(0).picture, NAME);
  await app.stream.requests[0].onEnd('');
  const message = app.session.messages.at(-1);
  assert.equal(message.picture, NAME);
  app.conversation.retry(message);
  assert.equal(body(1).picture, NAME);
  await app.stream.requests[1].onEnd('');
  app.conversation.edit(app.session.messages.at(-1), '看这张');
  assert.equal(body(2).picture, NAME);
  app.conversation.stop();
});

test('editing after the model turned the picture down sends the words alone', async () => {
  const app = conversationHarness();
  app.conversation.send('看', undefined, { picture: NAME });
  await app.stream.requests[0].onEnd('');
  const message = app.session.messages.at(-1);
  message.failed = { error: '看不了图', code: 'PICTURE_UNSUPPORTED' };
  app.conversation.edit(message, '看');
  assert.equal(JSON.parse(app.stream.requests[1].options.body).picture, undefined);
  assert.equal(app.session.messages[0].picture, undefined);
  app.conversation.stop();
});

test('记录 shows the picture of a message read back from the server', () => {
  const message = mapBackendMessage({ id: 1, role: 'user', content_chinese: '看', picture: NAME });
  assert.equal(message.picture, NAME);
  assert.equal('picture' in mapBackendMessage({ id: 2, role: 'user', content_chinese: '看', picture: '' }), false);
  const doc = fakeDocument(), root = doc.createElement('div');
  doc.body.appendChild(root);
  const log = createBacklog(root, {
    getSession: () => ({ id: 's', messages: [message] }), getSettings: () => ({}), getCharacter: () => ({ name: '角色' }),
  });
  assert.equal(log.element.querySelectorAll('img')[0].src, `/audio/pictures/${NAME}`);
  log.destroy();
});

test('with an access token the picture is fetched, since an <img> cannot send the token', async t => {
  const before = { window: globalThis.window, fetch: globalThis.fetch, create: URL.createObjectURL };
  t.after(() => { Object.assign(globalThis, { window: before.window, fetch: before.fetch }); URL.createObjectURL = before.create; });
  globalThis.window = { sessionStorage: { getItem: () => 'token' } };
  const asked = [];
  globalThis.fetch = async url => { asked.push(url); return new Response('jpeg', { status: url.includes('gone') ? 404 : 200 }); };
  URL.createObjectURL = () => 'blob:1';
  const doc = fakeDocument(), show = (name, link) => new Promise(resolve => {
    const image = doc.createElement('img');
    let gone = false;
    showStoredPicture(image, name, { link, onGone: () => { gone = true; } });
    setTimeout(() => resolve([image.src, gone]), 5);
  });
  const link = doc.createElement('a');
  assert.deepEqual(await show(NAME, link), ['blob:1', false]);
  assert.equal(link.href, 'blob:1');
  await show(NAME);
  assert.deepEqual(asked, [`/audio/pictures/${NAME}`], 'drawing it again asks nothing');
  assert.equal((await show('gone.jpg'))[1], true);
});
