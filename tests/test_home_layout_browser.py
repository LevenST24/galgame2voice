"""Render the real home in a real browser, plus the browser launcher that the other browser tests import."""

from contextlib import suppress
import errno
from functools import partial
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import threading
import tempfile
import warnings

import pytest


ROOT = Path(__file__).resolve().parents[1]
SYSTEM_TEMP = tempfile.gettempdir()
BROWSER_TIMEOUT_SECONDS = 40
BROWSER_LAUNCH_STALL_RETRIES = 3


class LayoutServer(ThreadingHTTPServer):
    # Chrome opens several connections at once for the module graph. Windows refuses
    # connections beyond the listen backlog (5 by default) instead of queueing them,
    # which left the page blank whenever the accept loop fell briefly behind.
    request_queue_size = 64

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.requests = []


def make_layout_server(handler):
    # Windows can allocate port 0 from a range containing browser-blocked ports.
    # Bind an unused high loopback port for this isolated, source-only fixture.
    # A port another process holds exclusively, or one in a reserved range, fails with
    # WinError 10013 (errno EACCES) instead of EADDRINUSE: try another one too.
    for _ in range(50):
        try:
            return LayoutServer(("127.0.0.1", 20000 + secrets.randbelow(10000)), handler)
        except OSError as exc:
            if exc.errno not in (errno.EADDRINUSE, 10048, errno.EACCES):
                raise
    raise RuntimeError("Could not bind a high loopback port for browser tests")


def _run_chrome(command):
    """Runs Chrome once. Returns whether it hung, its exit code and what it wrote; a hung Chrome is ended first."""
    no_window = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    # Chrome's own cache filenames can exceed Windows MAX_PATH when a browser
    # profile sits under a long source-snapshot/pytest directory.
    root = os.environ.get("G2V_BROWSER_PROFILE_ROOT") or SYSTEM_TEMP
    with tempfile.TemporaryDirectory(prefix="g2v-browser-", dir=root, ignore_cleanup_errors=True) as profile:
        # Files, not pipes: a child process that outlives Chrome would keep a pipe open.
        out, err = Path(profile) / "stdout", Path(profile) / "stderr"
        with open(out, "wb") as out_file, open(err, "wb") as err_file:
            proc = subprocess.Popen([*command[:-1], f"--user-data-dir={profile}", command[-1]],
                                    stdin=subprocess.DEVNULL, stdout=out_file, stderr=err_file,
                                    start_new_session=os.name != "nt", **no_window)
        hung = False
        try:
            proc.wait(timeout=BROWSER_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            hung = True
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, **no_window)
            else:
                with suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.kill()
            proc.wait()
        return hung, proc.returncode, out.read_bytes(), err.read_bytes()


PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/frontend/src/styles.css">
<link rel="stylesheet" href="/frontend/src/adv/adv.css">
<style>.adv-layer-bg {background: linear-gradient(135deg,#574451,#e09b77 65%,#c6d8d0)}</style>
<body><div id="root"></div><pre id="layout-result" hidden></pre>
<script type="module">
import {createStage} from '/frontend/src/adv/stage.js';
import {createTitleScreen} from '/frontend/src/adv/title.js';
const input = __INPUT__;
if (input.welcome) {
  const {GREETING} = await import('/frontend/src/store.js');
  input.zh = GREETING;
  input.ja = '';
}
const stage = createStage(document.getElementById('root'));
const sessions = [0,1,2,3].map(i => ({id: String(i), title: '测试会话',
  characterName: i ? '最近的角色' : '当前角色', settings: {voiceProfileId:i+1},
  hasUserMessages: true, updatedAt: Date.now(),
  excerpt: {zh: input.zh, ja: input.ja, user:'下午好啊'}}));
const ui = createTitleScreen(stage.overlay, {actions: {
  listSessions: () => sessions, getActiveId: () => '0',
  getStatus: async () => ({modelLoaded:true,hasModel:true,model:{state:'ok'},
    engine:{state: input.voiceReady ? 'ready' : 'unavailable'}}),
}});
ui.open();
if (document.readyState !== 'complete') {
  await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
}
await new Promise(resolve => setTimeout(resolve,100));
await document.fonts.ready;
const rect = selector => {
  const r = document.querySelector(selector).getBoundingClientRect();
  return {left:r.left,top:r.top,right:r.right,bottom:r.bottom,width:r.width,height:r.height};
};
const lineCount = selector => {
  const el = document.querySelector(selector);
  if (!el) return 0;
  return rect(selector).height / parseFloat(getComputedStyle(el).lineHeight);
};
const quoteEl = document.querySelector('.home-quote');
const quoteStyle = getComputedStyle(quoteEl);
const result = {stage:rect('.adv-stage'),actions:rect('.home-actions'),
  recents:rect('.home-recents'),primary:rect('.home-primary'),
  quoteLines:lineCount('.home-quote'),jaLines:lineCount('.home-ja'),
  quoteText:quoteEl.textContent,
  jaText:document.querySelector('.home-ja')?.textContent || '',
  welcome:{scrollHeight:quoteEl.scrollHeight,clientHeight:quoteEl.clientHeight,
    scrollWidth:quoteEl.scrollWidth,clientWidth:quoteEl.clientWidth,
    textOverflow:quoteStyle.textOverflow,lineClamp:quoteStyle.webkitLineClamp},
  viewportWidth:innerWidth,documentWidth:document.documentElement.scrollWidth};
document.getElementById('layout-result').textContent=JSON.stringify(result);
document.documentElement.dataset.layoutReady='true';
</script></body></html>"""


MIME_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".webp": "image/webp",
    ".mp3": "audio/mpeg", ".json": "application/json; charset=utf-8", ".txt": "text/plain; charset=utf-8",
}


class PageHandler(BaseHTTPRequestHandler):
    """Serves the page under test, its script and the committed frontend files; never data or keys."""

    def __init__(self, *args, page, case_page=b"", script=b"", ready=None, **kwargs):
        self.pages = {"/": (page, ".html"), "/case": (case_page, ".html"), "/fixture.js": (script, ".js")}
        self.ready = ready
        super().__init__(*args, **kwargs)

    def log_message(self, *args):
        pass

    def parse_request(self):
        ok = super().parse_request()
        if ok:
            self.server.requests.append(f"{self.command} {self.path}")
        return ok

    def do_GET(self):
        if self.path == "/hold-image" and self.ready:
            # Holds the load event, and so Chrome's dump, until the page posts /finished:
            # native audio and image decoding do not follow a virtual clock.
            self.ready.wait(BROWSER_TIMEOUT_SECONDS - 5)
            self.no_content()
            return
        body, suffix = self.pages.get(self.path) or self.frontend_file()
        if body is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", MIME_TYPES[suffix])
        self.end_headers()
        self.wfile.write(body)

    def frontend_file(self):
        path = self.path.split("?", 1)[0].replace("/static/demo/", "/frontend/public/demo/", 1).lstrip("/")
        source = (ROOT / path).resolve()
        served = any(source.is_relative_to(ROOT / folder) for folder in ("frontend/src", "frontend/public/demo"))
        if not served or source.suffix not in MIME_TYPES or not source.is_file():
            return None, None
        return source.read_bytes(), source.suffix

    def do_POST(self):
        if self.path != "/finished" or not self.ready:
            self.send_error(404)
            return
        self.ready.set()
        self.no_content()

    def no_content(self):
        self.send_response(204)
        self.end_headers()


def browser_path():
    for name in ("google-chrome", "chromium", "chromium-browser", "msedge"):
        executable = shutil.which(name)
        if executable:
            return executable
    candidates = [
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    return next((str(path) for path in candidates if path.is_file()), None)


def sized_frame(width, height, extra=""):
    # Headless Chrome will not open a window narrower than 500px, so the page sits in an iframe of its exact size.
    style = f"border:0;display:block;width:{width}px;height:{height}px"
    return f'<body style="margin:0"><iframe src="/case" style="{style}"></iframe>{extra}</body>'.encode()


def production_page():
    """The app's own index.html with /fixture.js in place of its entry script."""
    page = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    return page.replace('src="/src/main.js"', 'src="/fixture.js"').replace('"/src/', '"/frontend/src/').encode()


def render_page(tmp_path, *flags, result_id="engine-result", ready=None, **pages):
    """Opens a page in Chrome and returns the JSON its script left in the `result_id` element.

    A busy runner can dump the page before it loaded or before its script finished, and Windows CI sometimes
    keeps Chrome running past its time: both get one more try. A Chrome that hung before it requested anything
    had not reached the page yet, so it is started again up to BROWSER_LAUNCH_STALL_RETRIES times.
    """
    executable = browser_path()
    if not executable:
        pytest.skip("needs an installed Chrome/Chromium/Edge browser")
    server = make_layout_server(partial(PageHandler, ready=ready, **pages))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    stalls, retried = 0, False
    try:
        while True:
            server.requests.clear()
            if ready:
                ready.clear()
            hung, code, out, err = _run_chrome([
                executable, "--headless", "--no-sandbox", "--disable-gpu", "--no-first-run", "--disable-sync",
                "--no-default-browser-check", "--no-proxy-server", "--disable-background-networking",
                "--disable-extensions", "--force-device-scale-factor=1", *flags,
                "--dump-dom", f"--screenshot={tmp_path / 'page.png'}", f"http://127.0.0.1:{server.server_port}/",
            ])
            markup = out.decode("utf-8", errors="replace")
            (tmp_path / "rendered.html").write_text(markup, encoding="utf-8")
            found = re.search(rf'<pre id="{result_id}" hidden(?:="")?>(.+?)</pre>', markup, re.S)
            if found and code == 0 and not hung:
                return json.loads(html.unescape(found[1]))
            problem = (f"Chrome {'hung' if hung else f'exited with {code}'} without a result; requests: "
                       f"{server.requests}, stderr: {err.decode('utf-8', errors='replace')[-2000:]}")
            if hung and not server.requests:
                stalls += 1
                give_up = stalls > BROWSER_LAUNCH_STALL_RETRIES
            else:
                give_up, retried = retried, True
            assert not give_up, problem
            warnings.warn(f"{problem} (started again)", stacklevel=2)
    finally:
        if ready:
            ready.set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


@pytest.mark.requires_piped_subprocess
@pytest.mark.parametrize("width,height,long_text,voice_ready,welcome", [
    (1920,1080,False,False,False),
    (2048,1152,True,True,False),
    (1366,768,True,False,False),
    (1366,768,False,False,True),
    (1280,720,False,False,True),
])
def test_home_excerpt_leaves_space_for_actions_and_recents(tmp_path, width, height, long_text, voice_ready, welcome):
    zh = ("下午好。这个时间点来店里，想必是想在午后安静地喝杯咖啡吧。"
          "如果您还没决定好要点什么，我可以为您推荐。") if long_text else "先说好，这次你可不许偷吃我那份。"
    ja = ("こんにちは。この時間にいらっしゃるということは、午後のひとときを静かにコーヒーと一緒に"
          "過ごしたいということでしょうか。") if long_text else "先に言っとくけど、ぼくの分は食べちゃだめ！"
    page = PAGE.replace("__INPUT__", json.dumps(
        {"zh": zh, "ja": ja, "voiceReady": voice_ready, "welcome": welcome}, ensure_ascii=False)).encode()
    result = render_page(tmp_path, f"--window-size={width},{height}", "--virtual-time-budget=5000",
                         result_id="layout-result", page=page)
    if welcome:
        fit = result["welcome"]
        clipped = fit["scrollHeight"] > fit["clientHeight"] + 1
        ellipsis = fit["textOverflow"] == "ellipsis" and (
            fit["scrollWidth"] > fit["clientWidth"] + 1 or clipped)
        assert not clipped and not ellipsis, fit
        assert "设置中心" in result["quoteText"] and "返回首页" in result["quoteText"], result["quoteText"]
        return
    assert result["quoteText"] == f"「{zh}」" and result["jaText"] == ja
    assert result["documentWidth"] <= result["viewportWidth"]
    unit = result["stage"]["width"] / 1920
    gap = (result["recents"]["top"] - result["actions"]["bottom"]) / unit
    assert result["quoteLines"] <= 2.05 and result["jaLines"] <= 1.05, result
    assert gap >= 80, result
    assert result["actions"]["bottom"] < result["stage"]["bottom"], result


FIRST_RUN_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/frontend/src/styles.css">
<link rel="stylesheet" href="/frontend/src/adv/adv.css">
<body><div id="root"></div>
<script type="module">
import {createStage} from '/frontend/src/adv/stage.js';
import {createTitleScreen} from '/frontend/src/adv/title.js';
const input = __INPUT__;
const stage = createStage(document.getElementById('root'));
const sessions = [{id: '0', title: '新对话', settings: {voiceProfileId: null},
  hasUserMessages: false, updatedAt: Date.now()}];
const calls = [];
const ui = createTitleScreen(stage.overlay, {actions: {
  listSessions: () => sessions, getActiveId: () => '0', listCharacters: () => [],
  openCharacters: () => calls.push('import'),
  loadSession: () => calls.push('start'), startNew: () => calls.push('start'),
  setVoiceEnabled: () => {},
  getStatus: async () => ({modelLoaded: true, hasModel: true, model: {state: 'ok', label: 'qwen3'}, engineLoaded: true,
    engine: {state: 'unavailable', message: '语音引擎未连接'}}),
}});
ui.open();
if (document.readyState !== 'complete') {
  await new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
}
await new Promise(resolve => setTimeout(resolve, 100));
if (input.textOnly) {
  document.querySelector('.home-text-only').click();
  await new Promise(resolve => setTimeout(resolve, 50));
}
await document.fonts.ready;
// A real tap lands on whatever is drawn at the button's centre, and only inside the viewport.
const tap = selector => {
  const node = document.querySelector(selector);
  if (!node) return 'missing';
  node.scrollIntoView({block: 'nearest'});
  const r = node.getBoundingClientRect();
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) return `outside viewport at ${x},${y}`;
  const hit = document.elementFromPoint(x, y);
  if (!hit || !node.contains(hit)) return `covered by ${hit ? hit.className || hit.tagName : 'nothing'}`;
  hit.click();
  return 'ok';
};
const result = {importTap: tap('.home-step:nth-child(3) .home-step-button'), startTap: tap('.home-continue'), calls,
  screenPosition: getComputedStyle(document.querySelector('.adv-title-screen')).position,
  titleSize: parseFloat(getComputedStyle(document.querySelector('.home-first-title')).fontSize),
  documentWidth: document.documentElement.scrollWidth, viewportWidth: innerWidth, viewportHeight: innerHeight};
const output = parent.document.createElement('pre');
output.id = 'layout-result'; output.hidden = true; output.textContent = JSON.stringify(result);
parent.document.body.append(output);
</script></body></html>"""


@pytest.mark.requires_piped_subprocess
@pytest.mark.parametrize("width,height,text_only,portrait", [
    (390, 844, False, True),
    (390, 844, True, True),
    (360, 640, False, True),
    (844, 390, False, False),
    (1280, 720, False, False),
])
def test_first_run_steps_stay_tappable_on_a_phone_held_upright(tmp_path, width, height, text_only, portrait):
    case = FIRST_RUN_PAGE.replace("__INPUT__", json.dumps({"textOnly": text_only})).encode()
    result = render_page(tmp_path, "--window-size=1400,1200", "--virtual-time-budget=5000",
                         result_id="layout-result", page=sized_frame(width, height), case_page=case)
    assert (result["viewportWidth"], result["viewportHeight"]) == (width, height), json.dumps(result)
    assert (result["importTap"], result["startTap"]) == ("ok", "ok"), json.dumps(result)
    assert result["calls"] == ["import", "start"], json.dumps(result)
    assert result["documentWidth"] <= result["viewportWidth"], json.dumps(result)
    if portrait:
        # Its own scrollable column at phone-readable sizes, not the 16:9 strip.
        assert result["screenPosition"] == "fixed" and result["titleSize"] >= 18, json.dumps(result)
    else:
        assert result["screenPosition"] == "absolute", json.dumps(result)
