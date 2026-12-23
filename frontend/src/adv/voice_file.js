// @ts-check
/** voice_file.js - Saves the voice of one line as a file named after who said what. */
import { splitGraphemes } from './graphemes.js';

/** @param {{ character_name?: string, zh?: string, ja?: string, audio_url: string }} line */
export function voiceFilename(line) {
  const clean = (/** @type {string | undefined} */ text, /** @type {number} */ length) => splitGraphemes(
    String(text || '').replace(/[\\/:*?"<>|\u0000-\u001f]/g, ' ').replace(/\s+/g, ' ').trim(),
  ).slice(0, length).join('').replace(/[. ]+$/, '');
  const extension = /\.(\w{2,4})(?:\?|$)/.exec(line.audio_url)?.[1] || 'wav';
  return `${[clean(line.character_name, 20) || '角色', clean(line.zh || line.ja, 30)].filter(Boolean).join(' ')}.${extension}`;
}

/**
 * Fetched first, so that it also works with an access token, which a plain link cannot send.
 * @param {any} doc @param {Parameters<typeof voiceFilename>[0]} line
 */
export async function saveVoiceFile(doc, line) {
  const response = await fetch(line.audio_url);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const url = URL.createObjectURL(await response.blob());
  const link = doc.createElement('a');
  link.href = url; link.download = voiceFilename(line);
  doc.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
