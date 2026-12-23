// 「导出完整聊天备份」 carries the pictures shown to the characters, and importing puts them back.
import assert from 'node:assert/strict';
import test from 'node:test';
import { exportCompleteChatBackup } from '../frontend/src/chat_backup.js';
import { packPictures, restorePictures } from '../frontend/src/chat_pictures.js';
import { prepareSessionImport } from '../frontend/src/store.js';

const name = (digit, kind = 'jpg') => `${String(digit).repeat(32)}.${kind}`;
const bytes = size => Uint8Array.from({ length: size }, (_, i) => i % 256);
const shown = (picture, ts) => ({ id: `m_${ts}`, role: 'user', content: '看', ts, picture });

function serve(t, files, server = null) {
  const stored = [], asked = [], before = globalThis.fetch;
  globalThis.fetch = async (url, options = {}) => {
    const path = String(url);
    if (path.endsWith('/api/chat/export')) return Response.json(server);
    if (path.endsWith('/api/chat/pictures')) {
      stored.push([options.headers['Content-Type'], new Uint8Array(await options.body.arrayBuffer())]);
      return Response.json({ name: name(1) });
    }
    asked.push(path.split('/').at(-1));
    const file = files[asked.at(-1)];
    return file ? new Response(file) : new Response('', { status: 404 });
  };
  t.after(() => { globalThis.fetch = before; });
  return { stored, asked };
}

test('the exported file holds each picture once, and importing stores the same bytes', async t => {
  const picture = bytes(100000);
  const server = { format: 'galgame2voice.chat', version: 1, activeId: 's_1', global: {}, sessions: [{
    id: 's_1', title: '海边', createdAt: 1, updatedAt: 1, settings: {}, messages: [shown(name(1), 1), shown(name(1), 2), shown(name(2), 3)] }] };
  const { stored, asked } = serve(t, { [name(1)]: picture }, server);
  const result = await exportCompleteChatBackup();
  assert.equal(result.picturesLeftOut, 0);
  assert.deepEqual(asked, [name(2), name(1)]);
  assert.deepEqual(Object.keys(JSON.parse(result.content).pictures), [name(1)], 'a picture that is gone is not in the file');
  assert.equal(prepareSessionImport(result.content).sessions[0].messages[0].picture, name(1));

  await restorePictures(result.content);
  assert.equal(stored.length, 1);
  assert.equal(stored[0][0], 'image/jpeg');
  assert.deepEqual(stored[0][1], picture);
});

test('when there is no room for all of them the latest stay', async t => {
  serve(t, { [name(1)]: bytes(3000), [name(2)]: bytes(3000), [name(3, 'png')]: bytes(3000) });
  const data = { sessions: [{ messages: [shown(name(1), 1), shown(name(2), 2)] }, { messages: [shown(name(3, 'png'), 3)] }] };
  const { pictures, leftOut } = await packPictures(data, 9000);
  assert.deepEqual(Object.keys(pictures), [name(3, 'png'), name(2)]);
  assert.equal(leftOut, 1);
  assert.ok(JSON.stringify({ pictures }).length < 9000 + 20);
});

test('files without pictures, or with something else in their place, are left alone', async t => {
  const { stored } = serve(t, {});
  for (const pictures of [undefined, null, 'x', { '../a.jpg': 'aaaa', [name(1)]: 5, [name(2)]: '%%%' }]) {
    await restorePictures(JSON.stringify({ pictures }));
  }
  assert.equal(stored.length, 0);
});
