"""Tests for `galgame2voice doctor`: each finding is classified (OK/WARN/FAIL/SKIP) and aggregated
into a stable verdict, without a live GPT-SoVITS server, Telegram token or populated database."""

import json
import sqlite3

import httpx
import pytest

from galgame2voice import doctor
from galgame2voice.config import get_settings
from galgame2voice.services.sovits_endpoint import (
    _read_db_sovits_url_sync,
    resolve_effective_sovits_endpoint,
    resolve_effective_sovits_endpoint_sync,
)


def _settings_from_env(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return get_settings()


def _use_db(monkeypatch, db_path):
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_path))
    monkeypatch.setenv("GALGAME_DB_PATH", str(db_path))


def _make_wal_settings_db(db_path, sovits_url):
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, gpt_sovits_url TEXT);")
        conn.execute("INSERT INTO settings (id, gpt_sovits_url) VALUES (1, ?);", (sovits_url,))
        conn.commit()


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def project_root(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    return tmp_path


class _FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


class _FakeClient:
    """Stands in for httpx.AsyncClient so no socket is ever opened."""

    def __init__(self, status_code=None, error=None):
        self._status_code = status_code
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, url):
        if self._error is not None:
            raise self._error
        return _FakeResponse(self._status_code)


@pytest.mark.parametrize(
    ("statuses", "verdict"),
    [
        ((doctor.OK, doctor.SKIP), doctor.HEALTHY),
        ((doctor.OK, doctor.WARN), doctor.DEGRADED),
        ((doctor.WARN, doctor.FAIL), doctor.FAILED),
    ],
)
def test_summarize(statuses, verdict):
    assert doctor.summarize([doctor.Check(str(i), s, "detail") for i, s in enumerate(statuses)]) == verdict


@pytest.mark.parametrize(
    "status,expected",
    [(doctor.OK, 0), (doctor.SKIP, 0), (doctor.WARN, 0), (doctor.FAIL, 1)],
)
def test_exit_code_only_fails_on_fail(status, expected):
    assert doctor.exit_code([doctor.Check("a", status, "detail")]) == expected


def test_render_includes_status_detail_hint_and_overall():
    text = doctor.render([doctor.Check("Thing", doctor.WARN, "not great", hint="do this")])
    assert "[注意]" in text
    assert "Thing：not great" in text
    assert "-> do this" in text
    assert text.rstrip().endswith("总体结果：能运行，但有需要注意的项（DEGRADED）")


def test_check_runtime_passes_on_this_interpreter():
    (check,) = doctor.check_runtime()
    assert check.status == doctor.OK
    assert "需要 >= 3.10" in check.detail


def test_check_directories_reports_every_directory_writable(project_root):
    assert [check.status for check in doctor.check_directories(get_settings())] == [doctor.OK] * 4
    assert not list(project_root.rglob(".doctor_probe_*"))  # the writability probe is cleaned up


def test_check_directories_create_failure_hint_omits_nonexistent_env_var(project_root):
    (project_root / "characters").write_text("occupied", encoding="utf-8")
    check = {c.name: c for c in doctor.check_directories(get_settings())}["角色包目录"]
    assert check.status == doctor.FAIL
    assert "无法创建" in check.detail
    assert "GALGAME2VOICE_DATA_DIR" not in check.hint
    assert "写入权限" in check.hint


def test_check_database_warns_before_first_start(tmp_path, monkeypatch):
    _use_db(monkeypatch, tmp_path / "missing.db")
    (check,) = doctor.check_database(get_settings())
    assert check.status == doctor.WARN
    assert "还没有创建" in check.detail


def test_check_database_recognises_a_wal_database(tmp_path, monkeypatch):
    db_path = tmp_path / "wal.db"
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA journal_mode = WAL;")
    connection.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY);")
    connection.commit()
    connection.close()
    _use_db(monkeypatch, db_path)
    (check,) = doctor.check_database(get_settings())
    assert check.status == doctor.OK
    assert "已启用 WAL" in check.detail


def test_check_database_reports_the_env_overridden_path(tmp_path, monkeypatch):
    db_path = tmp_path / "custom.db"
    sqlite3.connect(db_path).close()
    _use_db(monkeypatch, db_path)
    (check,) = doctor.check_database(get_settings())
    assert str(db_path) in check.detail


def test_check_database_flags_a_corrupt_file(tmp_path, monkeypatch):
    db_path = tmp_path / "corrupt.db"
    db_path.write_bytes(b"this is definitely not a sqlite database" * 8)
    _use_db(monkeypatch, db_path)
    (check,) = doctor.check_database(get_settings())
    assert check.status == doctor.FAIL


@pytest.mark.parametrize(
    "sub_dir,stray_prefix",
    [("dir#1%20test", "dir"), ("Gal#1", "Gal"), ("100%20Complete", None)],
)
async def test_check_database_and_endpoint_with_special_chars_in_path(tmp_path, monkeypatch, sub_dir, stray_prefix):
    """Paths containing '#' or '%' must not truncate the URI or create ghost files."""
    special_dir = tmp_path / sub_dir
    special_dir.mkdir(parents=True, exist_ok=True)
    db_path = special_dir / "galgame2voice.db"
    _make_wal_settings_db(db_path, "http://127.0.0.1:9882")
    _use_db(monkeypatch, db_path)
    monkeypatch.delenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", raising=False)
    monkeypatch.delenv("GPT_SOVITS_BASE_URL", raising=False)
    get_settings.cache_clear()

    db_url = _read_db_sovits_url_sync(str(db_path))
    endpoint_sync = resolve_effective_sovits_endpoint_sync()
    if stray_prefix:
        assert not (tmp_path / stray_prefix).exists(), f"Stray file was created at {tmp_path / stray_prefix}"
    assert db_url == "http://127.0.0.1:9882"
    assert (endpoint_sync.base_url, endpoint_sync.source) == ("http://127.0.0.1:9882", "db")
    endpoint_async = await resolve_effective_sovits_endpoint()
    assert (endpoint_async.base_url, endpoint_async.source) == ("http://127.0.0.1:9882", "db")
    (check,) = doctor.check_database(get_settings())
    assert check.status == doctor.OK
    assert "已启用 WAL" in check.detail
    if stray_prefix:
        assert not (tmp_path / stray_prefix).exists(), f"Stray file was created by doctor at {tmp_path / stray_prefix}"


async def test_project_root_with_special_chars_resolves_endpoint_and_doctor(tmp_path, monkeypatch):
    project_root = tmp_path / "Gal#1%20Suite" / "app"
    (project_root / "data").mkdir(parents=True, exist_ok=True)
    _make_wal_settings_db(project_root / "data" / "galgame2voice.db", "http://127.0.0.1:9884")
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(project_root))
    for var in ("GALGAME2VOICE_DB_PATH", "GALGAME_DB_PATH", "DATA_DIR_NAME",
                "GALGAME2VOICE_GPT_SOVITS_BASE_URL", "GPT_SOVITS_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()

    endpoint = resolve_effective_sovits_endpoint_sync()
    assert (endpoint.base_url, endpoint.source) == ("http://127.0.0.1:9884", "db")
    (check,) = doctor.check_database(get_settings())
    assert check.status == doctor.OK
    assert "已启用 WAL" in check.detail
    assert not (tmp_path / "Gal").exists(), f"Stray file was created at {tmp_path / 'Gal'}"


def test_check_ffmpeg_warns_when_missing(monkeypatch):
    monkeypatch.setattr(doctor, "find_ffmpeg", lambda *a, **k: None)
    (check,) = doctor.check_ffmpeg()
    assert check.status == doctor.WARN
    assert check.hint


def test_check_ffmpeg_reports_the_resolved_path(monkeypatch):
    monkeypatch.setattr(doctor, "find_ffmpeg", lambda *a, **k: r"C:\tools\ffmpeg.exe")
    (check,) = doctor.check_ffmpeg()
    assert check.status == doctor.OK
    assert r"C:\tools\ffmpeg.exe" in check.detail


@pytest.mark.parametrize(
    ("host", "auth_disabled", "status", "field", "needle"),
    [
        ("127.0.0.1", "1", doctor.OK, "detail", "只在本机"),
        ("0.0.0.0", "1", doctor.FAIL, "hint", "拒绝启动"),
        ("0.0.0.0", "0", doctor.OK, "detail", "已开启"),
    ],
)
def test_bind_check(monkeypatch, host, auth_disabled, status, field, needle):
    settings = _settings_from_env(monkeypatch, GALGAME2VOICE_HOST=host, GALGAME2VOICE_AUTH_DISABLED=auth_disabled)
    (check,) = doctor.check_bind_and_auth(settings)
    assert check.status == status
    assert needle in getattr(check, field)


def test_proxy_check(monkeypatch):
    monkeypatch.setattr(doctor, "proxy_environment_is_usable", lambda: True)
    (check,) = doctor.check_proxy_environment()
    assert check.status == doctor.OK
    monkeypatch.setattr(doctor, "proxy_environment_is_usable", lambda: False)
    (check,) = doctor.check_proxy_environment()
    assert check.status == doctor.WARN
    assert "[::1]" in check.hint


def test_check_characters_counts_packages_by_manifest(project_root):
    root = project_root / "characters"
    for name in ("Aria", "Kuroneko"):
        (root / name).mkdir(parents=True)
        (root / name / "manifest.json").write_text("{}", encoding="utf-8")
    (root / "not_a_character").mkdir()
    (check,) = doctor.check_characters(get_settings())
    assert check.status == doctor.OK
    assert "找到 2 个" in check.detail
    assert "not_a_character" not in check.detail


def test_check_characters_warns_when_none_installed(project_root):
    (project_root / "characters").mkdir()
    (check,) = doctor.check_characters(get_settings())
    assert check.status == doctor.WARN


def test_check_providers_skip_and_warn():
    (check,) = doctor.check_providers(None)
    assert check.status == doctor.SKIP
    (check,) = doctor.check_providers([])
    assert check.status == doctor.WARN
    assert "还没有配置" in check.detail


async def test_sovits_probe_offline_and_bad_scheme():
    (check,) = await doctor.check_gpt_sovits("http://127.0.0.1:9880", offline=True)
    assert check.status == doctor.SKIP
    (check,) = await doctor.check_gpt_sovits("127.0.0.1:9880")
    assert check.status == doctor.FAIL


class _ApiV2(_FakeClient):
    # api_v2.py has no route at "/"; /control without a command answers 400.
    async def get(self, url):
        return _FakeResponse(400 if url.endswith("/control") else 404)


@pytest.mark.parametrize(
    ("client", "url", "status", "needle"),
    [
        (lambda: _FakeClient(status_code=200), "http://127.0.0.1:9880", doctor.OK, "可以连接"),
        (_ApiV2, "http://127.0.0.1:9880/", doctor.OK, None),
        (lambda: _FakeClient(status_code=404), "http://127.0.0.1:9880", doctor.WARN, "HTTP 404"),
        (lambda: _FakeClient(error=httpx.ConnectError("refused")), "http://127.0.0.1:9880", doctor.WARN, "连接不上"),
    ],
    ids=["reachable", "api-v2", "unrelated-server", "unreachable"],
)
async def test_sovits_probe(monkeypatch, client, url, status, needle):
    monkeypatch.setattr(doctor, "create_async_client", lambda **kwargs: client())
    (check,) = await doctor.check_gpt_sovits(url)
    assert check.status == status
    if needle:
        assert needle in check.detail


def _cli_env(tmp_path, monkeypatch, host="127.0.0.1"):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    _use_db(monkeypatch, tmp_path / "data" / "galgame2voice.db")
    monkeypatch.setenv("GALGAME2VOICE_HOST", host)
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    get_settings.cache_clear()


def test_main_emits_json_and_exits_zero(tmp_path, monkeypatch, capsys):
    _cli_env(tmp_path, monkeypatch)
    code = doctor.main(["--offline", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["overall"] in (doctor.HEALTHY, doctor.DEGRADED)
    assert payload["checks"]
    assert code == 0


def test_human_report_is_chinese_and_json_keeps_stable_codes(tmp_path, monkeypatch, capsys):
    """README asks users to run doctor and paste the result; the report must be readable for them."""
    _cli_env(tmp_path, monkeypatch)
    doctor.main(["--offline"])
    report = capsys.readouterr().out
    for english in ("Overall:", "directory", "not created yet", "none found", "probe skipped", "[OK"):
        assert english not in report, english
    assert "总体结果：" in report
    assert "[正常] 数据目录：" in report
    doctor.main(["--offline", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["overall"] in (doctor.HEALTHY, doctor.DEGRADED)
    assert {check["status"] for check in payload["checks"]} <= {doctor.OK, doctor.WARN, doctor.FAIL, doctor.SKIP}


def test_main_returns_failure_exit_code_when_a_check_fails(tmp_path, monkeypatch, capsys):
    _cli_env(tmp_path, monkeypatch, host="0.0.0.0")
    assert doctor.main(["--offline"]) == 1
    assert "总体结果：有错误" in capsys.readouterr().out


def test_cli_entrypoint_dispatches_doctor_without_starting_the_server(monkeypatch):
    import galgame2voice.main as main_module

    seen = {}

    def _fake_doctor_main(argv):
        seen["argv"] = argv
        return 0

    monkeypatch.setattr(main_module.sys, "argv", ["galgame2voice", "doctor", "--offline"])
    monkeypatch.setattr("galgame2voice.doctor.main", _fake_doctor_main)
    with pytest.raises(SystemExit) as excinfo:
        main_module.run()
    assert excinfo.value.code == 0
    assert seen["argv"] == ["--offline"]


async def test_doctor_respects_db_saved_sovits_url(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "galgame2voice.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, base_url TEXT);")
        conn.execute(
            "CREATE TABLE settings (id INTEGER PRIMARY KEY, active_provider_id TEXT, telegram_enabled INTEGER, "
            "telegram_bot_token TEXT, telegram_admin_ids TEXT, gpt_sovits_url TEXT);"
        )
        conn.execute(
            "INSERT INTO settings VALUES (1, 'deepseek', 1, '123456:ABC-DEF', '987654321', ?);",
            ("http://127.0.0.1:19880",),
        )
        conn.commit()
    monkeypatch.delenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", raising=False)
    monkeypatch.delenv("GPT_SOVITS_BASE_URL", raising=False)
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    _use_db(monkeypatch, db_path)
    get_settings.cache_clear()
    probed_urls = []

    class _RecordingFakeClient(_FakeClient):
        async def get(self, url):
            probed_urls.append(url)
            return _FakeResponse(200)

    monkeypatch.setattr(doctor, "create_async_client", lambda **kwargs: _RecordingFakeClient())
    results = {c.name: c for c in await doctor.collect_checks(get_settings(), offline=False)}
    assert results["GPT-SoVITS"].status == doctor.OK
    assert "19880" in results["GPT-SoVITS"].detail
    assert probed_urls == ["http://127.0.0.1:19880/control"]


@pytest.fixture
def scheme_less_env_url(tmp_path, monkeypatch):
    # Many tutorials show the engine address without a scheme.
    monkeypatch.setenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", "127.0.0.1:9880")
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    _use_db(monkeypatch, tmp_path / "none.db")
    get_settings.cache_clear()


async def test_malformed_sovits_url_is_a_finding(scheme_less_env_url):
    (sovits,) = [c for c in await doctor.collect_checks(offline=True) if c.name == "GPT-SoVITS"]
    assert sovits.status == doctor.FAIL
    assert "source: env" in sovits.detail, "says where the bad address came from"
    assert "http://" in sovits.hint


def test_doctor_command_prints_a_report(scheme_less_env_url, capsys):
    assert doctor.main(["--offline"]) == 1
    assert "GPT-SoVITS" in capsys.readouterr().out
