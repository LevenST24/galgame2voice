import test from 'node:test';
import assert from 'node:assert/strict';
import { initVoiceReadings } from '../frontend/src/controllers/voice_readings.js';

function makeElement(tag) {
  const listeners = {};
  const el = {
    tag, children: [], value: '', textContent: '', disabled: false, parent: null,
    setAttribute() {}, focus() { el.focused = true; },
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    removeEventListener(type, fn) { listeners[type] = (listeners[type] || []).filter((item) => item !== fn); },
    fire(type) { return Promise.all((listeners[type] || []).map((fn) => fn())); },
    append(...items) { for (const item of items) { item.parent = el; el.children.push(item); } },
    replaceChildren(...items) { el.children = []; el.append(...items); },
    remove() { el.parent.children = el.parent.children.filter((item) => item !== el); },
  };
  return el;
}

function setup(respond) {
  const byId = { gVoiceReadingRows: makeElement('div'), gVoiceReadingAdd: makeElement('button'), gVoiceReadingStatus: makeElement('small') };
  const calls = [];
  const editor = initVoiceReadings({
    doc: { getElementById: (id) => byId[id], createElement: makeElement },
    requestJson: async (url, options) => {
      const sent = options.body ? JSON.parse(options.body).readings : null;
      calls.push(sent);
      return respond(sent);
    },
  });
  const rows = () => byId.gVoiceReadingRows.children;
  const type = async (row, column, value) => { rows()[row].children[column].value = value; await rows()[row].children[column].fire('change'); };
  return { editor, calls, rows, type, add: byId.gVoiceReadingAdd, status: byId.gVoiceReadingStatus };
}

const server = (sent) => ({ readings: (sent || [{ written: '葵', reading: 'アオイ' }]).map((item) => ({ ...item, reading: item.reading.replace('kosame', 'コサメ') })) });

test('a row saves once both sides are filled and shows the kana that will be spoken', async () => {
  const h = setup(server);
  await h.editor.load();
  assert.equal(h.rows().length, 1);
  await h.add.fire('click');
  await h.type(1, 0, '小雨');
  assert.equal(h.calls.length, 1, 'half a row is not sent');
  assert.match(h.status.textContent, /都填好后/);
  await h.type(1, 1, 'kosame');
  assert.deepEqual(h.calls[1], [{ written: '葵', reading: 'アオイ' }, { written: '小雨', reading: 'kosame' }]);
  assert.equal(h.rows()[1].children[1].value, 'コサメ');
  assert.match(h.status.textContent, /^已保存/);
  await h.type(1, 1, 'コサメ');
  assert.equal(h.calls.length, 2, 'nothing changed, nothing sent');
});

test('deleting a row saves the rest', async () => {
  const h = setup(server);
  await h.editor.load();
  await h.rows()[0].children[2].fire('click');
  await h.editor.save();
  assert.deepEqual(h.calls[1], []);
});

test('a refused reading keeps what was typed and says why; fixing it saves', async () => {
  const h = setup((sent) => {
    if (sent?.some((item) => item.reading === 'xiaoyu')) throw Object.assign(new Error('HTTP 422'), { data: { detail: '读音看不懂' } });
    return server(sent);
  });
  await h.editor.load();
  await h.type(0, 1, 'xiaoyu');
  assert.equal(h.rows()[0].children[1].value, 'xiaoyu');
  assert.match(h.status.textContent, /没有保存：读音看不懂/);
  await h.type(0, 1, 'kosame');
  assert.match(h.status.textContent, /^已保存/);
});

test('a list that could not be read is never overwritten', async () => {
  let fail = true;
  const h = setup((sent) => { if (fail) throw new Error('网络错误'); return server(sent); });
  await h.editor.load();
  assert.equal(h.add.disabled, true);
  await h.add.fire('click');
  await h.editor.save();
  assert.equal(h.calls.length, 1);
  fail = false;
  await h.editor.load();
  assert.equal(h.rows().length, 1);
  assert.equal(h.add.disabled, false);
});
