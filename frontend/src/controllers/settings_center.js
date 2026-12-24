// @ts-check
// One dialog owns navigation, focus, and exit; existing editors retain their
// validation and persistence. Switching pages discards experience previews only.
import { openModal, closeModal, onModalChange } from '../settings_ui.js';
import { showToast } from '../ui.js';
import { createSettingsSearch } from './settings_search.js';
import { unsavedPersona, unsavedProfileFields } from './voice_settings.js';

export function createSettingsCenter({
  dom, openCenter, getExperience, getSession, loadSession, cancelSession, ensureSessionVoiceSelect,
}) {
  const root = dom.globalModal;
  const sessionHost = document.getElementById('gp-session');
  if (!root || !sessionHost || !dom.sessionModal) return null;
  const session = dom.sessionModal;
  const footer = root.querySelector(':scope > .modal > .modal-foot');
  sessionHost.appendChild(session);
  session.classList.remove('overlay');
  session.classList.add('settings-session-editor');
  const oldDialog = session.querySelector('.modal');
  for (const attribute of ['role', 'aria-modal', 'aria-label']) oldDialog.removeAttribute(attribute);
  session.querySelector('.modal-head').hidden = true;
  session.querySelector('.modal-foot').hidden = true;

  createSettingsSearch(root);

  footer.prepend(dom.sReset);
  footer.append(dom.sSave);
  const experienceSave = document.createElement('button');
  experienceSave.type = 'button';
  experienceSave.className = 'btn primary';
  experienceSave.id = 'gExperienceSave';
  experienceSave.textContent = '保存聊天体验';
  experienceSave.addEventListener('click', () => {
    const result = getExperience()?.save();
    if (!result || typeof result.then !== 'function') return;
    experienceSave.disabled = true;
    experienceSave.textContent = '正在保存…';
    result.finally(() => {
      experienceSave.disabled = false;
      experienceSave.textContent = '保存聊天体验';
    });
  });
  footer.appendChild(experienceSave);

  let page = null;
  let switching = false;
  let loadedSession = false;
  let sessionLoadedFor = null;
  const visible = () => !root.hidden && !root.classList.contains('hidden');
  const showSession = on => {
    session.hidden = !on;
    session.classList.toggle('hidden', !on);
  };
  const closeExperience = () => {
    const saveDropped = getExperience()?.close({ revert: true });
    if (typeof saveDropped !== 'function') return;
    showToast('刚才改的「聊天体验」没有保存。', 'info', {
      actionLabel: '保存',
      onAction: async () => {
        const saved = await saveDropped();
        if (saved) showToast('设置已保存。', 'success');
        else if (saved === false) showToast('已经换到别的聊天，刚才的修改没有保存。', 'info');
      },
    });
  };
  const offerPersona = () => {
    // A save still running reports its own result.
    if (sessionLoadedFor === null || dom.sSave.disabled) return;
    const draft = unsavedPersona();
    const fields = unsavedProfileFields();
    if (!draft && !fields.length) return;
    const what = draft ? '刚才改的人设' : `刚才改的「${fields.join('」和「')}」`;
    const sessionId = sessionLoadedFor;
    showToast(`${what}没有保存。`, 'info', {
      actionLabel: '继续编辑',
      onAction: () => {
        if (getSession()?.id !== sessionId) {
          showToast(`已经换到别的聊天，${what}没有保存。`, 'info');
          return;
        }
        // The editor still holds the draft unless it was loaded again in the meantime.
        if (page !== 'session') sessionLoadedFor = sessionId;
        openCenter('session');
        if (draft && dom.sVoice.value === draft.voice) dom.sSystem.value = draft.text;
      },
    });
  };
  const closePage = () => {
    switching = true;
    closeExperience();
    offerPersona();
    cancelSession();
    showSession(false);
    page = null;
    sessionLoadedFor = null;
    switching = false;
  };
  dom.sReset.hidden = dom.sSave.hidden = experienceSave.hidden = dom.gResetBtn.hidden = dom.gTgSave.hidden = true;
  onModalChange(() => { if (!visible()) closePage(); });

  return {
    select(name) {
      if (page === name) return;
      switching = true;
      closeExperience();
      // A direct character entry has already started loading its voice list.
      // Cancel only the page being left, never the incoming editor's own read.
      if (page === 'session' && !loadedSession) cancelSession();
      page = name;
      showSession(name === 'session');
      dom.sReset.hidden = dom.sSave.hidden = name !== 'session';
      experienceSave.hidden = name !== 'experience';
      dom.gResetBtn.hidden = name !== 'inference';
      dom.gTgSave.hidden = name !== 'inference';
      // Pages that save on their own have nothing to put in the footer.
      footer.hidden = !['session', 'experience', 'inference'].includes(name);
      if (name === 'experience') getExperience()?.open();
      if (name === 'session' && !loadedSession) {
        if (sessionLoadedFor !== getSession()?.id) loadSession();
        else ensureSessionVoiceSelect?.();
      }
      switching = false;
    },
    open(el) {
      if (el !== session) { openModal(el); return; }
      sessionLoadedFor = getSession()?.id;
      // Direct entry has already loaded the session. A tab entry loads through
      // select(); its asynchronous completion must not open a second dialog.
      if (page === 'session' && visible()) return;
      loadedSession = true;
      try { openCenter('session'); } finally { loadedSession = false; }
    },
    close(el) { closeModal(el === session ? root : el); },
    experienceClosed() {
      if (!switching && page === 'experience' && visible()) closeModal(root);
    },
  };
}
