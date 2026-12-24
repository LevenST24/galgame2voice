// @ts-check
// Pure helpers for the New-Character Wizard: WAV duration parsing, step validation,
// and multipart FormData assembly.
import { BEHAVIOR_EMOTION_OPTIONS, formatEmotionLabel } from './behavior_schema.js';

export const MIN_REF_AUDIO_S = 3;
export const MAX_REF_AUDIO_S = 10;
export const MAX_PORTRAIT_BYTES = 10 * 1024 * 1024;
export const MAX_AUDIO_BYTES = 32 * 1024 * 1024;
export const MAX_IDENTITY_LEN = 100;
export const MAX_DESCRIPTION_LEN = 2000;
export const MAX_SYSTEM_PROMPT_LEN = 20000;

export const ALLOWED_IMAGE_EXTS = Object.freeze(['.png', '.jpg', '.jpeg', '.webp']);
export const ALLOWED_AUDIO_EXTS = Object.freeze(['.wav', '.ogg', '.mp3', '.flac', '.m4a', '.aac']);
export const WORK_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;

/** @type {ReadonlyArray<[string, string]>} */
export const WIZARD_EMOTION_OPTIONS = Object.freeze(
  BEHAVIOR_EMOTION_OPTIONS.filter(([code]) => Boolean(code)),
);
const VALID_WIZARD_EMOTIONS = new Set(WIZARD_EMOTION_OPTIONS.map(([code]) => code));

export const LANG_OPTIONS = Object.freeze([
  ['ja', '日语 (ja)'],
  ['zh', '中文 (zh)'],
  ['en', '英语 (en)'],
]);

/**
 * @typedef {{
 *   name: string,
 *   text: string,
 *   lang: string,
 *   description: string,
 *   audioFile: File | Blob | null,
 *   audioName: string,
 *   durationS: number | null,
 *   durationError: string,
 *   durationProbing: boolean,
 *   probeToken: number,
 *   portraitFile: File | Blob | null,
 *   portraitName: string,
 *   portraitUrl: string,
 * }} MakerEmotionRow
 *
 * @typedef {{
 *   name: string,
 *   characterId: string,
 *   work: string,
 *   description: string,
 *   systemPrompt: string,
 *   defaultPortraitFile: File | Blob | null,
 *   defaultPortraitName: string,
 *   defaultPortraitUrl: string,
 *   defaultEmotionIndex: number,
 *   textOnly: boolean,
 *   lore: Array<{ keywords: string[], content: string }>,
 *   openings: Array<{ title: string, text: string }>,
 *   emotions: MakerEmotionRow[],
 * }} MakerDraft
 */

/** @returns {MakerEmotionRow} */
export function createEmptyEmotionRow(presetName = WIZARD_EMOTION_OPTIONS[0][0]) {
  return {
    name: presetName,
    text: '',
    lang: 'ja',
    description: '',
    audioFile: null,
    audioName: '',
    durationS: null,
    durationError: '',
    durationProbing: false,
    probeToken: 0,
    portraitFile: null,
    portraitName: '',
    portraitUrl: '',
  };
}

/** @returns {MakerDraft} */
export function createEmptyMakerDraft() {
  return {
    name: '',
    characterId: '',
    work: '',
    description: '',
    systemPrompt: '',
    defaultPortraitFile: null,
    defaultPortraitName: '',
    defaultPortraitUrl: '',
    defaultEmotionIndex: 0,
    textOnly: false,
    lore: [],
    openings: [],
    emotions: [createEmptyEmotionRow(WIZARD_EMOTION_OPTIONS[0][0])],
  };
}

/**
 * @param {string} filename
 * @returns {string}
 */
export function fileExt(filename) {
  const clean = String(filename || '').trim().toLowerCase();
  const idx = clean.lastIndexOf('.');
  return idx >= 0 ? clean.slice(idx) : '';
}

/**
 * @param {File | Blob | null} file
 * @param {string} filename
 * @param {string} label
 * @returns {string}
 */
export function validateImageFile(file, filename, label) {
  if (!file) return `请选择${label}`;
  const ext = fileExt(filename || /** @type {any} */ (file)?.name || '');
  if (!ALLOWED_IMAGE_EXTS.includes(ext)) {
    return `${label}仅支持 PNG / JPG / WebP 格式`;
  }
  if (file.size <= 0) return `${label}文件为空，请重新选择`;
  if (file.size > MAX_PORTRAIT_BYTES) {
    return `${label}不能超过 10 MiB，请压缩后重试`;
  }
  return '';
}

/**
 * Parses duration in seconds from a PCM / RIFF WAVE ArrayBuffer without decoding audio.
 * @param {ArrayBuffer | Uint8Array | null | undefined} input
 * @returns {number | null}
 */
export function parseWavDuration(input) {
  if (!input) return null;
  const bytes = input instanceof Uint8Array
    ? input
    : (input instanceof ArrayBuffer ? new Uint8Array(input) : null);
  if (!bytes || bytes.byteLength < 44) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const tag = (off) => String.fromCharCode(
    view.getUint8(off),
    view.getUint8(off + 1),
    view.getUint8(off + 2),
    view.getUint8(off + 3),
  );
  if (tag(0) !== 'RIFF' || tag(8) !== 'WAVE') return null;

  let byteRate = 0;
  let dataSize = -1;
  let pos = 12;
  while (pos + 8 <= bytes.byteLength) {
    const id = tag(pos);
    const size = view.getUint32(pos + 4, true);
    const bodyStart = pos + 8;
    if (bodyStart > bytes.byteLength) break;
    if (id === 'fmt ' && size >= 12 && bodyStart + 12 <= bytes.byteLength) {
      byteRate = view.getUint32(bodyStart + 8, true);
    } else if (id === 'data') {
      dataSize = Math.min(size, Math.max(0, bytes.byteLength - bodyStart));
      break;
    }
    pos = bodyStart + size + (size % 2);
  }
  if (byteRate <= 0 || dataSize <= 0) return null;
  const duration = dataSize / byteRate;
  return Number.isFinite(duration) && duration > 0 ? duration : null;
}

/**
 * Reads audio duration quickly from WAV header bytes, falling back to `<audio>` metadata
 * in real browsers for OGG / MP3 / FLAC / M4A / AAC files.
 * @param {File | Blob} file
 * @param {{ createAudio?: () => any, timeoutMs?: number }} [options]
 * @returns {Promise<number | null>}
 */
export async function probeAudioFileDuration(file, { createAudio, timeoutMs = 4000 } = {}) {
  if (!file) return null;
  try {
    const buf = await file.arrayBuffer();
    const wavDur = parseWavDuration(buf);
    if (wavDur !== null) return wavDur;
  } catch {
    // Fall through to browser metadata probe.
  }

  const audioFactory = createAudio || (() => (
    typeof globalThis.document?.createElement === 'function'
      ? globalThis.document.createElement('audio')
      : null
  ));
  if (typeof globalThis.URL?.createObjectURL !== 'function') return null;
  const audio = audioFactory();
  if (!audio || typeof audio.addEventListener !== 'function') return null;

  return new Promise((resolve) => {
    let settled = false;
    let url = '';
    /** @type {ReturnType<typeof setTimeout> | null} */
    let timer = null;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      if (timer !== null) clearTimeout(timer);
      try { audio.removeAttribute?.('src'); } catch { /* ignore */ }
      if (url) {
        try { globalThis.URL.revokeObjectURL(url); } catch { /* ignore */ }
      }
      resolve(typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null);
    };
    timer = setTimeout(() => finish(null), timeoutMs);
    audio.preload = 'metadata';
    audio.addEventListener('loadedmetadata', () => finish(audio.duration));
    audio.addEventListener('error', () => finish(null));
    try {
      url = globalThis.URL.createObjectURL(file);
      audio.src = url;
    } catch {
      finish(null);
    }
  });
}

/** @param {number} durationS */
export function isDurationInRange(durationS) {
  return Number.isFinite(durationS) && durationS >= MIN_REF_AUDIO_S && durationS <= MAX_REF_AUDIO_S;
}

/**
 * @param {MakerDraft} draft
 * @returns {string}
 */
export function validateStep1(draft) {
  const name = draft.name.trim();
  if (!name) return '请填写角色名';
  if (name.length > MAX_IDENTITY_LEN) return `角色名不能超过 ${MAX_IDENTITY_LEN} 个字符`;
  const cid = draft.characterId.trim();
  if (cid && (cid.length > MAX_IDENTITY_LEN || /[\\/:*?"<>|]/.test(cid) || cid.includes('..'))) {
    return '角色 ID 包含非法字符或超过 100 个字符';
  }
  const work = draft.work.trim();
  if (work && !WORK_ID_RE.test(work)) {
    return '作品 ID 只能包含英文字母、数字、下划线或短横线（1–64 个字符）';
  }
  if (draft.description.trim().length > MAX_DESCRIPTION_LEN) {
    return `简介不能超过 ${MAX_DESCRIPTION_LEN} 个字符`;
  }
  const prompt = draft.systemPrompt.trim();
  if (!prompt) return '请填写人设文字';
  if (prompt.length > MAX_SYSTEM_PROMPT_LEN) {
    return `人设文字不能超过 ${MAX_SYSTEM_PROMPT_LEN} 个字符`;
  }
  return '';
}

/**
 * @param {MakerDraft} draft
 * @returns {string}
 */
export function validateStep2(draft) {
  if (!draft.defaultPortraitFile) return '请先上传一张默认立绘（PNG / JPG / WebP）';
  return validateImageFile(draft.defaultPortraitFile, draft.defaultPortraitName, '默认立绘');
}

/**
 * Synchronous duplicate-file signature from name, size, and lastModified metadata.
 * Never reads file bytes or computes content hashes.
 * @param {File | Blob | null | undefined} file
 * @param {string} fallbackName
 * @returns {string | null}
 */
export function audioFileSignature(file, fallbackName) {
  if (!file) return null;
  const name = String(/** @type {any} */ (file)?.name || fallbackName || '').trim();
  const size = file?.size;
  const lastModified = /** @type {any} */ (file)?.lastModified;
  if (!name || typeof size !== 'number' || !Number.isFinite(lastModified)) return null;
  return `${name}\0${size}\0${lastModified}`;
}

/**
 * @param {MakerDraft} draft
 * @returns {string}
 */
export function validateStep3(draft) {
  if (draft.textOnly) return '';
  if (!draft.emotions.length) return '请至少添加一个情绪及其参考音频';
  const seen = new Set();
  const seenAudio = new Map();
  for (let i = 0; i < draft.emotions.length; i += 1) {
    const row = draft.emotions[i];
    const code = row.name.trim();
    const label = formatEmotionLabel(code) || `第 ${i + 1} 行`;
    if (!code || !VALID_WIZARD_EMOTIONS.has(code)) return `请为第 ${i + 1} 行选择一个有效情绪`;
    if (seen.has(code)) return `情绪「${label}」重复，请选择不同情绪`;
    seen.add(code);
    if (!row.audioFile) return `请为情绪「${label}」选择参考音频文件`;
    const audioSig = audioFileSignature(row.audioFile, row.audioName);
    if (audioSig !== null) {
      if (seenAudio.has(audioSig)) {
        return `情绪「${label}」和「${seenAudio.get(audioSig)}」选了同一个音频文件，每个情绪需要不同的参考音频`;
      }
      seenAudio.set(audioSig, label);
    }
    if (row.audioFile.size > MAX_AUDIO_BYTES) return `情绪「${label}」的参考音频不能超过 32 MiB`;
    if (row.durationProbing) return `正在读取情绪「${label}」的音频时长，请稍候`;
    if (row.durationS !== null && !isDurationInRange(row.durationS)) {
      return `情绪「${label}」的参考音频时长为 ${row.durationS.toFixed(1)} 秒，需要 3–10 秒`;
    }
    if (!row.text.trim()) return `请填写情绪「${label}」的参考文本`;
    if (row.text.trim().length > 500) return `情绪「${label}」的参考文本不能超过 500 个字符`;
    if (!['ja', 'zh', 'en'].includes(row.lang)) return `请选择情绪「${label}」的语言（ja / zh / en）`;
    if (row.portraitFile) {
      const imgErr = validateImageFile(row.portraitFile, row.portraitName, `情绪「${label}」的立绘`);
      if (imgErr) return imgErr;
    }
  }
  if (draft.defaultEmotionIndex < 0 || draft.defaultEmotionIndex >= draft.emotions.length) {
    return '请选择一个默认情绪';
  }
  return '';
}

/**
 * Builds the multipart FormData payload for `POST /api/characters/create`.
 * @param {MakerDraft} draft
 * @returns {FormData}
 */
export function buildCreateCharacterFormData(draft) {
  const form = new FormData();
  form.append('name', draft.name.trim());
  form.append('character_id', draft.characterId.trim());
  form.append('work', draft.work.trim());
  form.append('description', draft.description.trim());
  form.append('system_prompt', draft.systemPrompt.trim());
  const defIdx = Math.max(0, Math.min(draft.emotions.length - 1, draft.defaultEmotionIndex));
  form.append('default_emotion', draft.emotions[defIdx]?.name.trim() || '');
  const emotionsMeta = draft.emotions.map((row) => ({
    name: row.name.trim(),
    text: draft.textOnly ? '' : row.text.trim(),
    lang: row.lang || 'ja',
    description: row.description.trim(),
  }));
  form.append('emotions', JSON.stringify(emotionsMeta));
  if (draft.textOnly) form.append('text_only', '1');
  if (draft.lore.length) form.append('lore', JSON.stringify(draft.lore));
  if (draft.openings.length) form.append('openings', JSON.stringify(draft.openings));

  if (draft.defaultPortraitFile) {
    form.append('portrait_default', draft.defaultPortraitFile, draft.defaultPortraitName || 'default.png');
  }
  draft.emotions.forEach((row, idx) => {
    if (row.audioFile && !draft.textOnly) {
      form.append(`emotion_audio_${idx}`, row.audioFile, row.audioName || `emotion_${idx}.wav`);
    }
    if (row.portraitFile) {
      form.append(`portrait_emotion_${idx}`, row.portraitFile, row.portraitName || `emotion_${idx}.png`);
    }
  });
  return form;
}
