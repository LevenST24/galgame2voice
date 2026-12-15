// @ts-check
/**
 * adv_overlay_controller.js - Drawer and backlog overlay lifecycle for the ADV stage.
 */

import { createBacklog } from './backlog.js';

/**
 * @param {any} session
 * @param {any} character
 * @param {any} settings
 * @param {any} deps
 */
export function computeBacklogRenderKey(session, character, settings, deps) {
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

/**
 * @param {{
 *   doc: Document,
 *   stage: any,
 *   tools: HTMLElement,
 *   player: any,
 *   audio: any,
 *   sprite: any,
 *   textbox: any,
 *   clock: any,
 *   controller: any,
 *   deps: any,
 *   getSettings: () => any,
 *   getConfigPanel: () => any,
 *   getBgController: () => any,
 *   getState: () => any,
 *   setState: (patch: any) => void,
 *   stopStageReplay: (opts?: any) => boolean,
 *   restoreSprite: () => void,
 *   syncControls: () => void,
 *   openErrorSettings: () => void,
 *   showToast: (msg: string, type?: string) => void,
 *   listen: (el: EventTarget, type: string, handler: EventListener) => void,
 * }} ctx
 */
export function createAdvOverlayController(ctx) {
  const {
    doc, stage, tools, player, audio, sprite, textbox, clock, controller, deps,
    getSettings, getConfigPanel, getBgController, getState, setState,
    stopStageReplay, restoreSprite, syncControls, openErrorSettings, showToast, listen,
  } = ctx;

  const moved = new Map();

  function restore(node) {
    const position = moved.get(node);
    if (!position) return;
    position.parent.insertBefore(node, position.next?.parentNode === position.parent ? position.next : null);
    node.inert = position.inert;
    moved.delete(node);
  }

  function closeDrawer() {
    const { drawer, backlog, externalOverlay, savedFocus } = getState();
    if (!drawer) return;
    const node = drawer.node;
    restore(node); drawer.element.remove();
    setState({ drawer: null });
    stage.textbox.inert = false; stage.quickmenu.inert = false; tools.inert = false;
    player.resume('overlay');
    if (!externalOverlay && !backlog && !getConfigPanel()?.isOpen) restoreSprite();
    if (savedFocus?.isConnected) savedFocus.focus();
    syncControls();
  }

  function openDrawer(kind) {
    getBgController()?.closeBgPanel();
    closeDrawer();
    closeLog();
    const configPanel = getConfigPanel();
    if (configPanel?.isOpen) configPanel.close({ revert: true });
    const node = deps.getSidebarNode?.();
    if (!node?.parentNode) return;
    setState({ savedFocus: doc.activeElement });
    deps.cancelMic?.();
    player.suspend('overlay'); stopStageReplay(); deps.stopOtherVoice?.(); sprite.suspend(); textbox.completeReveal(); textbox.glyph(false);
    const element = doc.createElement('div'); element.className = `adv-drawer adv-drawer-${kind}`;
    element.setAttribute('role', 'dialog'); element.setAttribute('aria-modal', 'true');
    element.setAttribute('aria-label', '会话列表');
    const close = doc.createElement('button'); close.type = 'button'; close.textContent = '关闭';
    close.onclick = event => { event.stopPropagation(); closeDrawer(); };
    moved.set(node, { parent: node.parentNode, next: node.nextSibling, inert: node.inert });
    element.appendChild(close); element.appendChild(node); node.inert = false;
    stage.overlay.appendChild(element);
    setState({ drawer: { element, node, kind } });
    stage.textbox.inert = true; stage.quickmenu.inert = true; tools.inert = true;
    syncControls(); close.focus();
  }

  function closeLog() {
    const { backlog, drawer, externalOverlay, savedFocus } = getState();
    if (!backlog) return;
    backlog.destroy();
    setState({ backlog: null, backlogRenderKey: null });
    stage.textbox.inert = false; stage.quickmenu.inert = false; tools.inert = false;
    player.resume('overlay');
    if (!externalOverlay && !drawer) restoreSprite();
    if (savedFocus?.isConnected) savedFocus.focus();
    syncControls();
  }

  function adoptRepairedLineAudio(messageId, lineIndex, audioData) {
    const { turnId, storedTurnId, liveMessage, turnLines, currentLine } = getState();
    const sameTurn = messageId === turnId || messageId === storedTurnId
      || (liveMessage != null && messageId === liveMessage.id);
    if (!sameTurn || !audioData || !Number.isInteger(lineIndex) || turnId == null) return;
    const stageLine = turnLines.find(line => line.index === lineIndex);
    if (stageLine) stageLine.audio = audioData;
    if (currentLine?.index === lineIndex) currentLine.audio = audioData;
    player.setLineAudio(turnId, lineIndex, audioData);
  }

  const regenerateLineAudio = deps.regenerateLineAudio && (async request => {
    const result = await deps.regenerateLineAudio(request);
    adoptRepairedLineAudio(request.messageId, request.lineIndex, result.audio);
    return result;
  });

  function openLog() {
    getBgController()?.closeBgPanel();
    closeDrawer();
    closeLog();
    const configPanel = getConfigPanel();
    if (configPanel?.isOpen) configPanel.close({ revert: true });
    setState({ savedFocus: doc.activeElement, temporarySkip: false });
    player.setSkip(false);
    player.suspend('overlay');
    deps.cancelMic?.();
    const stoppedReplay = stopStageReplay({ fadeMs: 0 });
    deps.stopOtherVoice?.();
    if (!stoppedReplay) audio.stopLine?.({ fadeMs: 0 });
    sprite.suspend();
    textbox.glyph(false);
    const settings = getSettings();
    const backlog = createBacklog(stage.overlay, {
      controller,
      audio,
      clock,
      getSession: () => deps.getSession?.(),
      getLiveMessage: () => getState().liveMessage,
      getSettings: () => getSettings(),
      getCharacter: () => deps.getCharacter?.(),
      getHiddenFrom: () => {
        const { turnId, storedTurnId, currentLine } = getState();
        return turnId && player.isPresenting()
          ? { messageIds: [turnId, storedTurnId].filter(Boolean), after: currentLine?.index ?? -1 }
          : null;
      },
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
      onJumpSession: (sessionId, hit) => deps.onJumpSession?.(sessionId, hit),
      onForkFromMessage: deps.onForkFromMessage,
      onToast: (message, type) => showToast(message, type || 'info'),
    });
    const backlogRenderKey = computeBacklogRenderKey(deps.getSession?.(), deps.getCharacter?.(), settings, deps);
    setState({ backlog, backlogRenderKey });
    stage.textbox.inert = true; stage.quickmenu.inert = true; tools.inert = true;
    syncControls();
  }

  return {
    openDrawer,
    closeDrawer,
    openLog,
    closeLog,
    adoptRepairedLineAudio,
    computeBacklogRenderKey: (session, character) => computeBacklogRenderKey(session, character, getSettings(), deps),
  };
}
