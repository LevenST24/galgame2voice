"""Unit tests for audio identity, artifacts, dynamic batcher, telemetry jobs, cache key, backgrounds, and character manifests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from galgame2voice.schemas.character_manifest import (
    CharacterManifest,
    EmotionConfig,
    VoiceParamsConfig,
    clean_character_work,
)
from galgame2voice.services.audio_artifacts import (
    discard_new_audio_file,
    discard_repair_audio,
    is_generated_audio_name,
    is_repair_audio_name,
    write_new_audio_file,
)
from galgame2voice.services.audio_identity import (
    AudioIdentity,
    SourceFile,
    database_scope,
)
from galgame2voice.services.background_manifest import (
    Background,
    BackgroundPack,
    _load_pack,
    resolve_background_file,
)
from galgame2voice.services.character_package import (
    CharacterPackage,
    _match_path_ignoring_case,
    _resolve_pointer_file_target,
)
from galgame2voice.services.dynamic_batcher import (
    SynthesisSpeedRecord,
    SynthesisSpeedTracker,
)
from galgame2voice.services.telemetry_jobs import TelemetryJobs
from galgame2voice.services.tts_cache_key import (
    _build_canonical_params_dict,
    _cached_wav_intact_sync,
    _extract_voice_profile_cache_fields,
    _is_corrupt_cached_wav,
)


# ---------------------------------------------------------------------------
# audio_identity.py
# ---------------------------------------------------------------------------


def test_source_file_capture_and_fingerprint(tmp_path: Path) -> None:
    weight = tmp_path / "model.ckpt"
    weight.write_bytes(b"ckpt-data")

    sf = SourceFile.capture(weight)
    assert sf.path == database_scope(weight)
    assert sf.revision is not None
    assert sf.fingerprint() == (sf.path, sf.revision)

    empty = SourceFile.capture(None)
    assert empty == SourceFile("", None)


def test_audio_identity_validate_sources_and_models_match(tmp_path: Path) -> None:
    gpt = tmp_path / "a.ckpt"
    sovits = tmp_path / "b.pth"
    ref = tmp_path / "ref.wav"
    for p in (gpt, sovits, ref):
        p.write_bytes(b"data")

    opts = {
        "gpt_weights_path": str(gpt),
        "sovits_weights_path": str(sovits),
        "ref_audio_path": str(ref),
        "_engine_url": "http://127.0.0.1:9880/",
    }
    ident = AudioIdentity.capture(opts)
    client = SimpleNamespace(
        base_url="http://127.0.0.1:9880",
        current_gpt_weights=str(gpt),
        current_sovits_weights=str(sovits),
        _model_state_uncertain=False,
    )

    ident.validate(opts, client)
    assert ident.models_match(client) is True

    client._model_state_uncertain = True
    assert ident.models_match(client) is False
    with pytest.raises(ValueError):
        ident.validate(opts, client)

    client._model_state_uncertain = False
    client.base_url = "http://127.0.0.1:9999"
    with pytest.raises(ValueError):
        ident.validate_sources(opts, client)


# ---------------------------------------------------------------------------
# audio_artifacts.py
# ---------------------------------------------------------------------------


def test_audio_artifact_name_matchers() -> None:
    assert is_repair_audio_name("repair_0123456789ab.wav") is True
    assert is_repair_audio_name("full_0123456789ab.wav") is False
    assert is_generated_audio_name("chunk_0_0123456789ab.wav") is True
    assert is_generated_audio_name("voice_ABCDEF012345.wav") is True
    assert is_generated_audio_name("user_custom.wav") is False


@pytest.mark.asyncio
async def test_write_and_discard_audio_files(tmp_path: Path) -> None:
    repair_path = tmp_path / "repair_0123456789ab.wav"
    await write_new_audio_file(repair_path, b"RIFFDATA")
    assert repair_path.read_bytes() == b"RIFFDATA"

    with pytest.raises(FileExistsError):
        await write_new_audio_file(repair_path, b"OTHER")

    # Outside namespace or non-repair name should not be deleted
    other_file = tmp_path / "user.wav"
    other_file.write_bytes(b"keep")
    await discard_repair_audio(tmp_path, other_file)
    assert other_file.exists()

    await discard_repair_audio(tmp_path, repair_path)
    assert not repair_path.exists()

    temp_file = tmp_path / "full_0123456789ab.wav"
    temp_file.write_bytes(b"tmp")
    await discard_new_audio_file(temp_file)
    assert not temp_file.exists()


# ---------------------------------------------------------------------------
# dynamic_batcher.py
# ---------------------------------------------------------------------------


def test_synthesis_speed_tracker_metrics() -> None:
    tracker = SynthesisSpeedTracker(max_history=3)
    empty = tracker.get_metrics()
    assert empty["sample_count"] == 0
    assert empty["is_resource_constrained"] is False

    rec = SynthesisSpeedRecord(char_count=20, elapsed_s=0.2, audio_dur_s=2.0)
    assert rec.rtf == pytest.approx(0.1)
    assert rec.chars_per_sec == pytest.approx(100.0)

    tracker.record(char_count=30, elapsed_s=0.3, audio_dur_s=2.0)
    metrics = tracker.get_metrics()
    assert metrics["sample_count"] == 1
    assert metrics["is_high_throughput"] is True
    assert metrics["is_resource_constrained"] is False

    tracker.clear()
    tracker.record(char_count=5, elapsed_s=5.0, audio_dur_s=1.0)
    constrained = tracker.get_metrics()
    assert constrained["is_resource_constrained"] is True


# ---------------------------------------------------------------------------
# telemetry_jobs.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telemetry_jobs_coalesces_and_closes() -> None:
    jobs = TelemetryJobs()
    calls = 0

    async def op() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return 42

    res1, res2 = await asyncio.gather(jobs.run("k1", op), jobs.run("k1", op))
    assert res1 == 42 and res2 == 42
    assert calls == 1

    await jobs.aclose()
    with pytest.raises(asyncio.CancelledError):
        await jobs.run("k2", op)


# ---------------------------------------------------------------------------
# tts_cache_key.py
# ---------------------------------------------------------------------------


def test_corrupt_cached_wav_and_intact_sync(tmp_path: Path) -> None:
    assert _is_corrupt_cached_wav(b"\x00\x00\x00\x00", 100) is True
    assert _is_corrupt_cached_wav(b"RIFF\x24\x00\x00\x00WAVE", 10) is True
    assert _is_corrupt_cached_wav(b"RIFF\x24\x00\x00\x00WAVE", 44) is False

    bad_wav = tmp_path / "bad.wav"
    bad_wav.write_bytes(b"\x00\x00\x00\x00" + b"0" * 40)
    assert _cached_wav_intact_sync(bad_wav, bad_wav.stat().st_size) is False
    assert not bad_wav.exists()

    good_wav = tmp_path / "good.wav"
    good_wav.write_bytes(b"RIFF" + (36).to_bytes(4, "little") + b"WAVE" + b"0" * 32)
    assert _cached_wav_intact_sync(good_wav, good_wav.stat().st_size) is True
    assert good_wav.exists()


def test_extract_voice_profile_and_canonical_params() -> None:
    prof = SimpleNamespace(
        id=7,
        gpt_weights_path="g.ckpt",
        sovits_weights_path="s.pth",
        ref_audio_path="r.wav",
        prompt_text="hi",
        prompt_lang="ja",
        text_lang="ja",
    )
    fields = _extract_voice_profile_cache_fields({"speed_factor": 1.2}, prof)
    assert fields["voice_profile_id"] == 7
    assert fields["gpt_weights"] == "g.ckpt"

    params = _build_canonical_params_dict({"speed_factor": 1.2}, fields, "hello")
    assert params["speed"] == "1.200"
    assert params["text_split_method"] == "cut0"


# ---------------------------------------------------------------------------
# background_manifest.py
# ---------------------------------------------------------------------------


def test_background_pack_and_resolve_file(tmp_path: Path) -> None:
    bg = Background(work="w1", id="bg1", name="Room", variants={"day": tmp_path / "day.png"})
    assert bg.key == "w1/bg1"
    pack = BackgroundPack(work="w1", name="Work 1", folder=tmp_path, backgrounds=[bg], default="missing")
    assert pack.default_key == "w1/bg1"

    img = tmp_path / "day.png"
    img.write_bytes(b"png")
    txt = tmp_path / "note.txt"
    txt.write_text("hi", encoding="utf-8")

    assert resolve_background_file(tmp_path, "day.png") == img.resolve()
    assert resolve_background_file(tmp_path, "../day.png") is None
    assert resolve_background_file(tmp_path, "note.txt") is None
    assert resolve_background_file(tmp_path, str(img)) is None

    (tmp_path / "manifest.json").write_text(
        json.dumps({"version": 1, "work": "w1", "backgrounds": [{"id": "bg1", "name": "Room", "variants": {"day": "day.png"}}]}),
        encoding="utf-8",
    )
    loaded = _load_pack(tmp_path, "w1")
    assert loaded is not None
    assert len(loaded.backgrounds) == 1


# ---------------------------------------------------------------------------
# character_package.py & character_manifest.py
# ---------------------------------------------------------------------------


def test_character_manifest_validation_and_helpers() -> None:
    assert clean_character_work("work_01") == "work_01"
    assert clean_character_work("bad/work") is None

    emo = EmotionConfig(audio=r"refs\gentle.wav", text="hello", lang="jp")
    assert emo.audio == "refs/gentle.wav"
    assert emo.lang == "ja"

    with pytest.raises(ValidationError):
        EmotionConfig(audio="a.wav", text="hi", lang="klingon")

    with pytest.raises(ValidationError):
        VoiceParamsConfig(speed=5.0)

    manifest = CharacterManifest(id="char1", name="Char 1", gpt_weights=r"weights\a.ckpt")
    assert manifest.gpt_weights == "weights/a.ckpt"


def test_character_package_helpers(tmp_path: Path) -> None:
    sub = tmp_path / "Refs"
    sub.mkdir()
    target = sub / "Gentle.wav"
    target.write_bytes(b"wav")

    matched, ambiguous = _match_path_ignoring_case(tmp_path, "refs/gentle.wav")
    assert ambiguous is False
    assert matched is not None and matched.resolve() == target.resolve()

    missing, _ = _match_path_ignoring_case(tmp_path, "refs/unknown.wav")
    assert missing is None

    ptr = tmp_path / "ptr.txt"
    ptr.write_text("../outside.ckpt", encoding="utf-8")
    assert _resolve_pointer_file_target(ptr) == ""

    not_weight = tmp_path / "plain.txt"
    not_weight.write_text("hello.txt", encoding="utf-8")
    assert _resolve_pointer_file_target(not_weight) is None

    pkg = CharacterPackage(tmp_path, CharacterManifest(id="c1", name="C1"))
    assert pkg.is_valid is True
