import assert from 'node:assert/strict';
import test from 'node:test';
import { createBehaviorSettings } from '../frontend/src/controllers/behavior_settings.js';
import { normalizePackCheckReport, renderPackCheckPanel } from '../frontend/src/controllers/pack_check.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const settle = () => new Promise((resolve) => setImmediate(resolve));

function textOf(el) {
  if (!el) return '';
  const own = el.textContent || '';
  const kids = Array.isArray(el.children) ? el.children.map(textOf).join('\n') : '';
  return [own, kids].filter(Boolean).join('\n');
}

function stubDownloads(t) {
  const clicked = [];
  const prevCreate = URL.createObjectURL;
  const prevRevoke = URL.revokeObjectURL;
  URL.createObjectURL = () => 'blob:pack-check';
  URL.revokeObjectURL = () => {};
  t.after(() => {
    URL.createObjectURL = prevCreate;
    URL.revokeObjectURL = prevRevoke;
  });
  return { clicked };
}

function setupEditor(t, {
  characterId = 11,
  characterName = '晴空',
  isBuiltin = false,
  writable = true,
  checkHandler,
  exportHandler,
} = {}) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const { clicked } = stubDownloads(t);
  const doc = fakeDocument();
  const origCreate = doc.createElement.bind(doc);
  doc.createElement = (tag) => {
    const el = origCreate(tag);
    if (String(tag).toLowerCase() === 'a') {
      el.click = () => clicked.push({ href: el.href, download: el.download });
    }
    return el;
  };
  const prevDoc = globalThis.document;
  globalThis.document = doc;

  const detailsEl = doc.createElement('details');
  detailsEl.open = true;
  const bodyEl = doc.createElement('div');
  detailsEl.appendChild(bodyEl);
  doc.body.appendChild(detailsEl);

  const toasts = [];
  const requestCalls = [];
  const exportCalls = [];

  const ctl = createBehaviorSettings({
    detailsEl,
    bodyEl,
    getCharacterId: () => characterId,
    getCharacterName: () => characterName,
    requestJson: async (url, init = {}) => {
      const urlStr = String(url);
      requestCalls.push({ url: urlStr, method: init.method || 'GET' });
      if (urlStr.endsWith('/check')) {
        return checkHandler ? checkHandler(urlStr, init) : {
          character_id: characterId,
          ok: true,
          errors: 0,
          warnings: 0,
          issues: [],
        };
      }
      return {
        character_id: characterId,
        character_name: characterName,
        is_builtin: isBuiltin,
        source: 'pack',
        has_pack_folder: !isBuiltin,
        writable: !isBuiltin && writable,
        validation_warning: null,
        config: { version: '1.0', base_turn_points: 1 },
      };
    },
    fetchImpl: async (url, init) => {
      exportCalls.push({ url: String(url), init });
      if (exportHandler) return exportHandler(url, init);
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'Content-Disposition': 'attachment; filename="pack.zip"' }),
        async blob() { return new Blob(['PK'], { type: 'application/zip' }); },
      };
    },
    showToast: (msg, kind) => toasts.push({ msg, kind }),
  });

  t.after(() => {
    ctl.dispose();
    globalThis.document = prevDoc;
  });

  return { doc, bodyEl, toasts, requestCalls, exportCalls, clicked, ctl };
}

test('检查 button sits next to 导出角色包, shows 检查中… while busy, blocks double-click, and renders issues in order', async (t) => {
  let resolveCheck;
  const h = setupEditor(t, {
    checkHandler: () => new Promise((resolve) => { resolveCheck = resolve; }),
  });
  await h.ctl.load();
  await settle();

  const checkBtn = h.bodyEl.querySelector('[data-behavior-action="check-pack"]');
  const exportBtn = h.bodyEl.querySelector('[data-behavior-action="export-pack"]');
  assert.ok(checkBtn, 'expected 检查 button');
  assert.ok(exportBtn, 'expected 导出角色包 button');
  assert.equal(checkBtn.textContent, '检查');
  assert.equal(checkBtn.disabled, false);

  // Verify 检查 is placed right next to 导出角色包
  const actionsBar = checkBtn.parentNode;
  const actionButtons = actionsBar.querySelectorAll('button').map((b) => b.getAttribute('data-behavior-action'));
  const checkIdx = actionButtons.indexOf('check-pack');
  const exportIdx = actionButtons.indexOf('export-pack');
  assert.equal(Math.abs(checkIdx - exportIdx), 1, '检查 button should sit next to 导出角色包');

  // Click starts check, shows 检查中… and prevents double click
  checkBtn.click();
  const busyBtn = h.bodyEl.querySelector('[data-behavior-action="check-pack"]');
  assert.equal(busyBtn.disabled, true);
  assert.equal(busyBtn.textContent, '检查中…');
  busyBtn.click();
  assert.equal(h.requestCalls.filter((c) => c.url.endsWith('/check')).length, 1);

  resolveCheck({
    character_id: 11,
    ok: false,
    errors: 1,
    warnings: 2,
    issues: [
      { severity: 'warning', code: 'version_format', message: '版本号「1.0」不是 x.y.z 格式。', path: 'manifest.json' },
      { severity: 'error', code: 'weight_missing', message: '引用的 GPT 权重文件不存在，请补齐文件。', path: 'gpt.ckpt' },
      { severity: 'warning', code: 'behavior_invalid', message: 'behavior.json 无效，导出时会被略去。', path: 'behavior.json' },
    ],
  });
  await settle();

  const panel = h.bodyEl.querySelector('[data-pack-check-result="true"]');
  assert.ok(panel, 'expected check checklist panel');
  const text = textOf(panel);
  const errPos = text.indexOf('必须先改（1）');
  const warnPos = text.indexOf('提示（2）');
  assert.ok(errPos >= 0, 'should show 必须先改（1）');
  assert.ok(warnPos > errPos, '必须先改 should appear before 提示');
  assert.match(text, /引用的 GPT 权重文件不存在/);
  assert.match(text, /gpt\.ckpt/);
  assert.match(text, /behavior\.json 无效，导出时会被略去/);
  assert.match(text, /behavior\.json/);
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="check-pack"]').textContent, '检查');
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="check-pack"]').disabled, false);
});

test('检查 renders 没有发现问题 when pack has zero issues', async (t) => {
  const h = setupEditor(t);
  await h.ctl.load();
  await settle();

  h.bodyEl.querySelector('[data-behavior-action="check-pack"]').click();
  await settle();

  const panel = h.bodyEl.querySelector('[data-pack-check-result="true"]');
  assert.ok(panel);
  assert.match(textOf(panel), /没有发现问题/);
});

test('导出角色包 blocks download and shows checklist when check finds errors', async (t) => {
  const h = setupEditor(t, {
    checkHandler: async () => ({
      character_id: 11,
      ok: false,
      errors: 1,
      warnings: 0,
      issues: [
        { severity: 'error', code: 'emotion_audio_duration', message: '参考音频时长不在 3–10 秒之间。', path: 'refs/gentle.wav' },
      ],
    }),
  });
  await h.ctl.load();
  await settle();

  h.bodyEl.querySelector('[data-behavior-action="export-pack"]').click();
  await settle();
  await settle();

  assert.equal(h.exportCalls.length, 0, 'must not call /export when check has errors');
  assert.equal(h.clicked.length, 0, 'must not trigger download when check has errors');
  const panel = h.bodyEl.querySelector('[data-pack-check-result="true"]');
  assert.ok(panel);
  assert.match(textOf(panel), /必须先改（1）/);
  assert.match(textOf(panel), /refs\/gentle\.wav/);
});

test('导出角色包 downloads without extra confirm and displays warnings when only warnings exist', async (t) => {
  const h = setupEditor(t, {
    checkHandler: async () => ({
      character_id: 11,
      ok: true,
      errors: 0,
      warnings: 1,
      issues: [
        { severity: 'warning', code: 'text_only_no_weights', message: '未配置语音权重，导出后只能文字聊天。', path: 'manifest.json' },
      ],
    }),
  });
  await h.ctl.load();
  await settle();

  h.bodyEl.querySelector('[data-behavior-action="export-pack"]').click();
  await settle();
  await settle();

  assert.equal(h.exportCalls.length, 1);
  assert.equal(h.exportCalls[0].url, '/api/characters/11/export');
  assert.equal(h.clicked.length, 1);
  const panel = h.bodyEl.querySelector('[data-pack-check-result="true"]');
  assert.ok(panel);
  assert.match(textOf(panel), /提示（1）/);
  assert.match(textOf(panel), /导出后只能文字聊天/);
});

test('导出上次保存版本 adds unsaved-changes notice to the checklist and proceeds if no errors', async (t) => {
  const h = setupEditor(t, {
    checkHandler: async () => ({
      character_id: 11,
      ok: true,
      errors: 0,
      warnings: 0,
      issues: [],
    }),
  });
  await h.ctl.load();
  await settle();

  const basePoints = h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]');
  basePoints.value = '4';
  basePoints.dispatchEvent({ type: 'input' });

  h.bodyEl.querySelector('[data-behavior-action="export-pack"]').click();
  await settle();
  assert.ok(h.bodyEl.querySelector('[data-behavior-prompt="export-pack"]'));
  assert.equal(h.exportCalls.length, 0);

  h.bodyEl.querySelector('[data-behavior-action="export-pack-saved"]').click();
  await settle();
  await settle();

  assert.equal(h.exportCalls.length, 1);
  assert.equal(h.clicked.length, 1);
  const panel = h.bodyEl.querySelector('[data-pack-check-result="true"]');
  assert.ok(panel);
  assert.match(textOf(panel), /提示（1）/);
  assert.match(textOf(panel), /有未保存的修改，没有包含在导出里/);
});

test('check API failure shows Chinese error and clears any previous checklist without downloading', async (t) => {
  let shouldFail = false;
  const h = setupEditor(t, {
    checkHandler: async () => {
      if (shouldFail) {
        const err = new Error('检查角色包失败，请稍后重试');
        err.status = 500;
        throw err;
      }
      return { character_id: 11, ok: true, errors: 0, warnings: 0, issues: [] };
    },
  });
  await h.ctl.load();
  await settle();

  // First check renders a checklist
  h.bodyEl.querySelector('[data-behavior-action="check-pack"]').click();
  await settle();
  assert.ok(h.bodyEl.querySelector('[data-pack-check-result="true"]'));

  // Subsequent failed check clears the checklist and shows Chinese error
  shouldFail = true;
  h.bodyEl.querySelector('[data-behavior-action="export-pack"]').click();
  await settle();
  await settle();

  assert.equal(h.bodyEl.querySelector('[data-pack-check-result="true"]'), null, 'must not leave stale or partial checklist');
  assert.equal(h.exportCalls.length, 0);
  const errEl = h.bodyEl.querySelector('[data-behavior-error="true"]');
  assert.match(errEl?.textContent || '', /检查角色包失败/);
  assert.equal(h.toasts.at(-1)?.kind, 'error');
});

test('the check says how much voice weight goes out with the pack, once', () => {
  const show = (raw) => textOf(renderPackCheckPanel(fakeDocument(), normalizePackCheckReport(raw)));
  const clean = show({ issues: [], weights_bytes: 310 * 1024 ** 2 });
  assert.match(clean, /没有发现问题/);
  assert.match(clean, /导出会带上语音权重（约 310 MB）/);
  assert.doesNotMatch(show({ issues: [], weights_bytes: 0 }), /语音权重/);
  const named = { severity: 'warning', code: 'weight_bundled', message: '导出时会带上「a.ckpt」（约 155 MB）', path: 'a.ckpt' };
  assert.doesNotMatch(show({ issues: [named], weights_bytes: 1024 ** 2 }), /导出会带上语音权重/);
});
