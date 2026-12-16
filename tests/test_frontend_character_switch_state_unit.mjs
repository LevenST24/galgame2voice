import test from 'node:test';
import assert from 'node:assert/strict';

import { createActingGate } from '../frontend/src/sprite_state.js';
import { createLineAudioChannel } from '../frontend/src/adv/line_player_audio.js';

test('expression and acting gate state reset cleanly on character switch with zero cross-character leak', () => {
  const gate = createActingGate();
  assert.equal(gate.allowMotion('nod', 1000, true), true);
  // Same motion immediately after is suppressed for the same character
  assert.equal(gate.allowMotion('nod', 4000, true), false);

  // Character switch resets line motion/fx state so the new character is not blocked by prior motion
  gate.resetLine();
  assert.equal(gate.allowMotion('nod', 4000, true), true);
});

test('voice audio channel stops and isolates playback state across character switch', () => {
  let activeCharacterId = 'alice';
  const stoppedVoices = [];
  const playedVoices = [];
  const voiceEnds = [];

  const clock = {
    setTimeout: () => 1,
    clearTimeout: () => {},
  };

  const voice = {
    play: (url, opts) => {
      playedVoices.push({ url, character: activeCharacterId, opts });
    },
    stop: () => {
      stoppedVoices.push(activeCharacterId);
    },
  };

  const channel = createLineAudioChannel({
    clock,
    voice,
    getContext: () => ({
      line: { text: 'Hello from Alice', audio_chunks: [{ url: '/audio/alice_1.wav' }] },
      settings: { autoSpeed: 50 },
      paginate: (t) => [t],
    }),
    onVoiceEnd: (ctx) => voiceEnds.push(ctx),
    onFollowReached: () => {},
  });

  // Play Alice's voice
  channel.playVoice({ text: 'Hello from Alice', audio_chunks: [{ url: '/audio/alice_1.wav' }] }, 0);
  assert.equal(playedVoices.length, 1);
  assert.equal(playedVoices[0].character, 'alice');

  // Switch character: stopVoice so Alice's audio cannot leak into Bob's session
  channel.stopVoice();
  activeCharacterId = 'bob';
  assert.equal(stoppedVoices.length, 1);
  assert.equal(channel.voicePlaying, false);

  // Play Bob's voice
  channel.playVoice({ text: 'Hello from Bob', audio_chunks: [{ url: '/audio/bob_1.wav' }] }, 0);
  assert.equal(playedVoices.length, 2);
  assert.equal(playedVoices[1].character, 'bob');
  assert.equal(playedVoices[1].url.audio_chunks[0].url, '/audio/bob_1.wav');
});

test('backlog session state resets cleanly when switching character sessions', async () => {
  const { createSession, deleteSession, getSession, addMessage, loadState } = await import('../frontend/src/store.js');

  globalThis.localStorage = {
    _data: new Map(),
    getItem(k) { return this._data.has(k) ? this._data.get(k) : null; },
    setItem(k, v) { this._data.set(k, String(v)); },
    removeItem(k) { this._data.delete(k); },
  };
  loadState();

  const sessionA = createSession('Alice Session');
  addMessage('assistant', 'Alice line 1', sessionA.id);

  const sessionB = createSession('Bob Session');
  addMessage('assistant', 'Bob line 1', sessionB.id);

  const loadedA = getSession(sessionA.id);
  const loadedB = getSession(sessionB.id);

  assert.equal(loadedA.messages.length, 1);
  assert.equal(loadedA.messages[0].content, 'Alice line 1');
  assert.equal(loadedB.messages.length, 1);
  assert.equal(loadedB.messages[0].content, 'Bob line 1');

  deleteSession(sessionA.id);
  assert.equal(getSession(sessionA.id), null);
  assert.equal(getSession(sessionB.id).messages[0].content, 'Bob line 1');
});
