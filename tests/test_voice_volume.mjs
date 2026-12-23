import assert from 'node:assert/strict';
import test from 'node:test';
import { createVoiceVolume, VOICE_VOLUME_STORAGE_KEY } from '../frontend/src/adv/voice_volume.js';
import { StreamAudioController } from '../frontend/src/audio_player.js';

const memory = (value) => {
  const store = new Map(value ? [[VOICE_VOLUME_STORAGE_KEY, value]] : []);
  return { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) };
};

function fakeVoice() {
  return { played: [], volumes: [], isPlaying: false, stops: 0,
    playLine(index, chunks, options) { this.played.push([index, options.volume]); this.isPlaying = true; return new Promise(() => {}); },
    stopLine() { this.stops++; this.isPlaying = false; }, setVolume(v) { this.volumes.push(v); } };
}

test('each character keeps its own volume, and an unchanged one plays as recorded', () => {
  let id = 1;
  const storage = memory(), voice = fakeVoice();
  const volume = createVoiceVolume({ getCharacter: () => ({ id }), voice, storage });
  assert.equal(voice.getVolume(), 1);
  volume.set(150);
  assert.deepEqual([volume.get(), voice.getVolume(), voice.volumes], [150, 1.5, [1.5]]);
  id = 2;
  assert.equal(voice.getVolume(), 1);
  id = 1;
  assert.equal(createVoiceVolume({ getCharacter: () => ({ id }), voice: fakeVoice(), storage }).get(), 150);
  volume.set(100);
  assert.equal(storage.getItem(VOICE_VOLUME_STORAGE_KEY), '{}');
});

test('unreadable or out-of-range saved volumes do no harm', () => {
  const at = value => createVoiceVolume({ getCharacter: () => ({ id: 1 }), voice: fakeVoice(), storage: memory(value) }).get();
  assert.deepEqual(['not json', '{"1":9999}', '{"1":"loud"}', 'null'].map(at), [100, 200, 100, 100]);
});

test('a sample plays the last line at the chosen volume, but never cuts into the chat', () => {
  const voice = fakeVoice();
  const messages = [{ role: 'assistant', id: 'm', lines: [{ index: 3, zh: '你好。', ja: 'こんにちは。', audio: { status: 'ready', chunks: [{ audio_url: '/a.wav' }] } }] }];
  const volume = createVoiceVolume({ getCharacter: () => ({ id: 1 }), getSession: () => ({ messages }), voice, storage: memory() });
  assert.equal(volume.sample(60), true);
  assert.equal(volume.sample(180), true, 'a second try replaces the first');
  assert.deepEqual([voice.played, voice.stops], [[[3, 0.6], [3, 1.8]], 1]);
  assert.equal(volume.get(), 100, 'listening does not save');
  volume.stopSample();
  voice.isPlaying = true;
  assert.equal(volume.sample(60), false);
  volume.stopSample();
  assert.equal(voice.stops, 2, 'a chat line is not stopped with the sample');
  messages[0].lines[0].audio = { status: 'skipped', chunks: [] };
  voice.isPlaying = false;
  assert.equal(volume.sample(60), false);
});

test('the volume sits after the analyser, and only a boost goes through the limiter', () => {
  class Node {
    out = new Set(); gain = { value: 1, setValueAtTime(v) { this.value = v; } };
    threshold = {}; knee = {}; ratio = {}; attack = {}; release = {};
    connect(node) { this.out.add(node); } disconnect() { this.out.clear(); }
  }
  const ctx = { currentTime: 0, destination: new Node(), createGain: () => new Node(), createDynamicsCompressor: () => new Node() };
  const player = new StreamAudioController();
  player.ctx = ctx; player.masterGain = new Node(); player.analyser = new Node();
  player.masterGain.connect(player.analyser); player.analyser.connect(ctx.destination);
  player.setVolume(1);
  assert.deepEqual([...player.analyser.out], [ctx.destination], 'as recorded: nothing added');
  player.setVolume(0.5);
  assert.deepEqual([...player.analyser.out], [player.outputGain]);
  assert.deepEqual([[...player.outputGain.out], player.outputGain.gain.value], [[ctx.destination], 0.5]);
  player.setVolume(2);
  const [limiter] = player.outputGain.out;
  assert.notEqual(limiter, ctx.destination);
  assert.deepEqual([[...limiter.out], player.outputGain.gain.value], [[ctx.destination], 2]);
  player.setVolume(1);
  assert.deepEqual([[...player.outputGain.out], player.outputGain.gain.value], [[ctx.destination], 1]);
  assert.deepEqual([...player.masterGain.out], [player.analyser]);
});
