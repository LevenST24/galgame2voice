// SillyTavern character cards: what is read from them, and how one fills 「新建角色」.
import assert from 'node:assert/strict';
import test from 'node:test';
import { parseCard, readTavernCard } from '../frontend/src/controllers/tavern_card.js';
import { all, attr, click, fire, openPanel, shows, textOf, withGlobals } from './helpers/session_panel.mjs';

const chunk = (type, body) => {
  const head = Buffer.alloc(8);
  head.writeUInt32BE(body.length);
  head.write(type, 4, 'latin1');
  return Buffer.concat([head, body, Buffer.alloc(4)]);
};
const pngWith = cards => Buffer.concat([Buffer.from('\x89PNG\r\n\x1a\n', 'latin1'), chunk('IHDR', Buffer.alloc(13)),
  ...Object.entries(cards).map(([key, card]) => chunk('tEXt',
    Buffer.from(`${key}\0${Buffer.from(JSON.stringify(card)).toString('base64')}`, 'latin1'))),
  chunk('IEND', Buffer.alloc(0))]);
const lore = (content, more) => ({ constant: true, enabled: true, content, keys: [], ...more });
const V2 = { spec: 'chara_card_v2', data: {
  name: '露娜', description: '{{char}}是{{user}}的邻居。<br>住在<b>三楼</b>。', personality: '嘴硬', scenario: '',
  first_mes: '「又忘带钥匙了？」{{Char}}看着{{user}}。', mes_example: '<START>\n{{user}}: 早\n{{char}}: 哼。',
  creator_notes: '作者的话', system_prompt: '用 XML 回复', post_history_instructions: '越狱词',
  character_book: { entries: [lore('{{char}}养了一只叫年糕的猫。'), lore('<div class="status">好感</div>'),
    lore('年糕怕打雷。', { constant: false, keys: ['打雷'] }), lore('关掉的设定', { enabled: false })] } } };
const luna = pngWith({ chara: V2 });

test('a card becomes a name and a persona, with the picture kept; what is not a card says so', async () => {
  const card = await readTavernCard(new File([luna], 'luna.png'));
  assert.deepEqual([card.name, card.skippedLore, card.picture.name], ['露娜', 1, 'luna.png']);
  assert.deepEqual(card.lore, [{ keywords: ['打雷'], content: '年糕怕打雷。' }]);
  assert.ok(card.persona.startsWith('你是露娜。\n\n露娜是玩家的邻居。\n住在三楼。'));
  for (const part of ['【性格】\n嘴硬', '露娜养了一只叫年糕的猫。', '「又忘带钥匙了？」露娜看着玩家。', '玩家: 早\n露娜: 哼。']) {
    assert.ok(card.persona.includes(part), part);
  }
  assert.doesNotMatch(card.persona, /作者的话|XML|越狱|好感|怕打雷|关掉的|\{\{|<|背景与现在/, 'not for the character');
  const v3 = { spec: 'chara_card_v3', data: { name: '新版', description: '完整' } };
  assert.equal((await readTavernCard(new File([pngWith({ chara: V2, ccv3: v3 })], 'a.png'))).name, '新版');
  const v1 = await readTavernCard(new File([`\uFEFF${JSON.stringify({ name: 'Old', description: 'A $& cat. {{char}}' })}`], 'a.json'));
  assert.deepEqual([v1.persona, v1.picture], ['你是Old。\n\nA $& cat. Old', null]);
  for (const [bytes, told] of [[pngWith({}), /没有角色卡内容/], [luna.subarray(0, luna.length - 60), /没有角色卡内容/],
    ['{"foo":1}', /没有读到角色卡/], ['{"name":"只有名字"}', /没有读到角色卡/], ['PK', /没有读到角色卡/]]) {
    await assert.rejects(readTavernCard(new File([bytes], 'x')), told);
  }
  const long = parseCard(JSON.stringify({ name: '长', description: '字'.repeat(30000), first_mes: '句子。'.repeat(1000) }));
  assert.deepEqual([long.persona.length, long.shortened], [20000, true]);
});

test('the first message and the other greetings become openings to choose from', () => {
  const card = more => parseCard(JSON.stringify({ name: '甲', description: '乙', ...more })).openings;
  assert.deepEqual(card({ first_mes: '{{char}}看着<i>{{user}}</i>。',
    alternate_greetings: ['*雨停了。*', ' ', 3, '*雨停了。*', '```html\n状态栏```', '句子。'.repeat(1000)] }).map(o => o.text),
    ['甲看着玩家。', '*雨停了。*', '句子。'.repeat(500)]);
  assert.equal(card({ alternate_greetings: Array.from({ length: 30 }, (_, i) => `第${i}幕`) }).length, 20);
  assert.deepEqual(card({}), []);
});

test('keyword lore keeps only what the app can match and hold', () => {
  const entry = more => lore('内容', { constant: false, keys: ['猫'], ...more });
  const card = parseCard(JSON.stringify({ name: '甲', description: '乙', character_book: { entries: [
    entry({ keys: ['{{char}}', '猫', '猫', '', '/a|b/i'] }), entry({ keys: [] }), entry({ use_regex: true, keys: ['/^猫$/'] }),
    entry({ use_regex: true, keys: ['forest', 'magical forest'] }), entry({ content: '```状态栏```' }), entry({ content: '长'.repeat(5000) }),
    // Always on, but too much for the persona: the keywords still bring it up.
    entry({ constant: true, content: '多'.repeat(4000) }), entry({ constant: true, content: '多'.repeat(4000) }),
  ] } }));
  assert.deepEqual(card.lore.map(item => [item.keywords.join(), item.content.length]),
    [['甲,猫', 2], ['forest,magical forest', 2], ['猫', 4000], ['猫', 4000]]);
  assert.equal(card.skippedLore, 3);
});

test('a card chosen or dropped fills the first page, asks before replacing and needs no audio', async t => {
  const h = await openPanel(t);
  withGlobals(t, { confirm: question => h.answer(h.asked.push(question)) });
  const root = h.dom.sVoiceCreatePanel, field = name => attr(root, 'data-maker-field', name);
  const next = () => click(all(root).find(el => el.textContent === '下一步'));
  h.dom.sVoiceImportZipInput.files = [new File([luna], 'Luna.PNG')];
  await fire(h.dom.sVoiceImportZipInput);
  assert.equal(field('name').value, '露娜');
  assert.match(field('systemPrompt').value, /^你是露娜。/);
  h.answer = () => false;
  field('card').files = [new File([JSON.stringify({ name: '另一个', description: '别人' })], 'b.json')];
  await fire(field('card'));
  assert.deepEqual([h.asked.length, field('name').value], [1, '露娜']);
  field('card').files = [new File(['[]'], 'bad.json')];
  await fire(field('card'));
  assert.match(h.toast().msg, /没有读到角色卡/);

  await next();
  h.answer = () => true;
  const card = { isFile: true, name: 'c.json', file: done => done(new File([JSON.stringify({ name: '第三个', description: '她' })], 'c.json')) };
  await fire(h.dom.sessionModal, 'drop', { dataTransfer: { types: ['Files'], items: [{ webkitGetAsEntry: () => card }] } });
  assert.equal(field('name').value, '第三个');
  await next();
  shows(root, '默认立绘 Luna.PNG');
  await next();
  assert.equal(field('textOnly').checked, true);
  await next();
  assert.match(textOf(root), /生成角色包/);
  assert.doesNotMatch(textOf(root), /设定资料：|开场：/, 'the last card had none');
});
