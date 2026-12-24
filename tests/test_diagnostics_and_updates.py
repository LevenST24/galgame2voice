"""The doctor report, the log file, the health check and the update notice."""

import asyncio
from contextlib import closing
import errno
import io
import json
import logging
import logging.handlers
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

import galgame2voice
from galgame2voice import doctor
from galgame2voice.config import get_settings
from galgame2voice.main import create_app
from galgame2voice.routers import health, system
from galgame2voice.utils.logger import resolve_log_level, setup_logger

KEY = "sk-live-abcdefgh12345678"


@pytest.fixture
def app_folder(tmp_path, monkeypatch, isolate_test_database):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", "http://127.0.0.1:19880")
    monkeypatch.setattr(doctor, "find_ffmpeg", lambda: "ffmpeg")
    get_settings.cache_clear()
    return tmp_path


def engine_answers(monkeypatch, outcome):
    """Let the engine address answer with a status, a status for /control only, or not at all."""
    asked = []

    def handle(request):
        asked.append(str(request.url))
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome if request.url.path == "/control" else 404)

    monkeypatch.setattr(doctor, "create_async_client",
                        lambda **_kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    return asked


async def report():
    get_settings.cache_clear()
    return {check.name: check for check in await doctor.collect_checks()}


async def test_doctor_finds_nothing_wrong_with_a_working_install(app_folder, monkeypatch, isolate_test_database):
    for name in ("Aria", "Kuroneko"):
        (app_folder / "characters" / name).mkdir(parents=True)
        (app_folder / "characters" / name / "manifest.json").write_text("{}", encoding="utf-8")
    (app_folder / "characters" / "not_a_character").mkdir()
    monkeypatch.delenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL")
    monkeypatch.delenv("GPT_SOVITS_BASE_URL", raising=False)
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.execute("INSERT INTO settings (id, gpt_sovits_url) VALUES (1, 'http://127.0.0.1:19880') "
                     "ON CONFLICT(id) DO UPDATE SET gpt_sovits_url = excluded.gpt_sovits_url")
    asked = engine_answers(monkeypatch, 400)  # how api_v2 answers /control without a command
    checks = await report()
    assert doctor.summarize(list(checks.values())) == doctor.HEALTHY, checks
    assert "找到 2 个" in checks["角色包"].detail and isolate_test_database in checks["数据库"].detail
    assert asked == ["http://127.0.0.1:19880/control"], "the address saved in the settings"
    with closing(sqlite3.connect(isolate_test_database)) as conn:
        conn.executescript("DELETE FROM providers; PRAGMA journal_mode = DELETE;")
    checks = await report()
    assert checks["大模型服务"].status == checks["数据库"].status == doctor.WARN
    assert "设置中心" in checks["大模型服务"].hint and "journal_mode=DELETE" in checks["数据库"].detail


async def test_doctor_names_each_problem_and_what_to_do(app_folder, monkeypatch, isolate_test_database):
    (app_folder / "characters").write_text("a file is in the way", encoding="utf-8")
    monkeypatch.setattr(doctor, "find_ffmpeg", lambda: None)
    monkeypatch.setattr(doctor, "proxy_environment_is_usable", lambda: False)
    monkeypatch.setattr(doctor.sys, "version_info", (3, 9, 1))
    monkeypatch.setenv("GALGAME2VOICE_HOST", "0.0.0.0")
    for suffix in ("-wal", "-shm"):
        (app_folder / ".runtime-data" / f"galgame2voice.db{suffix}").unlink(missing_ok=True)
    with open(isolate_test_database, "wb") as damaged:
        damaged.write(b"this is definitely not a sqlite database" * 8)
    engine_answers(monkeypatch, httpx.ConnectError("refused"))
    checks = await report()
    for name, status, hint in (
        ("Python", doctor.FAIL, "uv sync"), ("角色包目录", doctor.FAIL, "写入权限"), ("数据库", doctor.FAIL, "备份恢复"),
        ("ffmpeg", doctor.WARN, "FFMPEG_PATH"), ("访问令牌", doctor.FAIL, "GALGAME2VOICE_AUTH_DISABLED=0"),
        ("代理环境变量", doctor.WARN, "[::1]"), ("角色包", doctor.WARN, "导入角色包"), ("GPT-SoVITS", doctor.WARN, ""),
    ):
        assert checks[name].status == status and hint in checks[name].hint, checks[name]
    assert "连接不上" in checks["GPT-SoVITS"].detail and checks["大模型服务"].status == doctor.SKIP
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(app_folder / "new.db"))
    engine_answers(monkeypatch, 404)
    checks = await report()
    assert checks["访问令牌"].status == doctor.OK and "还没有创建" in checks["数据库"].detail
    assert "HTTP 404" in checks["GPT-SoVITS"].detail
    monkeypatch.setenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", "127.0.0.1:9880")  # as many tutorials write it
    assert "http://" in (await report())["GPT-SoVITS"].hint


def test_doctor_command_prints_a_report_or_json(app_folder, monkeypatch, capsys):
    assert doctor.main(["--offline", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["overall"] == doctor.DEGRADED and len(printed["checks"]) > 8
    monkeypatch.setenv("GALGAME2VOICE_HOST", "0.0.0.0")
    get_settings.cache_clear()
    assert doctor.main(["--offline"]) == 1
    assert "总体结果：有错误" in capsys.readouterr().out


@pytest.fixture
def root_logger():
    root = logging.getLogger()
    level, handlers = root.level, root.handlers[:]
    yield root
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        if handler not in handlers:
            handler.close()
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)


class Disk(io.BytesIO):
    full = True

    def write(self, data):
        if self.full:
            raise OSError(errno.ENOSPC, "No space left on device")
        return len(data)


def test_log_file_hides_keys_and_a_full_disk_is_said_once(root_logger, tmp_path, capsys):
    setup_logger("INFO", logs_dir=tmp_path)
    log = logging.getLogger("galgame2voice.test")
    log.warning("Provider request failed: %s", RuntimeError(f"Incorrect API key provided: {KEY}"))
    text = (tmp_path / "galgame2voice.log").read_text(encoding="utf-8")
    assert "Provider request failed" in text and KEY not in text + capsys.readouterr().out
    handler = next(h for h in root_logger.handlers if isinstance(h, logging.handlers.RotatingFileHandler))
    handler.stream.close()
    disk = Disk()
    handler.stream = io.TextIOWrapper(io.BufferedWriter(disk), encoding="utf-8")
    for _ in range(3):
        log.warning("Provider request failed: %s", KEY)
    err = capsys.readouterr().err
    assert err.count("没能写入日志文件") == 1 and "磁盘空间不足" in err
    assert "Traceback" not in err and KEY not in err
    disk.full = False


def test_log_level_setting_forgives_spelling(root_logger, capsys):
    for value, level in (("debug", logging.DEBUG), (" WARN\n", logging.WARNING), ("10", logging.DEBUG)):
        assert resolve_log_level(value)[0] == level
    setup_logger(log_level="verbose", log_to_file=False)
    assert root_logger.level == logging.INFO and "不是可用的日志级别" in capsys.readouterr().out


@pytest.fixture
async def api():
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        yield client


async def test_health_is_open_and_the_status_page_needs_the_token(api, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "test_console_token")
    health = await api.get("/api/health")
    assert health.status_code == 200 and health.json()["status"] == "ok" and health.json()["app"] == "galgame2voice"
    assert "<html" in (await api.get("/")).text.lower()
    for path in ("/api/system/status", "/api/system/engine-status", "/api/system/sovits-directory", "/api/config"):
        assert (await api.get(path)).status_code == 401
        assert (await api.get(path, headers={"Authorization": "Bearer wrong"})).status_code == 401
        for sent in ({"Authorization": "Bearer test_console_token"}, {"X-Console-Token": "test_console_token"}):
            assert (await api.get(path, headers=sent)).status_code == 200
    assert (await api.get("/audio/line.wav")).status_code == 401 and (await api.get("/docs")).status_code == 404
    assert (await api.post("/api/system/restart_sovits")).status_code == 401


@pytest.mark.parametrize("steps", range(4))
async def test_status_ends_even_when_its_disconnect_check_swallows_the_cancel(monkeypatch, steps):
    async def collect(_request, _owner):
        for _ in range(steps):
            await asyncio.sleep(0)
        return "status"

    async def receive():
        await asyncio.Event().wait()

    monkeypatch.setattr(health, "_collect_system_status", collect)
    app = SimpleNamespace(state=SimpleNamespace(telemetry_jobs=object()))
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "app": app}, receive)
    status = asyncio.create_task(health.system_status(request))
    done, _ = await asyncio.wait({status}, timeout=2)
    if not done:  # let the stuck watcher go, so that a failure does not hang the whole run
        for task in asyncio.all_tasks() - {asyncio.current_task(), status}:
            task.cancel()
        await asyncio.wait({status}, timeout=2)
    assert done and status.result() == "status"


RELEASES = "https://github.com/LevenST24/galgame2voice/releases"


def newest(tag, url=f"{RELEASES}/tag/new"):
    return httpx.Response(200, json={"tag_name": tag, "html_url": url, "published_at": "2026-11-10T08:00:00Z"})


@pytest.mark.parametrize(("answer", "expected"), [
    (newest("v99.0.0"), {"latest_version": "99.0.0", "has_update": True, "release_url": f"{RELEASES}/tag/new"}),
    (newest("v99.0.0", "https://elsewhere.example/x"), {"has_update": True, "release_url": RELEASES}),
    (newest(f"v{galgame2voice.__version__}"), {"has_update": False, "error": None}),
    (newest("v0.0.1"), {"latest_version": "0.0.1", "has_update": False}),
    (httpx.ConnectTimeout("timed out"), {"error": "无法连接 GitHub Releases，请检查网络或直接前往下载页查看。"}),
    (httpx.Response(403), {"error": "GitHub 接口请求受限，请稍后再试或直接前往下载页查看。"}),
    (httpx.Response(502, text="<html>Bad Gateway</html>"), {"latest_version": None, "has_update": False}),
    (httpx.Response(200, json=[]), {"error": "暂时无法获取 GitHub Releases 版本信息，请直接前往下载页查看。"}),
], ids=["newer", "foreign-link", "same", "older", "offline", "rate-limited", "html", "not-a-release"])
async def test_update_check(api, monkeypatch, answer, expected):
    asked = []

    def handle(request):
        asked.append(request.url.host)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(system, "create_async_client",
                        lambda **_kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    offline = (await api.get("/api/system/version")).json()
    assert offline["current_version"] == galgame2voice.__version__ and asked == []
    response = await api.get("/api/system/version?check_remote=true")
    assert response.status_code == 200 and asked == ["api.github.com"]
    assert {name: response.json()[name] for name in expected} == expected
