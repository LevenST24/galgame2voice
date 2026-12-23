"""Headless browser E2E tests for built-in Shiori chat from demo end bar and home showcase."""

from __future__ import annotations

from functools import partial
import html
import json
from pathlib import Path
import re
import threading

import pytest

from galgame2voice.services.builtin_characters import BUILTIN_SHIORI_ID, get_builtin_portrait
from test_home_layout_browser import BROWSER_TIMEOUT_SECONDS, browser_path, make_layout_server, run_layout_browser
from test_precision_dashboard_browser import PrecisionHandler

ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = (ROOT / "frontend/public/demo").resolve()

_MIME_BY_SUFFIX = {
    ".json": "application/json; charset=utf-8",
    ".webp": "image/webp",
    ".mp3": "audio/mpeg",
    ".txt": "text/plain; charset=utf-8",
}


class DemoBrowserHandler(PrecisionHandler):
    """Serves frontend/src plus /static/demo/* static assets for offline demo E2E tests."""

    def __init__(self, *args, ready, **kwargs):
        self.ready = ready
        super().__init__(*args, **kwargs)

    def do_GET(self):
        if self.path == "/hold-image":
            # Let Chrome decode and paint the sprite before dumping layout. Virtual
            # timers can expire before the first animation frame has run.
            self.ready.wait(BROWSER_TIMEOUT_SECONDS - 5)
            self.send_response(204)
            self.end_headers()
            return
        if self.path.startswith("/static/demo/"):
            rel = self.path.removeprefix("/static/demo/").split("?", 1)[0]
            target = (DEMO_DIR / rel).resolve()
            if not target.is_relative_to(DEMO_DIR) or not target.is_file():
                self.send_error(404)
                return
            mime = _MIME_BY_SUFFIX.get(target.suffix.lower(), "application/octet-stream")
            body = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def do_POST(self):
        if self.path != "/finished":
            self.send_error(404)
            return
        self.ready.set()
        self.send_response(204)
        self.end_headers()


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
let voiceSwitchCalls = 0;
let chatStreamBodies = [];
const sessions = [];
globalThis.fetch = async (url, options = {}) => {
  const path = new URL(typeof url === 'string' ? url : url.url, location.href).pathname;
  if (path.startsWith('/static/demo/')) return nativeFetch(url, options);
  if (path === '/api/auth/status') return Response.json({ auth_required: false });
  if (path === '/api/config') return Response.json({ status: 'ok', settings: { gpt_sovits_url: 'http://127.0.0.1:19872', inference_precision: 'cpu' } });
  if (path === '/api/system/engine-status') return Response.json({ state: 'unavailable', ready: false, message: '语音引擎未连接，可以先用文字聊天', base_url: 'http://127.0.0.1:19872' });
  if (path === '/api/system/sovits-directory') return Response.json({ valid: false });
  if (path === '/api/system/status') return Response.json({ gpt_sovits: { status: 'unreachable', base_url: 'http://127.0.0.1:19872' } });
  if (path === '/api/backgrounds') return Response.json({ works: [], backgrounds: [] });
  if (path === '/api/voice/profiles') return Response.json({ profiles: [SHIORI], active_profile_id: null });
  if (path === '/api/characters') return Response.json({ characters: [SHIORI], active_character_id: null, total: 1 });
  if (path === '/api/characters/1/portrait') return Response.json(SHIORI_PORTRAIT);
  if (path === '/api/voice/switch') { voiceSwitchCalls++; return Response.json({ status: 'switched', profile_id: 1 }); }
  if (path === '/api/providers') {
    return Response.json(HAS_MODEL
      ? { providers: [{ id: 'custom', name: '替身模型', provider_type: 'custom', chat_model: 'standin', base_url: 'http://127.0.0.1:1', api_key: 'k', is_active: true }], presets: [] }
      : { providers: [], presets: [] });
  }
  if (path === '/api/chat/sessions' && options.method === 'POST') {
    const body = JSON.parse(options.body);
    const idx = sessions.findIndex((s) => s.id === body.id);
    if (idx >= 0) sessions[idx] = { ...sessions[idx], ...body };
    else sessions.push({ ...body, message_count: 0, updated_at: new Date().toISOString() });
    return Response.json({ session: body });
  }
  if (path === '/api/chat/sessions') return Response.json({ sessions, count: sessions.length, has_more: false, deleted_session_ids: [] });
  if (path.startsWith('/api/chat/history')) return Response.json({ messages: [], has_more: false });
  if (path === '/api/chat/stream' && options.method === 'POST') {
    const body = JSON.parse(options.body);
    chatStreamBodies.push(body);
    const events = [
      ['line', { index: 0, zh: '你好呀！今天也一起轻松聊天吧。', ja: 'こんにちは！今日も楽しくお話ししようね。', emotion: 'happy', act: { face: 'happy' } }],
      ['line_audio', { line: 0, status: 'skipped', chunks: [] }],
      ['done', { chinese: '你好呀！今天也一起轻松聊天吧。', japanese: 'こんにちは！今日も楽しくお話ししようね。', emotion: 'happy', lines: [{ index: 0, zh: '你好呀！今天也一起轻松聊天吧。', ja: 'こんにちは！今日も楽しくお話ししようね。', emotion: 'happy', act: { face: 'happy' }, audio: { status: 'skipped', chunks: [] } }], message_id: 101 }],
    ];
    return new Response(events.map(([ev, data]) => `event: ${ev}\\ndata: ${JSON.stringify(data)}\\n\\n`).join(''), {
      headers: { 'Content-Type': 'text/event-stream' },
    });
  }
  return Response.json({ status: 'ok' });
};
document.head.appendChild(Object.assign(document.createElement('style'), { textContent: '*{transition:none!important}' }));
await import('/frontend/src/main.js');
const wait = (ms = 120) => new Promise((resolve) => setTimeout(resolve, ms));
const visible = (el) => Boolean(el && !el.hidden && !el.classList.contains('hidden') && !el.classList.contains('is-hidden'));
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
  const btnBoxes = endBtns.map((b) => {
    const r = b.getBoundingClientRect();
    return { label: b.textContent, left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
  });
  state.endButtonBoxes = btnBoxes;
  state.stageBottom = stageRect.bottom;
  state.endButtonsFitViewport = btnBoxes.every(
    (b) => b.width > 0 && b.height > 0 && b.left >= -1 && b.right <= innerWidth + 1 && b.bottom <= stageRect.bottom + 2,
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
    state.modelsModalOpen = visible(document.getElementById('globalModal')) && visible(document.getElementById('gp-models'));
    state.homeStillOpen = document.querySelector('#advRoot .adv-stage').classList.contains('is-home');
    state.ok = state.demoExited && state.modelsModalOpen;
  } else {
    clickEl(endBtns[0], 'chat_shiori');
    for (let i = 0; i < 20 && document.querySelector('#advRoot .adv-stage').classList.contains('is-home'); i++) await wait(100);
    await wait(200);
    state.demoExited = demoRoot.hidden === true;
    state.enteredChat = !document.querySelector('#advRoot .adv-stage').classList.contains('is-home');
    const { getActive } = await import('/frontend/src/store.js');
    const active = getActive();
    state.sessionId = active?.id;
    state.boundProfileId = active?.settings?.voiceProfileId;
    state.initialMessageCount = (active?.messages || []).length;
    state.stageVoiceLabel = document.querySelector('#advRoot .adv-app-tools button[data-action="voice_mode"]')?.textContent || '';

    // Send a chat message and verify stand-in reply arrives without TTS/voice switch
    const input = document.querySelector('#advRoot .adv-player-textarea');
    input.value = '你好栞！';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    clickEl(document.querySelector('#advRoot .adv-player-send-btn'), 'send');
    for (let i = 0; i < 30 && !(document.querySelector('#advRoot .adv-primary-text')?.textContent || '').includes('今天也一起轻松聊天'); i++) await wait(100);
    state.replyText = document.querySelector('#advRoot .adv-primary-text')?.textContent || '';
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
    state.toasts = [...document.querySelectorAll('#toastRoot .toast')].map((el) => el.textContent);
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


def _run_shiori_browser_case(tmp_path: Path, width: int, height: int, *, has_model: bool, scenario: str) -> dict:
    browser = browser_path()
    if not browser:
        pytest.skip("Browser E2E requires an installed Chromium/Chrome/Edge browser")
    page = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    page = page.replace('src="/src/main.js"', 'src="/fixture.js"').replace('"/src/', '"/frontend/src/')
    frame = (
        f'<body style="margin:0"><iframe src="/case" style="border:0;display:block;width:{width}px;height:{height}px"></iframe>'
        '<img src="/hold-image" hidden></body>'
    )
    portrait = get_builtin_portrait({"package_id": BUILTIN_SHIORI_ID})
    assert portrait is not None
    script = (
        BASE_SCRIPT
        .replace("__HAS_MODEL__", json.dumps(has_model))
        .replace("__SCENARIO__", json.dumps(scenario))
        .replace("__SHIORI_PORTRAIT__", json.dumps({"enabled": True, **portrait}))
    )
    ready = threading.Event()
    server = make_layout_server(partial(
        DemoBrowserHandler,
        ready=ready,
        page=frame.encode("utf-8"),
        case_page=page.encode("utf-8"),
        script=script.encode("utf-8"),
    ))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        result = run_layout_browser([
            browser, "--headless", "--mute-audio", "--no-sandbox", "--disable-gpu",
            "--no-first-run", "--disable-sync", "--no-default-browser-check", "--no-proxy-server",
            "--disable-background-networking", "--disable-extensions", "--force-device-scale-factor=1",
            f"--user-data-dir={tmp_path / 'browser'}",
            f"--window-size={max(width + 100, 600)},{height + 100}",
            "--dump-dom",
            f"--screenshot={tmp_path / f'shiori-{scenario}-{width}x{height}.png'}",
            f"http://127.0.0.1:{server.server_port}/",
        ], reset=ready.clear, done=ready.is_set)
    finally:
        ready.set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
    markup = result.stdout.decode("utf-8", errors="replace")
    match = re.search(r'<pre id="engine-result" hidden(?:="")?>(.*?)</pre>', markup, re.S)
    assert result.returncode == 0 and match, result.stderr.decode("utf-8", errors="replace")[-1000:]
    data = json.loads(html.unescape(match[1]))
    assert "error" not in data, data.get("error")
    assert data["viewport"] == width
    assert data["overflow"] <= 1, data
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
