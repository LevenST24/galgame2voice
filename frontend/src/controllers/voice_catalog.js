// @ts-check
// Voice Catalog Controller: profile fetching, session voice dropdown & resolution,
// active profile sync, voice switching, and character pack rescanning.
import { getActive } from '../store.js';
import { showToast, voiceErrorGuidance } from '../ui.js';
import { requestJson } from '../api.js';
import { getErrorMessage } from '../request.js';
import {
  formatCharacterOptionLabel,
  isBuiltinCharacter,
  isTextOnlyCharacter,
  isUnweightedPackCharacter,
} from '../adv/shiori_chat.js';

export const FIRST_USE_VOICE_HINT =
  '首次使用：点「导入角色包」选 .zip 压缩包，或点「选择文件夹」选已解压的角色包，也可以直接拖进来；没有角色包时，可以用模型权重和参考音频新建音色。';

// Value of the only option left when the voice list fails to load. It is not a choice:
// saving keeps the session's binding instead of treating it as "no character".
export const VOICE_LIST_UNAVAILABLE = '__unavailable__';

// 服务端响应里带中文说明时直接显示它（规则同 getErrorMessage）；否则返回空串，由调用处用默认文案。
/** @param {any} e @returns {string} */
export const serverMessage = (e) => (e?.data ? getErrorMessage(e.data, '') : '');

const RESCAN_ERROR_PREFIX = /^扫描角色包失败\s*[:：]\s*/;

// /api/characters/rescan wraps every 500 detail with "扫描角色包失败: <err>".
// Check the reason after that prefix so raw English or OS errors still fall back.
/** @param {any} e @returns {string} */
export const rescanServerMessage = (e) => {
  const detail = e?.data?.detail;
  if (typeof detail === 'string' && RESCAN_ERROR_PREFIX.test(detail)) {
    const reason = getErrorMessage({ detail: detail.replace(RESCAN_ERROR_PREFIX, '') }, '');
    return reason ? `扫描角色包失败：${reason}` : '';
  }
  return serverMessage(e);
};

/**
 * @param {any} shared
 */
export function createVoiceCatalog(shared) {
  /** @type {any[]} */
  let voiceProfiles = [];
  /** @type {number | null} */
  let activeProfileId = null;
  let lastSwitchFailed = false;
  /** @type {number | null} */
  let failedSwitchProfileId = null;
  let switchSaveUnconfirmed = false;
  let sessionVoiceRevision = 0;
  let voiceSwitchTail = Promise.resolve();
  let activeProfileRevision = 0;
  let voiceSelectRevision = 0;
  /** @type {string | number | null} */
  let voiceSelectLoadedFor = null;
  let profilesRevision = 0;
  let lastShownCatalogWarning = '';

  function reset() {
    lastSwitchFailed = false;
    lastShownCatalogWarning = '';
    failedSwitchProfileId = null;
    switchSaveUnconfirmed = false;
    sessionVoiceRevision += 1;
    profilesRevision += 1;
    activeProfileRevision += 1;
    voiceSelectLoadedFor = null;
  }

  function invalidateVoiceSelect() {
    voiceSelectLoadedFor = null;
  }

  function getActiveProfileId() {
    return activeProfileId;
  }

  function getVoiceProfiles() {
    return voiceProfiles;
  }

  /** @param {number} id */
  function clearActiveProfileIfMatches(id) {
    if (id === activeProfileId) activeProfileId = null;
  }

  /** @param {number} id */
  function clearFailedSwitchIfMatches(id) {
    if (failedSwitchProfileId != null && Number(id) === Number(failedSwitchProfileId)) {
      lastSwitchFailed = false;
      failedSwitchProfileId = null;
      switchSaveUnconfirmed = false;
    }
  }

  /**
   * @param {number} id
   * @param {any} activeSession
   */
  function isActiveSwitchInUse(id, activeSession) {
    return (
      id === activeProfileId
      && !lastSwitchFailed
      && voiceProfiles.length > 1
      && activeSession?.settings?.voiceProfileId === id
    );
  }

  function ensureSessionVoiceSelect() {
    const s = getActive();
    if (!s || (s.id != null && voiceSelectLoadedFor === s.id)) return;
    return loadSessionVoiceSelect(s, { keepEdits: true });
  }

  /** @param {any} session */
  function syncInitialSessionVoiceSelection(session) {
    const dom = shared.dom;
    if (!dom.sVoice) return;
    const initialVoiceId = session.settings?.voiceProfileId ? String(session.settings.voiceProfileId) : '';
    const options = Array.from(dom.sVoice.options || dom.sVoice.children || []);
    if (initialVoiceId && !options.some((opt) => String(opt.value) === initialVoiceId)) {
      // Until the profile list loads, keep the bound voice selected so a save cannot unbind it.
      const opt = document.createElement('option');
      opt.value = initialVoiceId;
      opt.textContent = voiceProfiles.find((p) => String(p.id) === initialVoiceId)?.name || `#${initialVoiceId}`;
      dom.sVoice.appendChild(opt);
    }
    dom.sVoice.value = initialVoiceId;
    shared.syncCustomVoiceBox();
  }

  /** @param {any} session */
  function updateVoiceActiveHint(session) {
    const dom = shared.dom;
    const active = activeProfileId != null ? voiceProfiles.find((p) => Number(p.id) === Number(activeProfileId)) : null;
    const userProfiles = voiceProfiles.filter((p) => !isBuiltinCharacter(p));
    const bound = session?.settings?.voiceProfileId
      ? voiceProfiles.find((p) => Number(p.id) === Number(session.settings.voiceProfileId))
      : null;
    if (dom.sVoiceActive) {
      dom.sVoiceActive.textContent = isBuiltinCharacter(bound)
        ? `当前角色：${bound.name}（内置 · 文字角色，不含语音）`
        : isUnweightedPackCharacter(bound)
          ? `当前角色：${bound.name} · 文字角色（未配置语音权重）`
          : active && !isUnweightedPackCharacter(active)
            ? `当前加载：${active.name}`
            : (!userProfiles.length && !session?.settings?.voiceProfileId ? FIRST_USE_VOICE_HINT : '');
    }
    if (dom.sVoiceImport) {
      dom.sVoiceImport.classList.toggle('primary', !userProfiles.length);
      dom.sVoiceImport.classList.toggle('ghost', !!userProfiles.length);
    }
    return active;
  }

  function refreshActiveLoadedBadges() {
    const dom = shared.dom;
    updateVoiceActiveHint(getActive());
    const options = Array.from(dom.sVoice?.options || dom.sVoice?.children || []);
    for (const opt of options) {
      const optId = Number(opt.value);
      if (!optId) continue;
      const p = voiceProfiles.find((x) => Number(x.id) === optId);
      if (p) {
        opt.textContent = formatCharacterOptionLabel(p, activeProfileId);
      }
    }
    shared.callbacks.renderHeader?.();
  }

  async function fetchVoiceProfiles({ silent = false } = {}) {
    const revision = ++profilesRevision;
    const activeRevision = activeProfileRevision;
    const data = await requestJson('/api/voice/profiles');
    if (revision === profilesRevision) {
      // A pack persona saved by Notepad keeps CR LF, but the persona <textarea> hands its text back
      // with LF only: compare like with like so an untouched persona never reads as edited.
      voiceProfiles = (data.profiles || []).map((p) => (typeof p?.system_prompt === 'string'
        ? { ...p, system_prompt: p.system_prompt.replace(/\r\n?/g, '\n') } : p));
      if (!data.catalog_warning) {
        lastShownCatalogWarning = '';
      } else if (!silent || data.catalog_warning !== lastShownCatalogWarning) {
        showToast(data.catalog_warning, 'error');
        lastShownCatalogWarning = data.catalog_warning;
      }
      // A catalog response may predate a completed switch. Keep its catalog,
      // but never publish that earlier active ID over the switch acknowledgement.
      if (activeRevision === activeProfileRevision) {
        const serverActiveId = data.active_profile_id;
        const failedTargetRemoved = failedSwitchProfileId != null
          && !voiceProfiles.some((p) => Number(p.id) === Number(failedSwitchProfileId));
        const serverConfirmedOtherValid = serverActiveId != null
          && (failedSwitchProfileId == null || Number(serverActiveId) !== Number(failedSwitchProfileId))
          && voiceProfiles.some((p) => Number(p.id) === Number(serverActiveId))
          && !switchSaveUnconfirmed;

        if (!lastSwitchFailed || failedTargetRemoved || serverConfirmedOtherValid) {
          const recovered = lastSwitchFailed && (failedTargetRemoved || serverConfirmedOtherValid);
          if (recovered) {
            lastSwitchFailed = false;
            failedSwitchProfileId = null;
            switchSaveUnconfirmed = false;
          }
          activeProfileId = serverActiveId;
          if (recovered) {
            refreshActiveLoadedBadges();
          }
        }
      }
    }
    return data;
  }

  /**
   * @param {any} session
   * @param {{ silent?: boolean }} [options]
   */
  function ensureSessionVoice(session, options = {}) {
    const revision = ++sessionVoiceRevision;
    const want = session?.settings?.voiceProfileId;
    const isCurrent = () => revision === sessionVoiceRevision
      && (!session?.id || getActive()?.id === session.id)
      && session?.settings?.voiceProfileId === want;
    // Ignoring an old response only protects the UI; its server write still
    // happens. Send switches in order, skipping choices superseded while queued.
    const task = voiceSwitchTail.then(() => {
      if (isCurrent()) return applySessionVoice(session, options, want, isCurrent);
    });
    voiceSwitchTail = task.catch(() => {});
    return task;
  }

  // The engine just came up: load the session's character that failed to load while it was down.
  function retryFailedSessionVoice() {
    const s = getActive();
    if (!lastSwitchFailed || Number(s?.settings?.voiceProfileId) !== failedSwitchProfileId) return;
    return ensureSessionVoice(s, { silent: true });
  }

  /**
   * @param {any} session
   * @param {{ silent?: boolean }} options
   * @param {any} want
   * @param {() => boolean} isCurrent
   */
  async function applySessionVoice(session, { silent = false }, want, isCurrent) {
    const dom = shared.dom;
    const callbacks = shared.callbacks;
    if (activeProfileId === null || !want || !voiceProfiles.length) {
      try {
        await fetchVoiceProfiles({ silent });
        if (!isCurrent()) return;
        callbacks.renderHeader?.();
      } catch { /* Text and ADV art remain available without the voice service. */ }
    }
    if (!want) return;
    const targetProfile = voiceProfiles.find((p) => Number(p.id) === Number(want));
    if (isTextOnlyCharacter(targetProfile)) {
      refreshActiveLoadedBadges();
      return;
    }
    try {
      if (!isCurrent()) return;
      activeProfileRevision += 1;
      let data;
      try {
        data = await requestJson('/api/voice/switch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ profile_id: want }),
        }, { timeoutMs: 120000 });
      } finally {
        activeProfileRevision += 1;
      }
      if (!isCurrent()) return;
      lastSwitchFailed = false;
      failedSwitchProfileId = null;
      switchSaveUnconfirmed = false;
      activeProfileId = want;
      // 换人后若面板正开着且人设框没有未保存编辑，就跟着换成新角色的那一份
      const modalOpen = dom.sessionModal && !dom.sessionModal.classList.contains('hidden');
      if (modalOpen && dom.sSystem) {
        const clean = (dom.sSystem.value || '').trim() === shared.promptBaseline.trim();
        if (clean && String(dom.sVoice?.value) === String(want)) shared.applyProfilePromptToField(want);
      }
      refreshActiveLoadedBadges();
      if (!silent && !callbacks.isHomeOpen?.()) showToast(`已切换音色：${data.profile || want}`, 'success');
    } catch (e) {
      if (!isCurrent()) return;
      lastSwitchFailed = true;
      failedSwitchProfileId = want != null ? Number(want) : null;
      activeProfileId = null;
      switchSaveUnconfirmed = e.data?.detail?.error_code === 'VOICE_PROFILE_SAVE_FAILED';
      if (switchSaveUnconfirmed) {
        // The models may be loaded even when the saved default is unconfirmed.
        // Older list reads cannot turn that uncertainty back into a known ID.
        activeProfileRevision += 1;
        activeProfileId = null;
        callbacks.renderHeader?.();
        showToast(e.message, 'error', callbacks.onOpenSessionSettings ? {
          actionLabel: '重新选择音色',
          onAction: () => callbacks.onOpenSessionSettings(),
        } : null);
        return;
      }
      if (e.status === 404) {
        try {
          await fetchVoiceProfiles();
          if (!isCurrent()) return;
          if (!voiceProfiles.some((profile) => profile.id === want)
            && session?.settings?.voiceProfileId === want) {
            callbacks.renderHeader?.();
            const msg = '这个会话绑定的音色已被删除，原选择已保留。请在「角色与会话」选择新音色，或明确选择“不指定（沿用语音服务当前的声音）”。';
            showToast(msg, 'info', callbacks.onOpenSessionSettings ? {
              actionLabel: '选择音色',
              onAction: () => callbacks.onOpenSessionSettings(),
            } : null);
            return;
          }
        } catch { /* Keep the binding when its existence cannot be checked. */ }
      }
      // On the home screen, or after the user chose text only, a missing engine is not news.
      if (callbacks.isHomeOpen?.() || callbacks.isVoiceEnabled?.() === false) return;
      console.error('音色切换失败:', e);
      if (e.status === 503 && e.message) {
        // The engine runs, but this computer lacks free memory or VRAM for the
        // model. The service's sentence says which and what to close.
        showToast(e.message, 'error');
        return;
      }
      // Same page split as the chat audio toast. Return even without a button so a
      // weight mismatch is not offered as 「去选择角色」.
      const guidance = voiceErrorGuidance(e.message);
      if (guidance.page === 'inference' || guidance.page === 'session') {
        const open = guidance.page === 'inference' ? callbacks.onOpenVoiceSettings : callbacks.onOpenSessionSettings;
        showToast(e.message, 'error', typeof open === 'function' ? {
          actionLabel: guidance.actionLabel,
          onAction: () => open(),
        } : null);
        return;
      }
      const specificDetail = e.status === 502 && typeof e.data?.detail === 'string'
        && /[\u3400-\u9fff]/.test(e.message || '') && !e.message.includes('语音模型尚未加载')
        ? e.message : '';
      const message = e.code === 'REQUEST_TIMEOUT'
        ? '切换音色等待超时（语音引擎可能仍在加载模型，CPU 模式下会较慢）。文字聊天仍可继续，稍后可在「运行状态」查看引擎进度。'
        : (specificDetail || '语音引擎还没准备好，现在只有文字、没有声音。可在「运行状态」查看引擎。');
      showToast(message, 'error', callbacks.onOpenEngineStatus ? {
        actionLabel: '检查运行状态',
        onAction: () => callbacks.onOpenEngineStatus(),
      } : null);
    }
  }

  /**
   * @param {any} session
   * @param {{ preserveDraft?: boolean, syncCustomBox?: boolean, keepEdits?: boolean }} [options]
   */
  async function loadSessionVoiceSelect(session, { preserveDraft = false, syncCustomBox = true, keepEdits = false } = {}) {
    const dom = shared.dom;
    if (!dom.sVoice) return;
    const revision = ++voiceSelectRevision;
    const editor = shared.editorRevision;
    const promptAtStart = dom.sSystem?.value;
    const ownerAtStart = shared.promptOwnerId;
    const isCurrent = () => revision === voiceSelectRevision && editor === shared.editorRevision
      && (!session?.id || getActive() === session);
    try {
      await fetchVoiceProfiles();
      if (!isCurrent()) return;
      // Read the latest selection after the request: the user may keep editing
      // while a rescan is running. Refresh options without changing its owner.
      const initialVoice = session?.settings?.voiceProfileId ? String(session.settings.voiceProfileId) : '';
      const currentVoice = dom.sVoice.value === VOICE_LIST_UNAVAILABLE ? initialVoice : String(dom.sVoice.value || '');
      const hasPriorEdit = keepEdits && (
        (dom.sSystem != null && dom.sSystem.value !== shared.promptBaseline)
        || currentVoice !== initialVoice
        || shared.promptOwnerId !== (session?.settings?.voiceProfileId ?? null)
      );
      const keepDraft = preserveDraft || hasPriorEdit || dom.sSystem?.value !== promptAtStart || shared.promptOwnerId !== ownerAtStart;
      let draftSelection = keepDraft ? String(dom.sVoice.value || '') : null;
      // A placeholder left by an earlier failed load is not a user choice.
      if (draftSelection === VOICE_LIST_UNAVAILABLE) draftSelection = String(session?.settings?.voiceProfileId || '');
      dom.sVoice.innerHTML = '<option value="">不指定（沿用语音服务当前的声音）</option>';
      const active = updateVoiceActiveHint(session);
      const sortedProfiles = active ? [active, ...voiceProfiles.filter((p) => p !== active)] : voiceProfiles;
      for (const p of sortedProfiles) {
        const opt = document.createElement('option');
        opt.value = p.id;
        opt.textContent = formatCharacterOptionLabel(p, activeProfileId);
        dom.sVoice.appendChild(opt);
      }
      const customOpt = document.createElement('option');
      customOpt.value = '__custom__';
      customOpt.textContent = '＋ 新建自定义音色（选择 ckpt / pth / 参考音频）…';
      dom.sVoice.appendChild(customOpt);
      const selection = keepDraft ? draftSelection : String(session?.settings?.voiceProfileId || '');
      if (selection && selection !== '__custom__'
          && !voiceProfiles.some((p) => String(p.id) === selection)) {
        const missingOpt = document.createElement('option');
        missingOpt.value = selection;
        missingOpt.textContent = keepDraft ? '原音色已不可用（人设草稿已保留，请重新选择音色）' : '原音色已不可用，请重新选择音色';
        missingOpt.disabled = true;
        dom.sVoice.appendChild(missingOpt);
      }
      if (keepDraft) {
        dom.sVoice.value = draftSelection;
      } else if (session?.settings?.voiceProfileId) {
        dom.sVoice.value = String(session.settings.voiceProfileId);
      } else if (!voiceProfiles.length) {
        dom.sVoice.value = '__custom__';
      }
      const selVal = dom.sVoice.value;
      const selectedId = selVal && selVal !== '__custom__' ? Number(selVal) : null;
      const cleanOwnedProfile = selectedId && shared.promptOwnerId === selectedId
        && (dom.sSystem?.value || '').trim() === shared.promptBaseline.trim()
        && voiceProfiles.some((p) => p.id === selectedId);
      // A clean editor follows package updates; only an unsaved edit must retain
      // its old text. Otherwise Save could undo a newly scanned package prompt.
      if (!keepDraft || cleanOwnedProfile) {
        shared.applyProfilePromptToField(
          selectedId,
          { isCustomNew: selVal === '__custom__' },
        );
      }
      voiceSelectLoadedFor = session?.id ?? null;
    } catch (e) {
      if (!isCurrent()) return;
      if (!preserveDraft) {
        voiceSelectLoadedFor = null;
        dom.sVoice.innerHTML = `<option value="${VOICE_LIST_UNAVAILABLE}">加载失败，请先启动程序后重新打开此面板</option>`;
        dom.sVoice.value = VOICE_LIST_UNAVAILABLE;
      } else {
        // Let the rescan report a failed refresh rather than claiming success.
        throw e;
      }
    }
    if (syncCustomBox) {
      shared.syncCustomVoiceBox();
    }
    shared.onVoiceCatalogRefreshed?.();
  }

  async function handleRescanCharacters() {
    const dom = shared.dom;
    if (shared.isImporting() || dom.sVoiceRescan?.disabled) return;
    if (dom.sVoiceRescan) dom.sVoiceRescan.disabled = true;
    try {
      const res = await requestJson('/api/characters/rescan', { method: 'POST' }, { timeoutMs: 30000 });
      shared.invalidateScannedModels();
      try {
        await loadSessionVoiceSelect(getActive(), { preserveDraft: true });
      } finally {
        // Which packs were edited is unknown: refresh every cached portrait.
        shared.callbacks.onCharactersChanged?.(null);
      }
      if (dom.sVoice?.value === '__custom__') {
        await shared.populateScanOptions();
      }
      // The server names each rejected folder and why; the voice list shows the same notice.
      if (res?.catalog_warning) {
        showToast(res.catalog_warning, 'error');
      } else {
        const count = res?.discovered_count ?? 0;
        showToast(count > 0 ? `已扫描并同步 ${count} 个角色包` : '已完成扫描（未发现新的角色包文件夹）', 'success');
      }
    } catch (e) {
      console.error('扫描角色包失败:', e);
      showToast(rescanServerMessage(e) || '扫描角色包失败：现有角色包列表保持不变，请检查角色包目录后重试', 'error');
    } finally {
      if (dom.sVoiceRescan && !shared.isImporting()) dom.sVoiceRescan.disabled = false;
    }
  }

  return {
    reset,
    invalidateVoiceSelect,
    getActiveProfileId,
    getVoiceProfiles,
    clearActiveProfileIfMatches,
    clearFailedSwitchIfMatches,
    isActiveSwitchInUse,
    ensureSessionVoiceSelect,
    syncInitialSessionVoiceSelection,
    updateVoiceActiveHint,
    refreshActiveLoadedBadges,
    fetchVoiceProfiles,
    ensureSessionVoice,
    retryFailedSessionVoice,
    loadSessionVoiceSelect,
    handleRescanCharacters,
  };
}
