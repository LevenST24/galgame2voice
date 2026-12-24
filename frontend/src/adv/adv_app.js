// @ts-check
import { createStage } from './stage.js';
import { createSpriteTransition } from './transitions.js';
import { createTextbox, SILENCE } from './textbox.js';
import { createDraftStore } from './draft_store.js';
import { createQuickMenu } from './quick_menu.js';
import { createShortcuts } from './shortcuts.js';
import { createLinePlayer } from './line_player.js';
import { createStaging } from './staging.js';
import { createSpriteView } from './sprite.js';
import { createBacklog } from './backlog.js';
import { createStageStar } from './stage_star.js';
import { lastCharacterLine, resolveHistoryHitLine } from './backlog_global_search.js';
import { collectTurnStageNotices, createStageNotice } from './stage_notice.js';
import { createChoiceOverlay } from './choice_overlay.js';
import { createScreenAwake } from './screen_awake.js';
import { createReplyIdeas } from './reply_ideas.js'; import { createGuestVisit, speakerOf } from './guest_visit.js';
import { createStageGuest } from './stage_guest.js';
import { createTimeSkip } from './time_skip.js'; import { createPlayerActions } from './player_actions.js';
import { createStageRedo } from './stage_redo.js';
import { createStoryOpening } from './story_opening.js';
import { createHandsFree } from './hands_free.js';
import { createIdleOpening } from './idle_opening.js';
import { createTabTitle } from './tab_title.js';
import { createConfigPanel } from './config_panel.js';
import { isAutoBackgroundSelection } from './background.js';
import { createBackgroundController, earliestExpiry } from './bg_controller.js';
import { createTurnTelemetryTracker, formatTurnTimelineEntry } from './turn_telemetry.js';
import { buildDemoEndActions, syncVoiceModeButton } from './shiori_chat.js';
import { createStageTools } from './stage_tools.js'; import { saveMoment } from './save_slots.js';
import { normalizePortrait, resolveSpriteState, storedPose } from '../sprite_state.js';
import { DEFAULT_SESSION_SETTINGS } from '../store.js';
import { pickSettings } from '../session_data.js';
import { requestJson } from '../request.js';
import { needsModelSettings, showToast } from '../ui.js';

// Errors the server sends only after the lines it kept are voiced (its truncation errors).
const KEPT_LINES_ERRORS = new Set(['stream_truncated_on_length', 'stream_incomplete', 'stream_truncated_content_filtered']);
const ART_DECODE_NOTICE = '立绘暂时无法显示，点击重试';

export { formatTurnTimelineEntry };

function validAffectionLevel(value) {
  return Number.isInteger(value) && value >= 1 && value <= 5 ? value : null;
}

/** Mount one disposable renderer. Controller remains the sole history writer.
 * dom: { root, sidebar? }
 * deps: { controller, audio, getSession, voiceEnabled, loadPortrait, loadAffection?, getCharacter,
 *   clock?, raf?, cancelRaf?, matchMedia?, subscribe?, subscribeOverlay?, ...actions }
 */
export function mountAdv(dom, deps) {
  const { controller, audio } = deps;
  const demoMode = deps.demoMode || null;
  let demoStarted = false;
  const doc = dom.root.ownerDocument || globalThis.document;
  const clock = deps.clock || {
    now: () => performance.now(), setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout: id => clearTimeout(id),
  };
  const { raf = fn => requestAnimationFrame(fn), cancelRaf = id => cancelAnimationFrame(id) } = deps;
  const stage = createStage(dom.root);
  const disposers = [];
  let destroyed = false, sessionId, characterKey, boundProfileId, outfit, turnId = null;
  /** @type {symbol | null} */
  let idleTurn = null;
  let idleErrorShown = false;
  let settings, model = null, resolved = null, currentLine = null, failedUser = null, liveMessage = null;
  // The controller stores a finished reply under a new id; LOG must still know it is this turn.
  let storedTurnId = null;
  let turnLines = [], pendingOutfit = null;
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
  const turnTelemetry = createTurnTelemetryTracker({ summaryEl: dom.gDashPerfSummary, onModelSettings: deps.onModelSettings });
  const moved = new Map();
  let replayToken = 0, stageReplaying = false;
  let lastVoiceEnabled = Boolean(deps.voiceEnabled?.());
  const listen = (el, type, fn, options) => {
    if (!el?.addEventListener) return;
    el.addEventListener(type, fn, options);
    disposers.push(() => el.removeEventListener(type, fn, options));
  };
  const drafts = createDraftStore({ current: () => [sessionId, textbox.draft], listen, page: deps.viewport, disabled: demoMode });
  const matchMedia = deps.matchMedia || (query => globalThis.matchMedia?.(query));
  const mql = matchMedia('(prefers-reduced-motion: reduce)');
  let reducedMotion = Boolean(mql?.matches);
  const spriteTransition = createSpriteTransition(stage.sprite, { reducedMotion: () => reducedMotion });
  /** @type {ReturnType<typeof createBackgroundController> | null} */
  let bgController = null;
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
  const canSendNow = () => controller.canSend ?? (!controller.busy || Boolean(player?.inVoiceTail));
  const isOverlayOpen = () => Boolean(stage.stage.classList.contains('is-home') || drawer || backlog || externalOverlay || configPanel?.isOpen || bgController?.isOpen);
  const stageStar = createStageStar({ getTurn: () => ({ sessionId, turnId }), onToast: showToast, onChange: () => textbox.syncStar(), savedLines: deps.logOptions?.savedLines });
  const openMic = () => {
    if (deps.onMic?.(textbox.inputElement, textbox.micButton) === false) return false;
    controller.prepare?.(); choiceOverlay.clear(); player.beginPlayerEdit(); stopStageReplay(); return true;
  };
  const textbox = createTextbox(stage.textbox, {
    star: demoMode ? undefined : stageStar, clock, matchMedia, getSettings: playerSettings,
    isOverlayOpen, getLastLine: () => (demoMode ? null : lastCharacterLine(deps.getSession?.()?.messages, deps.getCharacter?.()?.name)),
    getOpener: () => (demoMode || (deps.getSession?.()?.messages || []).some(m => m.role === 'user') ? '' : deps.getCharacter?.()?.name || ''),
    onAdvance: () => action('advance'),
    onSend: (text, voice, picture) => canSendNow() && (choiceOverlay.clear(), controller.send(text, voice, picture && { picture })),
    onNotice: message => showToast(message, 'info'), onIdeas: () => replyIdeas.ask(), onOpening: () => storyOpening.ask(), canRedo: () => !demoMode && stageRedo.can(), onRedo: () => stageRedo.ask(), canFollowOn: () => !deps.getSession()?.messages?.at(-1)?.failed,
    onMic: () => handsFree.pressed(openMic()),
    onAction: (actionName, data) => {
      if (actionName === 'player_edit') { controller.prepare?.(); deps.disarmMicAutoSend?.(); player.beginPlayerEdit(); stopStageReplay(); sprite.suspend(); syncControls(); }
      if (actionName === 'send') choiceOverlay.clear();
      if (actionName === 'swap_languages') {
        deps.saveSettings?.({ advPrimaryLanguage: data.primary, advSubtitleLanguage: data.subtitle });
        update();
      }
    },
  });
  const status = doc.createElement('button');
  status.type = 'button'; status.className = 'adv-art-status'; status.hidden = true;
  stage.stage.appendChild(status);
  const stageNotice = createStageNotice(stage.stage, { clock });
  const choiceOverlay = createChoiceOverlay(stage.stage, { onSelect: text => { if (!demoMode && canSendNow()) controller.send(text); } });
  const storyOpening = createStoryOpening({
    overlay: choiceOverlay, getSession: deps.getSession, onNotice: showToast, focusInput: () => textbox.inputElement?.focus(),
    save: advOpening => deps.saveSettings?.({ advOpening }, { confirm: true }),
    begin: () => { if (canSendNow()) controller.send(SILENCE, null); },
  });
  const timeSkip = createTimeSkip({ overlay: choiceOverlay, getSession: deps.getSession, onNotice: showToast, focusInput: () => textbox.inputElement?.focus(), send: text => { if (canSendNow()) controller.send(text); },
    setTime: advBgTime => deps.saveSettings?.({ advBgTime }, { confirm: true }), pass: caption => bgController?.passTime(caption, update) });
  const guestVisit = createGuestVisit({ overlay: choiceOverlay, getSession: deps.getSession, listCharacters: () => deps.listCharacters?.() || [], onNotice: showToast,
    save: advGuest => deps.saveSettings?.({ advGuest }, { confirm: true }), focusInput: () => textbox.inputElement?.focus(), send: text => { if (canSendNow()) controller.send(text); } });
  const stageRedo = createStageRedo({ overlay: choiceOverlay, controller, getSession: deps.getSession, focusInput: () => textbox.inputElement?.focus(), showSession: async id => { await deps.onJumpSession?.(id); stage.stage.focus?.({ preventScroll: true }); } });
  const replyIdeas = createReplyIdeas({ overlay: choiceOverlay, getSession: deps.getSession, onNotice: showToast, onAct: () => playerActions?.ask('face'), onSkip: timeSkip.ask, isFree: () => !demoMode && player.state === 'input' && !player.hidden && !historyPreviewPages && !stage.stage.classList.contains('is-home') && canSendNow() && !textbox.draft.trim() && !deps.isMicActive?.() });
  const spriteDeps = { documentObj: doc, ImageClass: deps.ImageClass || globalThis.Image, now: () => clock.now(), clock, raf, cancelRaf, random: deps.random };
  const sprite = createSpriteView({
    ...spriteDeps, spriteLayer: stage.sprite, fxLayer: stage.fx, faceSlot: textbox.faceSlot,
    onStatus: () => {
      if (destroyed) return;
      status.hidden = false; status.textContent = ART_DECODE_NOTICE;
      if (!refreshAttempted) { refreshAttempted = true; loadPortrait(true); }
    },
  });
  const stageGuest = createStageGuest({ layer: stage.sprite, host: sprite, view: spriteDeps, loadPortrait: deps.loadPortrait,
    isNarrow: () => Boolean(matchMedia('(orientation: portrait)')?.matches), onChange: () => sprite.setStaging(stageGuest.beside(staging.current()), { instant: reducedMotion }) });
  const voice = {
    supportsStartNotification: audio.supportsStartNotification === true,
    /**
     * @param {number} index
     * @param {any} chunks
     * @param {{ onStart?: () => void, replay?: boolean, by?: string }} [opts] A replay the player asked for is not the reply's first audio.
     */
    async play(index, chunks, { onStart, replay = false, by = currentLine?.act?.by } = {}) {
      deps.stopOtherVoice?.();
      const key = turnId;
      const sequence = ++voiceSequence;
      const turnForLine = replay ? null : turnTelemetry.activeTurnTimeline;
      const handleStart = (info) => {
        if (turnForLine) turnTelemetry.recordAudioStart(turnForLine, clock.now(), info);
        onStart?.();
      };
      textbox.setVoice({ active: true });
      const speaker = stageGuest.mouth(by), lipSync = speaker?.startLipSync({ audioPlayer: audio, characterVoice: true });
      let result;
      // playLine resumes a suspended context itself and gives up after a bounded wait.
      try { result = await audio.playLine(index, chunks, { msgId: key, onStart: handleStart }); }
      catch { result = 'failed'; }
      if (!destroyed && key === turnId && sequence === voiceSequence) textbox.setVoice({ active: false });
      // A later line may own the mouth by now; this line's token cannot stop it.
      speaker?.stopLipSync(lipSync);
      return result;
    },
    stop(options) { ++voiceSequence; audio.stopLine(destroyed ? { fadeMs: 0 } : options); textbox.setVoice({ active: false }); sprite.stopLipSync(); stageGuest.stopLipSync(); },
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
      bgController?.applyLineScene(line, options);
      if (line.role === 'user') { // 「重温」 shows the player's own words too
        textbox.setSpeaker({ name: '', mode: 'player' }); textbox.showPicture(line.picture); textbox.activate(line, options);
        sprite.listen(line.zh, { reducedMotion }); return;
      }
      if (line.act?.aside) { // 旁白: nobody speaks, and the character stays as they are
        textbox.setSpeaker({ name: '', mode: 'narration' }); textbox.activate(line, options); preloadNextLine(); return;
      }
      stageGuest.show(line, { reducedMotion, skipping: player.skip });
      if (line.act?.by) { // 「请人来」: the guest speaks, and the character listens as they are
        textbox.setSpeaker({ name: line.act.by, mode: 'character' }); textbox.activate(line, options); preloadNextLine(); return;
      }
      sprite.setStaging(stageGuest.beside(staging.next({ move: line.act?.move, emotion: line.emotion })), { instant: reducedMotion || player.skip });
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
          actions: buildDemoEndActions(demoMode),
        });
        return;
      }
      textbox.enterInput(options); sprite.suspend(); stageGuest.show(null);
      choiceOverlay.flush(!demoMode && !textbox.draft.trim()); replyIdeas.offer();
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
  const { tools, voiceModeButton } = createStageTools({ doc, stage: stage.stage, action, demoMode, home: Boolean(deps.onHome), listen });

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
      const panelOpen = Boolean(drawer || backlog || bgController?.isOpen);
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

  const restoreStoryScene = () => { if (!turnId && !currentLine) bgController?.restoreStoryScene(); }; // a turn's stored lines may be unspoken
  bgController = createBackgroundController({
    layer: stage.background,
    overlay: stage.overlay,
    doc,
    matchMedia,
    ImageClass: deps.ImageClass || globalThis.Image,
    demoMode,
    getSettings: () => settings,
    getCharacter: () => deps.getCharacter?.(),
    fetchBackgrounds: deps.fetchBackgrounds || (() => requestJson('/api/backgrounds')),
    saveSettings: (patch) => deps.saveSettings?.(patch),
    getMessages: () => deps.getSession()?.messages,
    onSettingsSaved: () => update(),
    onListLoaded: () => restoreStoryScene(),
    onMissingPlace: place => stageNotice.enqueue([{ kind: 'place', badge: place, title: '还没有这里的背景图，画面先不变' }]),
    onBeforeOpenPanel: () => {
      closeDrawer();
      closeLog();
      if (configPanel?.isOpen) configPanel.close({ revert: true });
    },
    canOpenPanel: () => !destroyed
      && !stage.stage.classList.contains('is-home')
      && !drawer && !backlog && !externalOverlay && !configPanel?.isOpen,
    onPanelOpen: () => {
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
    onPanelClose: () => {
      const panelOpen = Boolean(drawer || backlog || configPanel?.isOpen);
      stage.textbox.inert = panelOpen;
      stage.quickmenu.inert = panelOpen;
      tools.inert = panelOpen;
      player.resume('background');
      if (!panelOpen && !externalOverlay) restoreSprite();
      syncControls();
    },
    wallNow: () => deps.wallNow?.() ?? Date.now(),
  });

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
    const next = turnLines.filter(line => line.index > currentLine.index && line.role !== 'user' && !line.act?.by)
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
    const overlayActive = Boolean(drawer || backlog || externalOverlay || configPanel?.isOpen || bgController?.isOpen);
    const voiceOn = Boolean(deps.voiceEnabled?.());
    const textOnlyChar = !demoMode && Boolean(deps.getCharacter?.()?.textOnly);
    for (const name of ['auto', 'skip', 'replay_voice', 'hide']) quickMenu.setEnabled(name, !input && !overlayActive && (name !== 'replay_voice' || (voiceOn && !textOnlyChar)));
    quickMenu.setToggle('auto', player.auto); quickMenu.setToggle('skip', player.skip);
    syncVoiceModeButton(voiceModeButton, { voiceOn, textOnly: textOnlyChar, isBuiltin: !demoMode && Boolean(deps.getCharacter?.()?.isBuiltin) });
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
    bgController?.closeBgPanel();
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
  /** The stage shows a line's new words too, when it still holds that line. */
  function adoptEditedLine(messageId, { index, zh, ja, audio }) {
    for (const line of [...turnLines, currentLine]) if (line?.index === index && [turnId, storedTurnId, liveMessage?.id].includes(messageId)) Object.assign(line, { zh, ja });
    adoptRepairedLineAudio(messageId, index, audio);
    if (currentLine?.index === index) relayoutLine = currentLine;
  }
  function openLog() {
    bgController?.closeBgPanel();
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
      regenerateLineAudio, onLineEdited: adoptEditedLine,
      getRecoveryVoice: line => deps.getRecoveryVoice?.(line),
      onChooseVoice: () => { closeLog(); deps.onSettings?.(); },
      wallNow: () => deps.wallNow?.() ?? Date.now(),
      onSettings: openErrorSettings,
      onClose: closeLog,
      onJumpSession: (sessionId, hit) => deps.onJumpSession?.(sessionId, hit),
      onTakenBack: message => {
        turnId = null; currentLine = null; failedUser = null; resetInput();
        // The words come back for another try, unless something else is already written.
        if (message.content !== SILENCE && !textbox.draft.trim()) textbox.setDraft(message.content);
      },
      onForkFromMessage: deps.onForkFromMessage, onRecall: deps.onRecall && (request => deps.onRecall({ ...request, stage: deps })),
      onToast: (message, type) => showToast(message, type || 'info'), ...deps.logOptions,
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
        if (historyPreviewPages && player.state === 'input') {
          if (++historyPreviewIndex < historyPreviewPages.length) {
            textbox.reveal(historyPreviewPages[historyPreviewIndex] || '', { durationMs: 0, pageIndex: historyPreviewIndex, pageCount: historyPreviewPages.length });
            textbox.glyph(true); break;
          }
          historyPreviewPages = null; historyPreviewIndex = 0;
          textbox.enterInput({ canSend: canSendNow(), voicePending: isVoiceTailNow() }); break;
        }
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
      case 'log': (demoMode?.onLog || openLog)(); break;
      case 'save_moment': if (!demoMode) saveMoment({ stage: stage.stage, session: deps.getSession?.(), busy: Boolean(controller.busy), onToast: showToast }); break;
      case 'saves': if (demoMode) break; openLog(); backlog?.element.querySelector('[data-log-filter="saves"]')?.click(); break;
      case 'background': if (!demoMode) bgController?.openBgPanel(); break;
      case 'sessions': if (!demoMode) openDrawer('sessions'); break;
      case 'close_overlay':
        bgController?.cancelPendingOpen();
        if (backlog) closeLog();
        else if (configPanel?.isOpen) configPanel.close({ revert: true });
        else if (bgController?.isOpen) bgController.closeBgPanel();
        else if (drawer) closeDrawer();
        else deps.closeOverlay?.();
        break;
      case 'settings':
      case 'config':
        if (demoMode) break;
        if (deps.onOpenSettings) {
          bgController?.closeBgPanel(); closeLog(); closeDrawer();
          configPanel.close({ revert: true });
          deps.onOpenSettings();
          break;
        }
        // A standalone stage can still host its local experience editor.
      case 'reading_settings':
        if (demoMode) break;
        bgController?.closeBgPanel();
        closeLog();
        if (deps.onOpenReadingSettings) deps.onOpenReadingSettings();
        else configPanel.open();
        break;
      case 'home': replyIdeas.putAway(); if (!demoMode) deps.onHome?.(); break;
      case 'demo_replay': demoMode?.onReplay?.(); break;
      case 'demo_exit': demoMode?.onExit?.(); break;
      case 'model_status': if (!demoMode) deps.onModelSettings?.(); break;
      case 'swap_languages':
        // Only swap while presenting a visible line; hidden, input, error and their suspended states have no line on stage.
        if (!player.isPresenting() || player.hidden) break;
        textbox.swapLanguages(); break;
      case 'new_session': if (!demoMode) deps.onNewSession?.(); break;
      case 'stop':
        choiceOverlay.clear();
        if (demoMode) {
          demoMode.onExit?.();
          break;
        }
        bgController?.cancelPendingOpen();
        stopStageReplay();
        controller.stop();
        if (player.isPresenting()) player.beginPlayerEdit();
        break;
      case 'input':
        if (demoMode) break;
        // AUTO or SKIP would advance to the next line and hide the box the player just opened.
        // Lines stay queued; they are only dropped once the player actually starts typing.
        temporarySkip = false; historyPreviewPages = null; historyPreviewIndex = 0;
        if (player.skip) { player.setSkip(false); restoreSprite(); }
        player.setAuto(false);
        textbox.prepareInput({ canSend: canSendNow(), voicePending: isVoiceTailNow() });
        syncControls();
        break;
      case 'voice_mode': deps.toggleVoice?.(); if (!deps.voiceEnabled?.()) stopStageReplay(); backlog?.stopReplay(); update(); break;
      case 'replay_voice': {
        const line = currentLine;
        const overlayActive = Boolean(drawer || backlog || externalOverlay || configPanel?.isOpen || bgController?.isOpen);
        // Later lines may still be streaming: replay only a voice that has fully arrived, on a line still on screen.
        if (line?.audio?.chunks?.length && line.audio.status !== 'pending' && deps.voiceEnabled?.() && !player.hidden && !overlayActive
          && !['input', 'error', 'waiting_line', 'waiting_audio'].includes(player.state)) {
          textbox.releaseInput();
          const key = turnId, token = ++replayToken;
          stageReplaying = true;
          player.replay();
          voice.play(line.index, line.audio.chunks, { replay: true, by: line.act?.by || '' }).then(result => {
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
      overlayOpen: isOverlayOpen(),
      subtitleNone: settings.advSubtitleLanguage === 'none',
      playerInput: player.state === 'input' && !historyPreviewPages, // a line shown again is read on like any other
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
  for (const type of ['pointerdown', 'keydown']) listen(stage.stage, type, unlockAudio);
  for (const type of ['touchend', 'click']) listen(stage.stage, type, unlockAudio, { capture: true, passive: true });
  const onChoiceKey = e => !player.hidden && !isOverlayOpen() && choiceOverlay.handleKey(e);
  const idleOpening = createIdleOpening({ doc, clock, getMessages: () => deps.getSession()?.messages,
    isReady: () => !demoMode && player.state === 'input' && !player.hidden && !isOverlayOpen() && canSendNow() && !textbox.draft.trim() && !deps.isMicActive?.(),
    speak: text => { choiceOverlay.clear(); controller.send(text, null); } });
  const playerActions = demoMode ? null : createPlayerActions({ stage: stage.stage, overlay: choiceOverlay, hit: sprite.hit, input: textbox, now: () => clock.now(), onSkip: timeSkip.ask, moreTools: guestVisit.tools, send: text => { if (canSendNow()) controller.send(text); },
    isReady: () => player.state === 'input' && !historyPreviewPages && !player.hidden && !isOverlayOpen() && canSendNow() && !deps.isMicActive?.() });
  if (playerActions) disposers.push(playerActions.destroy, createTabTitle({ doc, controller, getCharacter: () => deps.getCharacter?.() }));
  const handsFree = createHandsFree({ clock, player, input: textbox.inputElement, getSession: () => deps.getSession(), notice: text => showToast(text, 'info'), isListening: () => Boolean(deps.isMicActive?.()),
    mayListen: () => !controller.busy && !audio?.isPlaying, isAway: () => player.hidden || isOverlayOpen() || doc.visibilityState === 'hidden', listen: openMic });
  const screenAwake = createScreenAwake({ clock });
  disposers.push(handsFree.destroy, idleOpening.destroy, player.on('state', idleOpening.restart), screenAwake.release, player.on('state', state => { if (state === 'idle' || state === 'suspended') screenAwake.release(); else void screenAwake.hold(); }));
  listen(stage.stage, 'keydown', onChoiceKey);
  listen(doc, 'keydown', e => { if (!e?.defaultPrevented && !stage.stage.contains?.(e?.target)) onChoiceKey(e); });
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
    if (open) { bgController?.cancelPendingOpen(); deps.cancelMic?.(); player.suspend('dialog'); stopStageReplay(); sprite.suspend(); textbox.completeReveal(); textbox.glyph(false); }
    else { player.resume('dialog'); if (!drawer && !backlog && !configPanel?.isOpen && !bgController?.isOpen) restoreSprite(); }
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
    idleOpening.configure(nextSettings.advIdleOpening);
    const mounted = sessionId !== undefined;
    const character = deps.getCharacter?.();
    const changedCharacter = switched || characterKey !== character?.id;
    const changedBinding = switched || boundProfileId !== nextSettings.voiceProfileId;
    const changedOutfit = outfit !== nextSettings.advOutfit;
    const changedLanguage = settings.advPrimaryLanguage !== nextSettings.advPrimaryLanguage || settings.advSubtitleLanguage !== nextSettings.advSubtitleLanguage;
    settings = nextSettings;
    if (switched || changedCharacter || !isAutoBackgroundSelection(nextSettings.advBackground)) {
      bgController?.resetSceneState();
    }
    if (switched) {
      // The new chat's character enters at a fresh spot; the one leaving fades out where it stands (see swap).
      staging.enter();
      if (sessionId !== undefined) drafts.set(sessionId, textbox.draft);
      if (configPanel?.isOpen) configPanel.close({ revert: true });
      bgController?.closeBgPanel();
      closeDrawer(); closeLog(); resetInput(); turnId = null; currentLine = null; failedUser = null;
      stageNotice.clear(); replyIdeas.putAway();
      textbox.clearAnnouncement();
      textbox.setDraft(drafts.get(session?.id) || ''); textbox.clearPicture();
    }
    sessionId = session?.id; characterKey = character?.id; boundProfileId = nextSettings.voiceProfileId; outfit = settings.advOutfit;
    player.setSettings(playerSettings());
    sprite.setAnimationOptions(animationOptions(shown())); stageGuest.setAnimationOptions(animationOptions(shown()));
    stageGuest.set(demoMode ? null : guestVisit.here(), { instant: switched });
    // Another session's artwork must not outlive a failed load of this session's.
    restoreStoryScene();
    bgController?.syncBackground({ keepOnError: !switched });
    if (changedCharacter) {
      seededPose = undefined;
      pendingOutfit = null;
      // A character imported after the list loaded can bring its own work's backgrounds.
      if (mounted && character?.work) bgController?.ensureWorkLoaded(character.work);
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
        sprite.setStaging(stageGuest.beside(staging.current()), { instant: true });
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
    if (bgController?.isOpen) player.suspend('background');
    syncControls(); replyIdeas.offer();
  }
  let historyPreviewPages = null, historyPreviewIndex = 0;
  function resetInput() {
    historyPreviewPages = null; historyPreviewIndex = 0;
    choiceOverlay.clear();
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
    choiceOverlay.clear(); historyPreviewPages = null; historyPreviewIndex = 0;
    if (demoMode) {
      demoStarted = true;
      textbox.clearDemoEnd();
    }
    deps.cancelMic?.();
    liveMessage = { ...event.assistantMessage, lines: [...event.assistantMessage.lines || []] };
    turnLines = liveMessage.lines;
    failedUser = event.userMessage; turnId = event.assistantMessage.id; storedTurnId = null; currentLine = null;
    turnStartPose = resolved?.state.pose;
    bgController?.captureTurnStartScene();
    idleTurn = null; idleErrorShown = false;
    if (!demoMode && !event.retryOf) sprite.listen(event.userMessage?.content, { reducedMotion });
    turnTelemetry.startTurn(clock.now());
    textbox.releaseInput(); textbox.showPicture(event.userMessage?.picture);
    if (!event.retryOf) textbox.setDraft('');
    textbox.clearError();
    textbox.setSpeaker({ name: deps.getCharacter?.()?.name || '角色', mode: 'character' });
    player.startTurn(turnId); stopStageReplay({ fadeMs: 0 });
    if (audio?.isPlaying) voice.stop({ fadeMs: 0 });
    syncControls();
    // Sending hides the input or removes the retry button that had focus. Focus then falls to the page body,
    // where Space, Enter and Esc never reach the stage's shortcuts: hand it over unless an overlay holds it.
    const focused = doc.activeElement;
    if (!focused || focused === doc.body || !doc.body.contains(focused) || stage.textbox.contains(focused)) {
      stage.stage.focus?.({ preventScroll: true });
    }
    if (drawer || backlog) player.suspend('overlay');
    if (externalOverlay || configPanel?.isOpen) player.suspend('dialog');
    if (bgController?.isOpen) player.suspend('background');
  }));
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
          bgController?.restoreTurnStartSceneIfDraftReplaced();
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
  const isLive = event => event.messageId === turnId && deps.getSession()?.id === sessionId;
  disposers.push(controller.on('text_complete', event => {
    if (isLive(event)) {
      player.textComplete(turnId);
      syncControls();
    }
  }));
  disposers.push(controller.on('line_audio', event => { if (isLive(event)) player.setLineAudio(turnId, event.line, event); }));
  disposers.push(controller.on('progress', event => { if (event.stage === 'retrying' && deps.getSession()?.id === sessionId) textbox.retrying(); }));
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
      if (!demoMode) stageNotice.enqueue(collectTurnStageNotices(event.meta));
      if (!demoMode && !event.meta?.truncated && !choiceOverlay.queue(event.meta?.choices) && settings.advOfferIdeas) replyIdeas.prepare();
    } else {
      choiceOverlay.clear();
    }
    if (!turnId) {
      if (!demoMode) { textbox.enterInput({ canSend: canSendNow(), voicePending: isVoiceTailNow() }); choiceOverlay.flush(!textbox.draft.trim()); }
      syncControls(); return;
    }
    storedTurnId = event.message?.id ?? null;
    if (kind === 'done' && event.message) stageStar.settle(event.message, backlog?.favoritesStore);
    const hasContent = msg => Boolean(msg?.content?.trim() || msg?.japanese?.trim() ||
      msg?.lines?.some(l => l.zh?.trim() || l.ja?.trim()));
    const isEmptyDone = kind === 'done' && !hasContent(event.message) && !hasContent(liveMessage);
    liveMessage = null;
    if (isEmptyDone) {
      choiceOverlay.clear();
      if (failedUser && !failedUser.failed) {
        failedUser.failed = { error: '模型这次没有返回内容。请点「重新发送」再试；仍失败请检查「对话模型」设置。', code: 'empty_reply' };
      }
      player.settle(turnId, { kind: 'error', error: { message: '模型这次没有返回内容。请点「重新发送」再试；仍失败请检查「对话模型」设置。', code: 'empty_reply' } });
      syncControls();
      return;
    }
    if (kind === 'done') {
      turnTelemetry.recordTurnDone(event.meta?.telemetry, event.meta?.latencyMs);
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
    if (kind === 'done' && player.state === 'input') choiceOverlay.flush(!demoMode && !textbox.draft.trim());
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
    if (resizeRafId !== null) { resizeTrailing = true; return; }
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
  disposers.push(cancelResizeThrottle, player.on('state', syncControls));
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
  listen(deps.viewport || globalThis.window, 'resize', stageGuest.light);
  bgController.loadBackgrounds();
  update();
  turnTelemetry.syncTelemetryPerfSummary();
  function showHistoryMessage(hit = null) {
    const resolvedHit = !destroyed && !demoMode ? resolveHistoryHitLine(deps.getSession?.()?.messages, hit) : null;
    if (!resolvedHit) return false;
    const { line, role } = resolvedHit;
    choiceOverlay.clear();
    currentLine = line;
    textbox.releaseInput();
    textbox.setSpeaker(role === 'user' ? { name: settings.advPlayerName || '我', mode: 'player' }  : line.act?.aside ? { name: '', mode: 'narration' } : { name: speakerOf(line, deps.getCharacter?.()?.name || '角色'), mode: 'character' });
    textbox.activate(line, { skipping: true, reducedMotion: true });
    const primary = settings.advPrimaryLanguage === 'ja' ? (line.ja || line.zh) : (line.zh || line.ja);
    const pages = textbox.paginate(line, primary);
    historyPreviewPages = pages.length ? pages : [primary]; historyPreviewIndex = 0;
    textbox.reveal(historyPreviewPages[0] || primary, { durationMs: 0, pageIndex: 0, pageCount: historyPreviewPages.length });
    textbox.glyph(true); syncControls();
    return true;
  }
  return {
    update, player, textbox, sprite, stage, action, configPanel, stageNotice, choiceOverlay, showHistoryMessage,
    background: bgController.view,
    bgPanel: bgController.panel, handsFree,
    closeDrawer,
    getRecentTurnTimelines: () => turnTelemetry.getEntries(),
    prepareHome() {
      configPanel.close({ revert: true }); bgController?.closeBgPanel(); closeLog(); closeDrawer();
      bgController?.renewBackgroundsIfExpiring();
      bgController?.resetSceneState();
      temporarySkip = false;
      resetInput(); ++replayToken; turnId = null; currentLine = null; failedUser = null;
      stageNotice.clear(); replyIdeas.putAway();
      syncUnansweredQuestion();
      sprite.suspend(); syncControls();
    },
    backgroundUrl: (id, time, work) => bgController?.backgroundUrl(id, time, work) || '',
    listBackgrounds: () => bgController?.listBackgrounds() || [],
    /**
     * A pack changed on disk (ids, or null when unknown): show its new art, outfits and backgrounds.
     * @param {Array<number|string> | null} [ids]
     */
    reloadCharacters(ids = null) {
      if (destroyed) return;
      bgController?.loadBackgrounds({ keepOnError: true });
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
      bgController?.dispose();
      spriteTransition.destroy();
      stageNotice.dispose(); choiceOverlay.dispose();
      destroyed = true; ++portraitRevision; ++affectionRevision;
      portraitRequest?.abort(); affectionRequest?.abort();
      deps.cancelMic?.();
      if (refreshTimer !== null) clock.clearTimeout(refreshTimer);
      drafts.clear();
      shortcuts.destroy(); player.reset(); audio.stopLine({ fadeMs: 0 });
      stageGuest.destroy(); sprite.destroy(); quickMenu.destroy(); textbox.destroy(); stage.destroy();
    },
  };
}
