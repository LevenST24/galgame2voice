import assert from 'node:assert/strict';
import test from 'node:test';
import { ALL_TRACKS, MUSIC_STORAGE_KEY, createStageMusic } from '../frontend/src/adv/stage_music.js';

function setup({ names = ['a.mp3', 'b.mp3'], saved = null, refuse = false, openTrack = undefined } = {}) {
  const world = { home: false, place: null, listening: false, voice: { isPlaying: false }, refuse, calls: [] };
  Object.assign(world, { tick: null, player: null });
  const data = new Map(saved ? [[MUSIC_STORAGE_KEY, JSON.stringify(saved)]] : []);
  const handlers = new Map();
  const doc = { visibilityState: 'visible', addEventListener: (type, run) => handlers.set(type, run),
    removeEventListener: type => handlers.delete(type) };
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
        async play() {
          if (world.refuse) throw Object.assign(new Error(), { name: 'NotAllowedError' });
          this.paused = false;
        },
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
  const run = (times = 60) => {
    for (let i = 0; i < times; i += 1) world.tick?.();
    return Number(world.player.volume.toFixed(3));
  };
  return { music, world, doc, handlers, run, stored: () => JSON.parse(data.get(MUSIC_STORAGE_KEY) || 'null') };
}
const settled = () => new Promise(resolve => { setTimeout(resolve, 0); });

test('music gets quieter under a voice, silent for the microphone, and stops at home and in a hidden tab', async () => {
  const { music, world, doc, run } = setup();
  await settled();
  assert.deepEqual([world.calls, world.player], [[], null], 'nothing is asked for before a track is chosen');
  await music.load(); music.choose('b.mp3');
  assert.deepEqual([world.player.src, world.player.loop, run()], ['/audio/music/b.mp3', true, 0.25]);
  world.voice.isPlaying = true;
  assert.equal(run(3), 0.1);
  world.listening = true;
  assert.deepEqual([run(3), world.player.muted], [0, true]);
  world.listening = false; world.voice.isPlaying = false; music.setLevel('high');
  assert.equal(run(), 0.5);
  for (const [leave, back] of [
    [() => { world.home = true; }, () => { world.home = false; }],
    [() => { doc.visibilityState = 'hidden'; }, () => { doc.visibilityState = 'visible'; }],
  ]) {
    leave(); run(1);
    assert.equal(world.player.paused, true);
    back(); run(1);
    assert.equal(world.player.paused, false);
  }
  music.choose('');
  assert.deepEqual([world.player.paused, world.tick], [true, null]);
});

test('the saved choice plays on the next visit, after the first click when the browser asks for one', async () => {
  const { world, handlers, run } = setup({ saved: { track: 'a.mp3', level: 'low' }, refuse: true });
  await settled(); run(3); await settled();
  world.refuse = false; run(3);
  assert.equal(world.player.paused, true);
  handlers.get('pointerup')();
  assert.deepEqual([world.player.paused, run()], [false, 0.12]);
});

test('all tracks take turns, a list that cannot be played falls silent, and files come and go', async () => {
  const { music, world, stored } = setup();
  await music.load(); music.choose(ALL_TRACKS);
  const heard = [world.player.src.at(-5)];
  for (const event of ['ended', 'playing', 'ended', 'error']) {
    world.player.emit(event); heard.push(world.player.src.at(-5));
  }
  assert.deepEqual([heard, world.player.loop], [['a', 'b', 'b', 'a', 'b'], false]);
  world.player.emit('error');
  assert.equal(world.tick, null);
  assert.deepEqual(stored(), { track: ALL_TRACKS, level: 'mid', places: {} });
  const own = setup({ names: [] });
  await own.music.add([{ name: '夜.mp3' }]);
  assert.deepEqual([own.music.choice, own.world.player.src], ['夜.mp3', '/audio/music/夜.mp3']);
  await own.music.remove('夜.mp3');
  assert.deepEqual([own.music.choice, own.world.player.paused], ['', true]);
  await own.music.add([{ name: '1.mp3' }, { name: '2.mp3' }]);
  assert.equal(own.music.choice, ALL_TRACKS);
});

test('a place can have music of its own, which fades over when the story moves and is kept', async () => {
  const { music, world, run, stored } = setup();
  const sea = { id: 'w/sea', name: '海边' }, school = { id: 'w/school', name: '教室' };
  await music.load(); music.choose('a.mp3');
  world.place = school; music.setOnlyHere(true); music.choose('b.mp3');
  assert.deepEqual([world.player.src, music.onlyHere], ['/audio/music/b.mp3', true]);
  assert.deepEqual(stored(), { track: 'a.mp3', level: 'mid', places: { 'w/school': 'b.mp3' } });
  assert.equal(run(), 0.25);
  world.place = sea;
  assert.deepEqual([run(1), world.player.src], [0.15, '/audio/music/b.mp3']);
  assert.deepEqual([run(), world.player.src], [0.25, '/audio/music/a.mp3']);
  music.setOnlyHere(true); music.choose('');
  assert.equal(world.player.paused, true);
  world.place = school;
  assert.deepEqual([run(), world.player.src], [0.25, '/audio/music/b.mp3']);
  music.setOnlyHere(false);
  assert.equal(world.player.src, '/audio/music/a.mp3');
  // A phone that keeps the volume to itself cannot fade, but still changes the music.
  Object.defineProperty(world.player, 'volume', { get: () => 1, set() {} });
  music.setOnlyHere(true); music.choose('b.mp3');
  world.place = null; run();
  assert.deepEqual([world.player.src, world.player.muted], ['/audio/music/a.mp3', false]);

  const next = setup({ saved: { track: '', level: 'mid', places: { 'w/sea': 'b.mp3' } } });
  await settled();
  assert.equal(next.world.player, null);
  next.world.place = sea; next.world.tick();
  assert.deepEqual([next.world.player.src, next.run()], ['/audio/music/b.mp3', 0.25]);
  await next.music.remove('b.mp3');
  assert.deepEqual([next.stored().places, next.world.player.paused], [{}, true]);
});

test('with an access token the track is fetched first; one that comes too late is not played', async () => {
  const asked = {};
  const openTrack = url => new Promise((resolve, reject) => { asked[url.at(-5)] = { resolve, reject }; });
  const { music, world, run } = setup({ openTrack });
  await music.load(); music.choose('a.mp3'); run(3);
  assert.equal(world.player.paused, true);
  music.choose('b.mp3');
  asked.b.resolve('blob:b'); await settled();
  asked.a.resolve('blob:a'); await settled();
  assert.deepEqual([world.player.src, world.player.paused, run()], ['blob:b', false, 0.25]);
  music.choose(ALL_TRACKS); world.player.emit('ended');
  assert.equal(world.player.paused, true, 'the old track does not go on while the next is fetched');
  asked.a.reject(new Error('HTTP 404')); await settled();
  asked.b.resolve('blob:b2'); await settled();
  assert.equal(world.player.src, 'blob:b2');
  music.destroy();
});
