"""Tests for the per-emotion voice audition bench endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.services.builtin_characters import ensure_builtin_characters
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.voice_manager import get_voice_manager
from tests.conftest import MockGptSovitsServer
from tests.helpers.audio import write_test_wav

_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _create_synthetic_pack(
    chars_dir: Path,
    pack_id: str = "audition_pack",
    name: str = "试听测试角色",
    *,
    include_issues: bool = True,
) -> tuple[Path, Path, Path]:
    """Creates a synthetic character package with controlled WAV durations and issues."""
    pack_dir = chars_dir / pack_id
    refs_dir = pack_dir / "refs"
    models_dir = pack_dir / "models"
    refs_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)

    gpt_path = models_dir / "model.ckpt"
    sovits_path = models_dir / "model.pth"
    gpt_path.write_bytes(b"mock-gpt-weights")
    sovits_path.write_bytes(b"mock-sovits-weights")

    write_test_wav(refs_dir / "gentle.wav", duration_sec=4.5, sample_rate=16000, amplitude=4000)
    write_test_wav(refs_dir / "happy.wav", duration_sec=5.0, sample_rate=16000, amplitude=4000)

    emotions: dict[str, dict[str, str]] = {
        "gentle": {
            "audio": "refs/gentle.wav",
            "text": "こんにちは、今日はいい天気ですね。ゆっくり話しましょう。",
            "lang": "ja",
            "description": "温柔平静",
        },
        "happy": {
            "audio": "refs/happy.wav",
            "text": "Hello there, it is so wonderful to see you again today!",
            "lang": "en",
            "description": "开心明朗",
        },
    }

    if include_issues:
        (refs_dir / "unreadable.wav").write_bytes(b"not a real wav file at all" * 20)
        write_test_wav(refs_dir / "too_short.wav", duration_sec=1.5, sample_rate=16000, amplitude=4000)
        write_test_wav(refs_dir / "too_long.wav", duration_sec=12.0, sample_rate=16000, amplitude=4000)
        write_test_wav(refs_dir / "empty_text.wav", duration_sec=4.0, sample_rate=16000, amplitude=4000)
        write_test_wav(refs_dir / "mismatch_slow.wav", duration_sec=6.0, sample_rate=16000, amplitude=4000)
        write_test_wav(refs_dir / "mismatch_fast.wav", duration_sec=3.5, sample_rate=16000, amplitude=4000)

        emotions.update({
            "missing_emo": {
                "audio": "refs/does_not_exist.wav",
                "text": "この音声ファイルは存在しません。",
                "lang": "ja",
                "description": "缺失音频",
            },
            "unreadable_emo": {
                "audio": "refs/unreadable.wav",
                "text": "壊れた音声ファイルです。",
                "lang": "ja",
                "description": "损坏音频",
            },
            "short_emo": {
                "audio": "refs/too_short.wav",
                "text": "短すぎるよ。",
                "lang": "ja",
                "description": "过短音频",
            },
            "long_emo": {
                "audio": "refs/too_long.wav",
                "text": "これは十秒を超える長い参考音声のテスト用セリフです。もっと長く続きますよ。",
                "lang": "ja",
                "description": "过长音频",
            },
            "empty_text_emo": {
                "audio": "refs/empty_text.wav",
                "text": "   ",
                "lang": "ja",
                "description": "空文本",
            },
            "mismatch_slow_emo": {
                "audio": "refs/mismatch_slow.wav",
                "text": "うん",
                "lang": "ja",
                "description": "语速过慢 suspect",
            },
            "mismatch_fast_emo": {
                "audio": "refs/mismatch_fast.wav",
                "text": "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをんあいうえおかきくけこさしすせそ",
                "lang": "ja",
                "description": "语速过快 suspect",
            },
        })

    manifest = {
        "id": pack_id,
        "name": name,
        "description": "用于测试语音试听台的合成角色包",
        "gpt_weights": "models/model.ckpt",
        "sovits_weights": "models/model.pth",
        "default_emotion": "gentle",
        "emotions": emotions,
    }
    (pack_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return pack_dir, gpt_path, sovits_path


async def _register_pack_profile(
    name: str,
    pack_id: str,
    gpt_path: Path,
    sovits_path: Path,
    ref_path: Path,
) -> int:
    async with get_db() as conn:
        created = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name=name,
                gpt_weights_path=str(gpt_path),
                sovits_weights_path=str(sovits_path),
                ref_audio_path=str(ref_path),
                prompt_text="こんにちは、今日はいい天気ですね。",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )
        await conn.execute(
            "UPDATE voice_profiles SET package_id = ? WHERE id = ?;",
            (pack_id, created.id),
        )
        await conn.commit()
        return created.id


def _bind_mock_engine(monkeypatch, mock_server: MockGptSovitsServer) -> GptSovitsClient:
    from galgame2voice.services import gpt_sovits_client as client_mod

    client = GptSovitsClient(base_url="http://127.0.0.1:29991", server=mock_server)
    monkeypatch.setattr(client_mod, "_global_gpt_sovits_client", client)
    vm = get_voice_manager()
    vm.gpt_sovits_client = client
    vm.tts_service.client = client
    return client


@pytest.mark.asyncio
async def test_list_emotions_reports_every_static_issue_without_engine(tmp_path, monkeypatch):
    chars_dir = tmp_path / "characters"
    pack_dir, gpt_path, sovits_path = _create_synthetic_pack(chars_dir, include_issues=True)
    monkeypatch.setattr(get_settings(), "characters_dir_name", str(chars_dir))
    CharacterManager.reset_instance()
    CharacterManager.get_instance(chars_dir).discover_characters()

    profile_id = await _register_pack_profile(
        "试听测试角色",
        "audition_pack",
        gpt_path,
        sovits_path,
        pack_dir / "refs" / "gentle.wav",
    )

    # Engine is offline; static check must not touch it.
    mock_server = MockGptSovitsServer()
    mock_server.set_online(False)
    _bind_mock_engine(monkeypatch, mock_server)

    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        resp = await client.get(f"/api/characters/{profile_id}/voice-audition")

    assert resp.status_code == 200, resp.text
    assert mock_server.call_history == []
    body = resp.json()
    assert body["character_id"] == profile_id
    assert body["kind"] == "package"

    by_emo = {item["emotion"]: item for item in body["emotions"]}
    assert set(by_emo) == {
        "gentle",
        "happy",
        "missing_emo",
        "unreadable_emo",
        "short_emo",
        "long_emo",
        "empty_text_emo",
        "mismatch_slow_emo",
        "mismatch_fast_emo",
    }

    assert by_emo["gentle"]["issues"] == []
    assert by_emo["gentle"]["playable"] is True
    assert by_emo["gentle"]["duration_s"] == pytest.approx(4.5, abs=0.05)
    assert by_emo["gentle"]["audio"] == "refs/gentle.wav"
    assert by_emo["gentle"]["description"] == "温柔平静"

    # English clip with normal speech rate should NOT trigger a false-positive mismatch.
    assert by_emo["happy"]["issues"] == []
    assert by_emo["happy"]["playable"] is True

    def issue_codes(emo_name: str) -> dict[str, dict]:
        return {iss["code"]: iss for iss in by_emo[emo_name]["issues"]}

    missing_issues = issue_codes("missing_emo")
    assert "missing" in missing_issues
    assert by_emo["missing_emo"]["duration_s"] is None
    assert by_emo["missing_emo"]["playable"] is False
    assert _HAS_CJK_RE.search(missing_issues["missing"]["message"])

    unreadable_issues = issue_codes("unreadable_emo")
    assert "unreadable" in unreadable_issues
    assert by_emo["unreadable_emo"]["duration_s"] is None
    assert by_emo["unreadable_emo"]["playable"] is False

    short_issues = issue_codes("short_emo")
    assert "too_short" in short_issues
    assert by_emo["short_emo"]["duration_s"] == pytest.approx(1.5, abs=0.05)
    assert by_emo["short_emo"]["playable"] is False
    assert "拒绝" in short_issues["too_short"]["message"]

    long_issues = issue_codes("long_emo")
    assert "too_long" in long_issues
    assert by_emo["long_emo"]["duration_s"] == pytest.approx(12.0, abs=0.05)
    assert by_emo["long_emo"]["playable"] is False
    assert "拒绝" in long_issues["too_long"]["message"]

    empty_issues = issue_codes("empty_text_emo")
    assert "text_empty" in empty_issues
    assert by_emo["empty_text_emo"]["playable"] is False

    slow_issues = issue_codes("mismatch_slow_emo")
    assert "text_mismatch_suspect" in slow_issues
    assert slow_issues["text_mismatch_suspect"]["severity"] == "warning"
    assert by_emo["mismatch_slow_emo"]["playable"] is True

    fast_issues = issue_codes("mismatch_fast_emo")
    assert "text_mismatch_suspect" in fast_issues
    assert fast_issues["text_mismatch_suspect"]["severity"] == "warning"
    assert by_emo["mismatch_fast_emo"]["playable"] is True


@pytest.mark.asyncio
async def test_audition_synthesize_online_returns_playable_audio(tmp_path, monkeypatch):
    chars_dir = tmp_path / "characters"
    pack_dir, gpt_path, sovits_path = _create_synthetic_pack(chars_dir, include_issues=True)
    monkeypatch.setattr(get_settings(), "characters_dir_name", str(chars_dir))
    CharacterManager.reset_instance()
    CharacterManager.get_instance(chars_dir).discover_characters()

    profile_id = await _register_pack_profile(
        "试听测试角色",
        "audition_pack",
        gpt_path,
        sovits_path,
        pack_dir / "refs" / "gentle.wav",
    )

    mock_server = MockGptSovitsServer()
    mock_server.set_online(True)
    _bind_mock_engine(monkeypatch, mock_server)

    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        resp = await client.post(
            f"/api/characters/{profile_id}/voice-audition",
            json={"emotion": "gentle", "text": "こんにちは、試聴テストです。"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["audio_url"].startswith("/audio/")
        assert data["emotion"] == "gentle"
        assert data["size_bytes"] > 44

        audio_resp = await client.get(data["audio_url"])
        assert audio_resp.status_code == 200
        assert audio_resp.content[:4] == b"RIFF"
        assert audio_resp.content[8:12] == b"WAVE"
        tts_calls = [c for c in mock_server.call_history if c["endpoint"] == "/tts"]
        assert tts_calls and str(tts_calls[-1]["payload"].get("ref_audio_path", "")).endswith("gentle.wav")

        # Warning-only emotion (text_mismatch_suspect) is still playable.
        warn_resp = await client.post(
            f"/api/characters/{profile_id}/voice-audition",
            json={"emotion": "mismatch_slow_emo", "text": "これは確認用の音声です。"},
        )
        assert warn_resp.status_code == 200, warn_resp.text
        tts_calls = [c for c in mock_server.call_history if c["endpoint"] == "/tts"]
        assert str(tts_calls[-1]["payload"].get("ref_audio_path", "")).endswith("mismatch_slow.wav")


@pytest.mark.asyncio
async def test_audition_engine_offline_returns_503_chinese_without_error_logs(tmp_path, monkeypatch, caplog):
    chars_dir = tmp_path / "characters"
    pack_dir, gpt_path, sovits_path = _create_synthetic_pack(chars_dir, include_issues=False)
    monkeypatch.setattr(get_settings(), "characters_dir_name", str(chars_dir))
    CharacterManager.reset_instance()
    CharacterManager.get_instance(chars_dir).discover_characters()

    profile_id = await _register_pack_profile(
        "试听测试角色",
        "audition_pack",
        gpt_path,
        sovits_path,
        pack_dir / "refs" / "gentle.wav",
    )

    mock_server = MockGptSovitsServer()
    mock_server.set_online(False)
    _bind_mock_engine(monkeypatch, mock_server)

    transport = ASGITransport(app=create_app())
    with caplog.at_level(logging.ERROR):
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
            resp = await client.post(
                f"/api/characters/{profile_id}/voice-audition",
                json={"emotion": "gentle", "text": "こんにちは"},
            )

    assert resp.status_code == 503, resp.text
    detail = resp.json()["detail"]
    assert _HAS_CJK_RE.search(detail)
    assert "语音引擎" in detail
    error_records = [rec for rec in caplog.records if rec.levelno >= logging.ERROR]
    assert error_records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "emotion",
    ["missing_emo", "unreadable_emo", "short_emo", "long_emo", "empty_text_emo"],
)
async def test_audition_blocking_issues_return_422_without_calling_engine(tmp_path, monkeypatch, emotion):
    chars_dir = tmp_path / "characters"
    pack_dir, gpt_path, sovits_path = _create_synthetic_pack(chars_dir, include_issues=True)
    monkeypatch.setattr(get_settings(), "characters_dir_name", str(chars_dir))
    CharacterManager.reset_instance()
    CharacterManager.get_instance(chars_dir).discover_characters()

    profile_id = await _register_pack_profile(
        "试听测试角色",
        "audition_pack",
        gpt_path,
        sovits_path,
        pack_dir / "refs" / "gentle.wav",
    )

    mock_server = MockGptSovitsServer()
    mock_server.set_online(True)
    _bind_mock_engine(monkeypatch, mock_server)

    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        resp = await client.post(
            f"/api/characters/{profile_id}/voice-audition",
            json={"emotion": emotion, "text": "こんにちは"},
        )

    assert resp.status_code == 422, resp.text
    assert _HAS_CJK_RE.search(resp.json()["detail"])
    assert mock_server.call_history == []


@pytest.mark.asyncio
async def test_audition_text_too_long_and_missing_emotion_validation(tmp_path, monkeypatch):
    chars_dir = tmp_path / "characters"
    pack_dir, gpt_path, sovits_path = _create_synthetic_pack(chars_dir, include_issues=False)
    monkeypatch.setattr(get_settings(), "characters_dir_name", str(chars_dir))
    CharacterManager.reset_instance()
    CharacterManager.get_instance(chars_dir).discover_characters()

    profile_id = await _register_pack_profile(
        "试听测试角色",
        "audition_pack",
        gpt_path,
        sovits_path,
        pack_dir / "refs" / "gentle.wav",
    )

    mock_server = MockGptSovitsServer()
    _bind_mock_engine(monkeypatch, mock_server)

    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        too_long = await client.post(
            f"/api/characters/{profile_id}/voice-audition",
            json={"emotion": "gentle", "text": "あ" * 101},
        )
        assert too_long.status_code == 422
        assert _HAS_CJK_RE.search(too_long.json()["detail"])

        unknown_emo = await client.post(
            f"/api/characters/{profile_id}/voice-audition",
            json={"emotion": "nonexistent_emotion", "text": "こんにちは"},
        )
        assert unknown_emo.status_code in (404, 422)
        assert _HAS_CJK_RE.search(unknown_emo.json()["detail"])

    assert mock_server.call_history == []


@pytest.mark.asyncio
async def test_audition_concurrent_request_is_rejected_with_409(tmp_path, monkeypatch):
    chars_dir = tmp_path / "characters"
    pack_dir, gpt_path, sovits_path = _create_synthetic_pack(chars_dir, include_issues=False)
    monkeypatch.setattr(get_settings(), "characters_dir_name", str(chars_dir))
    CharacterManager.reset_instance()
    CharacterManager.get_instance(chars_dir).discover_characters()

    profile_id = await _register_pack_profile(
        "试听测试角色",
        "audition_pack",
        gpt_path,
        sovits_path,
        pack_dir / "refs" / "gentle.wav",
    )

    mock_server = MockGptSovitsServer()
    mock_server.simulate_latency_s = 0.25
    _bind_mock_engine(monkeypatch, mock_server)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        first_task = asyncio.create_task(
            client.post(
                f"/api/characters/{profile_id}/voice-audition",
                json={"emotion": "gentle", "text": "こんにちは"},
            )
        )
        # Wait until the first request actually holds the audition lock; a fixed sleep
        # lost the race on slow Windows runners and let the second request win.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while True:
            lock = getattr(app.state, "voice_audition_lock", None)
            if lock is not None and lock.locked():
                break
            assert loop.time() < deadline, "first audition never took the lock"
            assert not first_task.done(), first_task.result().text
            await asyncio.sleep(0.005)
        second = await client.post(
            f"/api/characters/{profile_id}/voice-audition",
            json={"emotion": "happy", "text": "Hello there"},
        )
        first = await first_task

    assert first.status_code == 200, first.text
    assert second.status_code == 409, second.text
    assert _HAS_CJK_RE.search(second.json()["detail"])
    assert mock_server.max_concurrent_seen <= 1


@pytest.mark.asyncio
async def test_custom_voice_lists_single_reference_and_synthesizes(tmp_path, monkeypatch):
    audio_dir = get_settings().audio_dir
    ref_path = write_test_wav(audio_dir / "custom_ref.wav", duration_sec=4.8, sample_rate=16000, amplitude=4000)
    gpt_path = tmp_path / "custom.ckpt"
    sovits_path = tmp_path / "custom.pth"
    gpt_path.write_bytes(b"custom-gpt")
    sovits_path.write_bytes(b"custom-sovits")

    async with get_db() as conn:
        created = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="自建测试音色",
                gpt_weights_path=str(gpt_path),
                sovits_weights_path=str(sovits_path),
                ref_audio_path=str(ref_path),
                prompt_text="你好呀，这是自定义参考音频。",
                prompt_lang="zh",
                text_lang="zh",
            ),
        )
        profile_id = created.id

    mock_server = MockGptSovitsServer()
    _bind_mock_engine(monkeypatch, mock_server)

    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        listed = await client.get(f"/api/characters/{profile_id}/voice-audition")
        assert listed.status_code == 200, listed.text
        data = listed.json()
        assert data["kind"] == "custom"
        assert len(data["emotions"]) == 1
        row = data["emotions"][0]
        assert row["issues"] == []
        assert row["playable"] is True
        assert row["duration_s"] == pytest.approx(4.8, abs=0.05)

        synth = await client.post(
            f"/api/characters/{profile_id}/voice-audition",
            json={"emotion": row["emotion"], "text": "你好，这是自定义音色试听。"},
        )
        assert synth.status_code == 200, synth.text
        assert synth.json()["audio_url"].startswith("/audio/")


@pytest.mark.asyncio
async def test_builtin_text_only_character_returns_empty_list_and_chinese_note():
    async with get_db() as conn:
        await ensure_builtin_characters(conn)
        profiles = await crud.list_voice_profiles(conn)
    builtin = next(p for p in profiles if p.package_id == "builtin_shiori")

    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        listed = await client.get(f"/api/characters/{builtin.id}/voice-audition")
        assert listed.status_code == 200, listed.text
        data = listed.json()
        assert data["emotions"] == []
        assert data["text_only"] is True
        assert _HAS_CJK_RE.search(data["message"])

        synth = await client.post(
            f"/api/characters/{builtin.id}/voice-audition",
            json={"emotion": "gentle", "text": "こんにちは"},
        )
        assert synth.status_code == 422
        assert _HAS_CJK_RE.search(synth.json()["detail"])


@pytest.mark.asyncio
async def test_audition_unreachable_port_returns_503_without_error_logs(tmp_path, monkeypatch, caplog):
    import socket
    from galgame2voice.services import gpt_sovits_client as client_mod

    chars_dir = tmp_path / "characters"
    pack_dir, gpt_path, sovits_path = _create_synthetic_pack(chars_dir, include_issues=False)
    monkeypatch.setattr(get_settings(), "characters_dir_name", str(chars_dir))
    CharacterManager.reset_instance()
    mgr = CharacterManager.get_instance(chars_dir)
    mgr.discover_characters()
    async with get_db() as conn:
        await mgr.sync_with_db(conn)
        profiles = await crud.list_voice_profiles(conn)
    prof = next(p for p in profiles if p.package_id == "audition_pack")

    # Reserve then immediately close a loopback port so nothing listens on it.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    real_client = GptSovitsClient(base_url=f"http://127.0.0.1:{unused_port}")
    monkeypatch.setattr(client_mod, "_global_gpt_sovits_client", real_client)
    vm = get_voice_manager()
    vm.gpt_sovits_client = real_client
    vm.tts_service.client = real_client

    transport = ASGITransport(app=create_app())
    with caplog.at_level(logging.ERROR):
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
            resp = await client.post(
                f"/api/characters/{prof.id}/voice-audition",
                json={"emotion": "happy", "text": "Hello world!"},
            )

    assert resp.status_code == 503, resp.text
    assert _HAS_CJK_RE.search(resp.json()["detail"])
    assert [rec for rec in caplog.records if rec.levelno >= logging.ERROR] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("half_weighted", [False, True], ids=["no_weights", "gpt_only"])
async def test_unweighted_package_lists_emotions_as_text_only_and_rejects_post(
    tmp_path, monkeypatch, half_weighted
):
    chars_dir = tmp_path / "characters"
    pack_id = "unweighted_pack_half" if half_weighted else "unweighted_pack_light"
    pack_dir, gpt_path, _ = _create_synthetic_pack(
        chars_dir, pack_id=pack_id, name="轻量测试角色", include_issues=True
    )
    manifest_path = pack_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if half_weighted:
        manifest.pop("sovits_weights", None)
    else:
        manifest.pop("gpt_weights", None)
        manifest.pop("sovits_weights", None)
        manifest["weights_included"] = False
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    monkeypatch.setattr(get_settings(), "characters_dir_name", str(chars_dir))
    CharacterManager.reset_instance()
    CharacterManager.get_instance(chars_dir).discover_characters()

    async with get_db() as conn:
        created = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="轻量测试角色",
                gpt_weights_path=str(gpt_path) if half_weighted else "",
                sovits_weights_path="",
                ref_audio_path=str(pack_dir / "refs" / "gentle.wav"),
                prompt_text="こんにちは、今日はいい天気ですね。",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )
        await conn.execute(
            "UPDATE voice_profiles SET package_id = ? WHERE id = ?;",
            (pack_id, created.id),
        )
        await conn.commit()
        profile_id = created.id

    mock_server = MockGptSovitsServer()
    mock_server.set_online(True)
    _bind_mock_engine(monkeypatch, mock_server)

    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        listed = await client.get(f"/api/characters/{profile_id}/voice-audition")
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert body["is_builtin"] is False
        assert body["text_only"] is True
        assert body["kind"] == "package"
        assert "内置文字角色" not in body["message"]
        assert "这个角色包没有配置 GPT/SoVITS 语音权重，目前作为文字角色使用，无法试听" in body["message"]

        assert len(body["emotions"]) > 0
        by_emo = {item["emotion"]: item for item in body["emotions"]}
        assert by_emo["gentle"]["issues"] == []
        assert by_emo["gentle"]["duration_s"] == pytest.approx(4.5, abs=0.05)
        assert any(i["code"] == "too_short" for i in by_emo["short_emo"]["issues"])
        assert any(
            i["code"] == "text_mismatch_suspect" and i["severity"] == "warning"
            for i in by_emo["mismatch_slow_emo"]["issues"]
        )
        assert all(item["playable"] is False for item in body["emotions"])

        synth = await client.post(
            f"/api/characters/{profile_id}/voice-audition",
            json={"emotion": "gentle", "text": "こんにちは"},
        )
        assert synth.status_code == 422, synth.text
        assert synth.json()["detail"] == body["message"]

    assert mock_server.call_history == []

