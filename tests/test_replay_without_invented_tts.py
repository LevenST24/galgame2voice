"""Earlier replies are replayed without a tts block the model never wrote."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database.session import init_db
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_service import ChatService


def _service(tmp_path, db, replies, sent, monkeypatch):
    it = iter(replies)

    async def stream_chat(messages, model, temperature=1.0, **kw):
        sent.append([(m.role, m.content) for m in messages])
        reply = next(it)
        for i in range(0, len(reply), 7):
            yield reply[i:i + 7]

    adapter = SimpleNamespace(stream_chat=stream_chat, api_key="x", last_finish_reason="stop")

    async def fake_get(self, conn=None, provider_id=None):
        return adapter, "m", "custom"

    monkeypatch.setattr(ChatService, "_get_active_llm_adapter", fake_get)
    monkeypatch.setattr(StreamCoordinator, "_concat_audio_chunks", AsyncMock(return_value=""))

    async def synth(sentence, **kwargs):
        p = tmp_path / f"{kwargs['filename_prefix']}.wav"
        p.write_bytes(b"RIFF")
        return f"/audio/{p.name}", p, {}

    tts = SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synth))
    service = ChatService(db_path=db, tts_service=tts,
                          metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})))
    service._spawn_background = lambda coro: coro.close()
    return service


@pytest.mark.asyncio
async def test_replayed_reply_carries_no_tts_the_model_never_wrote(tmp_path, monkeypatch):
    db = tmp_path / "chat.db"
    await init_db(db)
    sent = []
    reply = json.dumps({"lines": [
        {"zh": "太好了！", "ja": "やったー！", "emotion": "happy"},
        {"zh": "可是……明天你就要走了。", "ja": "でも……明日にはもう行っちゃうんだね。", "emotion": "sad"},
    ]}, ensure_ascii=False)
    service = _service(tmp_path, db, [reply, reply], sent, monkeypatch)
    for prompt in ("我明天要出国了", "怎么了"):
        [e async for e in service.stream_chat(prompt, session_id="s", ai_adaptive_voice=True)]
    await service.aclose()

    system_prompt = sent[0][0][1]
    assert "tts 可省略" in system_prompt

    role, content = sent[1][-2]
    assert role == "assistant"
    replayed = json.loads(content)
    assert "tts" not in replayed
    assert [line["emotion"] for line in replayed["lines"]] == ["happy", "sad"]
