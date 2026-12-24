"""Rebuilding the voice of one line from the conversation log."""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite
from fastapi import FastAPI, HTTPException
import httpx
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, immediate_transaction
from galgame2voice.routers import line_audio
from galgame2voice.routers.line_audio import LineAudioRequest, regenerate_line
from galgame2voice.routers.voice import router
from galgame2voice.services.voice_manager import get_voice_manager
from galgame2voice.services.voice_resolver import get_voice_resolver
from galgame2voice.utils import audio_spec
from tests.helpers.tts_stack import open_stack


@pytest.fixture
async def repair(tmp_path, monkeypatch):
    """A saved reply of two lines whose voices failed, and a second voice to speak them with."""
    async with open_stack(tmp_path, monkeypatch) as stack:
        lines = [{"index": i, "zh": f"原中文{i}", "ja": f"こんにちは{i}。", "emotion": "neutral", "act": {},
                  "audio": {"status": "failed", "chunks": []}} for i in range(2)]
        async with get_db(stack.db) as conn:
            chosen = await crud.create_voice_profile(conn, VoiceProfileCreate(
                name="当前音色", gpt_weights_path="models/synthetic.ckpt", sovits_weights_path="models/synthetic.pth",
                ref_audio_path=str(stack.pack / "joy.wav"), prompt_text="こんにちは", prompt_lang="ja"))
            message = await crud.add_message(conn, MessageCreate(
                session_id="repair-session", role="assistant", content_chinese="原中文0原中文1",
                content_japanese="こんにちは0。こんにちは1。", audio_url="/audio/old-full.wav", lines=lines))
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_voice_manager] = lambda: SimpleNamespace(tts_service=stack.service)
        body = {"session_id": "repair-session", "message_id": message.id, "line_index": 1,
                "text": lines[1]["ja"], "voice_profile_id": chosen.id}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield SimpleNamespace(**vars(stack), lines=lines, message=message, profiles=[stack.profile, chosen],
                                  body=body, client=client)


def _post(repair, body=None, **patch):
    return repair.client.post("/api/voice/regenerate-line", json={**(body or repair.body), **patch})


def _repair_files(repair):
    return list((repair.root / "audio").glob("repair_*.wav"))


async def _stored(repair, message_id):
    async with get_db(repair.db) as conn:
        return await (await conn.execute("SELECT * FROM messages WHERE id=?", (message_id,))).fetchone()


async def _execute(repair, sql, *params):
    async with get_db(repair.db) as conn:
        async with immediate_transaction(conn):
            await conn.execute(sql, params)


async def _add_message(repair, zh, ja, *, role="assistant", lines_json=None):
    """A whole-reply message; without lines_json it is one saved by a version that did not store lines."""
    async with get_db(repair.db) as conn:
        message = await crud.add_message(conn, MessageCreate(
            session_id="repair-session", role=role, content_chinese=zh, content_japanese=ja,
            audio_url="/audio/old.wav", lines=None,
        ))
    await _execute(repair, "UPDATE messages SET lines_json=? WHERE id=?", lines_json, message.id)
    return {**repair.body, "message_id": message.id, "line_index": 0, "text": ja}


async def _assert_refused(repair, response, status, body=None, before=None):
    """The reply kept its text and its old voice, and the unused new file is gone."""
    assert response.status_code == status, response.text
    message_id = (body or repair.body)["message_id"]
    if before is not None:
        assert tuple(await _stored(repair, message_id)) == tuple(before)
    assert not _repair_files(repair)
    return response.json()["detail"]


async def test_rebuilds_one_line_with_the_chosen_voice_and_keeps_the_rest(repair):
    # A nonempty but broken disk cache must not be returned by the repair.
    _, broken, _ = await repair.service.synthesize_to_file(
        repair.body["text"], {"voice_profile_id": repair.profiles[1].id})
    broken.write_bytes(b"broken cached WAV")
    repair.engine.calls.clear()
    response = await _post(repair)
    assert response.status_code == 200, response.text
    assert response.json()["persisted"] is True
    audio = response.json()["audio"]
    assert (audio["voice_profile_id"], audio["voice_name"]) == (repair.profiles[1].id, "当前音色")
    assert audio["generated_at"] > 0
    chunk = audio["chunks"][0]
    assert (chunk["line"], chunk["sentence"]) == (1, repair.body["text"])
    assert (repair.root / chunk["audio_url"].lstrip("/")).read_bytes() == repair.engine.audio
    assert [options["voice_profile_id"] for _, options in repair.engine.calls] == [repair.profiles[1].id]
    row = await _stored(repair, repair.message.id)
    assert json.loads(row["lines_json"]) == [repair.lines[0], {**repair.lines[1], "audio": audio}]
    assert row["content_chinese"] == repair.message.content_chinese and row["audio_url"] == ""

    browser_only = await _post(repair, message_id=None)
    assert browser_only.status_code == 200 and browser_only.json()["persisted"] is False
    assert tuple(await _stored(repair, repair.message.id)) == tuple(row)


async def test_reply_from_an_old_version_gets_its_first_line_record(repair, monkeypatch):
    # A star on the line that cannot follow it to the new voice does not undo the repair.
    monkeypatch.setattr(line_audio, "refresh_saved_voice", AsyncMock(side_effect=OSError("disk full")))
    body = await _add_message(repair, "旧" * 10000, "旧版の日本語セリフ。")
    response = await _post(repair, body)
    assert response.status_code == 200, response.text
    row = await _stored(repair, body["message_id"])
    assert row["audio_url"] == ""
    assert json.loads(row["lines_json"]) == [{
        "index": 0, "zh": "旧" * 10000, "ja": "旧版の日本語セリフ。", "emotion": "neutral", "act": {},
        "audio": response.json()["audio"],
    }]


@pytest.mark.parametrize("message,patch,status,hint", [
    (None, {"voice_profile_id": 99999}, 404, "所选音色已不存在"),
    (None, {"session_id": "other-session"}, 404, "已不存在"),
    (None, {"session_id": "  "}, 422, "会话编号"),
    (None, {"line_index": 99}, 404, "已不存在"),
    (None, {"text": "changed text"}, 409, "内容已变化"),
    (None, {"text": "´・ω・｀"}, 422, "没有可配音"),
    ({}, {"line_index": 1}, 404, "已不存在"),
    ({}, {"text": "違う日本語。"}, 409, "内容已变化"),
    ({"role": "user"}, {}, 404, "已不存在"),
    ({"zh": "旧" * 10001}, {}, 422, "超出单句规格"),
    ({"lines_json": "{bad json"}, {}, 422, "数据损坏"),
    ({"lines_json": '{"not": "a list"}'}, {}, 422, "数据损坏"),
    ({"lines_json": '[{"index": 0, "bad": "schema"}]'}, {}, 422, "数据损坏"),
    ({"lines_json": "[]"}, {}, 404, "已不存在"),
])
async def test_request_that_does_not_fit_the_saved_line_changes_nothing(repair, message, patch, status, hint):
    body = repair.body if message is None else await _add_message(
        repair, **{"zh": "原中文", "ja": "日本語セリフ。", **message})
    before = await _stored(repair, body["message_id"])
    assert hint in await _assert_refused(repair, await _post(repair, body, **patch), status, body, before)
    assert repair.engine.calls == []


@pytest.mark.parametrize("cause,status,hints", [
    ("lookup", 503, ["音色", "稍后重试"]),
    ("no-model", 422, ["模型", "设置中心 → 角色与会话", "导入角色包"]),
    ("no-reference", 422, ["参考音频", "＋ 新建自定义音色"]),
    ("text-only", 422, ["未配置语音权重"]),
    ("builtin", 422, ["内置文字角色"]),
    ("save", 507, ["磁盘"]),
    ("empty", 502, ["语音为空"]),
    (RuntimeError("synthetic engine unavailable"), 502, ["检查语音引擎"]),
    (ValueError("模型权重不匹配。"), 502, ["模型权重不匹配"]),
    (OSError(28, "No space left on device"), 507, ["磁盘"]),
    (RuntimeError(audio_spec.SILENT_AUDIO_ERROR), 502, [audio_spec.SILENT_AUDIO_USER_GUIDANCE_MANAGED]),
])
async def test_failure_says_what_to_do_and_keeps_the_old_voice(repair, monkeypatch, cause, status, hints):
    profile_id = repair.profiles[1].id
    changes = {"no-model": "gpt_weights_path=''", "no-reference": "ref_audio_path=''",
               "text-only": "gpt_weights_path='', sovits_weights_path='', package_id='someone'",
               "builtin": "package_id='builtin_shiori'"}
    if cause in changes:
        await _execute(repair, f"UPDATE voice_profiles SET {changes[cause]} WHERE id=?", profile_id)
    elif cause == "lookup":
        monkeypatch.setattr(get_voice_resolver(), "_fetch_raw_profile", AsyncMock(side_effect=OSError("locked")))
    elif cause == "save":
        monkeypatch.setattr(line_audio, "immediate_transaction", Mock(side_effect=OSError(28, "No space left")))
    else:
        repair.engine.synthesize = AsyncMock(side_effect=[b"" if cause == "empty" else cause])
    launch = SimpleNamespace(process=SimpleNamespace(poll=lambda: None))  # the app started this engine itself
    repair.engine.base_url = "http://127.0.0.1:9880"
    monkeypatch.setattr(line_audio, "get_engine_supervisor", lambda request=None: SimpleNamespace(
        get_managed_launch=lambda endpoint: launch))
    before = await _stored(repair, repair.message.id)
    detail = await _assert_refused(repair, await _post(repair), status, before=before)
    assert all(hint in detail for hint in hints), detail


@pytest.mark.parametrize("legacy,change,status", [
    (False, "UPDATE messages SET lines_json=replace(lines_json, '原中文0', '新中文') WHERE id=?", 200),
    (False, "UPDATE messages SET lines_json=replace(lines_json, 'failed', 'skipped') WHERE id=?", 409),
    (False, "DELETE FROM messages WHERE id=?", 404),
    (True, "UPDATE messages SET audio_url='/audio/newer.wav' WHERE id=?", 409),
    (True, "UPDATE messages SET content_chinese='新中文' WHERE id=?", 409),
    (True, "UPDATE messages SET content_japanese='新日文。' WHERE id=?", 409),
    (True, "UPDATE messages SET lines_json='[]' WHERE id=?", 409),
    (True, "DELETE FROM messages WHERE id=?", 404),
])
async def test_change_made_while_synthesizing_is_not_overwritten(repair, legacy, change, status):
    body = await _add_message(repair, "旧版中文", "旧版日文。") if legacy else repair.body
    synthesize, changed = repair.engine.synthesize, []

    async def change_meanwhile(*args, **kwargs):
        await _execute(repair, change, body["message_id"])
        changed.append(await _stored(repair, body["message_id"]))
        return await synthesize(*args, **kwargs)

    repair.engine.synthesize = change_meanwhile
    response = await _post(repair, body)
    if status == 200:
        stored = json.loads((await _stored(repair, body["message_id"]))["lines_json"])
        assert (stored[0]["zh"], stored[1]["audio"]) == ("新中文", response.json()["audio"])
        assert len(_repair_files(repair)) == 1
    elif changed[0] is None:
        await _assert_refused(repair, response, status)
        assert await _stored(repair, body["message_id"]) is None
    else:
        await _assert_refused(repair, response, status, body, changed[0])


def _regenerate(repair, disconnected, wake=None):
    """Calls the route with a browser that is gone once `disconnected()` is true."""
    async def receive():
        await (wake or asyncio.Event()).wait()
        return {"type": "http.disconnect"}

    return asyncio.create_task(regenerate_line(
        LineAudioRequest(**repair.body), SimpleNamespace(
            receive=receive, is_disconnected=AsyncMock(side_effect=disconnected)),
        SimpleNamespace(tts_service=repair.service)))


@pytest.mark.parametrize("moment", ["during synthesis", "synthesis just done", "waiting to save"])
async def test_closing_the_page_discards_the_unfinished_repair(repair, monkeypatch, moment):
    gone, stopped = asyncio.Event(), asyncio.Event()
    synthesize_to_file = repair.service.synthesize_to_file

    async def blocked(*args, **kwargs):
        gone.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def finished(*args, **kwargs):
        result = await synthesize_to_file(*args, **kwargs)
        gone.set()
        return result

    @asynccontextmanager
    async def acquired_after_disconnect(conn):
        async with immediate_transaction(conn):
            gone.set()
            yield conn

    if moment == "during synthesis":
        repair.engine.synthesize = blocked
    elif moment == "synthesis just done":
        repair.service.synthesize_to_file = finished
    else:
        monkeypatch.setattr(line_audio, "immediate_transaction", acquired_after_disconnect)
    before = await _stored(repair, repair.message.id)
    with pytest.raises(HTTPException) as error:
        await asyncio.wait_for(_regenerate(repair, gone.is_set, None if moment == "waiting to save" else gone), 5)
    assert error.value.status_code == 499
    assert stopped.is_set() is (moment == "during synthesis")
    assert not _repair_files(repair)
    assert tuple(await _stored(repair, repair.message.id)) == tuple(before)


async def test_cancellation_after_the_save_keeps_the_saved_voice(repair, monkeypatch):
    real_commit = aiosqlite.Connection.commit

    async def commit_then_cancel(conn):
        await real_commit(conn)
        operation.cancel()

    monkeypatch.setattr(aiosqlite.Connection, "commit", commit_then_cancel)
    operation = _regenerate(repair, lambda: False)
    with pytest.raises(asyncio.CancelledError):
        await operation
    monkeypatch.setattr(aiosqlite.Connection, "commit", real_commit)
    audio = json.loads((await _stored(repair, repair.message.id))["lines_json"])[1]["audio"]
    assert audio["status"] == "ready"
    assert (repair.root / audio["chunks"][0]["audio_url"].lstrip("/")).is_file()


@pytest.mark.parametrize("zh,ja,emotion,lang", [
    ("你好呀，今天过得怎么样？", "你好呀，今天过得怎么样？", None, "zh"),
    ("明白了。", "了解。", None, "ja"),
    ("你今天过得怎么样？", "你今天过得怎么样？", "gentle", "zh"),
    ("了解。", "了解。", "gentle", "ja"),
    ("真的吗？", "（叹气）本当？", "sad", "ja"),
])
async def test_line_is_read_in_the_language_it_was_written_in(repair, zh, ja, emotion, lang):
    lines = [{"index": 0, "zh": zh, "ja": ja, "emotion": emotion, "act": {},
              "audio": {"status": "failed", "chunks": []}}]
    body = await _add_message(repair, zh, ja, lines_json=json.dumps(lines) if emotion else None)
    for _ in range(2):  # the second time the line has the record the first repair wrote
        response = await _post(repair, body)
        assert response.status_code == 200, response.text
        assert repair.engine.calls[-1][1]["text_lang"] == lang


@pytest.mark.parametrize("zh,ja,lang", [("早上好。", "早上好。", "zh"), ("明白了。", "了解。", "ja"), ("早。", "おはよう。", "ja")])
async def test_voice_set_to_chinese_reads_its_chinese_lines_and_the_older_japanese_ones(repair, zh, ja, lang):
    await _execute(repair, "UPDATE voice_profiles SET voice_lang = 'zh'")
    lines = [{"index": 0, "zh": zh, "ja": ja, "emotion": "gentle", "act": {}, "audio": {"status": "failed", "chunks": []}}]
    response = await _post(repair, await _add_message(repair, zh, ja, lines_json=json.dumps(lines)))
    assert response.status_code == 200, response.text
    assert repair.engine.calls[-1][1]["text_lang"] == lang
