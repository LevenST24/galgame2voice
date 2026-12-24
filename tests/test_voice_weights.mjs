import assert from 'node:assert/strict';
import test from 'node:test';
import { suggestWeight, weightVersion } from '../frontend/src/controllers/voice_weights.js';
import { modelFileLabels } from '../frontend/src/controllers/voice_custom.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

globalThis.localStorage ??= { getItem: () => null, setItem() {}, removeItem() {} };

const settle = async () => { for (let i = 0; i < 12; i += 1) await new Promise((resolve) => setImmediate(resolve)); };

const SCAN = {
  gpt_weights: [
    { name: 'mine.ckpt', path: 'C:\\app\\characters\\star\\mine.ckpt' },
    { name: 'other.ckpt', path: 'D:\\GPT-SoVITS\\GPT_weights\\other.ckpt' },
  ],
  sovits_weights: [
    { name: 'a.pth', path: 'D:\\GPT-SoVITS\\SoVITS_weights\\a.pth' },
    { name: 'b.pth', path: 'D:\\GPT-SoVITS\\SoVITS_weights\\b.pth' },
  ],
  audio_files: [],
};

async function setup(t, { put } = {}) {
  const doc = fakeDocument();
  const prev = { document: globalThis.document, fetch: globalThis.fetch };
  globalThis.document = doc;
  const profiles = [
    { id: 1, name: '澄川 栞', is_builtin: true, text_only: true },
    {
      id: 2, name: '星见轻音', text_only: true, gpt_weights_path: '', sovits_weights_path: '',
      ref_audio_path: 'characters/star/refs/gentle.wav',
    },
    {
      id: 3, name: '爱丽丝', text_only: false, gpt_weights_path: 'characters/alice/gone.ckpt',
      sovits_weights_path: 'D:\\GPT-SoVITS\\SoVITS_weights\\a.pth', ref_audio_path: 'characters/alice/refs/x.wav',
    },
  ];
  const puts = [];
  const reloaded = [];
  let scans = 0;
  const response = (data, status = 200) => ({
    ok: status < 400, status, headers: new Headers({ 'content-type': 'application/json' }),
    async json() { return data; }, async text() { return JSON.stringify(data); },
  });
  globalThis.fetch = async (url, init = {}) => {
    const path = String(url);
    if (path === '/api/voice/scan-models') { scans += 1; return response(SCAN); }
    if (path === '/api/voice/profiles') return response({ profiles, active_profile_id: null });
    if (init.method === 'PUT') {
      const body = JSON.parse(init.body);
      puts.push([path, body]);
      if (put) return put(response);
      const profile = profiles.find((p) => path.endsWith(`/${p.id}`));
      Object.assign(profile, body, { text_only: false });
      return response({ status: 'updated', profile });
    }
    return response({});
  };
  const mk = (tag, id) => Object.assign(doc.createElement(tag), { id });
  const dom = {
    sVoice: mk('select', 'sVoice'), sVoiceLightPackNote: mk('div', 'sVoiceLightPackNote'),
    sVoiceWeights: mk('details', 'sVoiceWeights'), sCustomVoiceBox: mk('div', 'sCustomVoiceBox'),
    sSystem: mk('textarea', 'sSystem'), toastRoot: mk('div', 'toastRoot'),
    sSave: mk('button', 'sSave'), sMaxTokens: mk('input', 'sMaxTokens'),
  };
  for (const id of ['sTitle', 'sTemp', 'sTopP', 'sFreq', 'sPres', 'sCtx', 'sTtsSpeed', 'sTtsTopK', 'sTtsTopP', 'sTtsTemp', 'sAiAdaptiveVoice']) {
    dom[id] = mk('input', id);
  }
  Object.values(dom).forEach((el) => doc.body.appendChild(el));
  const mod = await import('../frontend/src/controllers/voice_settings.js');
  mod.invalidateScannedModels();
  mod.initVoiceSettings(dom, { onCharactersChanged: (ids) => reloaded.push(ids) });
  t.after(() => { mod.disposeVoiceSettings(); Object.assign(globalThis, prev); });
  await mod.fetchVoiceProfiles({ silent: true });
  const find = (root, test_) => (test_(root) ? root : (root.children || []).map((c) => find(c, test_)).find(Boolean));
  const root = dom.sVoiceWeights;
  return {
    dom, root, puts, reloaded, profiles, mod, scans: () => scans,
    pick: async (id) => { dom.sVoice.value = String(id); dom.sVoice.dispatchEvent({ type: 'change' }); await settle(); },
    summary: () => find(root, (el) => el.tagName === 'SUMMARY').textContent,
    gpt: () => find(root, (el) => el.id === 'sVoiceWeights-gpt_weights'),
    sovits: () => find(root, (el) => el.id === 'sVoiceWeights-sovits_weights'),
    save: () => find(root, (el) => el.tagName === 'BUTTON'),
  };
}

test('a text-only package gets its weights from the page', async (t) => {
  const h = await setup(t);
  await h.pick(2);
  assert.equal(h.root.classList.contains('hidden'), false);
  assert.equal(h.root.open, true, 'nothing works until weights are chosen, so the section starts open');
  assert.equal(h.summary(), '语音权重：未配置');
  assert.equal(h.gpt().value, SCAN.gpt_weights[0].path, 'the only file in the character folder is preselected');
  assert.equal(h.sovits().value, '', 'files from elsewhere are never guessed');
  assert.equal(h.save().disabled, true, 'both files are needed');

  h.sovits().value = SCAN.sovits_weights[1].path;
  h.sovits().dispatchEvent({ type: 'change' });
  assert.equal(h.save().disabled, false);
  h.save().click();
  await settle();
  assert.deepEqual(h.puts, [['/api/voice/profiles/2', {
    gpt_weights_path: SCAN.gpt_weights[0].path, sovits_weights_path: SCAN.sovits_weights[1].path,
  }]]);
  assert.deepEqual(h.reloaded, [[2]], 'the stage must stop treating the character as text-only');
  assert.equal(h.summary(), '语音权重：mine.ckpt（star） · b.pth（SoVITS_weights）');
  assert.equal(h.save().disabled, true, 'nothing left to save');
  assert.equal(h.dom.sVoiceLightPackNote.classList.contains('hidden'), true);
});

test('a character made without audio is told what is still missing', async (t) => {
  const h = await setup(t);
  h.profiles[1].ref_audio_path = '';
  await h.mod.fetchVoiceProfiles({ silent: true });
  await h.pick(2);
  h.gpt().value = SCAN.gpt_weights[0].path;
  h.gpt().dispatchEvent({ type: 'change' });
  h.sovits().value = SCAN.sovits_weights[1].path;
  h.sovits().dispatchEvent({ type: 'change' });
  h.save().click();
  await settle();
  assert.match(h.dom.toastRoot.children.map((toast) => toast.dataset.msg).join(), /还差参考音频.*试听台/);
});

test('a voiced character keeps the section closed, scans only when opened and sends only what changed', async (t) => {
  const h = await setup(t);
  await h.pick(3);
  assert.equal(h.root.open, false);
  assert.equal(h.scans(), 0);
  h.root.open = true;
  h.root.dispatchEvent({ type: 'toggle' });
  await settle();
  assert.equal(h.scans(), 1);
  assert.equal(h.gpt().value, 'characters/alice/gone.ckpt', 'a weight the scan did not list stays selected');
  assert.equal(h.sovits().value, SCAN.sovits_weights[0].path);
  assert.equal(h.save().disabled, true);
  h.gpt().value = SCAN.gpt_weights[1].path;
  h.gpt().dispatchEvent({ type: 'change' });
  h.save().click();
  await settle();
  assert.deepEqual(h.puts[0][1], { gpt_weights_path: SCAN.gpt_weights[1].path });
});

test('built-in, custom-new and empty selections have no weights section', async (t) => {
  const h = await setup(t);
  await h.pick(2);
  for (const id of [1, '__custom__', '']) {
    await h.pick(id);
    assert.equal(h.root.classList.contains('hidden'), true, `hidden for ${id}`);
  }
});

test('a failed save keeps the choice so it can be retried', async (t) => {
  const h = await setup(t, { put: (response) => response({ detail: 'Invalid file path: outside' }, 400) });
  await h.pick(2);
  h.sovits().value = SCAN.sovits_weights[0].path;
  h.sovits().dispatchEvent({ type: 'change' });
  const error = console.error;
  console.error = () => {};
  t.after(() => { console.error = error; });
  h.save().click();
  await settle();
  assert.equal(h.sovits().value, SCAN.sovits_weights[0].path);
  assert.equal(h.save().disabled, false);
  assert.deepEqual(h.reloaded, []);
});

test('a catalog refresh keeps an unsaved choice', async (t) => {
  const h = await setup(t);
  await h.pick(2);
  h.sovits().value = SCAN.sovits_weights[1].path;
  h.sovits().dispatchEvent({ type: 'change' });
  await h.mod.loadSessionVoiceSelect(null, { preserveDraft: true });
  await settle();
  assert.equal(h.sovits().value, SCAN.sovits_weights[1].path);
});

test('files from different model versions are flagged but still allowed', async (t) => {
  const v4 = { name: 'k.pth', path: 'D:\\GPT-SoVITS\\SoVITS_weights_v4\\k.pth' };
  SCAN.sovits_weights.push(v4);
  t.after(() => { SCAN.sovits_weights.pop(); });
  const h = await setup(t);
  await h.pick(2);
  const warning = () => h.root.children[1].children[2];
  h.gpt().value = SCAN.gpt_weights[1].path;
  h.sovits().value = v4.path;
  h.sovits().dispatchEvent({ type: 'change' });
  assert.match(warning().textContent, /不同版本的训练（v1 和 v4）/);
  assert.equal(h.save().disabled, false);
  h.sovits().value = SCAN.sovits_weights[0].path;
  h.sovits().dispatchEvent({ type: 'change' });
  assert.equal(warning().classList.contains('hidden'), true);
  assert.equal(weightVersion('E:/GPT-SoVITS/GPT_weights_v2ProPlus/a.ckpt'), 'v2proplus');
  assert.equal(weightVersion('characters/star/a.ckpt'), '', 'a character folder says nothing about the version');
});

test('the panel save also saves picked weights, but never a mere preselection', async (t) => {
  const h = await setup(t);
  h.dom.sMaxTokens.value = '2048';
  await h.pick(2);
  h.dom.sSave.click();
  await settle();
  assert.equal(h.puts.length, 0);
  await h.pick(2);
  h.sovits().value = SCAN.sovits_weights[1].path;
  h.sovits().dispatchEvent({ type: 'change' });
  h.dom.sSave.click();
  await settle();
  assert.equal(h.puts.filter(([path]) => path === '/api/voice/profiles/2').length, 1);
});

test('suggestWeight and labels', () => {
  const two = [{ name: 'x.ckpt', path: '/app/characters/star/x.ckpt' }, { name: 'x.ckpt', path: '/app/characters/star/old/x.ckpt' }];
  const profile = { ref_audio_path: 'characters/star/refs/a.wav' };
  assert.equal(suggestWeight(profile, 'gpt_weights_path', two), '', 'two candidates are the user\'s call');
  assert.equal(suggestWeight(profile, 'gpt_weights_path', two.slice(0, 1)), two[0].path);
  assert.equal(suggestWeight({ gpt_weights_path: 'characters/star/x.ckpt' }, 'gpt_weights_path', two), two[0].path);
  assert.deepEqual(modelFileLabels(two), ['star / x.ckpt', 'old / x.ckpt']);
});
