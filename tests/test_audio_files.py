"""Audio files as they really come: measuring clips, silence, joining a reply, and ffmpeg."""
import array
import asyncio
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import wave

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.errors import AudioTranscodeFailed, FFmpegUnavailable
from galgame2voice.main import create_app
from galgame2voice.services.chat_pipelines.audio_concat import concat_audio_chunks
from galgame2voice.services.tts_service import TtsService
from galgame2voice.utils import audio_converter, audio_spec
from tests.helpers.audio import make_test_wav_bytes, write_test_wav

MP3_FRAME_SECONDS = 1152 / 44100


def _mp3(frames):
    """MPEG-1 Layer III, 44.1 kHz, 128 kbps, mono: every third frame has a padding byte."""
    plain, padded = b"\xff\xfb\x90\xc0" + b"\x00" * 413, b"\xff\xfb\x92\xc0" + b"\x00" * 414
    return b"".join(padded if index % 3 == 2 else plain for index in range(frames))


def _xing(frames, delay_and_padding=None):
    tag = b"Xing" + (1).to_bytes(4, "big") + frames.to_bytes(4, "big")
    if delay_and_padding:
        delay, padding = delay_and_padding
        tag += b"LAME3.100" + b"\x00" * 12 + ((delay << 12) | padding).to_bytes(3, "big")
    return _mp3(1)[:21] + tag + b"\x00" * (417 - 21 - len(tag))


def _flac(seconds, rate=44100, channels=1):
    packed = (rate << 44) | ((channels - 1) << 41) | (15 << 36) | round(seconds * rate)
    info = (4096).to_bytes(2, "big") * 2 + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x00" * 16
    return b"fLaC\x80" + len(info).to_bytes(3, "big") + info


def _streamed(wav):
    """The same WAV as ffmpeg writes it to a pipe: the sizes are left as 0xFFFFFFFF."""
    data = wav.index(b"data")
    return wav[:4] + b"\xff" * 4 + wav[8:data + 4] + b"\xff" * 4 + wav[data + 8:]


def _ogg(head, granule):
    return b"OggS" + b"\x00" * 24 + head + b"OggS\x00\x04" + granule.to_bytes(8, "little") + b"\x00" * 14


WAV = make_test_wav_bytes(duration_sec=5, sample_rate=16000, amplitude=9)
VORBIS = b"\x01vorbis" + b"\x00" * 4 + b"\x01" + (32000).to_bytes(4, "little")
ID3 = b"ID3\x04\x00\x00\x00\x00\x01\x00" + b"\x00" * 128  # 128-byte tag, the size is syncsafe


@pytest.mark.parametrize("name,data,seconds,rate", [
    ("a.wav", WAV, 5, 16000), ("piped.wav", _streamed(WAV), 5, 16000),
    ("titled.wav", WAV[:36] + b"LIST\x05\x00\x00\x00title\x00" + WAV[36:], 5, 16000),
    ("a.flac", _flac(7.25), 7.25, 44100), ("unknown.flac", _flac(0), None, None),
    ("tagged.mp3", ID3 + _mp3(200) + b"TAG" + b"\x00" * 125, 200 * MP3_FRAME_SECONDS, 44100),
    ("cut.mp3", _mp3(200)[:-100], 199 * MP3_FRAME_SECONDS, 44100),
    ("xing.mp3", _xing(300) + _mp3(9), 300 * MP3_FRAME_SECONDS, 44100),
    ("lame.mp3", _xing(300, (576, 1000)) + _mp3(9), (300 * 1152 - 1576) / 44100, 44100),
    ("junk.mp3", b"\x00\x01junk" * 1000, None, None), ("broken.mp3", _mp3(50) + b"not a frame" * 50, None, None),
    ("a.ogg", _ogg(VORBIS, 160000), 5, 32000), ("a.opus", _ogg(b"OpusHead", 192000), 4, 48000),
    ("text.wav", b"not a wav file at all", None, None), ("empty.wav", b"", None, None),
], ids=lambda value: value if isinstance(value, str) else "")
async def test_clip_length_is_measured_without_extra_libraries(tmp_path, monkeypatch, name, data, seconds, rate):
    monkeypatch.setitem(sys.modules, "soundfile", None)
    path = tmp_path / name
    path.write_bytes(data)
    spec = audio_spec.probe_audio_spec(path)
    assert (spec and (spec.sample_rate, spec.channels)) == (rate and (rate, 1))
    assert (spec and spec.duration_s) == pytest.approx(seconds, abs=1e-3)
    assert await TtsService.async_get_audio_duration(path) == TtsService.get_audio_duration(path)
    if name.endswith("wav"):
        assert audio_spec.probe_audio_duration_seconds(data) == (spec and spec.duration_s)
        monkeypatch.setattr(wave, "open", MagicMock(side_effect=wave.Error("unsupported format")))
        assert audio_spec.probe_audio_duration_seconds(data) == pytest.approx(seconds, abs=1e-3)


async def test_replaced_clip_is_measured_again_and_missing_ones_have_no_length(tmp_path):
    path = write_test_wav(tmp_path / "clip.wav", duration_sec=4, amplitude=9)
    assert TtsService.get_audio_duration(path) == 4
    write_test_wav(path, duration_sec=6, amplitude=9)
    assert TtsService.get_audio_duration(path) == await TtsService.async_get_audio_duration(path) == 6
    for missing in (None, "", tmp_path / "missing.wav"):
        assert TtsService.get_audio_duration(missing) is await TtsService.async_get_audio_duration(missing) is None
        assert audio_spec.validate_reference_audio(missing)[0] is False


async def test_relative_reference_belongs_to_the_install_folder(tmp_path, monkeypatch):
    install, elsewhere = tmp_path / "install", tmp_path / "elsewhere"
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(install))
    get_settings.cache_clear()
    write_test_wav(install / "refs/x.wav", duration_sec=5, amplitude=1)
    write_test_wav(elsewhere / "refs/x.wav", duration_sec=1, amplitude=1)
    write_test_wav(elsewhere / "refs/old.wav", duration_sec=5, amplitude=1)
    monkeypatch.chdir(elsewhere)
    assert audio_spec.resolve_reference_audio_path("refs/x.wav") == str((install / "refs/x.wav").resolve())
    assert audio_spec.validate_reference_audio("refs/x.wav") == (True, "")
    assert "outside the 3~10s range" in audio_spec.validate_reference_audio(elsewhere / "refs/x.wav")[1]
    assert TtsService.get_audio_duration("refs/x.wav") == 5
    assert audio_spec.resolve_reference_audio_path("refs/old.wav") == str((elsewhere / "refs/old.wav").resolve())
    assert audio_spec.resolve_reference_audio_path("refs/none.wav") == "refs/none.wav"


LENGTH = "参考音频长 {} 秒，GPT-SoVITS 只接受 3～10 秒的参考音频，请换一段。"


@pytest.mark.parametrize("name,data,refusal", [
    ("long.wav", make_test_wav_bytes(duration_sec=12, amplitude=1), LENGTH.format("12.0")),
    ("short.wav", make_test_wav_bytes(duration_sec=1.5, amplitude=1), LENGTH.format("1.5")),
    ("long.mp3", _mp3(575), LENGTH.format("15.0")), ("short.flac", _flac(1.5), LENGTH.format("1.5")),
    ("video.wav", b"\x00\x00\x00 ftypisom" + b"\x00" * 4096, "不是真正的 .wav 音频"),
    # Frames include the encoder's padding, so a clip cut at 10 s can measure a little more: the engine decides.
    ("edge.mp3", _mp3(386), None),
    ("ok.flac", _flac(5), None), ("piped.wav", _streamed(WAV), None),
    ("unmeasured.mp3", ID3[:10] + b"\x00" * 64, None), ("unmeasured.ogg", b"OggS\x00\x02" + b"\x00" * 64, None),
], ids=lambda value: value if isinstance(value, str) and "." in value[-5:] else "")
async def test_saving_a_voice_refuses_clips_the_engine_would_refuse(name, data, refusal):
    folder = get_settings().data_dir / "clips"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)
    (folder / "good.wav").write_bytes(WAV)
    voice = {"name": "测试音色", "gpt_weights_path": "weights/test.ckpt", "sovits_weights_path": "weights/test.pth",
             "ref_audio_path": str(folder / "good.wav"), "prompt_text": "こんにちは"}
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        saved = await client.post("/api/voice/profiles", json=voice)
        assert saved.status_code == 201, saved.text
        clip = {"ref_audio_path": str(folder / name)}
        created = await client.post("/api/voice/profiles", json={**voice, **clip, "name": "另一个"})
        updated = await client.put(f"/api/voice/profiles/{saved.json()['id']}", json=clip)
    for response, status in ((created, 201), (updated, 200)):
        assert response.status_code == (422 if refusal else status), response.text
        assert not refusal or refusal in response.json()["detail"]


def _wav_of(samples, bits=16, audio_format=1, extensible=False):
    block = bits // 8
    fmt = struct.pack("<HHIIHH", 0xFFFE if extensible else audio_format, 1, 32000, 32000 * block, block, bits)
    if extensible:
        fmt += struct.pack("<HHIH", 22, bits, 0, audio_format) + bytes.fromhex("000000001000800000aa00389b71")
    chunks = b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(samples)) + samples
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks


@pytest.mark.parametrize("extensible", [False, True])
@pytest.mark.parametrize("samples,bits,audio_format,peak", [
    (b"\x00\x00" * 1600, 16, 1, 0.0), (struct.pack("<h", 16384) * 1600, 16, 1, 0.5),
    (b"\x00\x00" * 4000 + b"\x01\x00" + b"\x00\x00" * 9, 16, 1, 1 / 32768),
    (struct.pack("<4f", 0, -0.0, 0, -0.0), 32, 3, 0.0), (struct.pack("<4f", 0, -0.0, 0.25, 0), 32, 3, 0.25),
    (b"\x80\x00\x00\x00" * 4, 32, 3, 1.8e-43),  # a tiny value made of the bytes that also spell -0.0
    (b"\x00" * 16, 32, 3, 0.0), (b"", 16, 1, None), (b"\x00" * 60, 24, 1, None),
])
def test_only_an_all_zero_clip_counts_as_silent(samples, bits, audio_format, peak, extensible):
    wav = _wav_of(samples, bits, audio_format, extensible)
    assert audio_spec.is_silent_audio(wav) is (peak == 0.0)
    assert audio_spec.wav_peak_amplitude(wav) == (peak if peak is None else pytest.approx(peak))
    assert audio_spec.is_silent_audio(wav[:20]) is audio_spec.is_silent_audio(b"not a wav at all" * 9) is False


@pytest.mark.parametrize("text,seconds,speed,pause,cut_off", [
    # Lengths measured on GPT-SoVITS v2ProPlus.
    ("ふーん、そうなんだ。別に興味ないけど。", 1.82, 0.94, 0.28, True),
    ("ふーん、そうなんだ。別に興味ないけど。", 5.02, 0.94, 0.28, False),
    ("雨が止むまで、もう少しここで話していかない？", 0.72, 1.0, 0.28, True),
    ("……ばか。", 0.84, 1.06, 0.28, False),
    ("OK!", 0.4, 1.0, 0.3, False),  # nothing to count: the length says nothing about the line
])
def test_speech_that_ends_after_its_first_syllables_is_noticed(text, seconds, speed, pause, cut_off):
    wav = make_test_wav_bytes(duration_sec=seconds, sample_rate=44100, amplitude=4000)
    assert audio_spec.speech_is_cut_off(wav, text, speed_factor=speed, trailing_pause=pause) is cut_off


async def test_reply_audio_is_its_lines_in_order_without_clicks(tmp_path, monkeypatch):
    def chunk(name, amplitude, **kwargs):
        kwargs = {"num_frames": 400, "sample_rate": 1000, **kwargs}
        path = write_test_wav(tmp_path / name, amplitude=amplitude, **kwargs)
        return {"audio_url": f"/audio/{name}", "local_path": str(path)}

    first, second = chunk("a.wav", 4000), chunk("b.wav", 8000)
    (tmp_path / "broken.wav").write_bytes(b"not a wav")
    unusable = [chunk("other_rate.wav", 1, sample_rate=2000), chunk("silent.wav", 1, num_frames=0),
                *({"audio_url": f"/audio/{name}", "local_path": str(tmp_path / name)}
                  for name in ("broken.wav", "gone.wav"))]
    before = set(tmp_path.iterdir())
    assert await concat_audio_chunks([], audio_dir=tmp_path) == ""
    assert await concat_audio_chunks([first], audio_dir=tmp_path) == "/audio/a.wav"
    assert await concat_audio_chunks(unusable[2:], audio_dir=tmp_path) == "/audio/broken.wav"
    with monkeypatch.context() as fault:
        fault.setattr(wave.Wave_write, "writeframes", MagicMock(side_effect=OSError("disk full")))
        assert await concat_audio_chunks([first, second], audio_dir=tmp_path) == "/audio/a.wav"
    assert set(tmp_path.iterdir()) == before

    for pause, frames in ((0.05, 50), (0, 0)):
        url = await concat_audio_chunks([first, *unusable[1:], unusable[0], second], audio_dir=tmp_path,
                                        pause_duration=pause)
        assert url.startswith("/audio/full_")
        with wave.open(str(tmp_path / url.rsplit("/", 1)[1]), "rb") as joined:
            assert (joined.getnchannels(), joined.getsampwidth(), joined.getframerate()) == (1, 2, 1000)
            samples = array.array("h", joined.readframes(joined.getnframes()))
        assert len(samples) == 800 + 2 * frames and not any(samples[400:-400])
        assert (samples[200], samples[-200]) == (4000, 8000)
        assert samples[0] == samples[399] == samples[-400] == samples[-1] == 0


EXE = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"


def _program(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    path.chmod(0o755)
    return path


@pytest.fixture
def clean_ffmpeg(monkeypatch, tmp_path):
    """No ffmpeg anywhere but the one shipped with the app; temporary files go to an empty folder."""
    audio_converter.reset_ffmpeg_cache()
    for name in ("FFMPEG_PATH", "FFMPEG_BIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("galgame2voice.runtime_paths.get_install_root", lambda: tmp_path / "install")
    monkeypatch.setattr(get_settings(), "project_root", tmp_path / "project")
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(sys, "base_prefix", "/usr")  # the system's own folder is searched last
    (tmp_path / "temp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    yield tmp_path
    audio_converter.reset_ffmpeg_cache()


@pytest.mark.requires_piped_subprocess
async def test_real_ffmpeg_turns_speech_into_a_voice_message(clean_ffmpeg):
    ogg = await audio_converter.convert_wav_to_ogg(WAV)
    assert ogg.startswith(b"OggS") and b"OpusHead" in ogg
    assert audio_spec.probe_audio_duration_seconds(ogg) == pytest.approx(5, abs=0.1)
    assert await audio_converter.convert_wav_to_ogg(ogg) == ogg
    with pytest.raises(ValueError, match="Audio conversion failed"):
        await audio_converter.convert_wav_to_ogg(WAV[:12] + b"garbage" * 20)
    for not_audio in (b"", b"RIFFshort", b"\x89PNG\r\n\x1a\n" + b"\x00" * 30, b'{"json_error": "bad"}'):
        with pytest.raises(ValueError, match="empty|unsupported"):
            await audio_converter.convert_wav_to_ogg(not_audio)
    assert list((clean_ffmpeg / "temp").iterdir()) == []


@pytest.mark.requires_piped_subprocess
@pytest.mark.parametrize("stop", ["timeout", "cancel"])
async def test_stuck_ffmpeg_is_killed_and_its_files_removed(clean_ffmpeg, monkeypatch, stop):
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.Event().wait()

    process = SimpleNamespace(communicate=hang, kill=MagicMock(), wait=AsyncMock())
    execute = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", execute)
    program = str(_program(clean_ffmpeg / EXE))
    task = asyncio.create_task(audio_converter.convert_wav_to_ogg(
        WAV, ffmpeg_path=program, timeout=0.05 if stop == "timeout" else 30))
    await asyncio.wait_for(started.wait(), 5)
    if stop == "cancel":
        task.cancel()
    with pytest.raises(asyncio.CancelledError if stop == "cancel" else AudioTranscodeFailed):
        await asyncio.wait_for(task, 5)
    assert execute.call_args.args[:2] == (program, "-nostdin")
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()
    assert list((clean_ffmpeg / "temp").iterdir()) == []


@pytest.mark.requires_piped_subprocess
def test_ffmpeg_is_taken_from_the_setting_then_the_app_then_the_system(clean_ffmpeg, monkeypatch, caplog):
    def found():
        audio_converter.reset_ffmpeg_cache()
        program = audio_converter.find_ffmpeg()
        return program and Path(program).resolve()

    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)
    assert found() is None and not audio_converter.is_ffmpeg_available()
    folders = ("system", "venv/" + ("Scripts" if sys.platform == "win32" else "bin"), "project/tools",
               "install/ffmpeg", "unzipped/bin")
    programs = [_program(clean_ffmpeg / folder / EXE) for folder in folders]
    for program in programs:
        program.unlink()
    monkeypatch.setenv("PATH", str(clean_ffmpeg / "system"))
    for program in programs[:4]:  # each place is preferred to the ones before it
        _program(program)
        assert found() == program.resolve()
    exe = _program(programs[4])
    for value in (exe, exe.parent, exe.parent.parent, f'"{exe}"'):  # also with the quotes of "Copy as path"
        monkeypatch.setenv("FFMPEG_PATH", str(value))
        assert found() == exe.resolve()
    monkeypatch.setenv("FFMPEG_PATH", str(clean_ffmpeg / "missing"))
    assert found() == programs[3].resolve()
    assert "does not point to ffmpeg" in caplog.text
    assert Path(audio_converter.find_ffmpeg(str(exe))).resolve() == exe.resolve()
    assert audio_converter.find_ffmpeg(str(clean_ffmpeg / "missing")) is None


@pytest.mark.requires_piped_subprocess
async def test_missing_ffmpeg_is_reported_as_a_missing_program(clean_ffmpeg, monkeypatch):
    for shipped in (MagicMock(side_effect=OSError("DLL missing")), MagicMock(return_value="/no/such/ffmpeg")):
        monkeypatch.setitem(sys.modules, "imageio_ffmpeg", SimpleNamespace(get_ffmpeg_exe=shipped))
        with pytest.raises(FFmpegUnavailable, match="ffmpeg executable not found"):
            await audio_converter.convert_wav_to_ogg(WAV)
