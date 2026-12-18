"""Unit tests for voice_selection, voice_resources, voice_state, emotion_references, and reference_origin."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from galgame2voice.services import (
    character_identity,
    emotion_references,
    reference_origin,
    voice_resources,
    voice_selection,
    voice_state,
)
from galgame2voice.services.reference_origin import ReferenceOrigin


# ---------------------------------------------------------------------------
# voice_selection.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_select_voice_profile_by_id() -> None:
    conn = MagicMock()
    expected = SimpleNamespace(id=7, name="Alice")
    with patch("galgame2voice.services.voice_selection.crud.get_voice_profile", new=AsyncMock(return_value=expected)) as get_vp:
        result = await voice_selection.select_voice_profile(conn, profile_id=7)
    assert result is expected
    get_vp.assert_awaited_once_with(conn, 7)


@pytest.mark.asyncio
async def test_select_voice_profile_by_unique_name_fallback() -> None:
    conn = MagicMock()
    p1 = SimpleNamespace(id=1, name="Alice")
    with (
        patch("galgame2voice.services.voice_selection.crud.get_voice_profile", new=AsyncMock(return_value=None)),
        patch("galgame2voice.services.voice_selection.crud.list_voice_profiles", new=AsyncMock(return_value=[p1])),
        patch(
            "galgame2voice.services.voice_selection.character_identity.resolve_profile_for_query",
            return_value=(p1, "exact", False),
        ),
    ):
        result = await voice_selection.select_voice_profile(conn, profile_id=99, character_name="  Alice  ")
    assert result is p1


@pytest.mark.asyncio
async def test_select_voice_profile_ambiguous_name_raises() -> None:
    conn = MagicMock()
    with (
        patch("galgame2voice.services.voice_selection.crud.list_voice_profiles", new=AsyncMock(return_value=[])),
        patch(
            "galgame2voice.services.voice_selection.character_identity.resolve_profile_for_query",
            return_value=(None, None, True),
        ),
        pytest.raises(character_identity.AmbiguousProfileName),
    ):
        await voice_selection.select_voice_profile(conn, character_name="Alice")


@pytest.mark.asyncio
async def test_select_voice_profile_unspecified_returns_active() -> None:
    conn = MagicMock()
    active = SimpleNamespace(id=3, name="Default")
    with patch("galgame2voice.services.voice_selection.crud.get_active_voice_profile", new=AsyncMock(return_value=active)):
        result = await voice_selection.select_voice_profile(conn)
    assert result is active


# ---------------------------------------------------------------------------
# voice_resources.py
# ---------------------------------------------------------------------------


def test_memory_check_skipped_env_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    for truthy in ("1", "true", "YES", "on"):
        monkeypatch.setenv("GALGAME2VOICE_SKIP_MEM_CHECK", truthy)
        assert voice_resources.memory_check_skipped() is True

    for falsy in ("", "0", "false", "no", "off"):
        monkeypatch.setenv("GALGAME2VOICE_SKIP_MEM_CHECK", falsy)
        assert voice_resources.memory_check_skipped() is False


def test_voice_resource_guard_minimum_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALGAME2VOICE_MIN_FREE_MEM_GB", raising=False)
    monkeypatch.delenv("GALGAME2VOICE_MIN_FREE_VRAM_GB", raising=False)

    guard = voice_resources.VoiceResourceGuard(memory_status=lambda: (16.0, 8.0))
    # 16 * 0.06 = 0.96, clamped between 0.8 and 1.5
    assert guard.minimum_memory_gb() == 0.96
    assert guard.minimum_vram_gb() == voice_resources._MIN_FREE_VRAM_FLOOR_GB

    monkeypatch.setenv("GALGAME2VOICE_MIN_FREE_MEM_GB", "2.5")
    monkeypatch.setenv("GALGAME2VOICE_MIN_FREE_VRAM_GB", "1.2")
    assert guard.minimum_memory_gb() == 2.5
    assert guard.minimum_vram_gb() == 1.2


def test_voice_resource_guard_remote_engine_skips_local_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALGAME2VOICE_SKIP_MEM_CHECK", "0")
    released = MagicMock()
    guard = voice_resources.VoiceResourceGuard(
        memory_status=lambda: (16.0, 0.1),
        gpu_status=lambda: (8.0, 0.1),
        release=released,
        engine_url="http://192.168.1.50:9880",
    )
    guard.check(force=True)
    released.assert_not_called()


def test_voice_resource_guard_raises_on_low_ram_and_low_vram(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALGAME2VOICE_SKIP_MEM_CHECK", "0")
    monkeypatch.setenv("GALGAME2VOICE_MIN_FREE_MEM_GB", "1.0")
    monkeypatch.setenv("GALGAME2VOICE_MIN_FREE_VRAM_GB", "0.5")

    low_ram_guard = voice_resources.VoiceResourceGuard(
        memory_status=lambda: (16.0, 0.5),
        gpu_status=lambda: (8.0, 4.0),
        release=lambda: None,
        engine_url="http://127.0.0.1:9880",
    )
    with patch("galgame2voice.services.voice_resources.get_managed_engine_precision", return_value="FP16"):
        with pytest.raises(voice_resources.InsufficientMemoryError, match="系统空闲内存不足"):
            low_ram_guard.check(force=False)

    low_vram_guard = voice_resources.VoiceResourceGuard(
        memory_status=lambda: (16.0, 8.0),
        gpu_status=lambda: (8.0, 0.2),
        release=lambda: None,
        engine_url="http://127.0.0.1:9880",
    )
    with patch("galgame2voice.services.voice_resources.get_managed_engine_precision", return_value="FP16"):
        with pytest.raises(voice_resources.InsufficientMemoryError, match="显卡可用显存不足"):
            low_vram_guard.check(force=False)


# ---------------------------------------------------------------------------
# voice_state.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persist_active_voice_profile_success() -> None:
    @asynccontextmanager
    async def fake_get_db(_db_path=None):
        yield "conn"

    with (
        patch("galgame2voice.services.voice_state.get_db", side_effect=fake_get_db),
        patch("galgame2voice.services.voice_state.crud.set_active_voice_profile", new=AsyncMock(return_value=True)),
    ):
        await voice_state.persist_active_voice_profile(42)


@pytest.mark.asyncio
async def test_persist_active_voice_profile_failure_raises() -> None:
    @asynccontextmanager
    async def fake_get_db(_db_path=None):
        yield "conn"

    with (
        patch("galgame2voice.services.voice_state.get_db", side_effect=fake_get_db),
        patch("galgame2voice.services.voice_state.crud.set_active_voice_profile", new=AsyncMock(return_value=False)),
        pytest.raises(voice_state.ActiveVoicePersistenceError) as exc_info,
    ):
        await voice_state.persist_active_voice_profile(42)
    assert exc_info.value.profile_id == 42


# ---------------------------------------------------------------------------
# emotion_references.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "gentle"),
        ("", "gentle"),
        ("  HAPPY  ", "happy"),
        ("开心", "happy"),
        ("嬉しい", "happy"),
        ("悲傷", "gentle"),  # not in synonym table -> default gentle
        ("伤心", "sad"),
        ("傲娇", "tsundere"),
        ("怒り", "angry"),
        ("害羞", "shy"),
        ("高冷", "cool"),
        ("unknown-mood", "gentle"),
    ],
)
def test_normalize_emotion(raw: str | None, expected: str) -> None:
    assert emotion_references.normalize_emotion(raw) == expected


def test_resolve_emotion_reference_delegates_and_handles_errors(tmp_path: Path) -> None:
    expected = {"ref_audio_path": "a.wav", "prompt_text": "hi", "prompt_lang": "zh", "emotion": "happy"}
    mock_mgr = MagicMock()
    mock_mgr.resolve_emotion_audio_path.return_value = expected

    with patch("galgame2voice.services.character_manager.get_character_manager", return_value=mock_mgr):
        res = emotion_references.resolve_emotion_reference(None, "happy", base_dir=tmp_path)
    assert res == expected
    mock_mgr.resolve_emotion_audio_path.assert_called_once_with("default", "happy", base_dir=tmp_path)

    with patch("galgame2voice.services.character_manager.get_character_manager", side_effect=RuntimeError("boom")):
        assert emotion_references.resolve_emotion_reference("alice", "happy") is None


# ---------------------------------------------------------------------------
# reference_origin.py
# ---------------------------------------------------------------------------


def test_classify_reference_origin_empty_and_invalid_pkg() -> None:
    assert reference_origin.classify_reference_origin(None, None) == ReferenceOrigin.EMPTY
    assert reference_origin.classify_reference_origin("   ", None) == ReferenceOrigin.EMPTY
    assert reference_origin.classify_reference_origin("C:/voice/ref.wav", None) == ReferenceOrigin.EXTERNAL_OR_CUSTOM
    invalid_pkg = SimpleNamespace(is_valid=False, folder=Path("/tmp"))
    assert reference_origin.classify_reference_origin("ref.wav", invalid_pkg) == ReferenceOrigin.EXTERNAL_OR_CUSTOM


def test_classify_reference_origin_package_owned_cross_package_and_external(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "pkg_a"
    other_dir = tmp_path / "pkg_b"
    pkg_dir.mkdir()
    other_dir.mkdir()
    (pkg_dir / "emotions").mkdir()
    local_wav = pkg_dir / "emotions" / "happy.wav"
    local_wav.write_bytes(b"RIFF")
    other_wav = other_dir / "sad.wav"
    other_wav.write_bytes(b"RIFF")

    manifest = SimpleNamespace(emotions={"happy": SimpleNamespace(audio="emotions/happy.wav")})
    pkg = SimpleNamespace(is_valid=True, folder=pkg_dir, manifest=manifest)
    other_pkg = SimpleNamespace(is_valid=True, folder=other_dir)

    with patch(
        "galgame2voice.services.reference_origin.get_settings",
        return_value=SimpleNamespace(project_root=tmp_path),
    ):
        assert reference_origin.classify_reference_origin(str(local_wav), pkg, [other_pkg]) == ReferenceOrigin.PACKAGE_OWNED
        assert reference_origin.classify_reference_origin("emotions/happy.wav", pkg, [other_pkg]) == ReferenceOrigin.PACKAGE_OWNED
        assert reference_origin.classify_reference_origin(str(other_wav), pkg, [other_pkg]) == ReferenceOrigin.CROSS_PACKAGE
        assert (
            reference_origin.classify_reference_origin(str(tmp_path / "outside.wav"), pkg, [other_pkg])
            == ReferenceOrigin.EXTERNAL_OR_CUSTOM
        )
