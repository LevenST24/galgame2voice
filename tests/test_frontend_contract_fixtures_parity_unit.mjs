import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const CONTRACTS_DIR = fileURLToPath(new URL('./contracts/', import.meta.url));

function readContract(filename) {
  const fullPath = path.join(CONTRACTS_DIR, filename);
  assert.equal(fs.existsSync(fullPath), true, `Missing contract fixture: ${filename}`);
  return JSON.parse(fs.readFileSync(fullPath, 'utf8'));
}

test('provider_diagnostics_v1.json parses cleanly and matches diagnostics consumer expectations', () => {
  const doc = readContract('provider_diagnostics_v1.json');
  assert.equal(doc.schema_version, 'provider_diagnostics_v1');
  assert.equal(Array.isArray(doc.samples), true);
  assert.ok(doc.samples.length > 0, 'Expected non-empty diagnostics samples');

  for (const sample of doc.samples) {
    assert.equal(typeof sample.id, 'string');
    assert.equal(typeof sample.kind, 'string');
    if (sample.provider_id !== undefined) {
      assert.equal(typeof sample.provider_id, 'string');
    }
    assert.equal(typeof sample.expected, 'object');
    assert.notEqual(sample.expected, null);
    assert.equal(typeof sample.expected.diagnostic_code, 'string');
    assert.equal(typeof sample.expected.retryable, 'boolean');
    assert.equal(typeof sample.expected.summary_zh, 'string');
    assert.equal(typeof sample.expected.action_zh, 'string');
  }
});

test('provider_presets_v1.json parses cleanly and matches preset consumer expectations', () => {
  const doc = readContract('provider_presets_v1.json');
  assert.equal(doc.schema_version, 'provider_presets_v1');
  assert.equal(Array.isArray(doc.presets), true);
  assert.ok(doc.presets.length > 0, 'Expected non-empty provider presets');

  for (const preset of doc.presets) {
    assert.equal(typeof preset.id, 'string');
    assert.equal(typeof preset.name, 'string');
    assert.equal(typeof preset.default_base_url, 'string');
    assert.equal(typeof preset.default_chat_model, 'string');
    assert.equal(Array.isArray(preset.preset_models), true);
    if (preset.default_chat_model) {
      assert.equal(
        preset.preset_models.includes(preset.default_chat_model),
        true,
        `Preset ${preset.id} default_chat_model should be listed in preset_models`
      );
    }
    if (preset.default_reasoning_effort !== undefined) {
      assert.equal(typeof preset.default_reasoning_effort, 'string');
    }
  }
});

test('sse_turn_reply_v1.json parses cleanly and matches SSE turn-reply consumer expectations', () => {
  const doc = readContract('sse_turn_reply_v1.json');
  assert.equal(doc.schema_version, 'sse_turn_reply_v1');
  assert.equal(doc.stream_headers['X-G2V-Progress-Policy'], '1');
  assert.equal(typeof doc.stream_headers['X-G2V-Voice-Job-Timeout-Ms'], 'string');

  const events = doc.sse_events;
  assert.equal(events.turn_started.event, 'turn_started');
  assert.equal(typeof events.turn_started.data.session_id, 'string');
  assert.equal(typeof events.turn_started.data.user_message_id, 'number');

  for (const [key, stage] of [
    ['progress_queued', 'queued'],
    ['progress_thinking', 'thinking'],
    ['progress_voice', 'voice'],
  ]) {
    assert.equal(events[key].event, 'progress');
    assert.equal(events[key].data.stage, stage);
  }

  assert.equal(events.text_delta_0.event, 'text');
  assert.equal(typeof events.text_delta_0.data.delta_chinese, 'string');
  assert.equal(typeof events.text_delta_0.data.emotion, 'string');

  assert.equal(events.line_0.event, 'line');
  assert.equal(typeof events.line_0.data.index, 'number');
  assert.equal(typeof events.line_0.data.zh, 'string');
  assert.equal(typeof events.line_0.data.ja, 'string');
  assert.equal(typeof events.line_0.data.act, 'object');
});
