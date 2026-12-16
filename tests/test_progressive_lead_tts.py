"""Unit and integration tests for progressive lead-line TTS clause chunking."""

from __future__ import annotations

import asyncio
import json
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, ReplyLineRecord
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services import (
    gpt_sovits_client as client_mod,
    tts_cache_manager as cache_mod,
    tts_options as tts_options_mod,
    tts_service as tts_service_mod,
)
from galgame2voice.services.chat_pipelines import tts_pipeline as tts_pipeline_mod
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.tts_scheduler import TtsPriority
from galgame2voice.utils import japanese_phonetics
from galgame2voice.utils.text_splitter import split_lead_voice_clauses


def _write_pcm_wav(path: Path, *, frame_count: int = 160, sample_rate: int = 16000, amp: int = 1200) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{frame_count}h", *([amp] * frame_count)))
    return path


def _read_wav_frames(path: Path) -> int:
    with wave.open(str(path), "rb") as wf:
        return wf.getnframes()


async def _init_turn_db(db_path: Path, session_id: str = "prog_sess") -> tuple[Path, object]:
    await init_db(db_path)
    async with get_db(db_path) as conn:
        user_msg = await crud.add_message(
            conn,
            MessageCreate(session_id=session_id, role="user", content_chinese="你好"),
        )
    return db_path, user_msg


# ============================================================================
# 1. Pure unit tests for split_lead_voice_clauses
# ============================================================================


@pytest.fixture(autouse=True)
def _enable_lead_clause_split_for_unit_suite(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    if request.node.name.startswith("test_default_lead_tts_"):
        return
    from galgame2voice.services.chat_pipelines import stream_workers

    monkeypatch.setattr(stream_workers, "ENABLE_LEAD_CLAUSE_SPLIT", True)


def test_default_lead_tts_disables_serial_clause_split() -> None:
    from galgame2voice.services.chat_pipelines import stream_workers

    assert stream_workers.ENABLE_LEAD_CLAUSE_SPLIT is False
    fake_run = SimpleNamespace(
        lead_voice_queued=False,
        tts_pipe=SimpleNamespace(normalize_vocal_sentence=lambda text: text),
    )
    long_ja = "今日はとてもいい天気ですね、午後は一緒に海辺までお散歩に行きませんか？"
    jobs, is_lead = stream_workers.plan_line_tts_jobs(fake_run, long_ja)
    assert is_lead is True
    assert len(jobs) == 1
    assert jobs[0][0] == long_ja
    assert fake_run.lead_voice_queued is True


@pytest.mark.asyncio
async def test_default_lead_tts_synthesizes_long_lead_line_as_single_chunk_aligning_ttfa(tmp_path: Path) -> None:
    db_path, user_msg = await _init_turn_db(tmp_path / "default_lead_single.db", "default_lead_single")
    long_ja = "おはようございます、先輩！今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"
    synth_calls: list[tuple[str, TtsPriority]] = []

    async def synthesize_to_file(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        synth_calls.append((sentence, TtsPriority.from_options(options)))
        wav = _write_pcm_wav(tmp_path / f"{filename_prefix}.wav", frame_count=160)
        return f"/audio/{wav.name}", wav, {}

    async def tokens(*_args, **_kwargs):
        yield json.dumps(
            {"lines": [{"zh": "早上好，前辈！", "ja": long_ja, "emotion": "happy", "act": {}}]},
            ensure_ascii=False,
        )

    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="default_lead_single",
        prompt="hi",
        user_msg=user_msg,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize_to_file)),
        db_path=str(db_path),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )

    events = [ev async for ev in coordinator]
    assert synth_calls == [(long_ja, TtsPriority.HIGH)]
    line_audio = [e["data"] for e in events if e.get("event") == "line_audio"]
    assert len(line_audio) == 1
    assert line_audio[0]["line"] == 0
    assert line_audio[0]["status"] == "ready"
    assert len(line_audio[0]["chunks"]) == 1
    tel = events[-1]["data"]["telemetry"]
    assert tel["t5_app_ttfa_ms"] is not None and tel["t5_app_ttfa_ms"] >= 0.0
    assert tel["chunk_count"] == 1


class TestSplitLeadVoiceClauses:
    def test_empty_and_short_lines_unchanged(self):
        assert split_lead_voice_clauses("") == []
        assert split_lead_voice_clauses("   \t\n  ") == []

        short = "おはようございます！今日もいい天気ですね。"
        assert len(short) <= 38
        assert split_lead_voice_clauses(short) == [short]

        # Exactly min_total_chars (38) stays untouched.
        exact_38 = "おはようございます！今日はとてもいい天気ですね。一緒に遊びに行きませんか？あ"
        assert len(exact_38) == 38
        assert split_lead_voice_clauses(exact_38) == [exact_38]

        padded_short = "  おはよう！元気？  "
        assert split_lead_voice_clauses(padded_short) == [padded_short]

    def test_prefers_strong_sentence_boundary_over_clause_comma_and_caps_at_two_chunks(self):
        # Has an earlier valid greeting comma at len 10 AND a strong '！' at len 13 AND another '。' at len 27.
        text = "おはようございます、先輩！今日はとてもいい天気ですね。せっかくなので一緒に出かけましょう！"
        assert len(text) > 38
        clauses = split_lead_voice_clauses(text)
        assert clauses == [
            "おはようございます、先輩！",
            "今日はとてもいい天気ですね。せっかくなので一緒に出かけましょう！",
        ]
        assert len(clauses) == 2

    @pytest.mark.parametrize(
        ("text", "expected_head", "expected_tail"),
        [
            (
                "今日も本当にお疲れ様でした。ゆっくりお茶でも飲みながら、少しだけお話ししませんか？",
                "今日も本当にお疲れ様でした。",
                "ゆっくりお茶でも飲みながら、少しだけお話ししませんか？",
            ),
            (
                "えっ、本当にそれでいいの！？私はもっとゆっくり準備してから出かけた方がいいと思うんだけど。",
                "えっ、本当にそれでいいの！？",
                "私はもっとゆっくり準備してから出かけた方がいいと思うんだけど。",
            ),
            (
                "本当にそれでいいの……？私としてはもっとゆっくり考えてから決めてほしいと思ってるよ。",
                "本当にそれでいいの……？",
                "私としてはもっとゆっくり考えてから決めてほしいと思ってるよ。",
            ),
            (
                "「おはようございます、先輩！」今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？",
                "「おはようございます、先輩！」",
                "今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？",
            ),
            (
                "Good morning, everyone! Today is such a wonderful day to walk down to the harbor together.",
                "Good morning, everyone!",
                "Today is such a wonderful day to walk down to the harbor together.",
            ),
            (
                "「明日は早起きしてね！」と笑顔で約束して、そのまま二人で帰り道を歩き始めたんです。",
                "「明日は早起きしてね！」と笑顔で約束して、",
                "そのまま二人で帰り道を歩き始めたんです。",
            ),
        ],
    )
    def test_strong_boundaries_closing_quotes_and_quotative_cohesion(
        self,
        text: str,
        expected_head: str,
        expected_tail: str,
    ):
        assert split_lead_voice_clauses(text) == [expected_head, expected_tail]

    @pytest.mark.parametrize(
        ("text", "expected_head", "expected_tail"),
        [
            (
                "朝の海辺を二人で歩きながら、ゆっくりと昇ってくる朝日を眺めていると本当に落ち着くね。",
                "朝の海辺を二人で歩きながら、",
                "ゆっくりと昇ってくる朝日を眺めていると本当に落ち着くね。",
            ),
            (
                "おはようございます、先輩のことがずっと気になっていたんですが、今日一緒に帰れませんか？",
                "おはようございます、",
                "先輩のことがずっと気になっていたんですが、今日一緒に帰れませんか？",
            ),
            (
                "あのときの約束のこと……今でもちゃんと覚えているから、これからもずっと隣にいさせてね。",
                "あのときの約束のこと……",
                "今でもちゃんと覚えているから、これからもずっと隣にいさせてね。",
            ),
            (
                "ずっと言えなかった気持ち——今日こそちゃんと伝えたいから、少しだけ時間をくれるかな？",
                "ずっと言えなかった気持ち——",
                "今日こそちゃんと伝えたいから、少しだけ時間をくれるかな？",
            ),
            (
                "昨日の放課後の出来事――今でも思い出すと胸が少し熱くなって、思わず笑ってしまうんだ。",
                "昨日の放課後の出来事――",
                "今でも思い出すと胸が少し熱くなって、思わず笑ってしまうんだ。",
            ),
            (
                "I paid 1,200 yen, and then we walked all the way back to the quiet station together.",
                "I paid 1,200 yen,",
                "and then we walked all the way back to the quiet station together.",
            ),
        ],
    )
    def test_clause_punctuation_fallback(self, text: str, expected_head: str, expected_tail: str):
        assert split_lead_voice_clauses(text) == [expected_head, expected_tail]

    def test_respects_is_natural_clause_boundary_and_skips_modal_particles(self):
        # Every comma follows a modal/connector particle (ね, ので) -> must NOT split.
        modal_only = "今日はとてもいい天気ですね、せっかくの休日なので、遠くの海までドライブに行きませんか？"
        assert len(modal_only) > 38
        assert split_lead_voice_clauses(modal_only) == [modal_only]

        # First comma follows modal 'ね' (skipped); second comma follows '歩いて' (natural pause) -> splits there!
        mixed = "今日はいい天気ですね、みんなで駅まで歩いて、それからゆっくりお昼ご飯を食べようよ。"
        assert split_lead_voice_clauses(mixed) == [
            "今日はいい天気ですね、みんなで駅まで歩いて、",
            "それからゆっくりお昼ご飯を食べようよ。",
        ]

    @pytest.mark.parametrize(
        "text",
        [
            # Entire sentence wrapped in unclosed outer quotes at every internal boundary.
            "「今日はとてもいい天気だね。せっかくの休みだし、一緒に遠くまで遊びに行きませんか？」",
            # Quoted speech followed by quotative って + connector から -> never splits quote from verb.
            "「明日は必ず早起きして来なさい！」って言われたから、今夜はもう寝ることにするよ。",
            # Punctuation only inside unclosed stage-cue parentheses / asterisks.
            "（ゆっくりと微笑みながら、少し照れくさそうに視線をそらして）今日はありがとうね！",
            "*smiling softly, glancing toward the quiet window* 今日も本当にありがとうね！",
            # Numeric grouping commas must never split inside numbers.
            "今月の予算は全部で12,800円しか残っていないので、今夜の晩ご飯は節約メニューにしよう。",
            "お会計は全部合わせて１，５００円になりますので、こちらでお支払いをお願いしますね。",
            # Comma right after digit (ends_inside_number).
            "今日の待ち合わせは12, 30分くらい遅れてしまうかもしれないから先に中へ入っててね。",
        ],
    )
    def test_protects_unclosed_quotes_brackets_and_numbers(self, text: str):
        assert len(text) > 38
        assert split_lead_voice_clauses(text) == [text]

    def test_english_contractions_do_not_block_valid_split(self):
        text = "Don't worry about it! We'll figure out everything together before the evening train arrives."
        assert split_lead_voice_clauses(text) == [
            "Don't worry about it!",
            "We'll figure out everything together before the evening train arrives.",
        ]

    def test_rejects_tiny_head_and_tiny_tail_fragments(self):
        # Strong punctuation only at len 3 and len 9 (< min_head_chars=10), rest ends with connector から.
        tiny_head_only = "うん！ありがとう！すごく嬉しい気持ちでいっぱいだから、今日はみんなでお祝いしようね。"
        assert len(tiny_head_only) > 38
        assert split_lead_voice_clauses(tiny_head_only) == [tiny_head_only]

        # Strong boundary leaves a 7-char tail (< min_tail_chars=8) -> must NOT split.
        tiny_tail = "今日は朝から晩までずっと君と一緒に出かけていてすごく楽しかったよ！また明日会おう"
        assert len(tiny_tail) == 40
        assert split_lead_voice_clauses(tiny_tail) == [tiny_tail]

        # Pure punctuation tail (len 8, no vocal characters) -> must NOT split.
        punct_tail = "今日は朝から晩までずっと君と一緒に出かけていてすごく楽しかったよ！…………！？！？"
        assert len(punct_tail) == 41
        assert split_lead_voice_clauses(punct_tail) == [punct_tail]

        # Leading short strong boundary (< 10) is skipped in favor of a later valid boundary in [10, 34].
        skip_tiny_head = "うん！朝の海辺を二人で歩きながら、ゆっくりと昇ってくる朝日を眺めていると落ち着くね。"
        assert split_lead_voice_clauses(skip_tiny_head) == [
            "うん！朝の海辺を二人で歩きながら、",
            "ゆっくりと昇ってくる朝日を眺めていると落ち着くね。",
        ]


# ============================================================================
# 2. Integration tests against StreamCoordinator & ChatService
# ============================================================================


@pytest.mark.asyncio
async def test_progressive_lead_emits_chunk0_before_chunk1_finishes_and_persists_all_chunks(tmp_path: Path):
    db_path, user_msg = await _init_turn_db(tmp_path / "prog_early.db", "prog_early")
    long_line0_ja = "おはようございます、先輩！今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"
    expected_head, expected_tail = split_lead_voice_clauses(long_line0_ja)
    long_line1_ja = "もちろんお弁当も作ってきたんですよ！きっと気に入ってもらえると思います、楽しみにしていてくださいね。"
    assert len(split_lead_voice_clauses(long_line1_ja)) == 2  # Line 1 would split if it were lead, but must NOT!

    tail_started = asyncio.Event()
    release_tail = asyncio.Event()
    synth_calls: list[tuple[str, TtsPriority, str]] = []
    chunk_frame_counts = {expected_head: 120, expected_tail: 180, long_line1_ja: 240}

    async def synthesize_to_file(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        opts = options or {}
        synth_calls.append((sentence, TtsPriority.from_options(opts), filename_prefix))
        if sentence == expected_tail:
            tail_started.set()
            await asyncio.wait_for(release_tail.wait(), timeout=5.0)
        if sentence == expected_head and isinstance(opts.get("_cache_outcome"), dict):
            opts["_cache_outcome"]["cached"] = False
        wav = _write_pcm_wav(tmp_path / f"{filename_prefix}.wav", frame_count=chunk_frame_counts[sentence])
        return f"/audio/{wav.name}", wav, {}

    lines_payload = [
        {"zh": "早上好，前辈！今天天气真好，一起去天台吃午饭吧？", "ja": long_line0_ja, "emotion": "happy", "act": {}},
        {"zh": "我还做了便当哦！你一定会喜欢的，敬请期待吧。", "ja": long_line1_ja, "emotion": "gentle", "act": {}},
    ]

    async def tokens(*_args, **_kwargs):
        yield json.dumps({"lines": lines_payload}, ensure_ascii=False)

    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="prog_early",
        prompt="你好",
        user_msg=user_msg,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize_to_file)),
        db_path=str(db_path),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        reply_format="lines",
    )

    stream = coordinator.stream()
    early_events: list[dict] = []
    remaining_events: list[dict] = []
    try:
        # Consume until chunk 0 (head) arrives while chunk 1 (tail) is still blocked!
        while True:
            ev = await asyncio.wait_for(stream.__anext__(), timeout=3.0)
            early_events.append(ev)
            if ev.get("event") == "audio_chunk":
                break

        await asyncio.wait_for(tail_started.wait(), timeout=3.0)
        # Chunk 0 arrived IMMEDIATELY before tail finished; line_audio for line 0 must still be pending!
        assert early_events[-1]["data"]["index"] == 0
        assert early_events[-1]["data"]["line"] == 0
        assert early_events[-1]["data"]["sentence"] == expected_head
        assert early_events[-1]["data"]["audio_url"] == "/audio/chunk_0.wav"
        assert not any(e.get("event") == "line_audio" for e in early_events)
        line0_event = next(e["data"] for e in early_events if e.get("event") == "line" and e["data"]["index"] == 0)
        assert line0_event["ja"] == long_line0_ja

        release_tail.set()
        remaining_events = [ev async for ev in stream]
    finally:
        release_tail.set()
        await stream.aclose()

    events = early_events + remaining_events
    # Exact synthesis sequence: line 0 split into [head, tail] at HIGH; line 1 untouched single chunk at NORMAL.
    assert [(s, p) for s, p, _ in synth_calls] == [
        (expected_head, TtsPriority.HIGH),
        (expected_tail, TtsPriority.HIGH),
        (long_line1_ja, TtsPriority.NORMAL),
    ]

    audio_chunks = [e["data"] for e in events if e.get("event") == "audio_chunk"]
    assert [(c["index"], c["line"], c["sentence"], c["audio_url"]) for c in audio_chunks] == [
        (0, 0, expected_head, "/audio/chunk_0.wav"),
        (1, 0, expected_tail, "/audio/chunk_1.wav"),
        (2, 1, long_line1_ja, "/audio/chunk_2.wav"),
    ]

    line_audio = [e["data"] for e in events if e.get("event") == "line_audio"]
    assert [(la["line"], la["status"], [c["index"] for c in la["chunks"]]) for la in line_audio] == [
        (0, "ready", [0, 1]),
        (1, "ready", [2]),
    ]

    # Verify ordering: chunk 0 and chunk 1 both precede line_audio(0).
    idx_chunk0 = next(i for i, e in enumerate(events) if e.get("event") == "audio_chunk" and e["data"]["index"] == 0)
    idx_chunk1 = next(i for i, e in enumerate(events) if e.get("event") == "audio_chunk" and e["data"]["index"] == 1)
    idx_la0 = next(i for i, e in enumerate(events) if e.get("event") == "line_audio" and e["data"]["line"] == 0)
    assert idx_chunk0 < idx_chunk1 < idx_la0

    done = events[-1]["data"]
    assert events[-1]["event"] == "done"
    assert done["total_audio_url"].startswith("/audio/full_")
    master_wav = tmp_path / done["total_audio_url"].removeprefix("/audio/")
    assert master_wav.is_file()
    assert _read_wav_frames(master_wav) == 120 + 180 + 240

    # Profiler recorded head (chunk 0) timings and total chunk count = 3.
    tel = done["telemetry"]
    assert tel["first_tts_cached"] is False
    assert tel["first_tts_queue_wait_ms"] is not None and tel["first_tts_queue_wait_ms"] >= 0.0
    assert tel["first_tts_synth_ms"] is not None and tel["first_tts_synth_ms"] >= 0.0
    assert tel["t5_app_ttfa_ms"] is not None and tel["t5_app_ttfa_ms"] >= 0.0
    assert tel["chunk_count"] == 3

    # Persisted SQLite lines_json validates cleanly against ReplyLineRecord and preserves both sub-chunks in order.
    async with get_db(db_path) as conn:
        history = await crud.get_recent_messages(conn, "prog_early")
    saved_lines = history[-1].lines
    assert saved_lines == done["lines"]
    assert saved_lines is not None
    for line_rec in saved_lines:
        ReplyLineRecord.model_validate(line_rec)
    assert [c["audio_url"] for c in saved_lines[0]["audio"]["chunks"]] == [
        "/audio/chunk_0.wav",
        "/audio/chunk_1.wav",
    ]
    assert [c["audio_url"] for c in saved_lines[1]["audio"]["chunks"]] == ["/audio/chunk_2.wav"]


@pytest.mark.asyncio
async def test_single_long_lead_line_concats_clauses_into_master_wav(tmp_path: Path):
    db_path, user_msg = await _init_turn_db(tmp_path / "single_long.db", "single_long")
    long_ja = "朝の海辺を二人で歩きながら、ゆっくりと昇ってくる朝日を眺めていると本当に落ち着くね。"
    head, tail = split_lead_voice_clauses(long_ja)

    async def synthesize_to_file(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        frames = 100 if sentence == head else 150
        wav = _write_pcm_wav(tmp_path / f"{filename_prefix}.wav", frame_count=frames)
        return f"/audio/{wav.name}", wav, {}

    async def tokens(*_args, **_kwargs):
        yield json.dumps({"lines": [{"zh": "清晨散步真舒服。", "ja": long_ja, "emotion": "gentle", "act": {}}]}, ensure_ascii=False)

    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="single_long",
        prompt="散步",
        user_msg=user_msg,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize_to_file)),
        db_path=str(db_path),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "gentle"})),
        reply_format="lines",
    )

    events = [ev async for ev in coordinator]
    done = events[-1]["data"]
    assert done["total_audio_url"].startswith("/audio/full_")
    master_wav = tmp_path / done["total_audio_url"].removeprefix("/audio/")
    assert _read_wav_frames(master_wav) == 250
    assert [c["sentence"] for c in done["chunks"]] == [head, tail]
    assert [c["line"] for c in done["chunks"]] == [0, 0]
    assert done["lines"][0]["audio"]["status"] == "ready"
    assert [c["sentence"] for c in done["lines"][0]["audio"]["chunks"]] == [head, tail]


@pytest.mark.asyncio
async def test_silent_opening_line_splits_first_voiced_line_and_short_lead_keeps_later_lines_unsplit(tmp_path: Path):
    long_a = "おはようございます、先輩！今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"
    long_b = "もちろんお弁当も作ってきたんですよ！きっと気に入ってもらえると思います、楽しみにしていてくださいね。"
    head_a, tail_a = split_lead_voice_clauses(long_a)

    # Case 1: Line 0 is silent -> Line 1 is the first voiced line and splits; Line 2 stays single-chunk.
    db1, user1 = await _init_turn_db(tmp_path / "silent_open.db", "silent_open")
    calls1: list[tuple[str, TtsPriority]] = []

    async def synth1(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        calls1.append((sentence, TtsPriority.from_options(options)))
        wav = _write_pcm_wav(tmp_path / f"s1_{filename_prefix}.wav")
        return f"/audio/{wav.name}", wav, {}

    async def tokens1(*_args, **_kwargs):
        yield json.dumps(
            {
                "lines": [
                    {"zh": "（叹气）……", "ja": "（ため息）……", "emotion": "sad", "act": {}},
                    {"zh": "早上好。", "ja": long_a, "emotion": "happy", "act": {}},
                    {"zh": "带了便当。", "ja": long_b, "emotion": "gentle", "act": {}},
                ]
            },
            ensure_ascii=False,
        )

    coord1 = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens1, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="silent_open",
        prompt="hi",
        user_msg=user1,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synth1)),
        db_path=str(db1),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )
    events1 = [ev async for ev in coord1]
    assert calls1 == [
        (head_a, TtsPriority.HIGH),
        (tail_a, TtsPriority.HIGH),
        (long_b, TtsPriority.NORMAL),
    ]
    la1 = [e["data"] for e in events1 if e.get("event") == "line_audio"]
    assert [(x["line"], x["status"], len(x["chunks"])) for x in la1] == [
        (0, "skipped", 0),
        (1, "ready", 2),
        (2, "ready", 1),
    ]

    # Case 2: Line 0 is short voiced -> consumes lead status, so long Line 1 stays single-chunk.
    db2, user2 = await _init_turn_db(tmp_path / "short_open.db", "short_open")
    calls2: list[tuple[str, TtsPriority]] = []

    async def synth2(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        calls2.append((sentence, TtsPriority.from_options(options)))
        wav = _write_pcm_wav(tmp_path / f"s2_{filename_prefix}.wav")
        return f"/audio/{wav.name}", wav, {}

    async def tokens2(*_args, **_kwargs):
        yield json.dumps(
            {
                "lines": [
                    {"zh": "早安。", "ja": "おはよう。", "emotion": "happy", "act": {}},
                    {"zh": "今天天气真好。", "ja": long_a, "emotion": "happy", "act": {}},
                ]
            },
            ensure_ascii=False,
        )

    coord2 = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens2, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="short_open",
        prompt="hi",
        user_msg=user2,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synth2)),
        db_path=str(db2),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )
    events2 = [ev async for ev in coord2]
    assert calls2 == [("おはよう。", TtsPriority.HIGH), (long_a, TtsPriority.NORMAL)]
    la2 = [e["data"] for e in events2 if e.get("event") == "line_audio"]
    assert [(x["line"], x["status"], len(x["chunks"])) for x in la2] == [(0, "ready", 1), (1, "ready", 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["head_fails", "tail_fails", "both_fail_with_line1", "both_fail_solo"])
async def test_progressive_lead_partial_and_total_failures_settle_cleanly(tmp_path: Path, failure_mode: str):
    db_path, user_msg = await _init_turn_db(tmp_path / f"fail_{failure_mode}.db", f"fail_{failure_mode}")
    long_ja = "おはようございます、先輩！今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"
    head, tail = split_lead_voice_clauses(long_ja)

    async def synthesize_to_file(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        if sentence == head and failure_mode in {"head_fails", "both_fail_with_line1", "both_fail_solo"}:
            raise RuntimeError("head synthesis failed")
        if sentence == tail and failure_mode in {"tail_fails", "both_fail_with_line1", "both_fail_solo"}:
            raise RuntimeError("tail synthesis failed")
        if isinstance(options, dict) and isinstance(options.get("_cache_outcome"), dict):
            options["_cache_outcome"]["cached"] = sentence == tail
        wav = _write_pcm_wav(tmp_path / f"{failure_mode}_{filename_prefix}.wav")
        return f"/audio/{wav.name}", wav, {}

    lines_data = [{"zh": "早上好。", "ja": long_ja, "emotion": "happy", "act": {}}]
    if failure_mode != "both_fail_solo":
        lines_data.append({"zh": "走吧。", "ja": "行こう。", "emotion": "happy", "act": {}})

    async def tokens(*_args, **_kwargs):
        yield json.dumps({"lines": lines_data}, ensure_ascii=False)

    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id=f"fail_{failure_mode}",
        prompt="hi",
        user_msg=user_msg,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize_to_file)),
        db_path=str(db_path),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )

    events = [ev async for ev in coordinator]
    assert events[-1]["event"] == "done"
    line_audio = [e["data"] for e in events if e.get("event") == "line_audio"]
    chunk_errors = [e["data"] for e in events if e.get("event") == "audio_chunk_error"]

    # Line 0 ALWAYS settles as failed (never hangs with pending > 0), while Line 1 stays isolated and ready!
    assert line_audio[0]["line"] == 0
    assert line_audio[0]["status"] == "failed"
    assert line_audio[0]["error"]
    if failure_mode != "both_fail_solo":
        assert line_audio[1]["line"] == 1
        assert line_audio[1]["status"] == "ready"
        assert len(line_audio[1]["chunks"]) == 1

    tel = events[-1]["data"]["telemetry"]
    if failure_mode == "tail_fails":
        assert [c["sentence"] for c in line_audio[0]["chunks"]] == [head]
        assert [(e["index"], e["line"], e["sentence"]) for e in chunk_errors] == [(1, 0, tail)]
        assert tel["first_tts_cached"] is False
        assert tel["t5_app_ttfa_ms"] is not None
    elif failure_mode == "head_fails":
        assert [c["sentence"] for c in line_audio[0]["chunks"]] == [tail]
        assert [(e["index"], e["line"], e["sentence"]) for e in chunk_errors] == [(0, 0, head)]
        assert tel["first_tts_cached"] is True
        assert tel["t5_app_ttfa_ms"] is not None
    elif failure_mode == "both_fail_with_line1":
        assert line_audio[0]["chunks"] == []
        assert len(chunk_errors) == 2
        assert tel["t5_app_ttfa_ms"] is not None
    else:
        assert line_audio[0]["chunks"] == []
        assert len(chunk_errors) == 2
        assert tel["t5_app_ttfa_ms"] is None
        assert tel["first_tts_queue_wait_ms"] is None
        assert tel["first_tts_synth_ms"] is None
        assert tel["first_tts_cached"] is None


@pytest.mark.asyncio
async def test_interrupt_voice_tail_cancels_second_clause_of_lead_line_cleanly(tmp_path: Path):
    db_path = tmp_path / "interrupt_lead_tail.db"
    await init_db(db_path)
    long_ja = "おはようございます、先輩！今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"
    head, tail = split_lead_voice_clauses(long_ja)

    class _Adapter:
        api_key = "synthetic"

        async def stream_chat(self, messages, model=None, **kwargs):
            prompt = [m.content for m in messages if m.role == "user"][-1]
            if prompt == "第一轮":
                yield json.dumps(
                    {"lines": [{"zh": "早上好，前辈！今天天气真好。", "ja": long_ja, "emotion": "happy", "act": {}}]},
                    ensure_ascii=False,
                )
            else:
                yield json.dumps(
                    {"lines": [{"zh": "好的，下一句。", "ja": "わかりました。", "emotion": "gentle", "act": {}}]},
                    ensure_ascii=False,
                )

    tail_started = asyncio.Event()
    tail_cancelled = asyncio.Event()
    release_tail = asyncio.Event()

    class _HangTailClauseTts:
        audio_dir = tmp_path

        async def synthesize_to_file(self, text: str, options=None, filename_prefix="chunk"):
            if text == tail:
                tail_started.set()
                try:
                    await release_tail.wait()
                except asyncio.CancelledError:
                    tail_cancelled.set()
                    raise
            wav = _write_pcm_wav(tmp_path / f"{filename_prefix}_{abs(hash(text)) % 10000}.wav")
            return f"/audio/{wav.name}", wav, 32

    service = ChatService(tts_service=_HangTailClauseTts(), db_path=db_path)
    service._get_active_llm_adapter = AsyncMock(return_value=(_Adapter(), "synthetic-model", "deepseek"))
    service._extract_memory_safe = AsyncMock(return_value=None)
    affection_mock = AsyncMock(return_value={"score": 10, "level": 1, "points_earned": 2, "emotion": "happy"})
    service.affection_service = SimpleNamespace(
        handle_turn_affection=affection_mock,
        get_affection=AsyncMock(return_value=10),
    )

    voice_tail_seen = asyncio.Event()
    head_chunk_seen = asyncio.Event()
    turn1_events: list[dict] = []

    async def run_turn1():
        async for evt in service.stream_chat("第一轮", session_id="lead-interrupt"):
            turn1_events.append(evt)
            if evt.get("event") == "progress" and evt.get("data", {}).get("stage") == "voice":
                voice_tail_seen.set()
            elif evt.get("event") == "audio_chunk":
                head_chunk_seen.set()

    task1 = asyncio.create_task(run_turn1())
    try:
        await asyncio.wait_for(voice_tail_seen.wait(), timeout=5.0)
        await asyncio.wait_for(head_chunk_seen.wait(), timeout=5.0)
        await asyncio.wait_for(tail_started.wait(), timeout=5.0)

        turn2_events = await asyncio.wait_for(
            _collect(service.stream_chat("第二轮", session_id="lead-interrupt", interrupt_voice_tail=True)),
            timeout=5.0,
        )
        await asyncio.wait_for(task1, timeout=5.0)
    finally:
        release_tail.set()
        if not task1.done():
            task1.cancel()
        await asyncio.gather(task1, return_exceptions=True)
        await service.aclose()

    assert tail_cancelled.is_set(), "in-flight tail clause must be cancelled on interrupt_voice_tail"
    turn1_done = [e["data"] for e in turn1_events if e.get("event") == "done"]
    assert len(turn1_done) == 1
    assert turn1_done[0]["truncated"] is False
    assert next(e["data"] for e in turn1_events if e.get("event") == "audio_chunk")["sentence"] == head
    assert next(e["data"] for e in turn2_events if e.get("event") == "done")["chinese"] == "好的，下一句。"
    assert affection_mock.await_count == 2

    async with get_db(db_path) as conn:
        msgs = await crud.get_recent_messages(conn, "lead-interrupt", limit=10)
    assert [(m.role, m.content_chinese) for m in msgs] == [
        ("user", "第一轮"),
        ("assistant", "早上好，前辈！今天天气真好。"),
        ("user", "第二轮"),
        ("assistant", "好的，下一句。"),
    ]
    assert msgs[1].lines is not None
    assert msgs[1].lines[0]["audio"]["status"] == "failed"
    assert [c["sentence"] for c in msgs[1].lines[0]["audio"]["chunks"]] == [head]


@pytest.mark.asyncio
async def test_single_normalization_per_clause_zh_lang_preservation_orphan_think_and_nonvocal_head_fallback(
    tmp_path: Path,
    monkeypatch,
):
    # 1. Exactly 1 normalize_japanese_for_tts call per synthesized clause (no duplicate normalization).
    norm_calls: list[str] = []
    real_norm = japanese_phonetics.normalize_japanese_for_tts

    def counting_norm(text: str) -> str:
        norm_calls.append(text)
        return real_norm(text)

    for mod in (japanese_phonetics, tts_pipeline_mod, tts_service_mod, cache_mod, client_mod, tts_options_mod):
        monkeypatch.setattr(mod, "normalize_japanese_for_tts", counting_norm)

    db1, user1 = await _init_turn_db(tmp_path / "norm_once.db", "norm_once")
    long_ja = "（微笑む）乃愛ちゃん、おはよう！今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"
    head, tail = split_lead_voice_clauses(long_ja)

    async def synth_norm(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        # Confirm precomputed _normalized_text is attached for each clause.
        assert options is not None and options.get("_normalized_source_text") == sentence
        wav = _write_pcm_wav(tmp_path / f"norm_{filename_prefix}.wav")
        return f"/audio/{wav.name}", wav, {}

    async def tokens_norm(*_args, **_kwargs):
        yield json.dumps({"lines": [{"zh": "早上好。", "ja": long_ja, "emotion": "happy", "act": {}}]}, ensure_ascii=False)

    coord1 = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens_norm, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="norm_once",
        prompt="hi",
        user_msg=user1,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synth_norm)),
        db_path=str(db1),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )
    events1 = [ev async for ev in coord1]
    assert events1[-1]["event"] == "done"
    assert norm_calls == [head, tail]

    # 2. Chinese text placed in `ja` propagates text_lang="zh" to BOTH split clauses.
    db2, user2 = await _init_turn_db(tmp_path / "zh_lang.db", "zh_lang")
    zh_long = "今天天气真好啊，我们一起去公园散步吧！顺便还可以买两杯热奶茶坐下来慢慢聊聊天呢。"
    assert len(zh_long) > 38
    seen_langs: list[tuple[str, str | None]] = []

    async def synth_zh(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        seen_langs.append((sentence, (options or {}).get("text_lang")))
        wav = _write_pcm_wav(tmp_path / f"zh_{filename_prefix}.wav")
        return f"/audio/{wav.name}", wav, {}

    async def tokens_zh(*_args, **_kwargs):
        yield json.dumps({"lines": [{"zh": zh_long, "ja": zh_long, "emotion": "happy", "act": {}}]}, ensure_ascii=False)

    coord2 = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens_zh, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="zh_lang",
        prompt="hi",
        user_msg=user2,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synth_zh)),
        db_path=str(db2),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )
    assert [ev async for ev in coord2][-1]["event"] == "done"
    assert len(seen_langs) == 2
    assert all(lang == "zh" for _, lang in seen_langs)

    # 3. Unmatched </think> resets lead tracking so the official reply's long lead line still splits at HIGH priority.
    db3, user3 = await _init_turn_db(tmp_path / "orphan_think.db", "orphan_think")
    official_ja = "おはようございます、先輩！今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"
    off_head, off_tail = split_lead_voice_clauses(official_ja)
    draft_started = asyncio.Event()
    release_draft = asyncio.Event()
    official_calls: list[tuple[str, TtsPriority]] = []

    async def synth_think(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        if "下書き" in sentence:
            draft_started.set()
            await asyncio.wait_for(release_draft.wait(), timeout=3.0)
        else:
            official_calls.append((sentence, TtsPriority.from_options(options)))
        wav = _write_pcm_wav(tmp_path / f"think_{filename_prefix}.wav")
        return f"/audio/{wav.name}", wav, {}

    async def tokens_think(*_args, **_kwargs):
        yield '{"lines":[{"zh":"草稿","ja":"下書きです。","emotion":"gentle"}]}'
        await asyncio.sleep(0)
        await asyncio.wait_for(draft_started.wait(), timeout=3.0)
        yield "</think>" + json.dumps(
            {"lines": [{"zh": "早上好。", "ja": official_ja, "emotion": "happy", "act": {}}]},
            ensure_ascii=False,
        )
        release_draft.set()

    coord3 = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens_think, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="orphan_think",
        prompt="hi",
        user_msg=user3,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synth_think)),
        db_path=str(db3),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )
    events3 = [ev async for ev in coord3]
    assert events3[-1]["event"] == "done"
    assert official_calls == [(off_head, TtsPriority.HIGH), (off_tail, TtsPriority.HIGH)]

    # 4. If a split clause normalizes down to non-vocal (e.g. URL head), fall back cleanly to single-chunk.
    db4, user4 = await _init_turn_db(tmp_path / "url_head.db", "url_head")
    url_lead = "https://example.com/guide！今日はとてもいい天気なので、一緒に屋上でお昼を食べませんか？"
    assert len(split_lead_voice_clauses(url_lead)) == 2
    url_calls: list[str] = []

    async def synth_url(sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        url_calls.append(sentence)
        wav = _write_pcm_wav(tmp_path / f"url_{filename_prefix}.wav")
        return f"/audio/{wav.name}", wav, {}

    async def tokens_url(*_args, **_kwargs):
        yield json.dumps({"lines": [{"zh": "看看这个。", "ja": url_lead, "emotion": "gentle", "act": {}}]}, ensure_ascii=False)

    coord4 = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens_url, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="url_head",
        prompt="hi",
        user_msg=user4,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synth_url)),
        db_path=str(db4),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "gentle"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )
    events4 = [ev async for ev in coord4]
    assert events4[-1]["event"] == "done"
    assert url_calls == [url_lead]


async def _collect(agen) -> list[dict]:
    return [evt async for evt in agen]
