// @ts-check
// Voice Settings & Session Profile Controller Facade.
// Coordinates voice_catalog, voice_custom, and character_import_ui while owning
// session modal parameters, persona write-back, and clean listener lifecycle.
import { state, saveState, storageChangedByAnotherPage, getActive, DEFAULT_SESSION_SETTINGS } from '../store.js';
import { showToast } from '../ui.js';
import { requestJson } from '../api.js';
import { persistSession } from '../session_api.js';
import {
  FIRST_USE_VOICE_HINT,
  VOICE_LIST_UNAVAILABLE,
  createVoiceCatalog,
} from './voice_catalog.js';
import {
  PERSONA_MAX_CHARS,
  charCount,
  tooLongMessage,
  askOwnVoiceSameName,
  createVoiceCustom,
} from './voice_custom.js';
import {
  formatRedeemProgress,
  createCharacterImportUi,
} from './character_import_ui.js';
import { createVoiceWeights } from './voice_weights.js';
import { createVoiceAudition } from './voice_audition.js';
import { createVoiceExport } from './voice_export.js';
import { createCharacterMaker } from './character_maker.js';
import { createPersonaWriter } from './persona_writer.js';
import { createProfileFields } from './profile_fields.js';

export { FIRST_USE_VOICE_HINT, askOwnVoiceSameName, formatRedeemProgress };

const ADAPTIVE_VOICE_AUTO_HINT = '当前为自动模式，下方参数不生效；想手动调语速，请把上面的模式改成「固定参数模式」。';
const ADAPTIVE_VOICE_FIXED_HINT = '当前为固定参数模式，合成时使用下方参数。';

const EDITOR_FIELDS = [
  'sTitle', 'sVoice', 'sSystem', 'sVoiceLang', 'sPlayerRole', 'sTemp', 'sTopP', 'sMaxTokens', 'sFreq', 'sPres', 'sCtx',
  'sAiAdaptiveVoice', 'sTtsSpeed', 'sTtsTopK', 'sTtsTopP', 'sTtsTemp',
  'sCvName', 'sCvGpt', 'sCvSovits', 'sCvRef', 'sCvPromptText', 'sCvLang',
];

let _ttsSpeedDirty = false;
/** @type {string | null} */
let _ttsSpeedBaseline = null;
/** @type {number | null} */
let _ttsSpeedResetValue = null;
/** @type {string | null} */
let _ttsSpeedResetSnapped = null;
/** @type {Array<() => void>} */
let _disposers = [];
/** @type {ReturnType<typeof createVoiceAudition> | null} */
let audition = null;
/** @type {ReturnType<typeof createVoiceExport> | null} */
let packExport = null;
/** @type {ReturnType<typeof createCharacterMaker> | null} */
let maker = null;

const shared = {
  /** @type {((file: File) => Promise<void>) | null} A character card dropped on the window. */
  openCard: null,
  /** @type {Record<string, any>} */
  dom: {},
  /** @type {Record<string, any>} */
  callbacks: {},
  // 面板里人设框的初始值与对应角色，用于换角色时判断"有未保存的编辑"
  promptBaseline: '',
  /** @type {number | null} */
  promptOwnerId: null,
  promptSelection: '',
  editorRevision: 0,
  applyProfilePromptToField,
  handleVoiceSelectionChange,
  isSessionModalOpen,
  isImporting: () => importer.isBusy(),
  invalidateScannedModels: () => custom.invalidateScannedModels(),
  populateScanOptions: () => custom.populateScanOptions(),
  syncCustomVoiceBox: () => custom.syncCustomVoiceBox(),
  syncVoiceDeleteButton: () => custom.syncVoiceDeleteButton(),
  syncVoiceWeights: () => { weights.sync(); packExport?.sync(); },
  onVoiceCatalogRefreshed: () => { void audition?.onCharacterChange(getSelectedAuditionCharacterId(), { force: true }); },
};

const catalog = createVoiceCatalog(shared);
const custom = createVoiceCustom(shared, catalog);
const weights = createVoiceWeights(shared, catalog, custom.scanModels);
const importer = createCharacterImportUi(shared, catalog);
const profileFields = createProfileFields({ shared, catalog, showToast });

/**
 * @param {any} el
 * @param {string} type
 * @param {(...args: any[]) => any} fn
 */
function listen(el, type, fn) {
  if (!el?.addEventListener) return;
  el.addEventListener(type, fn);
  _disposers.push(() => el?.removeEventListener?.(type, fn));
}

function isSessionModalOpen() {
  const modal = shared.dom.sessionModal;
  return Boolean(modal && !modal.hidden && !modal.classList?.contains('hidden'));
}

function syncAdaptiveVoiceControls() {
  const dom = shared.dom;
  const isAuto = dom.sAiAdaptiveVoice ? dom.sAiAdaptiveVoice.value !== 'false' : true;
  for (const slider of [dom.sTtsSpeed, dom.sTtsTopK, dom.sTtsTopP, dom.sTtsTemp]) {
    if (slider) slider.disabled = isAuto;
  }
  if (dom.sAiAdaptiveVoiceHint) {
    dom.sAiAdaptiveVoiceHint.textContent = isAuto ? ADAPTIVE_VOICE_AUTO_HINT : ADAPTIVE_VOICE_FIXED_HINT;
  }
}

function syncRangeLabels() {
  const dom = shared.dom;
  if (dom.sTempVal && dom.sTemp) dom.sTempVal.textContent = Number(dom.sTemp.value).toFixed(2);
  if (dom.sTopPVal && dom.sTopP) dom.sTopPVal.textContent = Number(dom.sTopP.value).toFixed(2);
  if (dom.sFreqVal && dom.sFreq) dom.sFreqVal.textContent = Number(dom.sFreq.value).toFixed(1);
  if (dom.sPresVal && dom.sPres) dom.sPresVal.textContent = Number(dom.sPres.value).toFixed(1);
  if (dom.sCtxVal && dom.sCtx) dom.sCtxVal.textContent = dom.sCtx.value;
  if (dom.sTtsSpeedVal && dom.sTtsSpeed) dom.sTtsSpeedVal.textContent = Number(dom.sTtsSpeed.value).toFixed(2);
  if (dom.sTtsTopKVal && dom.sTtsTopK) dom.sTtsTopKVal.textContent = dom.sTtsTopK.value;
  if (dom.sTtsTopPVal && dom.sTtsTopP) dom.sTtsTopPVal.textContent = Number(dom.sTtsTopP.value).toFixed(2);
  if (dom.sTtsTempVal && dom.sTtsTemp) dom.sTtsTempVal.textContent = Number(dom.sTtsTemp.value).toFixed(2);

  const sliders = [
    dom.sTemp, dom.sTopP, dom.sFreq, dom.sPres, dom.sCtx,
    dom.sTtsSpeed, dom.sTtsTopK, dom.sTtsTopP, dom.sTtsTemp,
  ];
  for (const r of sliders) {
    if (r) {
      const pct = ((r.value - r.min) / (r.max - r.min)) * 100;
      r.style.setProperty('--fill', `${pct}%`);
    }
  }
}

/** 把指定角色的人设提示词填进人设框，并记录基线（不改动角色数据本身）。 */
function applyProfilePromptToField(profileId, { isCustomNew = false } = {}) {
  const dom = shared.dom;
  const prof = catalog.getVoiceProfiles().find((p) => p.id === profileId);
  const text = (prof && prof.system_prompt) || '';
  shared.promptBaseline = text;
  shared.promptOwnerId = profileId ?? null;
  shared.promptSelection = isCustomNew ? '__custom__' : profileId == null ? '' : String(profileId);
  profileFields.show(isCustomNew ? null : shared.promptOwnerId);
  if (dom.sSystem) {
    dom.sSystem.value = text;
    dom.sSystem.disabled = !prof && !isCustomNew;
    dom.sSystem.placeholder = prof
      ? `编辑「${prof.name}」的人设提示词，保存后写回角色包并对该角色的所有会话生效…`
      : (isCustomNew
        ? '可选：在此填写新建自定义音色的人设提示词，创建时将自动保存…'
        : '当前会话未绑定角色，请先在上方选择角色音色后再编辑人设提示词…');
  }
}

/**
 * 面板里换角色时，人设框立刻换成新角色的那一份。
 * 框里若有未保存的编辑先确认并允许回退选择 —— 否则保存时会把上一个角色的
 * 文字写进新角色的包里，那是静默的数据损坏。
 */
function syncSystemPromptToSelectedVoice() {
  const dom = shared.dom;
  if (!dom.sSystem || !dom.sVoice) return;
  const raw = dom.sVoice.value;
  const isCustomNew = raw === '__custom__';
  const id = raw && !isCustomNew ? Number(raw) : null;
  if (raw === shared.promptSelection) return;
  const current = (dom.sSystem.value || '').trim();
  if (current !== shared.promptBaseline.trim()
      && !window.confirm('人设提示词有未保存的修改，切换角色会覆盖它。仍要切换吗？')) {
    dom.sVoice.value = shared.promptSelection;
    return;
  }
  applyProfilePromptToField(id, { isCustomNew });
}

function getSelectedAuditionCharacterId() {
  const raw = shared.dom.sVoice?.value;
  if (!raw || raw === '__custom__' || raw === VOICE_LIST_UNAVAILABLE) return null;
  const id = Number(raw);
  return Number.isInteger(id) && id > 0 ? id : null;
}

function handleVoiceSelectionChange() {
  syncSystemPromptToSelectedVoice();
  custom.syncCustomVoiceBox();
  void audition?.onCharacterChange(getSelectedAuditionCharacterId());
}

const editorSnapshot = () => JSON.stringify(EDITOR_FIELDS.map((key) => shared.dom[key]?.value));

async function handleSaveSessionSettings() {
  const dom = shared.dom;
  const callbacks = shared.callbacks;
  if (dom.sSave?.disabled) return;
  const s = getActive();
  if (!s) return;
  const editor = shared.editorRevision;
  const submitted = editorSnapshot();
  const sameEditor = () => getActive() === s && editor === shared.editorRevision;
  if (dom.sSave) dom.sSave.disabled = true;
  try {
    // Saving now would cancel the page's re-read after the player came back and post its old copy.
    await callbacks.waitForSessionRefresh?.();
    if (!state.sessions.includes(s)) {
      showToast('当前会话已不存在，设置未保存。', 'error');
      return;
    }
    const voiceProfiles = catalog.getVoiceProfiles();
    if (dom.sVoice.value === '__custom__') {
      const isFirstUseUntouchedCustom = !voiceProfiles.length
        && !s.settings?.voiceProfileId
        && !(dom.sCvName?.value || '').trim()
        && !(dom.sCvPromptText?.value || '').trim()
        && !(dom.sSystem?.value || '').trim();
      if (!isFirstUseUntouchedCustom) {
        showToast('请先点击「创建并绑定」完成新音色的创建，再保存会话参数。填写的内容已保留。', 'info');
        return;
      }
    }
    const maxTokens = Number(dom.sMaxTokens.value);
    if (!String(dom.sMaxTokens.value).trim() || !Number.isInteger(maxTokens) || maxTokens < 16 || maxTokens > 32768) {
      showToast('「最大生成长度」请填 16 到 32768 之间的整数，设置未保存。', 'error');
      return;
    }
    // Closing the panel would drop weight files that were picked but not saved with their own button.
    if (weights.hasPending() && !(await weights.saveWeights())) return;
    if (profileFields.pending().length && !(await profileFields.save())) return;
    if (!state.sessions.includes(s)) return;
    callbacks.invalidateSessionSync?.();
    const voiceListUnavailable = dom.sVoice.value === VOICE_LIST_UNAVAILABLE;
    let profileId = dom.sVoice.value && dom.sVoice.value !== '__custom__'
      ? Number(dom.sVoice.value)
      : null;
    if (voiceListUnavailable) profileId = s.settings?.voiceProfileId ?? null;
    const previousProfileId = s.settings?.voiceProfileId ?? null;
    const missingBinding = !voiceListUnavailable && profileId === s.settings?.voiceProfileId
      && profileId && !voiceProfiles.some((p) => p.id === profileId)
      && shared.promptOwnerId === profileId && (dom.sSystem?.value || '').trim() === shared.promptBaseline.trim();
    if (!voiceListUnavailable && profileId
        && !missingBinding && (shared.promptOwnerId !== profileId || !voiceProfiles.some((p) => p.id === profileId))) {
      showToast('人设草稿与当前角色不一致，已保留编辑内容。请重新选择对应角色后再保存。', 'error');
      return;
    }
    const persona = (dom.sSystem?.value || '').trim();
    const targetProfile = !voiceListUnavailable && !missingBinding && profileId
      ? voiceProfiles.find((p) => p.id === profileId)
      : null;
    if (targetProfile && persona !== (targetProfile.system_prompt || '').trim() && charCount(persona) > PERSONA_MAX_CHARS) {
      showToast(`${tooLongMessage('角色人设', PERSONA_MAX_CHARS, persona)}设置未保存。`, 'error');
      return;
    }
    const nextTitle = (dom.sTitle?.value || '').trim();
    if (nextTitle) {
      s.title = nextTitle;
    }
    if (dom.smTitle) dom.smTitle.textContent = `· ${s.title}`;
    const ttsSpeedChanged = _ttsSpeedDirty
      || _ttsSpeedBaseline === null
      || String(dom.sTtsSpeed.value) !== _ttsSpeedBaseline;
    const nextTtsSpeed = _ttsSpeedResetValue !== null && String(dom.sTtsSpeed.value) === _ttsSpeedResetSnapped
      ? _ttsSpeedResetValue
      : Number(dom.sTtsSpeed.value);
    s.settings = {
      ...s.settings,
      voiceProfileId: profileId,
      // An outfit belongs to one character; another character starts in its default.
      ...(profileId !== previousProfileId ? { advOutfit: '' } : {}),
      temperature: Number(dom.sTemp.value),
      topP: Number(dom.sTopP.value),
      maxTokens,
      freqPenalty: Number(dom.sFreq.value),
      presPenalty: Number(dom.sPres.value),
      maxContext: Number(dom.sCtx.value),
      aiAdaptiveVoice: dom.sAiAdaptiveVoice.value === 'true',
      ttsSpeed: ttsSpeedChanged ? nextTtsSpeed : s.settings.ttsSpeed,
      ttsTopK: Math.round(Number(dom.sTtsTopK.value)),
      ttsTopP: Number(dom.sTtsTopP.value),
      ttsTemperature: Number(dom.sTtsTemp.value),
    };
    if (profileId !== null || previousProfileId !== null) delete s.characterName;
    s.updatedAt = Math.max(Date.now(), (s.updatedAt || 0) + 1);
    const version = (s.unconfirmedSettingsVersion || 0) + 1;
    s.unconfirmedSettingsVersion = version;
    const localSaved = saveState();

    // 人设提示词属于角色、不属于会话：写回角色包 manifest.json，DB 镜像由后端刷新
    const { note: promptNote, confirmed: promptConfirmed, failed: promptFailed } = missingBinding
      ? { note: '；原音色已不可用，音色绑定已保留，请重新选择音色', confirmed: true, failed: '' }
      : voiceListUnavailable
      ? { note: '；角色列表未能加载，角色绑定与人设保持不变', confirmed: false, failed: '' }
      : await saveCharacterPrompt(profileId, editor);

    let syncNote = '';
    let syncErr = '';
    const pausedByOtherPage = storageChangedByAnotherPage();
    if (pausedByOtherPage) {
      syncNote = '；当前网页已暂停保存，设置未提交到本机服务';
    } else {
      try {
        // The session may have been deleted while its character prompt was saving.
        if (state.sessions.includes(s)) {
          await persistSession(s);
          if (s.unconfirmedSettingsVersion === version) {
            delete s.unconfirmedSettingsVersion;
            saveState();
          }
        }
      } catch (err) {
        syncErr = String(err?.message || err).replace(/[。.]$/, '');
        syncNote = `；本机服务尚未确认保存：${syncErr}`;
      }
    }

    const editorUnchanged = sameEditor() && editorSnapshot() === submitted;
    if (editorUnchanged && dom.sTitle) {
      dom.sTitle.value = s.title;
    }
    if (editorUnchanged && promptConfirmed && !syncNote && callbacks.closeModal) {
      callbacks.closeModal(dom.sessionModal);
    }
    if (callbacks.renderSidebar) callbacks.renderSidebar();
    if (callbacks.renderHeader) callbacks.renderHeader();
    const draftNote = sameEditor() && !editorUnchanged ? '；保存期间新增的修改已保留在面板中，请再次保存' : '';
    const nextName = catalog.getVoiceProfiles().find((p) => p.id === profileId)?.name;
    // A note-free save ends with 。; notes start with ；, so the lead drops its 。 before them.
    const lead = nextName && profileId !== previousProfileId ? `已换上「${nextName}」`
      : !syncNote ? '设置已保存' : localSaved && !pausedByOtherPage ? '设置已在本页保存' : '设置已在本页生效';
    const notes = `${promptNote}${syncNote}${draftNote}`;
    // With a usable binding, a confirmed persona note can only be a successful write-back.
    const personaSaved = promptConfirmed && !missingBinding;
    if (promptFailed) {
      const msg = (pausedByOtherPage || !localSaved)
        ? (syncErr && syncErr === promptFailed
          ? `人设和其他会话设置都未保存：${promptFailed}`
          : `人设没有保存：${promptFailed}。其他会话设置也未保存${syncNote}`)
        : !syncNote
        ? `人设没有保存：${promptFailed}。其他会话设置已保存`
        : syncErr === promptFailed
        ? `人设没有保存，本机服务也尚未确认其他会话设置：${promptFailed}`
        : `人设没有保存：${promptFailed}${syncNote}`;
      showToast(`${msg}${draftNote}`, 'error');
    } else {
      showToast(
        notes ? `${lead}${notes}` : `${lead}。`,
        syncNote || draftNote || (promptNote && !personaSaved) ? 'info' : 'success',
      );
    }
    if (getActive() === s) catalog.ensureSessionVoice(s, { silent: true });
  } finally {
    if (dom.sSave) dom.sSave.disabled = false;
  }
}

/**
 * 保存当前音色的人设；属于角色包时由接口写回 manifest。失败时保留面板中的编辑内容。
 * @param {number | null} profileId
 * @param {number} editor
 */
async function saveCharacterPrompt(profileId, editor) {
  const dom = shared.dom;
  const result = (note = '', confirmed = true, failed = '') => ({ note, confirmed, failed });
  if (!dom.sSystem) return result();
  if (!profileId) {
    return (dom.sSystem.value || '').trim()
      ? result('；当前会话未绑定角色，人设改动未保存', false, '当前会话未绑定角色') : result();
  }
  const voiceProfiles = catalog.getVoiceProfiles();
  const prof = voiceProfiles.find((p) => p.id === profileId);
  const text = (dom.sSystem.value || '').trim();
  if (shared.promptOwnerId !== profileId) return result('；人设草稿属于另一个角色，未写入角色包', false);
  if (!prof) return result('；找不到对应角色包，人设改动未保存', false);
  // Unchanged first: a character created without a persona must still save its session.
  if (text === (prof.system_prompt || '').trim()) return result();
  if (!text) return result('；人设提示词不能为空，未改动角色包', false, '人设提示词不能为空');
  try {
    const saved = await requestJson(`/api/characters/${profileId}/system-prompt`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ system_prompt: text }),
    });
    prof.system_prompt = text;
    // Rescanning may have replaced the profile objects while this request was pending.
    const currentProfile = catalog.getVoiceProfiles().find((p) => p.id === profileId);
    if (currentProfile) currentProfile.system_prompt = text;
    // Compare later edits with what was actually saved, including reverting to the old text.
    if (editor === shared.editorRevision && shared.promptOwnerId === profileId) {
      shared.promptBaseline = text;
    }
    return result(saved?.manifest_path
      ? `；人设已写回角色包「${prof.name}」`
      : `；人设已保存至音色「${prof.name}」`);
  } catch (e) {
    return result(`；人设写入角色包失败：${e.message || e}`, false, String(e.message || e).replace(/[。.]$/, ''));
  }
}

export function disposeVoiceSettings() {
  for (const off of _disposers.splice(0)) off();
  audition?.dispose();
  audition = null;
  packExport?.dispose();
  packExport = null;
  maker?.dispose();
  maker = null;
  importer.clearDropOverlay();
  importer.reset();
  custom.reset();
  weights.reset();
  profileFields.reset();
  catalog.reset();
  shared.promptBaseline = '';
  shared.promptOwnerId = null;
  shared.promptSelection = '';
  _ttsSpeedDirty = false;
  _ttsSpeedBaseline = null;
  _ttsSpeedResetValue = null;
  _ttsSpeedResetSnapped = null;
  shared.editorRevision += 1;
}

export function invalidateScannedModels() {
  custom.invalidateScannedModels();
}

/** 引擎目录换了：「角色与会话」下次显示时重新读取音色与模型下拉框。 */
export function invalidateEngineDirectoryScan() {
  custom.invalidateScannedModels();
  catalog.invalidateVoiceSelect();
}

async function handleCharacterCreated(data) {
  const dom = shared.dom;
  const callbacks = shared.callbacks;
  const newId = data?.character_id;
  if (newId == null) return;
  shared.invalidateScannedModels();
  try {
    await catalog.loadSessionVoiceSelect(getActive(), { preserveDraft: true, syncCustomBox: false });
  } finally {
    callbacks.onCharactersChanged?.([newId]);
  }
  if (dom.sVoice) dom.sVoice.value = String(newId);
  applyProfilePromptToField(Number(newId));
  custom.syncCustomVoiceBox();
  void audition?.onCharacterChange(Number(newId), { force: true });
  const active = getActive();
  if (active && state.sessions.includes(active)) {
    callbacks.invalidateSessionSync?.();
    active.settings.voiceProfileId = Number(newId);
    delete active.characterName;
    active.settings.advOutfit = '';
    active.updatedAt = Math.max(Date.now(), (active.updatedAt || 0) + 1);
    const version = (active.unconfirmedSettingsVersion || 0) + 1;
    active.unconfirmedSettingsVersion = version;
    saveState();
    if (!storageChangedByAnotherPage()) {
      try {
        await persistSession(active);
        if (active.unconfirmedSettingsVersion === version) {
          delete active.unconfirmedSettingsVersion;
          saveState();
        }
      } catch {
        // Keep local binding; sync retries later.
      }
    }
    callbacks.renderSidebar?.();
    callbacks.renderHeader?.();
    catalog.ensureSessionVoice(active, { silent: true });
  }
}

export function initVoiceSettings(dom, callbacks = {}) {
  disposeVoiceSettings();

  shared.dom = dom;
  shared.callbacks = callbacks;
  custom.syncVoiceDeleteButton();
  if (dom.sVoiceAudition || dom.sVoiceAuditionPanel) {
    audition = createVoiceAudition({
      toggleBtn: dom.sVoiceAudition,
      panel: dom.sVoiceAuditionPanel,
      getCharacterId: getSelectedAuditionCharacterId,
      requestJson,
      showToast,
    });
  }
  const exportPanel = dom.sVoiceExport?.ownerDocument?.getElementById?.('sVoiceExportPanel');
  if (exportPanel) {
    packExport = createVoiceExport({
      toggleBtn: dom.sVoiceExport,
      panel: exportPanel,
      getProfile: () => catalog.getVoiceProfiles().find((p) => Number(p.id) === getSelectedAuditionCharacterId()),
      requestJson,
      showToast,
    });
  }
  if (dom.sVoiceCreate || dom.sVoiceCreatePanel) {
    maker = createCharacterMaker({
      toggleBtn: dom.sVoiceCreate,
      panel: dom.sVoiceCreatePanel,
      onCreated: handleCharacterCreated,
      showToast,
    });
    shared.openCard = maker.fillFromCard;
  }

  if (dom.sSystem?.parentNode) {
    const writer = createPersonaWriter({
      textarea: dom.sSystem,
      getName: () => (dom.sVoice?.value === '__custom__'
        ? (dom.sCvName?.value || '').trim()
        : catalog.getVoiceProfiles().find((p) => p.id === shared.promptOwnerId)?.name || ''),
      showToast,
    });
    dom.sSystem.parentNode.appendChild(writer.element);
    _disposers.push(writer.destroy);
  }

  listen(dom.sVoice, 'change', handleVoiceSelectionChange);
  listen(dom.sVoiceLang, 'change', profileFields.onInput);
  listen(dom.sPlayerRole, 'input', profileFields.onInput);
  importer.bindListeners(listen);
  listen(dom.sVoiceRescan, 'click', catalog.handleRescanCharacters);
  listen(dom.sVoiceDelete, 'click', custom.deleteVoiceProfile);
  listen(dom.sCvCreate, 'click', custom.createCustomVoice);
  listen(dom.sAiAdaptiveVoice, 'change', syncAdaptiveVoiceControls);

  const sliders = [
    dom.sTemp, dom.sTopP, dom.sFreq, dom.sPres, dom.sCtx,
    dom.sTtsSpeed, dom.sTtsTopK, dom.sTtsTopP, dom.sTtsTemp,
  ];
  for (const r of sliders) {
    listen(r, 'input', syncRangeLabels);
  }
  const markTtsSpeedDirty = () => {
    _ttsSpeedDirty = true;
    _ttsSpeedResetValue = null;
    _ttsSpeedResetSnapped = null;
  };
  listen(dom.sTtsSpeed, 'input', markTtsSpeedDirty);
  listen(dom.sTtsSpeed, 'change', markTtsSpeedDirty);

  listen(dom.sReset, 'click', () => {
    // 人设提示词属于角色包、不属于会话参数，重置只恢复推理参数，不抹人设
    dom.sTemp.value = DEFAULT_SESSION_SETTINGS.temperature;
    dom.sTopP.value = DEFAULT_SESSION_SETTINGS.topP;
    dom.sFreq.value = DEFAULT_SESSION_SETTINGS.freqPenalty;
    dom.sPres.value = DEFAULT_SESSION_SETTINGS.presPenalty;
    dom.sMaxTokens.value = DEFAULT_SESSION_SETTINGS.maxTokens;
    dom.sCtx.value = DEFAULT_SESSION_SETTINGS.maxContext;
    dom.sAiAdaptiveVoice.value = String(DEFAULT_SESSION_SETTINGS.aiAdaptiveVoice !== false);
    // 语速回到所选角色包的默认语速（新会话也是从它起步），角色包没写时才用全局默认
    const selectedVoiceId = dom.sVoice?.value === VOICE_LIST_UNAVAILABLE
      ? getActive()?.settings?.voiceProfileId
      : dom.sVoice?.value;
    const packSpeed = Number(catalog.getVoiceProfiles().find((p) => String(p.id) === String(selectedVoiceId))?.default_tts_speed);
    const resetSpeed = Number.isFinite(packSpeed) && packSpeed > 0 ? packSpeed : DEFAULT_SESSION_SETTINGS.ttsSpeed;
    dom.sTtsSpeed.value = resetSpeed;
    _ttsSpeedDirty = true;
    _ttsSpeedResetValue = resetSpeed;
    _ttsSpeedResetSnapped = String(dom.sTtsSpeed.value);
    dom.sTtsTopK.value = DEFAULT_SESSION_SETTINGS.ttsTopK;
    dom.sTtsTopP.value = DEFAULT_SESSION_SETTINGS.ttsTopP;
    dom.sTtsTemp.value = DEFAULT_SESSION_SETTINGS.ttsTemperature;
    syncRangeLabels();
    syncAdaptiveVoiceControls();
  });

  listen(dom.sSave, 'click', handleSaveSessionSettings);

  if (dom.sessionModal) {
    dom.sessionModal.querySelectorAll('[data-close]').forEach((btn) => {
      listen(btn, 'click', () => {
        audition?.stop();
        if (shared.callbacks.closeModal) shared.callbacks.closeModal(dom.sessionModal);
      });
    });
  }

  return { dispose: disposeVoiceSettings };
}

export function getActiveProfileId() {
  return catalog.getActiveProfileId();
}

export function getVoiceProfiles() {
  return catalog.getVoiceProfiles();
}

/** The persona text that has been edited but not saved, with the character it was written for. */
export function unsavedPersona() {
  const text = shared.dom?.sSystem?.value || '';
  return text.trim() === shared.promptBaseline.trim() ? null : { text, voice: shared.promptSelection };
}

/** Which of 「配音语言」 and 「你在故事里是谁」 are not saved yet; they are still there when the panel opens again. */
export const unsavedProfileFields = () => profileFields.pending();

export function cancelSessionSettingsLoad() {
  shared.editorRevision += 1;
  audition?.stop();
  importer.clearDropOverlay();
}

export function ensureSessionVoiceSelect() {
  return catalog.ensureSessionVoiceSelect();
}

export async function openSessionSettings() {
  const dom = shared.dom;
  const callbacks = shared.callbacks;
  catalog.invalidateVoiceSelect();
  const s = getActive();
  if (!s) return;
  const revision = ++shared.editorRevision;
  if (dom.smTitle) dom.smTitle.textContent = `· ${s.title}`;
  if (dom.sTitle) dom.sTitle.value = s.title || '';
  catalog.syncInitialSessionVoiceSelection(s);
  applyProfilePromptToField(s.settings?.voiceProfileId ?? null);
  if (dom.sSystem) {
    // 人设提示词是角色级数据，权威源在角色包；这里只展示当前绑定角色的那一份
    if (!catalog.getVoiceProfiles().length) {
      try { await catalog.fetchVoiceProfiles(); } catch (_) { /* 下面按空值处理 */ }
    }
    if (getActive() !== s || revision !== shared.editorRevision) return;
    const cleanPrompt = (dom.sSystem.value || '').trim() === shared.promptBaseline.trim();
    if (cleanPrompt) {
      applyProfilePromptToField(s.settings?.voiceProfileId ?? null);
    }
  }
  if (dom.sTemp) dom.sTemp.value = s.settings.temperature;
  if (dom.sTopP) dom.sTopP.value = s.settings.topP;
  if (dom.sFreq) dom.sFreq.value = s.settings.freqPenalty;
  if (dom.sPres) dom.sPres.value = s.settings.presPenalty;
  if (dom.sMaxTokens) dom.sMaxTokens.value = s.settings.maxTokens;
  if (dom.sCtx) dom.sCtx.value = s.settings.maxContext;
  if (dom.sAiAdaptiveVoice) dom.sAiAdaptiveVoice.value = String(s.settings.aiAdaptiveVoice !== false);
  if (dom.sTtsSpeed) {
    dom.sTtsSpeed.value = s.settings.ttsSpeed;
    _ttsSpeedBaseline = String(dom.sTtsSpeed.value);
  } else {
    _ttsSpeedBaseline = null;
  }
  _ttsSpeedDirty = false;
  _ttsSpeedResetValue = null;
  _ttsSpeedResetSnapped = null;
  if (dom.sTtsTopK) dom.sTtsTopK.value = s.settings.ttsTopK;
  if (dom.sTtsTopP) dom.sTtsTopP.value = s.settings.ttsTopP;
  if (dom.sTtsTemp) dom.sTtsTemp.value = s.settings.ttsTemperature;
  syncRangeLabels();
  syncAdaptiveVoiceControls();
  catalog.syncInitialSessionVoiceSelection(s);
  if (callbacks.openModal) callbacks.openModal(dom.sessionModal);
  // Opening the shared center starts a background catalog refresh. Start the
  // editor's own read afterwards so its render uses the newest catalog owner.
  catalog.loadSessionVoiceSelect(s);
}

export async function fetchVoiceProfiles(options = {}) {
  return catalog.fetchVoiceProfiles(options);
}

export function ensureSessionVoice(session, options = {}) {
  return catalog.ensureSessionVoice(session, options);
}

export function retryFailedSessionVoice() {
  return catalog.retryFailedSessionVoice();
}

export async function loadSessionVoiceSelect(session, options = {}) {
  return catalog.loadSessionVoiceSelect(session, options);
}

export async function populateScanOptions() {
  return custom.populateScanOptions();
}

export async function createCustomVoice() {
  return custom.createCustomVoice();
}

export async function handleRescanCharacters() {
  return catalog.handleRescanCharacters();
}

export async function deleteVoiceProfile() {
  return custom.deleteVoiceProfile();
}
