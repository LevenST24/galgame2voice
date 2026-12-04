import assert from 'node:assert/strict';
import { state, loadState, DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { initVoiceSettings, formatRedeemProgress } from '../frontend/src/controllers/voice_settings.js';

const done = Math.round(1.2 * 1024 ** 3);
const total = Math.round(3.4 * 1024 ** 3);
assert.equal(formatRedeemProgress({ phase: 'download', done, total, name: '爱丽丝' }), '正在下载「爱丽丝」… 35%（1.2 / 3.4 GB）');
assert.equal(formatRedeemProgress({ phase: 'import', name: '爱丽丝' }), '正在导入…');

const store = new Map();
globalThis.localStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: (k) => store.delete(k) };
const mkEl = (val = '') => {
  const ls = {}, set = new Set();
  return {
    value: val, files: [], disabled: false, textContent: '', children: [], dataset: {}, style: { setProperty() {} },
    classList: {
      contains: (n) => set.has(n), add: (...a) => a.forEach((n) => set.add(n)), remove: (...a) => a.forEach((n) => set.delete(n)),
      toggle: (n, f) => ((f === undefined ? !set.has(n) : f) ? set.add(n) : set.delete(n), set.has(n)),
    },
    set innerHTML(h) { this.children = h.includes('不指定（沿用语音服务当前的声音）') ? [{ value: '' }] : []; },
    addEventListener(n, fn) { (ls[n] ||= []).push(fn); },
    async fire(n, ev) { for (const fn of [...(ls[n] || [])]) await fn(ev); },
    appendChild(c) { this.children.push(c); },
    focused: false, focus() { this.focused = true; },
    querySelectorAll: () => [], remove() {},
  };
};
const toastRoot = mkEl();
globalThis.document = { getElementById: (id) => (id === 'toastRoot' ? toastRoot : null), createElement: () => mkEl() };
loadState();
const session = { id: 's1', title: '测试', settings: { ...DEFAULT_SESSION_SETTINGS }, messages: [] };
state.sessions = [session];
state.activeId = session.id;
const ids = ['sessionModal', 'sSystem', 'sVoice', 'sVoiceActive', 'sVoiceImportZipInput', 'sVoiceImportDirInput',
  'sVoiceRescan', 'sVoiceDelete', 'sCvName', 'sCvGpt', 'sCvSovits', 'sCvRef', 'sCvPromptText', 'sCvCreate',
  'sVoiceRedeem', 'sVoiceRedeemPanel', 'sVoiceRedeemCode', 'sVoiceRedeemQuery', 'sVoiceRedeemList', 'sVoiceRedeemStatus'];
const dom = Object.assign(Object.fromEntries(ids.map((id) => [id, mkEl()])), {
  sVoiceImport: mkEl(), sVoiceImportFolder: mkEl(), sVoiceDropOverlay: mkEl(), sCustomVoiceBox: mkEl(), sCvLang: mkEl('ja'),
});
initVoiceSettings(dom);

const ok = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data });
const pkg = (id, name, size, remaining) => ({ id, name, size, remaining });
const status = () => dom.sVoiceRedeemStatus.textContent;
const rowLabel = (i = 0) => dom.sVoiceRedeemList.children[i]?.children[0]?.textContent;
const download = (i = 0) => dom.sVoiceRedeemList.children[i].children[1].fire('click');
// Types a code into the box and presses 查询; returns the click's promise.
const query = (value) => { dom.sVoiceRedeemCode.value = value; return dom.sVoiceRedeemQuery.fire('click'); };
const codeStored = (value) => [...store.values()].some((v) => String(v).includes(value));
// Routes fetch by URL fragment; the first matching handler answers, anything else gets {}.
const route = (handlers) => {
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    for (const [part, handler] of Object.entries(handlers)) if (u.includes(part)) return handler(opts);
    return ok({});
  };
};

const code = 'G2V1.sample-code-value';
let downloads = 0, firstStatus = '', sawImport = '', confirmed = '';
const bodies = [];
globalThis.window = { confirm: (msg) => { confirmed = msg; return true; } };
route({
  '/redeem/list': () => ok({ packages: [{ ...pkg('alice', '爱丽丝', 2048, downloads ? 1 : 2) }] }),
  '/redeem/progress': () => ok({ phase: 'download', done, total, name: '爱丽丝' }),
  '/redeem/download': (opts) => {
    bodies.push(JSON.parse(opts.body));
    downloads += 1;
    if (downloads === 1) {
      firstStatus = status();
      return ok({ code: 'package_exists', names: ['爱丽丝'], detail: '已有同名角色包：爱丽丝' }, 409);
    }
    sawImport = status();
    return ok({ status: 'ok', imported: [{ name: '爱丽丝', profile_id: 8 }] });
  },
  '/profiles': () => ok({ profiles: [{ id: 8, name: '爱丽丝', system_prompt: '你是爱丽丝' }], active_profile_id: 8 }),
});
await query(code);
assert.equal(dom.sVoiceRedeemCode.value, '');
assert.equal(codeStored(code), false);
assert.equal(rowLabel(), '爱丽丝 · 2.0 KB · 还可下载 2 次');
assert.equal(dom.sVoiceRedeemList.children[0].children[1].textContent, '下载并导入');
await download();
assert.equal(firstStatus, '正在下载「爱丽丝」… 0%（0.0 / 2.0 KB）');
assert.equal(sawImport, '正在导入…');
assert.equal(status(), '');
assert.equal(confirmed, '已有同名角色包「爱丽丝」，覆盖它吗？旧的会先备份。');
assert.equal(bodies[0].overwrite, false);
assert.equal(bodies[1].overwrite, true);
assert.equal(bodies[0].code, code);
assert.equal(dom.sVoice.value, '8');
assert.equal(dom.sSystem.value, '你是爱丽丝');
assert.equal(rowLabel(), '爱丽丝 · 2.0 KB · 还可下载 1 次');

route({ '/redeem/list': () => ok({ packages: [] }) });
await query('G2V1.empty-list-code');
assert.equal(dom.sVoiceRedeemCode.value, '');
assert.equal(status(), '这个兑换码下没有可下载的角色包。');

const bad = 'G2V1.missing-tail';
route({ '/redeem/list': () => ok({ detail: '兑换码格式无效，应为 G2V1.<地址>.<密钥>' }, 400) });
await query(bad);
assert.equal(dom.sVoiceRedeemCode.value, bad);
assert.equal(status(), '兑换码格式无效，应为 G2V1.<地址>.<密钥>');
assert.equal(codeStored(bad), false);

// Empty input shows inline guidance and focuses the input box
dom.sVoiceRedeemCode.focused = false;
await query('   ');
assert.equal(dom.sVoiceRedeemCode.focused, true);
assert.equal(status(), '请先粘贴兑换码（以 G2V1. 开头）。');

// While a query is in flight, the inline status shows progress until its answer arrives
let releaseQuery;
route({ '/redeem/list': async () => {
  await new Promise((resolve) => { releaseQuery = resolve; });
  return ok({ packages: [pkg('alice', '爱丽丝', 2048, 2)] });
} });
const pending = query('G2V1.slow-query-code');
assert.equal(status(), '正在查询兑换码…');
releaseQuery();
await pending;
assert.equal(status(), '');

let listCalls = 0, prevented = false;
route({ '/redeem/list': () => { listCalls += 1; return ok({ packages: [] }); } });
const keyEvent = (extra) => ({ key: 'Enter', isComposing: false, preventDefault: () => { prevented = true; }, ...extra });
dom.sVoiceRedeemCode.value = 'G2V1.enter-query-code';
await dom.sVoiceRedeemCode.fire('keydown', keyEvent({ isComposing: true }));
await dom.sVoiceRedeemCode.fire('keydown', keyEvent({ keyCode: 229 }));
assert.equal(listCalls, 0);
assert.equal(prevented, false);
await dom.sVoiceRedeemCode.fire('keydown', keyEvent());
assert.equal(listCalls, 1);
assert.equal(prevented, true);
assert.equal(dom.sVoiceRedeemCode.value, '');

// Race 1: a slow earlier redeem query, answered or failed late, must not overwrite or clear a newer query's list.
let resolveSlowCode, rejectSlowCode;
route({
  '/redeem/list': (opts) => (JSON.parse(opts.body).code === 'G2V1.slow-old'
    ? new Promise((resolve, reject) => { resolveSlowCode = resolve; rejectSlowCode = reject; })
    : ok({ packages: [pkg('bob', '鲍勃', 1024, 3)] })),
  '/redeem/download': (opts) => { bodies.push(JSON.parse(opts.body)); return ok({ status: 'ok', imported: [{ name: '鲍勃', profile_id: 12 }] }); },
  '/profiles': () => ok({ profiles: [{ id: 12, name: '鲍勃', system_prompt: '你是鲍勃' }], active_profile_id: 12 }),
});
for (const settle of [
  () => resolveSlowCode(ok({ packages: [pkg('stale', '旧包', 512, 1)] })),
  () => rejectSlowCode(new Error('旧查询超时')),
]) {
  const slowQuery = query('G2V1.slow-old');
  await query('G2V1.fast-new');
  assert.equal(rowLabel(), '鲍勃 · 1.0 KB · 还可下载 3 次');
  settle();
  await slowQuery;
  assert.equal(rowLabel(), '鲍勃 · 1.0 KB · 还可下载 3 次');
}

// Race 2: post-download list refresh from pkg1 must not wipe out pkg2's active download progress.
let resolvePostRefresh, resolvePkg2Download, listRefreshCount = 0;
const twoPacks = (r1, r2) => ok({ packages: [pkg('pkg1', '角色一', 1024, r1), pkg('pkg2', '角色二', 2048, r2)] });
route({
  '/redeem/list': () => {
    listRefreshCount += 1;
    if (listRefreshCount === 1) return twoPacks(2, 2);
    if (listRefreshCount === 2) return new Promise(resolve => { resolvePostRefresh = resolve; });
    return twoPacks(1, 1);
  },
  '/redeem/download': (opts) => (JSON.parse(opts.body).package_id === 'pkg1'
    ? ok({ status: 'ok', imported: [{ name: '角色一', profile_id: 21 }] })
    : new Promise(resolve => { resolvePkg2Download = resolve; })),
  '/profiles': () => ok({ profiles: [{ id: 21, name: '角色一', system_prompt: '一' }, { id: 22, name: '角色二', system_prompt: '二' }],
    active_profile_id: 21 }),
});
await query('G2V1.two-packs');
const pkg1Done = download(0);
while (!resolvePostRefresh) await new Promise(r => setImmediate(r));
const pkg2Done = download(1);
assert.match(status(), /正在下载「角色二」/);
resolvePostRefresh(twoPacks(1, 2));
await pkg1Done;
assert.match(status(), /正在下载「角色二」/);
resolvePkg2Download(ok({ status: 'ok', imported: [{ name: '角色二', profile_id: 22 }] }));
await pkg2Done;

route({ '/redeem/list': () => ok({ packages: [{ ...pkg('flaky', '断网', 2048, 0), resumable: true }] }) });
await query('G2V1.resumable-code');
assert.equal(rowLabel(), '断网 · 2.0 KB · 可继续下载');
assert.equal(dom.sVoiceRedeemList.children[0].children[1].textContent, '继续下载');

// The server reports idle while it re-lists the packages before a download starts; the shown status stays.
{
  const realSetInterval = globalThis.setInterval, realClearInterval = globalThis.clearInterval;
  let tick = null, finishDownload;
  globalThis.setInterval = (fn) => { tick = fn; return 1; };
  globalThis.clearInterval = () => { tick = null; };
  route({
    '/redeem/list': () => ok({ packages: [pkg('carol', '卡罗尔', 4096, 2)] }),
    '/redeem/progress': () => ok({ phase: 'idle' }),
    '/redeem/download': () => new Promise((resolve) => { finishDownload = resolve; }),
    '/profiles': () => ok({ profiles: [{ id: 30, name: '卡罗尔', system_prompt: '' }], active_profile_id: 30 }),
  });
  await query('G2V1.idle-progress-code');
  const downloading = download();
  const shown = status();
  assert.match(shown, /正在下载「卡罗尔」/);
  await tick();
  assert.equal(status(), shown);
  finishDownload(ok({ status: 'ok', imported: [{ name: '卡罗尔', profile_id: 30 }] }));
  await downloading;
  globalThis.setInterval = realSetInterval;
  globalThis.clearInterval = realClearInterval;
}

// Replacing the code while its query is in flight drops the stale answer.
{
  let releaseQuery;
  globalThis.fetch = (url) => String(url).includes('/redeem/list')
    ? new Promise((r) => { releaseQuery = () => r(ok({ packages: [pkg('stale', '旧码角色', 2048, 2)] })); })
    : Promise.resolve(ok({}));
  dom.sVoiceRedeemList.children = [];
  const pending = query('G2V1.original-code-value');
  assert.equal(status(), '正在查询兑换码…');
  dom.sVoiceRedeemCode.value = 'G2V1.replacement-code-value';
  releaseQuery();
  await pending;
  assert.equal(dom.sVoiceRedeemCode.value, 'G2V1.replacement-code-value');
  assert.equal(dom.sVoiceRedeemList.children.length, 0);
  assert.equal(status(), '');
}

toastRoot.children.forEach((c) => clearTimeout(c._timer));
console.log('package redeem frontend tests: passed');
