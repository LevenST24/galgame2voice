// @ts-check
/**
 * profile_fields.js - what the player sets for one character next to its persona: 「配音语言」 and
 * 「你在故事里是谁」. Each character has its own; a change is kept until 保存, also while another
 * character is looked at.
 */
import { requestJson } from '../request.js';
import { charCount, tooLongMessage } from './voice_custom.js';

export const ROLE_MAX_CHARS = 1000;

/** @type {{ key: string, control: string, hint: string, label: string, unset: string, max?: number, note?: (value: string, profile: any) => string }[]} */
const FIELDS = [
  {
    key: 'voice_lang', control: 'sVoiceLang', hint: 'sVoiceLangHint', label: '配音语言', unset: 'ja',
    note: (value, profile) => {
      if (value === 'zh') return '台词和配音都是中文。模型不用再写一份日语，第一句话通常会更早出声。';
      return profile.prompt_lang === 'zh' ? '这个角色的参考音频是中文的，选「中文」多半更自然。' : '台词显示中文，配音说日语。';
    },
  },
  { key: 'player_role', control: 'sPlayerRole', hint: 'sPlayerRoleHint', label: '你在故事里是谁', unset: '', max: ROLE_MAX_CHARS },
];

/**
 * @param {{
 *   shared: any,
 *   catalog: { getVoiceProfiles: () => any[] },
 *   showToast: (message: string, kind?: string) => void,
 * }} deps
 */
export function createProfileFields({ shared, catalog, showToast }) {
  /** What was changed, by character and field. @type {Map<number, Record<string, string>>} */
  const drafts = new Map();
  /** @type {number | null} */
  let shown = null;

  /** @param {number} id */
  const profile = (id) => catalog.getVoiceProfiles().find((p) => p.id === id);

  function hint() {
    const found = shown === null ? null : profile(shown);
    for (const field of FIELDS) {
      const el = shared.dom[field.hint];
      if (!el) continue;
      const changed = found && field.key in (drafts.get(found.id) || {});
      const note = found ? field.note?.(shared.dom[field.control]?.value, found) || '' : '';
      el.textContent = `${note}${changed ? '改过了，点「保存」后生效。' : ''}`;
    }
  }

  /** Shows what was set for this character. @param {number | null} id */
  function show(id) {
    const found = id === null ? null : profile(id);
    shown = found ? id : null;
    for (const field of FIELDS) {
      const box = shared.dom[field.control];
      if (!box) continue;
      box.disabled = !found;
      box.value = found ? drafts.get(found.id)?.[field.key] ?? (found[field.key] || field.unset) : field.unset;
    }
    hint();
  }

  function onInput() {
    if (shown === null) return;
    const saved = profile(shown);
    /** @type {Record<string, string>} */
    const changed = {};
    for (const field of FIELDS) {
      const value = shared.dom[field.control]?.value;
      if (value !== undefined && value.trim() !== (saved?.[field.key] || field.unset)) changed[field.key] = value;
    }
    if (Object.keys(changed).length) drafts.set(shown, changed);
    else drafts.delete(shown);
    hint();
  }

  /** @returns {Promise<boolean>} false when something was not saved; the player has been told why */
  async function save() {
    for (const [id, draft] of [...drafts]) {
      // The character has been deleted since.
      if (!profile(id)) { drafts.delete(id); continue; }
      const fields = FIELDS.filter((field) => field.key in draft);
      const values = Object.fromEntries(fields.map((field) => [field.key, draft[field.key].trim()]));
      const long = fields.find((field) => field.max && charCount(values[field.key]) > field.max);
      if (long?.max) {
        showToast(`${tooLongMessage(long.label, long.max, values[long.key])}设置未保存。`, 'error');
        return false;
      }
      try {
        await requestJson(`/api/voice/profiles/${id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(values),
        });
      } catch (error) {
        const reason = String(/** @type {any} */ (error)?.message || error).replace(/[。.]$/, '');
        showToast(`「${fields.map((field) => field.label).join('」和「')}」没有保存：${reason}。`, 'error');
        return false;
      }
      // The list may have been read again meanwhile.
      const now = profile(id);
      if (now) Object.assign(now, values);
      if (drafts.get(id) === draft) drafts.delete(id);
    }
    hint();
    return true;
  }

  /** The names of what is changed but not saved, in the order they stand in the panel. */
  const pending = () => FIELDS.filter((field) => [...drafts.values()].some((draft) => field.key in draft)).map((field) => field.label);

  return { show, onInput, save, pending, reset: () => { drafts.clear(); shown = null; } };
}
