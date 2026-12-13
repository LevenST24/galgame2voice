import assert from 'node:assert/strict';
import { initEngineDirectory } from '../frontend/src/controllers/engine_directory.js';

function setup(fetch, openDashboard) {
  globalThis.fetch = fetch;
  const events = {};
  const dom = {
    gSovitsDirectory: { value: '', addEventListener(name, handler) { events[name] = handler; } },
    gSovitsDirectoryStatus: { textContent: '' },
    gBrowseSovitsDirectory: { disabled: false, addEventListener() {} },
    gSaveSovitsDirectory: { disabled: false, addEventListener() {} },
  };
  const notifications = [];
  let invalidated = 0;
  const controller = initEngineDirectory(dom, (...args) => notifications.push(args), () => invalidated++,
    ...(openDashboard ? [openDashboard] : []));
  const type = value => { dom.gSovitsDirectory.value = value; events.input(); };
  return { dom, notifications, controller, type, invalidations: () => invalidated,
    value: () => dom.gSovitsDirectory.value, status: () => dom.gSovitsDirectoryStatus.textContent };
}
const response = (data, ok = true) => ({ ok, status: ok ? 200 : 400, json: async () => data });
const held = completions => () => new Promise(resolve => completions.push(resolve));
let passed = 0;
const scenario = async body => { await body(); passed++; };

await scenario(async () => {
  const t = setup(async () => response({ directory: 'D:/voice', message: 'ready' }));
  await t.controller.load();
  assert.equal(t.value(), 'D:/voice');
  assert.equal(t.status(), 'ready');
  t.type('unsaved');
  await t.controller.load();
  assert.equal(t.value(), 'unsaved');
});
await scenario(async () => {
  const completions = [];
  const t = setup(held(completions));
  const pending = t.controller.load();
  t.type('edited while loading');
  completions[0](response({ directory: 'stale' }));
  await pending;
  assert.equal(t.value(), 'edited while loading');
});
await scenario(async () => {
  const completions = [];
  const t = setup(held(completions));
  const first = t.controller.load();
  const second = t.controller.load();
  completions[1](response({ directory: 'new' }));
  await second;
  completions[0](response({ directory: 'old' }));
  await first;
  assert.equal(t.value(), 'new');
});
await scenario(async () => {
  const requests = [];
  const t = setup(async (url, options) => {
    requests.push({ url, body: JSON.parse(options.body) });
    return response({ selected_path: 'D:/chosen' });
  });
  await t.controller.browse();
  assert.equal(t.value(), 'D:/chosen');
  // A picked folder saves itself right after the pick.
  assert.equal(requests.length, 2);
  assert.equal(requests[0].body.file_type, 'directory');
  assert.deepEqual(requests[1], { url: '/api/system/sovits-directory', body: { directory: 'D:/chosen' } });
  assert.equal(t.dom.gBrowseSovitsDirectory.disabled, false);
});
// An unavailable dialog says so instead of looking like a cancel; a plain cancel stays quiet.
for (const [answer, check] of [
  [{ selected_path: '', picker_unavailable: true }, notifications => {
    assert.equal(notifications.length, 1);
    assert.match(notifications[0][0], /无法打开文件夹选择窗口/);
    assert.match(notifications[0][0], /粘贴/);
  }],
  [{ selected_path: '' }, notifications => assert.equal(notifications.length, 0)],
]) {
  await scenario(async () => {
    const t = setup(async () => response(answer));
    t.dom.gSovitsDirectory.value = 'keep current';
    await t.controller.browse();
    assert.equal(t.value(), 'keep current');
    check(t.notifications);
  });
}
await scenario(async () => {
  const t = setup(async (url, options) => {
    assert.equal(url, '/api/system/sovits-directory');
    assert.equal(options.method, 'PUT');
    assert.deepEqual(JSON.parse(options.body), { directory: 'D:/chosen' });
    return response({ directory: 'D:/canonical', message: 'saved' });
  });
  t.dom.gSovitsDirectory.value = ' D:/chosen ';
  await t.controller.save();
  assert.equal(t.value(), 'D:/canonical');
  assert.equal(t.invalidations(), 1);
  assert.equal(t.notifications.at(-1)[1], 'success');
  assert.equal(t.dom.gSaveSovitsDirectory.disabled, false);
});
await scenario(async () => {
  const t = setup(async () => response({ detail: '引擎缺少运行环境，请选择完整集成包' }, false));
  t.dom.gSovitsDirectory.value = 'D:/incomplete';
  await t.controller.save();
  assert.equal(t.value(), 'D:/incomplete');
  assert.equal(t.invalidations(), 0);
  assert.match(t.status(), /完整集成包/);
  assert.equal(t.dom.gSaveSovitsDirectory.disabled, false);
});
await scenario(async () => {
  const completions = [];
  const t = setup(held(completions));
  t.dom.gSovitsDirectory.value = 'D:/saved';
  const pending = t.controller.save();
  t.type('D:/next unsaved');
  completions[0](response({ directory: 'D:/saved', message: 'saved' }));
  await pending;
  assert.equal(t.value(), 'D:/next unsaved');
  assert.equal(t.invalidations(), 1);
  assert.match(t.status(), /尚未保存/);
});
await scenario(async () => {
  let requested = false;
  const t = setup(async () => { requested = true; });
  t.dom.gSovitsDirectory.value = '  ';
  assert.equal(await t.controller.save(), false);
  assert.equal(requested, false);
  assert.equal(t.notifications.at(-1)[1], 'error');
});
await scenario(async () => {
  const t = setup(async (url, options = {}) => response(options.method === 'PUT'
    ? { directory: 'D:/voice-new', message: 'saved' } : { directory: 'D:/voice', message: 'ready' }));
  await t.controller.load();
  assert.equal(t.controller.isDirty(), false);
  t.type('  D:/voice  ');
  assert.equal(t.controller.isDirty(), false, 'same trimmed directory as server is not dirty');
  t.type('D:/voice-new');
  assert.equal(t.controller.isDirty(), true);
  assert.equal(await t.controller.save(), true);
  assert.equal(t.controller.isDirty(), false);
});
await scenario(async () => {
  let openedDashboard = 0;
  const t = setup(async () => response({ directory: 'D:/canonical', message: 'saved' }), () => { openedDashboard += 1; });
  t.dom.gSovitsDirectory.value = 'D:/chosen';
  await t.controller.save();
  const last = t.notifications.at(-1);
  assert.equal(last[1], 'success');
  assert.equal(last[2]?.actionLabel, '前往运行状态');
  assert.equal(typeof last[2]?.onAction, 'function');
  last[2].onAction();
  assert.equal(openedDashboard, 1);
});

// Typing or pasting back the saved folder leaves nothing to save: the status must not keep
// promising a save that never comes, and later loads must show the folder's status again.
await scenario(async () => {
  let message = 'ready';
  const t = setup(async () => response({ directory: 'D:/voice', message }));
  await t.controller.load();
  t.type('D:/voice-x');
  assert.match(t.status(), /目录已修改/);
  t.type('D:/voice');
  assert.equal(t.controller.isDirty(), false);
  assert.equal(t.status(), 'ready');
  message = 'moved';
  await t.controller.load();
  assert.equal(t.status(), 'moved');
});

console.log(`Engine directory: ${passed} scenarios passed`);
