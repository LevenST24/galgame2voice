// @ts-check
/**
 * stage_ambience.js - 「环境音」: rain, waves, wind, insects or a fire under the chat, made here from noise.
 *
 * Each sound is computed once as a piece that loops without a seam. Like the music it gets quieter
 * while a voice plays and is silent while the microphone listens, on the home page and in a tab nobody looks at.
 */
import streamAudioController from '../audio_player.js';
import { isListening } from '../voice.js';
import { createPanelRows } from './stage_music.js';

export const AMBIENCE_STORAGE_KEY = 'g2v.ambience.v1';
/** The sound that fits where the story is. */
export const FOLLOW = 'auto';
export const SOUNDS = /** @type {const} */ ([
  ['rain', '雨声'], ['waves', '海浪'], ['wind', '风声'], ['insects', '虫鸣'], ['fire', '炉火'],
]);
export const LEVELS = /** @type {const} */ ([['low', '轻', 0.25], ['mid', '中', 0.5], ['high', '响', 1]]);
const UNDER_VOICE = 0.45;
const RATE = 24000;
const LOOP_S = 16;
const SEAM_S = 1.5;
const FADE_S = 0.8;

/** Words in a place's name or id, the most telling first. `night`: only in the dark. */
const PLACES = /** @type {const} */ ([
  ['rain', /雨|rain|storm/i],
  ['waves', /海|沙滩|码头|港|岛|灯塔|sea|beach|ocean|harbou?r|pier/i],
  ['fire', /壁炉|篝火|炉火|营地|fireplace|campfire/i],
  ['insects', /公园|庭院|院子|森林|树林|河|湖|田|乡|神社|草|花园|park|garden|forest|river|lake|shrine|field/i, 'night'],
  ['wind', /天台|屋顶|山|高原|草原|雪|悬崖|rooftop|mountain|cliff|snow|hill/i],
]);

/**
 * @param {{ id: string, name: string } | null} place
 * @param {string} time day, evening or night
 * @returns {string} a sound, or '' for a place without one
 */
export function soundOf(place, time) {
  const words = place ? `${place.name} ${place.id.split('/').at(-1)}` : '';
  return PLACES.find(([, pattern, when]) => pattern.test(words) && (!when || when === time))?.[0] || '';
}

/** @returns {() => number} the same noise every time */
function noiseSource(/** @type {number} */ seed) {
  let state = seed;
  return () => {
    state = (Math.imul(state, 1664525) + 1013904223) | 0;
    return state / 2147483648;
  };
}

/** A filter with a low, a band and a high output, whose frequency may move. */
function filter(/** @type {number} */ damping) {
  let low = 0, band = 0;
  return (/** @type {number} */ input, /** @type {number} */ hz) => {
    const f = 2 * Math.sin(Math.PI * Math.min(hz, RATE / 7) / RATE);
    low += f * band;
    const high = input - low - damping * band;
    band += f * high;
    return { low, band, high };
  };
}

const TAU = Math.PI * 2;
/** Slow movement between 0 and 1 that never quite repeats within a piece. */
const sway = (/** @type {number} */ t, /** @type {number} */ period, phase = 0) => 0.5 + 0.5 * Math.sin(TAU * t / period + phase);

/** Short sounds at random moments: `make` gives the value of one at `t` seconds after it began. */
function drops(/** @type {() => number} */ random, /** @type {number} */ perSecond, /** @type {number} */ lasts, /** @type {(t: number, pitch: number, loud: number) => number} */ make) {
  /** @type {{ at: number, pitch: number, loud: number }[]} */
  let live = [];
  return (/** @type {number} */ t) => {
    if (Math.abs(random()) < perSecond / RATE) live.push({ at: t, pitch: Math.abs(random()), loud: Math.abs(random()) });
    if (live.length && t - live[0].at > lasts) live = live.filter(drop => t - drop.at <= lasts);
    let sum = 0;
    for (const drop of live) sum += make(t - drop.at, drop.pitch, drop.loud);
    return sum;
  };
}

/** @type {Record<string, (random: () => number, side: number) => (t: number) => number>} */
const MAKERS = {
  rain(random) {
    const body = filter(1.2), soft = filter(1);
    const patter = drops(random, 90, 0.03, (t, pitch, loud) => Math.sin(TAU * (900 + 2600 * pitch) * t) * Math.exp(-t * 190) * loud ** 3);
    return t => {
      const noise = random();
      return body(noise, 2300).band * 0.32 + soft(noise, 420).low * 0.5 + patter(t) * 0.55 * (0.8 + 0.2 * sway(t, 7));
    };
  },
  waves(random, side) {
    const deep = filter(1.1), foam = filter(1.3);
    return t => {
      const noise = random();
      // It rises quickly, breaks and runs out slowly; a second, smaller one comes in between.
      const wave = (/** @type {number} */ period, /** @type {number} */ late) => {
        const at = ((t - late + period) % period) / period;
        return at < 0.3 ? (at / 0.3) ** 2 : Math.exp(-(at - 0.3) * 4.2);
      };
      const swell = wave(8, side * 0.25) + 0.45 * wave(5.3, 2 + side * 0.4);
      return deep(noise, 260 + 380 * swell).low * (0.35 + 0.9 * swell) + foam(noise, 1500 + 1500 * swell).band * 0.4 * swell ** 1.5;
    };
  },
  wind(random, side) {
    const gust = filter(0.42), low = filter(1.1);
    return t => {
      const noise = random();
      const force = 0.35 + 0.65 * sway(t, 9.1, side * 0.5) * sway(t, 5.3, 1 + side * 0.3);
      return gust(noise, 230 + 480 * force).band * 0.34 * force + low(noise, 190).low * 0.7;
    };
  },
  insects(random, side) {
    const air = filter(1.2);
    /** Pulses in groups, with a pause after each group. */
    const chirp = (/** @type {number} */ t, /** @type {number} */ hz, /** @type {number} */ every, /** @type {number} */ late, /** @type {number} */ pulses, /** @type {number} */ pulse) => {
      const at = (t + late) % every;
      const inPulse = (at % pulse) / pulse;
      return at < pulses * pulse && inPulse < 0.6 ? Math.sin(TAU * hz * t) * Math.sin(Math.PI * inPulse / 0.6) ** 2 : 0;
    };
    return t => chirp(t, 4150, 1.37, 0, 5, 0.052) * (side ? 0.05 : 0.13)
      + chirp(t, 4630, 1.93, 0.6, 8, 0.041) * (side ? 0.1 : 0.035)
      + Math.sin(TAU * 3380 * t) * (0.55 + 0.45 * Math.sin(TAU * 31 * t)) * 0.018 * sway(t, 6.1, side * 2)
      + air(random(), 380).low * 0.2;
  },
  fire(random) {
    const roar = filter(1.2), hiss = filter(1);
    const cracks = drops(random, 7, 0.05, (t, pitch, loud) => random() * Math.exp(-t * (130 + 260 * pitch)) * loud ** 4);
    const pops = drops(random, 1.3, 0.12, (t, pitch, loud) => Math.sin(TAU * (210 + 420 * pitch) * t) * Math.exp(-t * 60) * loud ** 2);
    return t => {
      const noise = random();
      return roar(noise, 170).low * (0.75 + 0.35 * sway(t, 3.7) * sway(t, 2.3, 2)) + hiss(noise, 3000).band * 0.02 + cracks(t) * 0.9 + pops(t) * 0.3;
    };
  },
};

/** How strong each is so that all sound about equally loud: low tones need more. @type {Record<string, number>} */
const LOUDNESS = { rain: 0.07, waves: 0.07, wind: 0.09, insects: 0.07, fire: 0.09 };

/**
 * One piece of a sound for the left and the right ear; its end runs over into its beginning.
 * @param {string} sound
 * @param {number} [seconds]
 * @returns {Promise<{ rate: number, channels: Float32Array[] }>}
 */
export async function renderSound(sound, seconds = LOOP_S) {
  const length = Math.round(seconds * RATE), seam = Math.round(Math.min(SEAM_S, seconds / 4) * RATE);
  const channels = [];
  for (const side of [0, 1]) {
    const sample = MAKERS[sound](noiseSource(side ? 90210 : 1234), side);
    const all = new Float32Array(length + seam);
    let rumble = 0;
    for (let i = 0; i < all.length; i += 1) {
      const value = sample(i / RATE);
      // Small speakers only rattle below about 80 Hz.
      rumble += (value - rumble) * 0.02;
      all[i] = value - rumble;
      // A phone takes most of a second for a piece: the page moves on in between.
      if (i % RATE === RATE - 1) await new Promise(resolve => { setTimeout(resolve, 0); });
    }
    // Noise adds up by power, so the two ends keep their loudness where they overlap.
    for (let i = 0; i < seam; i += 1) {
      const part = i / seam * Math.PI / 2;
      all[i] = all[i] * Math.sin(part) + all[length + i] * Math.cos(part);
    }
    channels.push(all.subarray(0, length));
  }
  // Every sound is about equally loud, and none can crackle.
  let power = 0, peak = 0;
  for (const channel of channels) for (const value of channel) { power += value * value; peak = Math.max(peak, Math.abs(value)); }
  const scale = Math.min(LOUDNESS[sound] / Math.sqrt(power / length / 2), 0.95 / peak);
  for (const channel of channels) for (let i = 0; i < length; i += 1) channel[i] *= scale;
  return { rate: RATE, channels };
}

/** @returns {Storage | null} */
function browserStorage() {
  try { return globalThis.localStorage || null; } catch { return null; }
}

/**
 * @param {{
 *   doc?: any,
 *   voice?: { isPlaying: boolean },
 *   listening?: () => boolean,
 *   atHome?: () => boolean,
 *   getPlace?: () => { id: string, name: string } | null,
 *   getTime?: () => string,
 *   getWeather?: () => string,
 *   createContext?: () => any,
 *   storage?: Pick<Storage, 'getItem' | 'setItem'> | null,
 *   every?: (run: () => void, ms: number) => () => void,
 *   render?: typeof renderSound,
 * }} [options]
 */
export function createStageAmbience({
  doc = globalThis.document,
  voice = streamAudioController,
  listening = isListening,
  atHome = () => false,
  getPlace = () => null,
  getTime = () => 'day',
  getWeather = () => 'none',
  createContext = () => new AudioContext(),
  storage = browserStorage(),
  every = (run, ms) => { const timer = setInterval(run, ms); return () => clearInterval(timer); },
  render = renderSound,
} = {}) {
  let choice = '', level = 'mid';
  /** @type {any} */
  let ctx = null;
  /** What was made before; `null` while it is being made. @type {Map<string, any>} */
  const buffers = new Map();
  /** What plays now. @type {{ sound: string, source: any, gain: any } | null} */
  let playing = null;
  let loudness = -1;
  /** @type {(() => void) | null} */
  let stopTicking = null;

  try {
    const saved = JSON.parse(storage?.getItem(AMBIENCE_STORAGE_KEY) || '{}');
    if (saved?.sound === FOLLOW || SOUNDS.some(([id]) => id === saved?.sound)) choice = saved.sound;
    if (LEVELS.some(([id]) => id === saved?.level)) level = saved.level;
  } catch { /* starts silent */ }

  const wanted = () => (choice === FOLLOW ? getWeather() === 'rain' ? 'rain' : soundOf(getPlace(), getTime()) : choice);

  function fade(/** @type {any} */ gain, /** @type {number} */ to) {
    gain.gain.cancelScheduledValues(ctx.currentTime);
    gain.gain.setTargetAtTime(to, ctx.currentTime, FADE_S / 3);
  }

  async function make(/** @type {string} */ sound) {
    buffers.set(sound, null);
    const { rate, channels } = await render(sound);
    const buffer = ctx.createBuffer(channels.length, channels[0].length, rate);
    channels.forEach((channel, at) => buffer.copyToChannel(channel, at));
    buffers.set(sound, buffer);
    if (stopTicking) tick();
  }

  function put(/** @type {string} */ sound) {
    if (playing) {
      fade(playing.gain, 0);
      playing.source.stop(ctx.currentTime + FADE_S * 2);
      playing = null;
    }
    loudness = -1;
    if (!sound) return;
    const source = ctx.createBufferSource(), gain = ctx.createGain();
    source.buffer = buffers.get(sound);
    source.loop = true;
    gain.gain.value = 0;
    source.connect(gain);
    gain.connect(ctx.destination);
    source.start();
    playing = { sound, source, gain };
  }

  function tick() {
    const away = atHome() || doc?.visibilityState === 'hidden';
    const sound = wanted();
    if (!ctx) {
      if (away || !sound) return;
      ctx = createContext();
    }
    if (away) {
      if (ctx.state === 'running') ctx.suspend()?.catch?.(() => {});
      return;
    }
    // Refused until the first click or key press, and taken away for a while by a phone call.
    if (ctx.state !== 'running') ctx.resume()?.catch?.(() => {});
    if (sound && !buffers.has(sound)) make(sound);
    if ((playing?.sound || '') !== sound) put(buffers.get(sound) ? sound : '');
    const full = LEVELS.find(([id]) => id === level)?.[2] ?? 0.5;
    const next = listening() ? 0 : full * (voice.isPlaying ? UNDER_VOICE : 1);
    if (playing && next !== loudness) { loudness = next; fade(playing.gain, next); }
  }

  function sync() {
    if (choice) stopTicking ||= every(tick, 250);
    else { stopTicking?.(); stopTicking = null; }
    if (choice || ctx) tick();
  }

  const unblock = () => { if (choice) tick(); };
  for (const type of ['pointerup', 'keydown']) doc?.addEventListener?.(type, unblock, true);
  sync();

  function save() {
    try { storage?.setItem(AMBIENCE_STORAGE_KEY, JSON.stringify({ sound: choice, level })); } catch { /* until the page closes */ }
  }

  return {
    get choice() { return choice; },
    get level() { return level; },
    /** The sound that plays, or would without the pause for the home page. */
    get sound() { return wanted(); },
    /** @param {string} sound one of SOUNDS, FOLLOW, or '' for silence */
    choose(sound) { choice = sound; save(); sync(); },
    /** @param {string} value */
    setLevel(value) { level = value; save(); sync(); },
    destroy() {
      stopTicking?.();
      for (const type of ['pointerup', 'keydown']) doc?.removeEventListener?.(type, unblock, true);
      ctx?.close?.()?.catch?.(() => {});
    },
  };
}

/**
 * The 「环境音」 part of the 「背景」 panel.
 * @param {any} doc
 * @param {ReturnType<typeof createStageAmbience>} ambience
 */
export function createAmbienceSection(doc, ambience) {
  const { section, button, fill } = createPanelRows(doc);
  const { element, row } = section('环境音');
  const { element: volume, row: levels } = section('环境音音量');
  const note = doc.createElement('p');
  note.className = 'adv-bg-hint';
  note.setAttribute('role', 'status');

  function refresh() {
    const { choice, level, sound } = ambience;
    fill(row, [
      .../** @type {[string, string][]} */ ([['', '不放'], [FOLLOW, '跟着场景'], ...SOUNDS]).map(([id, label]) => (
        button(label, () => { ambience.choose(id); refresh(); }, choice === id))),
      note,
    ]);
    const now = SOUNDS.find(([id]) => id === sound)?.[1];
    note.textContent = now ? `这里是${now}，换了地方会跟着换。` : '这里没有合适的环境音，换到海边、下雨或夜里的公园这类地方会自动响起。';
    note.hidden = choice !== FOLLOW;
    fill(levels, LEVELS.map(([id, label]) => button(label, () => { ambience.setLevel(id); refresh(); }, level === id)));
    volume.hidden = !choice;
  }

  return { elements: [element, volume], refresh };
}
