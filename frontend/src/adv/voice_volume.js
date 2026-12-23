// @ts-check
/**
 * voice_volume.js - How loud each character speaks in the chat.
 *
 * Voices come out as loud as their recordings, so one character can be much quieter than the next, or than the music.
 * Kept in this browser, by character.
 */
import streamAudioController from '../audio_player.js';
import { homeExcerpt } from './actions.js';

export const VOICE_VOLUME_STORAGE_KEY = 'g2v.voiceVolume.v1';
export const VOICE_VOLUME = { min: 20, max: 200, step: 5, normal: 100 };

/** @returns {Storage | null} */
function browserStorage() {
  try { return globalThis.localStorage || null; } catch { return null; }
}

/**
 * @param {{
 *   getCharacter: () => any,
 *   getSession?: () => any,
 *   voice?: any,
 *   storage?: Pick<Storage, 'getItem' | 'setItem'> | null,
 * }} options
 */
export function createVoiceVolume({ getCharacter, getSession = () => null, voice = streamAudioController, storage = browserStorage() }) {
  /** Percent by character id; only those that were changed. @type {Record<string, number>} */
  let saved = {};
  try {
    const stored = JSON.parse(storage?.getItem(VOICE_VOLUME_STORAGE_KEY) || '{}');
    for (const [id, percent] of Object.entries(stored || {})) {
      if (Number.isFinite(percent)) saved[id] = Math.min(VOICE_VOLUME.max, Math.max(VOICE_VOLUME.min, Number(percent)));
    }
  } catch { /* every character as recorded */ }

  const get = () => saved[getCharacter()?.id] ?? VOICE_VOLUME.normal;
  let sampling = false;
  voice.getVolume = () => get() / 100;

  function stopSample() {
    if (sampling) voice.stopLine?.({ fadeMs: 0 });
    sampling = false;
  }

  return {
    get,
    /** @param {number} percent */
    set(percent) {
      const id = getCharacter()?.id;
      if (id == null || percent === get()) return;
      saved = { ...saved, [id]: percent };
      if (percent === VOICE_VOLUME.normal) delete saved[id];
      try { storage?.setItem(VOICE_VOLUME_STORAGE_KEY, JSON.stringify(saved)); } catch { /* lasts until the page closes */ }
      voice.setVolume?.(percent / 100);
    },
    /**
     * Plays the character's last line this loud. A line the chat is still in the middle of is left alone.
     * @param {number} percent
     * @returns {boolean} whether there was a line to play
     */
    sample(percent) {
      if (sampling) stopSample();
      const { line, messageId } = homeExcerpt(getSession()?.messages);
      const chunks = line?.audio?.status === 'ready' ? line.audio.chunks : [];
      if (!chunks?.length || voice.isPlaying) return false;
      sampling = true;
      Promise.resolve(voice.playLine(line.index, chunks, { msgId: messageId, volume: percent / 100 }))
        .catch(() => {}).finally(() => { if (!voice.isPlaying) sampling = false; });
      return true;
    },
    stopSample,
    destroy() { stopSample(); voice.getVolume = null; },
  };
}
