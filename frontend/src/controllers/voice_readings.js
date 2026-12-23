// @ts-check
// "念错的词": the player's own readings for words the voice gets wrong. A finished row saves itself.
import { requestJson as defaultRequestJson } from '../api.js';
import { getErrorMessage } from '../request.js';

const API = '/api/voice/readings';

/** @typedef {{ written: string, reading: string }} Reading */

/**
 * @param {{ requestJson?: typeof defaultRequestJson, doc?: any }} [deps]
 */
export function initVoiceReadings({ requestJson = defaultRequestJson, doc = globalThis.document } = {}) {
  const rows = doc?.getElementById?.('gVoiceReadingRows');
  const addButton = doc?.getElementById?.('gVoiceReadingAdd');
  const status = doc?.getElementById?.('gVoiceReadingStatus');
  let disposed = false;
  let loaded = false;
  let loading = false;
  let saved = '[]';
  let queue = Promise.resolve();

  /** @param {string} text */
  const setStatus = (text) => { if (status) status.textContent = text; };
  /** @returns {any[]} */
  const rowList = () => Array.from(rows?.children || []);
  /** @param {any} row @returns {Reading} */
  const readRow = (row) => ({ written: row.children[0].value.trim(), reading: row.children[1].value.trim() });

  /** @param {Reading} [item] */
  function addRow({ written, reading } = { written: '', reading: '' }) {
    const row = doc.createElement('div');
    row.className = 'reading-row';
    const word = doc.createElement('input');
    word.value = written;
    word.placeholder = '词，例如 小雨';
    word.maxLength = 20;
    word.setAttribute('aria-label', '念错的词');
    const sound = doc.createElement('input');
    sound.value = reading;
    sound.placeholder = '读音，例如 kosame';
    sound.maxLength = 40;
    sound.setAttribute('aria-label', '正确的读音');
    for (const input of [word, sound]) {
      input.autocomplete = 'off';
      input.spellcheck = false;
      input.addEventListener('change', save);
    }
    const remove = doc.createElement('button');
    remove.type = 'button';
    remove.className = 'btn-input-action';
    remove.textContent = '删除';
    remove.addEventListener('click', () => {
      row.remove();
      save();
      addButton?.focus?.();
    });
    row.append(word, sound, remove);
    rows.append(row);
    return word;
  }

  /** @returns {Promise<void>} */
  function save() {
    queue = queue.then(async () => {
      if (disposed || !loaded) return;
      // A row with only one side filled is still being typed; the finished ones are saved without it.
      const finished = rowList().filter((row) => { const { written, reading } = readRow(row); return written && reading; });
      const readings = finished.map(readRow);
      const unfinished = rowList().some((row) => { const { written, reading } = readRow(row); return Boolean(written) !== Boolean(reading); });
      const body = JSON.stringify(readings);
      const pending = unfinished ? '词和读音都填好后才会保存。' : '';
      if (body === saved) { setStatus(pending); return; }
      setStatus('正在保存…');
      try {
        const data = await requestJson(API, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ readings }),
        }, { timeoutMs: 15000 });
        if (disposed) return;
        // Show the kana that will be spoken, so a wrong romaji is easy to spot.
        const kana = new Map((data?.readings || []).map((/** @type {Reading} */ item) => [item.written, item.reading]));
        finished.forEach((row, index) => {
          const now = readRow(row);
          const reading = kana.get(now.written);
          if (reading && now.reading === readings[index].reading) row.children[1].value = reading;
        });
        saved = JSON.stringify(finished.map((row, index) => ({
          written: readings[index].written, reading: kana.get(readings[index].written) || readings[index].reading,
        })));
        setStatus(`已保存。${pending || '之后生成的语音会按这里的读音念。'}`);
      } catch (/** @type {any} */ err) {
        if (!disposed) setStatus(`没有保存：${getErrorMessage(err?.data, err?.message || '请稍后再试。')}`);
      }
    });
    return queue;
  }

  async function load() {
    if (disposed || loaded || loading || !rows) return;
    loading = true;
    if (addButton) addButton.disabled = true;
    try {
      const data = await requestJson(API, {}, { timeoutMs: 15000 });
      if (disposed) return;
      const readings = data?.readings || [];
      rows.replaceChildren();
      readings.forEach(addRow);
      saved = JSON.stringify(readings);
      loaded = true;
      if (addButton) addButton.disabled = false;
      setStatus('');
    } catch (/** @type {any} */ err) {
      if (!disposed) setStatus(`读取失败：${getErrorMessage(err?.data, err?.message || '')} 重新打开这一页再试。`);
    } finally {
      loading = false;
    }
  }

  const onAdd = () => { if (loaded) addRow().focus?.(); };
  addButton?.addEventListener('click', onAdd);

  return {
    load,
    save,
    dispose() {
      disposed = true;
      addButton?.removeEventListener('click', onAdd);
    },
  };
}
