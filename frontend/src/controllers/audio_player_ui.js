// @ts-check
// Audio Player & STT UI Controller
import {
  state,
  saveState,
} from '../store.js';
import {
  startListening,
  stopListening,
  isListening,
  voiceSupported,
  recorderSupported,
  audioStore,
} from '../voice.js';
import {
  getCachedAudioBlob,
} from '../cache.js';
import { streamAudioController } from '../audio_player.js';
import { showToast } from '../ui.js';

let _dom = {};
let _callbacks = {};
const inputDom = () => _callbacks.getInput?.() || _dom.input;
const micDom = () => _callbacks.getMicButton?.() || _dom.micBtn;

let currentVoice = null; // { msgId, paused, pause, resume, setPlaying, setProgress, stop }
let voiceRevision = 0;
let pendingPreparation = null;
const loadingOwners = new WeakMap();
let micTimer = null;
let micSecs = 0;
let micBase = '';
/** @type {{ text: string | null, audio: string | null, dur: number, blob: Blob | null }} */
let pendingVoice = { text: null, audio: null, dur: 0, blob: null };
const DEFAULT_INPUT_PLACEHOLDER = '说点什么，或点麦克风用语音输入…';
let micFinalizeTimers = [];
let micRevision = 0;
let micAutoEnded = false;
let micDiscardRecording = false;
let micAutoSendDisarmed = false;
let micAwaitingRecording = false;
let micFlushOnReady = false;
// stopMic has asked SpeechRecognition to stop. `listening` is already false, but onend has not run.
let micManualStop = false;
// onend already reported no final text, and this round never accepted an interim.
// The clip stays until the 1.4s give-up or the user starts a new typed line, so a
// following listen can still revoke it, and a typed send does not inherit it.
let micEmptySettled = false;
let micGiveUpElapsed = false;
// An interim was shown in the box. That draft still owns the clip after onend.
let micSawInterim = false;
/** A recording already claimed by a sent message, still waiting for MediaRecorder. */
/** @type {{ revision: number, onLate: (meta: { url: string, dur: number, blob: Blob }) => void, timer: ReturnType<typeof setTimeout> } | null} */
let lateVoice = null;

/** True while the player is recording, or the words are still on their way. */
export const isMicActive = () => isListening() || micTimer !== null || micAwaitingRecording;

export function cancelMic() {
  const wasListening = isListening() || micTimer !== null;
  ++micRevision;
  micAwaitingRecording = false;
  micManualStop = false;
  micEmptySettled = false;
  micGiveUpElapsed = false;
  micSawInterim = false;
  clearInterval(micTimer); micTimer = null;
  clearMicTimers();
  micAutoSendDisarmed = false;
  if (pendingVoice.audio) { try { URL.revokeObjectURL(pendingVoice.audio); } catch {} }
  pendingVoice = { text: null, audio: null, dur: 0, blob: null };
  stopListening(); updateMicUI(false);
  if (wasListening && inputDom()) inputDom().placeholder = DEFAULT_INPUT_PLACEHOLDER;
}

export function getCurrentVoice() {
  return currentVoice;
}

export function initAudioPlayerUi(dom, callbacks = {}) {
  _dom = dom;
  _callbacks = callbacks;

  streamAudioController.onError = (error) => {
    const isBrowserBlock = Boolean(error.message?.includes('浏览器'));
    const isDecodeFailure = error.code === 'AUDIO_DECODE_FAILED';
    showToast(isDecodeFailure || isBrowserBlock ? error.message
      : '部分语音暂时无法播放，已跳过并保留文字。可稍后在「对话记录」里再点「语音」重试；若反复失败，请打开「运行状态」检查服务。', 'info', (!isBrowserBlock && _callbacks.onOpenEngineStatus) ? {
        actionLabel: '检查运行状态',
        onAction: () => _callbacks.onOpenEngineStatus(),
      } : null);
  };

}

export function clearMicTimers() {
  micFinalizeTimers.forEach((t) => clearTimeout(t));
  micFinalizeTimers = [];
  micAutoEnded = false;
  micDiscardRecording = true;
  micFlushOnReady = false;
}

export function disarmMicAutoSend() {
  micFinalizeTimers.forEach((t) => clearTimeout(t));
  micFinalizeTimers = [];
  micAutoEnded = false;
  micAutoSendDisarmed = true;
  micFlushOnReady = false;
  // Recognition already ended with no text and no interim. Typing is a new line.
  if (micEmptySettled) releaseSettledSilence();
}

function releaseListeningUi() {
  clearInterval(micTimer);
  micTimer = null;
  stopListening();
  updateMicUI(false);
  if (inputDom()) inputDom().placeholder = DEFAULT_INPUT_PLACEHOLDER;
}

function clearLateVoice() {
  if (!lateVoice) return;
  clearTimeout(lateVoice.timer);
  lateVoice = null;
}

// Drop a clip that must not attach to whatever the user types next.
function releasePendingRecording({ keepFlush = false } = {}) {
  micFinalizeTimers.forEach((t) => clearTimeout(t));
  micFinalizeTimers = [];
  micAutoEnded = false;
  micDiscardRecording = true;
  micAwaitingRecording = false;
  if (!keepFlush) micFlushOnReady = false;
  if (pendingVoice.audio) {
    try { URL.revokeObjectURL(pendingVoice.audio); } catch { /* already revoked */ }
  }
  pendingVoice = { text: null, audio: null, dur: 0, blob: null };
}

// onend already said this round has no transcript. Drop the clip and say so.
function releaseSettledSilence() {
  const hadClip = Boolean(pendingVoice.audio) || micAwaitingRecording;
  micEmptySettled = false;
  releasePendingRecording();
  if (hadClip) showToast('没有识别到语音内容，请靠近麦克风再试', 'error');
}

// SpeechRecognition has fired onend after a manual stop, and no final transcript arrived.
function settleStoppedMic() {
  if (pendingVoice.text != null) return;
  const draft = micFlushOnReady ? (inputDom()?.value?.trim() || '') : '';
  micFlushOnReady = false;
  if (draft) {
    _callbacks.sendMessage?.(draft);
    return;
  }
  if (micDiscardRecording || micSawInterim) return;
  if (micAutoSendDisarmed) {
    releaseSettledSilence();
    return;
  }
  // Leave the clip in place until the existing 1.4s give-up. Releasing it here
  // would revoke a URL the next listen is still expected to find pending.
  micEmptySettled = true;
  if (micGiveUpElapsed) finalizeVoice();
}

// Enter while still listening, and the user has not edited the draft: stop this
// round and send once, after stop() delivers the final text and the recording.
export function deferMicSend() {
  if (micFlushOnReady) return true;
  if (!isListening() || micAutoSendDisarmed) return false;
  stopMic({ flushWhenReady: true });
  return true;
}

/**
 * @param {(meta: { url: string, dur: number, blob: Blob }) => void} [onLate]
 */
export function takePendingVoice(onLate) {
  const wasListening = isListening() || micTimer !== null;
  const dropSettledEmpty = micEmptySettled;
  let waitForBlob = Boolean(!dropSettledEmpty && micAwaitingRecording && !pendingVoice.audio && typeof onLate === 'function');
  const claimed = micRevision;
  micAwaitingRecording = false;
  ++micRevision;
  clearInterval(micTimer);
  micTimer = null;
  micFinalizeTimers.forEach((t) => clearTimeout(t));
  micFinalizeTimers = [];
  micAutoEnded = false;
  micFlushOnReady = false;
  micAutoSendDisarmed = false;
  micDiscardRecording = true;
  micEmptySettled = false;
  let { audio, dur, blob } = pendingVoice;
  pendingVoice = { text: null, audio: null, dur: 0, blob: null };
  if (dropSettledEmpty && audio) {
    try { URL.revokeObjectURL(audio); } catch { /* already revoked */ }
    audio = null;
    blob = null;
  }
  if (waitForBlob && typeof onLate === 'function') {
    if (lateVoice) clearTimeout(lateVoice.timer);
    const timer = setTimeout(() => {
      if (lateVoice?.revision !== claimed) return;
      lateVoice = null;
    }, 1400);
    lateVoice = { revision: claimed, onLate, timer };
  }
  if (wasListening) releaseListeningUi();
  return !waitForBlob && audio ? { url: audio, dur, blob } : undefined;
}

export function stopCurrentVoice() {
  ++voiceRevision;
  pendingPreparation?.abort();
  pendingPreparation = null;
  try {
    streamAudioController.interrupt(40);
  } catch (_) {}
  if (currentVoice) {
    const v = currentVoice;
    currentVoice = null;
    try {
      v.stop();
    } catch (_) {}
    try {
      v.setPlaying(false);
    } catch (_) {}
  }
}

export function playSingleAudio(getAudio, msgId, ctl, { objectUrl = null } = {}) {
  let audio = getAudio();
  let cancelled = false;
  let paused = false;

  const attach = () => {
    audio.ontimeupdate = () => {
      if (audio.duration && ctl && ctl.setProgress) ctl.setProgress(audio.currentTime / audio.duration);
    };
    audio.onended = () => {
      audio.ontimeupdate = null;
      audio.onended = null;
      audio.onerror = null;
      if (objectUrl) {
        try {
          URL.revokeObjectURL(objectUrl);
        } catch (_) {}
        objectUrl = null;
      }
      if (!cancelled) {
        if (ctl && ctl.setProgress) ctl.setProgress(1);
        if (ctl && ctl.setPlaying) ctl.setPlaying(false);
        if (currentVoice && currentVoice.msgId === msgId) currentVoice = null;
      }
    };
    audio.onerror = () => {
      if (cancelled) return;
      audio.ontimeupdate = null;
      audio.onended = null;
      audio.onerror = null;
      cancelled = true;
      if (ctl && ctl.setPlaying) ctl.setPlaying(false);
      if (currentVoice?.msgId === msgId) currentVoice = null;
      if (objectUrl) {
        try {
          URL.revokeObjectURL(objectUrl);
        } catch (_) {}
        objectUrl = null;
      }
      showToast('音频暂时无法播放，请在「对话记录」中再点一次「语音」或「播放录音」重试；若仍失败，请确认浏览器没有静音本页。', 'info');
    };
  };
  attach();

  currentVoice = {
    msgId,
    get paused() {
      return paused;
    },
    pause() {
      paused = true;
      audio.pause();
      if (ctl && ctl.setPlaying) ctl.setPlaying(false);
    },
    resume() {
      paused = false;
      const p = audio.play();
      if (p && typeof p.then === 'function') {
        p.then(() => {
          if (paused || cancelled) {
            audio.pause();
            if (ctl && ctl.setPlaying) ctl.setPlaying(false);
          } else {
            if (ctl && ctl.setPlaying) ctl.setPlaying(true);
          }
        }).catch((err) => {
          if (cancelled || paused || err?.name === 'AbortError') return;
          audio.onerror?.();
        });
      }
    },
    setPlaying: ctl?.setPlaying,
    setProgress: ctl?.setProgress,
    stop() {
      cancelled = true;
      paused = true;
      audio.pause();
      audio.ontimeupdate = null;
      audio.onended = null;
      audio.onerror = null;
      if (objectUrl) {
        try {
          URL.revokeObjectURL(objectUrl);
        } catch (_) {}
        objectUrl = null;
      }
    },
  };

  const p = audio.play();
  if (p && typeof p.then === 'function') {
    p.then(() => {
      if (paused || cancelled) {
        audio.pause();
        if (ctl && ctl.setPlaying) ctl.setPlaying(false);
      } else {
        if (ctl && ctl.setPlaying) ctl.setPlaying(true);
      }
    }).catch((err) => {
      if (cancelled || paused || err?.name === 'AbortError') return;
      audio.onerror?.();
    });
  }
}

// A loading request belongs to the click that created it. Switching sessions,
// clicking another message or starting a stream invalidates every late result.
function beginPlaybackLoad(msg, ctl) {
  stopCurrentVoice();
  const revision = voiceRevision;
  const controller = new AbortController();
  pendingPreparation = { controller, msgId: msg.id, abort: () => controller.abort() };
  ctl?.setLoading?.(true);
  if (ctl) loadingOwners.set(ctl, controller);
  const stopLoading = () => {
    if (ctl && loadingOwners.get(ctl) === controller) {
      loadingOwners.delete(ctl);
      ctl.setLoading?.(false);
    }
  };
  controller.signal.addEventListener('abort', stopLoading, { once: true });
  return {
    signal: controller.signal,
    current: () => revision === voiceRevision && !controller.signal.aborted,
    finish() {
      if (pendingPreparation?.controller === controller) pendingPreparation = null;
      stopLoading();
    },
  };
}

export async function playUserVoice(msg, ctl) {
  if (pendingPreparation?.msgId === msg.id) { stopCurrentVoice(); return; }
  if (currentVoice?.msgId === msg.id) {
    if (currentVoice.paused) currentVoice.resume();
    else currentVoice.pause();
    return;
  }
  const request = beginPlaybackLoad(msg, ctl);
  try {
    let rec = audioStore.get(msg.id);
    if (!rec && (msg.voiceKey || msg.audioUrl)) {
      const blob = await getCachedAudioBlob(msg.voiceKey || msg.audioUrl);
      if (!request.current()) return;
      if (blob) {
        rec = { url: URL.createObjectURL(blob), dur: msg.dur || 3 };
        audioStore.set(msg.id, rec);
      }
    }
    if (!request.current()) return;
    if (!rec) {
      ctl?.setPlaying?.(false);
      showToast('该条录音缓存已过期或被清理，无法播放。', 'info');
      return;
    }
    playSingleAudio(() => new Audio(rec.url), msg.id, ctl);
  } finally {
    request.finish();
  }
}

export function playVoice(msg, ctl) {
  if (msg?.role === 'user') return playUserVoice(msg, ctl);
}

function updateVoiceModeUI() {
  if (!state.global.voiceMode) stopCurrentVoice();
}

export function toggleVoiceMode() {
  state.global.voiceMode = !state.global.voiceMode;
  saveState();
  updateVoiceModeUI();
}

function updateMicUI(listening) {
  if (micDom()) {
    micDom().classList.toggle('listening', Boolean(listening));
    micDom().setAttribute('aria-pressed', listening ? 'true' : 'false');
  }
}

export function finalizeVoice() {
  micAwaitingRecording = false;
  clearMicTimers();
  const { text, audio, dur, blob } = pendingVoice;
  pendingVoice = { text: null, audio: null, dur: 0, blob: null };
  if (!text && !audio) return;
  micEmptySettled = false;
  if (!text && audio) {
    // 有录音但未识别出文字 → 不会发送，释放 Blob URL 避免泄漏
    try {
      URL.revokeObjectURL(audio);
    } catch (_) {}
  }
  if (text) {
    const sent = _callbacks.sendMessage?.(text, audio ? { url: audio, dur, blob } : undefined);
    if (sent === false && audio) {
      try {
        URL.revokeObjectURL(audio);
      } catch (_) {}
    }
  } else {
    showToast('没有识别到语音内容，请靠近麦克风再试', 'error');
  }
}

export function stopMic({ flushWhenReady = false } = {}) {
  clearInterval(micTimer);
  micTimer = null;
  clearMicTimers();
  micDiscardRecording = false;
  micManualStop = true;
  micEmptySettled = false;
  micGiveUpElapsed = false;
  updateMicUI(false);
  if (inputDom()) inputDom().placeholder = DEFAULT_INPUT_PLACEHOLDER;
  if (micAutoSendDisarmed) {
    stopListening();
    return;
  }
  micFlushOnReady = flushWhenReady;
  stopListening();
  // A synchronous onend already settled an empty result inside stopListening.
  if (micDiscardRecording && pendingVoice.text == null) return;
  const recordingReady = () => Boolean(pendingVoice.audio) || !micAwaitingRecording;
  micFinalizeTimers.push(
    setTimeout(() => {
      if (!isListening() && pendingVoice.text !== null && (!micFlushOnReady || recordingReady())) finalizeVoice();
    }, 600)
  );
  micFinalizeTimers.push(
    setTimeout(() => {
      // No final text yet. A recording alone is not a failed recognition until onend
      // says so. An Enter pressed while listening still has to send its draft.
      micGiveUpElapsed = true;
      if (pendingVoice.text !== null) finalizeVoice();
      else if (micFlushOnReady) {
        const draft = inputDom()?.value?.trim() || '';
        micFlushOnReady = false;
        if (draft) _callbacks.sendMessage?.(draft);
      } else if (micEmptySettled && !micAutoSendDisarmed && pendingVoice.audio) {
        finalizeVoice();
      }
    }, 1400)
  );
}

export function toggleMic() {
  clearMicTimers();
  if (isListening()) {
    stopMic();
    return false;
  }
  const busy = _callbacks.isBusy?.();
  if (busy) {
    const msg = busy === 'loading_older'
      ? '正在加载更早的聊天记录，完成后再用语音输入。'
      : busy === 'deleting'
        ? '正在删除这个对话，请稍候或切换到其他对话。'
        : '角色还在回复，等这段回复结束后再用语音输入。';
    showToast(msg, 'info');
    return false;
  }
  // A new listenGen drops any recorder callback the previous message was still waiting on.
  clearLateVoice();
  const revision = ++micRevision;
  micAutoEnded = false;
  micDiscardRecording = false;
  micAutoSendDisarmed = false;
  micFlushOnReady = false;
  micManualStop = false;
  micEmptySettled = false;
  micGiveUpElapsed = false;
  micSawInterim = false;
  const handle = startListening({
    onInterim: (t) => {
      if (revision !== micRevision || micAutoSendDisarmed) return;
      micSawInterim = true;
      if (inputDom()) {
        inputDom().value = `${micBase}${micBase ? ' ' : ''}${t}`;
      }
      if (_callbacks.autoGrow) _callbacks.autoGrow();
    },
    onText: (finalText) => {
      if (revision !== micRevision) return;
      const text = `${micBase ? micBase + ' ' : ''}${finalText}`.trim();
      if (micAutoSendDisarmed) {
        pendingVoice.text = text;
        micEmptySettled = false;
        return;
      }
      pendingVoice.text = text;
      micEmptySettled = false;
      if (inputDom()) inputDom().value = pendingVoice.text;
      if (_callbacks.autoGrow) _callbacks.autoGrow();
      if (micFlushOnReady && (pendingVoice.audio || !micAwaitingRecording)) {
        micFlushOnReady = false;
        finalizeVoice();
      }
    },
    onRecorded: (blob, dur) => {
      if (lateVoice && lateVoice.revision === revision) {
        const voice = lateVoice;
        lateVoice = null;
        clearTimeout(voice.timer);
        voice.onLate({ url: URL.createObjectURL(blob), dur, blob });
        return;
      }
      if (revision !== micRevision || micDiscardRecording) return;
      if (pendingVoice.audio) {
        try {
          URL.revokeObjectURL(pendingVoice.audio);
        } catch (_) {}
      }
      pendingVoice.audio = URL.createObjectURL(blob);
      pendingVoice.dur = dur;
      pendingVoice.blob = blob;
      micAwaitingRecording = false;
      if (micEmptySettled && micGiveUpElapsed && pendingVoice.text == null && !micAutoSendDisarmed && !micFlushOnReady) {
        finalizeVoice();
        return;
      }
      if (micFlushOnReady && pendingVoice.text) {
        micFlushOnReady = false;
        finalizeVoice();
        return;
      }
      if (micAutoEnded && pendingVoice.text) {
        micAutoEnded = false;
        micDiscardRecording = true;
        finalizeVoice();
      }
    },
    onRecordingSkipped: () => {
      if (revision !== micRevision) return;
      micAwaitingRecording = false;
      if (micFlushOnReady && pendingVoice.text != null) {
        micFlushOnReady = false;
        finalizeVoice();
      }
    },
    onError: (msg, code) => {
      if (revision !== micRevision) return;
      if (msg && !_callbacks.onMicTrouble?.(code)) showToast(msg, 'error');
      // The error toast already explains the failure. Drop the clip so onend does not
      // also say「没有识别到」, and so it cannot attach to the next typed line.
      if (!micManualStop || micAutoSendDisarmed) return;
      releasePendingRecording({ keepFlush: true });
    },
    onEnd: () => {
      if (revision !== micRevision) return;
      if (micManualStop) {
        settleStoppedMic();
        return;
      }
      clearInterval(micTimer);
      micTimer = null;
      clearMicTimers();
      updateMicUI(false);
      if (inputDom()) inputDom().placeholder = DEFAULT_INPUT_PLACEHOLDER;
      if (!pendingVoice.text) {
        micDiscardRecording = true;
        micAwaitingRecording = false;
        if (pendingVoice.audio) {
          try {
            URL.revokeObjectURL(pendingVoice.audio);
          } catch (_) {}
        }
        pendingVoice = { text: null, audio: null, dur: 0, blob: null };
        return;
      }
      if (micAutoSendDisarmed) {
        micDiscardRecording = false;
        return;
      }
      micAutoEnded = true;
      micDiscardRecording = false;
      const delayMs = pendingVoice.audio ? 0 : 600;
      micFinalizeTimers.push(
        setTimeout(() => {
          if (revision !== micRevision || !micAutoEnded) return;
          micAutoEnded = false;
          micDiscardRecording = true;
          if (!isListening() && pendingVoice.text !== null) finalizeVoice();
        }, delayMs)
      );
    },
  });
  if (!handle.ok) {
    micAwaitingRecording = false;
    showToast(handle.reason, 'error');
    return false;
  }
  micAwaitingRecording = recorderSupported();
  micBase = inputDom() ? inputDom().value : '';
  if (pendingVoice?.audio) {
    try {
      URL.revokeObjectURL(pendingVoice.audio);
    } catch (_) {}
  }
  pendingVoice = { text: null, audio: null, dur: 0, blob: null };
  micSecs = 0;
  updateMicUI(true);
  clearInterval(micTimer);
  micTimer = setInterval(() => {
    micSecs += 1;
    if (inputDom()) {
      inputDom().placeholder = `正在聆听… ${micSecs} 秒（停顿后自动发送，也可再次点击麦克风结束）`;
    }
  }, 1000);
  if (inputDom()) inputDom().placeholder = '正在聆听…（停顿后自动发送，也可再次点击麦克风结束）';
  if (!recorderSupported() && !voiceSupported()) {
    showToast('当前浏览器不支持语音输入，建议使用 Chrome / Edge', 'error');
  }
  return true;
}

export function revokeAllCachedAudioUrls() {
  audioStore.clear();
  if (pendingVoice && pendingVoice.audio) {
    try {
      URL.revokeObjectURL(pendingVoice.audio);
    } catch (_) {}
    pendingVoice.audio = null;
  }
}
