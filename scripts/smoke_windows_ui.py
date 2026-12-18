"""Headless browser UI acceptance helper for packaged Galgame2Voice portable application.

Zero-dependency implementation using Chrome DevTools Protocol (CDP) over a pure
standard-library RFC 6455 WebSocket client, with optional websockets fallback.
Operates against the live restarted portable HTTP server without adding new dependencies.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

try:
    from scripts.smoke_ui_helpers import (
        SimpleCdpClient,
        make_cdp_client,
        stop_browser_process,
        wait_for_initial_navigation,
        wait_for_page_target,
    )
except ImportError:  # pragma: no cover - direct script execution fallback
    from smoke_ui_helpers import (
        SimpleCdpClient,
        make_cdp_client,
        stop_browser_process,
        wait_for_initial_navigation,
        wait_for_page_target,
    )

__all__ = [
    "SimpleCdpClient",
    "build_acceptance_script",
    "find_browser",
    "launch_browser_to_page",
    "launch_browser_with_devtools",
    "make_cdp_client",
    "run_browser_ui_acceptance",
    "stop_browser_process",
    "wait_for_initial_navigation",
    "wait_for_page_target",
]


def find_browser() -> Path | None:
    """Finds installed Google Chrome, Chromium, or Microsoft Edge executable."""
    for name in ("google-chrome", "chromium", "chromium-browser", "msedge", "chrome"):
        exe = shutil.which(name)
        if exe:
            return Path(exe)

    candidates = [
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("LocalAppData", "C:/Users/Default/AppData/Local")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LocalAppData", "C:/Users/Default/AppData/Local")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def launch_browser_with_devtools(
    browser_exe: Path | str,
    make_profile_dir: Callable[[], Path],
    extra_args: Sequence[str],
    *,
    attempt_timeout: float = 15.0,
) -> tuple[subprocess.Popen[Any], int, Path]:
    """Starts browser with a fresh profile and polls DevToolsActivePort.

    If polling times out while the browser process is still running, the stalled
    process is terminated via stop_browser_process() and RuntimeError is raised.
    If the process exits before exposing the port, RuntimeError is raised
    immediately with the exit code.
    """
    profile_dir = make_profile_dir()
    cmd = [
        str(browser_exe),
        *extra_args,
        f"--user-data-dir={profile_dir}",
        "about:blank",
    ]
    start = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    port_file = profile_dir / "DevToolsActivePort"
    cdp_port: int | None = None
    deadline = start + attempt_timeout

    # Look for the port file at least once before the deadline check: Popen itself
    # counts against the deadline and can outlast a short attempt timeout.
    while proc.poll() is None:
        if port_file.is_file():
            try:
                cdp_port = int(port_file.read_text(encoding="utf-8").splitlines()[0])
                break
            except (OSError, ValueError, IndexError):
                pass
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)

    if cdp_port is not None:
        return proc, cdp_port, profile_dir

    elapsed = time.monotonic() - start
    exit_code = proc.poll()
    if exit_code is not None:
        raise RuntimeError(
            f"Browser exited before exposing DevToolsActivePort after {elapsed:.2f}s (exit code: {exit_code})"
        )

    stop_browser_process(proc)
    raise RuntimeError(
        f"Browser did not expose DevToolsActivePort: timed out after {elapsed:.2f}s (exit code: None)"
    )


def build_acceptance_script(target_session_id: str, prompt_text: str, repair_audio_url: str) -> str:
    """Builds self-contained JavaScript for headless DOM acceptance inspection."""
    return f"""(async () => {{
  const result = {{ ok: false, steps: {{}} }};
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const settle = () => document.getAnimations().forEach(a => {{ try {{ a.finish(); }} catch(e) {{}} }});
  const waitFor = async (fn, timeoutMs = 12000, desc = '') => {{
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {{
      settle();
      try {{
        const val = await fn();
        if (val) return val;
      }} catch (e) {{}}
      await sleep(100);
    }}
    throw new Error('Timeout waiting for: ' + desc);
  }};

  // 1. Initial Home Screen check
  const stage = await waitFor(() => document.querySelector('.adv-stage'), 12000, 'adv-stage');
  result.steps.stageFound = true;
  result.steps.initiallyHome = stage.classList.contains('is-home');

  // 2. Settings Center inspection: single dialog, tabs, close/return home
  const gearBtn = await waitFor(() => document.querySelector('.home-gear'), 5000, 'home-gear button');
  gearBtn.click();
  await sleep(250);
  settle();

  const globalModal = document.getElementById('globalModal');
  if (!globalModal || globalModal.classList.contains('hidden')) {{
    throw new Error('globalModal did not open on clicking home-gear');
  }}

  const visibleDialogs = [...document.querySelectorAll('[role="dialog"]')].filter(el => {{
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && !el.closest('[hidden], .hidden');
  }});
  if (visibleDialogs.length !== 1) {{
    throw new Error('Expected exactly 1 visible dialog, found: ' + visibleDialogs.length);
  }}
  result.steps.singleVisibleDialog = true;

  const modelsTab = document.querySelector('[data-gtab="models"]');
  if (!modelsTab) throw new Error('Missing [data-gtab="models"] tab button');
  modelsTab.click();
  await sleep(200);
  settle();
  const modelsPanel = document.getElementById('gp-models');
  if (!modelsPanel || modelsPanel.classList.contains('hidden')) {{
    throw new Error('Models settings panel not visible after switching tab');
  }}
  result.steps.tabModelsSwitched = true;

  const updateTab = document.querySelector('[data-gtab="update"]');
  if (!updateTab) throw new Error('Missing [data-gtab="update"] tab button');
  updateTab.click();
  await sleep(200);
  settle();
  const updatePanel = document.getElementById('gp-update');
  if (!updatePanel || updatePanel.classList.contains('hidden')) {{
    throw new Error('Update settings panel not visible after switching tab');
  }}
  result.steps.tabUpdateSwitched = true;

  const homeBtn = document.querySelector('#globalModal [data-home]');
  if (homeBtn) {{
    homeBtn.click();
  }} else {{
    const closeBtn = document.querySelector('#globalModal .close-btn, #globalModal [data-close]');
    if (closeBtn) closeBtn.click();
  }}
  await sleep(250);
  settle();

  if (!globalModal.classList.contains('hidden')) {{
    throw new Error('Settings modal did not close after clicking home/close');
  }}
  if (!stage.classList.contains('is-home') || stage.closest('[inert]')) {{
    throw new Error('Stage did not return to home or remained inert');
  }}
  result.steps.settingsClosedCleanly = true;

  // 3. Enter dialogue scene and verify persisted LOG entries & audio link
  const continueBtn = await waitFor(
    () => document.querySelector('.home-continue') || document.querySelector('[data-session="{target_session_id}"]'),
    6000, 'home-continue or target session slot'
  );
  continueBtn.click();
  await sleep(350);
  settle();

  if (stage.classList.contains('is-home')) {{
    throw new Error('Stage remained on home screen after enter action');
  }}
  result.steps.enteredDialogue = true;

  const logBtn = await waitFor(() => document.querySelector('.adv-qm-btn-log'), 5000, 'adv-qm-btn-log');
  logBtn.click();
  await sleep(300);
  settle();

  const logOverlay = document.querySelector('.adv-log-overlay');
  if (!logOverlay || logOverlay.hidden || logOverlay.classList.contains('hidden')) {{
    throw new Error('LOG overlay did not open on clicking adv-qm-btn-log');
  }}

  const logEntries = [...document.querySelectorAll('.adv-log-entry')];
  if (logEntries.length !== 2) {{
    throw new Error('Expected exactly 2 persisted LOG entries, found: ' + logEntries.length);
  }}

  const userEntry = logEntries.find(el => el.classList.contains('is-user'));
  const assistantEntry = logEntries.find(el => el.classList.contains('is-assistant'));
  if (!userEntry || !assistantEntry) {{
    throw new Error('LOG entries missing user or assistant element');
  }}

  const userText = userEntry.querySelector('.adv-log-primary')?.textContent || '';
  if (!userText.includes({json.dumps(prompt_text)})) {{
    throw new Error('User log entry text does not match prompt: ' + userText);
  }}

  const replayBtn = assistantEntry.querySelector('.adv-log-replay-btn');
  if (!replayBtn) {{
    throw new Error('Assistant log entry missing replay button');
  }}
  if (replayBtn.disabled) {{
    throw new Error('Assistant replay button is unexpectedly disabled');
  }}

  const audioFetchRes = await fetch({json.dumps(repair_audio_url)});
  if (audioFetchRes.status !== 200) {{
    throw new Error('Browser audio URL fetch returned HTTP ' + audioFetchRes.status);
  }}
  result.steps.logVerification = {{
    entriesCount: logEntries.length,
    userPromptMatched: true,
    hasPlayableVoice: !replayBtn.disabled,
    audioHttpOk: true,
  }};

  const logCloseBtn = logOverlay.querySelector('.adv-log-close-btn');
  if (logCloseBtn) logCloseBtn.click();
  await sleep(200);
  settle();
  result.steps.logClosed = true;

  // 4. Test Backup Export through real UI button click
  const qmConfigBtn = await waitFor(() => document.querySelector('.adv-qm-btn-config'), 5000, 'adv-qm-btn-config');
  qmConfigBtn.click();
  await sleep(250);
  settle();

  const updateTab2 = document.querySelector('[data-gtab="update"]');
  if (updateTab2) updateTab2.click();
  await sleep(200);
  settle();

  const exportBtn = document.getElementById('gExportChats');
  if (!exportBtn) throw new Error('Missing gExportChats button');

  let exportedRaw = null;
  const originalCreateObjectURL = URL.createObjectURL;
  try {{
    const blobPromise = new Promise((resolve, reject) => {{
      const timer = setTimeout(() => reject(new Error('Export blob creation timed out')), 8000);
      URL.createObjectURL = (blob) => {{
        if (blob instanceof Blob) {{
          blob.text().then(text => {{
            clearTimeout(timer);
            resolve(text);
          }}).catch(reject);
        }}
        return originalCreateObjectURL(blob);
      }};
    }});

    exportBtn.click();
    exportedRaw = await blobPromise;
  }} finally {{
    URL.createObjectURL = originalCreateObjectURL;
  }}

  const backupData = JSON.parse(exportedRaw);
  if (!backupData || !Array.isArray(backupData.sessions)) {{
    throw new Error('Exported backup payload missing sessions array');
  }}
  const exportedSession = backupData.sessions.find(s => s.id === {json.dumps(target_session_id)});
  if (!exportedSession) {{
    throw new Error('Exported backup missing target session: {target_session_id}');
  }}
  if (!Array.isArray(exportedSession.messages) || exportedSession.messages.length !== 2) {{
    throw new Error('Target session messages count in backup is not 2, got: ' + (exportedSession.messages?.length));
  }}
  result.steps.backupExportVerification = {{
    sessionsCount: backupData.sessions.length,
    targetSessionId: exportedSession.id,
    targetMessagesCount: exportedSession.messages.length,
  }};

  const homeBtn2 = document.querySelector('#globalModal [data-home]');
  if (homeBtn2) homeBtn2.click();
  await sleep(200);
  settle();

  result.ok = true;
  return result;
}})()"""


def launch_browser_to_page(
    browser_exe: Path | str,
    make_profile_dir: Callable[[], Path],
    extra_args: Sequence[str],
    base_url: str,
    *,
    attempt_timeout: float = 15.0,
    attempts: int = 2,
    client_factory: Callable[[str], Any] | None = None,
) -> tuple[subprocess.Popen[Any], Any, Path, dict[str, Any]]:
    """Launches browser, finds its page target, and completes initial navigation (retrying with fresh profile)."""
    factory = make_cdp_client if client_factory is None else client_factory
    errors: list[str] = []
    last_exc: Exception | None = None

    for attempt in range(1, attempts + 1):
        proc: subprocess.Popen[Any] | None = None
        client: Any = None
        succeeded = False
        try:
            proc, cdp_port, profile_dir = launch_browser_with_devtools(
                browser_exe, make_profile_dir, extra_args, attempt_timeout=attempt_timeout
            )
            target = wait_for_page_target(cdp_port, timeout=attempt_timeout, proc=proc)
            client = factory(target["webSocketDebuggerUrl"])
            ready_state = wait_for_initial_navigation(client, base_url, timeout=attempt_timeout)
            succeeded = True
            return proc, client, profile_dir, ready_state
        except (TimeoutError, ConnectionError, OSError, RuntimeError) as exc:
            if isinstance(exc, RuntimeError) and "did not expose DevToolsActivePort" not in str(exc):
                raise
            if isinstance(exc, (ConnectionError, OSError)) and proc is not None and proc.poll() is not None:
                raise RuntimeError(f"Browser exited during initial navigation (exit code: {proc.poll()}): {exc}") from exc
            last_exc = exc
            errors.append(f"attempt {attempt}: {exc}")
        finally:
            if not succeeded:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
                if proc is not None:
                    stop_browser_process(proc)

    detail = f"after {attempts} attempts: {'; '.join(errors)}"
    if isinstance(last_exc, TimeoutError):
        raise TimeoutError(f"{last_exc} ({detail})") from last_exc
    raise RuntimeError(f"Browser failed to reach {base_url} ({detail})") from last_exc


def run_browser_ui_acceptance(
    base_url: str,
    scratch: Path,
    target_session_id: str,
    prompt_text: str,
    repair_audio_url: str,
    timeout: float = 40.0,
) -> dict[str, Any]:
    """Launches headless Chrome/Edge and runs browser UI inspection against restarted app."""
    browser_exe = find_browser()
    if not browser_exe:
        raise RuntimeError("No supported Chromium or Microsoft Edge browser found on host for --with-browser-ui.")

    scratch.mkdir(parents=True, exist_ok=True)
    created_profiles: list[Path] = []

    def make_profile_dir() -> Path:
        name = "ui_profile" if not created_profiles else f"ui_profile_{len(created_profiles) + 1}"
        profile = scratch / name
        profile.mkdir(parents=True, exist_ok=True)
        created_profiles.append(profile)
        return profile

    extra_args = [
        "--headless",
        "--no-sandbox",
        "--disable-gpu",
        "--no-first-run",
        "--disable-sync",
        "--no-proxy-server",
        "--disable-background-networking",
        "--disable-extensions",
        "--remote-debugging-port=0",
        "--remote-allow-origins=*",
    ]

    proc: subprocess.Popen[Any] | None = None
    client = None
    try:
        proc, client, _profile_dir, _ready = launch_browser_to_page(
            browser_exe,
            make_profile_dir,
            extra_args,
            base_url,
            attempt_timeout=min(15.0, timeout),
            attempts=2,
        )

        js_code = build_acceptance_script(target_session_id, prompt_text, repair_audio_url)
        eval_resp = client.send_command(
            "Runtime.evaluate",
            {"expression": js_code, "awaitPromise": True, "returnByValue": True},
            timeout=timeout,
        )

        if "exceptionDetails" in eval_resp:
            exc = eval_resp["exceptionDetails"]
            desc = exc.get("exception", {}).get("description") or exc.get("text", "Unknown exception")
            raise RuntimeError(f"Browser UI evaluation error: {desc}")

        val = eval_resp.get("result", {}).get("value")
        if not isinstance(val, dict) or not val.get("ok"):
            raise RuntimeError(f"Browser UI acceptance failed: {val}")

        return val
    except Exception as exc:
        if client is not None:
            try:
                shot = client.send_command("Page.captureScreenshot")
                if "data" in shot:
                    (scratch / "browser_ui_failure.png").write_bytes(base64.b64decode(shot["data"]))
            except Exception:
                pass
        (scratch / "browser_ui_error.log").write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
        raise
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        if proc is not None:
            stop_browser_process(proc, timeout=5.0)
        # Attempt non-blocking profile cleanup without recursive deletion of scratch root
        for profile in created_profiles:
            shutil.rmtree(profile, ignore_errors=True)
