// @ts-check
import { createStage } from './stage.js';
import { createSpriteTransition } from './transitions.js';
import { createTextbox } from './textbox.js';
import { createQuickMenu } from './quick_menu.js';
import { createShortcuts } from './shortcuts.js';
import { createLinePlayer } from './line_player.js';
import { createStaging } from './staging.js';
import { createSpriteView } from './sprite.js';
import { createBacklog } from './backlog.js';
import { createConfigPanel } from './config_panel.js';
import {
  createBackgroundView,
  effectiveBackgroundKey,
  isAutoBackgroundSelection,
  normalizeBackgroundSelection,
  resolveSceneBackgroundKey,
  selectionUrl,
} from './background.js';
import { createBgPanel } from './bg_panel.js';
import { normalizePortrait, resolveSpriteState, storedPose } from '../sprite_state.js';
import { DEFAULT_SESSION_SETTINGS } from '../store.js';
import { pickSettings } from '../session_data.js';
import { requestJson } from '../request.js';
import { needsModelSettings, showToast } from '../ui.js';

const MAX_TIMELINE_TURNS = 5;
// Errors the server sends only after the lines it kept are voiced (its truncation errors).
const KEPT_LINES_ERRORS = new Set(['stream_truncated_on_length', 'stream_incomplete', 'stream_truncated_content_filtered']);
const ART_DECODE_NOTICE = '立绘暂时无法显示，点击重试';

export function formatTurnTimelineEntry(entry) {
  const fmt = v => (v != null && Number.isFinite(v) ? `${Math.round(v)}ms` : '--');
  const base = `#${entry.turn_seq} 首字: ${fmt(entry.llm_first_token_ms)} | 首句切出: ${fmt(entry.first_sentence_parsed_ms)} | 首音就绪: ${fmt(entry.first_tts_ready_ms)} | 首音播放: ${fmt(entry.first_audio_play_ms)}`;
  const hasGranular = (
    (entry.first_tts_queue_wait_ms != null && Number.isFinite(entry.first_tts_queue_wait_ms))
    || (entry.first_tts_synth_ms != null && Number.isFinite(entry.first_tts_synth_ms))
    || typeof entry.first_tts_cached === 'boolean'
    || (entry.first_audio_fetch_decode_ms != null && Number.isFinite(entry.first_audio_fetch_decode_ms))
  );
  if (!hasGranular) return base;
  const cacheTag = entry.first_tts_cached === true
    ? '(缓存)'
    : entry.first_tts_cached === false
      ? '(合成)'
      : '';
  return `${base} | 语音排队: ${fmt(entry.first_tts_queue_wait_ms)} | 语音生成: ${fmt(entry.first_tts_synth_ms)}${cacheTag} | 下载解码: ${fmt(entry.first_audio_fetch_decode_ms)}`;
}

function validAffectionLevel(value) {
  return Number.isInteger(value) && value >= 1 && value <= 5 ? value : null;
}

/** Mount one disposable renderer. Controller remains the sole history writer.
 * dom: { root, sidebar? }
 * deps: { controller, audio, getSession, voiceEnabled, loadPortrait, loadAffection?, getCharacter,
 *   clock?, raf?, cancelRaf?, matchMedia?, subscribe?, subscribeOverlay?, ...actions }
 */
// The earliest `exp` (seconds) among signed media URLs, or 0 when none is signed.
function earliestExpiry(urls) {
  return urls.reduce((min, url) => {
    try {
      const exp = Number(new URL(url, 'http://local').searchParams.get('exp'));
      return exp > 0 ? (min ? Math.min(min, exp) : exp) : min;
    } catch {
      return min;
    }
  }, 0);
}

export function mountAdv(dom, deps) {
  const { controller, audio } = deps;
  const demoMode = deps.demoMode || null;
  let demoStarted = false;
  const doc = dom.root.ownerDocument || globalThis.document;
  const clock = deps.clock || {
    now: () => performance.now(), setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout: id => clearTimeout(id),
  };
  const raf = deps.raf || (fn => requestAnimationFrame(fn));
  const cancelRaf = deps.cancelRaf || (id => cancelAnimationFrame(id));
  const stage = createStage(dom.root);
  const disposers = [];
  let destroyed = false, sessionId, characterKey, boundProfileId, outfit, turnId = null;
  /** @type {symbol | null} */
  let idleTurn = null;
  let idleErrorShown = false;
  let settings, model = null, resolved = null, currentLine = null, failedUser = null, liveMessage = null;
  // The controller stores a finished reply under a new id; LOG must still know it is this turn.
  let storedTurnId = null;
  let turnLines = [];
  let pendingOutfit = null;
  /** @type {string | null | undefined} */
  let seededPose;
  // The pose the stage showed when this turn began, which the server starts the reply from.
  /** @type {string | undefined} */
  let turnStartPose;
  let portraitRevision = 0, modelRevision = 0, portraitRequest = null, refreshTimer = null, refreshAttempted = false;
  // The shown character's affection level (1-5). Higher levels let lines blush
  // without an explicit act.blush, as the resolver's affection fallback says.
  let affectionLevel = 1, affectionRevision = 0, affectionRequest = null;
  let drawer = null, backlog = null, externalOverlay = false, savedFocus = null, temporarySkip = false;
  /** @type {string | null} */
  let backlogRenderKey = null;
  let voiceSequence = 0;
  let turnSeq = 0, activeTurn = null;
  const recentTurnTimelines = [];
  function ensureActiveTurnEntry(turn) {
    if (!turn.entry) {
      turn.entry = {
        turn_seq: turn.turn_seq,
        request_start_ms: 0,
        llm_first_token_ms: null,
        first_sentence_parsed_ms: null,
        first_tts_ready_ms: null,
        first_tts_queue_wait_ms: null,
        first_tts_synth_ms: null,
        first_tts_cached: null,
        first_audio_fetch_decode_ms: null,
        first_audio_play_ms: null,
        total_ms: null,
      };
      recentTurnTimelines.push(turn.entry);
      if (recentTurnTimelines.length > MAX_TIMELINE_TURNS) {
        recentTurnTimelines.shift();
      }
    }
    return turn.entry;
  }
  function syncTelemetryPerfSummary() {
    if (!dom.gDashPerfSummary) return;
    if (recentTurnTimelines.length === 0) {
      dom.gDashPerfSummary.textContent = '等待对话数据...';
      return;
    }
    dom.gDashPerfSummary.textContent = [...recentTurnTimelines]
      .reverse()
      .map(formatTurnTimelineEntry)
      .join('\n');
  }
  const moved = new Map();
  const drafts = new Map();
  let replayToken = 0, stageReplaying = false;
  let lastVoiceEnabled = Boolean(deps.voiceEnabled?.());
  const listen = (el, type, fn, options) => {
    if (!el?.addEventListener) return;
    el.addEventListener(type, fn, options);
    disposers.push(() => el.removeEventListener(type, fn, options));
  };
  const matchMedia = deps.matchMedia || (query => globalThis.matchMedia?.(query));
  const mql = matchMedia('(prefers-reduced-motion: reduce)');
  let reducedMotion = Boolean(mql?.matches);
  const spriteTransition = createSpriteTransition(stage.sprite, { reducedMotion: () => reducedMotion });
  // The day part is wall-clock time, so the view keeps its own 60 s re-check
  // outside the player's timer set instead of the injected clock.
  const background = createBackgroundView({
    layer: stage.background, matchMedia, ImageClass: deps.ImageClass || globalThis.Image,
    // An image that will not load may only have an expired signed URL.
    onLoadFailed: () => { renewBackgroundsIfExpiring(); },
  });
  // Unsaved reading-settings previews shown on the stage while the panel is open. They sit
  // over the saved settings, so the stage reads them and an update() does not undo them.
  const PREVIEW_KEYS = ['advWindowOpacity', 'advPrimaryLanguage', 'advSubtitleLanguage', 'advBlink', 'advLipSync'];
  let preview = {};
  const shown = () => ({ ...settings, ...preview });
  const playerSettings = () => {
    const view = shown();
    return {
      primary: view.advPrimaryLanguage, subtitle: view.advSubtitleLanguage,
      playerName: view.advPlayerName, advWindowOpacity: view.advWindowOpacity,
      revealMsPerGrapheme: view.advTextIntervalMs, interruptVoice: view.advInterruptVoice,
      autoBaseMs: view.advAutoBaseMs, autoPerCharMs: view.advAutoPerCharMs,
      autoMode: view.advAutoMode, voiceEnabled: Boolean(deps.voiceEnabled?.()), reducedMotion,
    };
  };
  settings = pickSettings(deps.getSession()?.settings, DEFAULT_SESSION_SETTINGS);
  const isVoiceTailNow = () => (typeof controller.inVoiceTail === 'boolean'
    ? (controller.inVoiceTail && (controller.originId == null || controller.originId === (deps.getSession?.()?.id ?? sessionId)))
    : Boolean(player?.inVoiceTail));
  const canSendNow = () => (typeof controller.canSend === 'boolean'
    ? controller.canSend
    : (!controller.busy || Boolean(player?.inVoiceTail)));
  const textbox = createTextbox(stage.textbox, {
    clock, matchMedia, getSettings: playerSettings,
    isOverlayOpen: () => Boolean(stage.stage.classList.contains('is-home') || drawer || backlog || externalOverlay || configPanel?.isOpen || bgPanel?.isOpen),
    onAdvance: () => action('advance'),
    onSend: text => canSendNow() && controller.send(text),
    onNotice: message => showToast(message, 'info'),
    onMic: () => {
      if (deps.onMic?.(textbox.inputElement, textbox.micButton) === false) return;
      player.beginPlayerEdit();
      stopStageReplay();
    },
    onAction: (actionName, data) => {
      if (actionName === 'player_edit') { deps.disarmMicAutoSend?.(); player.beginPlayerEdit(); stopStageReplay(); sprite.suspend(); syncControls(); }
      if (actionName === 'swap_languages') {
        deps.saveSettings?.({ advPrimaryLanguage: data.primary, advSubtitleLanguage: data.subtitle });
        update();
      }
    },
  });
  const status = doc.createElement('button');
  status.type = 'button'; status.className = 'adv-art-status'; status.hidden = true;
  stage.stage.appendChild(status);
  const sprite = createSpriteView({
    spriteLayer: stage.sprite, fxLayer: stage.fx, faceSlot: textbox.faceSlot,
    documentObj: doc, ImageClass: deps.ImageClass || globalThis.Image,
    now: () => clock.now(), clock, raf, cancelRaf, random: deps.random,
    onStatus: () => {
      if (destroyed) return;
      status.hidden = false; status.textContent = ART_DECODE_NOTICE;
      if (!refreshAttempted) { refreshAttempted = true; loadPortrait(true); }
    },
  });
  const voice = {
    supportsStartNotification: audio.supportsStartNotification === true,
    /**
     * @param {number} index
     * @param {any} chunks
     * @param {{ onStart?: () => void }} [opts]
     */
    async play(index, chunks, { onStart } = {}) {
      deps.stopOtherVoice?.();
      const key = turnId;
      const sequence = ++voiceSequence;
      const turnForLine = activeTurn;
      const handleStart = (info) => {
        if (turnForLine && turnForLine.first_audio_play_ms === null) {
          const playMs = Math.max(0, Math.round(clock.now() - turnForLine.startedAtMs));
          turnForLine.first_audio_play_ms = playMs;
          const entry = ensureActiveTurnEntry(turnForLine);
          entry.first_audio_play_ms = playMs;
          if (info && typeof info.fetchDecodeMs === 'number' && Number.isFinite(info.fetchDecodeMs)) {
            entry.first_audio_fetch_decode_ms = Math.max(0, Math.round(info.fetchDecodeMs));
          }
          syncTelemetryPerfSummary();
        }
        onStart?.();
      };
      textbox.setVoice({ active: true });
      const lipSync = sprite.startLipSync({ audioPlayer: audio, characterVoice: true });
      let result;
      // playLine resumes a suspended context itself and gives up after a bounded wait.
      try { result = await audio.playLine(index, chunks, { msgId: key, onStart: handleStart }); }
      catch { result = 'failed'; }
      if (!destroyed && key === turnId && sequence === voiceSequence) textbox.setVoice({ active: false });
      // A later line may own the mouth by now; this line's token cannot stop it.
      sprite.stopLipSync(lipSync);
      return result;
    },
    stop(options) { ++voiceSequence; audio.stopLine(destroyed ? { fadeMs: 0 } : options); textbox.setVoice({ active: false }); sprite.stopLipSync(); },
    progress: () => audio.lineProgress?.() ?? null,
    prefetchAudio: (url, options) => audio.prefetchAudio?.(url, options),
    cancelPrefetch: () => audio.cancelPrefetch?.(),
  };
  // 去设置 on a failed reply, in the textbox and in LOG: model errors and endpoint connection failures open 对话模型.
  const openErrorSettings = error => {
    const code = String(error?.code ?? '').trim().toUpperCase();
    const toModels = needsModelSettings(error?.message, error?.code)
      || code === 'NETWORK_TIMEOUT' || code === 'NETWORK_CONNECTION_FAILED';
    (toModels ? (deps.onModelSettings || deps.onSettings) : deps.onSettings)?.();
  };
  const staging = createStaging({ random: deps.random });
  const render = {
    ...textbox,
    activate(line, options) {
      currentLine = line;
      applyLineScene(line);
      sprite.setStaging(staging.next({ move: line.act?.move, emotion: line.emotion }), { instant: reducedMotion || player.skip });
      textbox.setSpeaker({ name: deps.getCharacter?.()?.name || '角色', mode: 'character' });
      textbox.activate(line, options);
      paint(line, options)?.then(() => { if (!destroyed) preloadNextLine(); });
      preloadNextLine();
    },
    enterInput(options) {
      if (demoMode) {
        sprite.suspend();
        textbox.setSpeaker({ name: deps.getCharacter?.()?.name || '澄川 栞', mode: 'character' });
        if (!demoStarted) {
          textbox.clearDemoEnd();
          return;
        }
        textbox.showDemoEnd({
          message: demoMode.endMessage || '这就是 Galgame2Voice 的舞台演出',
          actions: [
            { id: 'replay', label: '再看一遍', run: () => demoMode.onReplay?.() },
            { id: 'import', label: '导入我的角色', run: () => demoMode.onImportCharacter?.() },
            { id: 'home', label: '返回首页', run: () => demoMode.onExit?.() },
          ],
        });
        return;
      }
      textbox.enterInput(options); sprite.suspend();
    },
    logOnly(line) {
      textbox.logOnly(line);
      // A line that goes only to LOG (the player is typing) still moves the pose the server
      // carries into the next reply, so the next line painted starts from it.
      carryPose(line);
    },
    showError(error) {
      sprite.suspend();
      // Saved partial lines are not resent from here. 继续 only leaves the error.
      const retry = controller.canRetry(failedUser)
        ? [{ label: '重新发送', run: () => controller.retry(failedUser) }]
        : [{ label: '继续', run: () => player.dismissError() }];
      // A stopped turn needs no setting changed, only another try.
      const settings = error?.code === 'cancelled' ? [] : [{ label: '去设置', run: () => openErrorSettings(error) }];
      textbox.showError({ message: String(error?.message || error || '回复失败'), actions: [...retry, ...settings] });
    },
  };
  const player = createLinePlayer({ clock, voice, render,
    paginate: (line, primary) => textbox.paginate(line, primary), settings: playerSettings() });
  textbox.setPlayer(player);
  /** @param {{ fadeMs?: number }} [options] */
  function stopStageReplay(options = { fadeMs: 40 }) {
    if (!stageReplaying) return false;
    stageReplaying = false;
    ++replayToken;
    voice.stop(options);
    player.resume('replay');
    return true;
  }
  const quickMenu = createQuickMenu(stage.quickmenu, { onAction: action, demoMode: Boolean(demoMode) });
  const tools = doc.createElement('div'); tools.className = 'adv-app-tools';
  let voiceModeButton;
  stage.stage.appendChild(tools);
  listen(tools, 'click', event => event.stopPropagation());
  // As in the quick menu: after a mouse click the next Enter or Space should advance, not press 语音开关 again.
  const focusStageAfterPointer = (event, button) => {
    if (event?.detail > 0 && doc.activeElement === button) stage.stage.focus?.({ preventScroll: true });
  };
  const toolDefs = demoMode
    ? [
      ['语音开关', 'voice_mode', '语音开关', ''],
      ['重播', 'demo_replay', '重播整段演示', '从头重播演示'],
      ['退出体验', 'demo_exit', '退出体验', '退出体验 (Esc)'],
    ]
    : [
      ['会话', 'sessions', '会话', ''],
      ['输入', 'input', '输入', ''],
      ['语音开关', 'voice_mode', '语音开关', ''],
      ['停止', 'stop', '停止', ''],
    ];
  for (const [label, name, ariaLabel, title] of toolDefs) {
    const button = doc.createElement('button'); button.type = 'button'; button.textContent = label;
    button.setAttribute('aria-label', ariaLabel); button.dataset.action = name;
    if (title) button.title = title;
    if (name === 'voice_mode') voiceModeButton = button;
    listen(button, 'click', event => { focusStageAfterPointer(event, button); action(name); }); tools.appendChild(button);
  }
  if (!demoMode && deps.onHome) {
    const button = doc.createElement('button'); button.type = 'button'; button.textContent = '首页';
    button.dataset.action = 'home'; button.setAttribute('aria-label', '返回首页');
    listen(button, 'click', () => action('home')); tools.appendChild(button);
  }

  const configPanel = createConfigPanel(deps.readingSettingsContainer || stage.overlay, {
    embedded: Boolean(deps.readingSettingsContainer),
    getSession: () => deps.getSession?.(),
    getCharacter: () => deps.getCharacter?.(),
    getCostumes: () => model?.costumes || sprite.getModel?.()?.costumes || deps.getCostumes?.() || [],
    saveSettings: patch => {
      const confirmation = deps.saveSettings?.(patch, { confirm: true });
      update();
      return confirmation;
    },
    onSaveError: (error, origin) => deps.onSettingsSaveError?.(error, origin),
    voiceEnabled: () => Boolean(deps.voiceEnabled?.()),
    toggleVoice: () => {
      deps.toggleVoice?.();
      update();
    },
    onModelSettings: () => deps.onModelSettings?.(),
    onSessionSettings: () => (deps.onSessionSettings || deps.onSettings)?.(),
    onOpenSettings: deps.onOpenSettings,
    onReturnHome: deps.onHome ? () => action('home') : undefined,
    onPreview: patch => {
      for (const key of PREVIEW_KEYS) if (patch[key] !== undefined) preview[key] = patch[key];
      player.setSettings(playerSettings());
      if (patch.advWindowOpacity !== undefined) {
        const band = stage.textbox.querySelector('.adv-band');
        if (band) band.style.setProperty('--adv-window-opacity', String(patch.advWindowOpacity));
        stage.stage.style.setProperty('--adv-window-opacity', String(patch.advWindowOpacity));
      }
      if (patch.advOutfit !== undefined && model) {
        paint(currentLine, { costume: patch.advOutfit || model.defaultCostume, redress: true });
      }
      if (patch.advBlink !== undefined || patch.advLipSync !== undefined) sprite.setAnimationOptions(patch);
      if (patch.advPrimaryLanguage !== undefined || patch.advSubtitleLanguage !== undefined) {
        if (currentLine && player.isPresenting() && !player.hidden) {
          const pages = player.repaginate();
          textbox.reflow({ pageIndex: player.page, pages });
        }
      }
    },
    onRevert: baselineSettings => {
      preview = {};
      player.setSettings(playerSettings());
      if (baselineSettings?.advWindowOpacity !== undefined) {
        const band = stage.textbox.querySelector('.adv-band');
        if (band) band.style.setProperty('--adv-window-opacity', String(baselineSettings.advWindowOpacity));
        stage.stage.style.setProperty('--adv-window-opacity', String(baselineSettings.advWindowOpacity));
      }
      if (model) {
        paint(currentLine, { costume: baselineSettings?.advOutfit || model.defaultCostume, redress: true });
      }
      sprite.setAnimationOptions(animationOptions(baselineSettings || settings));
      if (currentLine && player.isPresenting() && !player.hidden) {
        const pages = player.repaginate();
        textbox.reflow({ pageIndex: player.page, pages });
      }
    },
    onOpen: () => {
      deps.cancelMic?.();
      player.suspend('dialog');
      stopStageReplay();
      sprite.suspend();
      textbox.completeReveal();
      textbox.glyph(false);
      stage.textbox.inert = true;
      stage.quickmenu.inert = true;
      tools.inert = true;
      syncControls();
    },
    onClose: () => {
      preview = {};
      player.setSettings(playerSettings());
      const panelOpen = Boolean(drawer || backlog || bgPanel?.isOpen);
      stage.textbox.inert = panelOpen;
      stage.quickmenu.inert = panelOpen;
      tools.inert = panelOpen;
      if (!externalOverlay) player.resume('dialog');
      if (!panelOpen && !externalOverlay) restoreSprite();
      syncControls();
      deps.onReadingSettingsClose?.();
    },
    clock,
    matchMedia,
    documentObj: doc,
  });

  let backgrounds = [];
  let backgroundsLoaded = false;
  let works = [];
  let appliedBackground = null;
  /** @type {string | null} */
  let activeSceneBackground = null;
  /** @type {string | null} */
  let pendingSceneBackground = null;
  /** @type {string | null} */
  let turnStartSceneBackground = null;
  const storedBackground = () => normalizeBackgroundSelection({
    id: settings.advBackground, time: settings.advBgTime,
  });
  // What the stage shows for a stored choice: auto follows the current character's work,
  // or a valid act.scene emitted during dialogue when in auto mode.
  const backgroundKey = (stored, work = deps.getCharacter?.()?.work || null) =>
    effectiveBackgroundKey(stored, { list: backgrounds, works, work });
  const shownBackground = selection => {
    if (!demoMode && isAutoBackgroundSelection(selection.id) && activeSceneBackground) {
      const sceneKey = resolveSceneBackgroundKey(activeSceneBackground, {
        list: backgrounds,
        work: deps.getCharacter?.()?.work || null,
      });
      if (sceneKey) return { ...selection, id: sceneKey };
    }
    return { ...selection, id: backgroundKey(selection.id) };
  };
  function syncBackground(options) {
    const next = shownBackground(storedBackground());
    if (appliedBackground?.id === next.id && appliedBackground?.time === next.time) return;
    appliedBackground = next;
    background.setSelection(next, options);
  }
  function applyLineScene(line) {
    if (demoMode) return;
    const scene = typeof line?.act?.scene === 'string' ? line.act.scene.trim() : '';
    if (!scene) return;
    const stored = storedBackground();
    if (!isAutoBackgroundSelection(stored.id)) return;
    if (!backgroundsLoaded) {
      pendingSceneBackground = scene;
      return;
    }
    const sceneKey = resolveSceneBackgroundKey(scene, {
      list: backgrounds,
      work: deps.getCharacter?.()?.work || null,
    });
    if (!sceneKey) return;
    pendingSceneBackground = null;
    activeSceneBackground = sceneKey;
    syncBackground();
  }
  const bgPanel = createBgPanel(stage.overlay, {
    getList: () => backgrounds,
    getWorks: () => works,
    getWork: () => deps.getCharacter?.()?.work || null,
    getSelection: storedBackground,
    saveSettings: patch => {
      if (patch && Object.prototype.hasOwnProperty.call(patch, 'advBackground')) {
        const prev = storedBackground();
        const sameId = patch.advBackground === prev.id;
        const sameTime = patch.advBgTime === undefined || patch.advBgTime === prev.time;
        if (!sameId || sameTime) {
          activeSceneBackground = null;
          pendingSceneBackground = null;
          turnStartSceneBackground = null;
        }
      }
      deps.saveSettings?.(patch);
      // main.js sends no session update for its own save, so reread it: reopening the panel
      // or picking a time must start from this choice, not the one loaded at mount.
      update();
    },
    onPreview: selection => {
      appliedBackground = shownBackground(selection);
      background.setSelection(appliedBackground);
    },
    onOpen: () => {
      deps.cancelMic?.();
      player.suspend('background');
      stopStageReplay();
      sprite.suspend();
      textbox.completeReveal();
      textbox.glyph(false);
      stage.textbox.inert = true;
      stage.quickmenu.inert = true;
      tools.inert = true;
      syncControls();
    },
    onClose: () => {
      const panelOpen = Boolean(drawer || backlog || configPanel?.isOpen);
      stage.textbox.inert = panelOpen;
      stage.quickmenu.inert = panelOpen;
      tools.inert = panelOpen;
      player.resume('background');
      if (!panelOpen && !externalOverlay) restoreSprite();
      syncControls();
    },
    documentObj: doc,
  });
  let bgPanelOpenToken = 0;
  function openBgPanel() {
    closeDrawer();
    closeLog();
    if (configPanel?.isOpen) configPanel.close({ revert: true });
    const token = ++bgPanelOpenToken;
    // The panel's thumbnails are built from the list, so renew expiring URLs first.
    const renewal = renewBackgroundsIfExpiring();
    if (renewal) renewal.then(() => {
      if (destroyed || token !== bgPanelOpenToken) return;
      if (stage.stage.classList.contains('is-home') || drawer || backlog || externalOverlay || configPanel?.isOpen) return;
      bgPanel.open();
    });
    else bgPanel.open();
  }
  function closeBgPanel() {
    ++bgPanelOpenToken;
    if (bgPanel?.isOpen) bgPanel.close();
  }
  async function loadBackgrounds({ keepOnError = false } = {}) {
    let list = [];
    let workList = [];
    try {
      const data = await (deps.fetchBackgrounds || (() => requestJson('/api/backgrounds')))();
      list = Array.isArray(data?.backgrounds) ? data.backgrounds : [];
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
    if (!demoMode && pendingSceneBackground && settings && isAutoBackgroundSelection(storedBackground().id)) {
      const pendingKey = resolveSceneBackgroundKey(pendingSceneBackground, {
        list: backgrounds,
        work: deps.getCharacter?.()?.work || null,
      });
      if (pendingKey) activeSceneBackground = pendingKey;
      pendingSceneBackground = null;
    }
    backgroundsExpireAt = earliestExpiry(list.flatMap(item =>
      item?.variants && typeof item.variants === 'object' ? Object.values(item.variants) : []));
    background.setList(list);
    // Auto resolves against the list, so re-check once it arrives.
    if (settings) syncBackground();
    if (bgPanel?.isOpen) bgPanel.refresh();
  }
  // Background image URLs are signed for about 12 hours. Check the wall clock when
  // they are about to be used (a timer would not run while the computer sleeps),
  // and read the list again if they expire within a minute.
  let backgroundsExpireAt = 0;
  /** @type {Promise<void> | null} */
  let backgroundRenewal = null;
  function renewBackgroundsIfExpiring() {
    if (backgroundRenewal) return backgroundRenewal;
    if (destroyed || !backgroundsExpireAt) return null;
    if ((deps.wallNow?.() ?? Date.now()) < backgroundsExpireAt * 1000 - 60000) return null;
    backgroundRenewal = loadBackgrounds({ keepOnError: true }).finally(() => { backgroundRenewal = null; });
    return backgroundRenewal;
  }
  listen(doc, 'visibilitychange', () => { if (doc.visibilityState === 'visible') renewBackgroundsIfExpiring(); });

  // Once art from the current portrait manifest shows, a later expiry may renew it again.
  function applySprite(state, options, revision = modelRevision) {
    return sprite.apply(state, options).then(result => {
      if (!result.stale && !result.error && revision > 0 && revision === portraitRevision) {
        refreshAttempted = false;
        // One face that failed to load must not keep the notice over sprites that paint again.
        if (status.textContent === ART_DECODE_NOTICE) status.hidden = true;
      }
      return result;
    });
  }
  // A line that never reaches the stage still moves the pose the server carries into
  // the next reply; the shown face stays.
  function carryPose(line) {
    const pose = line?.act?.pose;
    if (!pose || !model || !resolved) return;
    const next = resolveSpriteState(model, resolved, { emotion: line.emotion, act: {
      face: resolved.state.face, pose, blush: resolved.state.blush, fx: null,
    } }, { costume: resolved.state.outfit, affectionLevel });
    if (next) resolved = next;
  }
  /** @param {any} [line] @param {Record<string, any>} [options] */
  function paint(line = currentLine || { emotion: 'gentle', act: {} }, options = {}) {
    if (!line || !model) return;
    const revision = modelRevision;
    const { redress = false, reseedPose = false, ...applyOptions } = options;
    const costume = options.costume !== undefined ? options.costume : (settings.advOutfit || model.defaultCostume);
    // A reload or session switch starts from the pose the server still carries.
    const reseed = !resolved || Boolean(reseedPose);
    const pose = reseed ? storedPose(deps.getSession()?.messages) : null;
    if (reseed) seededPose = pose;
    // An outfit change dresses the shown face again; it never acts the line again.
    const intent = redress && resolved && !reseed ? { ...line, act: {
      face: resolved.state.face, pose: resolved.state.pose, blush: resolved.state.blush || line.act?.blush,
    } } : line;
    const next = resolveSpriteState(model, reseed ? null : resolved, intent, { costume, affectionLevel, pose });
    if (pendingOutfit && pendingOutfit !== next?.state.outfit) {
      spriteTransition.abort(); pendingOutfit = null;
    }
    const changed = resolved && next && resolved.state.outfit !== next.state.outfit;
    const apply = () => {
      pendingOutfit = null;
      resolved = next;
      if (resolved) return applySprite(resolved, {
        ...applyOptions, reducedMotion, skipping: player.skip,
        motion: redress ? null : line.act?.motion || null,
      }, revision);
    };
    if (changed) { pendingOutfit = next.state.outfit; return spriteTransition.change(apply); }
    return apply();
  }
  function preloadNextLine() {
    if (!model || !currentLine) return;
    const next = turnLines.filter(line => line.index > currentLine.index)
      .sort((a, b) => a.index - b.index)[0];
    if (!next) return;
    const preview = resolveSpriteState(model, resolved, next, { costume: settings.advOutfit || model.defaultCostume, affectionLevel });
    sprite.preloadState(preview);
  }
  function restoreSprite() {
    if (!resolved || !currentLine || ['input', 'error', 'idle'].includes(player.state)) return;
    // Resume the already resolved face. Overlay and OS changes never act again.
    applySprite({ ...resolved, state: { ...resolved.state, fx: null } }, { reducedMotion, skipping: player.skip });
  }
  function animationOptions(values) {
    return { advBlink: values.advBlink !== false, advLipSync: values.advLipSync !== false };
  }
  function syncControls() {
    if (!player.skip) temporarySkip = false;
    textbox.setCanSend(canSendNow(), { voicePending: isVoiceTailNow() });
    const input = player.state === 'input' || player.state === 'error';
    const overlayActive = Boolean(drawer || backlog || externalOverlay || configPanel?.isOpen || bgPanel?.isOpen);
    const voiceOn = Boolean(deps.voiceEnabled?.());
    for (const name of ['auto', 'skip', 'replay_voice', 'hide']) quickMenu.setEnabled(name, !input && !overlayActive && (name !== 'replay_voice' || voiceOn));
    quickMenu.setToggle('auto', player.auto); quickMenu.setToggle('skip', player.skip);
    voiceModeButton.setAttribute('aria-pressed', String(voiceOn));
    voiceModeButton.textContent = voiceOn ? '语音：开' : '语音：关';
    voiceModeButton.setAttribute('aria-label', voiceOn ? '语音已开启，点击关闭' : '语音已关闭，点击开启');
    voiceModeButton.title = voiceOn ? '语音已开启，点击关闭自动播放语音回复' : '语音已关闭，点击重新开启语音回复';
    quickMenu.setHidden(player.hidden); textbox.setHidden(player.hidden);
    tools.hidden = player.hidden;
    stage.stage.classList.toggle('is-window-hidden', player.hidden);
    stage.stage.classList.toggle('reduced-motion', reducedMotion);
    quickMenu.setModelStatus(deps.getModelStatus?.() || { label: '对话模型', state: controller.busy ? 'busy' : 'ok' });
    // Embedded in the settings center, the dialog owns focus; pulling it back would yank the user off its tabs and buttons.
    if (configPanel?.isOpen && !deps.readingSettingsContainer && !configPanel.element.contains(doc.activeElement)) {
      configPanel.focusFirstControl?.();
    }
  }
  function restore(node) {
    const position = moved.get(node);
    if (!position) return;
    position.parent.insertBefore(node, position.next?.parentNode === position.parent ? position.next : null);
    node.inert = position.inert;
    moved.delete(node);
  }
  function closeDrawer() {
    if (!drawer) return;
    const node = drawer.node;
    restore(node); drawer.element.remove(); drawer = null;
    stage.textbox.inert = false; stage.quickmenu.inert = false; tools.inert = false;
    player.resume('overlay');
    if (!externalOverlay && !backlog && !configPanel?.isOpen) restoreSprite();
    if (savedFocus?.isConnected) savedFocus.focus();
    syncControls();
  }
  function openDrawer(kind) {
    closeBgPanel();
    closeDrawer();
    closeLog();
    if (configPanel?.isOpen) configPanel.close({ revert: true });
    const node = dom.sidebar;
    if (!node?.parentNode) return;
    savedFocus = doc.activeElement;
    deps.cancelMic?.();
    player.suspend('overlay'); stopStageReplay(); deps.stopOtherVoice?.(); sprite.suspend(); textbox.completeReveal(); textbox.glyph(false);
    const element = doc.createElement('div'); element.className = `adv-drawer adv-drawer-${kind}`;
    element.setAttribute('role', 'dialog'); element.setAttribute('aria-modal', 'true');
    element.setAttribute('aria-label', '会话列表');
    const close = doc.createElement('button'); close.type = 'button'; close.textContent = '关闭';
    // Drawer nodes are disposed on close; don't retain their handlers in the app. The drawer is
    // gone once this runs, so a click left to bubble would reach the stage as an advance.
    close.onclick = event => { event.stopPropagation(); closeDrawer(); };
    moved.set(node, { parent: node.parentNode, next: node.nextSibling, inert: node.inert });
    element.appendChild(close); element.appendChild(node); node.inert = false;
    stage.overlay.appendChild(element); drawer = { element, node, kind };
    stage.textbox.inert = true; stage.quickmenu.inert = true; tools.inert = true;
    syncControls(); close.focus();
  }
  function computeBacklogRenderKey(session = deps.getSession?.(), character = deps.getCharacter?.()) {
    const recoveryVoice = deps.getRecoveryVoice?.();
    return [
      session?.id ?? '',
      settings.advPrimaryLanguage ?? '',
      settings.advSubtitleLanguage ?? '',
      settings.advPlayerName ?? '',
      character?.id ?? '',
      character?.name ?? '',
      deps.voiceEnabled?.() ? '1' : '0',
      recoveryVoice ? '1' : '0',
      recoveryVoice?.id ?? '',
      recoveryVoice?.name ?? '',
    ].map(value => {
      const part = String(value);
      return `${part.length}:${part}`;
    }).join('|');
  }
  function closeLog() {
    if (!backlog) return;
    backlog.destroy();
    backlog = null;
    backlogRenderKey = null;
    stage.textbox.inert = false; stage.quickmenu.inert = false; tools.inert = false;
    player.resume('overlay');
    if (!externalOverlay && !drawer) restoreSprite();
    if (savedFocus?.isConnected) savedFocus.focus();
    syncControls();
  }
  // A finished reply stores new line objects. Repair writes those, while this
  // turn's stage line and the player's audio table still hold the earlier ones.
  function adoptRepairedLineAudio(messageId, lineIndex, audio) {
    const sameTurn = messageId === turnId || messageId === storedTurnId
      || (liveMessage != null && messageId === liveMessage.id);
    if (!sameTurn || !audio || !Number.isInteger(lineIndex) || turnId == null) return;
    const stageLine = turnLines.find(line => line.index === lineIndex);
    if (stageLine) stageLine.audio = audio;
    if (currentLine?.index === lineIndex) currentLine.audio = audio;
    player.setLineAudio(turnId, lineIndex, audio);
  }
  const regenerateLineAudio = deps.regenerateLineAudio && (async request => {
    const result = await deps.regenerateLineAudio(request);
    adoptRepairedLineAudio(request.messageId, request.lineIndex, result.audio);
    return result;
  });
  function openLog() {
    closeBgPanel();
    closeDrawer();
    closeLog();
    if (configPanel?.isOpen) configPanel.close({ revert: true });
    savedFocus = doc.activeElement;
    temporarySkip = false;
    player.setSkip(false);
    player.suspend('overlay');
    deps.cancelMic?.();
    const stoppedReplay = stopStageReplay({ fadeMs: 0 });
    deps.stopOtherVoice?.();
    if (!stoppedReplay) audio.stopLine?.({ fadeMs: 0 });
    sprite.suspend();
    textbox.glyph(false);
    backlog = createBacklog(stage.overlay, {
      controller,
      audio,
      clock,
      getSession: () => deps.getSession?.(),
      getLiveMessage: () => liveMessage,
      getSettings: () => settings,
      getCharacter: () => deps.getCharacter?.(),
      getHiddenFrom: () => (turnId && player.isPresenting()
        ? { messageIds: [turnId, storedTurnId].filter(Boolean), after: currentLine?.index ?? -1 } : null),
      voiceEnabled: () => Boolean(deps.voiceEnabled?.()),
      loadOlderHistory: session => (deps.loadOlderHistory || deps.loadOlderSessionHistory)?.(session),
      playUserVoice: (msg, ctl) => (deps.playUserVoice || deps.playVoice)?.(msg, ctl),
      stopOtherVoice: () => deps.stopOtherVoice?.(),
      regenerateLineAudio,
      getRecoveryVoice: () => deps.getRecoveryVoice?.(),
      onChooseVoice: () => { closeLog(); deps.onSettings?.(); },
      wallNow: () => deps.wallNow?.() ?? Date.now(),
      onSettings: openErrorSettings,
      onClose: closeLog,
    });
    backlogRenderKey = computeBacklogRenderKey();
    stage.textbox.inert = true; stage.quickmenu.inert = true; tools.inert = true;
    syncControls();
  }
  function action(name) {
    if (destroyed) return;
    switch (name) {
      case 'advance':
        stopStageReplay(); flushRelayout();
        // Advancing the stage closes an input box opened over the line before any typing.
        // A line that reached the stage under the box is shown first, not skipped.
        if (player.isPresenting() && player.state !== 'suspended' && textbox.releaseInput()) break;
        player.advance(); break;
      case 'toggle_auto':
      case 'auto':
        if (!player.hidden && (stageReplaying || !['input', 'error', 'suspended'].includes(player.state))) {
          const next = !player.auto;
          if (next) textbox.releaseInput();
          player.setAuto(next);
        }
        break;
      case 'toggle_skip':
      case 'skip':
        if (player.hidden) break;
        stopStageReplay();
        if (!['input', 'error', 'suspended'].includes(player.state)) {
          temporarySkip = false;
          const next = !player.skip;
          if (next) textbox.releaseInput();
          player.setSkip(next);
          if (next) sprite.suspend();
          else restoreSprite();
        }
        break;
      case 'skip-hold-start':
        if (player.hidden) break;
        stopStageReplay();
        if (!['input', 'error', 'suspended'].includes(player.state) && !player.skip) {
          temporarySkip = true;
          textbox.releaseInput();
          player.setSkip(true);
          sprite.suspend();
        }
        break;
      case 'skip-hold-end':
        if (temporarySkip) {
          temporarySkip = false;
          if (player.skip) {
            player.setSkip(false);
            restoreSprite();
          }
        }
        break;
      case 'toggle_hide':
      case 'hide':
        if (player.hidden) unhide();
        // Hiding pauses AUTO and the next line, but a voice already playing (or replaying) finishes.
        else {
          player.hide(); sprite.suspend();
          // The hidden layers drop focus to the page body, where Enter, H and Esc never
          // reach the stage's shortcuts, so a keyboard player could not bring the window back.
          const focused = doc.activeElement;
          if ([stage.textbox, stage.quickmenu, tools].some(layer => layer.contains(focused))) stage.stage.focus?.({ preventScroll: true });
        }
        break;
      case 'unhide': unhide(); break;
      case 'log': openLog(); break;
      case 'background': if (!demoMode) openBgPanel(); break;
      case 'sessions': if (!demoMode) openDrawer('sessions'); break;
      case 'close_overlay':
        ++bgPanelOpenToken;
        if (backlog) closeLog();
        else if (configPanel?.isOpen) configPanel.close({ revert: true });
        else if (bgPanel?.isOpen) bgPanel.close();
        else if (drawer) closeDrawer();
        else deps.closeOverlay?.();
        break;
      case 'settings':
      case 'config':
        if (demoMode) break;
        if (deps.onOpenSettings) {
          closeBgPanel(); closeLog(); closeDrawer();
          configPanel.close({ revert: true });
          deps.onOpenSettings();
          break;
        }
        // A standalone stage can still host its local experience editor.
      case 'reading_settings':
        if (demoMode) break;
        closeBgPanel();
        closeLog();
        if (deps.onOpenReadingSettings) deps.onOpenReadingSettings();
        else configPanel.open();
        break;
      case 'home': if (!demoMode) deps.onHome?.(); break;
      case 'demo_replay': demoMode?.onReplay?.(); break;
      case 'demo_exit': demoMode?.onExit?.(); break;
      case 'model_status': if (!demoMode) deps.onModelSettings?.(); break;
      case 'swap_languages':
        // Only swap while presenting a visible line; hidden, input, error and their suspended states have no line on stage.
        if (!player.isPresenting() || player.hidden) break;
        textbox.swapLanguages(); break;
      case 'new_session': if (!demoMode) deps.onNewSession?.(); break;
      case 'stop':
        if (demoMode) {
          demoMode.onExit?.();
          break;
        }
        ++bgPanelOpenToken;
        stopStageReplay();
        controller.stop();
        if (player.isPresenting()) player.beginPlayerEdit();
        break;
      case 'input':
        if (demoMode) break;
        // AUTO or SKIP would advance to the next line and hide the box the player just opened.
        // Lines stay queued; they are only dropped once the player actually starts typing.
        temporarySkip = false;
        if (player.skip) { player.setSkip(false); restoreSprite(); }
        player.setAuto(false);
        textbox.prepareInput({ canSend: canSendNow(), voicePending: isVoiceTailNow() });
        syncControls();
        break;
      case 'voice_mode': deps.toggleVoice?.(); if (!deps.voiceEnabled?.()) stopStageReplay(); backlog?.stopReplay(); update(); break;
      case 'replay_voice': {
        const line = currentLine;
        const overlayActive = Boolean(drawer || backlog || externalOverlay || configPanel?.isOpen || bgPanel?.isOpen);
        // Later lines may still be streaming: replay only a voice that has fully arrived, on a line still on screen.
        if (line?.audio?.chunks?.length && line.audio.status !== 'pending' && deps.voiceEnabled?.() && !player.hidden && !overlayActive
          && !['input', 'error', 'waiting_line', 'waiting_audio'].includes(player.state)) {
          textbox.releaseInput();
          const key = turnId, token = ++replayToken;
          stageReplaying = true;
          player.replay();
          voice.play(line.index, line.audio.chunks).then(result => {
            if (!destroyed && key === turnId && token === replayToken) {
              stageReplaying = false;
              // Only an ended or interrupted line has played any of its sound.
              player.resume('replay', { ended: result === 'ended', silent: result !== 'ended' && result !== 'interrupted' });
              syncControls();
            }
          });
        }
        break;
      }
    }
    syncControls();
  }
  function unhide() {
    // Show the window before laying out: hidden (display: none) it measures 0 wide.
    textbox.setHidden(false);
    player.unhide();
    flushRelayout();
    restoreSprite();
  }
  const shortcuts = createShortcuts(stage.stage, {
    clock,
    getContext: () => ({ stage: stage.stage, hidden: player.hidden,
      overlayOpen: Boolean(stage.stage.classList.contains('is-home') || drawer || backlog || externalOverlay || configPanel?.isOpen || bgPanel?.isOpen),
      subtitleNone: settings.advSubtitleLanguage === 'none',
      playerInput: player.state === 'input',
      composing: textbox.composing }),
    onAction: action,
  });
  const unlockAudio = () => {
    if (audio?.isPaused || audio?.ctx?.state === 'running') return;
    try {
      const ctx = audio?.ensureContext?.({ resumeIfSuspended: false }) ?? audio?.ctx;
      if (ctx && ctx.state !== 'running') ctx.resume?.()?.catch?.(() => {});
    } catch (_) {}
  };
  listen(stage.stage, 'pointerdown', unlockAudio);
  listen(stage.stage, 'keydown', unlockAudio);
  listen(stage.stage, 'touchend', unlockAudio, { capture: true, passive: true });
  listen(stage.stage, 'click', unlockAudio, { capture: true, passive: true });
  // Trap focus in the temporary drawer, including its existing playback controls.
  listen(stage.stage, 'keydown', event => {
    if (!drawer || event.key !== 'Tab') return;
    const nodes = [...drawer.element.querySelectorAll('button, input, select, textarea, [tabindex]')]
      .filter(node => !node.disabled && node.tabIndex >= 0);
    const first = nodes[0], last = nodes.at(-1);
    if (first && (!drawer.element.contains(doc.activeElement) ||
      (event.shiftKey && doc.activeElement === first) || (!event.shiftKey && doc.activeElement === last))) {
      event.preventDefault(); (event.shiftKey ? last : first).focus();
    }
  });
  listen(dom.sidebar, 'click', event => {
    if (event.target.closest?.('.session-item, #sidebarClose, #newChatBtn')) { event.stopPropagation(); closeDrawer(); }
  });
  listen(status, 'click', event => {
    event.stopPropagation();
    // No character chosen yet: the button leads to 角色与会话 rather than re-running the same check.
    if (!deps.getCharacter?.()?.id) { deps.onSettings?.(); return; }
    refreshAttempted = false; loadPortrait(true);
  });
  const motionChange = event => {
    reducedMotion = Boolean(event.matches);
    if (reducedMotion) spriteTransition.cancel();
    player.setSettings({ reducedMotion });
    // Blink and lip sync stop or resume at once, in either direction.
    sprite.setAnimationOptions({ reducedMotion });
    if (reducedMotion) {
      sprite.suspend();
      restoreSprite();
    }
    syncControls();
  };
  if (mql?.addEventListener) { mql.addEventListener('change', motionChange); disposers.push(() => mql.removeEventListener('change', motionChange)); }
  else if (mql?.addListener) { mql.addListener(motionChange); disposers.push(() => mql.removeListener(motionChange)); }
  function setOverlay(open) {
    externalOverlay = open;
    if (open) { ++bgPanelOpenToken; deps.cancelMic?.(); player.suspend('dialog'); stopStageReplay(); sprite.suspend(); textbox.completeReveal(); textbox.glyph(false); }
    else { player.resume('dialog'); if (!drawer && !backlog && !configPanel?.isOpen && !bgPanel?.isOpen) restoreSprite(); }
    syncControls();
  }
  if (deps.subscribeOverlay) disposers.push(deps.subscribeOverlay(setOverlay));
  async function loadPortrait(refresh = false) {
    const revision = ++portraitRevision;
    portraitRequest?.abort(); portraitRequest = new AbortController();
    if (refreshTimer !== null) { clock.clearTimeout(refreshTimer); refreshTimer = null; }
    const character = deps.getCharacter?.();
    if (!character?.id || !deps.loadPortrait) {
      ++affectionRevision; affectionRequest?.abort(); affectionRequest = null; affectionLevel = 1;
      model = null; modelRevision = 0; sprite.setModel(null); status.hidden = false;
      status.textContent = character?.id ? '此角色暂无立绘' : '还没有选角色，点这里选择';
      if (configPanel?.isOpen) configPanel.refreshCostumes();
      return;
    }
    if (!refresh) {
      // Read the saved level beside the art; a slow or failed read never holds the portrait back.
      const affRevision = ++affectionRevision;
      affectionRequest?.abort(); affectionRequest = new AbortController();
      const affSignal = affectionRequest.signal;
      affectionLevel = 1;
      Promise.resolve().then(() => deps.loadAffection?.(character.id, { signal: affSignal })).then(level => {
        if (destroyed || affRevision !== affectionRevision) return;
        const nextLevel = validAffectionLevel(level) ?? 1;
        if (nextLevel === affectionLevel) return;
        affectionLevel = nextLevel;
        if (model && resolved && currentLine?.act?.blush == null) {
          const next = resolveSpriteState(model, resolved, {
            emotion: currentLine?.emotion || 'gentle',
            act: { face: resolved.state.face, pose: resolved.state.pose, fx: null },
          }, { costume: resolved.state.outfit, affectionLevel });
          if (next && next.state.blush !== resolved.state.blush) {
            resolved = next;
            applySprite(resolved, { reducedMotion, skipping: player.skip });
          }
        }
        preloadNextLine();
      }, () => {});
    }
    try {
      let painted;
      const payload = await deps.loadPortrait(character.id, { signal: portraitRequest.signal, refresh });
      if (destroyed || revision !== portraitRevision) return;
      const nextModel = normalizePortrait(payload);
      if (!nextModel && refresh && model) throw new Error('立绘刷新失败');
      const previous = resolved;
      model = nextModel; modelRevision = model ? revision : 0; resolved = null; sprite.setModel(model, { preserveCurrent: refresh });
      if (configPanel?.isOpen) configPanel.refreshCostumes();
      status.hidden = Boolean(model); status.textContent = model ? '' : '此角色暂无立绘';
      if (model && refresh && previous) {
        // Renewal changes signed URLs, not the current facial choice or acting.
        resolved = resolveSpriteState(model, previous, { emotion: currentLine?.emotion || 'gentle', act: {
          face: previous.state.face, blush: previous.state.blush, fx: null,
        } }, { costume: previous.state.outfit });
        if (resolved) applySprite(resolved, { reducedMotion, skipping: true }, revision);
      } else if (model) {
        painted = paint();
        preloadNextLine();
      }
      // Signed image URLs are transient; renew once, a minute before expiry.
      const spriteFiles = Object.values(model?.sprites || {}).flatMap(faces =>
        faces && typeof faces === 'object' ? Object.values(faces) : []
      );
      const layerFiles = Object.values(model?.layers || {});
      const minExpiry = earliestExpiry([...spriteFiles, ...layerFiles].map(item => item?.file));
      if (minExpiry > 0) {
        const delay = Math.max(1000, minExpiry * 1000 - (deps.wallNow?.() ?? Date.now()) - 60000);
        refreshTimer = clock.setTimeout(() => { refreshTimer = null; loadPortrait(true); }, delay);
      }
      await painted;
    } catch (error) {
      if (destroyed || revision !== portraitRevision || error.name === 'AbortError') return;
      status.hidden = false; status.textContent = '立绘暂时无法加载，点击重试';
    }
  }
  function update() {
    if (destroyed) return;
    const nextVoiceEnabled = Boolean(deps.voiceEnabled?.());
    if (lastVoiceEnabled && !nextVoiceEnabled) stopStageReplay();
    lastVoiceEnabled = nextVoiceEnabled;
    const session = deps.getSession();
    const nextSettings = pickSettings(session?.settings, DEFAULT_SESSION_SETTINGS);
    const switched = sessionId !== session?.id;
    const mounted = sessionId !== undefined;
    const character = deps.getCharacter?.();
    const changedCharacter = switched || characterKey !== character?.id;
    const changedBinding = switched || boundProfileId !== nextSettings.voiceProfileId;
    const changedOutfit = outfit !== nextSettings.advOutfit;
    const changedLanguage = settings.advPrimaryLanguage !== nextSettings.advPrimaryLanguage || settings.advSubtitleLanguage !== nextSettings.advSubtitleLanguage;
    settings = nextSettings;
    if (switched || changedCharacter || !isAutoBackgroundSelection(nextSettings.advBackground)) {
      activeSceneBackground = null;
      pendingSceneBackground = null;
      turnStartSceneBackground = null;
    }
    if (switched) {
      // The new chat's character enters at a fresh spot; the one leaving fades out where it stands (see swap).
      staging.enter();
      if (sessionId !== undefined) drafts.set(sessionId, textbox.draft);
      if (configPanel?.isOpen) configPanel.close({ revert: true });
      closeBgPanel();
      closeDrawer(); closeLog(); resetInput(); turnId = null; currentLine = null; failedUser = null;
      textbox.clearAnnouncement();
      textbox.setDraft(drafts.get(session?.id) || '');
    }
    sessionId = session?.id; characterKey = character?.id; boundProfileId = nextSettings.voiceProfileId; outfit = settings.advOutfit;
    player.setSettings(playerSettings());
    sprite.setAnimationOptions(animationOptions(shown()));
    // Another session's artwork must not outlive a failed load of this session's.
    syncBackground({ keepOnError: !switched });
    if (changedCharacter) {
      seededPose = undefined;
      pendingOutfit = null;
      // A character imported after the list loaded can bring its own work's backgrounds.
      if (mounted && character?.work && !works.some(entry => entry?.id === character.work)) loadBackgrounds();
      if (!switched) {
        const presentingTurn = turnId !== null && player.state !== 'input' && player.state !== 'error';
        if (!changedBinding && (controller.busy || presentingTurn)) {
          if (presentingTurn) {
            textbox.setSpeaker({ name: character?.name || '角色', mode: 'character' });
          }
        } else {
          controller.stop();
          const idle = resetInput(); turnId = null; currentLine = null;
          if (/^VOICE_PROFILE_/.test(failedUser?.failed?.code || '')
            && controller.canRetry(failedUser) && !textbox.draft.trim()) {
            player.settle(idle, { kind: 'error', error: {
              message: '已重新选择角色音色，可以重新发送上一条问题。', code: 'VOICE_PROFILE_CHANGED',
            } });
            idleErrorShown = true;
          } else {
            failedUser = null;
          }
        }
      }
      const swap = () => {
        // Moved only once the old art has faded: an instant move first would snap it across the stage.
        sprite.setStaging(staging.current(), { instant: true });
        model = null; modelRevision = 0; resolved = null; sprite.setModel(null); refreshAttempted = false;
        return loadPortrait();
      };
      if (mounted) spriteTransition.change(swap);
      else swap();
    } else {
      // Session history can arrive asynchronously after the first paint.
      const canReseedPose = !turnId && !currentLine && Boolean(model && resolved) && seededPose !== undefined;
      const nextStoredPose = canReseedPose ? storedPose(session?.messages) : seededPose;
      const reseedPose = canReseedPose && nextStoredPose !== seededPose;
      if (changedOutfit && (pendingOutfit || resolved?.state.outfit) !== (settings.advOutfit || model?.defaultCostume)) {
        paint(undefined, { redress: true, reseedPose });
      } else if (reseedPose) {
        if (pendingOutfit) {
          paint(undefined, { redress: true, reseedPose: true, costume: pendingOutfit });
        } else {
          seededPose = nextStoredPose;
          const next = resolveSpriteState(model, null, { emotion: 'gentle', act: {} }, {
            costume: resolved.state.outfit, affectionLevel, pose: nextStoredPose,
          });
          if (next && next.state.pose !== resolved.state.pose) {
            resolved = next;
            applySprite(resolved, { reducedMotion, skipping: player.skip });
          }
        }
      }
    }
    syncUnansweredQuestion();
    if (changedLanguage && currentLine && player.isPresenting()) {
      if (player.hidden) {
        relayoutLine = currentLine;
      } else {
        // Reflow presentation only; no activate/live announcement/acting/voice replay.
        const pages = player.repaginate();
        textbox.reflow({ pageIndex: player.page, pages });
      }
    }
    textbox.refreshSettings();
    if (backlog) {
      const nextBacklogKey = computeBacklogRenderKey(session, character);
      if (nextBacklogKey !== backlogRenderKey || !backlog.rendersMessages(session?.messages)) {
        backlogRenderKey = nextBacklogKey;
        const top = backlog.listElement.scrollTop;
        backlog.renderAll();
        backlog.listElement.scrollTop = top;
      }
    }
    if (drawer || backlog) player.suspend('overlay');
    if (externalOverlay || configPanel?.isOpen) player.suspend('dialog');
    if (bgPanel?.isOpen) player.suspend('background');
    syncControls();
  }
  function resetInput() {
    deps.cancelMic?.();
    liveMessage = null;
    turnLines = [];
    player.reset();
    stopStageReplay({ fadeMs: 0 });
    const idle = Symbol('session input');
    idleTurn = idle;
    idleErrorShown = false;
    player.startTurn(idle); player.settle(idle, { ok: true });
    if (demoMode) textbox.clearDemoEnd();
    else textbox.enterInput({ canSend: canSendNow(), voicePending: isVoiceTailNow() });
    return idle;
  }
  // A question that got no reply stays open: offer 重新发送 again whenever the
  // stage comes back to its chat or async history loads it, unless the player
  // has started a new draft; clear a stale offer if sync reconciled the reply.
  function syncUnansweredQuestion() {
    if (turnId !== null || idleTurn === null) return;
    const last = deps.getSession?.()?.messages?.at(-1);
    const retryable = last?.role === 'user' && Boolean(last.failed) && Boolean(controller.canRetry(last));
    if (!retryable) {
      if (failedUser && last !== failedUser) {
        failedUser = null;
        if (idleErrorShown) {
          idleErrorShown = false;
          player.settle(idleTurn, { kind: 'cancelled' });
        }
      }
      return;
    }
    if (textbox.draft.trim()) {
      if (idleErrorShown) {
        idleErrorShown = false;
        failedUser = null;
        player.settle(idleTurn, { kind: 'cancelled' });
      }
      return;
    }
    if (last === failedUser) return;
    failedUser = last;
    idleErrorShown = true;
    const failed = typeof last.failed === 'string' ? { error: last.failed } : last.failed;
    player.settle(idleTurn, { kind: 'error', error: { message: failed.error || '回复失败', code: failed.code } });
  }
  disposers.push(controller.on('turnstart', event => {
    update();
    if (event.originId !== sessionId) return;
    if (demoMode) {
      demoStarted = true;
      textbox.clearDemoEnd();
    }
    deps.cancelMic?.();
    liveMessage = { ...event.assistantMessage, lines: [...event.assistantMessage.lines || []] };
    turnLines = liveMessage.lines;
    failedUser = event.userMessage; turnId = event.assistantMessage.id; storedTurnId = null; currentLine = null;
    turnStartPose = resolved?.state.pose;
    turnStartSceneBackground = activeSceneBackground;
    idleTurn = null; idleErrorShown = false;
    turnSeq += 1;
    activeTurn = { turn_seq: turnSeq, startedAtMs: clock.now(), first_audio_play_ms: null, entry: null };
    textbox.releaseInput();
    if (!event.retryOf) textbox.setDraft('');
    textbox.clearError();
    textbox.setSpeaker({ name: deps.getCharacter?.()?.name || '角色', mode: 'character' });
    player.startTurn(turnId); stopStageReplay({ fadeMs: 0 });
    if (audio?.isPlaying) voice.stop({ fadeMs: 0 });
    syncControls();
    // Sending hides the input or removes the retry button that had focus. Focus
    // then falls to the page body, where Space, Enter and Esc never reach the
    // stage's shortcuts, so hand it to the stage unless an overlay holds it.
    const focused = doc.activeElement;
    if (!focused || focused === doc.body || !doc.body.contains(focused) || stage.textbox.contains(focused)) {
      stage.stage.focus?.({ preventScroll: true });
    }
    if (drawer || backlog) player.suspend('overlay');
    if (externalOverlay || configPanel?.isOpen) player.suspend('dialog');
    if (bgPanel?.isOpen) player.suspend('background');
  }));
  disposers.push(controller.on('text', () => { /* Legacy streaming text remains in controller/history. */ }));
  disposers.push(controller.on('line', event => {
    if (event.messageId === turnId && deps.getSession()?.id === sessionId) {
      let replacedDraft = false;
      if (liveMessage) {
        if (event.line.index === 0 && liveMessage.lines.length > 0) {
          liveMessage.lines.length = 0;
          currentLine = null;
          replacedDraft = true;
          // The server drops the draft's acting with its lines and starts the reply again
          // from the pose the turn began in; the draft's pose must not carry over either.
          if (model && resolved && turnStartPose && resolved.state.pose !== turnStartPose) {
            const next = resolveSpriteState(model, { ...resolved, state: { ...resolved.state, pose: turnStartPose } },
              { emotion: 'gentle', act: { face: resolved.state.face, blush: resolved.state.blush, fx: null } },
              { costume: resolved.state.outfit, affectionLevel });
            if (next) resolved = next;
          }
          if (!demoMode && isAutoBackgroundSelection(storedBackground().id) && activeSceneBackground !== turnStartSceneBackground) {
            activeSceneBackground = turnStartSceneBackground;
            pendingSceneBackground = null;
            syncBackground();
          }
        }
        const index = liveMessage.lines.findIndex(l => l.index === event.line.index);
        if (index < 0) liveMessage.lines.push(event.line);
        else liveMessage.lines[index] = event.line;
        liveMessage.lines.sort((a, b) => a.index - b.index);
      }
      player.pushLine(turnId, event.line);
      if (replacedDraft) stopStageReplay({ fadeMs: 0 });
      if (replacedDraft && backlog) backlog.renderAll();
      preloadNextLine();
    }
  }));
  disposers.push(controller.on('text_complete', event => {
    if (event.messageId === turnId && deps.getSession()?.id === sessionId) {
      player.textComplete(turnId);
      syncControls();
    }
  }));
  disposers.push(controller.on('line_audio', event => {
    if (event.messageId === turnId && deps.getSession()?.id === sessionId) player.setLineAudio(turnId, event.line, event);
  }));
  for (const kind of ['done', 'error', 'cancelled']) disposers.push(controller.on(kind, event => {
    if (event.originId !== sessionId || deps.getSession()?.id !== sessionId) return;
    if (kind === 'done') {
      // The turn's affection result is the level the next reply plays at. A failed
      // update reports a neutral level 1 with nothing earned; keep the known level then.
      const affection = event.meta?.affection;
      const level = validAffectionLevel(affection?.level);
      if (level !== null && !(level === 1 && !affection.score && !affection.points_earned)) {
        ++affectionRevision; affectionRequest?.abort(); affectionLevel = level;
      }
    }
    if (!turnId) { if (!demoMode) textbox.enterInput({ canSend: canSendNow(), voicePending: isVoiceTailNow() }); syncControls(); return; }
    storedTurnId = event.message?.id ?? null;
    const hasContent = msg => Boolean(msg?.content?.trim() || msg?.japanese?.trim() ||
      msg?.lines?.some(l => l.zh?.trim() || l.ja?.trim()));
    const isEmptyDone = kind === 'done' && !hasContent(event.message) && !hasContent(liveMessage);
    liveMessage = null;
    if (isEmptyDone) {
      if (failedUser && !failedUser.failed) {
        failedUser.failed = { error: '模型这次没有返回内容。请点「重新发送」再试；仍失败请检查「对话模型」设置。', code: 'empty_reply' };
      }
      player.settle(turnId, { kind: 'error', error: { message: '模型这次没有返回内容。请点「重新发送」再试；仍失败请检查「对话模型」设置。', code: 'empty_reply' } });
      syncControls();
      return;
    }
    if (kind === 'done' && activeTurn) {
      const telemetry = event.meta?.telemetry;
      if (telemetry) {
        const marks = telemetry.marks || telemetry;
        const entry = ensureActiveTurnEntry(activeTurn);
        const ttft = marks.llm_first_token ?? telemetry.t1_ttft_ms;
        const firstSentence = marks.first_sentence_parsed ?? telemetry.t2_first_sentence_ms;
        const firstTtsReady = marks.first_tts_ready ?? telemetry.t5_app_ttfa_ms;
        const queueWait = marks.first_tts_queue_wait_ms ?? telemetry.first_tts_queue_wait_ms;
        const ttsSynth = marks.first_tts_synth_ms ?? telemetry.first_tts_synth_ms;
        const ttsCached = typeof telemetry.first_tts_cached === 'boolean'
          ? telemetry.first_tts_cached
          : (typeof marks.first_tts_cached === 'boolean' ? marks.first_tts_cached : null);
        const total = telemetry.total_ms ?? event.meta.latencyMs;
        const roundMs = v => {
          const n = Number(v);
          return v != null && Number.isFinite(n) ? Math.max(0, Math.round(n)) : null;
        };
        if (ttft != null) entry.llm_first_token_ms = roundMs(ttft);
        if (firstSentence != null) entry.first_sentence_parsed_ms = roundMs(firstSentence);
        if (firstTtsReady != null) entry.first_tts_ready_ms = roundMs(firstTtsReady);
        if (queueWait != null) entry.first_tts_queue_wait_ms = roundMs(queueWait);
        if (ttsSynth != null) entry.first_tts_synth_ms = roundMs(ttsSynth);
        if (ttsCached !== null) entry.first_tts_cached = ttsCached;
        if (total != null) entry.total_ms = roundMs(total);
        syncTelemetryPerfSummary();
      }
    }
    // A reply cut short (最大生成长度, a dropped model connection, a content filter) keeps its
    // complete lines and their voice; the server holds the error until they are voiced. Let
    // the player read them out; the page's toast carries the message instead of the stage.
    const keepsReading = kind === 'error' && KEPT_LINES_ERRORS.has(event.kind)
      && event.message?.lines?.some(l => l.zh?.trim() || l.ja?.trim());
    // A stopped reply is saved with every line it had, read or not; the next reply starts
    // from the pose of its last line, so the stage does too.
    if (kind === 'cancelled') {
      const shownIndex = currentLine?.index ?? -1;
      for (const line of turnLines.filter(l => l.index > shownIndex).sort((a, b) => a.index - b.index)) carryPose(line);
    }
    player.settle(turnId, kind === 'done' || keepsReading ? { ok: true } : { kind, error: { message: event.error, code: event.code || event.kind } });
    if (kind !== 'done' && !keepsReading) stopStageReplay();
    syncControls();
  }));
  // A resize while an overlay or replay holds the player is applied once it resumes,
  // so the page laid out for the old window size does not stay on screen.
  let relayoutLine = null, activeState = player.state;
  let resizeRafId = null, resizeTrailing = false;
  const RELAYOUT_STATES = ['revealing', 'waiting_advance', 'waiting_audio'];
  function cancelResizeThrottle() {
    if (resizeRafId !== null) {
      cancelRaf(resizeRafId);
      resizeRafId = null;
    }
    resizeTrailing = false;
  }
  function relayout() {
    if (!currentLine || !RELAYOUT_STATES.includes(player.state)) return;
    // A hidden window measures 0 wide; lay the page out once it is shown again.
    if (player.hidden) { relayoutLine = currentLine; return; }
    relayoutLine = null;
    const wasRevealing = player.state === 'revealing';
    const pages = player.repaginate();
    textbox.reflow({ pageIndex: player.page, pages });
    if (wasRevealing) player.advance();
  }
  function flushRelayout() {
    const hasPendingTrailing = resizeTrailing;
    cancelResizeThrottle();
    if ((relayoutLine && relayoutLine === currentLine) || hasPendingTrailing) relayout();
  }
  function handleViewportResize() {
    if (destroyed) return;
    if (currentLine && player.state === 'suspended' && RELAYOUT_STATES.includes(activeState)) {
      relayoutLine = currentLine;
      return;
    }
    if (!currentLine || !RELAYOUT_STATES.includes(player.state)) return;
    if (player.hidden) {
      relayoutLine = currentLine;
      return;
    }
    if (resizeRafId !== null) {
      resizeTrailing = true;
      return;
    }
    relayout();
    resizeRafId = raf(() => {
      resizeRafId = null;
      if (destroyed) return;
      if (resizeTrailing) {
        resizeTrailing = false;
        handleViewportResize();
      }
    });
  }
  disposers.push(cancelResizeThrottle);
  disposers.push(player.on('state', syncControls));
  disposers.push(player.on('state', state => {
    if (state === 'suspended') return;
    if (state === 'input') idleErrorShown = false;
    activeState = state;
    if (!relayoutLine) return;
    // Let resume() finish restoring the line before the page is laid out again.
    if (relayoutLine === currentLine && RELAYOUT_STATES.includes(state)) queueMicrotask(flushRelayout);
    else relayoutLine = null;
  }));
  if (deps.subscribe) disposers.push(deps.subscribe(update));
  listen(deps.viewport || globalThis.window, 'resize', handleViewportResize);
  loadBackgrounds();
  update();
  syncTelemetryPerfSummary();
  return {
    update, player, textbox, sprite, stage, action, configPanel, background, bgPanel, closeDrawer,
    getRecentTurnTimelines: () => recentTurnTimelines.map(item => ({ ...item })),
    prepareHome() {
      configPanel.close({ revert: true }); closeBgPanel(); closeLog(); closeDrawer();
      renewBackgroundsIfExpiring();
      activeSceneBackground = null; pendingSceneBackground = null; turnStartSceneBackground = null;
      temporarySkip = false;
      resetInput(); ++replayToken; turnId = null; currentLine = null; failedUser = null;
      syncUnansweredQuestion();
      sprite.suspend(); syncControls();
    },
    backgroundUrl: (id, time, work) => {
      renewBackgroundsIfExpiring();
      return selectionUrl(backgrounds, { id: backgroundKey(id ?? '', work || null), time });
    },
    listBackgrounds: () => backgrounds.map(({ key, name, work }) => ({ key, name, work })),
    /**
     * A pack changed on disk (ids, or null when unknown): show its new art, outfits and backgrounds.
     * @param {Array<number|string> | null} [ids]
     */
    reloadCharacters(ids = null) {
      if (destroyed) return;
      loadBackgrounds({ keepOnError: true });
      if (characterKey && (!ids || ids.some(id => Number(id) === Number(characterKey)))) {
        refreshAttempted = false;
        loadPortrait();
      }
    },
    get backlog() { return backlog; },
    unmount() {
      if (destroyed) return;
      // Stop callbacks before resetting renderers or restoring borrowed nodes.
      for (const off of disposers.splice(0)) off?.();
      closeLog();
      closeDrawer();
      configPanel.destroy();
      bgPanel.destroy();
      background.destroy();
      spriteTransition.destroy();
      destroyed = true; ++portraitRevision; ++affectionRevision;
      portraitRequest?.abort(); affectionRequest?.abort();
      deps.cancelMic?.();
      if (refreshTimer !== null) clock.clearTimeout(refreshTimer);
      drafts.clear();
      shortcuts.destroy(); player.reset(); audio.stopLine({ fadeMs: 0 });
      sprite.destroy(); quickMenu.destroy(); textbox.destroy(); stage.destroy();
    },
  };
}
