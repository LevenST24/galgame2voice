import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { createCharacterMaker } from '../frontend/src/controllers/character_maker.js';
import { parseWavDuration } from '../frontend/src/controllers/character_maker_helpers.js';

function makeWavBytes(durationSec, sampleRate = 8000) {
  const numSamples = Math.round(durationSec * sampleRate);
  const dataSize = numSamples * 2;
  const buf = new ArrayBuffer(44 + dataSize);
  const view = new DataView(buf);
  const writeStr = (off, str) => {
    for (let i = 0; i < str.length; i += 1) view.setUint8(off + i, str.charCodeAt(i));
  };
  writeStr(0, 'RIFF');
  view.setUint32(4, 36 + dataSize, true);
  writeStr(8, 'WAVE');
  writeStr(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeStr(36, 'data');
  view.setUint32(40, dataSize, true);
  return buf;
}

function makeFakeFile(name, bytes, type, { lastModified = 1700000000000 } = {}) {
  const arr = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  const file = new Blob([arr], { type });
  Object.defineProperty(file, 'name', { value: name, configurable: true });
  Object.defineProperty(file, 'lastModified', { value: lastModified, configurable: true });
  return file;
}

function collectText(node) {
  let out = node.textContent || '';
  for (const child of node.children || []) out += ` ${collectText(child)}`;
  return out;
}

function findByAttr(root, attr, value) {
  if (root.getAttribute?.(attr) === value) return root;
  for (const child of root.children || []) {
    const hit = findByAttr(child, attr, value);
    if (hit) return hit;
  }
  return null;
}

function findAllByTag(root, tag, out = []) {
  if (root.tagName?.toLowerCase() === tag.toLowerCase()) out.push(root);
  for (const child of root.children || []) findAllByTag(child, tag, out);
  return out;
}

function findButtonByText(root, label) {
  return findAllByTag(root, 'button').find((b) => (b.textContent || '').trim() === label) || null;
}

function setupMaker(t, { fetchImpl, onCreated, probeDuration } = {}) {
  const saved = {
    document: globalThis.document,
    URL: globalThis.URL,
  };
  const doc = fakeDocument();
  globalThis.document = doc;
  const createdUrls = [];
  const revokedUrls = [];
  const origCreate = globalThis.URL?.createObjectURL;
  const origRevoke = globalThis.URL?.revokeObjectURL;
  globalThis.URL = Object.assign(Object.create(globalThis.URL || Object.prototype), {
    createObjectURL: () => {
      const u = `blob:mock-${createdUrls.length + 1}`;
      createdUrls.push(u);
      return u;
    },
    revokeObjectURL: (u) => {
      revokedUrls.push(u);
    },
  });

  const toggleBtn = doc.createElement('button');
  const panel = doc.createElement('div');
  panel.classList.add('hidden');
  doc.body.append(toggleBtn, panel);

  const toasts = [];
  const maker = createCharacterMaker({
    toggleBtn,
    panel,
    doc,
    fetchImpl: fetchImpl || (async () => ({ ok: true, status: 200, json: async () => ({}) })),
    ...(probeDuration ? { probeDuration } : {}),
    onCreated: onCreated || (async () => {}),
    showToast: (msg, type) => toasts.push({ msg, type }),
  });

  t.after(() => {
    maker.dispose();
    globalThis.document = saved.document;
    globalThis.URL = saved.URL;
    if (origCreate && globalThis.URL) globalThis.URL.createObjectURL = origCreate;
    if (origRevoke && globalThis.URL) globalThis.URL.revokeObjectURL = origRevoke;
  });

  return { doc, toggleBtn, panel, maker, toasts, createdUrls, revokedUrls };
}

function fillStep1(panel, { name = '星野 凛', characterId = '', work = 'starlight_demo', description = '测试简介', systemPrompt = '你是星野 凛。' } = {}) {
  findByAttr(panel, 'data-maker-field', 'name').value = name;
  findByAttr(panel, 'data-maker-field', 'name').dispatchEvent({ type: 'input' });
  findByAttr(panel, 'data-maker-field', 'characterId').value = characterId;
  findByAttr(panel, 'data-maker-field', 'characterId').dispatchEvent({ type: 'input' });
  findByAttr(panel, 'data-maker-field', 'work').value = work;
  findByAttr(panel, 'data-maker-field', 'work').dispatchEvent({ type: 'input' });
  findByAttr(panel, 'data-maker-field', 'description').value = description;
  findByAttr(panel, 'data-maker-field', 'description').dispatchEvent({ type: 'input' });
  findByAttr(panel, 'data-maker-field', 'systemPrompt').value = systemPrompt;
  findByAttr(panel, 'data-maker-field', 'systemPrompt').dispatchEvent({ type: 'input' });
}

test('parseWavDuration reads standard PCM WAV duration accurately', () => {
  const dur = parseWavDuration(makeWavBytes(4.25, 8000));
  assert.ok(dur !== null && Math.abs(dur - 4.25) < 0.01, `expected ~4.25s, got ${dur}`);
  assert.equal(parseWavDuration(new Uint8Array([1, 2, 3]).buffer), null);
});

test('step 1 validates required fields and invalid work id before advancing to step 2', (t) => {
  const { toggleBtn, panel } = setupMaker(t);
  toggleBtn.click();
  assert.equal(panel.classList.contains('hidden'), false);
  assert.equal(panel.getAttribute('data-maker-step'), '1');

  // Empty name
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '1');
  assert.match(collectText(panel), /角色名/);

  // Name filled, missing persona
  fillStep1(panel, { name: '星野 凛', systemPrompt: '' });
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '1');
  assert.match(collectText(panel), /人设/);

  // Invalid work id
  fillStep1(panel, { name: '星野 凛', systemPrompt: '你是星野 凛。', work: 'invalid work!' });
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '1');
  assert.match(collectText(panel), /作品/);

  // Valid step 1 advances to step 2
  fillStep1(panel, { name: '星野 凛', systemPrompt: '你是星野 凛。', work: 'starlight_demo' });
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '2');
});

test('step 2 validates default portrait, renders thumbnail, and revokes old preview URLs', (t) => {
  const { toggleBtn, panel, createdUrls, revokedUrls, maker } = setupMaker(t);
  toggleBtn.click();
  fillStep1(panel);
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '2');

  // Missing default portrait blocks step 3
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '2');
  assert.match(collectText(panel), /默认立绘/);

  // Invalid extension rejected
  const fileInput = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  fileInput.files = [makeFakeFile('bad.gif', new Uint8Array([1, 2, 3]), 'image/gif')];
  fileInput.dispatchEvent({ type: 'change' });
  assert.match(collectText(panel), /PNG|JPG|WebP/);
  assert.equal(createdUrls.length, 0);

  // Valid PNG creates thumbnail preview
  fileInput.files = [makeFakeFile('hero.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  fileInput.dispatchEvent({ type: 'change' });
  assert.equal(createdUrls.length, 1);
  const imgs = findAllByTag(panel, 'img');
  assert.equal(imgs.length, 1);
  assert.equal(imgs[0].src, createdUrls[0]);

  // Replacing revokes old URL
  const fileInput2 = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  fileInput2.files = [makeFakeFile('hero2.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  fileInput2.dispatchEvent({ type: 'change' });
  assert.equal(createdUrls.length, 2);
  assert.ok(revokedUrls.includes(createdUrls[0]));

  // Advancing works now
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '3');

  // Dispose revokes remaining URL
  maker.dispose();
  assert.ok(revokedUrls.includes(createdUrls[1]));
});

test('step 3 supports add/remove emotion rows and warns on out-of-range WAV durations', async (t) => {
  const { toggleBtn, panel } = setupMaker(t);
  toggleBtn.click();
  fillStep1(panel);
  findButtonByText(panel, '下一步').click();
  const defInput = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  defInput.files = [makeFakeFile('hero.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  defInput.dispatchEvent({ type: 'change' });
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '3');

  // Upload too-short WAV (1.5s) -> warning shown, blocked
  const audio0 = findByAttr(panel, 'data-maker-audio', '0');
  audio0.files = [makeFakeFile('short.wav', makeWavBytes(1.5), 'audio/wav')];
  audio0.dispatchEvent({ type: 'change' });
  await microtasks(10);
  assert.match(collectText(panel), /1\.5/);
  assert.match(collectText(panel), /3/);
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '3');

  // Upload too-long WAV (12.0s) -> warning shown, blocked
  const audio0b = findByAttr(panel, 'data-maker-audio', '0');
  audio0b.files = [makeFakeFile('long.wav', makeWavBytes(12.0), 'audio/wav')];
  audio0b.dispatchEvent({ type: 'change' });
  await microtasks(10);
  assert.match(collectText(panel), /12\.0/);
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '3');

  // Upload valid WAV (4.0s) + fill text
  const audio0c = findByAttr(panel, 'data-maker-audio', '0');
  audio0c.files = [makeFakeFile('ok.wav', makeWavBytes(4.0), 'audio/wav')];
  audio0c.dispatchEvent({ type: 'change' });
  await microtasks(10);
  assert.match(collectText(panel), /4\.0/);
  const text0 = findByAttr(panel, 'data-maker-emo-text', '0');
  text0.value = 'こんにちは、星野凛です。';
  text0.dispatchEvent({ type: 'input' });

  // Add second row then remove it
  findButtonByText(panel, '添加情绪').click();
  assert.ok(findByAttr(panel, 'data-maker-emo-row', '1'));
  findByAttr(panel, 'data-maker-emo-remove', '1').click();
  assert.equal(findByAttr(panel, 'data-maker-emo-row', '1'), null);

  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '4');
});

test('step 4 submits multipart FormData, renders pack_check panel on success, and invokes onCreated', async (t) => {
  let capturedUrl = '';
  let capturedBody = null;
  const createdCalls = [];
  const { toggleBtn, panel } = setupMaker(t, {
    fetchImpl: async (url, init) => {
      capturedUrl = url;
      capturedBody = init.body;
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: 'ok',
          character_id: 7,
          package_id: 'hoshino_rin',
          name: '星野 凛',
          folder: 'hoshino_rin',
          check: {
            character_id: 7,
            ok: true,
            errors: 0,
            warnings: 1,
            issues: [
              {
                severity: 'warning',
                code: 'text_only_no_weights',
                message: '未配置 GPT / SoVITS 语音权重，导出后只能文字聊天，无法合成语音。',
                path: 'manifest.json',
              },
            ],
          },
        }),
      };
    },
    onCreated: async (data) => { createdCalls.push(data); },
  });

  toggleBtn.click();
  fillStep1(panel, { name: '星野 凛', characterId: 'hoshino_rin', work: 'starlight_demo', description: '简介', systemPrompt: '人设内容' });
  findButtonByText(panel, '下一步').click();

  const defInput = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  defInput.files = [makeFakeFile('default.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  defInput.dispatchEvent({ type: 'change' });
  findButtonByText(panel, '下一步').click();

  const audio0 = findByAttr(panel, 'data-maker-audio', '0');
  audio0.files = [makeFakeFile('gentle.wav', makeWavBytes(4.0), 'audio/wav')];
  audio0.dispatchEvent({ type: 'change' });
  await microtasks(10);
  const text0 = findByAttr(panel, 'data-maker-emo-text', '0');
  text0.value = '你好，我是星野凛。';
  text0.dispatchEvent({ type: 'input' });
  const lang0 = findByAttr(panel, 'data-maker-emo-lang', '0');
  lang0.value = 'zh';
  lang0.dispatchEvent({ type: 'change' });

  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '4');

  findButtonByText(panel, '生成角色包').click();
  await microtasks(15);

  assert.equal(capturedUrl, '/api/characters/create');
  assert.ok(capturedBody instanceof FormData);
  assert.equal(capturedBody.get('name'), '星野 凛');
  assert.equal(capturedBody.get('character_id'), 'hoshino_rin');
  assert.equal(capturedBody.get('work'), 'starlight_demo');
  assert.equal(capturedBody.get('description'), '简介');
  assert.equal(capturedBody.get('system_prompt'), '人设内容');
  assert.equal(capturedBody.get('default_emotion'), 'gentle');
  const parsedEmotions = JSON.parse(String(capturedBody.get('emotions')));
  assert.equal(parsedEmotions.length, 1);
  assert.equal(parsedEmotions[0].name, 'gentle');
  assert.equal(parsedEmotions[0].lang, 'zh');
  assert.ok(capturedBody.get('portrait_default'));
  assert.ok(capturedBody.get('emotion_audio_0'));

  assert.equal(createdCalls.length, 1);
  assert.equal(createdCalls[0].character_id, 7);
  assert.ok(findByAttr(panel, 'data-pack-check-result', 'true'), 'should render pack_check panel');
  assert.match(collectText(panel), /未配置 GPT \/ SoVITS 语音权重/);
});

test('server 422 and 409 errors display Chinese message and preserve all entered content', async (t) => {
  let mode = 422;
  const { toggleBtn, panel, toasts } = setupMaker(t, {
    fetchImpl: async () => ({
      ok: false,
      status: mode,
      json: async () => ({
        detail: mode === 422 ? '情绪「gentle」的参考音频时长不符合要求' : '已有同名角色包：hoshino_rin',
      }),
    }),
  });

  toggleBtn.click();
  fillStep1(panel, { name: '星野 凛', characterId: 'hoshino_rin', systemPrompt: '保留的人设文字' });
  findButtonByText(panel, '下一步').click();
  const defInput = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  defInput.files = [makeFakeFile('default.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  defInput.dispatchEvent({ type: 'change' });
  findButtonByText(panel, '下一步').click();
  const audio0 = findByAttr(panel, 'data-maker-audio', '0');
  audio0.files = [makeFakeFile('gentle.wav', makeWavBytes(4.0), 'audio/wav')];
  audio0.dispatchEvent({ type: 'change' });
  await microtasks(10);
  const text0 = findByAttr(panel, 'data-maker-emo-text', '0');
  text0.value = '保留的参考文本';
  text0.dispatchEvent({ type: 'input' });
  findButtonByText(panel, '下一步').click();

  // 422
  findButtonByText(panel, '生成角色包').click();
  await microtasks(15);
  assert.match(collectText(panel), /参考音频时长不符合要求/);
  assert.ok(toasts.some((x) => x.type === 'error' && x.msg.includes('参考音频时长不符合要求')));

  // Navigate back to step 1 and verify content preserved
  findButtonByText(panel, '上一步').click();
  assert.equal(findByAttr(panel, 'data-maker-emo-text', '0').value, '保留的参考文本');
  findButtonByText(panel, '上一步').click();
  findButtonByText(panel, '上一步').click();
  assert.equal(findByAttr(panel, 'data-maker-field', 'name').value, '星野 凛');
  assert.equal(findByAttr(panel, 'data-maker-field', 'systemPrompt').value, '保留的人设文字');

  // Jump forward and trigger 409
  mode = 409;
  findButtonByText(panel, '下一步').click();
  findButtonByText(panel, '下一步').click();
  findButtonByText(panel, '下一步').click();
  findButtonByText(panel, '生成角色包').click();
  await microtasks(15);
  assert.match(collectText(panel), /已有同名角色包/);
});

function makeDeferred() {
  let resolve;
  const promise = new Promise((res) => { resolve = res; });
  return { promise, resolve };
}

test('step 3 per-row audio probes complete independently out of order and still supersede stale probe on same row', async (t) => {
  const queue = [];
  const { toggleBtn, panel } = setupMaker(t, {
    probeDuration: (file) => {
      const deferred = makeDeferred();
      queue.push({ name: file.name, deferred });
      return deferred.promise;
    },
  });

  toggleBtn.click();
  fillStep1(panel);
  findButtonByText(panel, '下一步').click();
  const defInput = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  defInput.files = [makeFakeFile('default.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  defInput.dispatchEvent({ type: 'change' });
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '3');

  // Add a second emotion row and fill both reference texts
  findButtonByText(panel, '添加情绪').click();
  const text0 = findByAttr(panel, 'data-maker-emo-text', '0');
  text0.value = '第一行参考文本';
  text0.dispatchEvent({ type: 'input' });
  const text1 = findByAttr(panel, 'data-maker-emo-text', '1');
  text1.value = '第二行参考文本';
  text1.dispatchEvent({ type: 'input' });

  // Pick row 0 audio first, then row 1 audio BEFORE row 0 finishes probing
  const audio0 = findByAttr(panel, 'data-maker-audio', '0');
  audio0.files = [makeFakeFile('row0.wav', makeWavBytes(4.2), 'audio/wav')];
  audio0.dispatchEvent({ type: 'change' });

  const audio1 = findByAttr(panel, 'data-maker-audio', '1');
  audio1.files = [makeFakeFile('row1.wav', makeWavBytes(5.5), 'audio/wav')];
  audio1.dispatchEvent({ type: 'change' });

  assert.equal(queue.length, 2);
  // Resolve row 1 first, then row 0 (out-of-order completion)
  queue[1].deferred.resolve(5.5);
  await microtasks(10);
  queue[0].deferred.resolve(4.2);
  await microtasks(10);

  const row0Text = collectText(findByAttr(panel, 'data-maker-emo-row', '0'));
  const row1Text = collectText(findByAttr(panel, 'data-maker-emo-row', '1'));
  assert.match(row0Text, /4\.2/, `row 0 should show duration 4.2, got: ${row0Text}`);
  assert.match(row1Text, /5\.5/, `row 1 should show duration 5.5, got: ${row1Text}`);
  assert.doesNotMatch(row0Text, /正在读取时长/, 'row 0 must not stay stuck probing');
  assert.doesNotMatch(row1Text, /正在读取时长/, 'row 1 must not stay stuck probing');

  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '4');

  // Return to step 3 and re-select a second file on row 0 while the first is still pending
  findButtonByText(panel, '上一步').click();
  const audio0Stale = findByAttr(panel, 'data-maker-audio', '0');
  audio0Stale.files = [makeFakeFile('row0_old.wav', makeWavBytes(1.2), 'audio/wav')];
  audio0Stale.dispatchEvent({ type: 'change' });

  const audio0Fresh = findByAttr(panel, 'data-maker-audio', '0');
  audio0Fresh.files = [makeFakeFile('row0_new.wav', makeWavBytes(4.5), 'audio/wav')];
  audio0Fresh.dispatchEvent({ type: 'change' });

  assert.equal(queue.length, 4);
  // Fresh resolves first, stale resolves later with out-of-range 1.2s -> must be ignored
  queue[3].deferred.resolve(4.5);
  await microtasks(10);
  queue[2].deferred.resolve(1.2);
  await microtasks(10);

  const row0After = collectText(findByAttr(panel, 'data-maker-emo-row', '0'));
  assert.match(row0After, /4\.5/, `row 0 should keep newer duration 4.5, got: ${row0After}`);
  assert.doesNotMatch(row0After, /1\.2/, 'stale probe result on same row must be ignored');
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '4');
});

test('step 3 uses a 7-emotion dropdown, disables already-chosen options, caps at 7, and re-enables on remove', (t) => {
  const { doc, toggleBtn, panel } = setupMaker(t);
  toggleBtn.click();
  fillStep1(panel);
  findButtonByText(panel, '下一步').click();
  const defInput = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  defInput.files = [makeFakeFile('default.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  defInput.dispatchEvent({ type: 'change' });
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '3');

  // Top note explains the 7 chat emotions
  assert.match(collectText(panel), /聊天里每句台词的情绪只有这 7 种，没有添加的情绪会用默认情绪的音频/);

  const expectedOptions = [
    ['gentle', '温柔 (gentle)'],
    ['happy', '开心 (happy)'],
    ['shy', '害羞 (shy)'],
    ['tsundere', '傲娇 (tsundere)'],
    ['cool', '高冷 (cool)'],
    ['sad', '难过 (sad)'],
    ['angry', '生气 (angry)'],
  ];

  // Row 0 emotion control is a <select> with exactly the 7 chat emotions
  const sel0 = findByAttr(panel, 'data-maker-emo-name', '0');
  assert.equal(sel0.tagName, 'SELECT', 'emotion name control must be a <select>');
  const opts0 = findAllByTag(sel0, 'option');
  assert.deepEqual(
    opts0.map((o) => [o.value, o.textContent]),
    expectedOptions,
  );
  assert.equal(sel0.value, 'gentle');

  // Add second row -> happy; sibling options disabled accordingly
  findButtonByText(panel, '添加情绪').click();
  const sel0b = findByAttr(panel, 'data-maker-emo-name', '0');
  const sel1b = findByAttr(panel, 'data-maker-emo-name', '1');
  assert.equal(sel1b.value, 'happy');
  assert.equal(findAllByTag(sel0b, 'option').find((o) => o.value === 'happy').disabled, true);
  assert.equal(findAllByTag(sel0b, 'option').find((o) => o.value === 'gentle').disabled, false);
  assert.equal(findAllByTag(sel1b, 'option').find((o) => o.value === 'gentle').disabled, true);
  assert.equal(findAllByTag(sel1b, 'option').find((o) => o.value === 'happy').disabled, false);

  // Change row 1 from happy -> shy: happy becomes enabled in row 0, shy becomes disabled,
  // and focus is restored to the newly rendered row 1 dropdown so keyboard arrows keep working.
  sel1b.focus();
  assert.equal(doc.activeElement, sel1b);
  sel1b.value = 'shy';
  sel1b.dispatchEvent({ type: 'change' });
  const sel0c = findByAttr(panel, 'data-maker-emo-name', '0');
  const sel1c = findByAttr(panel, 'data-maker-emo-name', '1');
  assert.ok(sel1c !== sel1b, 're-render creates a new select element');
  assert.ok(
    doc.activeElement === sel1c,
    `focus must move to the newly rendered row 1 emotion select (got ${doc.activeElement?.getAttribute?.('data-maker-emo-name') ?? doc.activeElement?.tagName})`,
  );
  assert.equal(findAllByTag(sel0c, 'option').find((o) => o.value === 'happy').disabled, false);
  assert.equal(findAllByTag(sel0c, 'option').find((o) => o.value === 'shy').disabled, true);

  // Add remaining 5 emotions (total 7)
  for (let i = 2; i < 7; i += 1) {
    const addBtn = findButtonByText(panel, '添加情绪');
    assert.equal(addBtn.disabled, false, `add button should be enabled before reaching 7 (at ${i})`);
    addBtn.click();
  }
  assert.ok(findByAttr(panel, 'data-maker-emo-row', '6'));
  assert.equal(findByAttr(panel, 'data-maker-emo-row', '7'), null);

  const addBtnAtCap = findButtonByText(panel, '添加情绪');
  assert.equal(addBtnAtCap.disabled, true, 'add button must be disabled at 7 emotions');
  assert.match(collectText(panel), /7 种情绪都已添加/);

  // Even a direct click event must not add an 8th row
  addBtnAtCap.dispatchEvent({ type: 'click', button: 0 });
  assert.equal(findByAttr(panel, 'data-maker-emo-row', '7'), null);

  // Removing row 6 re-enables the button, hides hint, and frees that emotion
  const removedEmo = findByAttr(panel, 'data-maker-emo-name', '6').value;
  findByAttr(panel, 'data-maker-emo-remove', '6').click();
  assert.equal(findByAttr(panel, 'data-maker-emo-row', '6'), null);
  const addBtnAfterRemove = findButtonByText(panel, '添加情绪');
  assert.equal(addBtnAfterRemove.disabled, false, 'add button must be re-enabled below 7 emotions');
  assert.doesNotMatch(collectText(panel), /7 种情绪都已添加/);
  assert.equal(
    findAllByTag(findByAttr(panel, 'data-maker-emo-name', '0'), 'option')
      .find((o) => o.value === removedEmo).disabled,
    false,
  );

  // Clicking add again picks the freed emotion
  addBtnAfterRemove.click();
  assert.equal(findByAttr(panel, 'data-maker-emo-name', '6').value, removedEmo);
});

test('step 4 summary shows Chinese+code labels while FormData still sends raw codes', async (t) => {
  let capturedBody = null;
  const { toggleBtn, panel } = setupMaker(t, {
    fetchImpl: async (_url, init) => {
      capturedBody = init.body;
      return { ok: true, status: 200, json: async () => ({ status: 'ok', character_id: 9, name: '星野 凛', check: { ok: true, errors: 0, warnings: 0, issues: [] } }) };
    },
  });
  toggleBtn.click();
  fillStep1(panel);
  findButtonByText(panel, '下一步').click();
  const defInput = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  defInput.files = [makeFakeFile('default.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  defInput.dispatchEvent({ type: 'change' });
  findButtonByText(panel, '下一步').click();
  const audio0 = findByAttr(panel, 'data-maker-audio', '0');
  audio0.files = [makeFakeFile('gentle.wav', makeWavBytes(4.0), 'audio/wav')];
  audio0.dispatchEvent({ type: 'change' });
  await microtasks(10);
  const text0 = findByAttr(panel, 'data-maker-emo-text', '0');
  text0.value = 'こんにちは。';
  text0.dispatchEvent({ type: 'input' });
  findButtonByText(panel, '下一步').click();

  assert.equal(panel.getAttribute('data-maker-step'), '4');
  assert.match(collectText(panel), /默认：温柔 \(gentle\)/);
  assert.match(collectText(panel), /温柔 \(gentle\) \[ja\]/);

  findButtonByText(panel, '生成角色包').click();
  await microtasks(15);
  assert.equal(capturedBody.get('default_emotion'), 'gentle');
  assert.equal(JSON.parse(String(capturedBody.get('emotions')))[0].name, 'gentle');
});

test('file inputs restore selected files via DataTransfer on re-render without re-reading, and degrade safely without DataTransfer', async (t) => {
  const savedDT = globalThis.DataTransfer;
  t.after(() => { globalThis.DataTransfer = savedDT; });

  class FakeDataTransfer {
    constructor() {
      this._files = [];
      this.items = { add: (f) => { this._files.push(f); } };
    }
    get files() { return this._files; }
  }
  globalThis.DataTransfer = FakeDataTransfer;

  let probeCalls = 0;
  const { toggleBtn, panel, createdUrls } = setupMaker(t, {
    probeDuration: async () => {
      probeCalls += 1;
      return 4.2;
    },
  });

  toggleBtn.click();
  fillStep1(panel);
  findButtonByText(panel, '下一步').click();

  // Select default portrait, then trigger re-render by navigating Next -> Prev
  const defFile = makeFakeFile('default.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png');
  const defInput = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  defInput.files = [defFile];
  defInput.dispatchEvent({ type: 'change' });
  assert.equal(createdUrls.length, 1);

  const defInputAfter = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  assert.notEqual(defInputAfter, defInput, 're-render creates a new file input element');
  assert.equal(defInputAfter.files?.[0], defFile, 'restored default portrait file must be the exact same File');
  assert.equal(createdUrls.length, 1, 'restoring must not create another object URL');

  // Step 3 audio input restored across re-render without re-probing
  findButtonByText(panel, '下一步').click();
  const wavFile = makeFakeFile('gentle.wav', makeWavBytes(4.2), 'audio/wav');
  const audioInput = findByAttr(panel, 'data-maker-audio', '0');
  audioInput.files = [wavFile];
  audioInput.dispatchEvent({ type: 'change' });
  await microtasks(10);
  assert.equal(probeCalls, 1);

  // Trigger re-render by adding a second row
  findButtonByText(panel, '添加情绪').click();
  await microtasks(5);
  const audioInputAfter = findByAttr(panel, 'data-maker-audio', '0');
  assert.notEqual(audioInputAfter, audioInput);
  assert.equal(audioInputAfter.files?.[0], wavFile, 'restored audio file must be the exact same File');
  assert.equal(probeCalls, 1, 're-render must not trigger duplicate duration read');

  // Re-dispatching change with the exact same file must not re-probe either
  audioInputAfter.dispatchEvent({ type: 'change' });
  await microtasks(10);
  assert.equal(probeCalls, 1, 'duplicate change event for the same file must not re-probe');

  // Without DataTransfer, selection & re-render still work without throwing
  globalThis.DataTransfer = undefined;
  findButtonByText(panel, '上一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '2');
  const emoPortrait = findByAttr(panel, 'data-maker-portrait-emo', '0');
  emoPortrait.files = [makeFakeFile('emo0.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  emoPortrait.dispatchEvent({ type: 'change' });
  assert.match(collectText(panel), /emo0\.png/);
});

test('index.html CSP allows blob: images for new-character wizard portrait previews', () => {
  const html = fs.readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');
  assert.match(html, /img-src 'self' data: blob:/);
});

test('step 3 rejects two emotions selecting the same audio file by name, size, and lastModified', async (t) => {
  const { toggleBtn, panel } = setupMaker(t);
  toggleBtn.click();
  fillStep1(panel);
  findButtonByText(panel, '下一步').click();
  const defInput = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  defInput.files = [makeFakeFile('default.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  defInput.dispatchEvent({ type: 'change' });
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '3');

  findButtonByText(panel, '添加情绪').click();
  const wav = makeWavBytes(4.0);
  const sameTime = 1700000001234;

  const audio0 = findByAttr(panel, 'data-maker-audio', '0');
  audio0.files = [makeFakeFile('emo_gentle.wav', wav, 'audio/wav', { lastModified: sameTime })];
  audio0.dispatchEvent({ type: 'change' });
  await microtasks(10);
  const text0 = findByAttr(panel, 'data-maker-emo-text', '0');
  text0.value = '第一段台词。';
  text0.dispatchEvent({ type: 'input' });

  const audio1 = findByAttr(panel, 'data-maker-audio', '1');
  audio1.files = [makeFakeFile('emo_gentle.wav', wav, 'audio/wav', { lastModified: sameTime })];
  audio1.dispatchEvent({ type: 'change' });
  await microtasks(10);
  const text1 = findByAttr(panel, 'data-maker-emo-text', '1');
  text1.value = '第二段台词。';
  text1.dispatchEvent({ type: 'input' });

  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '3');
  assert.match(
    collectText(panel),
    /情绪「开心 \(happy\)」和「温柔 \(gentle\)」选了同一个音频文件，每个情绪需要不同的参考音频/,
  );

  // Same bytes but different lastModified should pass client-side check (server checks content hash)
  const audio1DiffTime = findByAttr(panel, 'data-maker-audio', '1');
  audio1DiffTime.files = [makeFakeFile('emo_gentle.wav', wav, 'audio/wav', { lastModified: sameTime + 5000 })];
  audio1DiffTime.dispatchEvent({ type: 'change' });
  await microtasks(10);
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '4');

  // Same bytes & lastModified but different name passes
  findButtonByText(panel, '上一步').click();
  const audio1DiffName = findByAttr(panel, 'data-maker-audio', '1');
  audio1DiffName.files = [makeFakeFile('emo_happy.wav', wav, 'audio/wav', { lastModified: sameTime })];
  audio1DiffName.dispatchEvent({ type: 'change' });
  await microtasks(10);
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '4');

  // Same name & lastModified but different size passes
  findButtonByText(panel, '上一步').click();
  const audio1DiffSize = findByAttr(panel, 'data-maker-audio', '1');
  audio1DiffSize.files = [makeFakeFile('emo_gentle.wav', makeWavBytes(4.5), 'audio/wav', { lastModified: sameTime })];
  audio1DiffSize.dispatchEvent({ type: 'change' });
  await microtasks(10);
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '4');
});

test('a character can be made without audio, and still have faces', async (t) => {
  let body = null;
  const { toggleBtn, panel } = setupMaker(t, {
    fetchImpl: async (_url, init) => {
      body = init.body;
      return { ok: true, status: 200, json: async () => ({ character_id: 7, name: '小夜', folder: '小夜', check: { ok: true, issues: [] } }) };
    },
  });
  toggleBtn.click();
  fillStep1(panel, { name: '小夜', characterId: '', work: '', description: '', systemPrompt: '你是小夜。' });
  findButtonByText(panel, '下一步').click();
  const portrait = findByAttr(panel, 'data-maker-field', 'portraitDefault');
  portrait.files = [makeFakeFile('default.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  portrait.dispatchEvent({ type: 'change' });
  findButtonByText(panel, '下一步').click();

  const silent = findByAttr(panel, 'data-maker-field', 'textOnly');
  silent.checked = true;
  silent.dispatchEvent({ type: 'change' });
  assert.equal(findByAttr(panel, 'data-maker-audio', '0'), null);
  const face = findByAttr(panel, 'data-maker-portrait-emo', '0');
  face.files = [makeFakeFile('smile.png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]), 'image/png')];
  face.dispatchEvent({ type: 'change' });
  findButtonByText(panel, '下一步').click();
  assert.equal(panel.getAttribute('data-maker-step'), '4');
  findButtonByText(panel, '生成角色包').click();
  await microtasks(15);
  assert.equal(body.get('text_only'), '1');
  assert.ok(body.get('portrait_emotion_0'));
  assert.equal(body.get('emotion_audio_0'), null);
  assert.match(collectText(panel), /现在就可以用文字聊天/);
});
