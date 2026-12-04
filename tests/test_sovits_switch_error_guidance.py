import json
import httpx
import pytest
from fastapi import HTTPException
from galgame2voice.routers.common import switch_voice_profile_or_raise
from galgame2voice.services.audio_identity import VoicePreparation
from galgame2voice.services.gpt_sovits_client import GptSovitsClient, describe_sovits_api_error, describe_tts_synthesis_error
from galgame2voice.services.voice_manager import VoiceManager

class _ErrorSovitsServer:
    def __init__(self, fail_path: str, payload: dict):
        self.fail_path, self.payload = fail_path, payload

    async def handle_request(self, method: str, path: str, params=None, json_data=None):
        if path == self.fail_path:
            return httpx.Response(400, text=json.dumps(self.payload, ensure_ascii=False))
        return httpx.Response(200, json={"message": "success"})

@pytest.mark.asyncio
@pytest.mark.parametrize("fail_path,exc_text,expected", [
    ("/set_gpt_weights", "CUDA out of memory. Tried to allocate 1.2 GiB", "显存不足"),
    ("/set_sovits_weights", "Error(s) in loading state_dict for SynthesizerTrn: size mismatch", "版本不匹配"),
    # Engine older than the weights: api_v2 reports str(KeyError(head)) or a pickle error.
    ("/set_sovits_weights", str(KeyError(b"05")), "版本不匹配"),
    ("/set_sovits_weights", str(KeyError(b"06")), "版本不匹配"),
    ("/set_sovits_weights", str(KeyError(b"04")), "版本不匹配"),
    ("/set_sovits_weights", "unpickling stack underflow", "版本不匹配"),
    ("/set_sovits_weights", "GPT_SoVITS/pretrained_models/s2Gv3.pthSoVITS v3 底模缺失，无法加载相应 LoRA 权重", "底模"),
    ("/set_refer_audio", "Reference audio is outside the 3-10 second range, please choose another one!", "3–10 秒"),
    ("/set_refer_audio", "[Errno 2] No such file or directory: 'ref.wav'", "找不到"),
])
async def test_switch_error_surfaces_actionable_chinese_guidance(tmp_path, fail_path, exc_text, expected):
    gpt, sovits, ref = tmp_path / "a.ckpt", tmp_path / "a.pth", tmp_path / "ref.wav"
    for p in (gpt, sovits, ref):
        p.write_bytes(b"stub")
    profile = {"id": 1, "name": "Test", "gpt_weights_path": str(gpt),
               "sovits_weights_path": str(sovits), "ref_audio_path": str(ref), "prompt_text": "hi"}
    client = GptSovitsClient(server=_ErrorSovitsServer(fail_path, {"message": "failed", "Exception": exc_text}))
    manager = VoiceManager(gpt_sovits_client_or_server=client, db_path=str(tmp_path / "db.sqlite"))
    with pytest.raises(HTTPException) as err:
        await switch_voice_profile_or_raise(manager, profile, force=True)
    assert err.value.status_code == 502 and expected in err.value.detail
    with pytest.raises(ValueError) as synth_err:
        await client.synthesize("こんにちは", {**profile, "voice_profile_id": 1, "_voice_preparation": VoicePreparation(name="Test")})
    assert expected in str(synth_err.value)


class _EngineOnAnotherComputer:
    """api_v2 on a LAN PC, in WSL or on the Docker host: this computer's paths don't exist there."""
    def __init__(self, failing=("/set_gpt_weights", "/set_sovits_weights", "/set_refer_audio", "/tts")):
        self.failing = failing

    async def handle_request(self, method: str, path: str, params=None, json_data=None):
        sent = params or json_data or {}
        arg = sent.get("weights_path") or sent.get("refer_audio_path") or sent.get("ref_audio_path")
        if path in self.failing:
            return httpx.Response(400, text=json.dumps({"message": "failed", "Exception": f"[Errno 2] No such file or directory: '{arg}'"}))
        return httpx.Response(200, json={"message": "success"})


def _local_voice(tmp_path, *, with_ref=True):
    gpt, sovits, ref = tmp_path / "a.ckpt", tmp_path / "a.pth", tmp_path / "ref.wav"
    for p in (gpt, sovits, ref) if with_ref else (gpt, sovits):
        p.write_bytes(b"stub")
    return {"id": 1, "name": "Test", "gpt_weights_path": str(gpt),
            "sovits_weights_path": str(sovits), "ref_audio_path": str(ref), "prompt_text": "hi"}


def _assert_engine_cannot_read_this_computer(shown: str):
    assert "被移动、改名或删除" not in shown and "重新导入角色包" not in shown
    assert "这台电脑上的音色文件" in shown and "同一台电脑" in shown


@pytest.mark.asyncio
async def test_remote_engine_missing_path_is_not_called_moved_or_deleted(tmp_path):
    profile = _local_voice(tmp_path)
    client = GptSovitsClient(base_url="http://host.docker.internal:9880", server=_EngineOnAnotherComputer())
    manager = VoiceManager(gpt_sovits_client_or_server=client, db_path=str(tmp_path / "db.sqlite"))
    with pytest.raises(HTTPException) as err:
        await switch_voice_profile_or_raise(manager, profile, force=True)
    assert err.value.status_code == 502
    _assert_engine_cannot_read_this_computer(err.value.detail)
    with pytest.raises(ValueError) as synth_err:
        await client.synthesize("こんにちは", {**profile, "voice_profile_id": 1, "_voice_preparation": VoicePreparation(name="Test")})
    _assert_engine_cannot_read_this_computer(str(synth_err.value))


@pytest.mark.asyncio
async def test_remote_engine_missing_tts_reference_is_not_called_moved_or_deleted(tmp_path):
    profile = _local_voice(tmp_path)
    client = GptSovitsClient(server=_EngineOnAnotherComputer(failing=("/tts",)))
    assert await client.switch_voice_profile(profile, force=True)
    with pytest.raises(RuntimeError) as synth_err:
        await client.synthesize("こんにちは", dict(profile))
    _assert_engine_cannot_read_this_computer(describe_tts_synthesis_error(synth_err.value))


@pytest.mark.asyncio
async def test_reference_missing_on_this_computer_still_says_moved_or_deleted(tmp_path):
    profile = _local_voice(tmp_path, with_ref=False)
    client = GptSovitsClient(server=_EngineOnAnotherComputer(failing=("/set_refer_audio",)))
    manager = VoiceManager(gpt_sovits_client_or_server=client, db_path=str(tmp_path / "db.sqlite"))
    with pytest.raises(HTTPException) as err:
        await switch_voice_profile_or_raise(manager, profile, force=True)
    assert "被移动、改名或删除" in err.value.detail and "这台电脑上的音色文件" not in err.value.detail


def test_unrelated_errno_is_not_reported_as_missing_file():
    body = json.dumps({"message": "set refer audio failed", "Exception": "[Errno 28] No space left on device"})
    assert describe_sovits_api_error(body) is None


@pytest.mark.parametrize("exc_text,expected", [
    ("Error opening '/x/ref.wav': Format not recognised.", "读不出这段参考音频"),
    ("Error opening '/x/ref.wav': Unsupported encoding.", "读不出这段参考音频"),
    ("Error opening '/x/ref.wav': Malformed file.", "读不出这段参考音频"),
    ("Error opening '/x/ref.wav': System error.", "移动、改名或删除"),
])
def test_unreadable_reference_format_is_not_reported_as_missing_file(exc_text, expected):
    body = json.dumps({"message": "tts failed", "Exception": exc_text})
    assert expected in describe_sovits_api_error(body)


@pytest.mark.parametrize("message,exc_text", [
    ("change gpt weights failed", "ValueError: unsupported pickle protocol: 5"),
    ("tts failed", "TypeError: unsupported operand type(s) for +: 'NoneType' and 'str'"),
])
def test_unrelated_unsupported_error_is_not_reported_as_bad_audio(message, exc_text):
    body = json.dumps({"message": message, "Exception": exc_text})
    assert describe_sovits_api_error(body) is None


def test_empty_or_broken_weight_file_is_not_reported_as_engine_stopped():
    body = '{"message":"change sovits weight failed","Exception":"Ran out of input"}'
    message = describe_sovits_api_error(body)
    assert message is not None and "损坏" in message and "启动语音引擎" not in message
