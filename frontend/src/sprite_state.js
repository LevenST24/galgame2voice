// @ts-check
/**
 * Pure sprite state selection and acting gates.
 * No DOM, no timers.
 */

function isFiniteNumber(val) {
  return typeof val === 'number' && Number.isFinite(val);
}

function normalizeRect(rect) {
  if (!rect || typeof rect !== 'object') return null;
  const x = rect.x;
  const y = rect.y;
  const width = rect.width;
  const height = rect.height;
  if (isFiniteNumber(x) && isFiniteNumber(y) && isFiniteNumber(width) && isFiniteNumber(height) && width > 0 && height > 0) {
    return { x, y, width, height };
  }
  return null;
}

function normalizeAnchor(anchor) {
  if (!anchor || typeof anchor !== 'object') return null;
  const x = anchor.x;
  const y = anchor.y;
  if (isFiniteNumber(x) && isFiniteNumber(y)) {
    return { x, y };
  }
  return null;
}

function normalizeCrop(crop) {
  if (!crop || typeof crop !== 'object') return null;
  const left = crop.left !== undefined ? crop.left : (crop.x !== undefined ? crop.x : null);
  const top = crop.top !== undefined ? crop.top : (crop.y !== undefined ? crop.y : null);
  const width = crop.width;
  const height = crop.height;
  if (left !== null && top !== null && isFiniteNumber(left) && isFiniteNumber(top) &&
      isFiniteNumber(width) && isFiniteNumber(height) && width > 0 && height > 0) {
    return { left, top, width, height };
  }
  return null;
}

function normalizeStage(stage) {
  if (!stage || typeof stage !== 'object') return null;
  const scale = stage.scale;
  const offset = stage.offset;
  if (!isFiniteNumber(scale) || scale <= 0 || !offset || typeof offset !== 'object') return null;
  const ox = offset.x;
  const oy = offset.y;
  if (!isFiniteNumber(ox) || !isFiniteNumber(oy)) return null;
  return { scale, offset: { x: ox, y: oy } };
}

/**
 * Turns the /api/characters/{id}/portrait payload into a model,
 * or returns null when it is missing or disabled.
 */
export function normalizePortrait(payload) {
  if (!payload || !payload.enabled) return null;

  let rawCostumes = payload.costumes;
  if (!rawCostumes && payload.version === 3 && payload.outfits) {
    const defaultPose = payload.defaultPose || payload.default_pose || 'default';
    rawCostumes = Object.entries(payload.outfits).map(([oid, outfit]) => {
      const lookKey = `${defaultPose}/${oid}`;
      const defaultLook = payload.looks?.[lookKey] || Object.values(payload.looks || {}).find(l => l.outfit === oid);
      return {
        id: oid,
        name: outfit?.name || oid,
        icon: outfit?.icon || '👗',
        crop: defaultLook?.crop,
        faceRect: defaultLook?.faceRect,
        headAnchor: defaultLook?.headAnchor,
        stage: defaultLook?.stage,
      };
    });
  }
  if (!rawCostumes) return null;
  if (typeof rawCostumes === 'object' && !Array.isArray(rawCostumes)) {
    rawCostumes = Object.entries(rawCostumes).map(([id, c]) => ({ ...(c || {}), id: c?.id || id }));
  }
  if (!Array.isArray(rawCostumes)) return null;

  const costumes = [];
  for (const c of rawCostumes) {
    if (!c || !c.id) continue;
    const entry = {
      id: String(c.id),
      name: String(c.name || c.id),
      icon: String(c.icon || '👗'),
    };
    const faceRect = normalizeRect(c.faceRect);
    if (faceRect) entry.faceRect = faceRect;

    const headAnchor = normalizeAnchor(c.headAnchor);
    if (headAnchor) entry.headAnchor = headAnchor;

    const crop = normalizeCrop(c.crop);
    if (crop) entry.crop = crop;

    const stage = normalizeStage(c.stage);
    if (stage) entry.stage = stage;

    costumes.push(entry);
  }

  if (costumes.length === 0) return null;

  const sprites = payload.sprites && typeof payload.sprites === 'object' ? payload.sprites : {};
  const faces = payload.faces && typeof payload.faces === 'object' ? payload.faces : {};
  const expressionSets = payload.expressionSets || payload.expression_sets || {};

  let defaultCostume = payload.defaultCostume || payload.default_costume || payload.defaultOutfit;
  if (!defaultCostume || !costumes.some(c => c.id === defaultCostume)) {
    defaultCostume = costumes[0].id;
  }

  if (payload.version === 3) {
    const defaultPose = payload.defaultPose || payload.default_pose || Object.keys(payload.poses || {})[0] || 'default';
    return {
      version: 3,
      isV3: true,
      costumes,
      outfits: payload.outfits || {},
      canvases: payload.canvases || {},
      poses: payload.poses || {},
      faces,
      looks: payload.looks || {},
      layers: payload.layers || {},
      expressionSets,
      sprites,
      defaultCostume,
      defaultPose,
    };
  }

  return {
    costumes,
    sprites,
    faces,
    expressionSets,
    defaultCostume,
  };
}

export function faceUrl(model, costume, faceId) {
  if (!model || !costume || !faceId) return '';
  const costumeSprites = model.sprites?.[costume];
  const sprite = costumeSprites?.[faceId];
  return sprite?.file || '';
}

export function facePool(model, costume, emotion) {
  if (!model) return [];
  const available = pool => (Array.isArray(pool) ? pool : []).filter(entry => entry && entry.id && faceUrl(model, costume, entry.id));
  const requested = available(model.expressionSets?.[emotion]);
  if (requested.length) return requested;
  const gentle = available(model.expressionSets?.gentle);
  if (gentle.length) return gentle;
  const costumeSprites = model.sprites?.[costume] || {};
  return Object.keys(costumeSprites).filter(id => costumeSprites[id]?.file).map(id => ({ id, strength: 0 }));
}

export function pickFace(model, costume, emotion, activeFace, recentFaces = []) {
  const pool = facePool(model, costume, emotion);
  if (!pool.length) return null;
  const faces = model?.faces || {};
  const current = faces[activeFace];
  if (!current || !pool.some((e) => e.id === activeFace)) {
    // Entering an emotion shows its strongest face; ties keep the pool order.
    let pick = pool[0].id;
    let score = -Infinity;
    for (const entry of pool) {
      const s = Number(entry.strength) || 0;
      if (s > score) {
        score = s;
        pick = entry.id;
      }
    }
    return pick;
  }
  const recent = new Set(recentFaces || []);
  const ranked = (skipRecent) => {
    let pick = null;
    let score = -Infinity;
    for (const entry of pool) {
      const cand = faces[entry.id];
      if (!cand || entry.id === activeFace) continue;
      if (skipRecent && recent.has(entry.id)) continue;
      const parts = Array.isArray(cand.parts) ? cand.parts : [];
      const currentParts = Array.isArray(current.parts) ? current.parts : [];
      const shared = parts.filter(p => p && currentParts.some(q => q && q.romaji === p.romaji)).length;
      const s = shared * 10 + (Number(entry.strength) || 0);
      if (s > score) {
        score = s;
        pick = entry.id;
      }
    }
    return pick;
  };
  return ranked(true) || ranked(false) || pool[0].id;
}

// Expression eligibility is local to the look; partner rendering keeps all faces.
export function isExpressionFace(lookFaces, id) {
  return Boolean(lookFaces?.[id] && lookFaces[id].frameOnly !== true);
}

// A v3 face can only move its mouth or blink when the look's face entry owns
// those partner frames. Small enough to break ties, never to beat a shared part.
const ANIMATION_MOUTH_BONUS = 0.9;
const ANIMATION_BLINK_BONUS = 0.3;

function animationBonus(faceEntry) {
  let bonus = 0;
  if (faceEntry && faceEntry.mouth) bonus += ANIMATION_MOUTH_BONUS;
  if (faceEntry && faceEntry.blink) bonus += ANIMATION_BLINK_BONUS;
  return bonus;
}

// Several faces of a look may share a label, as the server's `face_ids` allow.
// Take the one the line's emotion pool ranks highest, preferring faces with
// animation partners, else the first.
function faceForLabel(model, lookFaces, label, emotion) {
  const ids = Object.keys(lookFaces).filter(fid => isExpressionFace(lookFaces, fid) && model.faces?.[fid]?.label === label);
  if (ids.length < 2) return ids[0] || null;
  const strengths = new Map();
  const pool = Array.isArray(model.expressionSets?.[emotion]) ? model.expressionSets[emotion] : [];
  for (const entry of pool) {
    if (!entry || !ids.includes(entry.id)) continue;
    const value = Number(entry.strength) || 0;
    if (!strengths.has(entry.id) || value > strengths.get(entry.id)) strengths.set(entry.id, value);
  }
  /** @type {string | null} */
  let best = null;
  let score = -Infinity;
  for (const id of ids) {
    const s = (strengths.get(id) || 0) + animationBonus(lookFaces[id]);
    if (s > score) {
      score = s;
      best = id;
    }
  }
  return best || ids[0];
}

function pickFaceV3(model, look, emotion, activeFace, recentFaces = []) {
  const lookFaces = look?.faces || {};
  const available = pool => (Array.isArray(pool) ? pool : []).filter(entry => entry && entry.id && isExpressionFace(lookFaces, entry.id));
  let pool = available(model.expressionSets?.[emotion]);
  if (!pool.length) pool = available(model.expressionSets?.gentle);
  if (!pool.length && isExpressionFace(lookFaces, look.defaultFace)) return look.defaultFace;
  if (!pool.length) pool = Object.keys(lookFaces).filter(id => isExpressionFace(lookFaces, id)).map(id => ({ id, strength: 0 }));
  if (!pool.length) return null;

  const faces = model.faces || {};
  const current = faces[activeFace];
  if (!current || !pool.some(e => e.id === activeFace)) {
    let pick = pool[0].id;
    let score = -Infinity;
    for (const entry of pool) {
      const s = (Number(entry.strength) || 0) + animationBonus(lookFaces[entry.id]);
      if (s > score) {
        score = s;
        pick = entry.id;
      }
    }
    return pick;
  }
  const recent = new Set(recentFaces || []);
  const ranked = (skipRecent) => {
    let pick = null;
    let score = -Infinity;
    for (const entry of pool) {
      const cand = faces[entry.id];
      if (!cand || entry.id === activeFace) continue;
      if (skipRecent && recent.has(entry.id)) continue;
      const parts = Array.isArray(cand.parts) ? cand.parts : [];
      const currentParts = Array.isArray(current.parts) ? current.parts : [];
      const shared = parts.filter(p => p && currentParts.some(q => q && q.romaji === p.romaji)).length;
      const s = shared * 10 + (Number(entry.strength) || 0) + animationBonus(lookFaces[entry.id]);
      if (s > score) {
        score = s;
        pick = entry.id;
      }
    }
    return pick;
  };
  return ranked(true) || ranked(false) || pool[0].id;
}

export function blushTier(model, costume, emotion, affectionLevel, faceId) {
  if (!model || !faceId) return faceId;
  const face = model.faces?.[faceId];
  if (!face || !face.blush) return faceId;
  const shyish = ['shy', 'tsundere', 'angry'].includes(emotion);
  const threshold = shyish ? 2 : 3;
  return ((affectionLevel || 1) >= threshold && faceUrl(model, costume, face.blush))
    ? face.blush
    : faceId;
}

function resolveOutfitPose(model, costume, requestedPose, stickyPose) {
  if (requestedPose && model.looks && model.looks[`${requestedPose}/${costume}`]) {
    return requestedPose;
  }
  if (stickyPose && model.looks && model.looks[`${stickyPose}/${costume}`]) {
    return stickyPose;
  }
  if (model.defaultPose && model.looks && model.looks[`${model.defaultPose}/${costume}`]) {
    return model.defaultPose;
  }
  const firstLook = Object.values(model.looks || {}).find(l => l && l.outfit === costume);
  if (firstLook && firstLook.pose) {
    return firstLook.pose;
  }
  return model.defaultPose || 'default';
}

/**
 * Resolves look layers in ascending z order for a given face and blush/fx state.
 */
export function resolveLookLayers(model, lookKey, faceId, isBlushing = false, fx = null) {
  const look = model.looks?.[lookKey];
  if (!look) return [];
  const fallback = isExpressionFace(look.faces, look.defaultFace)
    ? look.defaultFace : Object.keys(look.faces || {}).find(id => isExpressionFace(look.faces, id));
  const faceEntry = look.faces?.[faceId] || look.faces?.[fallback];
  const body = Array.isArray(look.body) ? look.body : [];
  const faceLayers = faceEntry && Array.isArray(faceEntry.layers) ? faceEntry.layers : [];
  let blushLayers = [];
  if (isBlushing) {
    if (faceEntry && Array.isArray(faceEntry.blush)) {
      blushLayers = faceEntry.blush;
    } else if (Array.isArray(look.blush)) {
      blushLayers = look.blush;
    }
  }
  let fxLayers = [];
  if (fx && look.fx && Array.isArray(look.fx[fx])) {
    fxLayers = look.fx[fx];
  }
  const collected = [...body, ...faceLayers, ...blushLayers, ...fxLayers];
  return /** @type {Array<{ id: any, canvas: any, file: any, rect: any, z: number, opacity: number, _order: number }>} */ (collected
    .map((lid, idx) => {
      const def = model.layers?.[lid];
      if (!def) return null;
      return {
        id: lid,
        canvas: def.canvas,
        file: def.file,
        rect: def.rect,
        z: def.z ?? 0,
        opacity: def.opacity ?? 1,
        _order: idx,
      };
    })
    .filter(Boolean))
    .sort((a, b) => (a.z - b.z) || (a._order - b._order))
    .map(({ _order, ...rest }) => rest);
}

/**
 * The pose the server carries into the next reply: the last act.pose of an
 * assistant line in the 20 most recent messages, as get_recent_pose reads it.
 * @param {Array<any> | undefined} messages
 * @returns {string | null}
 */
export function storedPose(messages) {
  for (const message of (messages || []).slice(-20).reverse()) {
    if (message?.role !== 'assistant' || !Array.isArray(message.lines)) continue;
    for (const line of [...message.lines].reverse()) {
      const pose = line?.act?.pose;
      if (typeof pose === 'string' && pose) return pose;
    }
  }
  return null;
}

/**
 * Resolves next sprite state given current model, previous state, intent and context.
 *
 * intent = { emotion, act: { face?, pose?, blush?, fx? } }
 * ctx = { costume, affectionLevel, recentFaces, pose }
 * ctx.pose is the sticky pose to start from when there is no previous state.
 */
export function resolveSpriteState(model, prev, intent, ctx = {}) {
  if (!model || !model.costumes || !model.costumes.length) return null;

  const prevState = prev?.state || prev || null;
  let costume = ctx.costume || prevState?.outfit || model.defaultCostume || model.costumes[0]?.id;
  if (!model.costumes.some(c => c.id === costume)) {
    costume = model.defaultCostume || model.costumes[0]?.id;
  }

  const costumeChanged = Boolean(prevState?.outfit && prevState.outfit !== costume);
  let recentFaces = costumeChanged ? [] : (ctx.recentFaces ? [...ctx.recentFaces] : (prev?.recentFaces ? [...prev.recentFaces] : []));

  const emotion = intent?.emotion || 'gentle';
  const act = intent?.act || {};

  // -------------------------------------------------------------
  // Version 3 Layered Resolution
  // -------------------------------------------------------------
  if (model.isV3 || model.version === 3) {
    const pose = resolveOutfitPose(model, costume, act.pose, prevState ? prevState.pose : ctx.pose);
    const lookKey = `${pose}/${costume}`;
    const look = model.looks?.[lookKey];
    if (!look) return null;

    const lookFaces = look.faces || {};
    const selectable = id => isExpressionFace(lookFaces, id);
    const defaultFace = selectable(look.defaultFace) ? look.defaultFace : Object.keys(lookFaces).find(selectable);

    /** @type {string | null | undefined} */
    let baseFace = null;
    if (act.face) {
      if (selectable(act.face)) {
        baseFace = act.face;
      } else {
        // An unknown face falls through to the emotion pool below, like v2 portraits.
        baseFace = faceForLabel(model, lookFaces, act.face, emotion) || null;
      }
    }

    if (!baseFace) {
      if (costumeChanged) {
        if (prevState?.face && selectable(prevState.face)) {
          baseFace = prevState.face;
        } else {
          baseFace = pickFaceV3(model, look, emotion, null, []) || defaultFace;
        }
      } else if (emotion === 'thinking') {
        const thinkingPool = (model.expressionSets?.thinking || []).filter(e => e && e.id && selectable(e.id));
        if (thinkingPool.length === 0 && prevState?.face && selectable(prevState.face)) {
          baseFace = prevState.face;
        } else {
          baseFace = pickFaceV3(model, look, emotion, prevState?.face, recentFaces) || defaultFace;
        }
      } else {
        baseFace = pickFaceV3(model, look, emotion, prevState?.face, recentFaces) || defaultFace;
      }
    }

    if (!baseFace) baseFace = defaultFace;
    if (!baseFace) return null;

    let nextRecentFaces = recentFaces;
    if (prevState?.face && !costumeChanged && prevState.face !== baseFace) {
      nextRecentFaces = [...recentFaces, prevState.face].slice(-3);
    }

    const faceEntry = lookFaces[baseFace];
    /** @type {any[] | null} */
    let blushLayers = null;
    if (faceEntry && Array.isArray(faceEntry.blush)) {
      blushLayers = faceEntry.blush;
    } else if (Array.isArray(look.blush)) {
      blushLayers = look.blush;
    }
    const hasBlush = Boolean(blushLayers && blushLayers.length > 0);

    let isBlushing = false;
    if (act.blush === true) {
      isBlushing = hasBlush;
    } else if (act.blush === false) {
      isBlushing = false;
    } else {
      const shyish = ['shy', 'tsundere', 'angry'].includes(emotion);
      const threshold = shyish ? 2 : 3;
      isBlushing = ((ctx.affectionLevel ?? 1) >= threshold && hasBlush);
    }

    const fx = act.fx || null;
    const activeLayers = resolveLookLayers(model, lookKey, baseFace, isBlushing, fx);

    return {
      state: {
        outfit: costume,
        pose,
        face: baseFace,
        blush: isBlushing,
        fx,
      },
      isV3: true,
      lookKey,
      look,
      crop: look.crop,
      faceRect: look.faceRect,
      headAnchor: look.headAnchor,
      stage: look.stage || null,
      faceEntry,
      activeLayers,
      faceUrl: activeLayers[0]?.file || '',
      recentFaces: nextRecentFaces,
    };
  }

  // -------------------------------------------------------------
  // Version 1 / 2 Whole-Image Resolution
  // -------------------------------------------------------------
  /** @type {string | null} */
  let baseFace = null;

  // 1. act.face explicitly specified
  if (act.face) {
    if (faceUrl(model, costume, act.face)) {
      baseFace = act.face;
    } else {
      const match = Object.keys(model.faces || {}).find(fid =>
        model.faces[fid]?.label === act.face && faceUrl(model, costume, fid)
      );
      if (match) baseFace = match;
    }
  }

  // 2. Otherwise pick from emotion pool or follow costume/thinking rule
  if (!baseFace) {
    if (costumeChanged) {
      if (prevState?.face && faceUrl(model, costume, prevState.face)) {
        baseFace = prevState.face;
      } else {
        baseFace = pickFace(model, costume, emotion, null, []);
      }
    } else if (emotion === 'thinking') {
      const thinkingPool = (model.expressionSets?.thinking || []).filter(e => e && e.id && faceUrl(model, costume, e.id));
      if (thinkingPool.length === 0 && prevState?.face && faceUrl(model, costume, prevState.face)) {
        baseFace = prevState.face;
      } else {
        baseFace = pickFace(model, costume, emotion, prevState?.face, recentFaces);
      }
    } else {
      baseFace = pickFace(model, costume, emotion, prevState?.face, recentFaces);
    }
  }

  if (!baseFace) {
    const costumeSprites = model.sprites?.[costume] || {};
    baseFace = Object.keys(costumeSprites).find(id => costumeSprites[id]?.file) || null;
  }

  if (!baseFace) return null;

  // Update recentFaces
  let nextRecentFaces = recentFaces;
  if (prevState?.face && !costumeChanged && prevState.face !== baseFace) {
    nextRecentFaces = [...recentFaces, prevState.face].slice(-3);
  }

  // Blush resolution
  const faceMeta = model.faces?.[baseFace];
  const blushFaceId = faceMeta?.blush;
  const hasBlushVariant = Boolean(blushFaceId && faceUrl(model, costume, blushFaceId));

  let isBlushing = false;
  /** @type {string} */
  let effectiveFaceId = baseFace;

  if (act.blush === true) {
    if (hasBlushVariant) {
      isBlushing = true;
      effectiveFaceId = blushFaceId;
    } else {
      isBlushing = false;
      effectiveFaceId = baseFace;
    }
  } else if (act.blush === false) {
    isBlushing = false;
    effectiveFaceId = baseFace;
  } else {
    // Affection fallback
    const affFace = blushTier(model, costume, emotion, ctx.affectionLevel ?? 1, baseFace);
    if (affFace !== baseFace) {
      isBlushing = true;
      effectiveFaceId = affFace;
    } else {
      isBlushing = false;
      effectiveFaceId = baseFace;
    }
  }

  const url = faceUrl(model, costume, effectiveFaceId);
  if (!url) return null;

  const fx = act.fx || null;

  return {
    state: {
      outfit: costume,
      pose: 'default',
      face: baseFace,
      blush: isBlushing,
      fx,
    },
    faceUrl: url,
    recentFaces: nextRecentFaces,
  };
}

export function createActingGate() {
  let previousMotion = null;
  let previousFx = null;
  let lastMotionStart = null;
  const lastFxStarts = new Map();

  return {
    // Call once per committed line, including lines without acting or with
    // suppressed acting. A rejected request still becomes the preceding line.
    allowMotion(name, nowMs, enabled = true) {
      const repeated = name === previousMotion;
      previousMotion = name || null;
      if (!enabled || !name || repeated || !Number.isFinite(nowMs)) return false;
      if (lastMotionStart !== null && nowMs - lastMotionStart < 2000) return false;
      lastMotionStart = nowMs;
      return true;
    },
    allowFx(name, nowMs, enabled = true) {
      previousFx = name || null;
      if (!enabled || !previousFx || !Number.isFinite(nowMs)) return false;
      const lastStart = lastFxStarts.get(previousFx);
      if (lastStart !== undefined && nowMs - lastStart < 3000) return false;
      lastFxStarts.set(previousFx, nowMs);
      return true;
    },
    resetLine() {
      previousMotion = null;
      previousFx = null;
    },
  };
}
