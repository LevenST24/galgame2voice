import assert from 'node:assert/strict';
import test from 'node:test';

import { createLineAudioRecovery } from '../frontend/src/controllers/line_audio_recovery.js';

function makeAudio(overrides = {}) {
  return {
    status: 'ready',
    voice_profile_id: 1,
    generated_at: 1700000000,
    chunks: [{ line: 0, sentence: 'こんにちは', audio_url: '/audio/repair_1.wav' }],
    ...overrides,
  };
}

function makeHarness({ session, profiles = [{ id: 1, name: 'P1' }], isSessionDeleting, request, resolveIdentity, fetchHistory } = {}) {
  let saveCalls = 0;
  const recover = createLineAudioRecovery({
    getSession: () => session,
    getVoiceProfiles: () => profiles,
    saveState: () => {
      saveCalls += 1;
      return true;
    },
    isSessionDeleting,
    request,
    resolveIdentity,
    fetchHistory,
  });
  return { recover, getSaveCalls: () => saveCalls };
}

test('createLineAudioRecovery validates message, line, profile, text length, turnConflict, and abort', async () => {
  const baseSession = {
    id: 's_1',
    settings: { voiceProfileId: 1 },
    messages: [
      { id: 'm_1', role: 'assistant', content: '你好', lines: [{ index: 0, ja: 'こんにちは', emotion: 'neutral', audio: null }] },
    ],
  };

  await assert.rejects(
    () => makeHarness({ session: baseSession }).recover({ messageId: 'missing' }),
    /这句缺少日文台词/,
  );
  await assert.rejects(
    () => makeHarness({ session: baseSession }).recover({ messageId: 'm_1', lineIndex: 2 }),
    /这句缺少日文台词/,
  );
  await assert.rejects(
    () => makeHarness({ session: baseSession, profiles: [] }).recover({ messageId: 'm_1' }),
    /请先在角色与会话中选择当前音色/,
  );

  const emptyJaSession = {
    ...baseSession,
    messages: [{ id: 'm_1', role: 'assistant', lines: [{ index: 0, ja: '   ', audio: null }] }],
  };
  await assert.rejects(() => makeHarness({ session: emptyJaSession }).recover({ messageId: 'm_1' }), /这句缺少日文台词/);

  const longJaSession = {
    ...baseSession,
    messages: [{ id: 'm_1', role: 'assistant', lines: [{ index: 0, ja: 'あ'.repeat(2001), audio: null }] }],
  };
  await assert.rejects(() => makeHarness({ session: longJaSession }).recover({ messageId: 'm_1' }), /过长/);

  const conflictSession = {
    ...baseSession,
    messages: [{ id: 'm_1', role: 'assistant', turnConflict: true, lines: [{ index: 0, ja: 'こんにちは', audio: null }] }],
  };
  await assert.rejects(() => makeHarness({ session: conflictSession }).recover({ messageId: 'm_1' }), /回复身份存在冲突/);

  const controller = new AbortController();
  controller.abort();
  await assert.rejects(
    () => makeHarness({ session: baseSession }).recover({ messageId: 'm_1', signal: controller.signal }),
    { name: 'AbortError' },
  );
  await assert.rejects(
    () => makeHarness({ session: baseSession, isSessionDeleting: () => true }).recover({ messageId: 'm_1' }),
    { name: 'AbortError' },
  );
});

test('createLineAudioRecovery resolves missing serverMessageId and updates legacy messages', async () => {
  const session = {
    id: 's_1',
    settings: { voiceProfileId: 1, aiAdaptiveVoice: false, ttsSpeed: 1.2 },
    messages: [
      { id: 'm_1', role: 'assistant', content: '你好', japanese: 'こんにちは', serverUserMessageId: 10 },
    ],
  };

  let capturedBody = null;
  const { recover, getSaveCalls } = makeHarness({
    session,
    resolveIdentity: async () => ({ status: 'found', messageId: 42 }),
    request: async (_url, init) => {
      capturedBody = JSON.parse(init.body);
      return {
        session_id: 's_1',
        message_id: 42,
        persisted: true,
        line_index: 0,
        voice_profile_id: 1,
        audio: makeAudio(),
      };
    },
  });

  const result = await recover({ messageId: 'm_1', lineIndex: 0 });
  assert.equal(capturedBody.message_id, 42);
  assert.equal(capturedBody.options.speed_factor, 1.2);
  assert.equal(result.persisted, true);
  assert.equal(result.saved, true);
  assert.equal(session.messages[0].serverMessageId, 42);
  assert.equal(session.messages[0].lines.length, 1);
  assert.deepEqual(session.messages[0].audioUrls, ['/audio/repair_1.wav']);
  assert.equal(getSaveCalls(), 2);
});

test('createLineAudioRecovery handles unanswered identity and rejects invalid resolved messageId', async () => {
  const session = {
    id: 's_1',
    settings: { voiceProfileId: 1 },
    messages: [
      { id: 'm_1', role: 'assistant', content: '你好', japanese: 'こんにちは', serverUserMessageId: 10 },
    ],
  };

  const badIdentity = makeHarness({
    session,
    resolveIdentity: async () => ({ status: 'found', messageId: 0 }),
  });
  await assert.rejects(() => badIdentity.recover({ messageId: 'm_1' }), /未获取到有效的回复编号/);

  const unanswered = makeHarness({
    session,
    resolveIdentity: async () => ({ status: 'unanswered' }),
    request: async () => ({
      session_id: 's_1',
      message_id: null,
      persisted: false,
      line_index: 0,
      voice_profile_id: 1,
      audio: makeAudio(),
    }),
  });
  const res = await unanswered.recover({ messageId: 'm_1' });
  assert.equal(res.persisted, false);
});

test('createLineAudioRecovery rejects incomplete response and handles timeout and 409 history recovery', async () => {
  const session = {
    id: 's_1',
    settings: { voiceProfileId: 1 },
    messages: [
      {
        id: 'm_1',
        role: 'assistant',
        serverMessageId: 99,
        lines: [{ index: 0, zh: '你好', ja: 'こんにちは', emotion: 'neutral', audio: null }],
      },
    ],
  };

  const incomplete = makeHarness({
    session,
    request: async () => ({
      session_id: 's_1',
      message_id: 99,
      persisted: true,
      line_index: 0,
      voice_profile_id: 1,
      audio: makeAudio({ chunks: [{ line: 0, sentence: 'こんにちは', audio_url: '/audio/not_repair.wav' }] }),
    }),
  });
  await assert.rejects(() => incomplete.recover({ messageId: 'm_1' }), /这句语音生成不完整/);

  const timeout = makeHarness({
    session,
    request: async () => {
      throw Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' });
    },
  });
  await assert.rejects(() => timeout.recover({ messageId: 'm_1' }), /语音生成结果尚未确认/);

  const conflictRecovered = makeHarness({
    session,
    request: async () => {
      throw Object.assign(new Error('conflict'), { status: 409 });
    },
    fetchHistory: async () => ({
      session_id: 's_1',
      messages: [
        { id: 99, role: 'assistant', lines: [{ index: 0, ja: 'こんにちは', audio: makeAudio() }] },
      ],
    }),
  });
  const recovered = await conflictRecovered.recover({ messageId: 'm_1' });
  assert.equal(recovered.remoteUpdated, true);
  assert.equal(recovered.persisted, true);
});
