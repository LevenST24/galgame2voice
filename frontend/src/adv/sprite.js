// @ts-check
/**
 * ADV Sprite Renderer
 * Handles A/B buffers, crossfades, framing math, motion, head-anchored fx, and preload caps.
 *
 * Whole-image packs (v1, v2) draw one <img> per buffer. Layered packs (v3) draw
 * a frame set per buffer: a <div> of decoded layer images that holds every face
 * the committed face can show, so blink and lip sync only switch which face
 * group is visible.
 */

import { createListener } from './listening.js';
import { edgeStyle } from './sprite_edges.js';
import { stagingTransform } from './staging.js';
import { createFxElement, FX_TYPES } from './sprite_fx.js';
import { fadeOut } from './transitions.js';
import { createActingGate } from '../sprite_state.js';
import {
  FRAMING, LIP_SYNC, MOTIONS,
  releaseImage,
  loadImage,
  createPreloadQueue, preload,
  planLayers,
  hasMouthFrames,
  computeFraming,
  computeStagingBounds,
  collectUpcomingFaceUrls,
  collectUpcomingLayerUrls,
  collectStatePreloadUrls,
  fillLayerContainer,
  clearLayerContainer,
  createLayerBuffers,
  prepareBackBuffer, showBackBuffer,
  createSpriteRequest,
  createSpriteAnimator,
} from './sprite_layers.js';

export { FRAMING, LIP_SYNC, preload, planLayers };

export function createSpriteView({
  spriteLayer,
  fxLayer,
  faceSlot,
  onStatus,
  now = () => performance.now(),
  raf = (typeof requestAnimationFrame === 'function' ? requestAnimationFrame : (cb) => setTimeout(cb, 16)),
  cancelRaf = (typeof cancelAnimationFrame === 'function' ? cancelAnimationFrame : clearTimeout),
  documentObj = globalThis.document,
  ImageClass = globalThis.Image,
  clock = { setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout: id => clearTimeout(id) },
  random = Math.random,
}) {
  let model = null;
  let modelSupportsLipSync = true;
  let revision = 0;
  let activeSlot = 'A';
  let fxTimeout = null;
  let destroyed = false;
  let pending = null;
  let actingGate = createActingGate();
  const preloads = createPreloadQueue(ImageClass);
  let lastCommitted = null;
  let motionEndHandler = null;
  const chooseListening = createListener();
  // Layered state. `frame` is the frame set of the active slot. Blink and mouth
  // frames are transient: they change which group is visible, never the base.
  let layerBuffers = null;
  const layerImages = new Map();
  let frame = null;
  let reducedMotion = false;
  // What the active slot shows, so a line with the same art keeps it in place,
  // and the slot still opaque under a fade in progress.
  let onStage = null;
  let leaving = null;
  let swapToken = 0;

  const animator = createSpriteAnimator({
    getFrame: () => frame,
    getModelSupportsLipSync: () => modelSupportsLipSync,
    isReducedMotion: () => reducedMotion,
    isPending: () => Boolean(pending),
    isDestroyed: () => destroyed,
    documentObj,
    clock,
    now,
    random,
  });

  // Build stage DOM
  const stagingWrapper = documentObj.createElement('div');
  stagingWrapper.className = 'adv-sprite-staging';
  spriteLayer.appendChild(stagingWrapper);
  const fxStaging = documentObj.createElement('div');
  fxStaging.className = 'adv-sprite-staging';
  fxLayer.appendChild(fxStaging);
  let stagePosition = { x: 0, depth: 1 };
  let stageBounds = {};
  const motionWrapper = documentObj.createElement('div');
  motionWrapper.className = 'adv-sprite-motion';
  stagingWrapper.appendChild(motionWrapper);

  const stageImgA = documentObj.createElement('img');
  stageImgA.className = 'adv-sprite-buffer is-hidden';
  const stageImgB = documentObj.createElement('img');
  stageImgB.className = 'adv-sprite-buffer is-hidden';
  motionWrapper.appendChild(stageImgA);
  motionWrapper.appendChild(stageImgB);

  // Build face slot DOM
  faceSlot.style.overflow = 'hidden';

  const faceImgA = documentObj.createElement('img');
  faceImgA.className = 'adv-face-buffer is-hidden';
  const faceImgB = documentObj.createElement('img');
  faceImgB.className = 'adv-face-buffer is-hidden';
  faceSlot.appendChild(faceImgA);
  faceSlot.appendChild(faceImgB);

  documentObj.addEventListener?.('visibilitychange', animator.refreshAnimation);
  // rAF never runs in a hidden or minimised page; commit at once there.
  const nextFrame = fn => (documentObj.hidden ? (fn(), null) : raf(fn));

  // Layer containers exist only once a layered pack draws, so whole-image packs
  // keep exactly the DOM they had before.
  function ensureLayerBuffers() {
    if (!layerBuffers) layerBuffers = createLayerBuffers(documentObj, motionWrapper, faceSlot);
    return layerBuffers;
  }

  function layerContainers() {
    if (!layerBuffers) return [];
    return [layerBuffers.stage.A, layerBuffers.stage.B, layerBuffers.face.A, layerBuffers.face.B];
  }

  function clearFx() {
    if (fxTimeout !== null) {
      clock.clearTimeout(fxTimeout);
      fxTimeout = null;
    }
    fxStaging.innerHTML = '';
  }

  function clearMotion() {
    if (motionEndHandler) {
      motionWrapper.removeEventListener('animationend', motionEndHandler);
      motionEndHandler = null;
    }
    motionWrapper.className = 'adv-sprite-motion';
  }

  function setReducedMotion(reduced) {
    for (const el of [spriteLayer, fxLayer, faceSlot]) {
      if (!el) continue;
      if (reduced) el.classList.add('adv-reduced-motion');
      else el.classList.remove('adv-reduced-motion');
    }
    if (reducedMotion !== Boolean(reduced)) {
      reducedMotion = Boolean(reduced);
      animator.refreshAnimation();
    }
  }

  function preloadUpcomingFaces(costume, faceId) {
    const urls = collectUpcomingFaceUrls(model, costume, faceId);
    if (urls.length) preloads.add(urls);
  }

  function preloadUpcomingLayers(plan) {
    const urls = collectUpcomingLayerUrls(model, plan);
    if (urls.length) preloads.add(urls);
  }

  function hideAllBuffers() {
    leaving?.fade?.cancel(); leaving = null;
    hideSlot('A');
    hideSlot('B');
  }

  function stageElements(slot) {
    const elements = [slot === 'A' ? stageImgA : stageImgB];
    if (layerBuffers) elements.push(layerBuffers.stage[slot]);
    return elements;
  }
  function faceElements(slot) {
    const elements = [slot === 'A' ? faceImgA : faceImgB];
    if (layerBuffers) elements.push(layerBuffers.face[slot]);
    return elements;
  }

  function hideSlot(slot) {
    for (const element of [...stageElements(slot), ...faceElements(slot)]) {
      element.classList.remove('is-visible', 'is-leaving');
      element.classList.add('is-hidden');
    }
  }

  // Ends a fade: the old slot fades out under the now opaque incoming one.
  // A new line during a fade first shows the incoming slot fully, at once,
  // because its old buffer is about to be reused.
  function settleSwap(interrupted) {
    if (!leaving) return;
    const { slot, fade } = leaving;
    fade?.cancel();
    leaving = null;
    if (interrupted) for (const element of [...stageElements(activeSlot), ...faceElements(activeSlot)]) element.style.transition = 'none';
    hideSlot(slot);
  }

  // Two stacked half-faded copies let the background through, so the
  // outgoing slot stays opaque under the incoming one until its fade has
  // finished. SKIP, reduced motion and a hidden tab swap at once.
  function swapIn(stageBack, faceBack, faceShown, instant) {
    const front = activeSlot;
    showBackBuffer(stageBack, true, instant);
    showBackBuffer(faceBack, faceShown, instant);
    activeSlot = front === 'A' ? 'B' : 'A';
    const shown = [...stageElements(front), ...(faceShown ? faceElements(front) : [])]
      .filter(element => element.classList.contains('is-visible'));
    const fades = instant || !shown.length ? [] : [stageBack, faceBack]
      .flatMap(element => element.getAnimations?.() || [])
      .filter(animation => /** @type {any} */ (animation).transitionProperty === 'opacity');
    if (!fades.length) {
      if (instant) for (const element of [...stageElements(front), ...faceElements(front)]) element.style.transition = 'none';
      hideSlot(front);
      return;
    }
    if (!faceShown) for (const element of faceElements(front)) {
      element.classList.remove('is-visible');
      element.classList.add('is-hidden');
    }
    for (const element of shown) {
      element.classList.remove('is-visible');
      element.classList.add('is-leaving');
    }
    const token = ++swapToken;
    leaving = { slot: front, token, fade: null };
    // A cancelled fade (the face window closing) must not end the stage's fade early.
    Promise.allSettled(fades.map(animation => animation.finished)).then(async () => {
      if (leaving?.token !== token) return;
      await (leaving.fade = fadeOut(shown)).done;
      if (leaving?.token === token) settleSwap(false);
    });
  }

  // The committed art is already on stage: a line with the same face, or the
  // line coming back after LOG, config or the drawer. Swapping in a second
  // copy would fade the body see-through, so only the face window returns.
  function keepStage(state, options, rev) {
    const face = (onStage.layered ? layerBuffers.face : { A: faceImgA, B: faceImgB })[activeSlot];
    if (onStage.faceShown && !face.classList.contains('is-visible')) showBackBuffer(face, true, instantSwap(options));
    lastCommitted = { ...lastCommitted, state, revision: rev };
    if (onStage.layered) {
      showSourceFx(false);
      animator.refreshAnimation();
    }
    startActing(state, options, onStage.anchor, onStage.sourceFx);
    return Promise.resolve({ stale: false, revision: rev });
  }

  function invalidate() {
    animator.cancelBlink();
    revision++;
    if (pending) pending.finish({ stale: true });
    preloads.cancelPending();
  }

  function setModel(newModel, { preserveCurrent = false } = {}) {
    if (destroyed) return;
    if (preserveCurrent && model && newModel) {
      invalidate(); preloads.clear(); clearFx(); clearMotion();
    } else clear();
    model = newModel;
    modelSupportsLipSync = model === null ? true : hasMouthFrames(model);
    actingGate = createActingGate();
    animator.syncSpeech();
  }

  function clearLayers() {
    animator.cancelBlink();
    frame = null;
    for (const container of layerContainers()) {
      container.style.visibility = 'hidden';
      clearLayerContainer(container, layerImages);
    }
  }

  function clear() {
    invalidate();
    preloads.clear();
    clearFx();
    clearMotion();
    hideAllBuffers();
    for (const image of [stageImgA, stageImgB, faceImgA, faceImgB]) {
      image.style.visibility = 'hidden';
      releaseImage(image);
    }
    clearLayers();
    lastCommitted = null;
    onStage = null;
  }

  // Player input retains the stage, but exits the line and hides its crop.
  function suspend() {
    if (destroyed) return;
    invalidate();
    clearFx();
    clearMotion();
    const faces = [faceImgA, faceImgB];
    if (layerBuffers) faces.push(layerBuffers.face.A, layerBuffers.face.B);
    for (const image of faces) {
      image.style.visibility = 'hidden';
      image.classList.remove('is-visible', 'is-leaving');
      image.classList.add('is-hidden');
    }
    showSourceFx(false);
    actingGate.resetLine();
    // The stage keeps its frame, and keeps blinking while the player types.
    animator.refreshAnimation();
  }

  function destroy() {
    if (destroyed) return;
    destroyed = true;
    animator.stopLipSync();
    clear();
    model = null;
    preloads.destroy();
    documentObj.removeEventListener?.('visibilitychange', animator.refreshAnimation);
    stagingWrapper.remove();
    fxStaging.remove();
    faceImgA.remove();
    faceImgB.remove();
    if (layerBuffers) {
      layerBuffers.face.A.remove();
      layerBuffers.face.B.remove();
    }
  }

  function updateStagingBounds(costume, height, anchor, centerX, instant) {
    stageBounds = computeStagingBounds(costume, height, anchor, centerX);
    setStaging(stagePosition, { instant });
  }

  function setStaging(position, { instant = false } = {}) {
    const walk = Math.abs(position.x - stagePosition.x) >= 2 && !instant;
    stagePosition = position;
    const t = stagingTransform(position, stageBounds);
    for (const el of [stagingWrapper, fxStaging]) {
      el.style.transition = instant ? 'none' : '';
      if (walk && !reducedMotion) el.animate?.([{ translate: '0 0' }, { translate: '0 calc(-8 * var(--u))', offset: 0.35 }, { translate: '0 0', offset: 0.7 }, { translate: '0 0' }], { duration: 650, easing: 'ease-in-out' });
      el.style.transform = `translate(calc(${t.x} * var(--u)), calc(${t.y} * var(--u))) scale(${t.scale})`;
    }
  }

  /** How lit the character is: 1, less while someone else speaks, or 0 for not there. @param {number} level */
  function setLight(level) {
    Object.assign(motionWrapper.style, { transition: 'filter 300ms, opacity 300ms', filter: level > 0 && level < 1 ? `brightness(${level})` : '', opacity: level > 0 ? '' : '0' });
  }

  // The home layout uses the character framing centre to position the sprite.
  function setPortraitCenter(centerX) {
    if (!Number.isFinite(centerX)) return;
    for (const el of [spriteLayer, fxLayer]) el?.style?.setProperty?.('--sprite-cx', String(Math.round(centerX)));
  }

  function suppressed(options) {
    return Boolean(options.skipping || options.reducedMotion || options.suppressActing || documentObj.hidden);
  }

  // A swap without the 300 ms fade, docs/design/adv-ui.md §2.3: SKIP shows
  // a line every 80 ms and would keep the body half faded.
  function instantSwap(options) {
    return Boolean(options.skipping || options.reducedMotion || documentObj.hidden);
  }

  function playMotion(motion) {
    // Establish the base even when restarting the same CSS animation.
    void motionWrapper.offsetWidth;
    motionWrapper.classList.add(`adv-motion-${motion}`);
    motionEndHandler = clearMotion;
    motionWrapper.addEventListener('animationend', motionEndHandler);
  }

  // The player just said something: react at once, not counted against the reply's own motions.
  function listen(text, options = {}) {
    if (destroyed || !onStage || suppressed(options)) return;
    clearMotion(); const motion = chooseListening(text);
    if (motion) playMotion(motion);
  }

  // Motion and fx for a committed frame. Source fx layers replace the SVG mark,
  // never both, and need no head anchor.
  function startActing(state, options, anchor, sourceFx) {
    clearMotion();
    clearFx();
    const enabled = !suppressed(options);
    const time = now();
    const motion = MOTIONS.has(options.motion) ? options.motion : null;
    const fx = FX_TYPES.has(state?.fx) ? state.fx : null;
    const layered = fx !== null && sourceFx === fx;
    const startMotion = actingGate.allowMotion(motion, time, enabled);
    const startFx = actingGate.allowFx(fx, time, enabled && (layered || Boolean(anchor)));
    if (startMotion) playMotion(motion);
    if (startFx && layered) {
      showSourceFx(true);
    } else if (startFx) {
      const fxEl = /** @type {HTMLDivElement} */ (createFxElement(fx, documentObj));
      fxEl.style.left = `calc(${anchor.x} * var(--u))`;
      fxEl.style.top = `calc(${anchor.y} * var(--u))`;
      fxStaging.appendChild(fxEl);
      fxTimeout = clock.setTimeout(clearFx, 1200);
    }
  }

  function createRequest(rev) {
    const { request, promise } = createSpriteRequest(cancelRaf, (req) => {
      if (pending === req) pending = null;
    });
    pending = request;
    const current = () => !request.done && !destroyed && model && rev === revision;
    return { request, promise, current };
  }

  function apply(input, options = {}) {
    if (destroyed || !model) return Promise.resolve({ stale: true });
    invalidate();
    clearFx();
    setReducedMotion(Boolean(options.reducedMotion));
    if (suppressed(options)) clearMotion();
    if (input?.isV3) return applyLayers(input, options);
    if (!input?.faceUrl) {
      clear();
      return Promise.resolve({ stale: true });
    }

    const rev = revision;
    const { state, faceUrl, costume } = input;
    const costumeId = typeof costume === 'string' ? costume : (costume?.id || state?.outfit);
    const currentCostume = (typeof costume === 'object' && costume) ||
      model.costumes?.find(c => c.id === costumeId) || model.costumes?.[0] || null;
    if (onStage && !onStage.layered && onStage.faceUrl === faceUrl && onStage.costume === currentCostume) {
      return keepStage(state, options, rev);
    }
    const { request, promise, current } = createRequest(rev);
    try {
      request.loads.push(loadImage(ImageClass, faceUrl));
    } catch (error) {
      request.finish({ stale: false, error });
      onStatus?.({ kind: 'decode-failed', error });
      return promise;
    }
    request.loads[0].promise.then(decoded => {
      if (!current()) return;
      const width = decoded.naturalWidth || decoded.width;
      const height = decoded.naturalHeight || decoded.height;
      const { stageStyle, faceStyle, anchor, centerX } = computeFraming(currentCostume, width, height);
      updateStagingBounds(currentCostume, height, anchor, centerX, Boolean(options.reducedMotion));
      request.frame = nextFrame(() => {
        request.frame = null;
        if (!current()) return;
        const stageBack = activeSlot === 'A' ? stageImgB : stageImgA;
        const faceBack = activeSlot === 'A' ? faceImgB : faceImgA;
        setReducedMotion(Boolean(options.reducedMotion));
        settleSwap(true);
        prepareBackBuffer(stageBack);
        prepareBackBuffer(faceBack);
        stageBack.src = faceUrl;
        faceBack.src = faceUrl;
        Object.assign(stageBack.style, stageStyle, edgeStyle(decoded, faceUrl, documentObj));
        setPortraitCenter(centerX);
        if (faceStyle) Object.assign(faceBack.style, faceStyle);
        faceBack.style.display = faceStyle ? '' : 'none';
        swapIn(stageBack, faceBack, Boolean(faceStyle), instantSwap(options));
        lastCommitted = { state, faceUrl, costume: currentCostume, revision: rev };
        onStage = { layered: false, faceUrl, costume: currentCostume, anchor, faceShown: Boolean(faceStyle), sourceFx: null };
        if (frame) clearLayers();
        startActing(state, options, anchor, null);
        request.finish({ stale: false, revision: rev });
        preloadUpcomingFaces(currentCostume, state?.face);
      });
    }, error => {
      if (!current()) return;
      request.finish({ stale: false, error });
      onStatus?.({ kind: 'decode-failed', error });
    });
    return promise;
  }

  function applyLayers(input, options) {
    const rev = revision;
    const state = input.state || {};
    const plan = planLayers(model, input.lookKey, state);
    if (!plan) {
      clear();
      return Promise.resolve({ stale: true });
    }
    // The old frame stays until the new one is decoded; end its blink now.
    animator.cancelBlink();
    if (onStage?.layered && frame && onStage.look === plan.look && onStage.base === plan.base &&
      onStage.blush === plan.blush && onStage.fxName === plan.fxName) {
      return keepStage(state, options, rev);
    }
    const framing = computeFraming(plan.look, plan.crop.width, plan.crop.height);
    const copies = framing.faceStyle ? 2 : 1;
    const { request, promise, current } = createRequest(rev);
    try {
      // Decode one copy per layer for the stage, plus a second copy for the face window only when shown.
      for (let copy = 0; copy < copies; copy++) {
        for (const item of plan.items) request.loads.push(loadImage(ImageClass, item.file));
      }
    } catch (error) {
      request.finish({ stale: false, error });
      onStatus?.({ kind: 'decode-failed', error });
      animator.refreshAnimation();
      return promise;
    }
    Promise.all(request.loads.map(load => load.promise)).then(images => {
      if (!current()) return;
      updateStagingBounds(plan.look, plan.crop.height, framing.anchor, framing.centerX, Boolean(options.reducedMotion));
      request.frame = nextFrame(() => {
        request.frame = null;
        if (!current()) return;
        // The decoded images become the layer elements, so finishing the
        // request must not cancel and release them.
        request.loads = [];
        commitLayers(plan, images, framing, state, options, rev);
        request.finish({ stale: false, revision: rev });
        preloadUpcomingLayers(plan);
      });
    }, error => {
      if (!current()) return;
      request.finish({ stale: false, error });
      onStatus?.({ kind: 'decode-failed', error });
      // A failed load keeps the previous complete frame, which may blink again.
      animator.refreshAnimation();
    });
    return promise;
  }

  function commitLayers(plan, images, { stageStyle, faceStyle, anchor, centerX }, state, options, rev) {
    animator.cancelBlink();
    const buffers = ensureLayerBuffers();
    const back = activeSlot === 'A' ? 'B' : 'A';
    const stageBack = buffers.stage[back];
    const faceBack = buffers.face[back];
    setReducedMotion(Boolean(options.reducedMotion));
    settleSwap(true);
    prepareBackBuffer(stageBack);
    prepareBackBuffer(faceBack);
    const count = plan.items.length;
    const stage = fillLayerContainer(stageBack, plan, images.slice(0, count), layerImages);
    const face = faceStyle
      ? fillLayerContainer(faceBack, plan, images.slice(count), layerImages)
      : clearLayerContainer(faceBack, layerImages);
    Object.assign(stageBack.style, stageStyle);
    setPortraitCenter(centerX);
    if (faceStyle) Object.assign(faceBack.style, faceStyle);
    faceBack.style.display = faceStyle ? '' : 'none';
    swapIn(stageBack, faceBack, Boolean(faceStyle), instantSwap(options));
    frame = { plan, stage, face, shown: plan.base };
    lastCommitted = { state, lookKey: plan.lookKey, costume: plan.look, revision: rev };
    onStage = {
      layered: true, look: plan.look, base: plan.base, blush: plan.blush, fxName: plan.fxName,
      anchor, faceShown: Boolean(faceStyle), sourceFx: plan.fxName,
    };
    pending = null;
    // Show the current mouth level on the new face and schedule its blink.
    animator.refreshAnimation();
    startActing(state, options, anchor, plan.fxName);
  }

  function showSourceFx(visible) {
    if (!frame) return;
    for (const image of [...frame.stage.fx, ...frame.face.fx]) image.style.visibility = visible ? '' : 'hidden';
  }

  /** @param {{ advBlink?: boolean, advLipSync?: boolean, reducedMotion?: boolean }} [options] */
  function setAnimationOptions({ advBlink, advLipSync, reducedMotion: reduced } = {}) {
    if (destroyed) return;
    animator.setEnabled({ advBlink, advLipSync });
    if (typeof reduced === 'boolean') setReducedMotion(reduced);
    animator.refreshAnimation();
  }

  /** What of the character is at this point of the window. */
  function hit(clientX, clientY) {
    const shown = onStage && [...motionWrapper.children].find(el => el.classList.contains('is-visible'));
    const units = Number(/^calc\((-?[\d.]+)/.exec(shown?.style.width || '')?.[1]);
    if (!units) return null;
    const origin = stagingWrapper.getBoundingClientRect();
    const unit = shown.getBoundingClientRect().width / units;
    const x = Math.abs((clientX - origin.left) / unit - stageBounds.centerX);
    const y = (clientY - origin.top) / unit;
    if (y >= stageBounds.headY && y <= stageBounds.faceBottom) return x <= 190 ? 'face' : null;
    return y > stageBounds.faceBottom && x <= 230 ? 'body' : null;
  }

  return {
    hit, setModel, apply, listen, clear, suspend, destroy, setStaging, setLight,
    startLipSync: animator.startLipSync,
    stopLipSync: animator.stopLipSync,
    setAnimationOptions,
    preload: urls => preloads.add(urls),
    preloadState(input) {
      if (!input || !model) return;
      if (!input.isV3) return preloads.add(input.faceUrl ? [input.faceUrl] : []);
      const plan = planLayers(model, input.lookKey, input.state);
      if (!plan) return;
      return preloads.add(collectStatePreloadUrls(plan));
    },
    getModel: () => model,
    getRevision: () => revision,
    getActiveSlot: () => activeSlot,
    getLastCommitted: () => lastCommitted,
    getVisibleFace: () => frame?.shown ?? null,
  };
}
