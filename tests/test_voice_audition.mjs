import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import {
  DEFAULT_AUDITION_SAMPLES,
  createVoiceAudition,
} from '../frontend/src/controllers/voice_audition.js';

function createFakeAudioFactory() {
  const created = [];
  return {
    created,
    create() {
      const listeners = new Map();
      const audio = {
        src: '',
        currentTime: 0,
        paused: true,
        playCalls: 0,
        pauseCalls: 0,
        addEventListener(type, fn) {
          if (!listeners.has(type)) listeners.set(type, new Set());
          listeners.get(type).add(fn);
        },
        removeEventListener(type, fn) {
          listeners.get(type)?.delete(fn);
        },
        dispatch(type) {
          for (const fn of [...(listeners.get(type) || [])]) fn({ type, target: audio });
        },
        async play() {
          this.paused = false;
          this.playCalls += 1;
        },
        pause() {
          this.paused = true;
          this.pauseCalls += 1;
        },
        removeAttribute(name) {
          if (name === 'src') this.src = '';
        },
      };
      created.push(audio);
      return audio;
    },
  };
}

function collectText(el) {
  let out = el.textContent || '';
  for (const child of el.children || []) out += ' ' + collectText(child);
  return out;
}

function setupBench(t, { requestJson, loadAudioSrc } = {}) {
  const savedDoc = globalThis.document;
  const doc = fakeDocument();
  globalThis.document = doc;
  const toggleBtn = doc.createElement('button');
  const panel = doc.createElement('div');
  panel.classList.add('hidden');
  doc.body.append(toggleBtn, panel);

  const audioFactory = createFakeAudioFactory();
  const toasts = [];
  let selectedCharacterId = 1;
  const bench = createVoiceAudition({
    toggleBtn,
    panel,
    getCharacterId: () => selectedCharacterId,
    requestJson,
    loadAudioSrc: loadAudioSrc || (async (url) => ({ src: url, revoke() {} })),
    createAudioElement: () => audioFactory.create(),
    showToast: (msg, type) => toasts.push({ msg, type }),
  });
  t.after(() => {
    bench.dispose();
    globalThis.document = savedDoc;
  });
  return {
    doc,
    toggleBtn,
    panel,
    bench,
    audioFactory,
    toasts,
    setCharacterId: (id) => { selectedCharacterId = id; },
  };
}

test('voice audition renders all status badges, durations, default language sample, and builtin notice', async (t) => {
  const responses = {
    '/api/characters/1/voice-audition': {
      character_id: 1,
      character_name: '测试角色',
      kind: 'package',
      text_only: false,
      default_lang: 'zh',
      emotions: [
        { emotion: 'gentle', description: '温柔', audio: 'refs/gentle.wav', lang: 'zh', text: '你好呀，今天过得怎么样？', duration_s: 4.2, playable: true, issues: [] },
        { emotion: 'miss', description: '缺失', audio: 'refs/miss.wav', lang: 'zh', text: '测试', duration_s: null, playable: false, issues: [{ code: 'missing', severity: 'error', label: '缺失', message: '参考音频文件不存在' }] },
        { emotion: 'short', description: '太短', audio: 'refs/short.wav', lang: 'zh', text: '嗯', duration_s: 1.5, playable: false, issues: [{ code: 'too_short', severity: 'error', label: '太短', message: '短于 3 秒，引擎会拒绝' }] },
        { emotion: 'long', description: '太长', audio: 'refs/long.wav', lang: 'zh', text: '很长', duration_s: 11.8, playable: false, issues: [{ code: 'too_long', severity: 'error', label: '太长', message: '长于 10 秒，引擎会拒绝' }] },
        { emotion: 'empty', description: '空文本', audio: 'refs/empty.wav', lang: 'zh', text: '', duration_s: 4.0, playable: false, issues: [{ code: 'text_empty', severity: 'error', label: '文本为空', message: '参考文本为空' }] },
        { emotion: 'suspect', description: '疑似不符', audio: 'refs/suspect.wav', lang: 'zh', text: '嗯', duration_s: 6.5, playable: true, issues: [{ code: 'text_mismatch_suspect', severity: 'warning', label: '可能不符', message: '文本与音频时长可能不符' }] },
      ],
    },
    '/api/characters/2/voice-audition': {
      character_id: 2,
      character_name: '澄川 栞',
      kind: 'builtin',
      text_only: true,
      default_lang: 'ja',
      message: '「澄川 栞」是内置文字角色，不包含语音，无法试听。',
      emotions: [],
    },
    '/api/system/engine-status': { state: 'ready' },
  };

  const { toggleBtn, panel, bench, setCharacterId } = setupBench(t, {
    requestJson: async (url) => responses[url],
  });

  toggleBtn.click();
  await microtasks();

  assert.equal(panel.classList.contains('hidden'), false);
  const fullText = collectText(panel);
  for (const label of ['正常', '缺失', '太短', '太长', '文本为空', '可能不符', '4.2s', '1.5s']) {
    assert.ok(fullText.includes(label), `expected badge/text "${label}" in audition panel`);
  }

  const sampleInput = panel.querySelector('.audition-sample-input');
  assert.equal(sampleInput.value, DEFAULT_AUDITION_SAMPLES.zh);

  const playButtons = panel.querySelectorAll('.audition-play-btn');
  assert.equal(playButtons.length, 6);
  assert.equal(playButtons[0].disabled, false, 'normal emotion is playable');
  assert.equal(playButtons[1].disabled, true, 'missing emotion is disabled');
  assert.equal(playButtons[2].disabled, true, 'too_short emotion is disabled');
  assert.equal(playButtons[3].disabled, true, 'too_long emotion is disabled');
  assert.equal(playButtons[4].disabled, true, 'text_empty emotion is disabled');
  assert.equal(playButtons[5].disabled, false, 'text_mismatch_suspect is warning-only and playable');

  // Switch to builtin text-only character
  setCharacterId(2);
  await bench.onCharacterChange(2);
  await microtasks();
  assert.ok(collectText(panel).includes('内置文字角色'));
});

test('single audition reuses one audio element, stops previous, and audition-all runs sequentially with skip & stop', async (t) => {
  const synthRequests = [];
  const pendingResolvers = [];
  const { toggleBtn, panel, audioFactory } = setupBench(t, {
    requestJson: async (url, init = {}) => {
      if (url === '/api/system/engine-status') return { state: 'ready' };
      if (url === '/api/characters/1/voice-audition' && (!init.method || init.method === 'GET')) {
        return {
          character_id: 1,
          character_name: '测试角色',
          kind: 'package',
          text_only: false,
          default_lang: 'ja',
          emotions: [
            { emotion: 'gentle', description: '温柔', audio: 'refs/gentle.wav', lang: 'ja', text: 'こんにちは', duration_s: 4.5, playable: true, issues: [] },
            { emotion: 'broken', description: '损坏', audio: 'refs/broken.wav', lang: 'ja', text: '壊れた', duration_s: 1.2, playable: false, issues: [{ code: 'too_short', severity: 'error', label: '太短', message: '太短' }] },
            { emotion: 'happy', description: '开心', audio: 'refs/happy.wav', lang: 'ja', text: 'やったね！', duration_s: 4.8, playable: true, issues: [] },
          ],
        };
      }
      if (url === '/api/characters/1/voice-audition' && init.method === 'POST') {
        const body = JSON.parse(init.body);
        synthRequests.push({ emotion: body.emotion, signal: init.signal });
        return new Promise((resolve, reject) => {
          init.signal?.addEventListener?.('abort', () => {
            const err = new Error('Aborted');
            err.name = 'AbortError';
            reject(err);
          });
          pendingResolvers.push(() => resolve({ audio_url: `/audio/voice_${body.emotion}.wav` }));
        });
      }
      throw new Error(`unexpected ${url}`);
    },
  });

  toggleBtn.click();
  await microtasks();

  // Single play: click gentle, then click happy before gentle finishes -> aborts gentle and reuses single audio element
  const rowButtons = panel.querySelectorAll('.audition-play-btn');
  rowButtons[0].click();
  await microtasks();
  assert.equal(synthRequests.length, 1);
  assert.equal(synthRequests[0].emotion, 'gentle');

  rowButtons[2].click();
  await microtasks();
  assert.equal(synthRequests[0].signal.aborted, true, 'switching row aborts previous in-flight synthesis');
  assert.equal(synthRequests.length, 2);
  assert.equal(synthRequests[1].emotion, 'happy');
  pendingResolvers.pop()();
  await microtasks();
  assert.equal(audioFactory.created.length, 1, 'must reuse a single <audio> element');
  assert.equal(audioFactory.created[0].src, '/audio/voice_happy.wav');
  audioFactory.created[0].dispatch('ended');
  await microtasks();

  // Audition all: gentle -> skip broken -> happy, strictly one at a time
  synthRequests.length = 0;
  pendingResolvers.length = 0;
  const playAllBtn = panel.querySelector('.audition-play-all-btn');
  playAllBtn.click();
  await microtasks();

  assert.equal(synthRequests.length, 1);
  assert.equal(synthRequests[0].emotion, 'gentle');
  assert.ok(collectText(panel).includes('1/3'), 'progress shows 1/3');

  pendingResolvers.shift()();
  await microtasks();
  assert.equal(audioFactory.created[0].src, '/audio/voice_gentle.wav');
  // Next emotion must NOT start until audio finishes playing
  assert.equal(synthRequests.length, 1);

  audioFactory.created[0].dispatch('ended');
  await microtasks();

  // Broken row should be marked skipped and never requested; happy should now be requested
  assert.ok(collectText(panel).includes('已跳过'), 'problematic emotion is marked skipped');
  assert.equal(synthRequests.length, 2);
  assert.equal(synthRequests[1].emotion, 'happy');
  assert.ok(collectText(panel).includes('3/3'), 'progress shows 3/3');

  // Click Stop while happy is synthesizing -> aborts request and stops
  playAllBtn.click();
  await microtasks();
  assert.equal(synthRequests[1].signal.aborted, true);
  assert.equal(audioFactory.created.length, 1);
});

test('engine offline keeps static checks visible, shows inline Chinese hint, and avoids toast storm', async (t) => {
  let postCount = 0;
  const { toggleBtn, panel, toasts } = setupBench(t, {
    requestJson: async (url, init = {}) => {
      if (url === '/api/system/engine-status') return { state: 'stopped' };
      if (url === '/api/characters/1/voice-audition' && (!init.method || init.method === 'GET')) {
        return {
          character_id: 1,
          character_name: '测试角色',
          kind: 'package',
          text_only: false,
          default_lang: 'ja',
          emotions: [
            { emotion: 'gentle', description: '温柔', audio: 'refs/gentle.wav', lang: 'ja', text: 'こんにちは', duration_s: 4.5, playable: true, issues: [] },
            { emotion: 'happy', description: '开心', audio: 'refs/happy.wav', lang: 'ja', text: 'やった！', duration_s: 4.2, playable: true, issues: [] },
          ],
        };
      }
      if (url === '/api/characters/1/voice-audition' && init.method === 'POST') {
        postCount += 1;
        const err = new Error('语音引擎没有连接，请先在「设置中心 → 语音服务」里启动或连接引擎。');
        err.status = 503;
        throw err;
      }
      throw new Error(`unexpected ${url}`);
    },
  });

  toggleBtn.click();
  await microtasks();

  const textBefore = collectText(panel);
  assert.ok(textBefore.includes('正常'), 'static list still shown when engine is offline');
  assert.ok(textBefore.includes('语音引擎'), 'inline Chinese offline hint is shown beside controls');

  // Running audition-all hits 503 on first item and stops immediately without spamming toasts
  panel.querySelector('.audition-play-all-btn').click();
  await microtasks();

  assert.equal(postCount, 1, 'stops batch immediately on 503 instead of failing every row');
  assert.equal(toasts.length, 0, 'must not spam error toasts when engine is offline');
  assert.ok(collectText(panel).includes('语音引擎没有连接'));
});

test('closing modal stops playback and aborts in-flight synthesis', async (t) => {
  let capturedSignal = null;
  let resolveSynth = null;
  const { toggleBtn, panel, bench, audioFactory } = setupBench(t, {
    requestJson: async (url, init = {}) => {
      if (url === '/api/system/engine-status') return { state: 'ready' };
      if (url === '/api/characters/1/voice-audition' && (!init.method || init.method === 'GET')) {
        return {
          character_id: 1,
          character_name: '测试角色',
          kind: 'package',
          text_only: false,
          default_lang: 'ja',
          emotions: [
            { emotion: 'gentle', description: '温柔', audio: 'refs/gentle.wav', lang: 'ja', text: 'こんにちは', duration_s: 4.5, playable: true, issues: [] },
          ],
        };
      }
      if (url === '/api/characters/1/voice-audition' && init.method === 'POST') {
        capturedSignal = init.signal;
        return new Promise((resolve, reject) => {
          init.signal?.addEventListener?.('abort', () => {
            const err = new Error('Aborted');
            err.name = 'AbortError';
            reject(err);
          });
          resolveSynth = () => resolve({ audio_url: '/audio/voice_gentle.wav' });
        });
      }
      throw new Error(`unexpected ${url}`);
    },
  });

  toggleBtn.click();
  await microtasks();

  // Case 1: modal closes during in-flight synthesis
  panel.querySelector('.audition-play-btn').click();
  await microtasks();
  assert.equal(capturedSignal.aborted, false);
  bench.stop();
  assert.equal(capturedSignal.aborted, true, 'closing modal aborts in-flight synthesis');

  // Case 2: modal closes while audio is playing
  panel.querySelector('.audition-play-btn').click();
  await microtasks();
  resolveSynth();
  await microtasks();
  assert.equal(audioFactory.created[0].paused, false);
  bench.stop();
  assert.equal(audioFactory.created[0].paused, true, 'closing modal pauses active audio');
});

test('unweighted package shows package text-only notice, fallback copy by is_builtin, static emotion rows, and disables audition', async (t) => {
  const postCalls = [];
  const responses = {
    '/api/system/engine-status': { state: 'ready' },
    '/api/characters/1/voice-audition': {
      character_id: 1,
      character_name: '轻量角色',
      kind: 'package',
      is_builtin: false,
      text_only: true,
      default_lang: 'ja',
      message: '这个角色包没有配置 GPT/SoVITS 语音权重，目前作为文字角色使用，无法试听。',
      emotions: [
        { emotion: 'gentle', description: '温柔', audio: 'refs/gentle.wav', lang: 'ja', text: 'こんにちは', duration_s: 4.5, playable: false, issues: [] },
        { emotion: 'short', description: '太短', audio: 'refs/short.wav', lang: 'ja', text: 'うん', duration_s: 1.5, playable: false, issues: [{ code: 'too_short', severity: 'error', label: '太短', message: '短于 3 秒，引擎会拒绝' }] },
        { emotion: 'suspect', description: '疑似不符', audio: 'refs/suspect.wav', lang: 'ja', text: 'うん', duration_s: 6.0, playable: false, issues: [{ code: 'text_mismatch_suspect', severity: 'warning', label: '可能不符', message: '文本与音频时长可能不符' }] },
      ],
    },
    '/api/characters/2/voice-audition': {
      character_id: 2,
      character_name: '无消息轻量角色',
      kind: 'package',
      is_builtin: false,
      text_only: true,
      default_lang: 'ja',
      message: '',
      emotions: [],
    },
    '/api/characters/3/voice-audition': {
      character_id: 3,
      character_name: '澄川 栞',
      kind: 'builtin',
      is_builtin: true,
      text_only: true,
      default_lang: 'ja',
      message: '',
      emotions: [],
    },
  };

  const { toggleBtn, panel, bench, setCharacterId } = setupBench(t, {
    requestJson: async (url, init = {}) => {
      if (init.method === 'POST') postCalls.push({ url, init });
      return responses[url];
    },
  });

  // Case 1: unweighted package with static emotion rows
  toggleBtn.click();
  await microtasks();

  const text = collectText(panel);
  assert.ok(text.includes('这个角色包没有配置 GPT/SoVITS 语音权重，目前作为文字角色使用，无法试听'));
  assert.equal(text.includes('内置文字角色'), false);
  assert.equal(panel.querySelector('.audition-controls').classList.contains('hidden'), true);

  const rows = panel.querySelectorAll('.audition-row');
  assert.equal(rows.length, 3);
  for (const token of ['正常', '太短', '可能不符', '4.5s', '1.5s', '6.0s']) {
    assert.ok(text.includes(token), `expected "${token}" in panel`);
  }

  const playButtons = panel.querySelectorAll('.audition-play-btn');
  assert.equal(playButtons.length, 3);
  for (const btn of playButtons) {
    assert.equal(btn.disabled, true);
    btn.click();
  }
  await microtasks();
  assert.equal(postCalls.length, 0);

  assert.equal(rows[0].style.borderColor || '', '');
  assert.ok(rows[1].style.borderColor && rows[1].style.borderColor.includes('255, 107, 107'));
  const suspectDetail = rows[2].querySelector('.audition-issue-detail');
  assert.ok(suspectDetail);
  assert.equal(suspectDetail.style.color, 'var(--warn)');

  // Case 2: empty message fallback copy distinguished by is_builtin
  setCharacterId(2);
  await bench.onCharacterChange(2);
  await microtasks();
  const packFallback = collectText(panel);
  assert.ok(packFallback.includes('没有配置 GPT/SoVITS 语音权重'));
  assert.equal(packFallback.includes('内置文字角色'), false);

  setCharacterId(3);
  await bench.onCharacterChange(3);
  await microtasks();
  assert.ok(collectText(panel).includes('内置文字角色'));
});

test('voice audition displays Chinese+code labels for chat emotions, keeps custom names verbatim, and posts raw names', async (t) => {
  const postedEmotions = [];
  const { toggleBtn, panel } = setupBench(t, {
    requestJson: async (url, init = {}) => {
      if (url === '/api/system/engine-status') return { state: 'ready' };
      if (url === '/api/characters/1/voice-audition' && (!init.method || init.method === 'GET')) {
        return {
          character_id: 1,
          character_name: '测试角色',
          kind: 'package',
          text_only: false,
          default_lang: 'ja',
          emotions: [
            { emotion: 'gentle', description: '', audio: 'refs/gentle.wav', lang: 'ja', text: 'こんにちは', duration_s: 4.2, playable: true, issues: [] },
            { emotion: 'surprised', description: '', audio: 'refs/surprised.wav', lang: 'ja', text: 'えっ！', duration_s: 4.0, playable: true, issues: [] },
            { emotion: 'my_custom', description: '', audio: 'refs/custom.wav', lang: 'ja', text: 'ふふ', duration_s: 4.1, playable: true, issues: [] },
          ],
        };
      }
      if (url === '/api/characters/1/voice-audition' && init.method === 'POST') {
        postedEmotions.push(JSON.parse(init.body).emotion);
        return { audio_url: '/audio/test.wav' };
      }
      throw new Error(`unexpected ${url}`);
    },
  });

  toggleBtn.click();
  await microtasks();

  const titles = panel.querySelectorAll('.audition-emo-title').map((el) => el.querySelector('strong')?.textContent);
  assert.deepEqual(titles, ['温柔 (gentle)', 'surprised', 'my_custom']);

  const playButtons = panel.querySelectorAll('.audition-play-btn');
  playButtons[0].click();
  await microtasks();
  assert.deepEqual(postedEmotions, ['gentle']);

  playButtons[1].click();
  await microtasks();
  assert.deepEqual(postedEmotions, ['gentle', 'surprised']);
});
