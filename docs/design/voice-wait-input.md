# Voice still generating after the reply text is complete (r67 R6 / v3.4)

Status: option A implemented 2026-11-24; option B (interruptible tail voice) implemented 2026-12-13.

## Problem

A turn stays open until every sentence's voice job settles. When GPT-SoVITS stalls,
that can take a long time after the last line of text has already arrived and been read:
`TTS_TIMEOUT.read` is 300 s and `TTS_JOB_TIMEOUT_SECONDS` is 600 s
(`2 * SWITCH_TIMEOUT.read + TTS_TIMEOUT.read + 60`).

During that tail the stage previously kept the player waiting before they could send
their next message:

- Before option A, `line_player.moveToNextLine()` entered `waiting_line` and hid the
  input behind `……` dots until `done` arrived.
- Under option A, the input opened in the voice tail with `canSend: false`, letting
  the player draft the next message, but still blocking Send until every remaining
  sentence finished synthesizing (or timed out) unless the player manually clicked
  「停止」.

## Design (Option B: Interruptible Tail Voice)

Keep #566's quiet style: no modal, no spinner, no countdown.

1. **Backend: announce when only voice is left.** At the end of `_llm_producer`, after
   `text_pipe.finalize()` succeeds and all lines are queued, emit one `progress` frame
   with `stage: "voice"` (bypassing the 5 s throttle in `_note_reply_progress`) when
   at least one voice job is still unsettled, and never after a model error or cancel.
   When `_pump_events` emits this frame (after every `line` event has been announced),
   it marks the session's active `_TurnLock` owner in `turn_ownership.py` as
   `voice_tail_only = True`.
2. **Backend: cooperative tail-voice hand-over.** `ChatRequest` / `ChatService.stream_chat`
   accepts `interrupt_voice_tail: bool = False`. When a follow-up request on the same
   session arrives with `interrupt_voice_tail=True`:
   - `serialize_stream_turn` triggers the active owner's `cancel_event` **only if** the
     active turn is already in `voice_tail_only` (it never interrupts an active LLM
     text generation!).
   - The active turn immediately cancels its scheduled TTS jobs (`TtsScheduler`),
     finishes its shielded teardown (persisting the complete text + already-finished
     line audio once, marking unfinished tail lines as `failed` so they remain
     repairable in LOG, and settling affection strictly once), yields `truncated: false`
     when closing an early-exit stream with `reply_complete=True`, and releases
     `_TurnLock`.
   - The new turn acquires `_TurnLock` immediately after teardown completes — zero
     session-busy conflict, zero interleaved history, and the new turn's context sees
     the full preceding reply.
3. **Frontend: send-to-interrupt in the voice tail.**
   - `ai.js` forwards `progress` (`stage: "voice"`) and sends `interrupt_voice_tail: true`
     on the follow-up request when interrupting the same session's voice tail.
   - `conversation.js` tracks `textComplete` per turn, exposes `inVoiceTail` and
     `canSend`, and allows `send()` during the voice tail (while still rejecting
     concurrent sends / double-clicks during active LLM generation, `loadingOlder`, or
     `deleting`).
   - On send-to-interrupt, `conversation.js` validates the new prompt first, immediately
     stops current Web Audio playback (preventing cross-talk), cancels the previous SSE
     stream and warm-up audio fetches (preserving Turn 1's complete text and finished
     line audio locally), and starts Turn 2 cleanly.
   - `line_player.js` enters input with `{ canSend: true, voicePending: true }` in
     `enterVoiceTail()`, unlocks sending immediately if the player was already editing
     when `textComplete()` arrives, and enables `canSend` in `beginPlayerEdit()` once
     `textDone` is set.
   - `textbox.js` keeps Send enabled during the voice tail, shows the quiet placeholder
     「语音还在准备，可直接发送下一句（发送将跳过剩余语音）」 and send-button title
     「发送并跳过剩余语音 (Enter)」, and resets them once `done` settles if the player
     did not send yet (preserving the draft).

## Tests

Covered in `tests/test_voice_tail_progress.py`, `tests/test_v34_flow_and_telemetry.py`,
`tests/test_line_player.mjs`, `tests/test_adv_textbox.mjs`, `tests/test_conversation.mjs`,
`tests/test_adv_app.mjs`, and `tests/test_v34_interruptible_tail_tts.mjs`:

- Backend: `progress` `voice` emitted after the last `line`; a follow-up turn with
  `interrupt_voice_tail=True` cancels slow tail TTS immediately, persists complete text
  + finished line audio, settles affection strictly once, releases the session lock
  cleanly, feeds the full Turn 1 reply into Turn 2's history, and never interrupts
  active LLM generation.
- Frontend: `text_complete` opens input with send enabled and the quiet tail-skip note;
  sending stops Web Audio immediately (zero cross-talk), cancels Turn 1 cleanly without
  stale event leakage, and sends Turn 2 with `interrupt_voice_tail: true`; rapid
  double-clicks during Turn 2's LLM generation remain blocked; letting `done` settle
  naturally preserves the draft and restores normal placeholder/title.
