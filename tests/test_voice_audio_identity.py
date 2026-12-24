"""A line is spoken by the chosen voice, and saved audio is reused only for exactly the same request."""
# ruff: noqa: F401, F811 - the imported `tts` fixture is used by name
import os
from pathlib import Path

import httpx
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate, VoiceProfileUpdate
from galgame2voice.database.session import get_db, get_database_path
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.tts_cache_manager import TtsCacheManager, get_tts_cache_manager
from tests.helpers.audio import write_test_wav
from tests.helpers.tts_stack import ENGINE_DEFAULT, LINE, speak, tts, voice_wav


async def _update_profile(tts, **fields):
    async with get_db(tts.db) as conn:
        await crud.update_voice_profile(conn, tts.profile.id, VoiceProfileUpdate(**fields))


def _replace(name):
    async def change(tts, options):
        (tts.pack / name).write_bytes(voice_wav(900) if name.endswith(".wav") else b"replaced " * 3)
    return change


async def _other_weights(tts, options):
    await _update_profile(tts, gpt_weights_path=str(tts.pack / "two.ckpt"))


async def _other_engine(tts, options):
    tts.engine.base_url = "http://engine-two.test"


async def _same_named_reference(tts, options):
    source = tts.pack / "joy.wav"
    other = write_test_wav(tts.root / "elsewhere" / source.name, duration_sec=4, sample_rate=8000, amplitude=77)
    os.utime(other, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
    options["ref_audio_path"] = str(other)


@pytest.mark.parametrize("mode", ["bytes", "file", "stream"])
@pytest.mark.parametrize("change", [
    {"speed": 1.2}, {"temp": 0.7}, {"top_k": 7}, {"top_p": 0.6}, {"seed": 5}, {"fragment_interval": 0.6},
    {"preset": "high_quality"}, {"how_to_cut": "cut3"}, {"batch_size": 3}, {"text_lang": "zh"},
    {"prompt_text": "別の台詞"}, {"prompt_lang": "zh"}, {"emotion": "sad"}, {"text": "こんばんは。"},
    _replace("one.ckpt"), _replace("voice.pth"), _replace("joy.wav"),
    _other_weights, _other_engine, _same_named_reference,
], ids=lambda change: getattr(change, "__name__", None) or next(iter(change)))
async def test_saved_audio_is_not_reused_after_anything_audible_changed(tts, mode, change):
    options, text = {"voice_profile_id": tts.profile.id}, LINE
    old, new = tts.engine.audio, voice_wav(400)
    assert [await speak(tts.service, mode, options) for _ in range(2)] == [old, old]
    assert len(tts.engine.calls) == 1
    if callable(change):
        await change(tts, options)
    else:
        text = change.get("text", LINE)
        options.update({key: value for key, value in change.items() if key != "text"})
    tts.engine.audio = new
    assert await speak(tts.service, mode, options, text) == new
    assert len(tts.engine.calls) == 2


async def test_equal_requests_share_saved_audio_however_they_are_spelled(tts):
    base = {"voice_profile_id": tts.profile.id, "speed_factor": 1.1, "temperature": 0.9, "text_split_method": "cut3"}
    same = {"cut_option": " CUT3 ", "temp": 0.9, "speed": 1.1, "voice_profile_id": tts.profile.id}
    await speak(tts.service, "bytes", base)
    for options, text in ((same, LINE), (base, f" \t{LINE}\n"), (base, f"（微笑みながら）{LINE}")):
        await speak(tts.service, "bytes", options, text)
    assert len(tts.engine.calls) == 1
    # A blank setting means the default: short lines are not cut, long ones are.
    for text, cut in (("あ" * 80, "cut0"), ("（深呼吸して）" + "い" * 80, "cut0"), ("う" * 81, "cut2")):
        for blank in ({}, {"text_split_method": None}, {"cut_option": "  "}):
            await speak(tts.service, "bytes", blank, text)
        assert tts.engine.calls[-1][1]["text_split_method"] == cut
    assert len(tts.engine.calls) == 4


async def test_databases_and_unresolved_voices_do_not_share_saved_audio(tts):
    other = TtsCacheManager(cache_dir=tts.root / "other-cache", db_path=tts.root / "other.db")
    keys = [tts.cache.compute_cache_key(LINE)[0], other.compute_cache_key(LINE)[0]]
    keys += [tts.cache.compute_cache_key(LINE, {"voice_profile_id": profile})[0] for profile in (2, 3)]
    assert len(set(keys)) == 4
    await other.aclose()
    explicit = get_tts_cache_manager(cache_dir=tts.root / "custom", db_path=tts.db)
    default = get_tts_cache_manager()
    assert default is not explicit and default is get_tts_cache_manager()
    assert (str(explicit.db_path), str(default.db_path)) == (str(tts.db), str(get_database_path()))


@pytest.mark.parametrize("mode", ["bytes", "stream"])
@pytest.mark.parametrize("options,clip,prompt", [
    ({}, "joy.wav", "うれしい"),  # no emotion asked for: the first clip of the pack
    ({"emotion": "gentle", "ai_adaptive_voice": True}, "neutral.wav", "ふつう"),
    ({"emotion": "happy", "ai_adaptive_voice": True}, "joy.wav", "うれしい"),
    ({"emotion": "sad", "ai_adaptive_voice": True, "ref_audio_path": "custom.wav"}, "sorrow.wav", "かなしい"),
    ({"emotion": "sad", "ai_adaptive_voice": False}, "joy.wav", "うれしい"),
    ({"emotion": "happy", "ai_adaptive_voice": True, "speed": 9, "temp": 9, "top_k": 99, "top_p": 9, "batch_size": 99,
      "fragment_interval": 9}, "joy.wav", "うれしい"),
    ({"refer_audio_path": "custom.wav", "refer_text": "わたし", "refer_language": "zh"}, "custom.wav", "わたし"),
    ({"ref_audio_path": "custom.wav"}, "custom.wav", "うれしい"),
    ({"ref_audio_path": "short.wav", "prompt_text": "短い"}, "joy.wav", "うれしい"),
])
async def test_line_is_spoken_with_the_reference_of_its_emotion(tts, mode, options, clip, prompt):
    for name, seconds in (("custom.wav", 5), ("short.wav", 1)):
        write_test_wav(tts.root / name, duration_sec=seconds, sample_rate=8000, amplitude=9)
    options = {key: str(tts.root / value) if key.endswith("audio_path") else value for key, value in options.items()}
    # What the engine still has loaded from the previous voice must not leak into this line.
    tts.engine.current_refer_audio, tts.engine.current_refer_text = str(tts.pack / "sorrow.wav"), "previous voice"
    await speak(tts.service, mode, {"voice_profile_id": tts.profile.id, **options}, use_cache=False)
    sent = tts.engine.calls[-1][1]
    assert (Path(sent["ref_audio_path"]).name, sent["prompt_text"]) == (clip, prompt)
    assert sent["prompt_lang"] == options.get("refer_language", "ja")
    assert Path(sent["gpt_weights_path"]) == (tts.pack / "one.ckpt").resolve()
    if options.get("ai_adaptive_voice"):  # the emotion also shapes the delivery, within natural limits
        shape = [sent[key] for key in ("speed", "temperature", "top_k", "top_p", "fragment_interval")]
        assert all(low <= value <= high for value, low, high in zip(
            shape, (0.8, 0.6, 5, 0.5, 0.05), (1.5, 1.2, 50, 1, 1), strict=True))
        # What the player set himself is limited, not replaced.
        assert "speed" not in options or [*shape, sent["batch_size"]] == [1.5, 1.2, 50, 1, 1, 16]


async def test_named_voice_is_used_instead_of_the_active_one(tts):
    async with get_db(tts.db) as conn:
        await crud.set_active_voice_profile(conn, tts.profile.id)
        await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="Other", gpt_weights_path=str(tts.pack / "two.ckpt"), sovits_weights_path=str(tts.pack / "voice.pth"),
            ref_audio_path=str(tts.pack / "joy.wav"), prompt_text="", prompt_lang="ja",
        ))
    tts.engine.current_refer_text = "previous voice"
    for options, weights, prompt in (({}, "one.ckpt", "うれしい"), ({"character_name": "Other"}, "two.ckpt", "")):
        await speak(tts.service, "bytes", options)
        sent = tts.engine.calls[-1][1]
        assert (Path(sent["gpt_weights_path"]).name, sent["prompt_text"]) == (weights, prompt)


@pytest.mark.parametrize("fields,options,message", [
    ({"ref_audio_path": ""}, {}, "参考音频"),
    ({"ref_audio_path": ""}, {"ref_audio_path": "short.wav"}, "参考音频"),
    ({"sovits_weights_path": ""}, {}, "模型权重"),
    ({}, {"voice_profile_id": 999}, "音色"),
    ({}, {"voice_profile_id": None, "character_name": "并不存在的音色"}, "音色"),
    ({}, {"_pre_resolved": True, "gpt_weights_path": "a.ckpt", "sovits_weights_path": "b.pth"}, "参考音频"),
    ({}, {"_pre_resolved": True, "gpt_weights_path": "", "sovits_weights_path": "b.pth", "ref_audio_path": "joy.wav"},
     "模型权重"),
])
async def test_incomplete_voice_never_borrows_what_the_engine_has_loaded(
    tts, fields, options, message,
):
    async with get_db(tts.db) as conn:
        await conn.execute("UPDATE voice_profiles SET package_id=NULL")
        await conn.commit()
    await _update_profile(tts, name="Custom", **fields)
    write_test_wav(tts.root / "short.wav", duration_sec=1, sample_rate=8000, amplitude=9)
    if "ref_audio_path" in options:
        options = {**options, "ref_audio_path": str(tts.root / options["ref_audio_path"])}
    tts.engine.current_refer_audio = str(tts.pack / "joy.wav")
    with pytest.raises(ValueError, match=message):
        await speak(tts.service, "bytes", {"voice_profile_id": tts.profile.id, **options})


async def test_without_a_chosen_voice_the_engine_default_speaks(tts):
    tts.engine.current_refer_audio = str(tts.pack / "joy.wav")
    own = {"ref_audio_path": str(tts.pack / "sorrow.wav"), "prompt_text": "かなしい", "prompt_lang": "ja"}
    for options, clip in ((ENGINE_DEFAULT, "joy.wav"), (own, "sorrow.wav")):
        await speak(tts.service, "bytes", options)
        assert Path(tts.engine.calls[-1][1]["ref_audio_path"]).name == clip


class EngineServer:
    """The HTTP side of GPT-SoVITS: remembers the weights it was told to load and the lines it was given."""

    def __init__(self):
        self.loads, self.spoken = [], []

    async def handle_request(self, method, path, json_data=None, params=None, **kwargs):
        if path == "/tts":
            self.spoken.append(json_data)
            return httpx.Response(200, content=voice_wav(300))
        if path.endswith("_weights"):
            self.loads.append(Path(params["weights_path"]).name)
        return httpx.Response(200, json={"status": "ok"})


@pytest.mark.parametrize("mode", ["bytes", "stream"])
async def test_engine_loads_the_weights_of_the_line_before_speaking(tts, monkeypatch, mode):
    monkeypatch.setenv("GALGAME2VOICE_SKIP_MEM_CHECK", "1")
    server = EngineServer()
    tts.service.client = client = GptSovitsClient(server=server)
    options = {"voice_profile_id": tts.profile.id}
    expected = ["one.ckpt", "voice.pth"]
    for change, loaded in ((None, []), (_replace("one.ckpt"), ["one.ckpt"]), (_other_weights, ["two.ckpt"])):
        if change:
            await change(tts, options)
        expected += loaded
        for _ in range(2):
            assert await speak(tts.service, mode, options, use_cache=False) == voice_wav(300)
        assert server.loads == expected
    assert len(server.spoken) == 6
    # A request that cannot load weights itself is refused instead of using another voice's.
    fixed = {"_pre_resolved": True, "sovits_weights_path": str(tts.pack / "voice.pth"),
             "ref_audio_path": str(tts.pack / "joy.wav"), "prompt_text": "うれしい", "prompt_lang": "ja"}
    for weights, message in (("one.ckpt", "不一致"), ("two.ckpt", "已更新"), ("two.ckpt", "尚未完成")):
        if message == "已更新":
            await _replace("two.ckpt")(tts, fixed)
        client._model_state_uncertain = message == "尚未完成"
        with pytest.raises(ValueError, match=message):
            await speak(tts.service, mode, {**fixed, "gpt_weights_path": str(tts.pack / weights)}, use_cache=False)
    assert len(server.spoken) == 6
    assert await client.switch_voice_profile(tts.profile) and "one.ckpt" in server.loads[-2:]
    await client.aclose()
