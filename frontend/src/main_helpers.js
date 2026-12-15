// @ts-check
/**
 * main_helpers.js - Extracted helpers for offline demo launch, engine status probing, and DB chat import.
 */

import { startOfflineDemo } from './adv/demo_runner.js';
import { requestJson } from './api.js';
import {
  adoptImportedIds,
  isImportableHistoryMessage,
  isManagedEngineUrl,
} from './session_sync.js';
import { forgetDeletedSessions, reserveSessionImport } from './session_api.js';

/**
 * @param {{
 *   dom: any,
 *   injectedDom: any,
 *   $: (id: string) => HTMLElement | null,
 *   document: Document,
 *   streamAudioController: any,
 *   fetchImpl: typeof fetch,
 *   getActiveDemo: () => any,
 *   setActiveDemo: (handle: any) => void,
 *   abortStatusProbe: () => void,
 *   stopCurrentVoice: () => void,
 *   clearStageNotice: () => void,
 *   hasOpenModal: () => boolean,
 *   openSessionSettings: () => void,
 *   showToast: (msg: string, type?: string) => void,
 * }} ctx
 * @param {{ trigger?: HTMLElement | null, onExit?: ((opts?: any) => void) | null }} [options]
 */
export function launchOfflineDemo(ctx, { trigger = null, onExit: onTitleExit = null } = {}) {
  const existing = ctx.getActiveDemo();
  if (existing) return existing;
  const advRoot = ctx.dom.advRoot || (!ctx.injectedDom && ctx.$('advRoot'));
  let demoRoot = ctx.dom.demoRoot || (!ctx.injectedDom && ctx.$('demoRoot'));
  if (!demoRoot && ctx.document?.body) {
    demoRoot = ctx.document.createElement('div');
    demoRoot.id = 'demoRoot';
    demoRoot.hidden = true;
    ctx.document.body.appendChild(demoRoot);
  }
  const finishDemo = ({ importCharacter = false } = {}) => {
    ctx.setActiveDemo(null);
    if (advRoot) advRoot.inert = ctx.hasOpenModal();
    onTitleExit?.({ restoreFocus: !importCharacter });
    if (importCharacter) ctx.openSessionSettings();
  };
  const handle = startOfflineDemo({
    root: demoRoot,
    audio: ctx.streamAudioController,
    documentObj: ctx.document,
    fetchImpl: ctx.fetchImpl,
    triggerElement: trigger,
    onBeforeStart: () => {
      ctx.abortStatusProbe();
      ctx.stopCurrentVoice();
      ctx.clearStageNotice();
      if (advRoot) advRoot.inert = true;
    },
    onImportCharacter: () => finishDemo({ importCharacter: true }),
    onExit: () => finishDemo({ importCharacter: false }),
    onError: message => ctx.showToast(message, 'info'),
  });
  ctx.setActiveDemo(handle);
  return handle;
}

/**
 * @param {AbortController} probe
 * @param {() => boolean} isAborted
 */
export async function probeEngineStatus(probe, isAborted) {
  let engine, engineRead = true;
  try {
    engine = await requestJson('/api/system/engine-status', { signal: probe.signal }, { timeoutMs: 10000 });
  } catch (error) {
    if (isAborted()) return null;
    engine = { state: 'unavailable', message: error.message };
    engineRead = false;
  }
  if (isAborted()) return null;
  if (engineRead && engine?.state !== 'ready' && engine?.directory_configured == null
    && isManagedEngineUrl(engine?.base_url)) {
    try {
      const dir = await requestJson('/api/system/sovits-directory', { signal: probe.signal }, { timeoutMs: 5000 });
      if (isAborted()) return null;
      engine = { ...engine, directory_configured: Boolean(dir?.valid) };
    } catch (_) {
      if (isAborted()) return null;
    }
  }
  return engine;
}

/**
 * @param {any} session
 * @param {() => void} saveState
 */
export async function importChatToBackend(session, saveState) {
  const saved = (session.messages || []).filter(isImportableHistoryMessage);
  if (saved.length === 0) return false;
  let release = null;
  try {
    release = reserveSessionImport([session.id]);
    const response = await requestJson('/api/chat/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        sessions: [{
          id: session.id,
          title: session.title,
          settings: session.settings,
          created_at: session.createdAt,
          updated_at: session.updatedAt,
          messages: saved.map((m) => ({ role: m.role, content: m.content, japanese: m.japanese || '', ts: m.ts, lines: m.lines })),
        }],
      }),
    }, { timeoutMs: 60000 });
    const ids = response?.message_ids?.[session.id];
    if (!Array.isArray(ids) || ids.length !== saved.length) return false;
    forgetDeletedSessions([session.id]);
    adoptImportedIds(saved, ids);
    session.hasServerMessages = saved.some((m) => m.role === 'user');
    session.hasMoreHistory = false;
    session.oldestMessageId = ids[0] ?? null;
    saveState();
    return true;
  } catch (err) {
    console.debug('Failed to import a chat saved by another database:', err);
    return false;
  } finally {
    release?.();
  }
}
