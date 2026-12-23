import assert from 'node:assert/strict';
import test from 'node:test';
import { createLineFavoritesStore } from '../frontend/src/adv/line_favorites.js';
import { buildScriptExportFilename, exportDialogueScript } from '../frontend/src/adv/script_export.js';
import { saveVoiceFile, voiceFilename } from '../frontend/src/adv/voice_file.js';
import { GREETING } from '../frontend/src/store.js';
import { openLog } from './helpers/adv_log_app.mjs';

const greeting = { id: 'g', role: 'assistant', content: GREETING, noVoice: true };

test('导出剧本 saves the chat as a readable Markdown file', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const blobs = [], revoked = [], toasts = [], links = [];
  t.mock.method(URL, 'createObjectURL', blob => `blob:${blobs.push(blob)}`);
  t.mock.method(URL, 'revokeObjectURL', url => revoked.push(url));
  const favoritesStore = createLineFavoritesStore(null);
  favoritesStore.toggle('srv:42:1');
  const session = { id: 's', title: '放学后: <教室>', messages: [greeting,
    { id: 'u1', role: 'user', content: '一起回去吧。<img onerror=alert(1)>' }, { id: 'u2', role: 'user', content: '  ' },
    { id: 'a1', serverMessageId: 42, role: 'assistant', lines: [
      { index: 0, zh: '好呀！', ja: 'うん！' }, { index: 1, zh: '同じ', ja: '同じ' }, { index: 2, zh: ' ', ja: '' }] },
    { id: 'a2', role: 'assistant', content: '旧的回复', japanese: '旧い' }] };
  const { doc, button } = openLog(t, session, { favoritesStore, getSettings: () => ({ advPlayerName: '主角' }),
    wallNow: () => Date.UTC(2026, 11, 15, 2, 3, 4), onToast: (...toast) => toasts.push(toast) });
  const create = doc.createElement;
  doc.createElement = tag => {
    const element = create(tag);
    if (tag === 'a') element.click = () => links.push([element.href, element.download]);
    return element;
  };
  button('导出剧本').click();
  assert.deepEqual([links, revoked], [[['blob:1', '放学后-教室-script.md']], []]);
  t.mock.timers.tick(1000);
  assert.deepEqual(revoked, ['blob:1']);
  assert.equal(blobs[0].type, 'text/markdown;charset=utf-8');
  assert.equal(await blobs[0].text(), [
    '# 放学后: &lt;教室&gt;', '> 角色：栞 · 导出时间：2026-12-15 02:03:04 UTC · 共 4 句',
    '**主角**: 一起回去吧。&lt;img onerror=alert(1)&gt;', '**栞**: 好呀！\n> うん！', '**栞** ★: 同じ',
    '**栞**: 旧的回复\n> 旧い\n',
  ].join('\n\n'));
  session.hasMoreHistory = true;
  button('导出剧本').click();
  assert.deepEqual(toasts, [['已导出对话剧本', 'success'], ['已导出对话剧本（仅含当前已加载记录）', 'success']]);
});

test('the export takes in the reply being written, and an empty chat makes no file', () => {
  const toasts = [], urlApi = { createObjectURL: () => 'blob:', revokeObjectURL() {} };
  const run = more => exportDialogueScript({ doc: { createElement: () => ({}) }, urlApi, revokeDelayMs: 0,
    onToast: text => toasts.push(text), ...more });
  const messages = [{ id: 'u', role: 'user', content: '早' }];
  const liveMessage = { id: 'live', role: 'assistant', content: '早安' };
  assert.match(run({ session: { messages }, liveMessage }).markdown, /^# 对话剧本\n\n> 角色：角色.*共 2 句[^]*早安/);
  assert.deepEqual([run({ session: { messages: [greeting] } }).exported, toasts.at(-1)], [false, '当前会话暂无可导出的对话']);
  for (const [title, name] of [[null, 'dialogue-script.md'], [' ///...*** ', 'dialogue-script.md'],
    ['a'.repeat(100), `${'a'.repeat(64)}-script.md`]]) assert.equal(buildScriptExportFilename(title), name);
});

test('the voice of a line is saved under who said what; a refusal saves nothing', async t => {
  assert.equal(voiceFilename({ character_name: '栞', zh: '真的吗？ 那/好:吧', audio_url: '/a.wav?v=2' }), '栞 真的吗？ 那 好 吧.wav');
  assert.equal(voiceFilename({ character_name: '', zh: '', ja: 'うん...', audio_url: '/a.ogg' }), '角色 うん.ogg');
  assert.ok(voiceFilename({ character_name: '栞', zh: '好'.repeat(200), audio_url: '/a.wav' }).length < 60);
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const answers = [new Response('RIFF'), new Response('', { status: 404 })], saved = [];
  t.mock.method(globalThis, 'fetch', async () => answers.shift());
  const link = { click() { saved.push([this.download, this.href.startsWith('blob:')]); }, remove() {} };
  const doc = { createElement: () => link, body: { appendChild() {} } };
  const line = { character_name: '栞', zh: '晚安', audio_url: '/audio/favorites/a.wav' };
  await saveVoiceFile(doc, line);
  t.mock.timers.tick(30000);
  await assert.rejects(saveVoiceFile(doc, line), /404/);
  assert.deepEqual(saved, [['栞 晚安.wav', true]]);
});
