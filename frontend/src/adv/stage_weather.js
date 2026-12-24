// @ts-check
/**
 * stage_weather.js - 「天气」: rain, snow, cherry petals or fireflies in front of the character.
 *
 * It belongs to the chat, and the character is told about it (weather.py). In a place with a roof it is
 * outside: nothing falls on the stage. Drawn on one canvas, only while the stage is looked at.
 */
import { createPanelRows } from './stage_music.js';

export const WEATHERS = /** @type {const} */ ([
  ['none', '无'], ['rain', '下雨'], ['snow', '下雪'], ['petals', '樱花'], ['fireflies', '萤火虫'],
]);
const FRAME_MS = 1000 / 30;
/** The stage is drawn as if it were this high; everything below is in these units. */
const HEIGHT = 720;
const INDOORS = /教室|室内|房间|卧室|客厅|厨房|浴室|走廊|图书|办公|店|餐厅|食堂|车厢|电影院|医院|保健室|社团|活动室|体育馆|酒吧|classroom|room|indoor|library|cafe|café|shop|office|corridor|hallway|kitchen|restaurant|hospital/i;

/** @param {{ id: string, name: string } | null} place */
export const isIndoors = place => Boolean(place && INDOORS.test(`${place.name} ${place.id.split('/').at(-1)}`));

/** @typedef {{ x: number, y: number, near: number, turn: number, pace: number }} Flake `near`: 0 far away, 1 close */

/** How many there are on a 16:9 stage, how the light changes (`veil`), how far one moves in a second, and what it looks like. */
const KINDS = {
  rain: {
    count: 260,
    veil: 'rgba(30, 42, 66, 0.4)',
    move: (/** @type {Flake} */ f) => [-90 - 70 * f.near, 900 + 700 * f.near],
    draw(/** @type {any} */ ctx, /** @type {Flake} */ f) {
      const length = 18 + 34 * f.near;
      ctx.strokeStyle = `rgba(205, 222, 245, ${0.2 + 0.32 * f.near})`;
      ctx.lineWidth = 1 + 1.2 * f.near;
      ctx.beginPath(); ctx.moveTo(f.x, f.y); ctx.lineTo(f.x + length * 0.1, f.y - length); ctx.stroke();
    },
  },
  snow: {
    count: 150,
    veil: 'rgba(70, 88, 120, 0.22)',
    move: (/** @type {Flake} */ f, /** @type {number} */ t) => [22 * Math.sin(t * f.pace + f.turn) - 10, 34 + 62 * f.near],
    draw(/** @type {any} */ ctx, /** @type {Flake} */ f) {
      ctx.fillStyle = `rgba(255, 255, 255, ${0.35 + 0.5 * f.near})`;
      ctx.beginPath(); ctx.arc(f.x, f.y, 1.6 + 3.6 * f.near, 0, Math.PI * 2); ctx.fill();
    },
  },
  petals: {
    count: 40,
    veil: '',
    move: (/** @type {Flake} */ f, /** @type {number} */ t) => [-46 - 40 * f.near + 30 * Math.sin(t * f.pace + f.turn), 44 + 46 * f.near],
    draw(/** @type {any} */ ctx, /** @type {Flake} */ f, /** @type {number} */ t) {
      const size = 6 + 9 * f.near;
      ctx.save();
      ctx.translate(f.x, f.y);
      ctx.rotate(f.turn + t * f.pace * 0.7);
      // Turning over in the air makes a petal look narrow for a moment.
      ctx.scale(1, 0.35 + 0.65 * Math.abs(Math.cos(t * f.pace + f.turn)));
      ctx.fillStyle = `rgba(255, ${198 + Math.round(24 * f.near)}, 214, ${0.55 + 0.35 * f.near})`;
      ctx.beginPath();
      ctx.moveTo(size, 0);
      ctx.quadraticCurveTo(size * 0.2, -size * 0.9, -size, -size * 0.18);
      ctx.lineTo(-size * 0.72, 0);
      ctx.lineTo(-size, size * 0.18);
      ctx.quadraticCurveTo(size * 0.2, size * 0.9, size, 0);
      ctx.fill();
      ctx.restore();
    },
  },
  fireflies: {
    count: 30,
    veil: 'rgba(12, 18, 40, 0.3)',
    move: (/** @type {Flake} */ f, /** @type {number} */ t) => [26 * Math.sin(t * 0.5 * f.pace + f.turn), 18 * Math.cos(t * 0.37 * f.pace + f.turn * 2)],
    draw(/** @type {any} */ ctx, /** @type {Flake} */ f, /** @type {number} */ t) {
      const glow = Math.max(0, Math.sin(t * f.pace + f.turn * 3)) ** 1.5, size = 9 + 12 * f.near;
      if (glow < 0.02) return;
      const light = ctx.createRadialGradient(f.x, f.y, 0, f.x, f.y, size);
      light.addColorStop(0, `rgba(250, 255, 190, ${0.95 * glow})`);
      light.addColorStop(0.25, `rgba(214, 246, 110, ${0.55 * glow})`);
      light.addColorStop(1, 'rgba(180, 230, 80, 0)');
      ctx.fillStyle = light;
      ctx.fillRect(f.x - size, f.y - size, size * 2, size * 2);
    },
  },
};

/**
 * @param {{
 *   stage: any,
 *   doc?: any,
 *   getWeather: () => string,
 *   getPlace?: () => { id: string, name: string } | null,
 *   atHome?: () => boolean,
 *   matchMedia?: (query: string) => any,
 *   frame?: (run: (now: number) => void) => any,
 *   cancel?: (id: any) => void,
 *   random?: () => number,
 * }} options
 */
export function createStageWeather({
  stage, doc = globalThis.document, getWeather, getPlace = () => null, atHome = () => false, matchMedia,
  frame = run => globalThis.requestAnimationFrame?.(run), cancel = id => globalThis.cancelAnimationFrame?.(id), random = Math.random,
}) {
  /** @type {any} */
  let canvas = null;
  /** @type {any} */
  let ctx = null;
  /** @type {Flake[]} */
  let flakes = [];
  let shown = '', width = 0, scale = 1, last = 0;
  /** @type {any} */
  let request = null;
  const still = () => Boolean(matchMedia?.('(prefers-reduced-motion: reduce)')?.matches);

  /** What falls on the stage now. */
  function wanted() {
    const weather = getWeather();
    return Object.hasOwn(KINDS, weather) && !isIndoors(getPlace()) ? weather : '';
  }

  /** The canvas has as many pixels as the stage on screen, so that thin lines stay thin. */
  function fit() {
    const w = Math.round(canvas.clientWidth), h = Math.round(canvas.clientHeight);
    if (!w || !h) return false;
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w; canvas.height = h;
      const before = width;
      scale = h / HEIGHT; width = w / scale;
      const kind = /** @type {keyof typeof KINDS} */ (shown);
      const count = Math.round(KINDS[kind].count * Math.min(1.4, Math.max(0.45, width / 1280)));
      while (flakes.length < count) flakes.push({ x: random() * width, y: random() * HEIGHT, near: random() ** 1.3, turn: random() * 6.28, pace: 0.7 + random() });
      flakes.length = count;
      if (before) for (const flake of flakes) flake.x *= width / before;
    }
    return true;
  }

  function draw(/** @type {number} */ now) {
    request = null;
    if (!shown) return;
    const home = atHome();
    canvas.style.visibility = home ? 'hidden' : '';
    if (home || doc.visibilityState === 'hidden') { last = 0; schedule(); return; }
    if (now - last < FRAME_MS - 2) { schedule(); return; }
    const passed = last ? Math.min(0.1, (now - last) / 1000) : 0, t = now / 1000;
    last = now;
    if (fit()) {
      const kind = KINDS[/** @type {keyof typeof KINDS} */ (shown)];
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.setTransform(scale, 0, 0, scale, 0, 0);
      if (kind.veil) { ctx.fillStyle = kind.veil; ctx.fillRect(0, 0, width, HEIGHT); }
      for (const flake of flakes) {
        const [dx, dy] = kind.move(flake, t);
        flake.x += dx * passed; flake.y += dy * passed;
        // What leaves at one side comes back at the other, a little outside of what can be seen.
        const edge = 40;
        if (flake.y > HEIGHT + edge) { flake.y = -edge; flake.x = random() * (width + edge); }
        if (flake.y < -edge) flake.y = HEIGHT + edge;
        if (flake.x < -edge) flake.x = width + edge; else if (flake.x > width + edge) flake.x = -edge;
        kind.draw(ctx, flake, t);
      }
      if (still()) return; // One picture of it, for those who want nothing to move.
    }
    schedule();
  }

  function schedule() { request ??= frame(draw) ?? null; }

  /** Follows the chat's weather and the place on stage. */
  function sync() {
    const next = wanted();
    if (next === shown) return;
    shown = next;
    flakes = []; width = last = 0;
    if (request !== null) { cancel(request); request = null; }
    if (!shown) { canvas?.remove(); canvas = null; return; }
    if (!canvas) {
      canvas = doc.createElement('canvas');
      canvas.className = 'adv-layer adv-weather';
      Object.assign(canvas.style, { zIndex: '30', pointerEvents: 'none' }); // like the effects on the character
      canvas.setAttribute('aria-hidden', 'true');
      ctx = canvas.getContext?.('2d');
      stage.appendChild(canvas);
    }
    canvas.width = canvas.height = 0;
    if (ctx) schedule();
  }

  return {
    sync,
    get shown() { return shown; },
    destroy() { shown = ''; if (request !== null) cancel(request); request = null; canvas?.remove(); canvas = null; },
  };
}

/**
 * The 「天气」 part of the 「背景」 panel.
 * @param {any} doc
 * @param {{ get: () => string, set: (weather: string) => void, getPlace: () => { id: string, name: string } | null }} weather
 */
export function createWeatherSection(doc, weather) {
  const { section, button, fill } = createPanelRows(doc);
  const { element, row } = section('天气');
  const note = doc.createElement('p');
  note.className = 'adv-bg-hint';
  note.setAttribute('role', 'status');
  function refresh() {
    const chosen = weather.get(), inside = isIndoors(weather.getPlace());
    fill(row, [...WEATHERS.map(([id, label]) => button(label, () => { weather.set(id); refresh(); }, chosen === id)), note]);
    note.textContent = inside ? '现在在室内，到了外面才看得到。角色知道外面的天气。' : '角色也知道现在的天气。';
    note.hidden = chosen === 'none';
  }
  return { elements: [element], refresh };
}
