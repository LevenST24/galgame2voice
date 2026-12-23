"""The stand-in model and voice server that developers run instead of real ones."""

import io
import json
import wave

from fastapi.testclient import TestClient
import pytest

from scripts import dev_standins


async def no_sleep(_seconds):
    pass


def options(*arguments):
    return dev_standins.parse_args(["--seed", "7", *arguments])


@pytest.mark.parametrize("style", ["old", "lines"])
def test_stand_in_model_streams_a_whole_reply_in_small_pieces(style):
    client = TestClient(dev_standins.create_llm_app(options("--llm-format", style), sleep=no_sleep))
    assert [model["id"] for model in client.get("/v1/models").json()["data"]] == ["standin"]
    streamed = client.post("/v1/chat/completions", json={"stream": True}).text.strip().split("\n\n")
    assert streamed.pop() == "data: [DONE]"
    pieces = [json.loads(event.removeprefix("data: "))["choices"][0]["delta"].get("content", "") for event in streamed]
    canned = json.loads(dev_standins.REPLIES_PATH.read_text(encoding="utf-8"))[style]
    assert json.loads("".join(pieces)) == canned[0] and len(pieces) > 10
    whole = client.post("/v1/chat/completions", json={"stream": False}).json()
    assert json.loads(whole["choices"][0]["message"]["content"]) == canned[1]


def test_stand_in_voice_server_speaks_and_can_act_broken():
    client = TestClient(dev_standins.create_tts_app(options(), sleep=no_sleep))
    assert client.get("/set_refer_audio", params={"refer_audio_path": "ref.wav"}).status_code == 200
    assert client.get("/set_gpt_weights", params={"weights_path": "invalid"}).status_code == 400
    spoken = client.post("/tts", json={"text": "こんにちは"})
    with wave.open(io.BytesIO(spoken.content), "rb") as audio:
        assert audio.getnframes() / audio.getframerate() == pytest.approx(0.65, abs=0.01)
    for broken, status in ((["--tts-fail-rate", "1"], 500), (["--tts-offline"], 503)):
        client = TestClient(dev_standins.create_tts_app(options(*broken), sleep=no_sleep))
        assert client.post("/tts", json={"text": "こんにちは"}).status_code == status
