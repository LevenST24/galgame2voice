"""Headless browser E2E tests for built-in Shiori chat from demo end bar and home showcase."""

import json
import threading

import pytest

from galgame2voice.services.builtin_characters import BUILTIN_SHIORI_ID, get_builtin_portrait
from test_engine_status_browser import render_engine_case


BASE_SCRIPT = """
const HAS_MODEL = __HAS_MODEL__;
const SCENARIO = __SCENARIO__;
const nativeFetch = globalThis.fetch.bind(globalThis);
const SHIORI = {
  id: 1,
  name: '澄川 栞',
  description: '内置 · 文字角色（无语音），Galgame2Voice 看板娘',
  work: 'builtin_shiori',
  package_id: 'builtin_shiori',
  is_builtin: true,
  text_only: true,
  is_default: false,
  system_prompt: '你是澄川 栞。',
};
const SHIORI_PORTRAIT = __SHIORI_PORTRAIT__;
const SOVITS_URL = 'http://127.0.0.1:19872';
let voiceSwitchCalls = 0;
let chatStreamBodies = [];
const sessions = [];
globalThis.fetch = async (url, options = {}) => {
  const path = new URL(typeof url === 'string' ? url : url.url, location.href).pathname;
  if (path.startsWith('/static/demo/')) return nativeFetch(url, options);
  if (path === '/api/auth/status') return Response.json({ auth_required: false });
  if (path === '/api/config') {
    return Response.json({ status: 'ok', settings: { gpt_sovits_url: SOVITS_URL, inference_precision: 'cpu' } });
  }
  if (path === '/api/system/engine-status') {
    return Response.json({ state: 'unavailable', ready: false, message: '语音引擎未连接，可以先用文字聊天',
      base_url: SOVITS_URL });
  }
  if (path === '/api/system/sovits-directory') return Response.json({ valid: false });
  if (path === '/api/system/status') {
    return Response.json({ gpt_sovits: { status: 'unreachable', base_url: SOVITS_URL } });
  }
  if (path === '/api/backgrounds') return Response.json({ works: [], backgrounds: [] });
  if (path === '/api/voice/profiles') return Response.json({ profiles: [SHIORI], active_profile_id: null });
  if (path === '/api/characters') return Response.json({ characters: [SHIORI], active_character_id: null, total: 1 });
  if (path === '/api/characters/1/portrait') return Response.json(SHIORI_PORTRAIT);
  if (path === '/api/voice/switch') {
    voiceSwitchCalls++;
    return Response.json({ status: 'switched', profile_id: 1 });
  }
  if (path === '/api/providers') {
    return Response.json(HAS_MODEL
      ? { providers: [{ id: 'custom', name: '替身模型', provider_type: 'custom', chat_model: 'standin',
        base_url: 'http://127.0.0.1:1', api_key: 'k', is_active: true }], presets: [] }
      : { providers: [], presets: [] });
  }
  if (path === '/api/chat/sessions' && options.method === 'POST') {
    const body = JSON.parse(options.body);
    const idx = sessions.findIndex((s) => s.id === body.id);
    if (idx >= 0) sessions[idx] = { ...sessions[idx], ...body };
    else sessions.push({ ...body, message_count: 0, updated_at: new Date().toISOString() });
    return Response.json({ session: body });
  }
  if (path === '/api/chat/sessions') {
    return Response.json({ sessions, count: sessions.length, has_more: false, deleted_session_ids: [] });
  }
  if (path.startsWith('/api/chat/history')) return Response.json({ messages: [], has_more: false });
  if (path === '/api/chat/stream' && options.method === 'POST') {
    const body = JSON.parse(options.body);
    chatStreamBodies.push(body);
    const reply = { zh: '你好呀！今天也一起轻松聊天吧。', ja: 'こんにちは！今日も楽しくお話ししようね。' };
    const line = { index: 0, ...reply, emotion: 'happy', act: { face: 'happy' } };
    const audio = { status: 'skipped', chunks: [] };
    const events = [
      ['line', line],
      ['line_audio', { line: 0, ...audio }],
      ['done', { chinese: reply.zh, japanese: reply.ja, emotion: 'happy', message_id: 101,
        lines: [{ ...line, audio }] }],
    ];
    return new Response(events.map(([ev, data]) => `event: ${ev}\\ndata: ${JSON.stringify(data)}\\n\\n`).join(''), {
      headers: { 'Content-Type': 'text/event-stream' },
    });
  }
  return Response.json({ status: 'ok' });
};
const noTransitions = Object.assign(document.createElement('style'), { textContent: '*{transition:none!important}' });
document.head.appendChild(noTransitions);
await import('/frontend/src/main.js');
const wait = (ms = 120) => new Promise((resolve) => setTimeout(resolve, ms));
const visible = (el) => Boolean(
  el && !el.hidden && !el.classList.contains('hidden') && !el.classList.contains('is-hidden'));
const clickEl = (el, label) => {
  if (!el) throw new Error('Missing element: ' + label);
  el.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
  const r = el.getBoundingClientRect();
  const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  if (el.disabled || el.closest('[inert]') || r.width <= 0 || r.height <= 0 || !el.contains(hit)) {
    throw new Error(`Not clickable (${label}): rect=${JSON.stringify(r)} hit=${hit?.className}`);
  }
  el.click();
};
const state = { viewport: innerWidth, overflow: 0, left: 0, right: innerWidth };
try {
  for (let i = 0; i < 30 && !document.querySelector('.home-demo-start'); i++) await wait(100);
  const showcaseName = document.querySelector('.home-demo-name')?.textContent || '';
  const homeChatBtn = document.querySelector('.home-demo-chat');
  state.showcaseName = showcaseName;
  state.hasHomeChatBtn = Boolean(homeChatBtn && visible(homeChatBtn));

  // Open offline demo from home showcase card
  clickEl(document.querySelector('.home-demo-start'), '.home-demo-start');
  for (let i = 0; i < 30 && !document.querySelector('#demoRoot .adv-quick-menu'); i++) await wait(100);
  const demoRoot = document.getElementById('demoRoot');
  const skipBtn = [...demoRoot.querySelectorAll('.adv-quick-menu button')].find((b) => b.dataset.action === 'skip');
  clickEl(skipBtn, 'demo skip');
  for (let i = 0; i < 40 && !visible(demoRoot.querySelector('.adv-demo-end')); i++) await wait(120);

  const endBar = demoRoot.querySelector('.adv-demo-end');
  if (!visible(endBar)) throw new Error('Demo end bar did not appear');
  const endBtns = [...endBar.querySelectorAll('button')];
  state.endButtonLabels = endBtns.map((b) => b.textContent);

  // Measure layout bounds of all four ending bar buttons
  const stageRect = demoRoot.querySelector('.adv-stage').getBoundingClientRect();
  const btnBoxes = endBtns.map((b) => b.getBoundingClientRect().toJSON());
  state.endButtonBoxes = btnBoxes;
  state.endButtonsFitViewport = btnBoxes.every(
    (b) => b.width > 0 && b.height > 0 && b.left >= -1 && b.right <= innerWidth + 1
      && b.bottom <= stageRect.bottom + 2,
  );
  state.overflow = Math.max(
    document.documentElement.scrollWidth - innerWidth,
    endBar.scrollWidth - endBar.clientWidth,
  );

  if (SCENARIO === 'portrait_390') {
    const stage = demoRoot.querySelector('.adv-stage').getBoundingClientRect();
    state.stageFillsWindow = Math.abs(stage.width - innerWidth) < 1 && Math.abs(stage.height - innerHeight) < 1;
    state.lineFontPx = parseFloat(getComputedStyle(demoRoot.querySelector('.adv-primary-text')).fontSize);
    state.ok = state.endButtonsFitViewport && state.endButtonLabels.length === 4;
  } else if (SCENARIO === 'unconfigured') {
    clickEl(endBtns[0], 'chat_shiori');
    await wait(250);
    state.demoExited = demoRoot.hidden === true;
    state.modelsModalOpen = visible(document.getElementById('globalModal'))
      && visible(document.getElementById('gp-models'));
    state.homeStillOpen = document.querySelector('#advRoot .adv-stage').classList.contains('is-home');
    state.ok = state.demoExited && state.modelsModalOpen;
  } else {
    clickEl(endBtns[0], 'chat_shiori');
    const atHome = () => document.querySelector('#advRoot .adv-stage').classList.contains('is-home');
    for (let i = 0; i < 20 && atHome(); i++) await wait(100);
    await wait(200);
    state.demoExited = demoRoot.hidden === true;
    state.enteredChat = !atHome();
    const { getActive } = await import('/frontend/src/store.js');
    const active = getActive();
    state.sessionId = active?.id;
    state.boundProfileId = active?.settings?.voiceProfileId;
    state.initialMessageCount = (active?.messages || []).length;
    const voiceButton = document.querySelector('#advRoot .adv-app-tools button[data-action="voice_mode"]');
    state.stageVoiceLabel = voiceButton?.textContent || '';

    // Send a chat message and verify stand-in reply arrives without TTS/voice switch
    const input = document.querySelector('#advRoot .adv-player-textarea');
    input.value = '你好栞！';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    clickEl(document.querySelector('#advRoot .adv-player-send-btn'), 'send');
    const shownText = () => document.querySelector('#advRoot .adv-primary-text')?.textContent || '';
    for (let i = 0; i < 30 && !shownText().includes('今天也一起轻松聊天'); i++) await wait(100);
    state.replyText = shownText();
    // A reply can be readable while the stage edge cuts off Shiori's mouth and chin.
    const replyFace = () => document.querySelector(
      '#advRoot .adv-face-slot:not(.is-hidden) .adv-face-buffer.is-visible[src$="/happy.webp"]',
    );
    for (let i = 0; i < 50 && !replyFace()?.naturalHeight; i++) await wait(100);
    const face = replyFace();
    if (!face?.naturalHeight) throw new Error('Missing happy portrait after the reply');
    const slot = face.closest('.adv-face-slot').getBoundingClientRect();
    const stage = face.closest('.adv-stage').getBoundingClientRect();
    const image = face.getBoundingClientRect();
    if (!image.height || !slot.height) throw new Error('Hidden portrait after the reply');
    state.visibleFaceTop = (slot.top - image.top) * face.naturalHeight / image.height;
    state.visibleFaceBottom = (Math.min(slot.bottom, stage.bottom) - image.top) * face.naturalHeight / image.height;
    state.streamRequestProfileId = chatStreamBodies[0]?.voice_profile_id ?? null;
    state.voiceSwitchCalls = voiceSwitchCalls;
    state.ok = state.demoExited && state.enteredChat && state.boundProfileId === 1
      && state.sessionId !== 'demo_session' && state.initialMessageCount === 0
      && state.replyText.includes('今天也一起轻松聊天') && voiceSwitchCalls === 0;
  }
} catch (error) {
  state.error = String(error?.stack || error);
}
const output = document.createElement('pre');
output.id = 'engine-result';
output.hidden = true;
output.textContent = JSON.stringify(state);
parent.document.body.append(output);
await nativeFetch('/finished', { method: 'POST' });
"""


def _run_shiori_browser_case(tmp_path, width, height, *, has_model, scenario):
    portrait = get_builtin_portrait({"package_id": BUILTIN_SHIORI_ID})
    assert portrait is not None
    script = (
        BASE_SCRIPT
        .replace("__HAS_MODEL__", json.dumps(has_model))
        .replace("__SCENARIO__", json.dumps(scenario))
        .replace("__SHIORI_PORTRAIT__", json.dumps({"enabled": True, **portrait}))
    )
    data = render_engine_case(tmp_path, width, height, script, browser_args=("--mute-audio",), ready=threading.Event())
    assert "error" not in data, data.get("error")
    return data


@pytest.mark.requires_piped_subprocess
def test_demo_end_chat_with_shiori_creates_isolated_session_and_receives_reply(tmp_path):
    data = _run_shiori_browser_case(tmp_path, 1280, 900, has_model=True, scenario="configured")
    assert data["ok"] is True, data
    assert data["showcaseName"] == "澄川 栞 · 内置文字角色"
    assert data["hasHomeChatBtn"] is True
    assert data["endButtonLabels"] == ["和栞继续聊天", "再看一遍", "导入我的角色", "返回首页"]
    assert data["boundProfileId"] == 1
    assert data["initialMessageCount"] == 0
    assert data["streamRequestProfileId"] == 1
    assert data["voiceSwitchCalls"] == 0
    assert data["stageVoiceLabel"] == "内置 · 文字角色"
    assert "今天也一起轻松聊天" in data["replyText"]
    # Crown and shoulders in Shiori's 832 × 1248 source image.
    assert data["visibleFaceTop"] <= 115, data
    assert data["visibleFaceBottom"] >= 560, data


@pytest.mark.requires_piped_subprocess
def test_demo_end_chat_with_shiori_opens_model_settings_when_unconfigured(tmp_path):
    data = _run_shiori_browser_case(tmp_path, 1280, 900, has_model=False, scenario="unconfigured")
    assert data["ok"] is True, data
    assert data["demoExited"] is True
    assert data["modelsModalOpen"] is True
    assert data["homeStillOpen"] is True


@pytest.mark.requires_piped_subprocess
def test_demo_end_four_buttons_fit_portrait_390px_without_overflow(tmp_path):
    data = _run_shiori_browser_case(tmp_path, 390, 844, has_model=True, scenario="portrait_390")
    assert data["ok"] is True, data
    assert data["endButtonLabels"] == ["和栞继续聊天", "再看一遍", "导入我的角色", "返回首页"]
    assert data["endButtonsFitViewport"] is True, data
    assert data["stageFillsWindow"] is True, data
    assert data["lineFontPx"] >= 16, data
