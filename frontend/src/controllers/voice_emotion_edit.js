// @ts-check
// Edit form of the audition bench: add an emotion, replace its reference clip or correct the transcript.
import { formatEmotionLabel } from './behavior_schema.js';
import {
  ALLOWED_AUDIO_EXTS, LANG_OPTIONS, MAX_AUDIO_BYTES, MAX_REF_AUDIO_S, MIN_REF_AUDIO_S, WIZARD_EMOTION_OPTIONS,
  fileExt, isDurationInRange, probeAudioFileDuration,
} from './character_maker_helpers.js';
import { getErrorMessage } from '../request.js';

/** The emotions a reply can carry that this character has no clip for. @param {any[]} emotions @returns {string[]} */
export function missingEmotions(emotions) {
  const have = new Set(emotions.map((item) => String(item.emotion || '').trim().toLowerCase()));
  return WIZARD_EMOTION_OPTIONS.map(([code]) => code).filter((code) => !have.has(code));
}

/**
 * @param {{
 *   requestJson: (url: string, init?: RequestInit, options?: { timeoutMs?: number }) => Promise<any>,
 *   showToast: (message: string, kind?: string) => void,
 *   onSaved: () => void,
 *   onChange: () => void,
 *   probeDuration?: typeof probeAudioFileDuration,
 * }} options
 */
export function createEmotionEditor({ requestJson, showToast, onSaved, onChange, probeDuration = probeAudioFileDuration }) {
  /** @type {{ key: string | null, form: any } | null} */
  let current = null;
  let session = 0;

  function close() {
    session += 1;
    current = null;
  }

  /**
   * @param {number} characterId
   * @param {any | null} item the emotion to change, or null to add one of `addable`
   * @param {string[]} addable
   */
  function open(characterId, item, addable = []) {
    close();
    const doc = globalThis.document;
    const mine = session;
    let saving = false;
    let durationError = '';

    /** @param {string} tag @param {string} [className] @param {string} [text] @returns {any} */
    const make = (tag, className = '', text = '') => {
      const el = doc.createElement(tag);
      if (className) el.className = className;
      if (text) el.textContent = text;
      return el;
    };
    /** @param {string} name @param {any} control @param {any} [note] */
    const field = (name, control, note) => {
      const wrap = make('div', 'field');
      const label = make('label', '', name);
      control.id = `emotionEdit-${control.getAttribute('data-emotion-field')}`;
      label.setAttribute('for', control.id);
      wrap.append(label, control);
      if (note) wrap.append(note);
      return wrap;
    };
    /** @param {string} name @param {ReadonlyArray<readonly string[]>} options @param {string} value */
    const select = (name, options, value) => {
      const el = make('select');
      el.setAttribute('data-emotion-field', name);
      for (const [code, text] of options) {
        const option = make('option', '', text);
        option.value = code;
        el.append(option);
      }
      el.value = value;
      return el;
    };

    const form = make('div', 'custom-provider-box');
    form.setAttribute('role', 'group');
    form.setAttribute('aria-label', item ? `修改情绪：${formatEmotionLabel(item.emotion)}` : '添加情绪');
    const name = item ? null : select('emotion', addable.map((code) => [code, formatEmotionLabel(code)]), addable[0] || '');
    const file = make('input');
    file.type = 'file';
    file.accept = `${ALLOWED_AUDIO_EXTS.join(',')},audio/*`;
    file.setAttribute('data-emotion-field', 'audio');
    const fileNote = make('small', 'memory-panel-note', item ? '不选就继续用现在的音频，只保存文字和语言。' : '每种情绪要用不同的音频。');
    fileNote.setAttribute('role', 'status');
    const text = make('textarea');
    text.rows = 2;
    text.maxLength = 500;
    text.placeholder = '逐字写下这段音频里说的话';
    text.value = item?.text || '';
    text.setAttribute('data-emotion-field', 'text');
    // A language the list does not offer (a hand-made pack may use "yue") stays selectable, so saving keeps it.
    const lang = item?.lang || 'ja';
    const known = LANG_OPTIONS.some(([code]) => code === lang);
    const langSelect = select('lang', known ? LANG_OPTIONS : [...LANG_OPTIONS, [lang, lang]], lang);
    const error = make('p', 'settings-error hidden');
    error.setAttribute('role', 'alert');
    const save = make('button', 'btn primary', '保存这个情绪');
    save.type = 'button';
    save.setAttribute('data-emotion-action', 'save');
    const cancel = make('button', 'btn ghost', '取消');
    cancel.type = 'button';
    cancel.setAttribute('data-emotion-action', 'cancel');
    const actions = make('div', 'status-card-act');
    actions.append(save, cancel);
    if (name) form.append(field('情绪', name));
    form.append(
      field(item ? '换一段参考音频（3–10 秒，可选）' : '参考音频（3–10 秒）', file, fileNote),
      field('参考文本', text), field('语言', langSelect), error, actions,
    );

    /** @param {string} message */
    const fail = (message) => {
      error.textContent = message;
      error.classList.toggle('hidden', !message);
    };

    file.addEventListener('change', async () => {
      const picked = file.files?.[0];
      durationError = '';
      fail('');
      if (!picked) return;
      fileNote.textContent = '正在读取时长…';
      const seconds = await probeDuration(picked);
      if (mine !== session || file.files?.[0] !== picked) return;
      if (seconds === null) {
        fileNote.textContent = '这里读不出时长，保存时会再检查一次。';
        return;
      }
      fileNote.textContent = `时长 ${seconds.toFixed(1)} 秒`;
      if (!isDurationInRange(seconds)) {
        durationError = `这段音频长 ${seconds.toFixed(1)} 秒，需要 ${MIN_REF_AUDIO_S}–${MAX_REF_AUDIO_S} 秒，请裁剪或换一段。`;
        fail(durationError);
      }
    });

    save.addEventListener('click', async () => {
      if (saving) return;
      const picked = file.files?.[0];
      const transcript = text.value.trim();
      if (!item && !picked) { fail('请选择参考音频。'); return; }
      if (picked && !ALLOWED_AUDIO_EXTS.includes(fileExt(picked.name))) { fail('音频格式不支持，请使用 wav、ogg、mp3、flac、m4a 或 aac。'); return; }
      if (picked && picked.size > MAX_AUDIO_BYTES) { fail('音频文件不能超过 32 MiB。'); return; }
      if (durationError) { fail(durationError); return; }
      if (!transcript) { fail('请写下这段音频里说的话。'); return; }
      const emotion = item ? item.emotion : name.value;
      const body = new FormData();
      body.append('emotion', emotion);
      body.append('text', transcript);
      body.append('lang', langSelect.value);
      if (picked) body.append('audio', picked, picked.name);
      saving = true;
      save.disabled = true;
      save.textContent = '保存中…';
      fail('');
      try {
        await requestJson(`/api/characters/${encodeURIComponent(characterId)}/emotions`, { method: 'PUT', body }, { timeoutMs: 120000 });
        showToast(`已保存「${formatEmotionLabel(emotion)}」的参考音频和文字`, 'success');
        if (mine !== session) return;
        close();
        onSaved();
      } catch (err) {
        if (mine !== session) return;
        fail(getErrorMessage(err?.data, err?.message || '保存失败，请稍后重试。'));
      } finally {
        saving = false;
        save.disabled = false;
        save.textContent = '保存这个情绪';
      }
    });
    cancel.addEventListener('click', () => { close(); onChange(); });

    current = { key: item ? item.emotion : null, form };
    onChange();
    (name || file).focus?.();
  }

  return {
    open,
    close,
    isOpen: () => current !== null,
    /** The open form when it belongs to this emotion (null: the form that adds one). @param {string | null} key */
    formFor: (key) => (current && current.key === key ? current.form : null),
  };
}
