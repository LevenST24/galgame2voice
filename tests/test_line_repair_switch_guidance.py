"""A line repair that cannot load the chosen voice says why, as the chat does."""

import json

import pytest

from galgame2voice.services.gpt_sovits_client import describe_sovits_api_error
from tests.test_line_audio_regeneration import repair  # noqa: F401


@pytest.mark.asyncio
async def test_repair_surfaces_why_the_voice_could_not_be_loaded(repair):  # noqa: F811
    # What GptSovitsClient._validate_audio_options raises when the engine rejects
    # the character's weights while preparing the line (last_switch_error).
    reason = describe_sovits_api_error(json.dumps({"message": "change gpt weight failed",
                                                   "Exception": "size mismatch for model.ar_text_embedding"}))
    assert reason and "不匹配" in reason

    async def rejected(*args, **kwargs):
        raise ValueError(reason)

    repair.engine.synthesize = rejected
    response = await repair.client.post("/api/voice/regenerate-line", json=repair.body)
    detail = response.json()["detail"]
    assert response.status_code == 502 and "原音频与文字已保留" in detail
    assert reason in detail
