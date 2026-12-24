// The page reads the same samples of the chat stream that the server's tests write (contracts/sse_turn_reply_v1.json).
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { test } from 'node:test';
import { normalizeLines } from '../frontend/src/session_data.js';
import { mapBackendMessage } from '../frontend/src/session_sync.js';
import { conversationHarness } from './helpers/js_a_cases.mjs';

const contract = JSON.parse(fs.readFileSync(new URL('./contracts/sse_turn_reply_v1.json', import.meta.url), 'utf8'));
const { sse_events: ev, edge_cases: edges } = contract;

// Plays the samples to a conversation as one reply.
async function play(...samples) {
  const app = conversationHarness();
  app.session.id = 'sess_contract_1';
  const seen = {};
  for (const type of new Set([...samples.map(sample => sample.event), 'text_complete', 'line', 'line_audio'])) {
    seen[type] = [];
    app.conversation.on(type, payload => seen[type].push(structuredClone(payload)));
  }
  app.conversation.send('早安');
  await app.stream.requests[0].packet(samples.map(sample => [sample.event, sample.data]));
  assert.equal(app.conversation.busy, false);
  return { ...app, seen, reply: app.session.messages.find(message => message.role === 'assistant') };
}

test('a complete reply of three lines: voiced, silent and failed', async () => {
  const { seen, reply, cached } = await play(
    ev.turn_started, ev.progress_queued, ev.progress_thinking, ev.text_delta_0, ev.line_0,
    ev.voice_job_0_started, ev.voice_job_0_finished, ev.audio_chunk_0, ev.line_audio_ready,
    ev.text_delta_1, ev.line_1, ev.line_audio_skipped, ev.line_2, ev.voice_job_2_started, ev.progress_voice,
    ev.voice_job_2_finished, ev.audio_chunk_error_2, ev.line_audio_failed, ev.done_complete,
  );
  const final = ev.done_complete.data;
  assert.deepEqual([seen.progress.map(data => data.stage), seen.text_complete.length], [['queued', 'thinking'], 1]);
  assert.deepEqual(seen.text.map(event => event.text), ['早安。', final.chinese]);
  assert.deepEqual(seen.line.map(event => event.line.index), [0, 1, 2]);
  assert.deepEqual(seen.line_audio.map(event => event.status), ['ready', 'skipped', 'failed']);
  assert.match(seen.done[0].meta.audioError, /语音/);
  assert.deepEqual([reply.serverUserMessageId, reply.serverMessageId, reply.turnConflict], [101, 102, undefined]);
  assert.deepEqual([reply.content, reply.japanese], [final.chinese, final.japanese]);
  assert.deepEqual(reply.lines, normalizeLines(final.lines));
  assert.deepEqual([cached, reply.audioUrls], [['/audio/cache/contract_0.wav'], ['/audio/cache/contract_0.wav']]);
  const stored = contract.persisted_assistant_message, read = mapBackendMessage(stored);
  assert.deepEqual([read.serverMessageId, read.content, read.japanese, read.lines],
    [102, stored.content_chinese, stored.content_japanese, normalizeLines(stored.lines)]);
});

test('early, repeated, incomplete and unknown frames neither lose nor double a line or its voice', async () => {
  const { missing_fields: missing, id_conflict: conflict, out_of_order: order, unknown_events: unknown } = edges;
  const run = await play(missing.turn_started_missing_id, missing.line_missing_index, missing.text_empty_delta,
    missing.progress_missing_stage, missing.voice_job_invalid_index, missing.audio_chunk_error_empty_error, ev.line_0,
    ev.line_audio_ready, order.line_audio_before_line.authoritative_done);
  assert.deepEqual([run.seen.line.length, run.seen.text_complete.length], [1, 0]);
  assert.equal(run.reply.serverUserMessageId, undefined);

  const chunk = order.audio_chunk_before_line;
  const [{ line }] = (await play(chunk.early_audio_chunk, chunk.late_line, ev.done_truncated)).seen.line;
  assert.deepEqual(line.audio.chunks.map(item => item.audio_url), [chunk.expected.attached_audio_url]);

  const early = order.line_audio_before_line;
  const audio = await play(early.early_line_audio, early.late_line, early.authoritative_done);
  assert.equal(audio.seen.line_audio.length, early.expected.total_line_audio_emissions);
  assert.equal(audio.reply.lines[0].audio.status, early.expected.final_persisted_status);

  const { duplicate_turn_started: start, duplicate_line_same_index: same } = edges.duplicate;
  const done = edges.duplicate.duplicate_line_audio_in_done;
  const twice = await play(start.first, start.second, same.first_line, same.updated_line,
    done.line_audio_event, done.done_event);
  assert.deepEqual([twice.reply.serverUserMessageId, Boolean(twice.reply.turnConflict)],
    [start.expected.server_user_message_id, start.expected.turn_conflict]);
  assert.deepEqual([twice.reply.lines.length, twice.reply.lines[0].zh, twice.seen.line_audio.length],
    [same.expected.persisted_line_count, same.expected.persisted_zh, done.expected.emitted_line_audio_count]);

  const later = await play(conflict.first_turn_started, conflict.conflicting_turn_started, unknown.unknown_sse_event,
    unknown.unknown_progress_stage, ev.line_0, ev.done_truncated);
  assert.deepEqual(later.seen[unknown.unknown_sse_event.event], [unknown.unknown_sse_event.data]);
  assert.equal(later.reply.turnConflict, conflict.expected.turn_conflict);
  assert.deepEqual(later.reply.lines.map(item => [item.index, item.audio.status]), [[0, 'ready'], [2, 'failed']]);
});
