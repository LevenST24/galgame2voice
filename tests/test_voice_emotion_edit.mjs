import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { createVoiceAudition } from '../frontend/src/controllers/voice_audition.js';
import { createEmotionEditor, missingEmotions } from '../frontend/src/controllers/voice_emotion_edit.js';

const settle = async () => { for (let i = 0; i < 12; i += 1) await new Promise((resolve) => setImmediate(resolve)); };
const all = (el) => [el, ...(el.children || []).flatMap(all)];
const textOf = (el) => all(el).map((node) => node.textContent || '').join('\n');
const byField = (root, name) => all(root).find((el) => el.getAttribute?.('data-emotion-field') === name);
const byAction = (root, name) => all(root).find((el) => el.getAttribute?.('data-emotion-action') === name);
const byClass = (root, name) => all(root).filter((el) => el.classList?.contains(name));
const clip = (name = 'happy.wav') => new File(['x'.repeat(100)], name);

function withDocument(t) {
  const prev = globalThis.document;
  globalThis.document = fakeDocument();
  t.after(() => { globalThis.document = prev; });
}

function setupEditor(t, { seconds = 5, save = async () => ({}) } = {}) {
  withDocument(t);
  const calls = [];
  const toasts = [];
  let saved = 0;
  const editor = createEmotionEditor({
    requestJson: async (url, init) => { calls.push([url, init.method, init.body]); return save(); },
    showToast: (message, kind) => toasts.push([message, kind]),
    onSaved: () => { saved += 1; },
    onChange() {},
    probeDuration: async () => seconds,
  });
  return { editor, calls, toasts, savedCount: () => saved };
}

async function pick(form, file) {
  const input = byField(form, 'audio');
  input.files = [file];
  input.dispatchEvent({ type: 'change', target: input });
  await settle();
}

test('a new emotion is sent with its clip, transcript and language', async (t) => {
  const { editor, calls, toasts, savedCount } = setupEditor(t);
  editor.open(7, null, ['happy', 'sad']);
  const form = editor.formFor(null);
  byField(form, 'emotion').value = 'sad';
  await pick(form, clip());
  byField(form, 'text').value = ' 悲しいな。 ';
  byField(form, 'lang').value = 'ja';
  byAction(form, 'save').click();
  await settle();
  const [[url, method, body]] = calls;
  assert.deepEqual([url, method], ['/api/characters/7/emotions', 'PUT']);
  assert.deepEqual([body.get('emotion'), body.get('text'), body.get('lang'), body.get('audio').name], ['sad', '悲しいな。', 'ja', 'happy.wav']);
  assert.equal(savedCount(), 1);
  assert.equal(toasts[0][1], 'success');
  assert.equal(editor.formFor(null), null);
});

test('correcting only the transcript keeps the clip and an unlisted language', async (t) => {
  const { editor, calls } = setupEditor(t);
  editor.open(7, { emotion: 'gentle', text: '旧', lang: 'yue' });
  const form = editor.formFor('gentle');
  byField(form, 'text').value = '新';
  byAction(form, 'save').click();
  await settle();
  const body = calls[0][2];
  assert.deepEqual([body.get('emotion'), body.get('text'), body.get('lang'), body.has('audio')], ['gentle', '新', 'yue', false]);
});

test('a clip of the wrong length, no clip or no transcript is not sent', async (t) => {
  const { editor, calls } = setupEditor(t, { seconds: 12 });
  editor.open(7, null, ['happy']);
  const form = editor.formFor(null);
  byAction(form, 'save').click();
  assert.match(textOf(form), /请选择参考音频/);
  await pick(form, clip());
  byField(form, 'text').value = 'やった';
  byAction(form, 'save').click();
  assert.match(textOf(form), /12\.0 秒，需要 3–10 秒/);
  editor.open(7, { emotion: 'gentle', text: '' });
  byAction(editor.formFor('gentle'), 'save').click();
  assert.match(textOf(editor.formFor('gentle')), /请写下/);
  await settle();
  assert.deepEqual(calls, []);
});

test('a refused save keeps the form and shows the reason', async (t) => {
  const { editor, savedCount } = setupEditor(t, {
    save: async () => { throw Object.assign(new Error('HTTP 422'), { data: { detail: '这段音频已经用在情绪「gentle」上了' } }); },
  });
  editor.open(7, null, ['happy']);
  const form = editor.formFor(null);
  await pick(form, clip());
  byField(form, 'text').value = 'やった';
  byAction(form, 'save').click();
  await settle();
  assert.equal(editor.formFor(null), form);
  assert.match(textOf(form), /已经用在情绪/);
  assert.equal(byField(form, 'text').value, 'やった');
  assert.equal(byAction(form, 'save').disabled, false);
  assert.equal(savedCount(), 0);
});

test('missing emotions ignore letter case', () => {
  const missing = missingEmotions([{ emotion: 'Gentle' }, { emotion: 'custom' }]);
  assert.equal(missing.includes('gentle'), false);
  assert.equal(missing.length, 6);
});

test('the bench offers editing for packages only, also without weights', async (t) => {
  withDocument(t);
  const row = { emotion: 'gentle', text: 'x', lang: 'ja', duration_s: 4, playable: true, issues: [] };
  const answers = {
    1: { kind: 'package', text_only: true, emotions: [row] },
    2: { kind: 'custom', text_only: false, emotions: [row] },
    3: { kind: 'builtin', is_builtin: true, text_only: true, emotions: [] },
  };
  let selected = 1;
  const panel = document.createElement('div');
  const bench = createVoiceAudition({
    panel, getCharacterId: () => selected, showToast() {},
    requestJson: async (url) => (url.includes('/voice-audition') ? answers[selected] : { state: 'ready' }),
  });
  t.after(() => bench.dispose());
  bench.toggle();
  await settle();
  assert.equal(byClass(panel, 'audition-edit-btn').length, 1);
  byClass(panel, 'audition-add-btn')[0].click();
  assert.ok(byField(panel, 'emotion'));
  byAction(panel, 'cancel').click();
  assert.equal(byField(panel, 'emotion'), undefined);
  for (const id of [2, 3]) {
    selected = id;
    await bench.onCharacterChange(id);
    await settle();
    assert.equal(byClass(panel, 'audition-edit-btn').length + byClass(panel, 'audition-add-btn').length, 0);
  }
});
