"""Unit tests for scripts/dev_standins.py."""

import io
import json
import random
import wave

from fastapi.testclient import TestClient
import pytest

from scripts import dev_standins


async def _noop_sleep(_seconds: float) -> None:
    return None


class TestParseArgs:
    def test_defaults(self):
        opts = dev_standins.parse_args([])
        assert opts.llm_port == 18080
        assert opts.tts_port == 19880
        assert opts.llm_format == "old"
        assert opts.tts_offline is False

    def test_custom_valid_args(self):
        opts = dev_standins.parse_args([
            "--llm-port", "18081",
            "--tts-port", "19881",
            "--llm-format", "mixed",
            "--first-token-ms", "0",
            "--tokens-per-sec", "100",
            "--seed", "42",
            "--tts-latency-factor", "0",
            "--tts-base-ms", "0",
            "--tts-fail-rate", "1",
            "--tts-offline",
        ])
        assert opts.llm_port == 18081
        assert opts.tts_port == 19881
        assert opts.llm_format == "mixed"
        assert opts.seed == 42
        assert opts.tts_fail_rate == 1.0
        assert opts.tts_offline is True

    @pytest.mark.parametrize("argv", [
        ["--llm-port", "0"],
        ["--llm-port", "65536"],
        ["--tts-port", "0"],
        ["--tts-port", "65536"],
        ["--llm-port", "18080", "--tts-port", "18080"],
        ["--first-token-ms", "-1"],
        ["--first-token-ms", "nan"],
        ["--first-token-ms", "inf"],
        ["--tokens-per-sec", "0"],
        ["--tokens-per-sec", "-5"],
        ["--tts-fail-rate", "-0.1"],
        ["--tts-fail-rate", "1.1"],
        ["--tts-latency-factor", "-0.5"],
        ["--tts-base-ms", "-1"],
    ])
    def test_invalid_args_exit(self, argv):
        with pytest.raises(SystemExit):
            dev_standins.parse_args(argv)


class TestHelpersAndReplies:
    def test_encode_and_event(self):
        encoded = dev_standins.encode({"a": 1, "b": "日本語"})
        assert encoded == '{"a":1,"b":"日本語"}'
        assert dev_standins.event({"x": 2}) == 'data: {"x":2}\n\n'

    def test_split_pieces(self):
        assert dev_standins.split_pieces("", random.Random(1)) == []
        pieces = dev_standins.split_pieces("abcdefghij", random.Random(42))
        assert "".join(pieces) == "abcdefghij"
        assert all(1 <= len(p) <= 4 for p in pieces)

    def test_replies_formats(self):
        old_replies = dev_standins.Replies(dev_standins.Options(llm_format="old"))
        first = json.loads(old_replies.next())
        assert isinstance(first, dict)

        lines_replies = dev_standins.Replies(dev_standins.Options(llm_format="lines"))
        first_lines = json.loads(lines_replies.next())
        assert "lines" in first_lines

        mixed = dev_standins.Replies(dev_standins.Options(llm_format="mixed"))
        _ = json.loads(mixed.next())
        second_mixed = json.loads(mixed.next())
        assert "lines" in second_mixed

    def test_replies_broken_variants(self):
        broken = dev_standins.Replies(dev_standins.Options(llm_format="broken"))
        outputs = [broken.next() for _ in dev_standins.BROKEN_VARIANTS]
        assert outputs[0].startswith("```json\n")
        assert outputs[0].endswith("\n```")
        assert outputs[1].startswith(broken.data["broken"]["preamble"])
        assert '"ja":"' in outputs[2]
        assert '"lines":[' in outputs[3]
        assert json.loads(outputs[4])["lines"][0]["act"] == broken.data["broken"]["unknown_act"]
        missing_emotion = json.loads(outputs[5])
        assert "emotion" not in missing_emotion["tts"]
        assert outputs[6].endswith(broken.data["broken"]["trailing_text"])


class TestAudioSynthesis:
    def test_audio_duration(self):
        assert dev_standins.audio_duration("") == 0.4
        assert dev_standins.audio_duration("a") == 0.4
        assert dev_standins.audio_duration("a" * 10) == pytest.approx(1.3)

    @pytest.mark.parametrize("text", ["", "、。！？", "こんにちは世界！"])
    def test_synthesize_wav_valid_pcm(self, text):
        wav_bytes = dev_standins.synthesize_wav(text, seed=123)
        assert wav_bytes[:4] == b"RIFF"
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == dev_standins.SAMPLE_RATE
            assert wf.getnframes() > 0


class TestLlmApp:
    def test_models_json_and_stream(self):
        app = dev_standins.create_llm_app(dev_standins.Options(seed=1), sleep=_noop_sleep)
        client = TestClient(app)

        resp = client.get("/v1/models")
        assert resp.status_code == 200
        assert resp.json()["data"][0]["id"] == "standin"

        stream_resp = client.get("/v1/models?stream=true")
        assert stream_resp.status_code == 200
        assert "data: [DONE]\n\n" in stream_resp.text

    def test_chat_completions_non_stream_stream_and_bad_body(self):
        app = dev_standins.create_llm_app(
            dev_standins.Options(first_token_ms=0, tokens_per_sec=1000, seed=1),
            sleep=_noop_sleep,
        )
        client = TestClient(app)

        resp = client.post("/v1/chat/completions", json={"stream": False})
        assert resp.status_code == 200
        body = resp.json()
        assert body["object"] == "chat.completion"
        assert body["choices"][0]["finish_reason"] == "stop"

        stream_resp = client.post("/v1/chat/completions", json={"stream": True})
        assert stream_resp.status_code == 200
        assert "chat.completion.chunk" in stream_resp.text
        assert "data: [DONE]\n\n" in stream_resp.text

        bad_resp = client.post("/v1/chat/completions", json=["not", "a", "dict"])
        assert bad_resp.status_code == 400


class TestTtsApp:
    def test_offline_middleware(self):
        app = dev_standins.create_tts_app(dev_standins.Options(tts_offline=True), sleep=_noop_sleep)
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code == 503

    def test_health_and_configure(self):
        app = dev_standins.create_tts_app(dev_standins.Options(seed=1), sleep=_noop_sleep)
        client = TestClient(app)

        for path in ("/", "/health", "/control"):
            assert client.get(path).status_code == 200
            assert client.post(path).status_code == 200

        ok = client.post("/set_refer_audio", json={"refer_audio_path": "ref.wav"})
        assert ok.status_code == 200
        assert ok.json()["code"] == 0
        assert "/set_refer_audio" in app.state.engine

        bad_empty = client.get("/set_gpt_weights")
        assert bad_empty.status_code == 400

        bad_invalid = client.post("/set_sovits_weights", json={"weights_path": "invalid/path.pth"})
        assert bad_invalid.status_code == 400

    def test_tts_success_and_failures(self):
        app = dev_standins.create_tts_app(
            dev_standins.Options(seed=1, tts_base_ms=0, tts_latency_factor=0, tts_fail_rate=0),
            sleep=_noop_sleep,
        )
        client = TestClient(app)

        ok_get = client.get("/tts", params={"text": "テスト"})
        assert ok_get.status_code == 200
        assert ok_get.headers["content-type"].startswith("audio/wav")
        assert ok_get.content[:4] == b"RIFF"

        ok_post = client.post("/tts", json={"text": "こんにちは"})
        assert ok_post.status_code == 200
        assert ok_post.content[:4] == b"RIFF"

        empty_text = client.post("/tts", json={"text": "   "})
        assert empty_text.status_code == 400

        bad_json = client.post("/tts", json=["bad"])
        assert bad_json.status_code == 400

        fail_app = dev_standins.create_tts_app(
            dev_standins.Options(seed=1, tts_fail_rate=1.0),
            sleep=_noop_sleep,
        )
        fail_client = TestClient(fail_app)
        assert fail_client.post("/tts", json={"text": "fail"}).status_code == 500
