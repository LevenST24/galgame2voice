import assert from 'node:assert/strict';
import test from 'node:test';
import { ALL_TRACKS, MUSIC_STORAGE_KEY, createMusicSection, createStageMusic,
} from '../frontend/src/adv/stage_music.js';
import { AMBIENCE_STORAGE_KEY, createAmbienceSection, createStageAmbience, renderSound, soundOf, SOUNDS } from '../frontend/src/adv/stage_ambience.js';
import { Element, fakeDocument } from './helpers/adv_dom.mjs';

function setup({ names = ['a.mp3', 'b.mp3'], saved = null, refuse = false, openTrack = undefined } = {}) {
  const doc = Object.assign(fakeDocument(), { visibilityState: 'visible' }), list = [...names];
  const world = { home: false, place: null, listening: false, voice: { isPlaying: false }, refuse, calls: [],
    tick: null, player: null, saved: saved && JSON.stringify(saved) };
  const music = createStageMusic({
    doc, voice: world.voice, listening: () => world.listening, atHome: () => world.home, getPlace: () => world.place,
    storage: { getItem: key => (key === MUSIC_STORAGE_KEY ? world.saved : null),
      setItem: (key, value) => { world.saved = value; } },
    needsToken: () => Boolean(openTrack), openTrack,
    every: run => { world.tick = run; return () => { world.tick = null; }; },
    createAudio: () => {
      world.player = Object.assign(new Element('audio'), { paused: true, volume: 1, loop: false, load() {},
        async play() {
          if (world.refuse) throw Object.assign(new Error(), { name: 'NotAllowedError' });
          this.paused = false;
        },
        pause() { this.paused = true; }, emit(type) { this.dispatchEvent({ type }); } });
      return world.player;
    },
    request: async (url, { method = 'GET' } = {}) => {
      world.calls.push(url);
      const name = decodeURIComponent(url).split('/')[3];
      if (method === 'PUT') list.push(name);
      if (method === 'DELETE') list.splice(list.indexOf(name), 1);
      return { name, tracks: list.map(item => ({ name: item, title: item, url: `/audio/music/${item}` })) };
    },
  });
  const run = (times = 60) => {
    for (let i = 0; i < times; i += 1) world.tick?.();
    return Number(world.player.volume.toFixed(3));
  };
  return { music, world, doc, run, stored: () => JSON.parse(world.saved) };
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
  const { world, doc, run } = setup({ saved: { track: 'a.mp3', level: 'low' }, refuse: true });
  await settled(); run(3); await settled();
  world.refuse = false; run(3);
  assert.equal(world.player.paused, true);
  doc.dispatchEvent({ type: 'pointerup' });
  assert.deepEqual([world.player.paused, run()], [false, 0.12]);
});

test('all tracks take turns, and a list that cannot be played falls silent', async () => {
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
  await own.music.add([{ name: '1.mp3' }, { name: '2.mp3' }]);
  assert.equal(own.music.choice, ALL_TRACKS);
});

test('a place can have music of its own, which fades over when the story moves and is kept', async () => {
  const { music, world, run, stored } = setup();
  const sea = { id: 'w/sea', name: '海边' }, school = { id: 'w/school', name: '教室' };
  const heard = times => [run(times), world.player.src.at(-5)];
  await music.load(); music.choose('a.mp3');
  world.place = school; music.setOnlyHere(true); music.choose('b.mp3');
  assert.deepEqual([heard(), music.onlyHere], [[0.25, 'b'], true]);
  assert.deepEqual(stored(), { track: 'a.mp3', level: 'mid', places: { 'w/school': 'b.mp3' } });
  world.place = sea;
  assert.deepEqual([heard(1), heard()], [[0.15, 'b'], [0.25, 'a']]);
  music.setOnlyHere(true); music.choose('');
  assert.equal(world.player.paused, true);
  world.place = school;
  assert.deepEqual(heard(), [0.25, 'b']);
  music.setOnlyHere(false);
  assert.deepEqual(heard(), [0.25, 'a']);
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

test('the 音乐 part of the 背景 panel does what is tapped and shows what is chosen', async () => {
  const { music, world, doc } = setup();
  const panel = createMusicSection(doc, music), all = tag => panel.elements.flatMap(el => el.querySelectorAll(tag));
  const chosen = () => all('button').filter(button => button.getAttribute('aria-pressed') === 'true')
    .map(button => button.textContent).join(' ');
  const tap = async label => {
    all('button').find(button => button.textContent.includes(label)).onclick(); await settled();
    return chosen();
  };
  world.place = { id: 'w/sea', name: '海边' };
  panel.open(); await settled();
  assert.deepEqual([chosen(), await tap('b.mp3'), await tap('响'), await tap('只在')],
    ['不放 所有地方 中', 'b.mp3 所有地方 中', 'b.mp3 所有地方 响', 'b.mp3 只在「海边」 响']);
  assert.deepEqual([await tap('轮流放'), await tap('所有地方'), await tap('移除')],
    ['轮流放 只在「海边」 响', 'b.mp3 所有地方 响', '不放 所有地方 响']);
  const input = Object.assign(all('input')[0], { files: [{ name: '夜.mp3' }] });
  input.onchange(); await settled();
  assert.equal(chosen(), '夜.mp3 所有地方 响');
});

test('环境音: a place gets the sound its name tells of, insects only at night', () => {
  const at = (name, time = 'day', id = 'work/bg_1') => soundOf({ id, name }, time);
  assert.deepEqual([at('海边黄昏'), at('雨天的海边'), at('学校天台'), at('教室'), at('公园'), at('公园', 'night'), at('bg_1', 'day', 'work/beach_noon')],
    ['waves', 'rain', 'wind', '', '', 'insects', 'waves']);
  assert.equal(soundOf(null, 'night'), '');
  assert.equal(at('教室', 'day', 'sea_story/classroom'), '', 'the name of the work is no place');
});

test('环境音: every sound is as loud as planned and its end runs into its beginning', async () => {
  for (const [sound] of SOUNDS) {
    const { channels } = await renderSound(sound, 2);
    for (const channel of channels) {
      assert.ok(channel.every(value => Math.abs(value) <= 0.951), sound);
      const power = Math.sqrt(channel.reduce((sum, value) => sum + value * value, 0) / channel.length);
      assert.ok(power > 0.02 && power < 0.12, `${sound} ${power}`);
      let step = 0;
      for (let i = 1; i < channel.length; i += 1) step = Math.max(step, Math.abs(channel[i] - channel[i - 1]));
      assert.ok(Math.abs(channel[0] - channel.at(-1)) <= step, `${sound} would click`);
    }
  }
});

test('环境音 follows the story, is quieter under a voice, silent for the microphone and stops at home', async () => {
  const doc = Object.assign(fakeDocument(), { visibilityState: 'visible' });
  const world = { home: false, listening: false, place: { id: 'w/a', name: '沙滩' }, saved: null, rendered: [], contexts: 0, tick: null };
  const voice = { isPlaying: false };
  let gain = null, source = null;
  const ctx = { state: 'suspended', currentTime: 0, destination: {},
    async resume() { this.state = 'running'; }, async suspend() { this.state = 'suspended'; }, async close() { this.state = 'closed'; },
    createBuffer: () => ({ copyToChannel() {} }),
    createBufferSource: () => (source = { stopped: false, connect() {}, start() {}, stop() { this.stopped = true; } }),
    createGain: () => (gain = { connect() {}, gain: { value: 1, cancelScheduledValues() {}, setTargetAtTime(to) { this.value = to; } } }) };
  const ambience = createStageAmbience({
    doc, voice, listening: () => world.listening, atHome: () => world.home, getPlace: () => world.place, getTime: () => 'day',
    createContext: () => { world.contexts += 1; return ctx; },
    storage: { getItem: () => world.saved, setItem: (key, value) => { assert.equal(key, AMBIENCE_STORAGE_KEY); world.saved = value; } },
    every: run => { world.tick = run; return () => { world.tick = null; }; },
    render: async sound => { world.rendered.push(sound); return { rate: 8, channels: [new Float32Array(8), new Float32Array(8)] }; },
  });
  assert.deepEqual([world.tick, world.contexts], [null, 0], 'nothing runs until a sound is chosen');
  const section = createAmbienceSection(doc, ambience);
  const [row, levels] = section.elements;
  section.refresh();
  assert.equal(levels.hidden, true);
  const click = (element, label) => element.querySelectorAll('button').find(node => node.textContent === label).onclick();
  click(row, '跟着场景'); await settled();
  assert.deepEqual([world.rendered, ctx.state, source.loop, gain.gain.value], [['waves'], 'running', true, 0.5]);
  assert.match(row.querySelector('.adv-bg-hint').textContent, /海浪/);
  voice.isPlaying = true; world.tick();
  assert.ok(gain.gain.value < 0.3);
  world.listening = true; world.tick();
  assert.equal(gain.gain.value, 0);
  world.listening = voice.isPlaying = false; click(levels, '响');
  assert.equal(gain.gain.value, 1);

  const waves = source;
  world.place = { id: 'w/b', name: '教室' }; world.tick();
  assert.deepEqual([waves.stopped, source === waves], [true, true], 'an indoor place is quiet');
  world.place = { id: 'w/a', name: '沙滩' }; world.tick();
  assert.deepEqual([world.rendered.length, source === waves], [1, false], 'made only once');
  world.home = true; world.tick();
  assert.equal(ctx.state, 'suspended');
  world.home = false; click(row, '不放');
  assert.deepEqual([source.stopped, world.tick, JSON.parse(world.saved)], [true, null, { sound: '', level: 'high' }]);
  ambience.destroy();
});
