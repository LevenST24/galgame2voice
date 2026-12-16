"""Integration tests for scripts/dev_standins.py and scripts/tools/character_packager.py."""

from __future__ import annotations

import io
import json
import sys
import wave
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts import dev_standins  # noqa: E402
from scripts.tools import character_packager  # noqa: E402


async def _noop_sleep(_seconds: float) -> None:
    return None


def _make_wav_bytes(duration_sec: float = 3.5, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    n_frames = int(duration_sec * sample_rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)
    return buf.getvalue()


def _create_valid_character_dir(base_dir: Path, name: str = "TestChar") -> Path:
    char_dir = base_dir / name
    audio_dir = char_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    wav_path = audio_dir / "neutral.wav"
    wav_path.write_bytes(_make_wav_bytes(3.5))

    manifest = {
        "id": "test_char",
        "name": name,
        "version": "1.0.0",
        "emotions": {
            "neutral": {
                "audio": "audio/neutral.wav",
                "text": "こんにちは、テストです。",
            }
        },
    }
    (char_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return char_dir


# ---------------------------------------------------------------------------
# scripts/dev_standins.py tests
# ---------------------------------------------------------------------------


class TestDevStandinsLLM:
    def test_models_endpoint_json_and_stream(self) -> None:
        opts = dev_standins.Options(seed=42)
        app = dev_standins.create_llm_app(opts, sleep=_noop_sleep)
        client = TestClient(app)

        resp = client.get("/v1/models")
        assert resp.status_code == 200
        body = resp.json()
        assert body["object"] == "list"
        assert body["data"][0]["id"] == "standin"

        stream_resp = client.get("/v1/models?stream=true")
        assert stream_resp.status_code == 200
        assert "text/event-stream" in stream_resp.headers["content-type"]
        assert "data: [DONE]" in stream_resp.text

    @pytest.mark.parametrize("llm_format", ["old", "lines", "mixed"])
    def test_chat_completions_non_streaming(self, llm_format: str) -> None:
        opts = dev_standins.Options(llm_format=llm_format, seed=7)
        app = dev_standins.create_llm_app(opts, sleep=_noop_sleep)
        client = TestClient(app)

        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}], "stream": False},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["object"] == "chat.completion"
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        assert isinstance(parsed, dict)

    def test_chat_completions_streaming(self) -> None:
        opts = dev_standins.Options(llm_format="old", seed=123)
        app = dev_standins.create_llm_app(opts, sleep=_noop_sleep)
        client = TestClient(app)

        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        lines = [line for line in resp.text.splitlines() if line.startswith("data: ")]
        assert lines[-1] == "data: [DONE]"
        assert len(lines) >= 3

    def test_chat_completions_rejects_non_dict_payload(self) -> None:
        opts = dev_standins.Options()
        app = dev_standins.create_llm_app(opts, sleep=_noop_sleep)
        client = TestClient(app)

        resp = client.post("/v1/chat/completions", json=["not", "a", "dict"])
        assert resp.status_code == 400

    def test_replies_broken_mode_cycles_all_variants(self) -> None:
        opts = dev_standins.Options(llm_format="broken")
        replies = dev_standins.Replies(opts)
        outputs = [replies.next() for _ in range(len(dev_standins.BROKEN_VARIANTS))]
        assert outputs[0].startswith("```json\n")
        assert len(outputs) == len(dev_standins.BROKEN_VARIANTS)


class TestDevStandinsTTS:
    def test_health_and_control_endpoints(self) -> None:
        opts = dev_standins.Options(seed=1)
        app = dev_standins.create_tts_app(opts, sleep=_noop_sleep)
        client = TestClient(app)

        for path in ("/", "/health", "/control"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert resp.json()["status"] == "running"

    def test_configure_endpoints_validation(self) -> None:
        opts = dev_standins.Options()
        app = dev_standins.create_tts_app(opts, sleep=_noop_sleep)
        client = TestClient(app)

        assert client.post("/set_gpt_weights", json={"weights_path": "ok.ckpt"}).status_code == 200
        assert client.post("/set_sovits_weights", json={"weights_path": "invalid.pth"}).status_code == 400
        assert client.post("/set_refer_audio", json={"refer_audio_path": ""}).status_code == 400
        assert client.get("/set_refer_audio", params={"refer_audio_path": "ref.wav"}).status_code == 200

    def test_tts_synthesis_and_failure_modes(self) -> None:
        opts = dev_standins.Options(seed=99)
        app = dev_standins.create_tts_app(opts, sleep=_noop_sleep)
        client = TestClient(app)

        resp = client.post("/tts", json={"text": "こんにちは"})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "audio/wav"
        assert resp.content[:4] == b"RIFF"
        assert resp.content[8:12] == b"WAVE"

        empty_resp = client.get("/tts", params={"text": "   "})
        assert empty_resp.status_code == 400

        fail_app = dev_standins.create_tts_app(
            dev_standins.Options(tts_fail_rate=1.0, seed=1),
            sleep=_noop_sleep,
        )
        assert TestClient(fail_app).post("/tts", json={"text": "hello"}).status_code == 500

        offline_app = dev_standins.create_tts_app(
            dev_standins.Options(tts_offline=True),
            sleep=_noop_sleep,
        )
        assert TestClient(offline_app).get("/health").status_code == 503


def test_parse_args_validation() -> None:
    opts = dev_standins.parse_args(["--llm-port", "18081", "--tts-port", "19881", "--tts-offline"])
    assert opts.llm_port == 18081
    assert opts.tts_port == 19881
    assert opts.tts_offline is True

    with pytest.raises(SystemExit):
        dev_standins.parse_args(["--llm-port", "0"])

    with pytest.raises(SystemExit):
        dev_standins.parse_args(["--llm-port", "9000", "--tts-port", "9000"])


# ---------------------------------------------------------------------------
# scripts/tools/character_packager.py tests
# ---------------------------------------------------------------------------


class TestCharacterPackager:
    def test_validate_valid_and_missing_dir(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist"
        assert character_packager.cmd_validate(missing) == 1

        char_dir = _create_valid_character_dir(tmp_path, "ValidChar")
        assert character_packager.cmd_validate(char_dir) == 0

    def test_pack_creates_clean_zip_and_excludes_ignored(self, tmp_path: Path) -> None:
        char_dir = _create_valid_character_dir(tmp_path, "PackChar")
        (char_dir / "__pycache__").mkdir()
        (char_dir / "__pycache__" / "mod.pyc").write_bytes(b"pyc")
        (char_dir / ".DS_Store").write_bytes(b"junk")
        (char_dir / "temp.tmp").write_bytes(b"tmp")

        out_zip = char_dir / "inside_output.zip"
        assert character_packager.cmd_pack(char_dir, out_zip) == 0
        assert out_zip.is_file()

        with zipfile.ZipFile(out_zip, "r") as zf:
            names = set(zf.namelist())
        assert "manifest.json" in names
        assert "audio/neutral.wav" in names
        assert "inside_output.zip" not in names
        assert not any("__pycache__" in n or n.endswith(".tmp") or ".DS_Store" in n for n in names)

    def test_pack_invalid_requires_force(self, tmp_path: Path) -> None:
        bad_dir = tmp_path / "BadChar"
        bad_dir.mkdir()
        (bad_dir / "notes.txt").write_text("no manifest", encoding="utf-8")

        out_zip = tmp_path / "bad.zip"
        assert character_packager.cmd_pack(bad_dir, out_zip, force=False) == 1
        assert not out_zip.exists()

        assert character_packager.cmd_pack(bad_dir, out_zip, force=True) == 0
        assert out_zip.is_file()

    def test_install_valid_zip_and_rejects_zip_slip(self, tmp_path: Path) -> None:
        char_dir = _create_valid_character_dir(tmp_path / "src", "InstallChar")
        zip_path = tmp_path / "install_char.zip"
        assert character_packager.cmd_pack(char_dir, zip_path) == 0

        target_dir = tmp_path / "installed"
        assert character_packager.cmd_install(zip_path, target_dir) == 0
        assert (target_dir / "InstallChar" / "manifest.json").is_file()
        assert (target_dir / "InstallChar" / "audio" / "neutral.wav").is_file()

        slip_zip = tmp_path / "slip.zip"
        with zipfile.ZipFile(slip_zip, "w") as zf:
            zf.writestr("../escape.txt", "evil")
        assert character_packager.cmd_install(slip_zip, target_dir) == 1
        assert not (tmp_path / "escape.txt").exists()

    def test_install_missing_manifest_returns_error(self, tmp_path: Path) -> None:
        no_manifest_zip = tmp_path / "no_manifest.zip"
        with zipfile.ZipFile(no_manifest_zip, "w") as zf:
            zf.writestr("readme.txt", "hello")
        assert character_packager.cmd_install(no_manifest_zip, tmp_path / "dest") == 1
