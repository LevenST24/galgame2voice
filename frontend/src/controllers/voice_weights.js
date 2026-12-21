// @ts-check
// Voice Weights Controller: pick the GPT / SoVITS weight files of an existing character,
// so a text-only package (or a retrained voice) needs no hand-edited manifest.json.
import { state, getActive } from '../store.js';
import { showToast } from '../ui.js';
import { requestJson } from '../api.js';
import { isBuiltinCharacter, isUnweightedPackCharacter } from '../adv/shiori_chat.js';
import { serverMessage } from './voice_catalog.js';
import { modelFileLabels } from './voice_custom.js';

const SLOTS = Object.freeze([
  { column: 'gpt_weights_path', list: 'gpt_weights', label: 'GPT 权重（.ckpt）', ext: '.ckpt' },
  { column: 'sovits_weights_path', list: 'sovits_weights', label: 'SoVITS 权重（.pth）', ext: '.pth' },
]);

/** @param {any} path @returns {string} */
const slashed = (path) => String(path || '').trim().replace(/\\/g, '/');
/** @param {any} path @returns {string} */
const fileName = (path) => slashed(path).split('/').pop() || '';

/**
 * Stored paths are relative to the program folder, scanned ones are absolute.
 * @param {string} scanned
 * @param {string} stored
 */
function isSameFile(scanned, stored) {
  const a = slashed(scanned).toLowerCase();
  const b = slashed(stored).toLowerCase();
  return Boolean(b) && (a === b || a.endsWith(`/${b}`));
}

/** The character's own folder, read from its reference clip: `characters/<folder>/`. @param {any} profile */
function packageFolder(profile) {
  const match = /(?:^|\/)(characters\/[^/]+\/)/i.exec(slashed(profile?.ref_audio_path));
  return match ? match[1].toLowerCase() : '';
}

/**
 * The file to preselect: the one in use, else the only one in the character's own folder.
 * Anything else stays unselected, because a wrong guess would give the character another voice.
 * @param {any} profile
 * @param {string} column
 * @param {{ path: string }[]} files
 */
export function suggestWeight(profile, column, files) {
  const current = profile?.[column] || '';
  if (current) return files.find((file) => isSameFile(file.path, current))?.path || current;
  const folder = packageFolder(profile);
  const own = folder ? files.filter((file) => `/${slashed(file.path).toLowerCase()}`.includes(`/${folder}`)) : [];
  return own.length === 1 ? own[0].path : '';
}

/**
 * @param {any} shared
 * @param {any} catalog
 * @param {() => Promise<any>} scanModels
 */
export function createVoiceWeights(shared, catalog, scanModels) {
  /** @type {any} */
  let ui = null;
  /** @type {number | null} */
  let shownId = null;
  let filledFor = '';
  let revision = 0;
  let saving = false;
  let touched = false;

  /** @param {string} tag @param {string} [className] @param {string} [text] @returns {any} */
  function make(tag, className = '', text = '') {
    const el = (shared.dom.sVoiceWeights.ownerDocument || globalThis.document).createElement(tag);
    if (className) el.className = className;
    if (text) el.textContent = text;
    return el;
  }

  function selectedProfile() {
    const id = Number(shared.dom.sVoice?.value);
    const profile = id ? catalog.getVoiceProfiles().find((/** @type {any} */ p) => p.id === id) : null;
    return profile && !isBuiltinCharacter(profile) ? profile : null;
  }

  function build() {
    const root = shared.dom.sVoiceWeights;
    if (ui?.root === root) return;
    root.innerHTML = '';
    const summary = make('summary');
    const body = make('div', 'custom-provider-box');
    const row = make('div', 'field-row-2');
    const selects = SLOTS.map((slot) => {
      const field = make('div', 'field');
      const label = make('label', '', slot.label);
      const select = make('select');
      select.id = `sVoiceWeights-${slot.list}`;
      label.setAttribute('for', select.id);
      select.addEventListener('change', () => { touched = true; syncSave(); });
      field.append(label, select);
      row.append(field);
      return select;
    });
    const hint = make('p', 'field-tip');
    hint.setAttribute('role', 'status');
    const save = make('button', 'btn primary', '保存权重');
    save.type = 'button';
    save.addEventListener('click', saveWeights);
    body.append(row, hint, save);
    root.append(summary, body);
    root.addEventListener('toggle', onToggle);
    ui = { root, summary, selects, hint, save };
  }

  function onToggle() {
    if (ui?.root.open) void fill();
  }

  /** Only the slots whose file really changes. @param {any} profile @returns {Record<string, string>} */
  function changes(profile) {
    /** @type {Record<string, string>} */
    const updates = {};
    SLOTS.forEach((slot, i) => {
      const picked = ui.selects[i].value;
      if (picked && !isSameFile(picked, profile[slot.column] || '')) updates[slot.column] = picked;
    });
    return updates;
  }

  function syncSave() {
    const profile = selectedProfile();
    const complete = ui.selects.every((/** @type {any} */ select) => select.value);
    ui.save.disabled = saving || !profile || !complete || !Object.keys(changes(profile)).length;
  }

  /** Shows the section for the selected character. Called on every selection or catalog change. */
  function sync() {
    if (!shared.dom?.sVoiceWeights) return;
    build();
    const profile = selectedProfile();
    ui.root.classList.toggle('hidden', !profile);
    if (!profile) {
      shownId = null;
      filledFor = '';
      revision += 1;
      return;
    }
    const names = SLOTS.map((slot) => fileName(profile[slot.column]) || '未配置');
    ui.summary.textContent = isUnweightedPackCharacter(profile) ? '语音权重：未配置' : `语音权重：${names.join(' · ')}`;
    if (shownId !== profile.id) {
      shownId = profile.id;
      ui.root.open = isUnweightedPackCharacter(profile);
    }
    if (ui.root.open) void fill();
    else syncSave();
  }

  async function fill() {
    const profile = selectedProfile();
    if (!profile) return;
    const mine = ++revision;
    const isCurrent = () => mine === revision && selectedProfile()?.id === profile.id;
    // A refresh for the same character and files keeps what the user picked but has not saved.
    const key = JSON.stringify([profile.id, ...SLOTS.map((slot) => profile[slot.column] || '')]);
    const picked = filledFor === key ? ui.selects.map((/** @type {any} */ select) => select.value) : [];
    if (filledFor !== key) {
      touched = false;
      ui.selects.forEach((/** @type {any} */ select) => { select.innerHTML = ''; });
      ui.hint.textContent = '正在查找权重文件…';
    }
    syncSave();
    let models;
    try {
      models = await scanModels();
    } catch (e) {
      if (!isCurrent()) return;
      ui.hint.textContent = `查找权重文件失败：${serverMessage(e) || '请点上方「扫描」重试'}`;
      return;
    }
    if (!isCurrent()) return;
    let missing = false;
    let hidden = 0;
    SLOTS.forEach((slot, i) => {
      const files = models?.[slot.list] || [];
      const kept = picked[i] && files.some((/** @type {any} */ file) => file.path === picked[i]) ? picked[i] : '';
      const value = kept || suggestWeight(profile, slot.column, files);
      fillSelect(ui.selects[i], files, value, slot.ext);
      if (!files.length) missing = true;
      hidden += models?.hidden?.[slot.list] || 0;
    });
    filledFor = key;
    ui.hint.textContent = missing
      ? '没有找到权重文件：把 .ckpt 和 .pth 放进这个角色的文件夹或 data 文件夹，再点上方「扫描」；用 GPT-SoVITS 训练的，请先在「设置中心 → 语音服务」选择引擎目录。'
      : `权重要和角色的参考音频是同一个人的声音，两个文件选同一次训练出来的。保存后立即生效，不用改 manifest.json。${hidden ? `还有 ${hidden} 个文件没列出，把要用的放进这个角色的文件夹会优先显示。` : ''}`;
    syncSave();
  }

  /** @param {any} select @param {any[]} files @param {string} value @param {string} ext */
  function fillSelect(select, files, value, ext) {
    select.innerHTML = '';
    /** @param {string} path @param {string} text */
    const add = (path, text) => {
      const opt = make('option', '', text);
      opt.value = path;
      opt.title = path;
      select.appendChild(opt);
    };
    if (!value) add('', files.length ? '（请选择）' : `（没有找到 ${ext} 文件）`);
    // In use but outside the scanned folders, past the list limit, or gone from the disk.
    else if (!files.some((file) => file.path === value)) add(value, `${fileName(value)}（当前配置，未扫描到）`);
    const labels = modelFileLabels(files);
    files.forEach((file, i) => add(file.path, labels[i]));
    select.value = value;
  }

  /** A finished choice of the user's (not a preselected file) waiting for 「保存权重」. */
  const hasPending = () => Boolean(ui && touched && ui.root.open && !ui.save.disabled);

  /** @returns {Promise<boolean>} false when the server did not take the files */
  async function saveWeights() {
    const profile = selectedProfile();
    if (!profile || saving) return true;
    const updates = changes(profile);
    if (!Object.keys(updates).length) return true;
    const hadFocus = globalThis.document?.activeElement === ui.save;
    saving = true;
    ui.save.disabled = true;
    try {
      await requestJson(`/api/voice/profiles/${profile.id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(updates),
      });
    } catch (e) {
      console.error('语音权重保存失败:', e);
      showToast(serverMessage(e) || '语音权重没有保存：权重文件要放在程序文件夹或 GPT-SoVITS 文件夹里，请检查后重试', 'error');
      saving = false;
      syncSave();
      if (hadFocus) ui.save.focus?.();
      return false;
    }
    saving = false;
    showToast(`「${profile.name}」的语音权重已保存`, 'success');
    try {
      await catalog.loadSessionVoiceSelect(getActive(), { preserveDraft: true });
    } catch (e) {
      console.error('音色列表刷新失败:', e);
    } finally {
      shared.callbacks.onCharactersChanged?.([profile.id]);
    }
    syncSave();
    // The button is disabled now and would drop the keyboard focus to the page.
    if (hadFocus && ui?.save.disabled) ui.summary.focus?.();
    const active = getActive();
    if (active && state.sessions.includes(active) && active.settings?.voiceProfileId === profile.id) {
      catalog.ensureSessionVoice(active, { silent: true });
    }
    return true;
  }

  function reset() {
    ui?.root.removeEventListener?.('toggle', onToggle);
    ui = null;
    shownId = null;
    filledFor = '';
    saving = false;
    revision += 1;
  }

  return { sync, reset, hasPending, saveWeights };
}
