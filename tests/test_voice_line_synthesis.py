"""Every line is voiced by the voice it asked for, or fails with a hint that tells the player what to do."""

import asyncio
import json
from pathlib import Path
import re
import struct
from unittest.mock import MagicMock

import httpx
import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services import voice_resolver
from galgame2voice.services.gpt_sovits_client import watch_player_engine
from galgame2voice.services.gpt_sovits_errors import (
    NON_AUDIO_RESPONSE_ERROR, describe_sovits_api_error, describe_tts_synthesis_error,
)
from galgame2voice.services.gpt_sovits_payload import build_tts_payload
from galgame2voice.services.sovits_installation import save_sovits_directory
from galgame2voice.services.voice_resources import VoiceResourceGuard
from galgame2voice.utils.audio_spec import SILENT_AUDIO_ERROR
from tests.helpers.audio import make_test_wav_bytes, write_test_wav
from tests.voice_support import (
    ENGINE_URL, Engine, add_voice, engine_client, install_pack, make_engine_folder, settle, switch, use_project_root,
    voice_app,
)

LINE = "こんにちは"
MODES = pytest.mark.parametrize("mode", ["bytes", "file", "stream"])
CONNECTION_LOSS = [httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError]


@pytest.fixture
async def app(monkeypatch, tmp_path):
    use_project_root(monkeypatch, tmp_path)
    async with voice_app(monkeypatch) as app:
        app.root = tmp_path
        app.ids = {}
        for name in ("a", "b"):
            files = {"gpt_weights_path": f"voices/{name}.ckpt", "sovits_weights_path": f"voices/{name}.pth",
                     "ref_audio_path": f"voices/{name}.wav"}
            for file in files.values():
                write_test_wav(tmp_path / file, duration_sec=4, sample_rate=8000, amplitude=200)
            app.ids[name] = await add_voice(app.http, name, prompt_lang="en", text_lang="zh", **files)
        assert (await switch(app.http, app.ids["a"])).status_code == 200
        await settle(app.manager)
        app.engine.call_history.clear()
        app.engine.lines.clear()
        yield app


async def say(app, mode="bytes", text=LINE, use_cache=False, **options):
    service = app.manager.tts_service
    options = options or {"voice_profile_id": app.ids["b"]}
    if mode == "bytes":
        return await service.synthesize(text, options=options, use_cache=use_cache)
    if mode == "file":
        return (await service.synthesize_to_file(text, options=options, use_cache=use_cache))[1].read_bytes()
    return b"".join([chunk async for chunk in service.stream_tts(text, options=options, use_cache=use_cache)])


def voiced_by(app):
    """The voices whose GPT weights, SoVITS weights and reference clip spoke the lines; mixed ones show as such."""
    files = [(line.gpt, line.sovits, line.ref_audio_path) for line in app.engine.lines]
    return ["".join(sorted({re.split(r"[\\/]", path)[-1].split(".")[0] for path in paths})) for paths in files]


def endpoints(app):
    return [call["endpoint"] for call in app.engine.call_history]


@MODES
async def test_line_loads_its_own_voice_first_and_a_cached_one_needs_no_engine(app, mode):
    audio = await say(app, mode, use_cache=True)
    assert audio.startswith(b"RIFF") and voiced_by(app) == ["b"]
    line = app.engine.lines[0]
    assert (line.text, line.prompt_text, line.prompt_lang, line.text_lang) == (LINE, "bです", "en", "zh")
    assert line.streaming_mode is (mode == "stream")
    async with get_db() as conn:
        assert (await crud.get_active_voice_profile(conn)).id == app.ids["a"]
    app.engine.error = httpx.ConnectError
    assert await say(app, mode, use_cache=True) == audio


@MODES
@pytest.mark.parametrize("error", CONNECTION_LOSS)
async def test_line_after_an_engine_restart_never_uses_its_default_voice(app, mode, error):
    await say(app, mode)
    entered, release = app.engine.hold("/tts")
    pending = asyncio.create_task(say(app, mode))
    await asyncio.wait_for(entered.wait(), 5)
    handle, failed = app.engine.handle_request, []

    async def restarted(method, path, *args, **kwargs):
        response = await handle(method, path, *args, **kwargs)
        if path == "/tts" and not failed:
            failed.append(app.engine.restart())
            raise error("Synthetic restart during the line")
        return response

    app.engine.handle_request = restarted
    app.engine.lines.clear()
    release.set()
    assert (await pending).startswith(b"RIFF")
    failed.clear()
    await asyncio.gather(say(app, mode), return_exceptions=True)
    await say(app, mode)
    assert failed and set(voiced_by(app)) == {"b"}


@pytest.mark.parametrize("error", CONNECTION_LOSS)
async def test_engine_that_was_lost_or_replaced_by_another_address_gets_the_voice_again(app, error):
    app.engine.error = error
    assert (await app.client.check_health())["status"] == "unreachable"
    app.engine.error = None
    app.engine.restart()
    assert (await app.client.check_health())["connected"]
    await say(app, voice_profile_id=app.ids["a"])
    await app.client.set_base_url("http://127.0.0.1:9999")
    app.client._client = engine_client(app.engine)._client
    app.engine.restart()
    await say(app, voice_profile_id=app.ids["a"])
    assert voiced_by(app) == ["a", "a"]


async def test_engine_that_is_not_running_is_asked_only_once(app):
    asked = []

    async def refuse(method, path, *args, **kwargs):
        asked.append(path)
        raise httpx.ConnectError("All connection attempts failed") from ConnectionRefusedError(10061, "refused")

    app.engine.handle_request = refuse
    with pytest.raises(httpx.ConnectError):  # each more try costs the player about 2 s on Windows
        await app.client.synthesize(LINE)
    assert asked == ["/tts"]


@pytest.mark.parametrize("size", [1, 2, 4])
def test_one_part_at_a_time_skips_the_slower_batch_decoder(size):
    sent = build_tts_payload("今日は静かな夜だね。雨が止むまで、もう少し話そう。",
                             {"ref_audio_path": "a.wav", "text_split_method": "cut5", "batch_size": size},
                             resolve_ref_audio=lambda ref, profile_resolved=False: ref)
    assert (sent["batch_size"], sent["parallel_infer"]) == (size, size > 1)


@pytest.mark.parametrize("answer", [httpx.ReadTimeout, httpx.PoolTimeout, 503, "one stale connection"])
async def test_busy_engine_keeps_its_loaded_models(app, answer):
    handle, asked = app.engine.handle_request, []

    async def busy(method, path, *args, **kwargs):
        asked.append(path)
        if isinstance(answer, int):
            return httpx.Response(answer)
        if answer != "one stale connection":
            raise answer("Synthetic busy engine")
        if len(asked) == 1:
            raise httpx.RemoteProtocolError("Synthetic stale connection")
        return await handle(method, path, *args, **kwargs)

    app.engine.handle_request = busy
    assert (await app.client.check_health())["connected"] is (answer == "one stale connection")
    app.engine.handle_request = handle
    await say(app, voice_profile_id=app.ids["a"])
    assert endpoints(app)[-1:] == ["/tts"] and app.engine.loads() == []


async def test_switch_waits_until_the_line_being_prepared_is_spoken(app):
    entered, release = app.engine.hold("/set_gpt_weights", "b.ckpt")
    line = asyncio.create_task(say(app))
    await asyncio.wait_for(entered.wait(), 5)
    later = asyncio.create_task(switch(app.http, app.ids["a"]))
    await asyncio.sleep(0.05)
    assert not later.done()
    release.set()
    await line
    assert (await later).status_code == 200
    assert voiced_by(app)[0] == "b"


async def test_broken_stream_is_not_replayed_and_a_stopped_one_frees_the_engine(app):
    audio = make_test_wav_bytes(duration_sec=2, amplitude=600)[:8192]
    handle = app.engine.handle_request

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield audio
            if stopped:
                await asyncio.Event().wait()
            raise httpx.ReadError("Synthetic connection loss")

    async def cut_off(method, path, *args, **kwargs):
        response = await handle(method, path, *args, **kwargs)
        return httpx.Response(200, stream=Broken()) if path == "/tts" else response

    app.engine.handle_request = cut_off
    options = await app.manager.tts_service._populate_voice_profile_opts({"voice_profile_id": app.ids["b"]})
    heard, stopped = [], []
    with pytest.raises(httpx.ReadError):
        async for chunk in app.client.stream_tts(LINE, options=options):
            heard.append(chunk)
    assert b"".join(heard) == audio and len(app.engine.lines) == 1
    stopped.append(True)
    line = app.client.stream_tts(LINE, options=options)
    await anext(line)
    await line.aclose()
    assert not app.client.lock.locked()


@MODES
async def test_line_is_refused_when_its_voice_cannot_be_read_or_loaded(app, monkeypatch, mode):
    def move_engine(_guard, force=False):
        app.client.base_url = "http://127.0.0.1:9999"

    with pytest.raises(ValueError, match="空|empty after cleaning"):
        await say(app, mode, text="（笑う）", voice_profile_id=app.ids["a"])
    with monkeypatch.context() as broken:
        broken.setattr(voice_resolver.VoiceProfileResolver, "_fetch_raw_profile",
                       lambda *_args: (_ for _ in ()).throw(OSError("unreadable database")))
        for options in ({"voice_profile_id": app.ids["b"]}, {"speed_factor": 1.0}):
            with pytest.raises(ValueError, match="音色.*暂时无法读取"):
                await say(app, mode, **options)
    with monkeypatch.context() as moved:
        moved.setattr(VoiceResourceGuard, "check", move_engine)
        with pytest.raises(ValueError, match="地址.*改变"):
            await say(app, mode)
    app.client.base_url = ENGINE_URL
    assert app.engine.call_history == []
    app.engine.fail_on_step("set_sovits_weights")
    with pytest.raises(ValueError, match="没有声音"):
        await say(app, mode)
    assert "/set_sovits_weights" in endpoints(app)
    with pytest.raises(ValueError):
        await say(app, mode, voice_profile_id=9999)
    for package_id in ("ann", "bea"):
        install_pack(app.root, package_id, package_id.title(), ["shared"])
    assert (await app.http.post("/api/characters/rescan")).status_code == 200
    with pytest.raises(ValueError):
        await say(app, mode, character_name="shared")
    assert app.engine.lines == []


@MODES
async def test_reference_clip_saved_over_the_same_file_is_sent_again(app, mode):
    clip = write_test_wav(app.root / "voices" / "happy.wav", duration_sec=4)
    own = {"voice_profile_id": app.ids["a"], "ref_audio_path": str(clip)}
    await say(app, mode, **own)
    write_test_wav(clip, duration_sec=6, sample_rate=8000, amplitude=2000)
    await say(app, mode, **own)
    await say(app, mode, **own)
    assert endpoints(app) == ["/tts", "/set_refer_audio", "/tts", "/tts"]
    write_test_wav(app.root / "voices" / "a.wav", duration_sec=5, sample_rate=8000, amplitude=2000)
    assert (await switch(app.http, app.ids["a"])).status_code == 200
    assert endpoints(app)[4:5] == ["/set_refer_audio"]


async def test_voice_from_the_engine_folder_speaks_after_the_app_moved_to_a_new_folder(app, monkeypatch):
    engine = make_engine_folder(app.root / "GPT-SoVITS")
    files = {"gpt_weights_path": engine / "GPT_weights" / "m.ckpt", "ref_audio_path": engine / "output" / "m.wav",
             "sovits_weights_path": engine / "SoVITS_weights" / "m.pth"}
    for file in files.values():
        write_test_wav(file, duration_sec=4, sample_rate=8000, amplitude=200)
    mine = await add_voice(app.http, "m", **{field: str(file) for field, file in files.items()})
    (app.root / "new version").mkdir()
    use_project_root(monkeypatch, app.root / "new version")
    save_sovits_directory(app.root / "new version", str(engine))
    assert (await switch(app.http, mine)).status_code == 200
    assert Path(app.engine.current_refer_audio) == files["ref_audio_path"]
    await say(app, voice_profile_id=mine)
    line = app.engine.lines[-1]
    assert [Path(path) for path in (line.gpt, line.ref_audio_path, line.sovits)] == list(files.values())


async def test_engine_swapped_on_the_same_port_gets_the_voice_again(app, monkeypatch):
    still_loaded = []

    async def connection_check(host, port, **_kwargs):
        assert (host, port) == ("127.0.0.1", 9880)
        still_loaded.append(app.client.current_sovits_weights is not None)
        if len(still_loaded) > 3:
            raise ConnectionRefusedError
        return None, MagicMock()

    monkeypatch.setattr(asyncio, "open_connection", connection_check)
    watcher = asyncio.create_task(watch_player_engine(interval=0.01, client=app.client))
    while app.client.current_sovits_weights is not None:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    watcher.cancel()
    assert still_loaded == [True] * 5 and app.engine.call_history == []
    app.engine.restart()
    await say(app, voice_profile_id=app.ids["a"])
    assert voiced_by(app) == ["a"]


# --- What the engine answers ------------------------------------------------------------------------


def wav(silence=0.0, sound=0.5):
    samples = [0] * int(16000 * silence) + [9000] * int(16000 * sound)
    return make_test_wav_bytes(frame=struct.pack(f"<{len(samples)}h", *samples), num_frames=1, sample_rate=16000)


FLOAT_WAV = bytearray(make_test_wav_bytes(sampwidth=4, frame=struct.pack("<f", 0.25), duration_sec=0.5))
FLOAT_WAV[20] = 3  # format tag: IEEE float


@pytest.mark.parametrize("body, error", [
    (wav(silence=0.6), None),
    (bytes(FLOAT_WAV), None),
    (make_test_wav_bytes(sampwidth=1, frame=b"\x90", duration_sec=0.5), None),
    (wav(silence=3.0, sound=0.0), SILENT_AUDIO_ERROR),
    (wav(silence=0.1, sound=0.0), SILENT_AUDIO_ERROR),
    (wav()[:36] + b"LIST\x04\x00\x00\x00INFO" + wav(silence=1.0, sound=0.0)[36:], SILENT_AUDIO_ERROR),
    (b"<html>" + b"x" * 200_000, NON_AUDIO_RESPONSE_ERROR),
    (b"RIFF\x00\x00\x00\x00AVI LIST" + b"\x00" * 64, NON_AUDIO_RESPONSE_ERROR),
    (b"err", NON_AUDIO_RESPONSE_ERROR),
], ids=["leading-silence", "float", "8-bit", "silent", "short-silent", "tagged-silent", "html", "avi", "short"])
@pytest.mark.parametrize("stream", [False, True])
async def test_only_audible_audio_from_the_engine_is_passed_on(body, error, stream):
    class Pieces(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield body[:30]  # half a header, then the rest of it with half a sample
            yield body[30:45]
            yield body[45:]

    engine = Engine()

    async def answer(*_args, **_kwargs):
        return httpx.Response(200, stream=Pieces())

    engine.handle_request = answer
    client = engine_client(engine)

    async def speak():
        options = {"ref_audio_path": "dummy.wav"}
        if stream:
            return b"".join([chunk async for chunk in client.stream_tts(LINE, options=options, chunk_size=20)])
        return await client.synthesize(LINE, options=options)

    if error:
        with pytest.raises(RuntimeError) as failure:
            await speak()
        assert str(failure.value) == error
        assert describe_tts_synthesis_error(failure.value) == (error if error == NON_AUDIO_RESPONSE_ERROR else None)
    else:
        assert await speak() == body
    await client.aclose()


async def test_line_cut_short_by_the_engine_is_spoken_once_more(app):
    takes = [wav(sound=0.7), wav(sound=8.0)]
    handle = app.engine.handle_request

    async def answer(method, path, *args, **kwargs):
        response = await handle(method, path, *args, **kwargs)
        return httpx.Response(200, content=takes[len(app.engine.lines) - 1]) if path == "/tts" else response

    app.engine.handle_request = answer
    assert await say(app, text="今日はとても天気がいいので、一緒に散歩に行きませんか。", voice_profile_id=app.ids["a"]) == takes[1]


async def test_each_emotion_of_a_pack_can_be_tried_and_given_a_new_clip(app):
    package = install_pack(app.root, "ann", "Ann")
    assert (await app.http.post("/api/characters/rescan")).status_code == 200
    listed = (await app.http.get("/api/voice/profiles")).json()["profiles"]
    ann = next(row["id"] for row in listed if row["name"] == "Ann")
    clip = write_test_wav(app.root / "happy.wav", duration_sec=5, sample_rate=8000).read_bytes()
    saved = await app.http.put(f"/api/characters/{ann}/emotions", files={"audio": ("happy.wav", clip, "audio/wav")},
                               data={"emotion": "happy", "text": "やった", "lang": "ja"})
    assert saved.status_code == 200, saved.text
    tried = (await app.http.get(f"/api/characters/{ann}/voice-audition")).json()
    assert [entry["emotion"] for entry in tried["emotions"]] == ["gentle", "happy"]
    played = await app.http.post(f"/api/characters/{ann}/voice-audition", json={"emotion": "happy", "text": LINE})
    assert played.status_code == 200, played.text
    line = app.engine.lines[-1]
    assert (Path(line.gpt), line.prompt_text) == (package / "gpt.ckpt", "やった")
    assert app.root.joinpath(line.ref_audio_path).read_bytes() == clip


ENGINE_ERRORS = [
    ("CUDA out of memory. Tried to allocate 1.2 GiB", "显存不足"),
    ("std::bad_alloc", "电脑内存不足"),
    ("Error(s) in loading state_dict for SynthesizerTrn: size mismatch", "版本不匹配"),
    (str(KeyError(b"05")), "版本不匹配"),
    ("s2Gv3.pthSoVITS v3 底模缺失，无法加载相应 LoRA 权重", "底模"),
    ("Reference audio is outside the 3-10 second range, please choose another one!", "3–10 秒"),
    ("SoundfileError: Format not recognised", "格式不受支持"),
    ("text_lang: 'xx' is not supported", "语言代码"),
    ("EOFError: Ran out of input", "不完整或已损坏"),
    ("[Errno 28] No space left on device", None),
]


@pytest.mark.parametrize("exception, told", ENGINE_ERRORS)
async def test_engine_error_becomes_a_hint_on_switch_and_on_the_line(app, monkeypatch, exception, told):
    text = json.dumps({"message": "failed", "Exception": exception}, ensure_ascii=False)
    assert (describe_sovits_api_error(text) is None) == (told is None)
    told = told or "运行状态"
    handle, step = app.engine.handle_request, "/set_sovits_weights"

    async def failing(method, path, *args, **kwargs):
        if path == step:
            return httpx.Response(400, text=text)
        return await handle(method, path, *args, **kwargs)

    app.engine.handle_request = failing
    refused = await switch(app.http, app.ids["b"])
    assert refused.status_code == 502 and told in refused.json()["detail"]
    with pytest.raises(ValueError, match=told):
        await say(app)
    step = "/tts"
    for mode in ("bytes", "stream"):
        with pytest.raises(RuntimeError) as failure:
            await say(app, mode)
        assert told in (describe_tts_synthesis_error(failure.value) or "运行状态")


@pytest.mark.parametrize("case, told, wrong", [
    ("file is here", "同一台电脑", "被移动、改名或删除"),
    ("clip is gone", "被移动、改名或删除", "同一台电脑"),
    ("pack is gone", "找不到角色「b」的语音文件", "运行状态"),
])
async def test_missing_file_hint_tells_whose_computer_misses_it(app, case, told, wrong):
    steps = ["/set_gpt_weights"]
    if case == "clip is gone":
        steps = ["/set_refer_audio"]
        (app.root / "voices" / "b.wav").unlink()
    elif case == "pack is gone":
        saved = await app.http.put(f"/api/voice/profiles/{app.ids['b']}", json={
            "gpt_weights_path": "characters/b/g.ckpt", "sovits_weights_path": "characters/b/s.pth"})
        assert saved.status_code == 200
    handle = app.engine.handle_request

    async def missing(method, path, body=None, params=None):
        sent = params or body or {}
        if path in steps and re.search(r"\bb\.\w+|characters", str(sent)):
            return httpx.Response(400, json={"Exception": f"[Errno 2] No such file or directory: '{sent}'"})
        return await handle(method, path, body, params)

    app.engine.handle_request = missing
    detail = (await switch(app.http, app.ids["b"])).json()["detail"]
    with pytest.raises(ValueError) as failure:
        await say(app)
    if case == "file is here":
        steps[:] = ["/tts"]
        with pytest.raises(RuntimeError) as spoken:
            await say(app)
        assert told in describe_tts_synthesis_error(spoken.value)
    for shown in (detail, str(failure.value)):
        assert told in shown and wrong not in shown


def test_line_without_any_reference_clip_asks_for_one_and_pinned_values_win(tmp_path):
    with pytest.raises(ValueError, match="尚未配置角色包或参考音频"):
        build_tts_payload(LINE, options={})
    loaded = {"current_refer_audio": "loaded.wav", "current_refer_text": "loaded", "current_refer_language": "zh"}
    borrowed = build_tts_payload(LINE, options={"speed_factor": 1.2, "streaming_mode": True}, **loaded)
    assert (borrowed["prompt_text"], borrowed["prompt_lang"], borrowed["speed_factor"]) == ("loaded", "zh", 1.2)
    pinned = build_tts_payload(LINE, options={
        "_profile_prompt_resolved": True, "ref_audio_path": "'own.wav'", "prompt_text": "", "prompt_lang": "en",
    }, **loaded)
    assert (pinned["prompt_text"], pinned["prompt_lang"]) == ("", "en")
    assert borrowed["ref_audio_path"].endswith("loaded.wav") and pinned["ref_audio_path"].endswith("own.wav")


async def test_spoken_text_never_reaches_the_log(app, caplog):
    caplog.set_level("INFO")
    secret = "今夜は先輩とずっと一緒にいたいです"
    await say(app, text="はい")
    app.engine.error = httpx.ConnectError
    with pytest.raises((ValueError, httpx.ConnectError)):
        await say(app, text=secret)
    assert caplog.records and secret[:8] not in caplog.text
