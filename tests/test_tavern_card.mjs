import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { createCharacterMaker } from '../frontend/src/controllers/character_maker.js';
import { parseCard, readTavernCard } from '../frontend/src/controllers/tavern_card.js';

const chunk = (type, body) => {
  const head = Buffer.alloc(8);
  head.writeUInt32BE(body.length);
  head.write(type, 4, 'latin1');
  return Buffer.concat([head, body, Buffer.alloc(4)]);
};
const pngWith = (cards) => Buffer.concat([
  Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
  chunk('IHDR', Buffer.alloc(13)),
  ...Object.entries(cards).map(([key, card]) => chunk('tEXt', Buffer.concat([
    Buffer.from(`${key}\0`, 'latin1'), Buffer.from(Buffer.from(JSON.stringify(card)).toString('base64'), 'latin1')]))),
  chunk('IEND', Buffer.alloc(0)),
]);
const file = (name, bytes) => Object.defineProperty(new Blob([bytes]), 'name', { value: name });

const V2 = { spec: 'chara_card_v2', spec_version: '2.0', data: {
  name: '露娜', description: '{{char}}是{{user}}的邻居。<br>住在<b>三楼</b>。', personality: '嘴硬', scenario: '',
  first_mes: '「又忘带钥匙了？」{{Char}}看着{{user}}。', mes_example: '<START>\n{{user}}: 早\n{{char}}: 哼。',
  creator_notes: '作者的话', system_prompt: '用 XML 回复', post_history_instructions: '越狱词',
  character_book: { entries: [
    { constant: true, enabled: true, content: '{{char}}养了一只叫年糕的猫。', keys: [] },
    { constant: true, enabled: true, content: '<div class="status">好感</div>', keys: [] },
    { constant: false, enabled: true, content: '年糕怕打雷。', keys: ['打雷'] },
    { constant: true, enabled: false, content: '关掉的设定', keys: [] },
  ] } } };

test('a PNG card becomes a name and a persona, with the picture kept', async () => {
  const card = await readTavernCard(file('luna.png', pngWith({ chara: V2 })));
  assert.equal(card.name, '露娜');
  assert.ok(card.persona.startsWith('你是露娜。\n\n露娜是玩家的邻居。\n住在三楼。'));
  for (const part of ['【性格】\n嘴硬', '露娜养了一只叫年糕的猫。', '「又忘带钥匙了？」露娜看着玩家。', '玩家: 早\n露娜: 哼。']) {
    assert.ok(card.persona.includes(part), part);
  }
  // Written for another app, for its author's readers, or switched off.
  assert.doesNotMatch(card.persona, /作者的话|XML|越狱|好感|怕打雷|关掉的|\{\{|<|背景与现在/);
  assert.equal(card.skippedLore, 2);
  assert.equal(card.picture.name, 'luna.png');
});

test('V3 wins over the V2 copy beside it, and V1 and JSON cards are read too', async () => {
  const v3 = { spec: 'chara_card_v3', data: { name: '新版', description: '完整' } };
  assert.equal((await readTavernCard(file('a.png', pngWith({ chara: V2, ccv3: v3 })))).name, '新版');
  const bare = await readTavernCard(file('a.json', `\uFEFF${JSON.stringify({ name: 'Old', description: 'A $& cat. {{char}}' })}`));
  assert.equal(bare.persona, '你是Old。\n\nA $& cat. Old');
  assert.equal(bare.picture, null);
});

test('what is not a card says so', async () => {
  await assert.rejects(readTavernCard(file('a.png', pngWith({}))), /没有角色卡内容/);
  await assert.rejects(readTavernCard(file('a.json', '{"foo":1}')), /没有读到角色卡/);
  await assert.rejects(readTavernCard(file('a.zip', 'PK')), /没有读到角色卡/);
  assert.equal(parseCard('{"name":"只有名字"}'), null);
  // Cut off in the middle of the card.
  const whole = pngWith({ chara: V2 });
  await assert.rejects(readTavernCard(file('cut.png', whole.subarray(0, whole.length - 60))), /没有角色卡内容/);
});

test('a very long card fits what a character may hold', () => {
  const card = parseCard(JSON.stringify({ name: '长', description: '字'.repeat(30000), first_mes: '句子。'.repeat(1000) }));
  assert.equal(card.persona.length, 20000);
  assert.equal(card.shortened, true);
});

test('choosing a card fills the first page of the maker and needs no audio', async (t) => {
  const saved = { document: globalThis.document, create: URL.createObjectURL, revoke: URL.revokeObjectURL, confirm: globalThis.confirm };
  const doc = fakeDocument();
  globalThis.document = doc;
  URL.createObjectURL = () => 'blob:card';
  URL.revokeObjectURL = () => {};
  const asked = [];
  globalThis.confirm = (text) => { asked.push(text); return false; };
  const panel = doc.createElement('div');
  doc.body.appendChild(panel);
  const toasts = [];
  const maker = createCharacterMaker({ panel, doc, showToast: (text) => toasts.push(text) });
  t.after(() => {
    maker.dispose();
    globalThis.document = saved.document; globalThis.confirm = saved.confirm;
    URL.createObjectURL = saved.create; URL.revokeObjectURL = saved.revoke;
  });
  const field = (name) => panel.querySelector(`[data-maker-field="${name}"]`);
  const choose = async (f) => {
    const input = field('card');
    input.files = [f];
    input.dispatchEvent({ type: 'change' });
    for (let i = 0; i < 5; i += 1) await microtasks();
    await new Promise((resolve) => setTimeout(resolve, 5));
  };
  maker.open();
  await choose(file('luna.png', pngWith({ chara: V2 })));
  assert.equal(field('name').value, '露娜');
  assert.match(field('systemPrompt').value, /^你是露娜。/);
  assert.deepEqual(asked, []);

  // A second card does not wipe what is there without a yes.
  await choose(file('b.json', JSON.stringify({ name: '另一个', description: '别人' })));
  assert.equal(asked.length, 1);
  assert.equal(field('name').value, '露娜');

  await choose(file('bad.json', '[]'));
  assert.match(toasts.at(-1), /没有读到角色卡/);
  // Dropped on the settings window while another page of the wizard is up.
  globalThis.confirm = () => true;
  const next = () => panel.querySelectorAll('button').find((b) => b.textContent === '下一步').click();
  next();
  await maker.fillFromCard(file('luna.png', pngWith({ chara: V2 })));
  assert.equal(field('name').value, '露娜');
  next();
  assert.equal(panel.querySelector('img')?.src, 'blob:card');
  next();
  assert.equal(field('textOnly').checked, true);
  next();
  assert.ok(panel.querySelectorAll('button').some((b) => b.textContent === '生成角色包'));
});
