"""Shared by the tests about the character: a scripted model, voices, chats, packs and the built prompt."""

import json

from fastapi import APIRouter, FastAPI
import httpx

from galgame2voice.adapters.base import BaseLLMAdapter, TestResult
from galgame2voice.database import crud
from galgame2voice.main import create_app
from galgame2voice.services.chat_service import ChatService
from tests.helpers.audio import write_test_wav


class ScriptedModel(BaseLLMAdapter):
    """Answers with ``reply``, or raises it, and remembers what it was asked."""

    def __init__(self, reply: str | Exception = "") -> None:
        super().__init__(api_key="k", base_url="http://127.0.0.1:1")
        self.reply, self.asked = reply, []

    async def stream_chat(self, messages, model, temperature=1.0, **kwargs):
        self.asked = list(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        for start in range(0, len(self.reply), 16):
            yield self.reply[start:start + 16]

    async def test_connection(self, model=None):
        return TestResult(success=True, message="ok")

    async def list_models(self):
        return ["m"]


def service_with(adapter, db_path: str, **parts) -> ChatService:
    service = ChatService(db_path=db_path, **parts)

    async def active(*_, **__):
        return adapter, "m", "custom"

    service._get_active_llm_adapter = active
    return service


def browser(router: APIRouter | None = None, path: str = "") -> httpx.AsyncClient:
    """Talks to the app, or to one router alone; addresses are relative to ``path``."""
    app = FastAPI() if router else create_app()
    if router:
        app.include_router(router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://127.0.0.1:8080{path}")


def reply(zh: str, **more) -> str:
    return json.dumps({"lines": [{"zh": zh, "ja": "", "emotion": "happy", "act": {}}], **more}, ensure_ascii=False)


def done(events) -> dict:
    return next(event["data"] for event in events if event["event"] == "done")


async def add_voice(conn, name: str, persona: str = "你是{character_name}", ref_audio: str = "") -> int:
    cursor = await conn.execute(
        "INSERT INTO voice_profiles(name, system_prompt, gpt_weights_path, sovits_weights_path, ref_audio_path,"
        " prompt_text) VALUES(?, ?, 'a.ckpt', 'a.pth', ?, 'テスト')", (name, persona, ref_audio))
    await conn.commit()
    return cursor.lastrowid


async def add_chat(conn, sid, voice, *said, user="", channel="web", at="2026-12-01 12:00:00", settings="{}") -> None:
    """The player and the character take turns saying ``said``; the player begins."""
    await conn.execute(
        "INSERT OR IGNORE INTO sessions(id, voice_profile_id, user_id, channel, settings_json) VALUES(?,?,?,?,?)",
        (sid, voice, user, channel, settings))
    await conn.executemany(
        "INSERT INTO messages(session_id, role, content_chinese, created_at) VALUES(?,?,?,?)",
        [(sid, "assistant" if i % 2 else "user", text, at) for i, text in enumerate(said)])
    await conn.commit()


async def asked_model(db_path, conn, sid: str, prompt: str, *, cloud=True, offset=480) -> list:
    """The messages the model would get for ``prompt`` in the chat ``sid``."""
    session = await crud.get_session(conn, sid)
    voice = await crud.get_voice_profile(conn, session.voice_profile_id) if session.voice_profile_id else None
    return await ChatService(db_path=db_path)._prepare_messages(
        conn, sid, prompt, voice and voice.name, active_profile=voice, session=session, recall_earlier=cloud,
        utc_offset_minutes=offset)


async def system_prompt(*args, **kwargs) -> str:
    return (await asked_model(*args, **kwargs))[0].content


def write_pack(folder, name: str, behavior: dict | str | None = None, **manifest):
    write_test_wav(folder / "refs/gentle.wav", duration_sec=4.0, sample_rate=8000)
    gentle = {"audio": "refs/gentle.wav", "text": "こんにちは、今日はいい天気ですね。", "lang": "ja"}
    (folder / "manifest.json").write_text(json.dumps({
        "id": folder.name, "name": name, "default_emotion": "gentle", "system_prompt": f"你是{name}。",
        "emotions": {"gentle": gentle}, **manifest,
    }), encoding="utf-8")
    if behavior is not None:
        raw = behavior if isinstance(behavior, str) else json.dumps(behavior)
        (folder / "behavior.json").write_text(raw, encoding="utf-8")
    return folder
