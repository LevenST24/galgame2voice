import assert from 'node:assert/strict';
import test from 'node:test';
import { setup } from './helpers/adv_main.mjs';
import { tick } from './helpers/chat_stream.mjs';

test('text-only mode can send the next line once the reply text is on screen', async t => {
  const h = setup(t);
  h.state.global.voiceMode = false;
  h.getActive().settings.voiceProfileId = 7;
  h.app.fullRender();
  h.app.sendMessage('只看文字');
  await tick();
  const req = h.stream.requests.at(-1);
  const body = JSON.parse(req.options.body);
  await req.event('line', { index: 0, zh: '这句已经显示', ja: 'もう見えている', emotion: 'calm' });
  await req.event('progress', { stage: 'voice' });
  h.app.adv.action('advance');
  const send = h.app.adv.stage.stage.querySelector('.adv-player-send-btn');
  assert.equal(h.app.adv.player.state, 'input');
  assert.equal(send?.disabled, false);
  assert.equal(body.skip_tts, true);
  assert.equal(body.voice_profile_id, 7);
});
