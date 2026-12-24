"""A line voiced in Chinese keeps its names in hanzi; a Japanese one still gets their kana readings."""

import re
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.voice_manager import VoiceManager, get_voice_manager
from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts
from tests.conftest import write_test_wav
from tests.helpers.llm_mocks import MockStreamingLLMAdapter

_KANA = re.compile(r"[ぁ-ゖァ-ヺ]")


def _assert_sent_in_chinese(engine):
    payloads = [c["payload"] for c in engine.call_history if c["endpoint"] == "/tts"]
    assert payloads and {p["text_lang"] for p in payloads} == {"zh"}
    texts = [p["text"] for p in payloads]
    assert not any(_KANA.search(t) or "天気" in t for t in texts), texts


@pytest.mark.parametrize("reply", [
    "我是绫地宁宁，你在等我吗？",
    # Every character here is also written in Japanese; only the reply as a whole is known to be Chinese.
    "四季夏目，早上好。今天天气不好。",
    '{"tts":{"speed":1,"temp":1,"emotion":"gentle"},"lines":['
    '{"zh":"七海，你来了吗？","ja":"七海，你来了吗？","emotion":"happy"}]}',
], ids=["plain", "shared-characters", "lines"])
async def test_chat_sends_names_in_hanzi(isolate_test_database, configured_voice, mock_gpt_sovits, reply):
    vm = VoiceManager(gpt_sovits_client_or_server=mock_gpt_sovits, db_path=isolate_test_database)
    svc = ChatService(tts_service=vm.tts_service, db_path=isolate_test_database)
    adapter = MockStreamingLLMAdapter(stream_chunks=[reply])
    with patch("galgame2voice.services.chat_service.get_llm_adapter", return_value=adapter):
        async for _ in svc.stream_chat(prompt="你好", session_id="s1", voice_profile_id=configured_voice.id):
            pass
    _assert_sent_in_chinese(mock_gpt_sovits)


async def test_regenerated_line_and_audition_send_names_in_hanzi(tmp_path, monkeypatch, mock_gpt_sovits):
    text = "四季夏目，早上好。"
    for name in ("v.ckpt", "v.pth"):
        (tmp_path / name).write_bytes(b"weights")
    reference = write_test_wav(tmp_path / "ref.wav", duration_sec=4.8, sample_rate=16000, amplitude=4000)
    async with get_db() as conn:
        voice = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="中文参考音色", gpt_weights_path=str(tmp_path / "v.ckpt"), sovits_weights_path=str(tmp_path / "v.pth"),
            ref_audio_path=str(reference), prompt_text="你好呀，这是参考音频。", prompt_lang="zh",
        ))
        await crud.get_or_create_session(conn, "s1")
        message = await crud.add_message(conn, MessageCreate(
            session_id="s1", role="assistant", content_chinese=text, content_japanese=text,
        ))
    client = GptSovitsClient(base_url="http://127.0.0.1:29991", server=mock_gpt_sovits)
    service = get_voice_manager().tts_service
    monkeypatch.setattr(service, "client", client)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        for path, body in (
            ("/api/voice/regenerate-line", {
                "session_id": "s1", "message_id": message.id, "line_index": 0, "text": text, "voice_profile_id": voice.id,
            }),
            (f"/api/characters/{voice.id}/voice-audition", {"emotion": "gentle", "text": text}),
        ):
            mock_gpt_sovits.call_history.clear()
            if "audition" in path:
                body["emotion"] = (await http.get(path)).json()["emotions"][0]["emotion"]
            response = await http.post(path, json=body)
            assert response.status_code == 200, response.text
            _assert_sent_in_chinese(mock_gpt_sovits)


@pytest.mark.parametrize("line,voiced", [
    ("四季夏目です", "しきなつめです"),
    # The Chinese form of the name left in a Japanese line.
    ("绫地宁宁？", "あやちねね？"),
    ("绫地宁宁、おはよう", "あやちねね、おはよう"),
    ("（夕方）おはよう", "おはよう"),
    ("【放課後の教室】ねえ", "ねえ"),
    ("（傍晚）你来了吗？", "你来了吗？"),
    # Said, not a caption.
    ("（教室？）", "教室？"),
    ("放課後、待ってるね", "放課後、待ってるね"),
])
def test_japanese_names_and_scene_captions(line, voiced):
    assert normalize_japanese_for_tts(line) == voiced
