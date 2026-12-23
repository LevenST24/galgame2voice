// @ts-check
/**
 * chat_pictures.js - The pictures shown to the characters, inside a chat backup file.
 *
 * Messages name their picture; the file keeps the pictures themselves, by that name, as base64 text.
 */
import { requestJson } from './api.js';

const MEDIA_TYPES = /** @type {Record<string, string>} */ ({ jpg: 'image/jpeg', png: 'image/png', webp: 'image/webp' });
const NAME = /^[0-9a-f]{32}\.(jpg|png|webp)$/;

/** @param {{ sessions: import('./session_data.js').ChatSession[] }} data @returns {string[]} the latest first */
function pictureNames(data) {
  const shown = data.sessions.flatMap(session => session.messages).filter(message => NAME.test(message.picture || ''));
  return [...new Set(shown.sort((a, b) => b.ts - a.ts).map(message => /** @type {string} */ (message.picture)))];
}

/** @param {ArrayBuffer} buffer */
function toBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let text = '';
  for (let at = 0; at < bytes.length; at += 0x8000) text += String.fromCharCode(...bytes.subarray(at, at + 0x8000));
  return btoa(text);
}

/**
 * Reads the pictures the chats name, the latest first, as long as they fit.
 * @param {{ sessions: import('./session_data.js').ChatSession[] }} data
 * @param {number} room bytes left in the file
 * @returns {Promise<{ pictures: Record<string, string>, leftOut: number }>} `leftOut` counts those there was no room for
 */
export async function packPictures(data, room) {
  /** @type {Record<string, string>} */
  const pictures = {};
  let leftOut = 0;
  for (const name of pictureNames(data)) {
    const response = await fetch(`/audio/pictures/${name}`);
    if (response.status === 404) continue; // Gone from this computer as well.
    if (!response.ok) throw new Error(`照片读取失败（HTTP ${response.status}）。`);
    const text = toBase64(await response.arrayBuffer());
    const cost = text.length + name.length + 6; // Quotes, colon and comma.
    if (cost > room) { leftOut += 1; continue; }
    room -= cost;
    pictures[name] = text;
  }
  return { pictures, leftOut };
}

/**
 * Stores a file's pictures here. One that cannot be stored is passed over; its message keeps the words.
 * @param {string} rawText the backup file
 */
export async function restorePictures(rawText) {
  const pictures = JSON.parse(rawText)?.pictures;
  if (!pictures || typeof pictures !== 'object') return;
  for (const [name, text] of Object.entries(pictures)) {
    const type = MEDIA_TYPES[NAME.exec(name)?.[1] || ''];
    if (!type || typeof text !== 'string') continue;
    try {
      const body = new Blob([Uint8Array.from(atob(text), char => char.charCodeAt(0))], { type });
      // The name comes from the picture's content, so it is the same here.
      await requestJson('/api/chat/pictures', { method: 'POST', headers: { 'Content-Type': type }, body });
    } catch (error) {
      console.warn('A picture in the backup was not stored:', error);
    }
  }
}
