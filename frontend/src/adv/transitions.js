// @ts-check
/**
 * Web Animations keep transitions disposable and leave the settled layout alone.
 * @param {HTMLElement} layer
 * @param {{ reducedMotion?: () => boolean }} [options]
 */
export function createSpriteTransition(layer, { reducedMotion = () => false } = {}) {
  let revision = 0, animation = null, destroyed = false;
  const cancel = () => { animation?.cancel(); animation = null; };
  async function change(swap) {
    const token = ++revision;
    cancel();
    if (destroyed) return;
    const animated = !reducedMotion() && typeof layer.animate === 'function';
    if (animated) {
      animation = layer.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 125, fill: 'forwards' });
      try { await animation.finished; } catch { /* preference change or newer swap */ }
    }
    if (destroyed || token !== revision) return;
    try { await swap(); } finally {
      if (!destroyed && token === revision) {
        cancel();
        if (animated && !reducedMotion()) {
          animation = layer.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 125 });
          const incoming = animation;
          try { await incoming.finished; } catch { /* disposed */ }
          if (animation === incoming) cancel();
        }
      }
    }
  }
  const abort = () => { ++revision; cancel(); };
  return { change, cancel, abort, destroy() { destroyed = true; abort(); } };
}

/**
 * Fades out what a crossfade leaves behind. A new pose has another outline, so the parts of the
 * old one it does not cover would otherwise vanish at once.
 * @param {any[]} elements
 */
export function fadeOut(elements, duration = 200) {
  const animations = elements.map(element => element.animate?.([{ opacity: 1 }, { opacity: 0 }], { duration, fill: 'forwards' }))
    .filter(Boolean);
  return {
    done: Promise.allSettled(animations.map(animation => animation.finished)),
    cancel() { for (const animation of animations) animation.cancel(); },
  };
}

/**
 * Darkens the scenery and the character, swaps the place behind the dark, and lifts it again.
 * The text box stays readable above it.
 * @param {any} stage
 * @param {Document | any} doc
 */
export function createTravelCurtain(stage, doc) {
  const curtain = doc.createElement('div');
  curtain.className = 'adv-travel-curtain';
  curtain.setAttribute('aria-hidden', 'true');
  // Above the sprite and its marks (20, 30), below the text box (40).
  Object.assign(curtain.style, { position: 'absolute', inset: '0', zIndex: '35', background: '#050d1a', opacity: '0', pointerEvents: 'none',
    display: 'grid', placeItems: 'center', padding: '0 12% 18%', textAlign: 'center', boxSizing: 'border-box', color: '#fff', font: '500 max(20px, calc(40*var(--u))) var(--night-serif)', letterSpacing: '.2em' });
  stage?.appendChild(curtain);
  let revision = 0;
  /** @type {any} */
  let animation = null;
  const run = async (from, to, duration) => {
    const previous = animation;
    animation = curtain.animate([{ opacity: from }, { opacity: to }], { duration, easing: 'ease-in-out', fill: 'forwards' });
    previous?.cancel();
    try { await animation.finished; } catch { /* cancelled by a newer trip */ }
  };
  return {
    get usable() { return Boolean(stage) && typeof curtain.animate === 'function' && !doc.hidden; },
    /** @param {() => void} swap @param {string} [caption] held in the dark for a moment, such as 「第二天早上」 */
    async travel(swap, caption = '') {
      const token = ++revision;
      curtain.textContent = caption;
      await run(0, 1, 350);
      if (token !== revision) return;
      swap();
      if (caption) await run(1, 1, 1100);
      if (token !== revision) return;
      await run(1, 0, 500);
      if (token === revision) { animation?.cancel(); animation = null; }
    },
    destroy() { ++revision; animation?.cancel(); animation = null; curtain.remove?.(); },
  };
}
