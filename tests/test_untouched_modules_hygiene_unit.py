"""Unit tests for Ruff SIM/RUF/exports hygiene across untouched production modules."""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path

import pytest

from galgame2voice.services.dynamic_batcher import (
    SynthesisSpeedRecord,
)
from galgame2voice.services.session_manager import SessionManager
from galgame2voice.utils.profiler import ChatTurnProfiler

MODULES_WITH_ALL = [
    "galgame2voice.adapters.llm",
    "galgame2voice.errors",
    "galgame2voice.routers.common",
    "galgame2voice.routers.config",
    "galgame2voice.schemas.character_manifest",
    "galgame2voice.services.dynamic_batcher",
    "galgame2voice.services.session_manager",
    "galgame2voice.services.sovits_endpoint",
    "galgame2voice.services.tts_options",
    "galgame2voice.utils.profiler",
    "galgame2voice.utils.prosody",
]


def _isort_key(name: str) -> tuple[int, str, str]:
    if name.isupper():
        return (0, name, name)
    if name[0].isupper():
        return (1, name, name)
    return (2, name.lower(), name)


@pytest.mark.parametrize("module_name", MODULES_WITH_ALL)
def test_module_all_is_sorted_and_resolves(module_name: str) -> None:
    mod = importlib.import_module(module_name)
    exported = mod.__all__
    assert isinstance(exported, list)
    assert len(exported) == len(set(exported))
    assert exported == sorted(exported, key=_isort_key)
    for symbol in exported:
        assert hasattr(mod, symbol), f"{module_name}.__all__ symbol {symbol!r} missing"


def test_slotted_classes_have_sorted_slots() -> None:
    slots = tuple(SynthesisSpeedRecord.__slots__)
    assert len(slots) > 0
    assert slots == tuple(sorted(slots))


def test_profiler_format_bar_rounding() -> None:
    profiler = ChatTurnProfiler(turn_id="t1")
    assert profiler._format_bar(0.0, 0.0) == ""
    assert profiler._format_bar(50.0, 100.0, bar_width=20) == "█" * 10
    assert profiler._format_bar(100.0, 100.0, bar_width=20) == "█" * 20


@pytest.mark.asyncio
async def test_session_manager_add_get_clear_with_lines_json(tmp_path: Path) -> None:
    db_path = tmp_path / "sessions.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content_chinese TEXT,
            content_japanese TEXT,
            audio_url TEXT,
            latency_ms REAL,
            lines_json TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.commit()
    conn.close()

    mgr = SessionManager(db_path=str(db_path))
    turn = await mgr.add_turn(
        session_id="s1",
        role="assistant",
        chinese="你好",
        japanese="こんにちは",
        emotion="happy",
        lines=[{"zh": "你好", "ja": "こんにちは", "emotion": "happy"}],
    )
    assert turn.role == "assistant"

    history = await mgr.get_history("s1")
    assert len(history) == 1
    assert history[0].content_chinese == "你好"

    assert await mgr.clear_session("s1") is True
    assert await mgr.clear_session("s1") is False
    assert await mgr.get_history("s1") == []


def test_config_gpt_sovits_url_guard_rejects_non_http() -> None:
    from galgame2voice.routers.config import validate_local_service_url

    ok, _ = validate_local_service_url("file:///etc/passwd")
    assert not ok
    ok_http, _ = validate_local_service_url("http://127.0.0.1:9880")
    assert ok_http
