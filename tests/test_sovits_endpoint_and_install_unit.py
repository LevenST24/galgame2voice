"""Unit tests for galgame2voice.services.sovits_endpoint and sovits_installation."""

from __future__ import annotations

import contextlib
from pathlib import Path
import sqlite3
import sys

import pytest

from galgame2voice.services.sovits_endpoint import (
    DEFAULT_SOVITS_BASE_URL,
    SovitsEndpoint,
    _read_db_sovits_url_sync,
    get_explicit_process_env_url,
    parse_sovits_endpoint,
    resolve_sovits_url,
)
from galgame2voice.services.sovits_installation import (
    find_engine_python,
    inspect_sovits_directory,
    missing_engine_parts,
    read_sovits_directory,
    read_sovits_directory_hint,
    save_sovits_directory,
    write_sovits_directory_hint,
)


def test_sovits_endpoint_loopback_and_local_flags() -> None:
    local_v4 = SovitsEndpoint("http://127.0.0.1:9880", "127.0.0.1", 9880, "http", "default")
    local_name = SovitsEndpoint("http://localhost:9880", "localhost", 9880, "http", "default")
    local_v6 = SovitsEndpoint("http://[::1]:9880", "::1", 9880, "http", "default")
    tls_local = SovitsEndpoint("https://127.0.0.1:9880", "127.0.0.1", 9880, "https", "env")
    subpath_local = SovitsEndpoint("http://127.0.0.1:9880/api", "127.0.0.1", 9880, "http", "env", path="/api")
    remote = SovitsEndpoint("http://192.168.1.20:9880", "192.168.1.20", 9880, "http", "db")
    bad_host = SovitsEndpoint("http://not-an-ip:9880", "not-an-ip", 9880, "http", "db")

    assert local_v4.is_loopback and local_v4.is_local
    assert local_name.is_loopback and local_name.is_local
    assert local_v6.is_loopback and local_v6.is_local
    assert tls_local.is_loopback and not tls_local.is_local
    assert subpath_local.is_loopback and not subpath_local.is_local
    assert not remote.is_loopback and not remote.is_local
    assert not bad_host.is_loopback and not bad_host.is_local


def test_parse_sovits_endpoint_normalization_and_errors() -> None:
    ep_v4 = parse_sovits_endpoint("http://0.0.0.0:9880/", source="env")
    assert ep_v4.host == "127.0.0.1"
    assert ep_v4.base_url == "http://127.0.0.1:9880"

    ep_v6 = parse_sovits_endpoint("http://[::]:9881/sub/", source="db")
    assert ep_v6.host == "::1"
    assert ep_v6.base_url == "http://[::1]:9881/sub"

    ep_https = parse_sovits_endpoint("https://tts.example.com", source="dotenv")
    assert ep_https.port == 443

    for bad in ("", "   ", "ftp://127.0.0.1:9880", "http:///only-path", "http://user:pw@127.0.0.1:9880"):
        with pytest.raises(ValueError):
            parse_sovits_endpoint(bad, source="test")


def test_resolve_sovits_url_priority_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", raising=False)
    monkeypatch.delenv("GPT_SOVITS_BASE_URL", raising=False)
    assert get_explicit_process_env_url() is None

    # Default fallback
    assert resolve_sovits_url(db_url=None, settings_url=None).source == "default"
    assert resolve_sovits_url(db_url=DEFAULT_SOVITS_BASE_URL, settings_url=None).source == "default"

    # Custom dotenv beats default DB
    ep = resolve_sovits_url(db_url=DEFAULT_SOVITS_BASE_URL, settings_url="http://127.0.0.1:9885")
    assert ep.source == "dotenv" and ep.port == 9885

    # Custom DB beats custom dotenv
    ep = resolve_sovits_url(db_url="http://127.0.0.1:9886", settings_url="http://127.0.0.1:9885")
    assert ep.source == "db" and ep.port == 9886

    # Explicit env beats DB and dotenv
    monkeypatch.setenv("GPT_SOVITS_BASE_URL", "http://127.0.0.1:9887")
    ep = resolve_sovits_url(db_url="http://127.0.0.1:9886", settings_url="http://127.0.0.1:9885")
    assert ep.source == "env" and ep.port == 9887

    monkeypatch.setenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", "http://127.0.0.1:9888")
    assert get_explicit_process_env_url() == "http://127.0.0.1:9888"


def test_read_db_sovits_url_sync_schemas_and_missing(tmp_path: Path) -> None:
    assert _read_db_sovits_url_sync(None) is None
    assert _read_db_sovits_url_sync(str(tmp_path / "missing.db")) is None

    db1 = tmp_path / "schema1.db"
    with contextlib.closing(sqlite3.connect(db1)) as conn:
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, gpt_sovits_url TEXT)")
        conn.execute("INSERT INTO settings (id, gpt_sovits_url) VALUES (1, 'http://127.0.0.1:9901')")
        conn.commit()
    assert _read_db_sovits_url_sync(str(db1)) == "http://127.0.0.1:9901"

    db2 = tmp_path / "schema2.db"
    with contextlib.closing(sqlite3.connect(db2)) as conn:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO settings (key, value) VALUES ('gpt_sovits_url', 'http://127.0.0.1:9902')")
        conn.commit()
    assert _read_db_sovits_url_sync(str(db2)) == "http://127.0.0.1:9902"


def _build_valid_engine(engine_dir: Path, *, with_runtime: bool = True) -> None:
    engine_dir.mkdir(parents=True, exist_ok=True)
    (engine_dir / "api_v2.py").write_text("# api", encoding="utf-8")
    configs = engine_dir / "GPT_SoVITS" / "configs"
    configs.mkdir(parents=True, exist_ok=True)
    (configs / "tts_infer.yaml").write_text("default: {}", encoding="utf-8")
    pretrained = engine_dir / "GPT_SoVITS" / "pretrained_models"
    pretrained.mkdir(parents=True, exist_ok=True)
    (pretrained / "dummy.bin").write_bytes(b"0")
    if with_runtime:
        if sys.platform == "win32":
            rt = engine_dir / "runtime"
            rt.mkdir(parents=True, exist_ok=True)
            (rt / "python.exe").write_bytes(b"")
        else:
            rt = engine_dir / ".venv" / "bin"
            rt.mkdir(parents=True, exist_ok=True)
            (rt / "python").write_bytes(b"")


def test_read_sovits_directory_hint_utf8_bom_and_gbk(tmp_path: Path) -> None:
    bom_file = tmp_path / "bom.txt"
    bom_file.write_bytes(b'\xef\xbb\xbf  "C:\\GPT-SoVITS"  \r\n')
    assert read_sovits_directory_hint(bom_file) == r"C:\GPT-SoVITS"

    gbk_file = tmp_path / "gbk.txt"
    gbk_file.write_bytes("D:\\语音引擎\\GPT-SoVITS".encode("gb18030"))
    assert read_sovits_directory_hint(gbk_file) == "D:\\语音引擎\\GPT-SoVITS"


def test_read_and_inspect_sovits_directory(tmp_path: Path) -> None:
    root = tmp_path / "app"
    root.mkdir()
    assert read_sovits_directory(root) is None
    assert inspect_sovits_directory(root)["valid"] is False

    hint = root / "data" / "sovits_dir.txt"
    hint.parent.mkdir(parents=True)
    hint.write_text("", encoding="utf-8")
    assert read_sovits_directory(root) is None

    engine = tmp_path / "GPT-SoVITS-v2"
    _build_valid_engine(engine, with_runtime=True)
    write_sovits_directory_hint(root, engine)
    resolved = read_sovits_directory(root)
    assert resolved == engine.resolve()

    status = inspect_sovits_directory(root)
    assert status["valid"] is True
    assert status["runtime_available"] is True


def test_missing_engine_parts_and_find_engine_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = tmp_path / "eng"
    engine.mkdir()
    assert missing_engine_parts(engine) == [
        "GPT_SoVITS/configs/tts_infer.yaml",
        "GPT_SoVITS/pretrained_models",
    ]
    assert find_engine_python(engine) is None

    monkeypatch.setattr(sys, "platform", "linux")
    venv_py = engine / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_bytes(b"")
    assert find_engine_python(engine) == venv_py


def test_save_sovits_directory_validation_and_success(tmp_path: Path) -> None:
    root = tmp_path / "app"
    root.mkdir()

    for bad in ("", "   ", "bad\x00path"):
        with pytest.raises(ValueError):
            save_sovits_directory(root, bad)

    wrapper = tmp_path / "wrapper"
    engine = wrapper / "GPT-SoVITS-inner"
    _build_valid_engine(engine, with_runtime=False)

    # Selecting parent wrapper suggests entering nested folder
    with pytest.raises(ValueError, match="GPT-SoVITS-inner"):
        save_sovits_directory(root, str(wrapper))

    # Selecting inner subfolder suggests parent engine folder
    with pytest.raises(ValueError, match="GPT_SoVITS"):
        save_sovits_directory(root, str(engine / "GPT_SoVITS"))

    # Pasting api_v2.py file path resolves to its parent directory
    result = save_sovits_directory(root, str(engine / "api_v2.py"))
    assert result["valid"] is True
    assert result["runtime_available"] is False
