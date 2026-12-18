"""Unit tests for galgame2voice.services.gpt_sovits_switching."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from galgame2voice.services.audio_identity import SourceFile
from galgame2voice.services.gpt_sovits_payload import ENDPOINT_SET_GPT_WEIGHTS
from galgame2voice.services.gpt_sovits_switching import GptSovitsModelSwitchMixin


@dataclass
class DummyProfile:
    name: str
    gpt_weights_path: str
    sovits_weights_path: str
    refer_audio_path: str
    refer_text: str = "hello"
    refer_language: str = "ja"


class DummySwitchClient(GptSovitsModelSwitchMixin):
    def __init__(self) -> None:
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
        self._request = AsyncMock()


def _resp(status_code: int = 200, text: str = "ok") -> httpx.Response:
    return httpx.Response(status_code=status_code, text=text)


def _make_profile(tmp_path: Path, prefix: str = "p1") -> DummyProfile:
    gpt = tmp_path / f"{prefix}.ckpt"
    sovits = tmp_path / f"{prefix}.pth"
    ref = tmp_path / f"{prefix}.wav"
    gpt.write_bytes(b"gpt-" + prefix.encode())
    sovits.write_bytes(b"sovits-" + prefix.encode())
    ref.write_bytes(b"RIFF" + prefix.encode())
    return DummyProfile(
        name=prefix,
        gpt_weights_path=str(gpt),
        sovits_weights_path=str(sovits),
        refer_audio_path=str(ref),
    )


@pytest.mark.asyncio
async def test_request_model_state_generation_mismatch_before_and_after() -> None:
    client = DummySwitchClient()
    with pytest.raises(ValueError, match="语音引擎已切换或重启"):
        await client._request_model_state(ENDPOINT_SET_GPT_WEIGHTS, {}, generation=2)
    assert client._model_state_revision == 0

    async def mutate_generation(*_args, **_kwargs) -> httpx.Response:
        client._endpoint_generation = 99
        return _resp(200)

    client._request.side_effect = mutate_generation
    with pytest.raises(ValueError, match="语音引擎已切换或重启"):
        await client._request_model_state(ENDPOINT_SET_GPT_WEIGHTS, {}, generation=1)
    assert client._model_state_revision == 2


@pytest.mark.asyncio
async def test_set_weights_success_failure_and_exception(tmp_path: Path) -> None:
    client = DummySwitchClient()
    profile = _make_profile(tmp_path)

    client._request.return_value = _resp(200)
    assert await client.set_gpt_weights(profile.gpt_weights_path) is True
    assert client.current_gpt_weights == profile.gpt_weights_path
    assert client._loaded_gpt_source == SourceFile.capture(profile.gpt_weights_path)
    assert client._model_state_uncertain is False

    client._request.return_value = _resp(500, "boom")
    assert await client.set_sovits_weights(profile.sovits_weights_path) is False
    assert client.current_sovits_weights is None
    assert client._model_state_uncertain is True

    client.active_profile = profile
    client._request.side_effect = RuntimeError("network down")
    with pytest.raises(RuntimeError, match="network down"):
        await client.set_gpt_weights(profile.gpt_weights_path)
    assert client._model_state_uncertain is True
    assert client.active_profile is None


def test_models_unchanged_and_loads_new_weights(tmp_path: Path) -> None:
    client = DummySwitchClient()
    profile = _make_profile(tmp_path)

    assert client.models_unchanged() is True
    client.current_gpt_weights = profile.gpt_weights_path
    client._loaded_gpt_source = SourceFile.capture(profile.gpt_weights_path)
    client.current_sovits_weights = profile.sovits_weights_path
    client._loaded_sovits_source = SourceFile.capture(profile.sovits_weights_path)
    client.current_refer_audio = profile.refer_audio_path
    client._loaded_refer_source = SourceFile.capture(profile.refer_audio_path, audio=True)

    assert client.models_unchanged() is True
    assert client.loads_new_weights(profile) is False
    assert client.loads_new_weights(profile, force=True) is True

    # Mutating file on disk invalidates cached source
    Path(profile.gpt_weights_path).write_bytes(b"changed-gpt-bytes")
    assert client.models_unchanged() is False
    assert client.loads_new_weights(profile) is True

    client._model_state_uncertain = True
    assert client.models_unchanged() is False
    assert client.loads_new_weights(object()) is True


@pytest.mark.asyncio
async def test_set_refer_audio_success_and_failure(tmp_path: Path) -> None:
    client = DummySwitchClient()
    profile = _make_profile(tmp_path)

    client._request.return_value = _resp(200)
    ok = await client.set_refer_audio(profile.refer_audio_path, "hi", "zh")
    assert ok is True
    assert client.current_refer_audio == profile.refer_audio_path
    assert client.current_refer_text == "hi"
    assert client.current_refer_language == "zh"

    client._request.return_value = _resp(400, "bad audio")
    assert await client.set_refer_audio(profile.refer_audio_path) is False


@pytest.mark.asyncio
async def test_switch_voice_profile_success_and_skip_unchanged(tmp_path: Path) -> None:
    client = DummySwitchClient()
    profile = _make_profile(tmp_path)
    client._request.return_value = _resp(200)

    assert await client.switch_voice_profile(profile) is True
    assert client.active_profile is profile
    assert client._model_state_uncertain is False
    assert client.is_switching is False
    assert client._request.await_count == 3

    # Second switch to same profile skips all 3 HTTP calls
    client._request.reset_mock()
    assert await client.switch_voice_profile(profile) is True
    assert client._request.await_count == 0

    # force=True executes all 3 HTTP calls again
    assert await client.switch_voice_profile(profile, force=True) is True
    assert client._request.await_count == 3


@pytest.mark.asyncio
async def test_switch_voice_profile_step_failures_and_rollback(tmp_path: Path) -> None:
    client = DummySwitchClient()
    prev = _make_profile(tmp_path, "prev")
    nxt = _make_profile(tmp_path, "nxt")

    # Seed previous active profile
    client._request.return_value = _resp(200)
    assert await client.switch_voice_profile(prev) is True

    # Step 1 failure: no rollback calls
    client._request.reset_mock()
    client._request.return_value = _resp(500, "gpt err")
    assert await client.switch_voice_profile(nxt) is False
    assert client._request.await_count == 1

    # Step 2 failure: rolls back GPT
    client._request.reset_mock()
    client._request.side_effect = [_resp(200), _resp(500, "sovits err"), _resp(200)]
    assert await client.switch_voice_profile(nxt, force=True) is False
    assert client._request.await_count == 3
    assert client.current_gpt_weights == prev.gpt_weights_path

    # Step 3 failure: rolls back SoVITS, GPT, and refer audio
    client._request.reset_mock()
    client._request.side_effect = [
        _resp(200),
        _resp(200),
        _resp(500, "refer err"),
        _resp(200),
        _resp(200),
        _resp(200),
    ]
    assert await client.switch_voice_profile(nxt, force=True) is False
    assert client._request.await_count == 6
    assert client.current_refer_audio == prev.refer_audio_path


@pytest.mark.asyncio
async def test_switch_voice_profile_cancellation_and_exception_paths(tmp_path: Path) -> None:
    client = DummySwitchClient()
    prev = _make_profile(tmp_path, "prev")
    nxt = _make_profile(tmp_path, "nxt")
    client.active_profile = prev

    # CancelledError after engine mutated marks state uncertain and clears active_profile
    client._request.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await client.switch_voice_profile(nxt)
    assert client._model_state_uncertain is True
    assert client.active_profile is None
    assert client.is_switching is False

    # Exception when rollback itself fails marks state uncertain
    client.active_profile = prev
    client._model_state_uncertain = False
    client._request.side_effect = [RuntimeError("boom"), _resp(500, "rollback fail")]
    assert await client.switch_voice_profile(nxt, force=True) is False
    assert client._model_state_uncertain is True
    assert client.active_profile is None

    # Exception after generation changed skips rollback
    client.active_profile = prev

    async def fail_with_gen_bump(*_args, **_kwargs):
        client._endpoint_generation += 1
        raise RuntimeError("restarted")

    client._request.side_effect = fail_with_gen_bump
    assert await client.switch_voice_profile(nxt, force=True) is False
    assert client._model_state_uncertain is True
    assert client.active_profile is None
