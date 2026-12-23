// @ts-check
import { requestJson } from '../api.js';
import { showToast } from '../ui.js';
import { exportCompleteChatBackup, extractCompanionBackup, extractStarredLines } from '../chat_backup.js';
import { restorePictures } from '../chat_pictures.js';
import { forgetDeletedSessions, reserveSessionImport } from '../session_api.js';
import { exportSessionData, prepareSessionImport, applySessionImport, getStorageStatus,
  onStorageStatus, getDamagedSessionData, resumeLocalSaving, storageChangedByAnotherPage, isStarterGreeting } from '../store.js';
import { getVoiceProfiles as getLoadedVoiceProfiles } from './voice_settings.js';

/**
 * Local date and time for a backup file name, like 2026-12-01T07-05-09.
 * toISOString() gave UTC, so a backup made at 7 AM in China was named after the day before.
 * @param {Date} [now]
 */
export function backupFileStamp(now = new Date()) {
  const pad = (/** @type {number} */ value) => String(value).padStart(2, '0');
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`
    + `T${pad(now.getHours())}-${pad(now.getMinutes())}-${pad(now.getSeconds())}`;
}

/**
 * Formats an optional Chinese summary suffix when backend import restored companion data.
 * @param {{ restored_memories?: unknown, restored_affection?: unknown, restored_stars?: unknown, restored_diary?: unknown, restored_pictures?: unknown } | null | undefined} response
 * @returns {string}
 */
export function formatCompanionRestoreSuffix(response) {
  /** @param {unknown} value @param {string} unit */
  const part = (value, unit) => Number.isInteger(value) && Number(value) > 0 ? [`${value} ${unit}`] : [];
  const parts = [
    ...part(response?.restored_memories, '条长期记忆'),
    ...part(response?.restored_affection, '项好感进度'),
    ...part(response?.restored_stars, '句收藏的台词'),
    ...part(response?.restored_diary, '篇日记'),
    ...part(response?.restored_pictures, '张照片'),
  ];
  const last = parts.pop();
  if (!last) return '';
  return `，并恢复了 ${parts.length ? `${parts.join('、')}与 ` : ''}${last}`;
}

function download(content, name) {
  const url = URL.createObjectURL(new Blob([content], { type: 'application/json;charset=utf-8' }));
  const link = document.createElement('a');
  link.href = url; link.download = name;
  document.body.appendChild(link);
  link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * @param {{
 *   onImport?: () => void,
 *   onOpenBackupTab?: () => void,
 *   isBusy?: () => boolean,
 *   getVoiceProfiles?: () => Array<{ id?: number | string | null, name?: string | null }>,
 * }} [options]
 */
export function initSessionBackup({
  onImport,
  onOpenBackupTab,
  isBusy = () => false,
  getVoiceProfiles = getLoadedVoiceProfiles,
} = {}) {
  const $ = id => document.getElementById(id);
  const status = $('gChatStorageStatus');
  const original = $('gExportDamagedChats');
  const date = () => backupFileStamp();
  const updateStatus = value => {
    if (status) status.textContent = value.ok ? '聊天记录已保存在当前浏览器。建议在更新或换浏览器前导出备份。' : value.message;
    if (original) original.hidden = !value.damaged;
    if (!value.ok) {
      if (!value.damaged && storageChangedByAnotherPage()) {
        showToast(value.message, 'error', {
          actionLabel: '立即刷新',
          onAction: () => window.location.reload(),
        });
      } else {
        showToast(value.message, 'error', onOpenBackupTab ? {
          actionLabel: '打开备份设置',
          onAction: () => onOpenBackupTab(),
        } : null);
      }
    }
  };
  onStorageStatus(updateStatus);
  updateStatus(getStorageStatus());
  const exportButton = /** @type {HTMLButtonElement | null} */ ($('gExportChats'));
  exportButton?.addEventListener('click', async () => {
    if (exportButton.disabled) return;
    exportButton.disabled = true;
    exportButton.textContent = '正在读取完整记录…';
    try {
      const result = await exportCompleteChatBackup(getVoiceProfiles());
      download(result.content, `galgame2voice-chat-${date()}.json`);
      const note = result.browserCopies ? ' 尚未同步的文字另存为「浏览器副本」。' : '';
      const left = result.picturesLeftOut ? `照片太多，较早的 ${result.picturesLeftOut} 张没有放进备份；要全部保留，请把程序目录里的 audio/pictures 文件夹也复制一份。` : '';
      showToast(`已导出 ${result.count} 个会话。${note}${left}${isBusy() ? '请在当前回复结束后再导出一次，以包含完整回复。' : ''}`, 'success');
    } catch (error) {
      showToast(`完整备份未导出：${error.message} 可先用「仅导出浏览器记录」保留当前网页内容。`, 'error');
    } finally {
      exportButton.disabled = false;
      exportButton.textContent = '导出完整聊天备份';
    }
  });
  $('gExportLocalChats')?.addEventListener('click', () => {
    try {
      download(exportSessionData(getVoiceProfiles()), `galgame2voice-browser-only-${date()}.json`);
      showToast('已导出浏览器记录；数据库中尚未加载的历史未包含。服务恢复后请再导出完整备份。', 'info');
    } catch (error) { showToast(error.message, 'error'); }
  });
  original?.addEventListener('click', () => {
    const raw = getDamagedSessionData();
    if (raw !== null) download(raw, `galgame2voice-original-${date()}.json`);
  });
  $('gResumeChatSaving')?.addEventListener('click', () => {
    if (getStorageStatus().damaged && !confirm('请先导出原始记录。恢复保存会另存原内容，然后保存当前显示的会话，是否继续？')) return;
    try { if (resumeLocalSaving()) showToast('本地保存已恢复', 'success'); }
    catch (error) { showToast(error.message, 'error'); }
  });
  const input = /** @type {HTMLInputElement | null} */ ($('gImportChatFile'));
  const button = /** @type {HTMLButtonElement} */ ($('gImportChats'));
  button?.addEventListener('click', () => {
    if (isBusy()) { showToast('请等待当前回复完成，或停止回复后再导入。', 'info'); return; }
    input?.click();
  });
  input?.addEventListener('change', async () => {
    const file = input.files?.[0];
    input.value = '';
    if (!file) return;
    button.disabled = true;
    let releaseImport = null;
    try {
      if (typeof file.name === 'string' && /\.(?:zip|7z|rar)$/i.test(file.name)) {
        throw new Error('这是压缩包（例如角色包），不能当作聊天备份导入；导入角色请到「角色与会话」点「导入角色包」。');
      }
      if (file.size > 20 * 1024 * 1024) throw new Error('备份超过 20 MB，请拆分后再导入。');
      const rawText = await file.text();
      const incoming = prepareSessionImport(rawText);
      const companion = extractCompanionBackup(rawText);
      const stars = extractStarredLines(rawText);
      /** A browser copy repeats the ids of the chat it was made from; the star belongs to the first. @param {string} id */
      const takeStars = id => { const starred = stars.get(id); stars.delete(id); return starred ? { starred } : {}; };
      if (isBusy()) throw new Error('当前回复正在生成，请停止或等待完成后再导入。');
      releaseImport = reserveSessionImport(incoming.sessions.map(session => session.id));
      const payload = { sessions: incoming.sessions.map(session => ({ id: session.id, title: session.title,
        ...(session.characterName ? { characterName: session.characterName } : {}),
        settings: session.settings, created_at: session.createdAt, updated_at: session.updatedAt,
        // The starter how-to line is not something the character said; the model would read it as history.
        messages: session.messages.filter(message => !isStarterGreeting(message)).map(message => ({ role: message.role,
          content: message.content, japanese: message.japanese || '', ts: message.ts, lines: message.lines,
          ...(message.picture ? { picture: message.picture } : {}), ...takeStars(message.id) })) })),
      ...(companion ? { companion } : {}) };
      await restorePictures(rawText);
      const response = await requestJson('/api/chat/import', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload) }, { timeoutMs: 60000 });
      forgetDeletedSessions(incoming.sessions.map(session => session.id));
      // The file names messages by the other database's row ids: swap in the rows this one saved,
      // as a chat put back from another install does, so regenerated voice lines are saved here.
      for (const session of incoming.sessions) {
        const sent = session.messages.filter(message => !isStarterGreeting(message));
        const ids = response?.message_ids?.[session.id];
        if (!Array.isArray(ids) || ids.length !== sent.length) continue;
        sent.forEach((message, i) => {
          if (/^m_\d+$/.test(message.id)) message.id = `m_${ids[i]}`;
          message.serverMessageId = ids[i];
          delete message.serverUserMessageId;
          delete message.turnConflict;
        });
        session.hasServerMessages = sent.some(message => message.role === 'user');
        session.hasMoreHistory = false;
        session.oldestMessageId = ids[0] ?? null;
      }
      const result = applySessionImport(incoming, response?.restored_sessions);
      onImport?.();
      const baseToastMessage = result.restoredCount === result.count
        ? `已导入 ${result.count} 个会话，原有会话保留。角色已按名字自动选好。`
        : result.restoredCount > 0
          ? `已导入 ${result.count} 个会话，原有会话保留。其中 ${result.restoredCount} 个会话已按名字找回角色，其余请在「角色与会话」中重新选择。`
          : `已导入 ${result.count} 个会话，原有会话保留。请在「角色与会话」中重新选择音色。`;
      const companionSuffix = formatCompanionRestoreSuffix(response);
      const toastMessage = companionSuffix
        ? baseToastMessage.replace(/。$/, `${companionSuffix}。`)
        : baseToastMessage;
      showToast(toastMessage, 'success');
      if (!result.saved) showToast('记录已存入本机数据库；浏览器保存失败，请保留备份并检查存储权限。', 'info', onOpenBackupTab ? {
        actionLabel: '打开备份设置',
        onAction: () => onOpenBackupTab(),
      } : null);
    } catch (error) {
      // A multi-session file is one transaction: any existing id rolls the whole import back.
      const message = error.code === 'REQUEST_TIMEOUT'
        ? '导入结果未确认，请刷新页面查看会话是否已经导入；再次导入同一个文件不会重复写入。'
        : error.status === 409
          ? '导入的会话已存在，整份备份这次都没有写入。请刷新页面查看。'
          : error.message;
      showToast(message, 'error');
    }
    finally {
      releaseImport?.();
      button.disabled = false;
    }
  });
}
