// @ts-check
// Custom Voice Controller: model scan options, custom voice creation,
// duplicate-name resolution dialog, and voice profile deletion.
import { state, saveState, storageChangedByAnotherPage, getActive } from '../store.js';
import { showToast } from '../ui.js';
import { requestJson } from '../api.js';
import { persistSession } from '../session_api.js';
import { openModal, closeModal } from '../settings_ui.js';
import { isBuiltinCharacter, isUnweightedPackCharacter } from '../adv/shiori_chat.js';
import { serverMessage } from './voice_catalog.js';

// The server's limits (characters.py, voice.py); code points, as Pydantic counts them.
export const PERSONA_MAX_CHARS = 20000;
export const VOICE_NAME_MAX_CHARS = 100;
export const PROMPT_TEXT_MAX_CHARS = 500;

/** @param {string} text @returns {number} */
export const charCount = (text) => [...text].length;

/**
 * @param {string} field
 * @param {number} max
 * @param {string} text
 * @returns {string}
 */
export function tooLongMessage(field, max, text) {
  return `「${field}」最多 ${max} 字，现在有 ${charCount(text)} 字，请删减后再保存。`;
}

/**
 * A package named like a voice the user made: keep both (the default) or let the package replace it.
 * @param {any} data
 * @returns {Promise<'keep_both' | 'replace' | null>}
 */
export function askOwnVoiceSameName(data) {
  const names = Array.isArray(data?.names) && data.names.length ? data.names : ['该音色'];
  const suffix = typeof data?.suffix === 'string' ? data.suffix : '（自建）';
  const list = names.map((name) => `「${name}」`).join('、');
  const renamed = names.map((name) => `「${name}${suffix}」`).join('、');
  const doc = globalThis.document;
  const modal = doc?.getElementById?.('ownVoiceClashModal');
  const text = doc?.getElementById?.('ownVoiceClashText');
  const keepBtn = doc?.getElementById?.('ownVoiceClashKeep');
  const replaceBtn = doc?.getElementById?.('ownVoiceClashReplace');
  if (!modal || !text || !keepBtn || !replaceBtn) {
    if (window.confirm(`你自己建的音色${list}和这个角色包同名。\n\n点「确定」两个都保留：你的音色改名为${renamed}，人设和声音都不变。\n点「取消」再选是否用角色包替换它。`)) {
      return Promise.resolve('keep_both');
    }
    return Promise.resolve(window.confirm(`用角色包替换你自己建的${list}吗？你写的人设会被角色包的覆盖。`) ? 'replace' : null);
  }
  text.textContent = `你自己建的音色${list}和这个角色包同名。选「两个都保留」，你的音色会改名为${renamed}，人设和声音都不变；选「用角色包替换」，角色包会覆盖它和你写的人设。`;
  return new Promise((resolve) => {
    const closers = [...modal.querySelectorAll('[data-close]')];
    /** @param {'keep_both' | 'replace' | null} choice */
    const finish = (choice) => {
      keepBtn.removeEventListener('click', onKeep);
      replaceBtn.removeEventListener('click', onReplace);
      closers.forEach((btn) => btn.removeEventListener('click', onCancel));
      closeModal(modal);
      resolve(choice);
    };
    const onKeep = () => finish('keep_both');
    const onReplace = () => finish('replace');
    const onCancel = () => finish(null);
    keepBtn.addEventListener('click', onKeep);
    replaceBtn.addEventListener('click', onReplace);
    closers.forEach((btn) => btn.addEventListener('click', onCancel));
    openModal(modal, { focus: keepBtn });
  });
}

/**
 * File names, with the folder added where two files share a name.
 * @param {{ name: string, path: string }[]} files
 * @returns {string[]}
 */
export function modelFileLabels(files) {
  const tally = (/** @type {string[]} */ keys) => keys.reduce((m, k) => m.set(k, (m.get(k) || 0) + 1), new Map());
  const nameCounts = tally(files.map((file) => file.name));
  const labels = files.map((file) => {
    if (nameCounts.get(file.name) <= 1) return file.name;
    const dir = file.path.split(/[\\/]+/).at(-2);
    return dir ? `${dir} / ${file.name}` : file.path;
  });
  const labelCounts = tally(labels);
  return labels.map((label, i) => (labelCounts.get(label) > 1 ? files[i].path : label));
}

/**
 * @param {any} shared
 * @param {any} catalog
 */
export function createVoiceCustom(shared, catalog) {
  /** @type {any} */
  let scannedModels = null;
  /** @type {Promise<any> | null} */
  let scanRequest = null;
  /** @type {Promise<void> | null} */
  let pendingScan = null;
  let scanRevision = 0;
  let isDeletingVoice = false;

  function reset() {
    isDeletingVoice = false;
  }

  function invalidateScannedModels() {
    scannedModels = null;
    scanRequest = null;
    pendingScan = null;
    scanRevision += 1;
  }

  /** The scan result, read once until invalidateScannedModels(). @returns {Promise<any>} */
  async function scanModels() {
    if (scannedModels) return scannedModels;
    if (scanRequest) return scanRequest;
    const request = requestJson('/api/voice/scan-models', {}, { timeoutMs: 60000 });
    scanRequest = request;
    try {
      const models = await request;
      if (scanRequest === request) scannedModels = models;
      return models;
    } finally {
      if (scanRequest === request) scanRequest = null;
    }
  }

  function syncVoiceDeleteButton() {
    const dom = shared.dom;
    const id = Number(dom.sVoice?.value);
    const profiles = catalog.getVoiceProfiles();
    const selected = profiles.find((p) => p.id === id);
    const builtin = isBuiltinCharacter(selected);
    if (dom.sVoiceDelete) {
      dom.sVoiceDelete.hidden = builtin;
      dom.sVoiceDelete.disabled = isDeletingVoice || !id || !selected || builtin;
    }
  }

  function syncLightPackNotice() {
    const dom = shared.dom;
    const note = dom.sVoiceLightPackNote;
    if (!note) return;
    const raw = dom.sVoice?.value;
    const id = raw && raw !== '__custom__' ? Number(raw) : 0;
    const selected = id ? catalog.getVoiceProfiles().find((p) => p.id === id) : null;
    const show = isUnweightedPackCharacter(selected);
    note.classList.toggle('hidden', !show);
    if (!show) return;
    note.style.marginTop = '8px';
    const doc = note.ownerDocument || globalThis.document;
    note.innerHTML = '';
    const title = doc.createElement('strong');
    title.textContent = '这个角色包不含语音权重，需要自己配置 GPT/SoVITS 权重';
    const body = doc.createElement('p');
    body.textContent = '现在是文字角色，聊天只出文字。有训练好的权重时，在下面选好 .ckpt（GPT）和 .pth（SoVITS）再点「保存权重」，角色就能开口说话。';
    note.append(title, body);
  }

  function syncCustomVoiceBox() {
    syncVoiceDeleteButton();
    syncLightPackNotice();
    shared.syncVoiceWeights?.();
    const dom = shared.dom;
    if (!dom.sVoice || !dom.sCustomVoiceBox) return;
    const show = dom.sVoice.value === '__custom__';
    dom.sCustomVoiceBox.classList.toggle('hidden', !show);
    if (show) populateScanOptions();
  }

  async function populateScanOptions() {
    if (pendingScan) return pendingScan;
    const revision = scanRevision;
    const dom = shared.dom;
    const pending = refreshScanOptions(revision, dom);
    pendingScan = pending;
    try { await pending; }
    finally { if (pendingScan === pending) pendingScan = null; }
  }

  /**
   * @param {number} revision
   * @param {Record<string, any>} dom
   */
  async function refreshScanOptions(revision, dom) {
    const isCurrent = () => revision === scanRevision && dom === shared.dom;
    const fill = (sel, list, emptyHint, hidden = 0) => {
      if (!sel) return;
      const previous = sel.value;
      const stillAvailable = list.some((file) => file.path === previous);
      const needsChoice = !stillAvailable && (previous || (sel.options || sel.children).length > 0);
      sel.innerHTML = '';
      if (!list.length || needsChoice) {
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = previous && !stillAvailable ? '（原选文件未扫描到，请重新选择）'
          : list.length ? '（请选择模型或参考音频文件）' : emptyHint;
        sel.appendChild(opt);
      }
      const labels = modelFileLabels(list);
      list.forEach((file, i) => {
        const opt = document.createElement('option');
        opt.value = file.path;
        opt.title = file.path;
        opt.textContent = labels[i];
        sel.appendChild(opt);
      });
      if (hidden > 0) {
        const more = document.createElement('option');
        more.value = '';
        more.disabled = true;
        more.textContent = `（还有 ${hidden} 个没列出，只显示前 ${list.length} 个；把要用的文件放进 data 文件夹会排在最前面）`;
        sel.appendChild(more);
      }
      sel.value = stillAvailable ? previous : needsChoice ? '' : list[0]?.path || '';
    };
    try {
      const models = await scanModels();
      if (!isCurrent()) return;
      const hidden = models.hidden || {};
      fill(dom.sCvGpt, models.gpt_weights || [], '（未扫描到 .ckpt 文件；请先在「设置中心 → 语音服务」选择引擎目录）', hidden.gpt_weights);
      fill(dom.sCvSovits, models.sovits_weights || [], '（未扫描到 .pth 文件；请先在「设置中心 → 语音服务」选择引擎目录）', hidden.sovits_weights);
      fill(dom.sCvRef, models.audio_files || [], '（未扫描到音频文件；参考音频为必选项，无法创建自定义音色）', hidden.audio_files);
    } catch (e) {
      if (!isCurrent()) return;
      [dom.sCvGpt, dom.sCvSovits, dom.sCvRef].forEach((sel) => {
        if (sel && !(sel.options || sel.children).length) {
          sel.innerHTML = '';
          const opt = document.createElement('option');
          opt.value = '';
          opt.textContent = `扫描失败（${e.message || e}）`;
          sel.appendChild(opt);
        }
      });
      showToast(`模型扫描失败，已有选择已保留；可点击音色旁的「扫描」重试：${e.message || e}`, 'error');
    }
  }

  async function createCustomVoice() {
    const dom = shared.dom;
    if (dom.sCvCreate.disabled) return;
    const origin = getActive();
    const name = dom.sCvName.value.trim();
    const gptPath = dom.sCvGpt.value;
    const sovitsPath = dom.sCvSovits.value;
    const refPath = dom.sCvRef.value;
    const promptText = dom.sCvPromptText.value.trim();
    if (!name || !gptPath || !sovitsPath) {
      showToast('请填写音色名称并选择 GPT / SoVITS 模型文件', 'error');
      return;
    }
    if (!refPath) {
      showToast('必须选择参考音频：没有参考音频，合成出的音色会严重失真。', 'error');
      return;
    }
    if (!promptText) {
      showToast('必须填写参考音频里说的话，留空将无法合成语音。', 'error');
      return;
    }
    const customSystemPrompt = (dom.sSystem?.value || '').trim();
    const tooLong = charCount(name) > VOICE_NAME_MAX_CHARS ? tooLongMessage('音色名称', VOICE_NAME_MAX_CHARS, name)
      : charCount(promptText) > PROMPT_TEXT_MAX_CHARS ? tooLongMessage('参考音频里说的话', PROMPT_TEXT_MAX_CHARS, promptText)
      : charCount(customSystemPrompt) > PERSONA_MAX_CHARS ? tooLongMessage('角色人设', PERSONA_MAX_CHARS, customSystemPrompt)
      : '';
    if (tooLong) {
      showToast(tooLong, 'error');
      return;
    }
    dom.sCvCreate.disabled = true;
    try {
      const payload = {
        name,
        gpt_weights_path: gptPath,
        sovits_weights_path: sovitsPath,
        ref_audio_path: refPath,
        prompt_text: promptText,
        prompt_lang: dom.sCvLang.value,
        // Only the Japanese line is ever voiced; the select describes the reference clip.
        text_lang: 'ja',
        system_prompt: customSystemPrompt,
      };
      const data = await requestJson('/api/voice/profiles', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const profileId = data.id;
      let note = '';
      if (origin && state.sessions.includes(origin)) {
        shared.callbacks.invalidateSessionSync?.();
        origin.settings.voiceProfileId = profileId;
        delete origin.characterName;
        origin.settings.advOutfit = '';
        origin.updatedAt = Math.max(Date.now(), (origin.updatedAt || 0) + 1);
        const version = (origin.unconfirmedSettingsVersion || 0) + 1;
        origin.unconfirmedSettingsVersion = version;
        saveState();
        if (storageChangedByAnotherPage()) {
          note = '；当前网页已暂停保存，会话绑定未提交到本机服务';
        } else {
          try {
            await persistSession(origin);
            if (origin.unconfirmedSettingsVersion === version) {
              delete origin.unconfirmedSettingsVersion;
              saveState();
            }
          } catch (e) {
            note = `；会话绑定尚未同步到本机服务：${e.message}`;
          }
        }
      }
      invalidateScannedModels();
      if (getActive() === origin && state.sessions.includes(/** @type {any} */ (origin))) {
        await catalog.loadSessionVoiceSelect(origin);
        if (getActive() === origin) {
          dom.sVoice.value = String(profileId);
          syncCustomVoiceBox();
          catalog.ensureSessionVoice(origin);
        }
      }
      const binding = state.sessions.includes(/** @type {any} */ (origin))
        ? `，已绑定到「${/** @type {any} */ (origin).title}」`
        : '，可在“角色与会话”中选择';
      showToast(`音色「${data.name}」已创建${binding}${note}`, note ? 'info' : 'success');
    } catch (e) {
      console.error('音色创建失败:', e);
      showToast(serverMessage(e) || '音色创建失败：当前输入已保留，请检查参考音频与模型文件后重试', 'error');
    } finally {
      dom.sCvCreate.disabled = false;
    }
  }

  async function deleteVoiceProfile() {
    const dom = shared.dom;
    if (dom.sVoiceDelete.disabled) return;
    const id = Number(dom.sVoice.value);
    if (!id) {
      showToast('请先在下拉框中选择要删除的音色', 'error');
      return;
    }
    const activeSession = getActive();
    if (catalog.isActiveSwitchInUse(id, activeSession)) {
      showToast('该音色正在被引擎加载，请先把会话切换到其他音色再删除', 'error');
      return;
    }
    const p = catalog.getVoiceProfiles().find((x) => x.id === id);
    if (isBuiltinCharacter(p)) {
      showToast('内置角色不能删除', 'info');
      return;
    }
    if (!window.confirm(`确定删除音色「${p ? p.name : id}」？自定义音色删除后不能恢复；角色包自带的音色会连同它的文件夹一起移到备份文件夹，和这个角色的记忆、好感、日记会留着，以后重新导入同一个角色包就能接上。`)) return;
    isDeletingVoice = true;
    syncVoiceDeleteButton();
    try {
      const deleted = await requestJson(`/api/voice/profiles/${id}`, { method: 'DELETE' });
      catalog.clearActiveProfileIfMatches(id);
      catalog.clearFailedSwitchIfMatches(id);
      const cleared = state.sessions.filter((sess) => sess.settings?.voiceProfileId === id);
      let bindingNote = '';
      if (cleared.length) {
        // The server unbinds its copies in the same delete and keeps their order,
        // so only the local copies change here; touching updatedAt would move
        // every old chat of this voice to the top of the recents.
        for (const sess of cleared) {
          sess.settings.voiceProfileId = null;
          // An outfit belongs to the deleted character, not to whoever the chat shows next.
          sess.settings.advOutfit = '';
          delete sess.characterName;
        }
        shared.callbacks.invalidateSessionSync?.();
        saveState();
        bindingNote = `，并解除了 ${cleared.length} 个会话的绑定`;
      }
      invalidateScannedModels();
      await catalog.loadSessionVoiceSelect(getActive());
      // A package's portrait and bundled backgrounds left with its folder; the stage,
      // the background picker and the home cards would keep offering the stale ones.
      shared.callbacks.onCharactersChanged?.([id]);
      catalog.refreshActiveLoadedBadges();
      catalog.ensureSessionVoice(getActive(), { silent: true });
      // A package voice's folder went to the backup folder; say where, so it can be put back.
      const movedNote = typeof deleted?.moved_to === 'string' && deleted.moved_to
        ? `。角色包文件夹已移到「${deleted.moved_to}」，想恢复时把它挪回 characters 文件夹，再在「设置中心 → 角色与会话」里点「扫描」`
        : '';
      showToast(`音色「${p ? p.name : id}」已删除${bindingNote}${movedNote}`, 'success');
    } catch (e) {
      console.error('音色删除失败:', e);
      showToast(serverMessage(e) || '音色删除失败：该音色已被保留，请稍后重试；若仍失败，请打开「运行状态」检查服务', 'error');
    } finally {
      isDeletingVoice = false;
      syncVoiceDeleteButton();
    }
  }

  return {
    reset,
    invalidateScannedModels,
    syncVoiceDeleteButton,
    syncCustomVoiceBox,
    populateScanOptions,
    scanModels,
    createCustomVoice,
    deleteVoiceProfile,
  };
}
