"""End-to-end integration tests for character voice catalog, VoiceManager, and VoiceProfileResolver."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate, VoiceProfileUpdate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.voice_manager import VoiceManager
from galgame2voice.services.voice_resolver import VoiceProfileResolver
from tests.helpers.audio import write_test_wav


def _create_character_pack(
    root: Path,
    package_id: str,
    name: str,
    emotions: dict[str, dict[str, str]],
) -> Path:
    package = root / "characters" / package_id
    package.mkdir(parents=True, exist_ok=True)
    (package / "gpt.ckpt").write_bytes(b"g" * 4096)
    (package / "sovits.pth").write_bytes(b"s" * 4096)

    for idx, spec in enumerate(emotions.values(), start=1):
        audio_name = spec["audio"]
        write_test_wav(package / audio_name, duration_sec=4, sample_rate=8000, amplitude=idx)

    manifest = {
        "id": package_id,
        "name": name,
        "aliases": [f"{name}_alias"],
        "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth",
        "system_prompt": f"Persona for {name}",
        "emotions": emotions,
    }
    (package / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return package


@pytest.mark.asyncio
async def test_voice_catalog_resolver_emotion_precedence_and_invalidation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "catalog_e2e.db")
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    await init_db(db_path)

    emotions = {
        "gentle": {"audio": "gentle.wav", "text": "温柔的台词", "lang": "zh"},
        "happy": {"audio": "happy.wav", "text": "开心的台词", "lang": "zh"},
        "shy": {"audio": "shy.wav", "text": "害羞的台词", "lang": "zh"},
    }
    pack = _create_character_pack(tmp_path, "alice_pack", "Alice", emotions)

    char_mgr = CharacterManager(characters_dir=str(tmp_path / "characters"))
    packages = char_mgr.discover_characters()
    assert any(p.id == "alice_pack" and p.is_valid for p in packages)

    async with get_db(db_path) as db:
        profile = await crud.create_voice_profile(
            db,
            VoiceProfileCreate(
                name="Alice",
                gpt_weights_path=str(pack / "gpt.ckpt"),
                sovits_weights_path=str(pack / "sovits.pth"),
                ref_audio_path=str(pack / "gentle.wav"),
                prompt_text="温柔的台词",
                prompt_lang="zh",
                text_lang="zh",
                is_default=True,
            ),
        )

    resolver = VoiceProfileResolver(ttl_seconds=60.0)
    ctx = await resolver.resolve_context(profile_id=profile.id, db_path=db_path)
    assert ctx is not None
    assert ctx.name == "Alice"

    # Exact key match
    gentle_ref = ctx.get_emotion_ref("gentle")
    assert gentle_ref is not None
    assert Path(gentle_ref["ref_audio_path"]).name == "gentle.wav"

    # Case-insensitive & whitespace-stripped exact key
    happy_ref = ctx.get_emotion_ref("  HAPPY  ")
    assert happy_ref is not None
    assert Path(happy_ref["ref_audio_path"]).name == "happy.wav"

    # Alias / synonym resolution (e.g. joy -> happy, blush -> shy)
    joy_ref = ctx.get_emotion_ref("joy")
    assert joy_ref is not None
    assert Path(joy_ref["ref_audio_path"]).name == "happy.wav"

    # Unknown emotion returns None
    assert ctx.get_emotion_ref("nonexistent_emotion") is None
    assert ctx.get_emotion_ref("") is None

    # Update profile and verify invalidation refreshes cached context
    async with get_db(db_path) as db:
        await crud.update_voice_profile(
            db,
            profile.id,
            VoiceProfileUpdate(prompt_text="更新后的台词"),
        )
    resolver.invalidate(profile_id=profile.id, db_path=db_path)
    refreshed = await resolver.resolve_context(profile_id=profile.id, db_path=db_path)
    assert refreshed is not None
    assert refreshed.prompt_text == "更新后的台词"


@pytest.mark.asyncio
async def test_voice_manager_switch_and_resolver_fallback_consistency(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "manager_e2e.db")
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    await init_db(db_path)

    pack_a = _create_character_pack(
        tmp_path,
        "char_a",
        "CharA",
        {"gentle": {"audio": "gentle.wav", "text": "Aのセリフ", "lang": "ja"}},
    )
    pack_b = _create_character_pack(
        tmp_path,
        "char_b",
        "CharB",
        {"gentle": {"audio": "gentle.wav", "text": "Bのセリフ", "lang": "ja"}},
    )

    async with get_db(db_path) as db:
        p_a = await crud.create_voice_profile(
            db,
            VoiceProfileCreate(
                name="CharA",
                gpt_weights_path=str(pack_a / "gpt.ckpt"),
                sovits_weights_path=str(pack_a / "sovits.pth"),
                ref_audio_path=str(pack_a / "gentle.wav"),
                prompt_text="Aのセリフ",
                prompt_lang="ja",
                text_lang="ja",
                is_default=True,
            ),
        )
        p_b = await crud.create_voice_profile(
            db,
            VoiceProfileCreate(
                name="CharB",
                gpt_weights_path=str(pack_b / "gpt.ckpt"),
                sovits_weights_path=str(pack_b / "sovits.pth"),
                ref_audio_path=str(pack_b / "gentle.wav"),
                prompt_text="Bのセリフ",
                prompt_lang="ja",
                text_lang="ja",
                is_default=False,
            ),
        )

    mock_client = GptSovitsClient(base_url="http://127.0.0.1:9880")
    mock_client.switch_voice_profile = AsyncMock(return_value=True)
    mock_client.synthesize = AsyncMock(return_value=b"RIFF" + b"\x00" * 40)

    vm = VoiceManager(gpt_sovits_client_or_server=mock_client, db_path=db_path)
    switched = await vm.switch_profile(p_b.id)
    assert switched is True

    resolver = VoiceProfileResolver(ttl_seconds=60.0)
    ctx_b = await resolver.resolve_context(profile_id=p_b.id, db_path=db_path)
    assert ctx_b is not None
    assert ctx_b.name == "CharB"
    assert ctx_b.prompt_text == "Bのセリフ"

    # Non-existent profile returns None consistently
    assert await resolver.resolve_context(profile_id=99999, db_path=db_path) is None
    assert p_a.id != p_b.id
