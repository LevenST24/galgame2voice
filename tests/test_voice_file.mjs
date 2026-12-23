import assert from 'node:assert/strict';
import test from 'node:test';
import { saveVoiceFile, voiceFilename } from '../frontend/src/adv/voice_file.js';

test('the file is named after who said what, in characters every system takes', () => {
  assert.equal(voiceFilename({ character_name: '栞', zh: '真的吗？ 那/好:吧', audio_url: '/audio/favorites/a.wav?v=2' }), '栞 真的吗？ 那 好 吧.wav');
  assert.equal(voiceFilename({ character_name: '', zh: '', ja: 'うん...', audio_url: '/audio/favorites/a.ogg' }), '角色 うん.ogg');
  assert.ok(voiceFilename({ character_name: '栞', zh: '好'.repeat(200), audio_url: '/a.wav' }).length < 60);
});

test('the voice is fetched and handed over as a download; a refusal saves nothing', async t => {
  const { fetch, setTimeout: later } = globalThis;
  t.after(() => { globalThis.fetch = fetch; globalThis.setTimeout = later; });
  const saved = [];
  const link = { click() { saved.push([this.download, this.href.startsWith('blob:')]); }, remove() {} };
  const doc = { createElement: () => link, body: { appendChild() {} } };
  const line = { character_name: '栞', zh: '晚安', audio_url: '/audio/favorites/a.wav' };
  globalThis.setTimeout = run => run();
  globalThis.fetch = async () => new Response('RIFF');
  await saveVoiceFile(doc, line);
  assert.deepEqual(saved, [['栞 晚安.wav', true]]);
  globalThis.fetch = async () => new Response('', { status: 404 });
  await assert.rejects(saveVoiceFile(doc, line), /404/);
  assert.equal(saved.length, 1);
});
