// @ts-check
// Character Package Import & Redeem UI Controller: handles .zip / folder / drag-and-drop
// character package import and redeem code download progress.
import { state, saveState, storageChangedByAnotherPage, getActive } from '../store.js';
import { showToast } from '../ui.js';
import { requestJson } from '../api.js';
import { getErrorMessage } from '../request.js';
import { persistSession } from '../session_api.js';
import { getConsoleToken, isUsableConsoleToken, promptConsoleToken } from '../auth.js';
import { packTarBlob } from '../tar_pack.js';
import { askOwnVoiceSameName } from './voice_custom.js';

const _KB = 1024;
const _MB = 1024 ** 2;
const _GB = 1024 ** 3;

/**
 * @param {number} n
 * @returns {[number, string]}
 */
function redeemUnit(n) {
  if (n >= _GB) return [_GB, 'GB'];
  if (n >= _MB) return [_MB, 'MB'];
  if (n >= _KB) return [_KB, 'KB'];
  return [1, 'B'];
}

/**
 * @param {number} n
 * @param {number} size
 * @returns {string}
 */
function redeemScaled(n, size) {
  return size === 1 ? String(Math.round(n)) : (n / size).toFixed(1);
}

/**
 * @param {any} progress
 * @returns {string}
 */
export function formatRedeemProgress(progress) {
  if (progress.phase === 'import') return '正在导入…';
  if (progress.phase !== 'download') return '';
  const done = Number(progress.done) || 0;
  const total = Number(progress.total) || 0;
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
  const [size, label] = redeemUnit(Math.max(done, total));
  return `正在下载「${progress.name || ''}」… ${pct}%（${redeemScaled(done, size)} / ${redeemScaled(total, size)} ${label}）`;
}

/** @param {number} n @returns {string} */
function formatRedeemSize(n) {
  const value = Number(n) || 0;
  const [size, label] = redeemUnit(value);
  return `${redeemScaled(value, size)} ${label}`;
}

/**
 * @param {any} data
 * @param {string} filename
 * @returns {boolean}
 */
function confirmPackageOverwrite(data, filename) {
  // Folder names mean nothing to the player: they come from the archive's file name.
  const list = data?.display_names?.length ? data.display_names : data?.names;
  const names = Array.isArray(list) && list.length ? list.join('、') : (filename || '该角色');
  return window.confirm(`已有同名角色包「${names}」，覆盖它吗？旧的会先备份。`);
}

/**
 * @param {string} label
 * @param {any[]} imported
 * @param {boolean} [modalOpen]
 * @param {boolean} [autoBound]
 * @param {boolean} [inUse] the open session already uses the only imported character
 */
function characterImportSuccessMessage(label, imported, modalOpen = true, autoBound = false, inUse = false) {
  const missing = imported.filter((item) => item.missing_voice_weights);
  if (!missing.length) {
    if (autoBound) {
      if (imported.length > 1 && imported[0]?.name) {
        return `已导入${label}，已选用「${imported[0].name}」，现在可以直接开始聊天`;
      }
      return `已导入并选用${label}，现在可以直接开始聊天`;
    }
    if (inUse) return `已更新${label}，当前会话正在使用这个角色`;
    return modalOpen ? `已导入${label}，点「保存」即可使用` : `已导入${label}，可在「角色与会话」中选用`;
  }
  if (missing.length === imported.length) {
    if (autoBound && imported.length === 1) {
      return `已导入并选用${label}，可以先用文字聊天；想让角色出声，在「语音权重」里选好模型文件`;
    }
    return `已导入${label}，但还不能出声：在「角色与会话」选中角色，再在「语音权重」里选好模型文件`;
  }
  const who = missing.map((item) => `「${item.name}」`).join('、');
  return `已导入${label}，其中${who}还不能出声：在「角色与会话」选中角色，再在「语音权重」里选好模型文件`;
}

/** @param {any} data @returns {string} */
function keptOwnVoicesNote(data) {
  const kept = Array.isArray(data?.kept_own_voices) ? data.kept_own_voices.filter((item) => item?.renamed_to) : [];
  if (!kept.length) return '';
  return `；你自己建的${kept.map((item) => `「${item.name}」`).join('、')}已改名为${kept.map((item) => `「${item.renamed_to}」`).join('、')}`;
}

/** @param {any[]} imported @returns {string} */
function skippedEmotionsNote(imported) {
  const several = imported.length > 1;
  return imported.filter((item) => item.skipped_emotions?.length).map((item) => {
    const emotions = item.skipped_emotions.map((/** @type {string} */ name) => `「${name}」`).join('、');
    return `；${several ? `「${item.name}」的` : ''}情绪${emotions}的参考音频不能用，已跳过，可以在「试听台」里补上`;
  }).join('');
}

/**
 * @param {any} entry
 * @param {string} [parentPath]
 * @returns {Promise<Array<{ path: string, file: File }>>}
 */
async function collectEntryFiles(entry, parentPath = '') {
  const relPath = parentPath ? `${parentPath}/${entry.name}` : entry.name;
  if (entry.isFile) return [{ path: relPath, file: await new Promise((res, rej) => entry.file(res, rej)) }];
  if (!entry.isDirectory || entry.name === '__MACOSX') return [];
  const reader = entry.createReader();
  const children = await new Promise((res, rej) => {
    const all = [];
    const next = () => reader.readEntries((b) => (!b?.length ? res(all) : (all.push(...b), next())), rej);
    next();
  });
  const out = [];
  for (const child of children) out.push(...(await collectEntryFiles(child, relPath)));
  return out;
}

/**
 * @param {any} shared
 * @param {any} catalog
 */
export function createCharacterImportUi(shared, catalog) {
  let isImporting = false;
  let redeemCode = '';
  let redeemQueryRevision = 0;
  let dragEnterDepth = 0;
  /** @type {ReturnType<typeof setInterval> | null} */
  let activePollTimer = null;

  function isBusy() {
    return isImporting;
  }

  function reset() {
    if (activePollTimer !== null) {
      clearInterval(activePollTimer);
      activePollTimer = null;
    }
    isImporting = false;
    redeemCode = '';
    redeemQueryRevision += 1;
    dragEnterDepth = 0;
  }

  function clearDropOverlay() {
    dragEnterDepth = 0;
    shared.dom.sVoiceDropOverlay?.classList?.add('hidden');
  }

  /** @param {boolean} busy */
  function setImportBusy(busy) {
    const dom = shared.dom;
    isImporting = busy;
    if (dom.sVoiceImport) {
      dom.sVoiceImport.disabled = busy;
      dom.sVoiceImport.textContent = busy ? '正在导入…' : '导入角色包';
    }
    if (dom.sVoiceImportFolder) dom.sVoiceImportFolder.disabled = busy;
    if (dom.sVoiceRedeem) dom.sVoiceRedeem.disabled = busy;
    if (dom.sVoiceRedeemQuery) dom.sVoiceRedeemQuery.disabled = busy;
    if (dom.sVoiceRescan) dom.sVoiceRescan.disabled = busy;
  }

  /**
   * @param {Blob} blob
   * @param {string} filename
   * @param {{ overwrite?: boolean, sameName?: string, retriedAuth?: boolean }} [options]
   */
  function sendImportArchiveXhr(blob, filename, { overwrite = false, sameName = '', retriedAuth = false } = {}) {
    const dom = shared.dom;
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      const qs = new URLSearchParams([
        ...(filename ? [['filename', filename]] : []),
        ...(overwrite ? [['overwrite', '1']] : []),
        ...(sameName ? [['same_name', sameName]] : []),
      ]).toString();
      xhr.open('POST', `/api/characters/import${qs ? `?${qs}` : ''}`);
      xhr.setRequestHeader('Content-Type', blob.type || 'application/octet-stream');
      const token = getConsoleToken();
      if (token && isUsableConsoleToken(token)) xhr.setRequestHeader('Authorization', `Bearer ${token}`);
      if (xhr.upload) {
        xhr.upload.onprogress = (ev) => {
          if (ev.lengthComputable && ev.total > 0 && dom.sVoiceImport) {
            // Upload finished, but the response only comes after the server extracts and checks the package.
            dom.sVoiceImport.textContent = ev.loaded >= ev.total
              ? '正在解压和检查角色包…'
              : `正在导入…${Math.min(100, Math.max(0, Math.round((ev.loaded / ev.total) * 100)))}%`;
          }
        };
      }
      xhr.onload = async () => {
        if (xhr.status === 401 && !retriedAuth) {
          let nextToken = null;
          try { nextToken = await promptConsoleToken('服务需要访问令牌验证'); } catch {}
          if (nextToken) {
            sendImportArchiveXhr(blob, filename, { overwrite, sameName, retriedAuth: true }).then(resolve, reject);
            return;
          }
        }
        let data = null;
        try { data = xhr.responseText ? JSON.parse(xhr.responseText) : null; } catch {}
        resolve({ status: xhr.status, data });
      };
      xhr.onerror = () => reject(new Error('无法连接本机服务，请确认程序正在运行后重试。'));
      xhr.onabort = () => reject(new Error('导入已取消。'));
      xhr.send(blob);
    });
  }

  /**
   * @param {any} data
   * @param {string} filename
   */
  async function finishCharacterImport(data, filename) {
    const dom = shared.dom;
    const callbacks = shared.callbacks;
    shared.invalidateScannedModels();
    const imported = Array.isArray(data?.imported) ? data.imported : [];
    const changedIds = imported.map((item) => item.profile_id).filter((id) => id != null);
    const label = imported.length ? imported.map((item) => `「${item.name}」`).join('、') : `「${filename || '角色包'}」`;
    const keptNote = `${skippedEmotionsNote(imported)}${keptOwnVoicesNote(data)}`;
    if (!shared.isSessionModalOpen()) {
      await catalog.fetchVoiceProfiles({ silent: true }).catch(() => {});
      // An overwrite keeps the profile id, so the stage would keep the old pack's art.
      callbacks.onCharactersChanged?.(changedIds);
      const toastOpts = callbacks.onOpenSessionSettings
        ? { actionLabel: '去选用', onAction: () => callbacks.onOpenSessionSettings() }
        : null;
      showToast(`${characterImportSuccessMessage(label, imported, false)}${keptNote}`, 'success', toastOpts);
      return;
    }
    try {
      await catalog.loadSessionVoiceSelect(getActive(), { preserveDraft: true, syncCustomBox: false });
    } finally {
      // An overwrite keeps the profile id, so the stage would keep the old pack's art.
      callbacks.onCharactersChanged?.(changedIds);
    }
    let autoBound = false;
    let note = '';
    if (shared.isSessionModalOpen()) {
      const firstImported = imported[0];
      const profileId = firstImported?.profile_id ?? null;
      if (profileId != null && dom.sVoice) {
        dom.sVoice.value = String(profileId);
        shared.handleVoiceSelectionChange();
        const active = getActive();
        const shouldAutoBind = Boolean(
          active
          && state.sessions.includes(active)
          && !active.settings?.voiceProfileId
          && dom.sVoice.value === String(profileId),
        );
        if (shouldAutoBind && active) {
          callbacks.invalidateSessionSync?.();
          active.settings.voiceProfileId = profileId;
          delete active.characterName;
          active.settings.advOutfit = '';
          active.updatedAt = Math.max(Date.now(), (active.updatedAt || 0) + 1);
          const version = (active.unconfirmedSettingsVersion || 0) + 1;
          active.unconfirmedSettingsVersion = version;
          saveState();
          autoBound = true;
          if (storageChangedByAnotherPage()) {
            note = '；当前网页已暂停保存，会话绑定未提交到本机服务';
          } else {
            try {
              await persistSession(active);
              if (active.unconfirmedSettingsVersion === version) {
                delete active.unconfirmedSettingsVersion;
                saveState();
              }
            } catch (e) {
              note = `；会话绑定尚未同步到本机服务：${e.message}`;
            }
          }
          catalog.updateVoiceActiveHint?.(getActive());
          callbacks.renderSidebar?.();
          callbacks.renderHeader?.();
          if (!firstImported?.missing_voice_weights && getActive() === active && state.sessions.includes(active)) {
            catalog.ensureSessionVoice(active, { silent: true });
          }
        }
      } else {
        shared.syncCustomVoiceBox();
      }
    }
    const modalOpen = shared.isSessionModalOpen();
    const inUse = imported.length === 1 && imported[0].profile_id != null
      && Number(getActive()?.settings?.voiceProfileId) === Number(imported[0].profile_id);
    const toastOpts = !modalOpen && !autoBound && !inUse && callbacks.onOpenSessionSettings
      ? { actionLabel: '去选用', onAction: () => callbacks.onOpenSessionSettings() }
      : null;
    const message = `${characterImportSuccessMessage(label, imported, modalOpen, autoBound, inUse)}${keptNote}`;
    showToast(note ? `${message}${note}` : message, note ? 'info' : 'success', toastOpts);
  }

  /**
   * @param {Blob} blob
   * @param {string} filename
   */
  async function importCharacterArchive(blob, filename) {
    if (isImporting || !blob) return;
    setImportBusy(true);
    try {
      const opts = { overwrite: false, sameName: '' };
      let { status, data } = await sendImportArchiveXhr(blob, filename, opts);
      // The server asks one question per round: same-name package first, then a same-name voice of the user's own.
      for (let round = 0; status === 409 && round < 2; round++) {
        if (data?.code === 'package_exists' && !opts.overwrite) {
          if (!confirmPackageOverwrite(data, filename)) return;
          opts.overwrite = true;
        } else if (data?.code === 'own_voice_same_name' && !opts.sameName) {
          const choice = await askOwnVoiceSameName(data);
          if (!choice) return;
          opts.sameName = choice;
        } else break;
        if (shared.dom.sVoiceImport) shared.dom.sVoiceImport.textContent = '正在导入…';
        ({ status, data } = await sendImportArchiveXhr(blob, filename, opts));
      }
      if (status < 200 || status >= 300) {
        const fallback = status ? `HTTP ${status}` : '导入角色包失败，请确认本机服务正在运行后重试。';
        showToast(getErrorMessage(data, fallback), 'error');
        return;
      }
      await finishCharacterImport(data, filename);
    } catch (err) {
      console.error('导入角色包失败:', err);
      showToast(err?.message || '导入角色包失败，请重试。', 'error');
    } finally {
      setImportBusy(false);
    }
  }

  /** @param {any[]} packages */
  function renderRedeemList(packages) {
    const list = shared.dom.sVoiceRedeemList;
    if (!list) return;
    list.innerHTML = '';
    for (const pkg of packages) {
      const row = document.createElement('div');
      row.className = 'redeem-item';
      const label = document.createElement('span');
      label.textContent = `${pkg.name} · ${formatRedeemSize(pkg.size)} · ${pkg.resumable ? (pkg.remaining ? `可继续下载 · 还可下载 ${pkg.remaining} 次` : '可继续下载') : `还可下载 ${pkg.remaining} 次`}`;
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn ghost';
      button.textContent = pkg.resumable ? '继续下载' : '下载并导入';
      button.addEventListener('click', () => downloadRedeemPackage(pkg));
      row.appendChild(label);
      row.appendChild(button);
      list.appendChild(row);
    }
  }

  /** @param {KeyboardEvent} event */
  function handleRedeemCodeKeydown(event) {
    if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229) {
      return;
    }
    event.preventDefault();
    return queryRedeemCode();
  }

  /** @param {string} code */
  async function fetchRedeemPackages(code) {
    const data = await requestJson('/api/characters/redeem/list', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code }),
    }, { timeoutMs: 45000 });
    return Array.isArray(data?.packages) ? data.packages : [];
  }

  /** @param {any[]} packages */
  function showRedeemPackages(packages) {
    renderRedeemList(packages);
    if (shared.dom.sVoiceRedeemStatus) {
      shared.dom.sVoiceRedeemStatus.textContent = packages.length ? '' : '这个兑换码下没有可下载的角色包。';
    }
  }

  async function queryRedeemCode() {
    if (isImporting) return;
    const dom = shared.dom;
    const input = dom.sVoiceRedeemCode;
    const code = String(input?.value || '').trim();
    if (!code) {
      if (dom.sVoiceRedeemStatus) {
        dom.sVoiceRedeemStatus.textContent = '请先粘贴兑换码（以 G2V1. 开头）。';
      }
      input?.focus?.();
      return showToast('请先粘贴兑换码', 'error');
    }
    // A newer query or a download makes this one stale; querying again stays possible, so a wrong code can be fixed at once.
    const revision = ++redeemQueryRevision;
    if (dom.sVoiceRedeemStatus) dom.sVoiceRedeemStatus.textContent = '正在查询兑换码…';
    try {
      const packages = await fetchRedeemPackages(code);
      if (revision !== redeemQueryRevision || isImporting) return;
      // The box changed while this lookup was open. Those packages belong to the
      // code that was sent; applying them would clear the new code and download the old one.
      if (String(input?.value || '').trim() !== code) {
        if (dom.sVoiceRedeemStatus) dom.sVoiceRedeemStatus.textContent = '';
        return;
      }
      redeemCode = code;
      showRedeemPackages(packages);
      if (input) input.value = '';
    } catch (err) {
      if (revision !== redeemQueryRevision || isImporting) return;
      const message = err?.message || '查询兑换码失败，请重试。';
      redeemCode = '';
      renderRedeemList([]);
      if (dom.sVoiceRedeemStatus) dom.sVoiceRedeemStatus.textContent = message;
      showToast(message, 'error');
    }
  }

  /** @param {number} revision */
  async function pollRedeemStatus(revision) {
    const dom = shared.dom;
    if (!isImporting || revision !== redeemQueryRevision || !dom.sVoiceRedeemStatus) return;
    try {
      const progress = await requestJson('/api/characters/redeem/progress', {}, { timeoutMs: 10000 });
      if (!isImporting || revision !== redeemQueryRevision || !dom.sVoiceRedeemStatus) return;
      // The server says idle while it re-lists the packages or checks a partial file
      // before the download starts; keep the shown status instead of blanking it.
      const text = formatRedeemProgress(progress);
      if (text) dom.sVoiceRedeemStatus.textContent = text;
    } catch {
      // 下一秒再查
    }
  }

  /** @param {any} pkg */
  async function downloadRedeemPackage(pkg) {
    if (isImporting || !redeemCode || !pkg.id) return;
    const dom = shared.dom;
    const code = redeemCode;
    const revision = ++redeemQueryRevision;
    setImportBusy(true);
    if (dom.sVoiceRedeemStatus) {
      dom.sVoiceRedeemStatus.textContent = formatRedeemProgress({
        phase: 'download',
        done: 0,
        total: Number(pkg.size) || 0,
        name: pkg.name,
      });
    }
    const timer = setInterval(() => pollRedeemStatus(revision), 1000);
    activePollTimer = timer;
    const opts = { overwrite: false, sameName: '' };
    const post = () => requestJson('/api/characters/redeem/download', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code, package_id: pkg.id, overwrite: opts.overwrite, same_name: opts.sameName }),
    }, { timeoutMs: 0 });
    try {
      let data;
      for (let round = 0; ; round++) {
        try {
          data = await post();
          break;
        } catch (err) {
          const conflict = err?.status === 409 ? err?.data?.code : '';
          if (round < 2 && conflict === 'package_exists' && !opts.overwrite) {
            if (!confirmPackageOverwrite(err.data, pkg.name)) throw err;
            opts.overwrite = true;
          } else if (round < 2 && conflict === 'own_voice_same_name' && !opts.sameName) {
            const choice = await askOwnVoiceSameName(err.data);
            if (!choice) throw err;
            opts.sameName = choice;
          } else throw err;
          if (dom.sVoiceRedeemStatus) dom.sVoiceRedeemStatus.textContent = '正在导入…';
        }
      }
      await finishCharacterImport(data, pkg.name);
    } catch (err) {
      if (err?.status !== 409 || !['package_exists', 'own_voice_same_name'].includes(err?.data?.code)) {
        showToast(err?.message || '下载并导入失败，请重试。', 'error');
      }
    } finally {
      clearInterval(timer);
      if (activePollTimer === timer) activePollTimer = null;
      setImportBusy(false);
      if (dom.sVoiceRedeemStatus) dom.sVoiceRedeemStatus.textContent = '';
    }
    // The server counts the download even when the import fails or the overwrite is declined, so ask it again.
    try {
      const packages = await fetchRedeemPackages(code);
      if (!isImporting && revision === redeemQueryRevision && redeemCode === code) showRedeemPackages(packages);
    } catch {
      // Keep the shown list; querying the code again shows the current numbers.
    }
  }

  /** @param {File} file A package, or a SillyTavern character card, which opens 「新建角色」 filled in. */
  async function importPickedFile(file) {
    if (/\.(png|json)$/i.test(file.name || '')) await shared.openCard?.(file);
    else await importCharacterArchive(file, file.name || 'character_package.zip');
  }

  async function handleZipInputChange() {
    const input = shared.dom.sVoiceImportZipInput;
    const file = input?.files?.[0];
    if (input) input.value = '';
    if (file) await importPickedFile(file);
  }

  async function handleFolderInputChange() {
    const input = shared.dom.sVoiceImportDirInput;
    const files = Array.from(input?.files || []);
    if (input) input.value = '';
    if (!files.length) return;
    try {
      const entries = files.map((f) => ({ path: String(f.webkitRelativePath || f.name || '').trim(), file: f })).filter((e) => e.path);
      await importCharacterArchive(packTarBlob(entries), entries[0]?.path?.split('/')[0] || 'character_package');
    } catch (err) {
      showToast(err?.message || '打包角色包文件夹失败。', 'error');
    }
  }

  /** @param {(el: any, type: string, fn: any) => void} listen */
  function bindSessionDropTarget(listen) {
    const target = shared.dom.sessionModal;
    if (!target) return;
    const active = () => !target.hidden && !target.classList?.contains('hidden');
    const hasFiles = (ev) => Array.from(ev?.dataTransfer?.types || []).includes('Files');
    const setOverlay = (on) => shared.dom.sVoiceDropOverlay?.classList?.toggle('hidden', !on);
    const handlers = {
      dragenter: (ev) => {
        if (isImporting || !active() || !hasFiles(ev)) return;
        ev.preventDefault?.();
        dragEnterDepth += 1;
        setOverlay(true);
      },
      dragover: (ev) => {
        if (isImporting || !active() || !hasFiles(ev)) return;
        ev.preventDefault?.();
        setOverlay(true);
        if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'copy';
      },
      dragleave: () => {
        if (active() && (dragEnterDepth = Math.max(0, dragEnterDepth - 1)) === 0) setOverlay(false);
      },
      drop: async (ev) => {
        if (!active() || !hasFiles(ev)) return;
        ev.preventDefault?.();
        ev.stopPropagation?.();
        dragEnterDepth = 0;
        setOverlay(false);
        if (isImporting) return;
        const entries = Array.from(ev.dataTransfer?.items || []).map((it) => it?.webkitGetAsEntry?.()).filter(Boolean);
        if (!entries.length) return;
        try {
          if (entries.length === 1 && entries[0].isFile) {
            const file = await new Promise((res, rej) => entries[0].file(res, rej));
            return await importPickedFile(file);
          }
          if (entries.some((e) => e.isFile && /\.(zip|tar|7z|rar)$/i.test(e.name || ''))) {
            return showToast('请一次拖入一个压缩包，或拖入包含多个角色包的文件夹。', 'error');
          }
          const collected = [];
          for (const entry of entries) collected.push(...(await collectEntryFiles(entry)));
          if (!collected.length) return showToast('拖入的文件夹为空，请选择包含 manifest.json 的角色包。', 'error');
          // Several loose items (e.g. the files inside a package folder) have no folder name: the server takes the manifest's.
          await importCharacterArchive(packTarBlob(collected), entries.length === 1 ? entries[0].name : '');
        } catch (err) {
          console.error('拖放导入角色包失败:', err);
          showToast(err?.message || '读取拖入的角色包失败，请改用「导入角色包」按钮选择。', 'error');
        }
      },
    };
    for (const [type, fn] of Object.entries(handlers)) listen(target, type, fn);
  }

  /** @param {(el: any, type: string, fn: any) => void} listen */
  function bindListeners(listen) {
    const dom = shared.dom;
    listen(dom.sVoiceImport, 'click', () => { if (!isImporting) dom.sVoiceImportZipInput?.click(); });
    listen(dom.sVoiceImportFolder, 'click', () => { if (!isImporting) dom.sVoiceImportDirInput?.click(); });
    listen(dom.sVoiceRedeem, 'click', () => dom.sVoiceRedeemPanel?.classList.toggle('hidden'));
    listen(dom.sVoiceRedeemCode, 'keydown', handleRedeemCodeKeydown);
    listen(dom.sVoiceRedeemQuery, 'click', queryRedeemCode);
    listen(dom.sVoiceImportZipInput, 'change', handleZipInputChange);
    listen(dom.sVoiceImportDirInput, 'change', handleFolderInputChange);
    bindSessionDropTarget(listen);
  }

  return {
    isBusy,
    reset,
    clearDropOverlay,
    bindListeners,
  };
}
