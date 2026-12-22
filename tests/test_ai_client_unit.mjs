import test from 'node:test';
import assert from 'node:assert/strict';

import { streamChat } from '../frontend/src/ai.js';

function makeSseStream(chunks) {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
}

function runStreamChat(options) {
  return new Promise((resolve) => {
    const chunks = [];
    const audios = [];
    const events = [];
    const cancel = streamChat({
      prompt: '你好',
      sessionId: 's-1',
      ...options,
      onChunk: (acc, delta) => {
        chunks.push({ acc, delta });
        options.onChunk?.(acc, delta);
      },
      onAudio: (url, index, sentence, meta) => {
        audios.push({ url, index, sentence, meta });
        options.onAudio?.(url, index, sentence, meta);
      },
      onEvent: (event, data) => {
        events.push({ event, data });
        options.onEvent?.(event, data);
      },
      onEnd: (finalText, meta) => {
        resolve({ finalText, meta, chunks, audios, events, cancel });
      },
    });
  });
}

test('streamChat builds request payload with settings, tts_options, and flags', async () => {
  let capturedUrl = null;
  let capturedInit = null;

  const { finalText, meta } = await runStreamChat({
    prompt: 'hello',
    sessionId: 'sess-42',
    retryOfMessageId: 7,
    preset: 'warm',
    resend: true,
    interruptVoiceTail: true,
    settings: {
      voiceProfileId: 'vp-1',
      temperature: 0.7,
      maxContext: 12.6,
      topP: 0.9,
      maxTokens: 256.4,
      freqPenalty: 0.1,
      presPenalty: 0.2,
      advOutfit: 'maid',
      aiAdaptiveVoice: false,
      ttsSpeed: 1.1,
      ttsTopK: 15.2,
      ttsTopP: 0.85,
      ttsTemperature: 0.6,
    },
    fetch: async (url, init) => {
      capturedUrl = url;
      capturedInit = init;
      return {
        ok: true,
        headers: new Headers(),
        body: makeSseStream(['event: done\ndata: {"chinese":"完成"}\n\n']),
      };
    },
  });

  assert.equal(capturedUrl, '/api/chat/stream');
  assert.equal(capturedInit.method, 'POST');
  const body = JSON.parse(capturedInit.body);
  assert.deepEqual(body, {
    prompt: 'hello',
    session_id: 'sess-42',
    stream: true, utc_offset_minutes: 0 - new Date().getTimezoneOffset(),
    retry_of_message_id: 7,
    voice_profile_id: 'vp-1',
    temperature: 0.7,
    max_context: 13,
    top_p: 0.9,
    max_tokens: 256,
    frequency_penalty: 0.1,
    presence_penalty: 0.2,
    reply_format: 'lines',
    outfit: 'maid',
    ai_adaptive_voice: false,
    tts_options: {
      speed: 1.1,
      top_k: 15,
      top_p: 0.85,
      temperature: 0.6,
      ai_adaptive_voice: false,
    },
    preset: 'warm',
    resend: true,
    interrupt_voice_tail: true,
  });
  assert.equal(finalText, '完成');
  assert.equal(meta.error, null);
  assert.equal(meta.cancelled, false);
});

test('streamChat omits invalid retryOfMessageId and adaptive-off tts_options when aiAdaptiveVoice is true', async () => {
  let body;
  await runStreamChat({
    retryOfMessageId: -3,
    settings: {
      aiAdaptiveVoice: true,
      ttsSpeed: 1.2,
    },
    fetch: async (_url, init) => {
      body = JSON.parse(init.body);
      return {
        ok: true,
        headers: new Headers(),
        body: makeSseStream(['event: done\ndata: {}\n\n']),
      };
    },
  });

  assert.equal('retry_of_message_id' in body, false);
  assert.equal(body.ai_adaptive_voice, true);
  assert.deepEqual(body.tts_options, { ai_adaptive_voice: true });
});

test('streamChat handles non-OK HTTP responses (turn_unavailable, structured error, and non-JSON fallback)', async () => {
  const turnUnavailable = await runStreamChat({
    fetch: async () => ({
      ok: false,
      status: 409,
      json: async () => ({ error_code: 'turn_unavailable' }),
    }),
  });
  assert.equal(turnUnavailable.meta.errorCode, 'turn_unavailable');
  assert.equal(turnUnavailable.meta.error, '对话已被删除或清空，本次回复未保存。');

  const structured = await runStreamChat({
    fetch: async () => ({
      ok: false,
      status: 400,
      json: async () => ({
        diagnostic_code: 'BAD_KEY',
        summary_zh: '密钥无效。',
        action_zh: '请在设置中心更新密钥。',
      }),
    }),
  });
  assert.equal(structured.meta.errorCode, 'bad_key');
  assert.equal(structured.meta.error, '密钥无效：请在设置中心更新密钥。');

  const nonJson = await runStreamChat({
    fetch: async () => ({
      ok: false,
      status: 502,
      json: async () => { throw new SyntaxError('Unexpected token'); },
    }),
  });
  assert.equal(nonJson.meta.error, '此次操作未完成，请稍后重试；若仍失败，请打开「运行状态」检查服务。');
});

test('streamChat reports missing response body and premature stream close', async () => {
  const noBody = await runStreamChat({
    fetch: async () => ({ ok: true, headers: new Headers(), body: null }),
  });
  assert.equal(noBody.meta.error, '当前环境不支持流式响应');

  const closedEmpty = await runStreamChat({
    fetch: async () => ({
      ok: true,
      headers: new Headers(),
      body: makeSseStream(['event: ping\ndata: {}\n\n']),
    }),
  });
  assert.match(closedEmpty.meta.error, /回复连接提前结束，没有收到回复/);

  const closedAfterText = await runStreamChat({
    fetch: async () => ({
      ok: true,
      headers: new Headers(),
      body: makeSseStream(['event: text\ndata: {"delta_chinese":"你好"}\n\n']),
    }),
  });
  assert.equal(closedAfterText.finalText, '你好');
  assert.match(closedAfterText.meta.error, /回复连接提前结束，已收到的台词保留在「对话记录」里/);
});

test('streamChat handles idle timeout and manual cancellation', async () => {
  const timedOut = await runStreamChat({
    idleTimeoutMs: 15,
    fetch: (_url, init) => new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => {
        reject(new DOMException('aborted', 'AbortError'));
      });
    }),
  });
  assert.equal(timedOut.meta.errorCode, 'stream_idle_timeout');
  assert.equal(timedOut.meta.cancelled, false);
  assert.match(timedOut.meta.error, /回复等待超时/);

  const cancelled = await new Promise((resolve) => {
    const cancel = streamChat({
      prompt: 'hi',
      sessionId: 's-cancel',
      fetch: () => new Promise(() => {}),
      onEnd: (finalText, meta) => resolve({ finalText, meta }),
    });
    cancel();
  });
  assert.equal(cancelled.meta.cancelled, true);
  assert.equal(cancelled.meta.error, null);
});

test('streamChat parses SSE events, reconciles done.chunks, handles repeated line 0, and rewrites error action after reply', async () => {
  const { finalText, meta, audios } = await runStreamChat({
    fetch: async () => ({
      ok: true,
      headers: new Headers(),
      body: makeSseStream([
        'data: {bad json\n\n',
        'event: line\ndata: {"index":0,"zh":"旧台词"}\n\n',
        'event: audio_chunk\ndata: {"audio_url":"/a/old.wav","sentence":"古い","emotion":"happy","line":0,"index":0}\n\n',
        'event: audio_chunk_error\ndata: {"error":"tts_busy","sentence":"x"}\n\n',
        'event: line\ndata: {"index":0,"zh":"新台词"}\n\n',
        'event: audio_chunk\ndata: {"audio_url":"/a/new1.wav","sentence":"新しい","emotion":"calm","line":0,"index":0}\n\n',
        'event: done\ndata: {"chinese":"最终台词","japanese":"新しい日本語","message_id":99,"latency_ms":123,"truncated":true,"chunks":[{"audio_url":"/a/new1.wav","sentence":"新しい","emotion":"calm","line":0,"index":0},{"audio_url":"/a/new2.wav","sentence":"二番目","emotion":"sad","line":1,"index":1}]}\n\n',
      ]),
    }),
  });

  assert.equal(audios.length, 2);
  assert.equal(finalText, '最终台词');
  assert.equal(meta.japanese, '新しい日本語');
  assert.equal(meta.messageId, 99);
  assert.equal(meta.latencyMs, 123);
  assert.equal(meta.truncated, true);
  assert.equal(meta.audioError, null);
  assert.deepEqual(meta.audioUrls, ['/a/new1.wav', '/a/new2.wav']);
  assert.equal(meta.chunks.length, 2);

  const errAfterReply = await runStreamChat({
    fetch: async () => ({
      ok: true,
      headers: new Headers(),
      body: makeSseStream([
        'event: text\ndata: {"delta_chinese":"半句"}\n\n',
        'event: error\ndata: {"summary_zh":"额度不足","action_zh":"请充值后重新发送"}\n\n',
      ]),
    }),
  });
  assert.equal(errAfterReply.meta.error, '额度不足。已收到的台词保留在「对话记录」里。直接输入下一句即可继续对话。');
});
