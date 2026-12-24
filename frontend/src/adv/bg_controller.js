// @ts-check
// ADV Background Controller: owns background library loading, signed URL expiry renewal,
// dynamic act.scene resolution, and the background picker panel lifecycle.
import {
  createBackgroundView,
  effectiveBackgroundKey,
  isAutoBackgroundSelection,
  normalizeBackgroundSelection,
  resolveSceneBackgroundKey,
  selectionUrl,
  timeOfDay,
} from './background.js';
import { createBgPanel } from './bg_panel.js';
import {
  BUILTIN_SHIORI_BACKGROUND,
  BUILTIN_SHIORI_WORK,
  BUILTIN_SHIORI_WORK_ENTRY,
} from './shiori_chat.js';
import { createStageAmbience } from './stage_ambience.js';
import { createStageMusic } from './stage_music.js';
import { createStageWeather } from './stage_weather.js';
import { createTravelCurtain } from './transitions.js';
import { requestJson } from '../request.js';

/**
 * Returns the earliest `exp` (Unix seconds) among signed media URLs, or 0 when none is signed.
 * @param {Array<string | null | undefined>} urls
 * @returns {number}
 */
export function earliestExpiry(urls) {
  return urls.reduce((min, url) => {
    try {
      const exp = Number(new URL(String(url || ''), 'http://local').searchParams.get('exp'));
      return exp > 0 ? (min ? Math.min(min, exp) : exp) : min;
    } catch {
      return min;
    }
  }, 0);
}

/**
 * @param {{
 *   layer: HTMLElement | any,
 *   overlay: HTMLElement | any,
 *   doc: Document | any,
 *   matchMedia?: (query: string) => any,
 *   ImageClass?: any,
 *   demoMode?: any,
 *   getSettings: () => Record<string, any>,
 *   getCharacter?: () => { id?: any, name?: string, work?: string | null } | null | undefined,
 *   getMessages?: () => any[] | null | undefined,
 *   fetchBackgrounds?: () => Promise<any>,
 *   saveSettings?: (patch: Record<string, any>) => any,
 *   onSettingsSaved?: () => void,
 *   onListLoaded?: () => void,
 *   onMissingPlace?: (place: string) => void,
 *   onBeforeOpenPanel?: () => void,
 *   canOpenPanel?: () => boolean,
 *   onPanelOpen?: () => void,
 *   onPanelClose?: () => void,
 *   wallNow?: () => number,
 * }} options
 */
export function createBackgroundController({
  layer,
  overlay,
  doc,
  matchMedia,
  ImageClass = globalThis.Image,
  demoMode = null,
  getSettings,
  getCharacter = () => null,
  getMessages = () => [],
  fetchBackgrounds = () => requestJson('/api/backgrounds'),
  saveSettings,
  onSettingsSaved,
  onListLoaded,
  onMissingPlace,
  onBeforeOpenPanel,
  canOpenPanel,
  onPanelOpen,
  onPanelClose,
  wallNow = () => Date.now(),
}) {
  let destroyed = false;
  /** @type {any[]} */
  let backgrounds = [];
  let backgroundsLoaded = false;
  // False while it is unknown whether the player has artwork of their own.
  let libraryRead = false;
  /** @type {any[]} */
  let works = [];
  /** @type {{ id: string, time: string } | null} */
  let appliedBackground = null;
  /** @type {string | null} */
  let activeSceneBackground = null;
  /** @type {string | null} */
  let pendingSceneBackground = null;
  /** @type {string | null} */
  let turnStartSceneBackground = null;
  let bgPanelOpenToken = 0;
  let backgroundsExpireAt = 0;
  /** @type {Promise<void> | null} */
  let backgroundRenewal = null;

  // The day part is wall-clock time, so the view keeps its own 60 s re-check
  // outside the player's timer set instead of the injected clock.
  const curtain = createTravelCurtain(layer?.parentNode, doc);
  const view = createBackgroundView({
    layer,
    curtain,
    matchMedia,
    ImageClass,
    // An image that will not load may only have an expired signed URL.
    onLoadFailed: () => { renewBackgroundsIfExpiring(); },
  });

  // The offline demo keeps its one background; 「重温」 follows the story's places.
  const fixedScene = Boolean(demoMode && !demoMode.scenes);

  const storedBackground = () => {
    const s = getSettings() || {};
    return normalizeBackgroundSelection({
      id: s.advBackground,
      time: s.advBgTime,
    });
  };

  const effectiveLists = (work = getCharacter?.()?.work || null) => {
    // The bundled background is for its own character, for an app with no artwork of the player's
    // own, and for a chat that keeps it by choice.
    const lendsBundled = libraryRead
      && (!backgrounds.length || storedBackground().id === BUILTIN_SHIORI_BACKGROUND.key);
    if (work !== BUILTIN_SHIORI_WORK && !lendsBundled) return { list: backgrounds, workList: works };
    const hasBg = backgrounds.some((item) => item?.key === BUILTIN_SHIORI_BACKGROUND.key);
    const hasWork = works.some((entry) => entry?.id === BUILTIN_SHIORI_WORK);
    return {
      list: hasBg ? backgrounds : [...backgrounds, BUILTIN_SHIORI_BACKGROUND],
      workList: hasWork ? works : [...works, BUILTIN_SHIORI_WORK_ENTRY],
    };
  };

  // What the stage shows for a stored choice: auto follows the current character's work,
  // or a valid act.scene emitted during dialogue when in auto mode.
  const backgroundKey = (stored, work = getCharacter?.()?.work || null) => {
    const { list, workList } = effectiveLists(work);
    return effectiveBackgroundKey(stored, { list, works: workList, work });
  };

  const shownBackground = (selection) => {
    const work = getCharacter?.()?.work || null;
    const { list } = effectiveLists(work);
    if (!fixedScene && isAutoBackgroundSelection(selection.id) && activeSceneBackground) {
      const sceneKey = resolveSceneBackgroundKey(activeSceneBackground, {
        list,
        work,
      });
      if (sceneKey) return { ...selection, id: sceneKey };
    }
    return { ...selection, id: backgroundKey(selection.id, work) };
  };

  function resetSceneState() {
    activeSceneBackground = null;
    pendingSceneBackground = null;
    turnStartSceneBackground = null;
  }

  // Reopening a chat resumes where its story last went: the latest act.scene still installed,
  // which is also the place the server tells the character it is in.
  function restoreStoryScene() {
    if (fixedScene || !backgroundsLoaded || activeSceneBackground) return;
    if (!isAutoBackgroundSelection(storedBackground().id)) return;
    const work = getCharacter?.()?.work || null;
    const { list } = effectiveLists(work);
    for (const message of [...(getMessages() || [])].reverse()) {
      if (message?.role !== 'assistant' || !Array.isArray(message.lines)) continue;
      for (const line of [...message.lines].reverse()) {
        const sceneKey = resolveSceneBackgroundKey(line?.act?.scene, { list, work });
        if (sceneKey) {
          activeSceneBackground = sceneKey;
          return;
        }
      }
    }
  }

  function syncBackground(options) {
    const next = shownBackground(storedBackground());
    if (appliedBackground?.id !== next.id || appliedBackground?.time !== next.time) {
      appliedBackground = next;
      view.setSelection(next, options);
    }
    weather?.sync();
  }

  function applyLineScene(line, { skipping = false } = {}) {
    if (fixedScene) return;
    const scene = typeof line?.act?.scene === 'string' ? line.act.scene.trim() : '';
    const place = typeof line?.act?.place === 'string' ? line.act.place.trim() : '';
    if (!scene && !place) return;
    const stored = storedBackground();
    if (!isAutoBackgroundSelection(stored.id)) return;
    if (!scene) {
      onMissingPlace?.(place);
      return;
    }
    if (!backgroundsLoaded) {
      pendingSceneBackground = scene;
      return;
    }
    const work = getCharacter?.()?.work || null;
    const sceneKey = resolveSceneBackgroundKey(scene, { list: effectiveLists(work).list, work });
    if (!sceneKey) return;
    pendingSceneBackground = null;
    activeSceneBackground = sceneKey;
    syncBackground({ travel: !skipping });
  }

  const atHome = () => Boolean(layer?.closest?.('.is-home'));
  const getPlace = () => {
    const id = appliedBackground?.id;
    const place = id && effectiveLists().list.find((item) => item?.key === id);
    return place ? { id, name: place.name || id } : null;
  };
  const music = demoMode ? null : createStageMusic({ doc, atHome, getPlace });
  const getWeather = () => String(getSettings()?.advWeather || 'none');
  const weather = demoMode ? null : createStageWeather({ stage: layer?.parentNode, doc, getWeather, getPlace, atHome, matchMedia });
  const ambience = demoMode ? null : createStageAmbience({
    doc, atHome, getPlace, getWeather,
    getTime: () => { const { time } = storedBackground(); return time === 'auto' ? timeOfDay(new Date()) : time; },
  });
  const panel = createBgPanel(overlay, {
    music,
    ambience,
    weather: weather && {
      get: getWeather,
      getPlace,
      set: advWeather => { saveSettings?.({ advWeather }); onSettingsSaved?.(); weather.sync(); },
    },
    getList: () => effectiveLists().list,
    getWorks: () => effectiveLists().workList,
    getWork: () => getCharacter?.()?.work || null,
    getSelection: storedBackground,
    saveSettings: (patch) => {
      if (patch && Object.prototype.hasOwnProperty.call(patch, 'advBackground')) {
        const prev = storedBackground();
        const sameId = patch.advBackground === prev.id;
        const sameTime = patch.advBgTime === undefined || patch.advBgTime === prev.time;
        if (!sameId || sameTime) {
          resetSceneState();
        }
      }
      saveSettings?.(patch);
      // main.js sends no session update for its own save, so reread it: reopening the panel
      // or picking a time must start from this choice, not the one loaded at mount.
      onSettingsSaved?.();
      restoreStoryScene();
    },
    onPreview: (selection) => {
      const next = shownBackground(selection);
      appliedBackground = next;
      view.setSelection(next);
      weather?.sync();
    },
    onOpen: () => { onPanelOpen?.(); },
    onClose: () => { onPanelClose?.(); },
    documentObj: doc,
  });

  function cancelPendingOpen() {
    ++bgPanelOpenToken;
  }

  function openBgPanel() {
    onBeforeOpenPanel?.();
    const token = ++bgPanelOpenToken;
    // The panel's thumbnails are built from the list, so renew expiring URLs first.
    const renewal = renewBackgroundsIfExpiring();
    if (renewal) {
      renewal.then(() => {
        if (destroyed || token !== bgPanelOpenToken) return;
        if (canOpenPanel && !canOpenPanel()) return;
        panel.open();
      });
    } else {
      panel.open();
    }
  }

  function closeBgPanel() {
    ++bgPanelOpenToken;
    if (panel?.isOpen) panel.close();
  }

  async function loadBackgrounds({ keepOnError = false } = {}) {
    let list = [];
    let workList = [];
    try {
      const data = await fetchBackgrounds();
      libraryRead = Array.isArray(data?.backgrounds);
      list = libraryRead ? data.backgrounds : [];
      workList = Array.isArray(data?.works) ? data.works : [];
    } catch {
      if (keepOnError) return;
      list = [];
      workList = [];
    }
    if (destroyed) return;
    backgrounds = list;
    backgroundsLoaded = true;
    works = workList;
    const settings = getSettings();
    if (!fixedScene && pendingSceneBackground && settings && isAutoBackgroundSelection(storedBackground().id)) {
      const work = getCharacter?.()?.work || null;
      const pendingKey = resolveSceneBackgroundKey(pendingSceneBackground, { list: effectiveLists(work).list, work });
      if (pendingKey) activeSceneBackground = pendingKey;
      pendingSceneBackground = null;
    }
    backgroundsExpireAt = earliestExpiry(list.flatMap((item) =>
      item?.variants && typeof item.variants === 'object' ? Object.values(item.variants) : []));
    const viewList = list.some((item) => item?.key === BUILTIN_SHIORI_BACKGROUND.key)
      ? list
      : [...list, BUILTIN_SHIORI_BACKGROUND];
    view.setList(viewList);
    if (settings) onListLoaded?.();
    // Auto resolves against the list, so re-check once it arrives.
    if (settings) syncBackground();
    if (panel?.isOpen) panel.refresh();
  }

  // Background image URLs are signed for about 12 hours. Check the wall clock when
  // they are about to be used (a timer would not run while the computer sleeps),
  // and read the list again if they expire within a minute.
  function renewBackgroundsIfExpiring() {
    if (backgroundRenewal) return backgroundRenewal;
    if (destroyed || !backgroundsExpireAt) return null;
    if (wallNow() < backgroundsExpireAt * 1000 - 60000) return null;
    backgroundRenewal = loadBackgrounds({ keepOnError: true }).finally(() => { backgroundRenewal = null; });
    return backgroundRenewal;
  }

  const onVisibilityChange = () => {
    if (doc?.visibilityState === 'visible') renewBackgroundsIfExpiring();
  };
  doc?.addEventListener?.('visibilitychange', onVisibilityChange);

  function captureTurnStartScene() {
    turnStartSceneBackground = activeSceneBackground;
  }

  function restoreTurnStartSceneIfDraftReplaced() {
    if (!fixedScene && isAutoBackgroundSelection(storedBackground().id) && activeSceneBackground !== turnStartSceneBackground) {
      activeSceneBackground = turnStartSceneBackground;
      pendingSceneBackground = null;
      syncBackground();
    }
  }

  function ensureWorkLoaded(work) {
    if (work && work !== BUILTIN_SHIORI_WORK && !works.some((entry) => entry?.id === work)) {
      void loadBackgrounds();
    }
  }

  function backgroundUrl(id, time, work) {
    renewBackgroundsIfExpiring();
    const { list } = effectiveLists(work || null);
    return selectionUrl(list, { id: backgroundKey(id ?? '', work || null), time });
  }

  function listBackgrounds() {
    return backgrounds.map(({ key, name, work }) => ({ key, name, work }));
  }

  /** The story goes on later: 「第二天早上」 on a dark stage, behind which it changes. @param {string} caption @param {() => void} change */
  function passTime(caption, change) {
    if (curtain.usable && !matchMedia?.('(prefers-reduced-motion: reduce)')?.matches) curtain.travel(change, caption);
    else change();
  }

  function dispose() {
    if (destroyed) return;
    destroyed = true;
    ++bgPanelOpenToken;
    doc?.removeEventListener?.('visibilitychange', onVisibilityChange);
    panel.destroy();
    music?.destroy();
    ambience?.destroy();
    weather?.destroy();
    view.destroy();
    curtain.destroy();
  }

  return {
    view,
    panel,
    passTime,
    get isOpen() { return Boolean(panel?.isOpen); },
    earliestExpiry,
    syncBackground,
    applyLineScene,
    openBgPanel,
    closeBgPanel,
    cancelPendingOpen,
    loadBackgrounds,
    renewBackgroundsIfExpiring,
    resetSceneState,
    restoreStoryScene,
    captureTurnStartScene,
    restoreTurnStartSceneIfDraftReplaced,
    ensureWorkLoaded,
    backgroundUrl,
    listBackgrounds,
    dispose,
  };
}
