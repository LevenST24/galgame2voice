// Bringing characters in: a zip, a folder or a drop, with progress, questions and refusals; and redeem codes.
import assert from 'node:assert/strict';
import test from 'node:test';
import { packTarBlob } from '../frontend/src/tar_pack.js';
import { deferred, enter, fire, openPanel, reply, settle, withGlobals } from './helpers/session_panel.mjs';

const alice = { id: 8, name: '爱丽丝', system_prompt: '你是爱丽丝' };
const lamp = { id: 9, name: '小灯', system_prompt: '小灯' };
const ok = (...imported) => ({ imported: imported.map(([{ id, name }, more]) => ({ name, profile_id: id, ...more })) });
const EXISTS = { code: 'package_exists', names: ['下载 (3)'], display_names: ['爱丽丝'] };

async function setup(t, options) {
  const h = await openPanel(t, options);
  h.uploads = [];
  withGlobals(t, { XMLHttpRequest: class {
    constructor() { this.upload = {}; h.uploads.push(this); }
    open(method, url) { this.url = decodeURIComponent(url); }
    setRequestHeader() {}
    send(body) { this.body = body; }
  } });
  h.answerUpload = async (status, data) => {
    const xhr = h.uploads.at(-1);
    Object.assign(xhr, { status, responseText: typeof data === 'string' ? data : JSON.stringify(data) });
    xhr.onload();
    await settle();
  };
  h.choose = async () => {
    h.dom.sVoiceImportZipInput.files = [Object.assign(new Blob(['PK']), { name: 'alice.zip' })];
    fire(h.dom.sVoiceImportZipInput);
    await settle();
  };
  h.import = async (status, data) => { await h.choose(); await h.answerUpload(status, data); };
  return h;
}

test('importing explains refusals, asks before replacing, shows progress and gives the chat a character', async (t) => {
  const h = await setup(t);
  const button = h.dom.sVoiceImport;
  for (const [status, data, message] of [
    [422, { detail: '缺少参考音频' }, /^缺少参考音频$/], [502, '<html>Bad Gateway</html>', /运行状态/],
    [429, { detail: 'Too Many Requests' }, /稍候再试/],
  ]) {
    await h.import(status, data);
    assert.match(h.toast().msg, message);
    assert.equal(h.toast().kind, 'error');
  }
  await h.choose();
  h.uploads.pop().onerror();
  await settle();
  assert.match(h.toast().msg, /无法连接本机服务/);

  h.uploads.length = 0;
  h.answer = () => false;
  await h.import(409, EXISTS);
  assert.equal(h.asked[0], '已有同名角色包「爱丽丝」，覆盖它吗？旧的会先备份。');
  assert.deepEqual([h.uploads.length, button.disabled], [1, false]);
  h.answer = () => true;
  await h.import(409, EXISTS);
  const { url, upload } = h.uploads.at(-1);
  assert.equal(url, '/api/characters/import?filename=alice.zip&overwrite=1');
  upload.onprogress({ lengthComputable: true, loaded: 50, total: 100 });
  assert.equal(button.textContent, '正在导入…50%');
  upload.onprogress({ lengthComputable: true, loaded: 100, total: 100 });
  assert.equal(button.textContent, '正在解压和检查角色包…');
  await h.choose();
  assert.equal(h.uploads.length, 3, 'one import at a time');
  assert.equal(h.dom.sVoiceRescan.disabled, true);
  h.voices = [alice];
  await h.answerUpload(200, ok([alice]));
  assert.deepEqual([h.dom.sVoice.value, h.dom.sSystem.value, h.session.settings.voiceProfileId], ['8', '你是爱丽丝', 8]);
  assert.equal(h.sent('POST /api/chat/sessions')[0].voice_profile_id, 8);
  assert.deepEqual([h.sent('POST /api/voice/switch'), h.reloaded], [[{ profile_id: 8 }], [[8]]]);
  assert.equal(h.toast().msg, '已导入并选用「爱丽丝」，现在可以直接开始聊天');
  assert.deepEqual([button.textContent, button.disabled], ['导入角色包', false]);
});

test('the result names what was imported, what cannot speak yet and what was skipped', async (t) => {
  let opened = 0;
  const h = await setup(t, { voices: [alice], bound: 8, onOpenSessionSettings: () => { opened += 1; } });
  const mute = { missing_voice_weights: true };
  h.voices = [alice, lamp];
  for (const [data, message] of [
    [ok([alice]), /^已更新「爱丽丝」，当前会话正在使用这个角色$/], [ok([lamp]), /^已导入「小灯」，点「保存」即可使用$/],
    [ok([lamp, mute]), /^已导入「小灯」，但还不能出声/], [ok([alice], [lamp, mute]), /「小灯」，其中「小灯」还不能出声/],
    [ok([lamp, { skipped_emotions: ['happy', '生气'] }]), /；情绪「happy」、「生气」的参考音频不能用，已跳过/],
  ]) {
    await h.import(200, data);
    assert.match(h.toast().msg, message);
    assert.equal(h.dom.sVoice.value, String(data.imported[0].profile_id));
    assert.equal(h.session.settings.voiceProfileId, 8, 'a chat with a character keeps it until 保存');
  }
  h.session.settings.voiceProfileId = null;
  h.routes['POST /api/chat/sessions'] = () => reply(500, {});
  await h.import(200, ok([lamp], [alice]));
  assert.equal(h.session.settings.voiceProfileId, 9);
  assert.match(h.toast().msg, /已选用「小灯」，现在可以直接开始聊天；会话绑定尚未同步到本机服务/);
  h.session.settings.voiceProfileId = null;
  h.voices = [alice, { ...lamp, text_only: true }];
  await h.import(200, ok([lamp, mute]));
  assert.match(h.toast().msg, /^已导入并选用「小灯」，可以先用文字聊天/);
  assert.equal(h.sent('POST /api/voice/switch').length, 1, 'a character without weights is not sent to the engine');

  // The panel was closed during the import: leave the draft alone and offer the way back.
  await h.pick(8);
  h.dom.sSystem.value = '没保存的人设';
  await h.choose();
  h.dom.sessionModal.hidden = true;
  await h.answerUpload(200, ok([lamp]));
  assert.deepEqual([h.asked.length, h.dom.sVoice.value, h.dom.sSystem.value], [0, '8', '没保存的人设']);
  assert.equal(h.toast().msg, '已导入「小灯」，可在「角色与会话」中选用');
  h.toast().button.click();
  assert.equal(opened, 1);
});

test('a pack named like a voice the player made: keep both, replace or cancel', async (t) => {
  const h = await setup(t);
  const make = (name) => h.make('div', `ownVoiceClash${name}`);
  const [modal, text, keep, replace] = ['Modal', 'Text', 'Keep', 'Replace'].map(make);
  const close = modal.appendChild(h.doc.createElement('button'));
  close.setAttribute('data-close', '');
  modal.appendChild(h.doc.createElement('div')).className = 'modal';
  for (const [button, answer] of [[keep, 'keep_both'], [replace, 'replace'], [close, null]]) {
    const before = h.uploads.length;
    await h.import(409, { code: 'own_voice_same_name', names: ['爱丽丝'], suffix: '（自建）' });
    assert.match(text.textContent, /你自己建的音色「爱丽丝」.*改名为「爱丽丝（自建）」/);
    assert.equal(h.doc.activeElement, keep, 'keeping both is the default');
    button.click();
    await settle();
    assert.deepEqual([modal.hidden, h.uploads.length], [true, before + (answer ? 2 : 1)]);
    if (!answer) continue;
    assert.ok(h.uploads.at(-1).url.endsWith(`&same_name=${answer}`));
    await h.answerUpload(200, { ...ok([lamp]), kept_own_voices: [{ name: '爱丽丝', renamed_to: '爱丽丝（自建）' }] });
    assert.match(h.toast().msg, /；你自己建的「爱丽丝」已改名为「爱丽丝（自建）」$/);
  }
});

/** Reads a tar the way the server does: checks every header sum and follows long-name records. */
async function untar(blob) {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  const text = (from, size) => new TextDecoder().decode(bytes.subarray(from, from + size));
  const field = (from, size) => text(from, size).split('\0')[0];
  const files = [];
  let longName = '';
  let at = 0;
  for (let size; bytes[at]; at += 512 + Math.ceil(size / 512) * 512) {
    const sum = bytes.slice(at, at + 512).fill(0x20, 148, 156).reduce((total, byte) => total + byte, 0);
    assert.deepEqual([parseInt(field(at + 148, 8), 8), field(at + 257, 6)], [sum, 'ustar']);
    size = parseInt(field(at + 124, 12), 8);
    const content = text(at + 512, size);
    if (field(at + 156, 1) === 'x') {
      assert.equal(parseInt(content, 10), size);
      longName = /^\d+ path=(.*)\n$/.exec(content)[1];
      continue;
    }
    files.push([longName || [field(at + 345, 155), field(at, 100)].filter(Boolean).join('/'), content]);
    longName = '';
  }
  assert.deepEqual([...bytes.subarray(at)], Array(1024).fill(0));
  return files;
}

test('the tar packer keeps long Japanese names and contents, and refuses paths outside the folder', async () => {
  const long = `ムラサメ/${'とても長いフォルダ名です/'.repeat(12)}ありがとうございます、ご主人様。今日もずっと一緒にいてくれて.wav`;
  const split = `${'folder/'.repeat(16)}a.png`;
  const entries = [['\\爱丽丝\\refs\\gentle.wav', 'a'.repeat(513)], [long, 'b'.repeat(512)], [split, '']];
  const packed = packTarBlob(entries.map(([path, body]) => ({ path, file: new Blob([body]) })));
  assert.deepEqual(await untar(packed), [['爱丽丝/refs/gentle.wav', entries[0][1]], ...entries.slice(1)]);
  for (const [path, message, size = 1] of [
    ['///', /空路径/], ['a\0b', /非法字符/], ['../a', /不合法/], ['a/./b', /不合法/], ['a'.repeat(17000), /过长/],
    ['big', /8 GiB/, 0o77777777777 + 1],
  ]) {
    assert.throws(() => packTarBlob([{ path, file: { size } }]), message);
  }
});

const file = (name) => ({ name, isFile: true, file: (done) => done(Object.assign(new Blob([name]), { name })) });
const folder = (name, ...children) => ({ name, isDirectory: true, createReader: () => {
  const batches = [children, []];
  return { readEntries: (done) => done(batches.shift()) };
} });

test('a dropped or chosen folder is packed as it is; what cannot be a pack is refused', async (t) => {
  const h = await setup(t);
  const drag = async (type, ...entries) => {
    const items = entries.map((entry) => ({ webkitGetAsEntry: () => entry }));
    fire(h.dom.sessionModal, type, { dataTransfer: { types: ['Files'], items } });
    await settle();
    return !h.dom.sVoiceDropOverlay.classList.contains('hidden');
  };
  h.dom.sessionModal.hidden = true;
  assert.equal(await drag('dragenter'), false);
  h.dom.sessionModal.hidden = false;
  assert.deepEqual([await drag('dragenter'), await drag('dragover'), await drag('dragleave')], [true, true, false]);
  for (const [entries, message] of [
    [[file('a.zip'), file('b.zip')], /请一次拖入一个压缩包/], [[folder('空')], /拖入的文件夹为空/],
  ]) {
    await drag('drop', ...entries);
    assert.match(h.toast().msg, message);
  }
  assert.equal(h.uploads.length, 0);
  await drag('drop', folder('灯', file('manifest.json'), folder('refs', file('a.wav')), folder('__MACOSX', file('x'))));
  assert.deepEqual(await untar(h.uploads[0].body), [['灯/manifest.json', 'manifest.json'], ['灯/refs/a.wav', 'a.wav']]);
  await h.answerUpload(422, {});
  await drag('drop', file('alice.zip'));
  await h.answerUpload(422, {});
  h.dom.sVoiceImportDirInput.files = [Object.assign(new Blob(['{}']), { webkitRelativePath: '小灯/manifest.json' })];
  fire(h.dom.sVoiceImportDirInput);
  await settle();
  assert.deepEqual(await untar(h.uploads[2].body), [['小灯/manifest.json', '{}']]);
  assert.deepEqual(h.uploads.map(({ url }) => url.split('filename=')[1]), ['灯', 'alice.zip', '小灯']);
});

const pkg = (id, name, more) => ({ id, name, size: 2048, remaining: 2, ...more });
const LIST = 'POST /api/characters/redeem/list';
const GET_PACK = 'POST /api/characters/redeem/download';
async function redeem(t) {
  const h = await setup(t, { voices: [alice] });
  h.status = () => h.dom.sVoiceRedeemStatus.textContent;
  h.rows = () => h.dom.sVoiceRedeemList.children.map((row) => row.children.map((el) => el.textContent));
  h.query = async (code) => { h.dom.sVoiceRedeemCode.value = code; await h.press('sVoiceRedeemQuery'); };
  h.download = async () => { h.dom.sVoiceRedeemList.children[0].children[1].click(); await settle(); };
  await h.press('sVoiceRedeem');
  assert.equal(h.dom.sVoiceRedeemPanel.classList.contains('hidden'), false);
  return h;
}

test('a redeem code lists its packs, downloads with progress, asks before replacing and is not stored', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  const h = await redeem(t);
  const first = deferred();
  let left = 2;
  h.routes[LIST] = () => ({ packages: [
    pkg('alice', '爱丽丝', { remaining: left }), pkg('part', '断网', { remaining: 0, resumable: true })] });
  h.routes[GET_PACK] = ({ overwrite }) => (overwrite ? ok([alice]) : first.promise);
  await h.query(' G2V1.code ');
  assert.deepEqual(h.rows(), [['爱丽丝 · 2.0 KB · 还可下载 2 次', '下载并导入'], ['断网 · 2.0 KB · 可继续下载', '继续下载']]);
  assert.equal(h.dom.sVoiceRedeemCode.value, '');
  await h.download();
  const started = '正在下载「爱丽丝」… 0%（0.0 / 2.0 KB）';
  assert.equal(h.status(), started);
  for (const [progress, shown] of [
    [{ phase: 'idle' }, started],
    [{ phase: 'download', name: '爱丽丝', done: 3 * 1024 ** 2, total: 4 * 1024 ** 2 }, '正在下载「爱丽丝」… 75%（3.0 / 4.0 MB）'],
    [{ phase: 'import' }, '正在导入…'],
  ]) {
    h.routes['GET /api/characters/redeem/progress'] = () => progress;
    t.mock.timers.tick(1000);
    await settle();
    assert.equal(h.status(), shown);
  }
  left = 1;
  first.resolve(reply(409, EXISTS));
  await settle();
  assert.equal(h.asked.length, 1);
  assert.deepEqual(h.sent(GET_PACK).map(({ code, package_id: id, overwrite }) => [code, id, overwrite]),
    [['G2V1.code', 'alice', false], ['G2V1.code', 'alice', true]]);
  assert.equal([...h.stored.values()].some((value) => value.includes('G2V1')), false);
  assert.deepEqual([h.dom.sVoice.value, h.status(), h.rows()[0][0]], ['8', '', '爱丽丝 · 2.0 KB · 还可下载 1 次']);
  h.routes[GET_PACK] = () => reply(502, { detail: '下载服务器没有回应' });
  await h.download();
  assert.deepEqual([h.toast().msg, h.dom.sVoiceImport.disabled], ['下载服务器没有回应', false]);
});

test('a wrong, empty or replaced redeem code says so and never shows another code\'s packs', async (t) => {
  const h = await redeem(t);
  const { sVoiceRedeemCode: box } = h.dom;
  await h.query('  ');
  assert.match(h.status(), /请先粘贴兑换码/);
  h.routes[LIST] = () => ({ packages: [] });
  box.value = 'G2V1.none';
  fire(box, 'keydown', { key: 'Enter', isComposing: true });
  assert.equal(h.sent(LIST).length, 0, 'Enter that confirms an input method choice is not a query');
  fire(box, 'keydown', { key: 'Enter' });
  await settle();
  assert.equal(h.status(), '这个兑换码下没有可下载的角色包。');
  h.routes[LIST] = () => reply(400, { detail: '兑换码格式无效' });
  await h.query('G2V1.bad');
  assert.deepEqual([h.status(), box.value], ['兑换码格式无效', 'G2V1.bad']);

  const slow = { 'G2V1.old': deferred(), 'G2V1.first': deferred() };
  h.routes[LIST] = ({ code }) => slow[code]?.promise ?? { packages: [pkg('bob', '鲍勃', { size: 1024 })] };
  await h.query('G2V1.old');
  assert.equal(h.status(), '正在查询兑换码…');
  await h.query('G2V1.new');
  await h.query('G2V1.first');
  enter(box, 'G2V1.second', 'input');
  for (const { resolve } of Object.values(slow)) resolve({ packages: [pkg('old', '旧包')] });
  await settle();
  assert.deepEqual([h.status(), box.value], ['', 'G2V1.second']);
  assert.deepEqual(h.rows(), [['鲍勃 · 1.0 KB · 还可下载 2 次', '下载并导入']]);
});
