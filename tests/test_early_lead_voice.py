"""The lead line's voice starts once its text and emotion are written, before the model finishes its act."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.line_scanner import LineScanner
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
from galgame2voice.utils.text_splitter import split_lead_voice_clauses

HEAD = '{"lines": [{"zh": "早上好。", "ja": "おはよう。", "emotion": "happy"'
LONG = "おはようございます、先輩！今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"
ACT = ', "act": {"face": "微笑", "pose": "a"}}'


class _Engine:
    """Stands in for the voice service; ``release`` holds every synthesis until the test lets it go."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.calls: list[tuple[str, str | None]] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.cancelled = 0

    async def synthesize_to_file(self, sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        self.calls.append((sentence, (options or {}).get("emotion")))
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        path = self.folder / f"{filename_prefix}.wav"
        path.write_bytes(b"RIFF")
        return f"/audio/{path.name}", path, 4


async def _coordinator(tmp_path: Path, engine: _Engine, tokens, **kwargs) -> StreamCoordinator:
    db_path = tmp_path / "early.db"
    await init_db(db_path)
    async with get_db(db_path) as conn:
        user_msg = await crud.add_message(conn, MessageCreate(session_id="early", role="user", content_chinese="你好"))
    return StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="early",
        prompt="hi",
        user_msg=user_msg,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=engine.synthesize_to_file),
        db_path=str(db_path),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
        **kwargs,
    )


def _ready(events: list[dict]) -> list[int]:
    return [e["data"]["line"] for e in events if e.get("event") == "line_audio" and e["data"]["status"] == "ready"]


async def test_lead_voice_starts_while_the_model_still_writes_the_act(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)
    started_before_act: list[bool] = []

    async def tokens(*_args, **_kwargs):
        yield HEAD
        yield ","
        try:
            await asyncio.wait_for(engine.started.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
        started_before_act.append(engine.started.is_set())
        yield ACT[1:]
        yield ', {"zh": "走吧。", "ja": "行こう。", "emotion": "gentle", "act": {}}]}'

    events = [event async for event in await _coordinator(tmp_path, engine, tokens)]

    assert started_before_act == [True]
    assert engine.calls == [("おはよう。", "happy"), ("行こう。", "gentle")], "each line is voiced exactly once"
    assert _ready(events) == [0, 1]


async def test_line_that_ends_up_different_is_voiced_as_finally_written(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)
    engine.release.clear()

    async def tokens(*_args, **_kwargs):
        yield HEAD + ","
        await asyncio.wait_for(engine.started.wait(), timeout=2)
        yield ' "ja": "こんばんは。"}]}'
        engine.started.clear()
        await asyncio.wait_for(engine.started.wait(), timeout=2)
        engine.release.set()

    events = [event async for event in await _coordinator(tmp_path, engine, tokens)]

    assert [sentence for sentence, _ in engine.calls] == ["おはよう。", "こんばんは。"]
    assert engine.cancelled == 1
    assert _ready(events) == [0]


async def test_stopping_the_reply_cancels_the_early_voice(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)
    engine.release.clear()
    cancel_event = asyncio.Event()

    async def tokens(*_args, **_kwargs):
        yield HEAD + ","
        await asyncio.wait_for(engine.started.wait(), timeout=2)
        cancel_event.set()
        await asyncio.sleep(30)
        yield ACT[1:]

    coordinator = await _coordinator(tmp_path, engine, tokens, cancel_event=cancel_event)

    async def drain() -> None:
        async for _ in coordinator:
            pass

    await asyncio.wait_for(drain(), timeout=10)
    assert engine.cancelled == 1


async def test_no_early_voice_when_voice_is_off(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)

    async def tokens(*_args, **_kwargs):
        yield HEAD + ","
        await asyncio.sleep(0.01)
        yield ACT[1:] + "]}"

    coordinator = await _coordinator(tmp_path, engine, tokens)
    coordinator.tts_disabled = True
    async for _ in coordinator:
        pass
    assert engine.calls == []


async def test_privacy_mode_starts_no_file_that_nobody_would_delete(monkeypatch, tmp_path: Path) -> None:
    engine = _Engine(tmp_path)
    monkeypatch.setattr(get_settings(), "privacy_mode", True)
    pipe = TtsStreamPipeline(engine, "gen")
    pipe.start_early_voice("おはよう。", 0, {})
    await asyncio.sleep(0)
    assert engine.calls == []


async def test_a_long_first_line_is_voiced_in_one_piece(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)

    async def tokens(*_args, **_kwargs):
        yield json.dumps({"lines": [{"zh": "（叹气）", "ja": "（ため息）……", "emotion": "sad"},
                                    {"zh": "早上好。", "ja": LONG, "emotion": "happy"}]}, ensure_ascii=False)

    events = [event async for event in await _coordinator(tmp_path, engine, tokens)]
    assert engine.calls == [(LONG, "happy")]
    audio = [e["data"] for e in events if e.get("event") == "line_audio"]
    assert [(e["line"], e["status"], len(e["chunks"])) for e in audio] == [(0, "skipped", 0), (1, "ready", 1)]


def _feed(text: str, name: str | None = None) -> LineScanner:
    scanner = LineScanner(speaker_name=name)
    scanner.feed(text)
    return scanner


def test_open_line_is_reported_once_and_matches_the_finished_line() -> None:
    scanner = _feed(HEAD.replace("早上好。", "芳乃：早上好。").replace("おはよう。", "芳乃：おはよう。") + ",", "芳乃")
    line = scanner.take_open_line()
    assert (line.zh, line.ja, line.emotion) == ("早上好。", "おはよう。", "happy")
    assert scanner.take_open_line() is None
    assert scanner.lines == []
    scanner.feed(ACT[1:] + "]}")
    assert (scanner.lines[0].zh, scanner.lines[0].ja, scanner.lines[0].emotion) == (line.zh, line.ja, line.emotion)


@pytest.mark.parametrize("text", [
    '{"lines": [{"zh": "早上好。", "ja": "おはよう。",',
    '{"lines": [{"zh": "早上好。", "ja": "おはよう。", "emotion": "unknown",',
    '{"lines": [{"zh": "早上好。", "ja": "彼は"そう", "emotion": "happy",',
    HEAD,
    HEAD + ACT + ",",
    '{"lines": [{"zh": "好，走", "ja": "ね, うん',
])
def test_unfinished_or_unreadable_line_is_not_reported(text: str) -> None:
    assert _feed(text).take_open_line() is None


@pytest.mark.parametrize("clauses", [
    # Cut after a full sentence, else after a natural pause.
    ["（微笑む）乃愛ちゃん、おはよう！", "今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"],
    ["えっ、本当にそれでいいの！？", "今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"],
    ["「おはようございます、先輩！」", "今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"],
    ["「明日は早起きしてね！」と笑顔で約束して、", "そのまま二人で帰り道を歩き始めたんです。"],
    ["昨日の放課後の出来事――", "今でも思い出すと胸が少し熱くなって、思わず笑ってしまうんだ。"],
    ["今日はいい天気ですね、みんなで駅まで歩いて、", "それからゆっくりお昼ご飯を食べようよ。"],
    ["うん！朝の海辺を二人で歩きながら、", "ゆっくりと昇ってくる朝日を眺めていると落ち着くね。"],
    ["I paid 1,200 yen,", "and then we walked all the way back to the quiet station together."],
    ["Don't worry about it!", "We'll figure out everything together before the evening train arrives."],
    # Never inside quotes, stage directions or numbers, and never leaving a scrap.
    ["「今日はとてもいい天気だね。せっかくの休みだし、一緒に遠くまで遊びに行きませんか？」"],
    ["（ゆっくりと微笑みながら、少し照れくさそうに視線をそらして）今日はありがとうね！"],
    ["お会計は全部合わせて１，５００円になりますので、こちらでお支払いをお願いしますね。"],
    ["今日の待ち合わせは12, 30分くらい遅れてしまうかもしれないから先に中へ入っててね。"],
    ["今日は朝から晩までずっと君と一緒に出かけていてすごく楽しかったよ！また明日会おう"],
    ["今日は朝から晩までずっと君と一緒に出かけていてすごく楽しかったよ！…………！？！？"],
    ["おはようございます！今日はとてもいい天気ですね。一緒に遊びに行きませんか？あ"],
    [],
])
def test_a_long_line_can_be_cut_into_two_natural_clauses(clauses: list[str]) -> None:
    assert split_lead_voice_clauses("".join(clauses)) == clauses


async def test_character_voiced_in_chinese_says_the_chinese_line(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)
    languages: list[str | None] = []
    synthesize = engine.synthesize_to_file

    async def recorded(sentence, options=None, **kwargs):
        languages.append((options or {}).get("text_lang"))
        return await synthesize(sentence, options, **kwargs)

    engine.synthesize_to_file = recorded
    started_before_act: list[bool] = []

    async def tokens(*_args, **_kwargs):
        yield '{"lines": [{"zh": "栞：早上好。", "emotion": "happy",'
        try:
            await asyncio.wait_for(engine.started.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
        started_before_act.append(engine.started.is_set())
        # The Japanese of a model that writes it anyway is not used.
        yield ACT[1:] + ', {"zh": "她看向窗外。", "aside": true}, {"zh": "走吧。", "ja": "行こう。", "emotion": "gentle"}]}'

    voice = SimpleNamespace(id=1, name="栞", voice_lang="zh", gpt_weights_path="a", sovits_weights_path="b")
    events = [event async for event in await _coordinator(tmp_path, engine, tokens, active_prof=voice)]

    assert started_before_act == [True], "it does not wait for Japanese"
    assert engine.calls == [("早上好。", "happy"), ("走吧。", "gentle")]
    assert languages == ["zh", "zh"], "neither line shows by itself that it is Chinese"
    async with get_db(tmp_path / "early.db") as conn:
        row = await (await conn.execute("SELECT lines_json FROM messages WHERE role = 'assistant'")).fetchone()
    assert [(line["zh"], line["ja"]) for line in json.loads(row[0])] == [
        ("早上好。", "早上好。"), ("她看向窗外。", ""), ("走吧。", "走吧。")]
    assert _ready(events) == [0, 2]
