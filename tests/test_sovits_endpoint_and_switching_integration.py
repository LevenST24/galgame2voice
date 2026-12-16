"""Integration tests for sovits_endpoint, gpt_sovits_switching, and gpt_sovits_errors."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from galgame2voice.services.gpt_sovits_errors import (
    ENGINE_CANNOT_READ_LOCAL_FILES_ERROR,
    MISSING_VOICE_FILE_ERROR,
    describe_engine_file_error,
    describe_sovits_api_error,
    is_transient_tts_error,
)
from galgame2voice.services.gpt_sovits_switching import GptSovitsModelSwitchMixin
from galgame2voice.services.sovits_endpoint import (
    DEFAULT_SOVITS_BASE_URL,
    _read_db_sovits_url_sync,
    parse_sovits_endpoint,
    resolve_sovits_url,
)


def test_parse_sovits_endpoint_normalizes_bind_all_and_validates() -> None:
    ep_v4 = parse_sovits_endpoint("http://0.0.0.0:9880", source="env")
    assert ep_v4.host == "127.0.0.1"
    assert ep_v4.base_url == "http://127.0.0.1:9880"
    assert ep_v4.is_loopback is True
    assert ep_v4.is_local is True

    ep_v6 = parse_sovits_endpoint("http://[::]:9880", source="db")
    assert ep_v6.host == "::1"
    assert ep_v6.base_url == "http://[::1]:9880"
    assert ep_v6.is_loopback is True
    assert ep_v6.is_local is True

    ep_tls = parse_sovits_endpoint("https://127.0.0.1:9880", source="dotenv")
    assert ep_tls.is_loopback is True
    assert ep_tls.is_local is False

    ep_sub = parse_sovits_endpoint("http://127.0.0.1:9880/api/", source="dotenv")
    assert ep_sub.is_loopback is True
    assert ep_sub.is_local is False

    for bad in ("", "ftp://127.0.0.1:9880", "http://:9880", "http://user:pass@127.0.0.1:9880"):
        with pytest.raises(ValueError):
            parse_sovits_endpoint(bad, source="test")


def test_resolve_sovits_url_priority_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", raising=False)
    monkeypatch.delenv("GPT_SOVITS_BASE_URL", raising=False)

    # Default when both db and settings are default or empty
    ep_default = resolve_sovits_url(db_url=DEFAULT_SOVITS_BASE_URL, settings_url=None)
    assert ep_default.source == "default"
    assert ep_default.base_url == DEFAULT_SOVITS_BASE_URL

    # Custom dotenv beats default db
    ep_dotenv = resolve_sovits_url(
        db_url=DEFAULT_SOVITS_BASE_URL,
        settings_url="http://127.0.0.1:9881",
    )
    assert ep_dotenv.source == "dotenv"
    assert ep_dotenv.port == 9881

    # Custom db beats custom dotenv
    ep_db = resolve_sovits_url(
        db_url="http://127.0.0.1:9882",
        settings_url="http://127.0.0.1:9881",
    )
    assert ep_db.source == "db"
    assert ep_db.port == 9882

    # Explicit env beats everything
    monkeypatch.setenv("GPT_SOVITS_BASE_URL", "http://0.0.0.0:9883")
    ep_env = resolve_sovits_url(
        db_url="http://127.0.0.1:9882",
        settings_url="http://127.0.0.1:9881",
    )
    assert ep_env.source == "env"
    assert ep_env.base_url == "http://127.0.0.1:9883"


def test_read_db_sovits_url_sync_readonly_and_fallback(tmp_path: Path) -> None:
    assert _read_db_sovits_url_sync(None) is None
    assert _read_db_sovits_url_sync(str(tmp_path / "missing.db")) is None

    db_path = tmp_path / "settings.db"
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, gpt_sovits_url TEXT)")
        conn.execute("INSERT INTO settings (id, gpt_sovits_url) VALUES (1, 'http://127.0.0.1:9890')")
        conn.commit()

    assert _read_db_sovits_url_sync(str(db_path)) == "http://127.0.0.1:9890"

    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a sqlite database")
    assert _read_db_sovits_url_sync(str(corrupt_db)) is None


def test_gpt_sovits_error_classification(tmp_path: Path) -> None:
    assert "显存不足" in (describe_sovits_api_error("CUDA out of memory") or "")
    assert "版本不匹配" in (describe_sovits_api_error("Error(s) in loading state_dict: size mismatch") or "")
    assert "3–10 秒" in (describe_sovits_api_error("refer audio must be 3-10 second") or "")
    assert "格式不受支持" in (describe_sovits_api_error("Format not recognised") or "")

    missing_path = tmp_path / "does_not_exist.wav"
    assert (
        describe_engine_file_error("FileNotFoundError: no such file or directory", missing_path)
        == MISSING_VOICE_FILE_ERROR
    )

    existing_path = tmp_path / "exists_locally.wav"
    existing_path.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
    assert (
        describe_engine_file_error("FileNotFoundError: no such file or directory", existing_path)
        == ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
    )

    assert is_transient_tts_error(httpx.ConnectTimeout("timeout")) is True
    assert is_transient_tts_error(RuntimeError("TTS synthesis failed with status 502: bad gateway")) is True
    assert is_transient_tts_error(RuntimeError("TTS synthesis failed with status 400: bad request")) is False


class _DummySwitchClient(GptSovitsModelSwitchMixin):
    def __init__(self, responses: list[tuple[int, str]]) -> None:
        self.lock = asyncio.Lock()
        self.active_profile = None
        self.is_switching = False
        self.current_gpt_weights = None
        self.current_sovits_weights = None
        self.current_refer_audio = None
        self.current_refer_text = None
        self.current_refer_language = None
        self.last_switch_error = None
        self._loaded_gpt_source = None
        self._loaded_sovits_source = None
        self._loaded_refer_source = None
        self._prompt_refer_source = None
        self._model_state_uncertain = False
        self._endpoint_generation = 1
        self._model_state_revision = 0
        self._responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    async def _request(self, method: str, path: str, json_data=None, params=None, timeout=None, client=None):
        self.calls.append((path, dict(params or {})))
        status_code, text = self._responses.pop(0)
        return httpx.Response(status_code=status_code, text=text)


@pytest.mark.asyncio
async def test_switch_voice_profile_success_and_rollback(tmp_path: Path) -> None:
    gpt_a = tmp_path / "a.ckpt"
    sov_a = tmp_path / "a.pth"
    ref_a = tmp_path / "a.wav"
    gpt_b = tmp_path / "b.ckpt"
    sov_b = tmp_path / "b.pth"
    ref_b = tmp_path / "b.wav"
    for p in (gpt_a, sov_a, ref_a, gpt_b, sov_b, ref_b):
        p.write_bytes(b"data")

    prof_a = SimpleNamespace(
        name="Alice",
        gpt_weights_path=str(gpt_a),
        sovits_weights_path=str(sov_a),
        ref_audio_path=str(ref_a),
        ref_text="hi",
        ref_language="ja",
    )
    prof_b = SimpleNamespace(
        name="Bob",
        gpt_weights_path=str(gpt_b),
        sovits_weights_path=str(sov_b),
        ref_audio_path=str(ref_b),
        ref_text="hey",
        ref_language="ja",
    )

    # 3-step switch to Alice succeeds, then Step 2 (SoVITS) fails for Bob and rolls back GPT to Alice
    client = _DummySwitchClient(
        [
            (200, "ok"),  # Alice GPT
            (200, "ok"),  # Alice SoVITS
            (200, "ok"),  # Alice Refer
            (200, "ok"),  # Bob GPT
            (400, "FileNotFoundError: no such file or directory"),  # Bob SoVITS fails
            (200, "ok"),  # Rollback GPT to Alice
        ]
    )

    assert await client.switch_voice_profile(prof_a) is True
    assert client.active_profile is prof_a
    assert client._model_state_uncertain is False

    assert await client.switch_voice_profile(prof_b) is False
    assert client.last_switch_error == ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
    assert client.current_gpt_weights == str(gpt_a)
    assert client.current_sovits_weights == str(sov_a)
    assert client.active_profile is prof_a
