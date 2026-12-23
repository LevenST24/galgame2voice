import assert from 'node:assert/strict';
import test from 'node:test';

import { ALL_TRACKS, MUSIC_STORAGE_KEY, createStageMusic } from '../frontend/src/adv/stage_music.js';

function setup({ names = ['a.mp3', 'b.mp3'], saved = null, refuse = false, openTrack = undefined } = {}) {
  const world = { home: false, place: null, listening: false, voice: { isPlaying: false }, refuse, calls: [], tick: null, player: null };
  const data = new Map(saved ? [[MUSIC_STORAGE_KEY, JSON.stringify(saved)]] : []);
  const handlers = new Map();
  const doc = { visibilityState: 'visible', addEventListener: (type, run) => handlers.set(type, run), removeEventListener: type => handlers.delete(type) };
  const list = [...names];
  const music = createStageMusic({
    doc, voice: world.voice, listening: () => world.listening, atHome: () => world.home, getPlace: () => world.place,
    storage: { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value) },
    needsToken: () => Boolean(openTrack), openTrack,
    every: run => { world.tick = run; return () => { world.tick = null; }; },
    createAudio: () => {
      const on = new Map();
      world.player = {
        paused: true, volume: 1, src: '', loop: false,
        play() { if (world.refuse) return Promise.reject(Object.assign(new Error(), { name: 'NotAllowedError' })); this.paused = false; return Promise.resolve(); },
        pause() { this.paused = true; }, load() {}, removeAttribute() { this.src = ''; },
        addEventListener: (type, run) => on.set(type, run), emit: type => on.get(type)?.(),
      };
      return world.player;
    },
    request: async (url, { method = 'GET' } = {}) => {
      world.calls.push(`${method} ${decodeURIComponent(url)}`);
      const name = decodeURIComponent(url).split('/')[3];
      if (method === 'PUT') { list.push(name); return { name }; }
      if (method === 'DELETE') { list.splice(list.indexOf(name), 1); return {}; }
      return { tracks: list.map(item => ({ name: item, title: item, url: `/audio/music/${item}` })) };
    },
  });
  const run = (times = 60) => { for (let i = 0; i < times; i += 1) world.tick?.(); return Number(world.player.volume.toFixed(3)); };
  return { music, world, doc, handlers, run, stored: () => JSON.parse(data.get(MUSIC_STORAGE_KEY) || 'null') };
}
const settled = () => new Promise(resolve => { setTimeout(resolve, 0); });

test('without a chosen track nothing is asked for or played', async () => {
  const { world } = setup();
  await settled();
  assert.deepEqual(world.calls, []);
  assert.equal(world.player, null);
});

test('music gets quieter under a voice, silent for the microphone, and stops at home and in a hidden tab', async () => {
  const { music, world, doc, run } = setup();
  await music.load();
  music.choose('b.mp3');
  assert.equal(world.player.src, '/audio/music/b.mp3');
  assert.equal(world.player.loop, true);
  assert.equal(run(), 0.25);
  world.voice.isPlaying = true;
  assert.equal(run(3), 0.1);
  world.listening = true;
  assert.equal(run(3), 0);
  assert.equal(world.player.muted, true);
  world.listening = false; world.voice.isPlaying = false;
  music.setLevel('high');
  assert.equal(run(), 0.5);
  world.home = true;
  run(1);
  assert.equal(world.player.paused, true);
  world.home = false;
  run(1);
  assert.equal(world.player.paused, false);
  doc.visibilityState = 'hidden';
  run(1);
  assert.equal(world.player.paused, true);
  music.choose('');
  assert.equal(world.tick, null);
});

test('the saved choice plays on the next visit, after the first click when the browser asks for one', async () => {
  const { world, handlers, run } = setup({ saved: { track: 'a.mp3', level: 'low' }, refuse: true });
  await settled();
  run(3);
  await settled();
  assert.equal(world.player.paused, true);
  world.refuse = false;
  run(3);
  assert.equal(world.player.paused, true);
  handlers.get('pointerup')();
  assert.equal(world.player.paused, false);
  assert.equal(run(), 0.12);
});

test('all tracks take turns, and a list that cannot be played ends in silence', async () => {
  const { music, world, stored } = setup();
  await music.load();
  music.choose(ALL_TRACKS);
  assert.equal(world.player.src, '/audio/music/a.mp3');
  assert.equal(world.player.loop, false);
  world.player.emit('ended');
  assert.equal(world.player.src, '/audio/music/b.mp3');
  world.player.emit('playing');
  world.player.emit('ended');
  assert.equal(world.player.src, '/audio/music/a.mp3');
  world.player.emit('error');
  assert.equal(world.player.src, '/audio/music/b.mp3');
  world.player.emit('error');
  assert.equal(world.tick, null);
  assert.deepEqual(stored(), { track: ALL_TRACKS, level: 'mid', places: {} });
});

test('added music plays at once and a removed track stops', async () => {
  const { music, world } = setup({ names: [] });
  await music.add([{ name: '夜.mp3' }]);
  assert.equal(music.choice, '夜.mp3');
  assert.equal(world.player.src, '/audio/music/夜.mp3');
  await music.remove('夜.mp3');
  assert.equal(music.choice, '');
  assert.equal(world.player.paused, true);
  await music.add([{ name: '1.mp3' }, { name: '2.mp3' }]);
  assert.equal(music.choice, ALL_TRACKS);
});

test('a place can have music of its own, which fades over when the story moves', async () => {
  const { music, world, run, stored } = setup();
  await music.load();
  music.choose('a.mp3');
  world.place = { id: 'w/school', name: '教室' };
  music.setOnlyHere(true);
  music.choose('b.mp3');
  assert.equal(world.player.src, '/audio/music/b.mp3');
  assert.equal(music.onlyHere, true);
  assert.deepEqual(stored(), { track: 'a.mp3', level: 'mid', places: { 'w/school': 'b.mp3' } });
  assert.equal(run(), 0.25);

  world.place = { id: 'w/sea', name: '海边' };
  assert.equal(run(1), 0.15);
  assert.equal(world.player.src, '/audio/music/b.mp3');
  assert.equal(run(), 0.25);
  assert.equal(world.player.src, '/audio/music/a.mp3');

  music.setOnlyHere(true);
  music.choose('');
  assert.equal(world.player.paused, true);
  world.place = { id: 'w/school', name: '教室' };
  assert.equal(run(), 0.25);
  assert.equal(world.player.src, '/audio/music/b.mp3');
  music.setOnlyHere(false);
  assert.equal(world.player.src, '/audio/music/a.mp3');
});

test('going from a place that repeats a track to one where all take turns lets the next one follow', async () => {
  const { music, world, run } = setup();
  await music.load();
  music.choose(ALL_TRACKS);
  world.place = { id: 'w/sea', name: '海边' };
  music.setOnlyHere(true);
  music.choose('b.mp3');
  assert.equal(world.player.loop, true);
  world.place = null;
  run(1);
  assert.equal(world.player.src, '/audio/music/b.mp3');
  assert.equal(world.player.loop, false);
});

test('where the browser keeps the volume to itself, places still change the music', async () => {
  const { music, world, run } = setup();
  await music.load();
  music.choose('a.mp3');
  Object.defineProperty(world.player, 'volume', { get: () => 1, set() {} });
  world.place = { id: 'w/sea', name: '海边' };
  music.setOnlyHere(true);
  music.choose('b.mp3');
  world.place = null;
  run();
  assert.equal(world.player.src, '/audio/music/a.mp3');
  assert.equal(world.player.muted, false);
});

test('music of one place alone starts there on the next visit, and goes with its file', async () => {
  const { music, world, run, stored } = setup({ saved: { track: '', level: 'mid', places: { 'w/sea': 'b.mp3' } } });
  await settled();
  assert.equal(world.player, null);
  world.place = { id: 'w/sea', name: '海边' };
  world.tick();
  assert.equal(world.player.src, '/audio/music/b.mp3');
  assert.equal(run(), 0.25);
  await music.remove('b.mp3');
  assert.deepEqual(stored().places, {});
  assert.equal(world.player.paused, true);
});

test('with an access token the track is fetched first, and one that arrives too late or not at all is not played', async () => {
  /** @type {Record<string, { resolve: (value: string) => void, reject: (error: Error) => void }>} */
  const asked = {};
  const { music, world, run } = setup({ openTrack: url => new Promise((resolve, reject) => { asked[url] = { resolve, reject }; }) });
  await music.load();
  music.choose('a.mp3');
  run(3);
  assert.equal(world.player.paused, true); // Nothing to play yet.
  music.choose('b.mp3');
  asked['/audio/music/b.mp3'].resolve('blob:b');
  await settled();
  asked['/audio/music/a.mp3'].resolve('blob:a');
  await settled();
  assert.equal(world.player.src, 'blob:b');
  assert.equal(world.player.paused, false);
  assert.equal(run(), 0.25);

  music.choose(ALL_TRACKS);
  world.player.emit('ended');
  assert.equal(world.player.paused, true); // The old track does not go on while the next is fetched.
  asked['/audio/music/a.mp3'].reject(new Error('HTTP 404'));
  await settled();
  asked['/audio/music/b.mp3'].resolve('blob:b2');
  await settled();
  assert.equal(world.player.src, 'blob:b2');
  music.destroy();
});
