"""Tests for Scene Auto-Background Acting and Emotional Continuity."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.background_manifest import Background
from galgame2voice.services.chat_pipelines import context_builder
from galgame2voice.services.chat_pipelines.acting_menu import (
    SCENE_LIMIT,
    attach_scenes_to_menu,
    build_acting_menu,
    other_work_scenes,
    sanitize_act,
)
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.chat_pipelines.emotion_continuity import (
    build_emotion_continuity_hint,
    extract_emotional_arc,
    format_emotion_continuity_hint,
)
from galgame2voice.services.chat_pipelines.line_scanner import LineScanner, validate_line
from galgame2voice.services.chat_pipelines.reply_contract import format_lines_turn, render_lines_contract
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.metrics_collector import MetricsCollector
from galgame2voice.services.session_manager import SessionManager, SessionTurn


def _portrait_payload() -> dict:
    return {
        "default_costume": "uniform",
        "costumes": [{"id": "uniform", "name": "制服"}],
        "sprites": {"uniform": {"smile": {"file": "smile.png"}}},
        "faces": {"smile": {"label": "微笑", "blush": None}},
    }


def _write_bg_pack(root: Path, work: str, entries: list[tuple[str, str]]) -> Path:
    folder = root / work
    folder.mkdir(parents=True, exist_ok=True)
    bg_docs = []
    for bg_id, name in entries:
        img = folder / f"{bg_id}.webp"
        img.write_bytes(b"RIFF\x18\x00\x00\x00WEBPVP8L")
        bg_docs.append({
            "id": bg_id,
            "name": name,
            "variants": {"day": img.name},
        })
    (folder / "manifest.json").write_text(
        json.dumps({"version": 1, "work": work, "name": work, "backgrounds": bg_docs}, ensure_ascii=False),
        encoding="utf-8",
    )
    return folder


def _assistant_lines_msg(*lines: tuple[str, str, str]) -> ChatMessage:
    payload = {
        "lines": [
            {"zh": zh, "ja": ja, "emotion": emo, "act": {}}
            for zh, ja, emo in lines
        ]
    }
    return ChatMessage(role="assistant", content=json.dumps(payload, ensure_ascii=False))


# ==================== Scene Menu & Whitelist Sanitization ====================


def test_scene_menu_omitted_when_no_scenes_and_capped_at_limit():
    base_menu = build_acting_menu(_portrait_payload())
    assert base_menu is not None
    assert "scenes" not in base_menu
    assert "scene_names" not in base_menu
    assert "scene" not in render_lines_contract(base_menu)

    many = [
        Background("cafe", f"bg_{i:02d}", f" 场景 {i}\n ", {"day": Path("a.webp")})
        for i in range(SCENE_LIMIT + 5)
    ]
    with_scenes = build_acting_menu(_portrait_payload(), scenes=many)
    assert with_scenes is not None
    assert len(with_scenes["scenes"]) == SCENE_LIMIT
    assert with_scenes["scenes"][0] == "cafe/bg_00"
    assert with_scenes["scenes"][-1] == f"cafe/bg_{SCENE_LIMIT - 1:02d}"
    assert with_scenes["scene_names"]["cafe/bg_00"] == "场景 0"
    # Base menu cached copy is untouched when attach_scenes_to_menu attaches scenes
    cloned = attach_scenes_to_menu(base_menu, many[:2])
    assert cloned is not base_menu
    assert "scenes" not in base_menu
    assert cloned is not None and cloned["scenes"] == ["cafe/bg_00", "cafe/bg_01"]


def test_scene_only_menu_without_portrait_and_reply_contract_wording():
    menu = build_acting_menu(None, scenes=[("cafe/stella", "星光咖啡馆"), ("cafe/park", "海边公园")])
    assert menu is not None
    assert menu["faces"] == []
    assert menu["scenes"] == ["cafe/stella", "cafe/park"]
    assert menu["scene_names"] == {"cafe/stella": "星光咖啡馆", "cafe/park": "海边公园"}

    contract = render_lines_contract(menu)
    assert "scene 用来切换背景地点" in contract
    assert "cafe/stella（星光咖啡馆）、cafe/park（海边公园）" in contract
    assert "face 通常每行都给出" not in contract

    # Zero prompt bloat when no scenes exist
    assert "scene" not in render_lines_contract(None)


def test_line_validation_and_scanner_accept_valid_scene_and_reject_invalid():
    for valid_scene in ("cafe/park", "park", " cafe/stella_01 "):
        line, issues = validate_line({
            "zh": "我们去公园吧。",
            "ja": "公園へ行こう。",
            "emotion": "happy",
            "act": {"face": "微笑", "scene": valid_scene},
        })
        assert line is not None
        assert issues == []
        assert line.act == {"face": "微笑", "scene": valid_scene.strip()}

    scanner = LineScanner()
    raw = json.dumps({
        "lines": [
            {"zh": "去海边吧。", "ja": "海へ行こう。", "emotion": "happy", "act": {"scene": "cafe/beach"}},
        ]
    }, ensure_ascii=False)
    scanned = scanner.feed(raw)
    assert scanner.finish().format == "lines"
    assert len(scanned) == 1
    assert scanned[0].act == {"scene": "cafe/beach"}

    for bad_scene in ("", "   ", None, 123, "../secret", "cafe/../park", "a/b/c", "cafe\\park", "咖啡店/二楼", "去" * 21, "moon base", "a" * 65):
        line, issues = validate_line({
            "zh": "测试",
            "ja": "テスト",
            "emotion": "gentle",
            "act": {"face": "微笑", "scene": bad_scene},
        })
        assert line is not None
        assert "scene" not in line.act
        assert line.act == {"face": "微笑"}
        assert any("invalid act scene" in item for item in issues)


def test_sanitize_act_strictly_whitelists_scenes(caplog):
    caplog.set_level(logging.INFO, logger="galgame2voice.services.chat_pipelines.acting_menu")
    menu = build_acting_menu(
        _portrait_payload(),
        scenes=[("cafe/stella", "咖啡店"), ("cafe/park", "公园"), ("school/park", "校园公园")],
    )
    assert menu is not None

    # Exact key survives
    assert sanitize_act({"face": "微笑", "scene": "cafe/stella"}, menu, line_index=0, character="夏目") == {
        "face": "微笑",
        "scene": "cafe/stella",
    }
    # Unambiguous bare id normalizes to its canonical key
    assert sanitize_act({"scene": "stella"}, menu, line_index=1, character="夏目") == {
        "scene": "cafe/stella",
    }
    # Ambiguous bare id ("park" appears in both cafe and school) is dropped
    assert sanitize_act({"face": "微笑", "scene": "park"}, menu, line_index=2, character="夏目") == {
        "face": "微笑",
    }
    # Hallucinated scene is dropped silently while valid fields survive
    assert sanitize_act({"face": "微笑", "scene": "cafe/moon_base"}, menu, line_index=3, character="夏目") == {
        "face": "微笑",
    }
    assert "scene not in menu" in caplog.text
    # No menu or no scenes in menu drops scene
    assert sanitize_act({"scene": "cafe/stella"}, None, line_index=4, character="夏目") == {}
    assert sanitize_act({"scene": "cafe/stella"}, build_acting_menu(_portrait_payload()), line_index=5, character="夏目") == {}


async def test_build_chat_context_exposes_work_scenes_or_library_fallback(tmp_path, monkeypatch):
    db_path = tmp_path / "scene-ctx.db"
    await init_db(db_path)
    bg_root = tmp_path / "backgrounds"
    char_root = tmp_path / "characters"
    char_root.mkdir()
    _write_bg_pack(bg_root, "cafe", [("stella", "咖啡店"), ("park", "公园")])
    _write_bg_pack(bg_root, "school", [("classroom", "教室")])

    monkeypatch.setattr(
        context_builder,
        "get_settings",
        lambda: SimpleNamespace(backgrounds_dir=bg_root, characters_dir=char_root),
    )

    cafe_pkg = SimpleNamespace(
        folder=char_root / "natsume",
        manifest=SimpleNamespace(name="夏目", work="cafe"),
    )
    unbound_pkg = SimpleNamespace(
        folder=char_root / "guest",
        manifest=SimpleNamespace(name="旅人", work=None),
    )
    pkgs = {"夏目": cafe_pkg, "旅人": unbound_pkg}
    monkeypatch.setattr(context_builder, "get_character_manager", lambda: SimpleNamespace(get_character=pkgs.get))
    monkeypatch.setattr(context_builder, "load_portrait_manifest", lambda folder: None)

    async with get_db(db_path) as conn:
        cafe_ctx = await build_chat_context(
            conn=conn,
            session_id="s-cafe",
            user_prompt="去公园散步吧",
            session_manager=SessionManager(db_path),
            memory_service=None,
            active_profile=SimpleNamespace(id=1, name="夏目", system_prompt="你是夏目。"),
            session=SimpleNamespace(user_id="u1", voice_profile_id=1),
            max_history_override=10,
        )
        assert cafe_ctx.menu is not None
        assert cafe_ctx.menu["scenes"] == ["cafe/stella", "cafe/park"]
        assert "cafe/park（公园）" in cafe_ctx[0].content
        assert "school/classroom" not in cafe_ctx[0].content

        library_ctx = await build_chat_context(
            conn=conn,
            session_id="s-guest",
            user_prompt="去教室看看",
            session_manager=SessionManager(db_path),
            memory_service=None,
            active_profile=SimpleNamespace(id=2, name="旅人", system_prompt="你是旅人。"),
            session=SimpleNamespace(user_id="u1", voice_profile_id=2),
            max_history_override=10,
        )
        assert library_ctx.menu is not None
        assert library_ctx.menu["scenes"] == ["cafe/stella", "cafe/park", "school/classroom"]
        assert "school/classroom（教室）" in library_ctx[0].content


def test_scene_named_in_words_finds_a_picture_or_is_kept_as_a_place():
    menu = build_acting_menu(None, scenes=[("school/gate", "校门"), ("school/sea", "海边")])
    menu["other_scenes"] = other_work_scenes([
        Background("school", "gate", "校门", {}),
        Background("cafe", "park", "游乐园", {}),
        Background("cafe", "sea", "海边", {}),
        Background("cafe", "room", "枣的房间", {}),
    ], menu["scenes"])
    assert menu["other_scenes"] == {"cafe/park": "游乐园", "cafe/sea": "海边"}

    def act(scene):
        line, _ = validate_line({"zh": "走。", "ja": "行こう。", "emotion": "happy", "act": {"scene": scene}})
        return sanitize_act(line.act, menu, line_index=0, character="夏目")

    assert act("校门") == {"scene": "school/gate"}
    assert act("海边") == {"scene": "school/sea"}  # the character's own work wins
    assert act("游乐园") == act("游乐园门口") == act("cafe/park") == {"scene": "cafe/park"}
    assert act("水族馆") == {"place": "水族馆"}
    assert act("枣的房间") == {"place": "枣的房间"}
    assert act("cafe/mars") == {}
    # The model reads its own reply back in the format it is asked to write.
    replay = json.loads(format_lines_turn(
        [{"zh": "走。", "ja": "行こう。", "emotion": "happy", "act": {"place": "水族馆"}}],
        chinese="走。", japanese="行こう。", emotion="happy",
    ))
    assert replay["lines"][0]["act"] == {"scene": "水族馆"}


async def test_context_offers_every_scene_and_says_where_the_story_is(tmp_path, monkeypatch):
    """A work's 17th and later scenes were cut, and the model was never told the current place."""
    db_path = tmp_path / "place.db"
    await init_db(db_path)
    bg_root = tmp_path / "backgrounds"
    char_root = tmp_path / "characters"
    char_root.mkdir()
    folder = _write_bg_pack(bg_root, "cafe", [(f"bg_{i:02d}", f"场景{i:02d}") for i in range(38)])
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    manifest["default"] = "bg_20"
    (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(
        context_builder, "get_settings", lambda: SimpleNamespace(backgrounds_dir=bg_root, characters_dir=char_root)
    )
    package = SimpleNamespace(folder=char_root / "natsume", manifest=SimpleNamespace(name="夏目", work="cafe"))
    monkeypatch.setattr(
        context_builder, "get_character_manager", lambda: SimpleNamespace(get_character={"夏目": package}.get)
    )
    monkeypatch.setattr(context_builder, "load_portrait_manifest", lambda folder: None)
    sm = SessionManager(db_path)

    async def context(profile=None, **settings):
        async with get_db(db_path) as conn:
            return await build_chat_context(
                conn=conn,
                session_id="s-place",
                user_prompt="接下来呢",
                session_manager=sm,
                memory_service=None,
                active_profile=profile or SimpleNamespace(id=1, name="夏目", system_prompt="你是夏目。"),
                session=SimpleNamespace(user_id="u1", voice_profile_id=1, settings_json=json.dumps(settings)),
                max_history_override=4,
            )

    opening = await context()
    assert len(opening.menu["scenes"]) == 38
    assert "cafe/bg_37（场景37）" in opening[0].content
    assert "【当前地点】你和玩家现在在「场景20」" in opening[0].content  # the pack's default, as on stage

    await sm.add_turn("s-place", "user", "我们去那边吧")
    await sm.add_turn("s-place", "assistant", "走吧。", "行こう。", emotion="happy", lines=[{
        "index": 0, "zh": "走吧。", "ja": "行こう。", "emotion": "happy",
        "act": {"scene": "cafe/bg_37"}, "audio": {"status": "skipped", "chunks": []},
    }])
    for i in range(10):
        await sm.add_turn("s-place", "user", f"聊天{i}")
        await sm.add_turn("s-place", "assistant", f"回答{i}。", "うん。", emotion="gentle")
    later = await context()
    assert "【当前地点】你和玩家现在在「场景37」" in later[0].content

    # A place no work has a picture for is remembered all the same.
    await sm.add_turn("s-place", "assistant", "到了。", "着いた。", emotion="happy", lines=[{
        "index": 0, "zh": "到了。", "ja": "着いた。", "emotion": "happy",
        "act": {"place": "水族馆"}, "audio": {"status": "skipped", "chunks": []},
    }])
    assert "【当前地点】你和玩家现在在「水族馆」" in (await context())[0].content

    # The player's proposal is told to the model right in the turn.
    async with get_db(db_path) as conn:
        moving = await build_chat_context(
            conn=conn, session_id="s-place", user_prompt="我们去场景03吧", session_manager=sm, memory_service=None,
            active_profile=SimpleNamespace(id=1, name="夏目", system_prompt="你是夏目。"), max_history_override=4,
        )
    assert '"scene": "cafe/bg_03"' in moving[0].content
    assert moving.menu["move_proposal"]["scene"] == "cafe/bg_03" and moving.menu["current_scene"] == "水族馆"
    assert "move_proposal" not in later.menu

    # A background chosen by hand stays, so no other place is offered.
    pinned = await context(advBackground="cafe/bg_05")
    assert "【当前地点】你和玩家现在在「场景05」" in pinned[0].content
    assert "scenes" not in pinned.menu and "scene 用来切换背景地点" not in pinned[0].content
    plain = await context(advBackground="none")
    assert "【当前地点】" not in plain[0].content and "scenes" not in plain.menu
    # A chosen background that is no longer installed falls back to auto, as on stage.
    assert "现在在「水族馆」" in (await context(advBackground="cafe/deleted"))[0].content


async def test_character_without_a_work_is_not_placed_in_the_first_library_scene(tmp_path, monkeypatch):
    db_path = tmp_path / "guest.db"
    await init_db(db_path)
    bg_root = tmp_path / "backgrounds"
    _write_bg_pack(bg_root, "cafe", [("amusement_park", "游乐园")])
    monkeypatch.setattr(
        context_builder, "get_settings", lambda: SimpleNamespace(backgrounds_dir=bg_root, characters_dir=tmp_path / "c")
    )
    monkeypatch.setattr(context_builder, "get_character_manager", lambda: SimpleNamespace(get_character=lambda name: None))

    async def content(profile):
        async with get_db(db_path) as conn:
            ctx = await build_chat_context(
                conn=conn, session_id="s-guest", user_prompt="你好", session_manager=SessionManager(db_path),
                memory_service=None, active_profile=profile,
                session=SimpleNamespace(user_id="u1", voice_profile_id=2), max_history_override=4,
            )
        return ctx[0].content

    guest = await content(SimpleNamespace(id=2, name="旅人", system_prompt="你是旅人。"))
    assert "cafe/amusement_park（游乐园）" in guest and "【当前地点】" not in guest
    # The built-in character starts at her own seaside and can come back to it.
    shiori = await content(SimpleNamespace(id=3, name="澄川 栞", system_prompt="你是栞。", package_id="builtin_shiori"))
    assert "【当前地点】你和玩家现在在「海边黄昏」" in shiori
    assert "builtin_shiori/seaside_sunset（海边黄昏）、cafe/amusement_park（游乐园）" in shiori


async def test_stream_coordinator_sanitizes_and_deduplicates_line_scenes(tmp_path):
    db_path = tmp_path / "stream-scene.db"
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    await init_db(db_path)

    wav_path = audio_dir / "line.wav"
    wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    tts = SimpleNamespace(
        audio_dir=audio_dir,
        synthesize_to_file=AsyncMock(return_value=("/audio/line.wav", wav_path, {})),
    )

    reply = {
        "lines": [
            {"zh": "去公园吧。", "ja": "公園へ行こう。", "emotion": "happy", "act": {"scene": "park"}},
            {"zh": "这里风好舒服。", "ja": "風が気持ちいいね。", "emotion": "happy", "act": {"scene": "cafe/park"}},
            {"zh": "去外太空吧。", "ja": "宇宙へ行こう。", "emotion": "happy", "act": {"scene": "cafe/mars"}},
            {"zh": "还是回咖啡店吧。", "ja": "やっぱりお店に戻ろう。", "emotion": "gentle", "act": {"scene": "cafe/stella"}},
        ]
    }

    async def stream_chat(*args, **kwargs):
        yield json.dumps(reply, ensure_ascii=False)

    menu = build_acting_menu(None, scenes=[("cafe/stella", "咖啡店"), ("cafe/park", "公园")])
    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=stream_chat, api_key="sk-test"),
        messages=[ChatMessage(role="user", content="出去走走")],
        model_name="mock-model",
        actual_provider_id="mock",
        session_id="s-scene-stream",
        prompt="出去走走",
        tts_service=tts,
        db_path=str(db_path),
        metrics_collector=MetricsCollector(db_path=str(db_path)),
        affection_service=AffectionService(db_path=str(db_path)),
        acting_menu=menu,
        character_name="夏目",
    )

    emitted_lines = []
    async for event in coordinator:
        if event.get("event") == "line":
            emitted_lines.append(event["data"])

    assert [line["act"] for line in emitted_lines] == [
        {"scene": "cafe/park"},
        {},  # duplicate consecutive scene suppressed
        {},  # hallucinated scene dropped
        {"scene": "cafe/stella"},
    ]


# ==================== Emotional Continuity ====================


def test_emotional_continuity_skips_empty_or_purely_neutral_history():
    assert extract_emotional_arc([]) is None
    assert build_emotion_continuity_hint([ChatMessage(role="user", content="你好")]) is None

    neutral_msgs = [
        ChatMessage(role="system", content="你是测试角色。"),
        ChatMessage(role="user", content="你好"),
        _assistant_lines_msg(("你好呀。", "こんにちは。", "gentle")),
        ChatMessage(role="user", content="今天怎么样"),
        _assistant_lines_msg(("挺好的。", "いいですよ。", "gentle"), ("你呢？", "あなたは？", "gentle")),
        ChatMessage(role="user", content="我也挺好"),
    ]
    assert build_emotion_continuity_hint(neutral_msgs) is None


def test_emotional_continuity_captures_single_turn_multi_turn_and_cooldown_arc():
    # Single non-neutral turn
    single = [
        ChatMessage(role="user", content="你好可爱"),
        _assistant_lines_msg(("才、才没有呢！", "べ、別に！", "shy")),
    ]
    hint_single = build_emotion_continuity_hint(single)
    assert hint_single is not None
    assert "害羞腼腆（shy）" in hint_single
    assert len(hint_single.splitlines()) == 2
    assert len(hint_single) <= 140

    # Multi-turn arc keeps only the last 3 assistant turns
    multi = [
        _assistant_lines_msg(("好冷淡。", "冷たい。", "cool")),
        _assistant_lines_msg(("哈哈真开心。", "楽しいね。", "happy")),
        _assistant_lines_msg(("诶……你在夸我吗。", "えっ……。", "shy")),
        _assistant_lines_msg(("讨厌啦。", "もう。", "tsundere")),
    ]
    arc = extract_emotional_arc(multi)
    assert arc is not None
    assert arc.recent_turn_emotions == ("happy", "shy", "tsundere")
    assert arc.latest_line_emotion == "tsundere"
    hint_multi = format_emotion_continuity_hint(arc)
    assert hint_multi is not None
    assert "开心轻快 → 害羞腼腆 → 傲娇别扭" in hint_multi
    assert "冷静沉稳" not in hint_multi

    # Cooldown momentum: angry -> gentle keeps residual momentum hint
    cooldown = [
        _assistant_lines_msg(("真是太过分了！", "ひどい！", "angry")),
        _assistant_lines_msg(("呼……算了，这次先原谅你。", "ふう……許してあげる。", "gentle")),
    ]
    hint_cooldown = build_emotion_continuity_hint(cooldown)
    assert hint_cooldown is not None
    assert "生气不满（angry）" in hint_cooldown
    assert "温柔平静（gentle）" in hint_cooldown


def test_emotional_continuity_respects_token_budget_and_handles_legacy_turns():
    turns = [
        SessionTurn(role="assistant", content_chinese="哼！", content_japanese="ふん！", emotion="angry"),
    ]
    hint = build_emotion_continuity_hint(turns)
    assert hint is not None and "生气不满（angry）" in hint

    # Over tight budget -> cleanly skipped
    huge = [
        ChatMessage(role="system", content="测" * 500),
        _assistant_lines_msg(("好开心！", "嬉しい！", "happy")),
    ]
    assert build_emotion_continuity_hint(huge, token_budget=100) is None

    # Malformed JSON assistant content never crashes
    broken = [ChatMessage(role="assistant", content="{not valid json")]
    assert build_emotion_continuity_hint(broken) is None


async def test_build_chat_context_injects_continuity_with_zero_extra_db_queries(tmp_path):
    db_path = tmp_path / "continuity-ctx.db"
    await init_db(db_path)
    sm = SessionManager(db_path)
    await sm.add_turn("s-emo", "user", "你今天特别好看")
    await sm.add_turn(
        "s-emo",
        "assistant",
        "突、突然说什么呢！",
        "きゅ、急に何を言い出すの！",
        emotion="shy",
        lines=[{
            "index": 0,
            "zh": "突、突然说什么呢！",
            "ja": "きゅ、急に何を言い出すの！",
            "emotion": "shy",
            "act": {},
            "audio": {"status": "ready", "chunks": []},
        }],
    )
    await sm.add_turn("s-emo", "user", "是真的呀")

    message_queries = 0
    async with get_db(db_path) as conn:
        original_execute = conn.execute

        def counting_execute(sql, *args, **kwargs):
            nonlocal message_queries
            if "FROM messages" in str(sql):
                message_queries += 1
            return original_execute(sql, *args, **kwargs)

        conn.execute = counting_execute  # type: ignore[method-assign]
        ctx = await build_chat_context(
            conn=conn,
            session_id="s-emo",
            user_prompt="是真的呀",
            session_manager=sm,
            memory_service=None,
            active_profile=SimpleNamespace(id=1, name="夏目", system_prompt="你是夏目。"),
            # The plain sky: with places to go, the last one is looked up in a query of its own.
            session=SimpleNamespace(user_id="u1", voice_profile_id=1, settings_json='{"advBackground": "none"}'),
            max_history_override=10,
        )

    assert message_queries == 1, "emotional continuity must reuse loaded history with zero extra DB queries"
    assert "【情绪连续性】" in ctx[0].content
    assert "害羞腼腆（shy）" in ctx[0].content
