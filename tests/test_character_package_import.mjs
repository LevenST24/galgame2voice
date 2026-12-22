import assert from 'node:assert/strict';
import { packTarBlob } from '../frontend/src/tar_pack.js';
import { state, loadState, DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { initVoiceSettings, loadSessionVoiceSelect, FIRST_USE_VOICE_HINT } from '../frontend/src/controllers/voice_settings.js';

function parseUstar(bytes) {
  assert.equal(bytes.length % 512, 0);
  assert.equal(bytes.subarray(bytes.length - 1024).every((b) => b === 0), true);
  const dec = new TextDecoder('utf-8');
  const str = (b, s, n) => { const sl = b.subarray(s, s + n), i = sl.indexOf(0); return dec.decode(i < 0 ? sl : sl.subarray(0, i)); };
  const oct = (b, s, n) => parseInt(str(b, s, n).trim() || '0', 8);
  const files = [];
  let paxPath = null;
  for (let off = 0; off < bytes.length;) {
    const blk = bytes.subarray(off, off + 512);
    if (blk.every((b) => b === 0)) { assert.equal(bytes.subarray(off).every((b) => b === 0), true); break; }
    assert.equal(dec.decode(blk.subarray(257, 263)), 'ustar\0');
    assert.equal(dec.decode(blk.subarray(263, 265)), '00');
    let sum = 0;
    for (let i = 0; i < 512; i++) sum += i >= 148 && i < 156 ? 0x20 : blk[i];
    assert.equal(oct(blk, 148, 8), sum);
    const type = String.fromCharCode(blk[156]);
    assert.ok(type === '0' || type === 'x');
    const size = oct(blk, 124, 12), prefix = str(blk, 345, 155), name = str(blk, 0, 100);
    const pad = Math.ceil(size / 512) * 512;
    assert.equal(bytes.subarray(off + 512 + size, off + 512 + pad).every((b) => b === 0), true);
    const content = bytes.subarray(off + 512, off + 512 + size);
    off += 512 + pad;
    if (type === 'x') {
      // pax records: "<len> key=value\n", where <len> is the record's own byte length.
      const text = dec.decode(content);
      const len = parseInt(text, 10);
      assert.equal(new TextEncoder().encode(text).length, len);
      const match = /^\d+ path=(.*)\n$/s.exec(text);
      assert.ok(match);
      paxPath = match[1];
      continue;
    }
    files.push({ path: paxPath ?? (prefix ? `${prefix}/${name}` : name), size, content });
    paxPath = null;
  }
  return files;
}

// 1. tar_pack header fields, checksum, 512 alignment, and prefix long paths
{
  const audio = new Uint8Array(513).map((_, i) => (i * 7 + 3) & 0xff);
  const longPath = `characters/${'nested_folder_'.repeat(6)}爱丽丝/portrait/gentle.png`;
  assert.ok(new TextEncoder().encode(longPath).length > 100);
  const blob = packTarBlob([
    { path: '爱丽丝/refs/gentle.wav', file: new Blob([audio]) },
    { path: longPath, file: new Blob([new Uint8Array([1, 2, 3, 4])]) },
  ]);
  const parsed = parseUstar(new Uint8Array(await blob.arrayBuffer()));
  assert.deepEqual(parsed.map((f) => [f.path, f.size]), [['爱丽丝/refs/gentle.wav', 513], [longPath, 4]]);
  assert.deepEqual(parsed[0].content, audio);
}

// 1b. File names past the ustar fields (reference clips named after their Japanese transcript)
{
  const clip = 'ありがとうございます、ご主人様。今日もずっと一緒にいてくれて本当に嬉しいです.wav';
  const deep = `ムラサメ/${'とても長いフォルダ名です/'.repeat(12)}${clip}`;
  assert.ok(new TextEncoder().encode(clip).length > 100);
  const blob = packTarBlob([
    { path: `ムラサメ/refs/${clip}`, file: new Blob([new Uint8Array([9, 8, 7])]) },
    { path: deep, file: new Blob(['x'.repeat(700)]) },
    { path: 'ムラサメ/manifest.json', file: new Blob(['{}']) },
  ]);
  const parsed = parseUstar(new Uint8Array(await blob.arrayBuffer()));
  assert.deepEqual(parsed.map((f) => [f.path, f.size]), [[`ムラサメ/refs/${clip}`, 3], [deep, 700], ['ムラサメ/manifest.json', 2]]);
  assert.deepEqual([...parsed[0].content], [9, 8, 7]);
}

// --- Minimal DOM & XHR harness ---
const store = new Map();
globalThis.localStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) };
const mkEl = (val = '', classes = []) => {
  const ls = {}, set = new Set(classes);
  return {
    value: val, files: [], disabled: false, hidden: false, textContent: '', children: [], dataset: {}, style: { setProperty() {} },
    classList: { contains: (n) => set.has(n), add: (...a) => a.forEach((n) => set.add(n)), remove: (...a) => a.forEach((n) => set.delete(n)), toggle: (n, f) => (f === undefined ? !set.has(n) : f) ? (set.add(n), true) : (set.delete(n), false) },
    get options() { return this.children; },
    set innerHTML(h) { this.children = h.includes('不指定（沿用语音服务当前的声音）') ? [{ value: '' }] : []; },
    addEventListener(n, fn) { (ls[n] ||= []).push(fn); },
    removeEventListener(n, fn) { ls[n] = (ls[n] || []).filter((h) => h !== fn); },
    async fire(n, ev = {}) { for (const fn of [...(ls[n] || [])]) await fn(ev); },
    appendChild(c) { this.children.push(c); },
    append(...cs) { this.children.push(...cs); },
    querySelectorAll: () => [], remove() {},
  };
};
const tick = () => new Promise((r) => setTimeout(r, 0));

function setupEnv() {
  const toastRoot = mkEl();
  globalThis.document = { getElementById: (id) => (id === 'toastRoot' ? toastRoot : null), createElement: () => mkEl() };
  loadState();
  const session = { id: 's1', title: '测试', settings: { ...DEFAULT_SESSION_SETTINGS }, messages: [] };
  state.sessions = [session]; state.activeId = session.id;
  const ids = ['sessionModal', 'sSystem', 'sVoice', 'sVoiceActive', 'sVoiceImportZipInput', 'sVoiceImportDirInput', 'sVoiceRescan', 'sVoiceDelete', 'sCvName', 'sCvGpt', 'sCvSovits', 'sCvRef', 'sCvPromptText', 'sCvCreate'];
  const dom = Object.assign(Object.fromEntries(ids.map((id) => [id, mkEl()])), {
    sVoiceImport: mkEl('', ['btn', 'primary']), sVoiceImportFolder: mkEl('', ['btn', 'ghost']),
    sVoiceDropOverlay: mkEl('', ['hidden']), sCustomVoiceBox: mkEl('', ['hidden']), sCvLang: mkEl('ja'),
  });
  let openedSettings = 0, renderSidebarCalls = 0, renderHeaderCalls = 0;
  initVoiceSettings(dom, {
    onOpenSessionSettings: () => { openedSettings += 1; },
    renderSidebar: () => { renderSidebarCalls += 1; },
    renderHeader: () => { renderHeaderCalls += 1; },
  });
  return {
    dom, session, toastRoot,
    getOpenedSettings: () => openedSettings,
    getRenderCounts: () => ({ sidebar: renderSidebarCalls, header: renderHeaderCalls }),
    cleanup: () => toastRoot.children.forEach((c) => clearTimeout(c._timer)),
  };
}

// 2. First-use hint toggle + 409 confirm -> overwrite=1 & select new char; cancel -> no retry + failure toast
const xhrs = [];
const prevXHR = globalThis.XMLHttpRequest, prevWin = globalThis.window;
globalThis.XMLHttpRequest = class {
  constructor() { this.upload = {}; xhrs.push(this); }
  open(m, u) { this.method = m; this.url = u; } setRequestHeader() {} send() {}
};

const { dom, session, toastRoot, getOpenedSettings, getRenderCounts, cleanup } = setupEnv();
let profiles = [], confirmResult = false;
let confirmCalls = 0, confirmMessage = '';
globalThis.window = { confirm: (message) => { confirmCalls += 1; confirmMessage = message; return confirmResult; } };
const fetchCalls = [];
let switchShouldFail = false;
globalThis.fetch = async (url, init = {}) => {
  fetchCalls.push({ url: String(url), method: init.method || 'GET' });
  if (String(url).includes('/api/voice/switch') && switchShouldFail) {
    return { ok: false, status: 503, json: async () => ({ detail: 'engine not ready' }) };
  }
  return {
    ok: true, status: 200,
    json: async () => (String(url).endsWith('/profiles')
      ? { profiles, active_profile_id: profiles[0]?.id ?? null }
      : { profile: profiles[0]?.name || 'ok' }),
  };
};
const z1 = new Blob(['PK\x03\x04']); z1.name = 'alice.zip';
const lastToast = () => toastRoot.children.at(-1);
const switchCount = () => fetchCalls.filter((c) => c.url.includes('/api/voice/switch')).length;
const settle = async () => { await tick(); await tick(); };
// Picks the zip, answers the upload with status/body (objects become JSON), and waits for the import to finish.
async function importZip(status, body, beforeAnswer) {
  dom.sVoiceImportZipInput.files = [z1];
  const pending = dom.sVoiceImportZipInput.fire('change');
  await tick();
  beforeAnswer?.();
  const xhr = xhrs.at(-1);
  xhr.status = status;
  xhr.responseText = typeof body === 'string' ? body : JSON.stringify(body);
  xhr.onload();
  await pending;
}
const imported = (...entries) => ({ status: 'ok', imported: entries });
const EXISTS = { code: 'package_exists', names: ['爱丽丝'] };

try {
  await loadSessionVoiceSelect(session);
  assert.equal(dom.sVoiceActive.textContent, FIRST_USE_VOICE_HINT);
  assert.equal(dom.sVoiceImport.classList.contains('primary'), true);

  // 409 cancelled -> no retry
  confirmResult = false;
  await importZip(409, EXISTS);
  assert.equal(xhrs.length, 1);

  // 409 confirmed -> retry with overwrite=1 -> select imported profile & switch hint off
  confirmResult = true;
  dom.sVoiceImportZipInput.files = [z1];
  const pConfirm = dom.sVoiceImportZipInput.fire('change');
  await tick();
  assert.equal(xhrs.length, 2);
  xhrs[1].status = 409; xhrs[1].responseText = JSON.stringify(EXISTS);
  xhrs[1].onload();
  await tick();
  assert.equal(xhrs.length, 3);
  assert.match(xhrs[2].url, /overwrite=1/);
  xhrs[2].upload.onprogress({ lengthComputable: true, loaded: 50, total: 100 });
  assert.equal(dom.sVoiceImport.textContent, '正在导入…50%');
  // Upload done but the server is still extracting/checking: say so instead of freezing on 100%.
  xhrs[2].upload.onprogress({ lengthComputable: true, loaded: 100, total: 100 });
  assert.equal(dom.sVoiceImport.textContent, '正在解压和检查角色包…');
  profiles = [{ id: 8, name: '爱丽丝', system_prompt: '你是爱丽丝' }];
  xhrs[2].status = 200;
  xhrs[2].responseText = JSON.stringify(imported({ name: '爱丽丝', profile_id: 8 }));
  xhrs[2].onload();
  await pConfirm;
  assert.equal(dom.sVoice.value, '8');
  assert.equal(dom.sSystem.value, '你是爱丽丝');
  assert.equal(dom.sVoiceImport.classList.contains('primary'), false);
  assert.equal(dom.sVoiceActive.textContent, '语音已加载：爱丽丝');
  // Session had no character bound (voiceProfileId === null), so import must bind & persist immediately.
  await settle();
  assert.equal(session.settings.voiceProfileId, 8);
  assert.equal(lastToast()?.dataset.msg, '已导入并选用「爱丽丝」，现在可以直接开始聊天');
  assert.ok(!toastRoot.children.some((c) => String(c.dataset.msg || '').includes('已切换音色')));
  assert.ok(fetchCalls.some((c) => c.url.includes('/api/chat/sessions') && c.method === 'POST'));
  assert.ok(fetchCalls.some((c) => c.url.includes('/api/voice/switch') && c.method === 'POST'));
  assert.ok(getRenderCounts().sidebar >= 1);
  assert.ok(getRenderCounts().header >= 1);

  await importZip(422, { detail: '缺少参考音频' });
  assert.equal(lastToast()?.dataset.msg, '缺少参考音频');
  assert.match(lastToast()?.className || '', /toast-error/);

  // The import response says no voice weights are usable: the success toast says the character cannot speak yet.
  profiles = [{ id: 9, name: '缺权重小灯', system_prompt: '你是缺权重小灯。' }];
  await importZip(200, imported({ name: '缺权重小灯', folder: 'walk_noweight', character_id: 'walk_noweight', profile_id: 9, missing_voice_weights: true }));
  assert.equal(dom.sVoice.value, '9');
  assert.equal(lastToast()?.dataset.msg, '已导入「缺权重小灯」，但还不能出声：在「角色与会话」选中角色，再在「语音权重」里选好模型文件');
  assert.match(lastToast()?.className || '', /toast-success/);

  profiles = [{ id: 10, name: '爱丽丝', system_prompt: '你是爱丽丝' }];
  await importZip(200, imported({ name: '爱丽丝', profile_id: 10, missing_voice_weights: false }));
  assert.equal(session.settings.voiceProfileId, 8, 'already-bound session must not be overwritten on import');
  assert.equal(dom.sVoice.value, '10');
  assert.equal(lastToast()?.dataset.msg, '已导入「爱丽丝」，点「保存」即可使用');
  assert.match(lastToast()?.className || '', /toast-success/);

  // Updating the character this session already uses leaves nothing to press「保存」for.
  dom.sVoice.value = '8';
  profiles = [{ id: 8, name: '爱丽丝', system_prompt: '你是爱丽丝' }];
  await importZip(200, imported({ name: '爱丽丝', profile_id: 8, missing_voice_weights: false }));
  assert.equal(lastToast()?.dataset.msg, '已更新「爱丽丝」，当前会话正在使用这个角色');

  profiles = [{ id: 11, name: '爱丽丝', system_prompt: '你是爱丽丝' }, { id: 12, name: '缺权重小灯', system_prompt: '你是缺权重小灯。' }];
  await importZip(200, imported({ name: '爱丽丝', profile_id: 11, missing_voice_weights: false },
    { name: '缺权重小灯', profile_id: 12, missing_voice_weights: true }));
  assert.equal(lastToast()?.dataset.msg, '已导入「爱丽丝」、「缺权重小灯」，其中「缺权重小灯」还不能出声：在「角色与会话」选中角色，再在「语音权重」里选好模型文件');

  // The overwrite question names the character, not the folder the archive was unpacked into.
  confirmResult = false;
  await importZip(409, { code: 'package_exists', names: ['下载 (3)'], display_names: ['爱丽丝'] });
  assert.match(confirmMessage, /「爱丽丝」/);
  confirmResult = true;

  // Emotions the server left out of the package are named, with where to add them back.
  await importZip(200, imported({ name: '爱丽丝', profile_id: 11, missing_voice_weights: false, skipped_emotions: ['happy', '生气'] }));
  assert.match(lastToast()?.dataset.msg || '', /；情绪「happy」、「生气」的参考音频不能用，已跳过，可以在「试听台」里补上$/);

  // Closing Settings Center mid-import must not mutate hidden form fields, prompt confirm(),
  // or tell the user to click a hidden「保存」button.
  dom.sVoice.value = '11';
  dom.sSystem.value = '用户手写的未保存人设';
  confirmCalls = 0;
  profiles = [{ id: 11, name: '爱丽丝', system_prompt: '你是爱丽丝' }, { id: 13, name: '闭窗导入角色', system_prompt: '你是闭窗导入角色' }];
  await importZip(200, imported({ name: '闭窗导入角色', profile_id: 13, missing_voice_weights: false }), () => {
    dom.sessionModal.hidden = true;
    dom.sessionModal.classList.add('hidden');
  });
  assert.equal(confirmCalls, 0);
  assert.equal(session.settings.voiceProfileId, 8);
  assert.equal(dom.sVoice.value, '11');
  assert.equal(dom.sSystem.value, '用户手写的未保存人设');
  const closedToast = lastToast();
  assert.equal(closedToast?.dataset.msg, '已导入「闭窗导入角色」，可在「角色与会话」中选用');
  assert.match(closedToast?.className || '', /toast-success/);
  const actionBtn = closedToast?.children.find((c) => c.className === 'toast-action-btn');
  assert.equal(actionBtn?.textContent, '去选用');
  await actionBtn.fire('click', { stopPropagation() {} });
  assert.equal(getOpenedSettings(), 1);

  // Reopened on an unbound session, a missing-weights import auto-binds and renders,
  // updates #sVoiceActive to show text-only mode, and does not call /api/voice/switch
  // or overwrite the missing-weights toast.
  dom.sessionModal.hidden = false;
  dom.sessionModal.classList.remove('hidden');
  session.settings.voiceProfileId = null;
  dom.sVoiceActive.textContent = '';
  profiles = [{ id: 19, name: '缺权重小灯', system_prompt: '你是缺权重小灯。', text_only: true, is_builtin: false }];
  const switchBeforeMissing = switchCount();
  const countsBeforeMissing = getRenderCounts();
  await importZip(200, imported({ name: '缺权重小灯', profile_id: 19, missing_voice_weights: true }));
  await settle();
  assert.equal(session.settings.voiceProfileId, 19);
  assert.equal(switchCount(), switchBeforeMissing);
  assert.equal(getRenderCounts().sidebar, countsBeforeMissing.sidebar + 1);
  assert.equal(getRenderCounts().header, countsBeforeMissing.header + 1);
  assert.equal(dom.sVoiceActive.textContent, '当前角色：缺权重小灯 · 文字角色（未配置语音权重）');
  assert.equal(lastToast()?.dataset.msg, '已导入并选用「缺权重小灯」，可以先用文字聊天；想让角色出声，在「语音权重」里选好模型文件');

  // An unbound import whose /api/voice/switch fails must still call renderSidebar & renderHeader.
  session.settings.voiceProfileId = null;
  switchShouldFail = true;
  profiles = [{ id: 20, name: '无引擎小春', system_prompt: '你是无引擎小春。' }];
  const countsBeforeFailSwitch = getRenderCounts();
  await importZip(200, imported({ name: '无引擎小春', profile_id: 20, missing_voice_weights: false }));
  await settle();
  switchShouldFail = false;
  assert.equal(session.settings.voiceProfileId, 20);
  assert.equal(getRenderCounts().sidebar, countsBeforeFailSwitch.sidebar + 1);
  assert.ok(getRenderCounts().header > countsBeforeFailSwitch.header);

  // Importing multiple packages into an unbound session binds only the first and says so clearly.
  session.settings.voiceProfileId = null;
  profiles = [{ id: 21, name: 'A', system_prompt: '你是A' }, { id: 22, name: 'B', system_prompt: '你是B' }];
  await importZip(200, imported({ name: 'A', profile_id: 21, missing_voice_weights: false },
    { name: 'B', profile_id: 22, missing_voice_weights: false }));
  await settle();
  assert.equal(session.settings.voiceProfileId, 21);
  assert.equal(lastToast()?.dataset.msg, '已导入「A」、「B」，已选用「A」，现在可以直接开始聊天');

  // Non-JSON / English HTTP errors must show actionable Chinese guidance instead of bare HTTP codes.
  for (const [status, body, expected] of [
    [502, '<html>502 Bad Gateway</html>', /运行状态/],
    [429, JSON.stringify({ detail: 'Too Many Requests' }), /稍候再试/],
  ]) {
    await importZip(status, body);
    const msg = lastToast()?.dataset.msg || '';
    assert.match(msg, expected);
    assert.doesNotMatch(msg, /HTTP \d+/);
  }
} finally {
  globalThis.XMLHttpRequest = prevXHR; globalThis.window = prevWin;
  cleanup();
}
console.log('character_package_import simplified frontend tests: passed');
console.log('missing voice weights import hint: 1 scenario passed');
