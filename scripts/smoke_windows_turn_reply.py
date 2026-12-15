"""Out-of-band business integration driver for frozen Galgame2Voice portable package.

Exercises end-to-end conversation turn-reply linkage and single-line voice regeneration
against the pristine packaged Galgame2Voice.exe distribution without modifying core code.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.smoke_turn_reply_helpers import (  # noqa: E402
    CaseInsensitiveDict,  # noqa: F401
    create_synthetic_fixtures,
    read_sse_bounded,
    request_http,
    reserve_port,
    safe_extract_zip,
    stop_process,
    verify_port_released,
    verify_sha256,
    verify_sqlite_turn_cardinality,
    wait_for_health,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify business turn-reply link & voice repair against frozen Galgame2Voice portable package.",
        add_help=True,
    )
    parser.add_argument("--archive", required=True, type=Path, help="Pristine Galgame2Voice portable release zip.")
    parser.add_argument("--expected-sha", required=True, type=str, help="Expected SHA256 checksum of the archive.")
    parser.add_argument("--scratch", required=True, type=Path, help="Dedicated scratch directory for test isolation.")
    parser.add_argument(
        "--standins-script",
        default=Path(__file__).resolve().with_name("dev_standins.py"),
        type=Path,
        help="Path to scripts/dev_standins.py (default: sibling dev_standins.py).",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        type=str,
        help="Python interpreter (default: sys.executable).",
    )
    parser.add_argument(
        "--with-browser-ui",
        action="store_true",
        default=False,
        help="Execute real headless browser UI acceptance against restarted App 2 before exit.",
    )
    return parser.parse_args(argv)


def validate_scratch_path(raw_scratch: Path) -> Path:
    curr = raw_scratch
    for p in [curr, *curr.parents]:
        if p.exists() and (p.is_symlink() or getattr(p, "is_junction", lambda: False)()):
            raise ValueError(f"Scratch path component {p} is a symlink/junction")
    resolved = raw_scratch.resolve()
    if resolved == resolved.parent:
        raise ValueError(f"Scratch path {resolved} cannot be filesystem root")
    if resolved.exists():
        if not resolved.is_dir():
            raise ValueError(f"Scratch path {resolved} exists and is not a directory")
        if any(resolved.iterdir()):
            raise ValueError(f"Scratch directory {resolved} exists and is not empty")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def run(argv: list[str] | None = None) -> int:
    t_start = time.monotonic()
    total_deadline = t_start + 180.0
    work_deadline = t_start + 160.0

    args = parse_args(argv)
    scratch = validate_scratch_path(args.scratch)

    archive = args.archive.resolve()
    standins_script = args.standins_script.resolve()
    if not archive.is_file():
        raise FileNotFoundError(f"Archive not found: {archive}")
    if not standins_script.is_file():
        raise FileNotFoundError(f"Standins script not found: {standins_script}")

    llm_port, tts_port, app_port = reserve_port(), reserve_port(), reserve_port()
    app_base = f"http://127.0.0.1:{app_port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    standins_proc, app_proc1, app_proc2 = None, None, None
    standins_f, app1_f, app2_f = None, None, None
    res_path = scratch / "result.json"

    evidence: dict = {
        "passed": False,
        "archive": str(archive),
        "expected_sha": args.expected_sha,
        "ports": {"app": app_port, "llm": llm_port, "tts": tts_port},
    }
    main_error: str | None = None
    cleanup_errors: list[str] = []
    pid1, ret1, pid2, ret2 = None, None, None, None
    ret_standin = None

    def check_work_budget(step_name: str) -> float:
        rem = work_deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Work budget (160s) exceeded before {step_name}")
        return rem

    try:
        check_work_budget("sha256")
        act_sha = verify_sha256(archive, args.expected_sha)
        evidence["archive_sha256"] = act_sha

        check_work_budget("safe_extract")
        app_root = safe_extract_zip(archive, scratch / "install")
        create_synthetic_fixtures(app_root)

        with zipfile.ZipFile(archive, "r") as z:
            namelist = set(z.namelist())
            if "Galgame2Voice/galgame2voice/static/index.html" in namelist:
                index_zip_path = "Galgame2Voice/galgame2voice/static/index.html"
                zip_static_prefix = "Galgame2Voice/galgame2voice/static"
            elif "Galgame2Voice/static/index.html" in namelist:
                index_zip_path = "Galgame2Voice/static/index.html"
                zip_static_prefix = "Galgame2Voice/static"
            else:
                raise FileNotFoundError("Could not find static/index.html in zip archive")

            exp_index = z.read(index_zip_path)
            m_js = re.search(r'src="(/static/assets/[^\"]+\.js)"', exp_index.decode("utf-8"))
            m_css = re.search(r'href="(/static/assets/[^\"]+\.css)"', exp_index.decode("utf-8"))
            if not m_js or not m_css:
                raise RuntimeError("Could not find JS/CSS asset links in static/index.html")
            js_url_path, css_url_path = m_js.group(1), m_css.group(1)
            js_subpath = js_url_path[len("/static/"):].lstrip("/")
            css_subpath = css_url_path[len("/static/"):].lstrip("/")
            exp_js = z.read(f"{zip_static_prefix}/{js_subpath}")
            exp_css = z.read(f"{zip_static_prefix}/{css_subpath}")
            evidence["static_hashes"] = {
                "index_html": hashlib.sha256(exp_index).hexdigest(),
                "js": hashlib.sha256(exp_js).hexdigest(),
                "css": hashlib.sha256(exp_css).hexdigest(),
            }

        check_work_budget("standins_start")
        standins_f = (scratch / "standins.log").open("wb")
        standins_cmd = [
            args.python, str(standins_script),
            "--llm-port", str(llm_port), "--tts-port", str(tts_port),
            "--llm-format", "lines", "--seed", "1", "--first-token-ms", "100",
            "--tokens-per-sec", "10", "--tts-base-ms", "5000", "--tts-latency-factor", "0",
        ]
        standins_proc = subprocess.Popen(
            standins_cmd, stdout=standins_f, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        wait_for_health(opener, f"http://127.0.0.1:{tts_port}/health", standins_proc, timeout=min(15.0, check_work_budget("standins_health")))
        evidence["standins_pid"] = standins_proc.pid

        env = {
            k: v for k, v in os.environ.items()
            if k.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "PROGRAMDATA", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}
        }
        env.update({
            "PATH": str(Path(os.environ.get("SystemRoot", "C:\\Windows")) / "System32"),
            "TEMP": str(scratch), "TMP": str(scratch),
            "GALGAME2VOICE_AUTH_DISABLED": "1",
            "GALGAME2VOICE_GPT_SOVITS_BASE_URL": f"http://127.0.0.1:{tts_port}",
        })
        for bad_key in ["GALGAME2VOICE_PROJECT_ROOT", "GALGAME2VOICE_DB_PATH", "DB_PATH"]:
            env.pop(bad_key, None)

        check_work_budget("app1_start")
        executable = app_root / "Galgame2Voice.exe"
        app1_f = (scratch / "app1.log").open("wb")
        app_cmd = [str(executable), "--no-engine", "--no-browser", "--host", "127.0.0.1", "--port", str(app_port)]
        app_proc1 = subprocess.Popen(
            app_cmd, cwd=str(app_root), env=env, stdout=app1_f, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        wait_for_health(opener, f"{app_base}/api/health", app_proc1, timeout=min(15.0, check_work_budget("app1_health")))
        pid1 = app_proc1.pid
        evidence["pid1"] = pid1

        # Static assets exact byte comparison
        check_work_budget("static_check")
        st_i, h_i, b_i = request_http(opener, "GET", f"{app_base}/", timeout=min(5.0, check_work_budget("get_index")))
        st_j, h_j, b_j = request_http(opener, "GET", f"{app_base}{js_url_path}", timeout=min(5.0, check_work_budget("get_js")))
        st_c, h_c, b_c = request_http(opener, "GET", f"{app_base}{css_url_path}", timeout=min(5.0, check_work_budget("get_css")))

        evidence["static_verification"] = {
            "index_html": {
                "status": st_i,
                "content_type": h_i.get("Content-Type"),
                "actual_length": len(b_i),
                "expected_length": len(exp_index),
                "actual_sha256": hashlib.sha256(b_i).hexdigest(),
                "expected_sha256": hashlib.sha256(exp_index).hexdigest(),
            },
            "js": {
                "url": js_url_path,
                "status": st_j,
                "content_type": h_j.get("Content-Type"),
                "actual_length": len(b_j),
                "expected_length": len(exp_js),
                "actual_sha256": hashlib.sha256(b_j).hexdigest(),
                "expected_sha256": hashlib.sha256(exp_js).hexdigest(),
            },
            "css": {
                "url": css_url_path,
                "status": st_c,
                "content_type": h_c.get("Content-Type"),
                "actual_length": len(b_c),
                "expected_length": len(exp_css),
                "actual_sha256": hashlib.sha256(b_c).hexdigest(),
                "expected_sha256": hashlib.sha256(exp_css).hexdigest(),
            },
        }

        assert st_i == 200, f"Index HTML status expected 200, got {st_i}"
        assert b_i == exp_index, f"Index HTML byte mismatch: act_len={len(b_i)}, exp_len={len(exp_index)}"

        assert st_j == 200, f"Static JS status expected 200, got {st_j}"
        assert b_j == exp_js, f"Static JS byte mismatch: act_len={len(b_j)}, exp_len={len(exp_js)}"
        ct_js = (h_j.get("Content-Type") or "").lower()
        assert "javascript" in ct_js, f"Static JS MIME expected 'javascript', got {ct_js!r}"

        assert st_c == 200, f"Static CSS status expected 200, got {st_c}"
        assert b_c == exp_css, f"Static CSS byte mismatch: act_len={len(b_c)}, exp_len={len(exp_css)}"
        ct_css = (h_c.get("Content-Type") or "").lower()
        assert "css" in ct_css, f"Static CSS MIME expected 'css', got {ct_css!r}"

        # Config & Provider & Voice setup
        check_work_budget("config_setup")
        cfg1 = json.loads(request_http(opener, "POST", f"{app_base}/api/config",
            data={"settings": {"allow_private_llm_endpoints": True, "gpt_sovits_url": f"http://127.0.0.1:{tts_port}"}},
            headers={"Origin": app_base}, timeout=min(5.0, check_work_budget("cfg1")))[2].decode("utf-8"))
        assert cfg1.get("status") == "success"

        prov = json.loads(request_http(opener, "PUT", f"{app_base}/api/providers/openai",
            data={"name": "Synthetic standin", "api_base_url": f"http://127.0.0.1:{llm_port}/v1", "api_key": "standin", "chat_model": "standin"},
            headers={"Origin": app_base}, timeout=min(5.0, check_work_budget("prov")))[2].decode("utf-8"))
        assert prov.get("status") in ("success", "created")

        cfg2 = json.loads(request_http(opener, "POST", f"{app_base}/api/config",
            data={"settings": {"active_provider_id": "openai"}}, headers={"Origin": app_base},
            timeout=min(5.0, check_work_budget("cfg2")))[2].decode("utf-8"))
        assert cfg2.get("status") == "success"

        prof = json.loads(request_http(opener, "POST", f"{app_base}/api/voice/profiles",
            data={
                "name": "合成验收角色", "gpt_weights_path": "synthetic/gpt.ckpt",
                "sovits_weights_path": "synthetic/sovits.pth", "ref_audio_path": "synthetic/ref.wav",
                "prompt_text": "こんにちは。", "refer_language": "ja", "text_lang": "ja", "system_prompt": "合成验收角色。",
            }, headers={"Origin": app_base}, timeout=min(5.0, check_work_budget("prof")))[2].decode("utf-8"))
        profile_id = int(prof.get("id", 0))
        assert profile_id > 0
        evidence["profile_id"] = profile_id

        sw = json.loads(request_http(opener, "POST", f"{app_base}/api/voice/switch",
            data={"profile_id": profile_id, "force": True}, headers={"Origin": app_base},
            timeout=min(5.0, check_work_budget("switch")))[2].decode("utf-8"))
        assert sw.get("status") == "switched"

        sess = json.loads(request_http(opener, "POST", f"{app_base}/api/chat/sessions",
            data={"id": "portable_turn_reply", "title": "合成中断验收", "voice_profile_id": profile_id, "settings": {"voiceProfileId": profile_id}},
            headers={"Origin": app_base}, timeout=min(5.0, check_work_budget("sess")))[2].decode("utf-8"))
        assert sess.get("status") == "ok", f"Expected status 'ok', got {sess}"
        s_obj = sess.get("session") or {}
        assert s_obj.get("id") == "portable_turn_reply", f"Expected session.id 'portable_turn_reply', got {s_obj}"
        assert s_obj.get("voice_profile_id") == profile_id, f"Expected voice_profile_id {profile_id}, got {s_obj}"

        # SSE Stream
        synth_prompt = "合成验收提问"
        sse_budget = min(45.0, check_work_budget("sse_stream"))
        u_id, l_idx, ja_text, emotion, done_seen, events, first_line_t, close_t = read_sse_bounded(
            "127.0.0.1", app_port, "/api/chat/stream",
            payload={
                "prompt": synth_prompt, "session_id": "portable_turn_reply",
                "reply_format": "lines", "provider_id": "openai",
                "voice_profile_id": profile_id, "character_name": "合成验收角色",
            },
            app_base=app_base, sse_timeout=sse_budget,
        )
        assert not done_seen, "done event was received unexpectedly before stream close"
        evidence.update({
            "user_message_id": u_id, "line_index": l_idx, "ja_text": ja_text,
            "emotion": emotion, "sse_done_seen": done_seen, "sse_events": events,
            "sse_first_line_time": first_line_t, "sse_close_time": close_t,
        })

        # Bounded turn-reply query
        lookup_budget = min(15.0, check_work_budget("turn_reply_lookup"))
        lookup_end, assistant_id, turn_hist = time.monotonic() + lookup_budget, None, []
        while time.monotonic() < lookup_end:
            rem_req = min(3.0, max(0.5, lookup_end - time.monotonic()))
            st, _, b = request_http(opener, "GET", f"{app_base}/api/chat/turn-reply?session_id=portable_turn_reply&user_message_id={u_id}",
                                    headers={"Origin": app_base}, timeout=rem_req)
            assert st == 200
            td = json.loads(b.decode("utf-8"))
            turn_hist.append(td)
            assert td.get("session_id") == "portable_turn_reply" and td.get("user_message_id") == u_id
            if td.get("status") == "ready":
                assistant_id = int(td.get("message_id", 0))
                break
            time.sleep(0.2)
        if not assistant_id or assistant_id <= 0:
            raise TimeoutError(f"Assistant turn-reply did not become ready (history: {turn_hist})")
        evidence.update({"assistant_message_id": assistant_id, "turn_lookup_history": turn_hist})

        # Single regenerate-line repair
        check_work_budget("regenerate_line")
        regen_st, _, regen_b = request_http(
            opener, "POST", f"{app_base}/api/voice/regenerate-line",
            data={
                "session_id": "portable_turn_reply", "message_id": assistant_id, "line_index": l_idx,
                "text": ja_text, "voice_profile_id": profile_id, "emotion": emotion, "ai_adaptive_voice": False,
            },
            headers={"Origin": app_base}, timeout=min(30.0, check_work_budget("regen_req")),
        )
        assert regen_st == 200, f"regenerate-line failed: {regen_b!r}"
        regen_d = json.loads(regen_b.decode("utf-8"))
        assert regen_d.get("persisted") is True and regen_d.get("session_id") == "portable_turn_reply"
        assert regen_d.get("message_id") == assistant_id and regen_d.get("line_index") == l_idx
        assert regen_d.get("voice_profile_id") == profile_id
        repair_audio_url = regen_d["audio"]["chunks"][0]["audio_url"]
        assert repair_audio_url
        evidence.update({
            "regenerate_line_request_count": 1,
            "regenerate_line_response": regen_d,
            "repair_audio_url": repair_audio_url,
        })

        # Stop app 1 cleanly
        check_work_budget("stop_app1")
        app1_deadline = time.monotonic() + min(10.0, check_work_budget("wait_app1"))
        ret1 = stop_process(app_proc1, deadline=app1_deadline)
        if app_proc1.poll() is None:
            raise RuntimeError(f"app_proc1 (PID {pid1}) did not exit cleanly")
        evidence["ret1"] = ret1

        # Start app 2 with same port and database
        check_work_budget("app2_start")
        app2_f = (scratch / "app2.log").open("wb")
        app_proc2 = subprocess.Popen(
            app_cmd, cwd=str(app_root), env=env, stdout=app2_f, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        wait_for_health(opener, f"{app_base}/api/health", app_proc2, timeout=min(15.0, check_work_budget("app2_health")))
        pid2 = app_proc2.pid
        assert pid2 != pid1, f"Expected new PID on restart, got {pid2}"
        evidence["pid2"] = pid2

        # Verify history & repair audio
        check_work_budget("history_check")
        h_st, _, h_b = request_http(opener, "GET", f"{app_base}/api/chat/history?session_id=portable_turn_reply&limit=100",
                                    headers={"Origin": app_base}, timeout=min(5.0, check_work_budget("get_history")))
        assert h_st == 200
        h_msgs = [m for m in json.loads(h_b.decode("utf-8")).get("messages", []) if m.get("id") == assistant_id]
        assert len(h_msgs) == 1
        m_line = next((it for it in (h_msgs[0].get("lines") or []) if it.get("index") == l_idx), None)
        assert m_line is not None and m_line.get("ja") == ja_text
        assert m_line["audio"]["chunks"][0]["audio_url"] == repair_audio_url

        check_work_budget("audio_fetch")
        au_st, _, au_b = request_http(opener, "GET", f"{app_base}{repair_audio_url}", timeout=min(10.0, check_work_budget("get_audio")))
        assert au_st == 200 and len(au_b) >= 12 and au_b[0:4] == b"RIFF" and au_b[8:12] == b"WAVE"
        evidence["audio_verification"] = {"status": au_st, "size": len(au_b), "riff": "RIFF", "wave": "WAVE"}

        # SQLite direct read-only verification
        check_work_budget("sqlite_check")
        db_path = app_root / "data" / "galgame2voice.db"
        evidence["sqlite_verification"] = verify_sqlite_turn_cardinality(
            db_path=db_path,
            session_id="portable_turn_reply",
            u_id=u_id,
            assistant_id=assistant_id,
            l_idx=l_idx,
            repair_audio_url=repair_audio_url,
        )

        if getattr(args, "with_browser_ui", False):
            check_work_budget("browser_ui_acceptance")
            try:
                from scripts.smoke_windows_ui import run_browser_ui_acceptance
            except ModuleNotFoundError:
                from smoke_windows_ui import run_browser_ui_acceptance

            ui_budget = min(40.0, check_work_budget("browser_ui_run"))
            ui_evidence = run_browser_ui_acceptance(
                base_url=app_base,
                scratch=scratch / "browser_ui",
                target_session_id="portable_turn_reply",
                prompt_text=synth_prompt,
                repair_audio_url=repair_audio_url,
                timeout=ui_budget,
            )
            evidence["browser_ui_verification"] = ui_evidence

            # Post-UI assertions: verify database cardinality and upstream generation state
            # were not mutated by browser initialization, metadata sync, or page navigation.
            check_work_budget("browser_ui_post_check")
            evidence["browser_ui_post_sqlite"] = verify_sqlite_turn_cardinality(
                db_path=db_path,
                session_id="portable_turn_reply",
                u_id=u_id,
                assistant_id=assistant_id,
                l_idx=l_idx,
                repair_audio_url=repair_audio_url,
            )
            post_st, _, post_b = request_http(
                opener,
                "GET",
                f"{app_base}/api/chat/history?session_id=portable_turn_reply&limit=100",
                headers={"Origin": app_base},
                timeout=min(5.0, check_work_budget("post_get_history")),
            )
            assert post_st == 200, f"Expected 200 on post-UI history check, got {post_st}"
            post_msgs = json.loads(post_b.decode("utf-8")).get("messages", [])
            assert len(post_msgs) == 2, f"Expected exactly 2 history messages post-UI, got {len(post_msgs)}"
            assert post_msgs[0].get("id") == u_id and post_msgs[1].get("id") == assistant_id

    except Exception as exc:
        main_error = f"{type(exc).__name__}: {exc}"
    finally:
        # Resource cleanup strictly bounded by remaining time until total_deadline (180s)
        for p_name, proc in [("app_proc2", app_proc2), ("app_proc1", app_proc1), ("standins_proc", standins_proc)]:
            if proc is not None:
                try:
                    ec = stop_process(proc, deadline=total_deadline)
                    if p_name == "app_proc2":
                        ret2 = ec
                    elif p_name == "app_proc1" and ret1 is None:
                        ret1 = ec
                    elif p_name == "standins_proc":
                        ret_standin = ec
                    if proc.poll() is None:
                        cleanup_errors.append(f"{p_name} did not exit after cleanup attempt")
                except Exception as ce:
                    cleanup_errors.append(f"Failed stopping {p_name}: {ce}")

        evidence.update({"ret1": ret1, "ret2": ret2, "ret_standin": ret_standin})

        for fname, fhandle in [("standins_log", standins_f), ("app1_log", app1_f), ("app2_log", app2_f)]:
            if fhandle and not fhandle.closed:
                try:
                    fhandle.close()
                except Exception as fe:
                    cleanup_errors.append(f"Failed closing {fname}: {fe}")

        rebind_results = {}
        for p_name, port in [("app", app_port), ("llm", llm_port), ("tts", tts_port)]:
            try:
                rebind_res = verify_port_released(port, deadline=total_deadline)
                rebind_results[p_name] = rebind_res
            except Exception as pe:
                cleanup_errors.append(f"Port {port} ({p_name}) rebind check failed: {pe}")
                rebind_results[p_name] = f"error: {pe}"
        evidence["port_rebind_results"] = rebind_results

        if cleanup_errors:
            evidence["cleanup_errors"] = cleanup_errors
        if main_error:
            evidence["main_error"] = main_error

    all_passed = (main_error is None) and (len(cleanup_errors) == 0)
    evidence["passed"] = all_passed
    try:
        res_path.write_text(json.dumps(evidence, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as we:
        cleanup_errors.append(f"Failed to write result.json: {we}")
        all_passed = False

    if not all_passed:
        err_msg = f"Driver failed. Main error: {main_error}; Cleanup errors: {cleanup_errors}"
        print(f"FAIL: {err_msg}", file=sys.stderr)
        return 1

    print(f"PASS: Out-of-band business driver completed successfully. Results saved in {res_path}")
    return 0


if __name__ == "__main__":
    sys.exit(run())
