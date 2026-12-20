"""Tests for story event trigger preview API, parity with select_triggered_story_event, and save/reload round-trip."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import struct
from types import SimpleNamespace
import wave

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_database_path, init_db
from galgame2voice.main import create_app
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig
from galgame2voice.services.builtin_characters import BUILTIN_SHIORI_ID
from galgame2voice.services.character_behavior import (
    clear_behavior_cache,
    select_triggered_story_event,
    validate_behavior_file,
)
from galgame2voice.services.character_manager import CharacterManager

BASE_URL = "http://127.0.0.1:8080"
PREVIEW_URL = "/api/characters/{cid}/behavior/story-preview"


def _write_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", 0) * n_frames)


def _create_pack(chars_dir: Path, folder_name: str, *, char_id: str, name: str, behavior: dict) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    _write_wav(pack_dir / "refs" / "gentle.wav")
    manifest = {
        "id": char_id,
        "name": name,
        "aliases": [],
        "default_emotion": "gentle",
        "system_prompt": f"你是{name}。",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "こんにちは、今日はいい天気ですね。",
                "lang": "ja",
            }
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (pack_dir / "behavior.json").write_text(
        json.dumps(behavior, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return pack_dir


def _sample_events_config(events: list[dict] | None = None) -> dict:
    return {
        "version": "1.0",
        "inherit_default_compliments": True,
        "base_turn_points": 1,
        "max_turn_points": 10,
        "min_turn_points": -10,
        "story_events": events if events is not None else [
            {
                "id": "ev_once_rain",
                "title": "雨夜躲雨",
                "min_level": 1,
                "max_level": 3,
                "keywords": [],
                "scene": "cafe/rain",
                "prompt_hint": "一起在咖啡馆屋檐下躲雨",
                "choices": ["递出雨伞", "再等等雨停"],
                "once": True,
            },
            {
                "id": "ev_stars",
                "title": "夜空观星",
                "min_level": 2,
                "max_level": 4,
                "keywords": ["星星", "Star"],
                "scene": None,
                "prompt_hint": "抬头聊起星座和愿望",
                "choices": ["指认北极星", "许一个愿"],
                "once": False,
            },
            {
                "id": "ev_fallback",
                "title": "午后闲聊",
                "min_level": 1,
                "keywords": [],
                "scene": None,
                "prompt_hint": "轻松聊聊今天的见闻",
                "once": False,
            },
        ],
    }


def _snapshot_db(db_path: Path) -> dict[str, list[tuple]]:
    with closing(sqlite3.connect(db_path)) as conn:
        out: dict[str, list[tuple]] = {}
        for table in ("voice_profiles", "character_affection", "sessions", "messages"):
            out[table] = conn.execute(f"SELECT * FROM {table}").fetchall()
        return out


@pytest.fixture
async def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    clear_behavior_cache()

    chars_dir = tmp_path / "characters"
    alice_dir = _create_pack(
        chars_dir,
        "alice",
        char_id="alice",
        name="爱丽丝",
        behavior=_sample_events_config(),
    )

    await init_db()
    mgr = CharacterManager.get_instance(chars_dir)
    mgr.discover_characters()

    db_path = get_database_path()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, "
            "prompt_text, is_default) VALUES (1, '爱丽丝', 'a.ckpt', 'a.pth', 'a.wav', 'テスト', 1);"
        )
        conn.execute(
            "INSERT INTO voice_profiles (id, name, package_id, gpt_weights_path, sovits_weights_path, ref_audio_path, "
            "prompt_text, is_default) VALUES (2, '澄川 栞', ?, '', '', '', '', 0);",
            (BUILTIN_SHIORI_ID,),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, title, voice_profile_id) VALUES ('s1', 'u1', '测试会话', 1);"
        )
        conn.execute(
            "INSERT INTO character_affection (user_id, character_id, affection_score, affection_level, interaction_count) "
            "VALUES ('u1', 1, 25, 2, 3);"
        )

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        yield SimpleNamespace(
            root=tmp_path,
            client=client,
            alice_dir=alice_dir,
            db_path=db_path,
        )

    CharacterManager.reset_instance()
    clear_behavior_cache()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_story_preview_reports_every_reason_code(api_env) -> None:
    events = [
        {
            "id": "ev_seen",
            "title": "已触发一次",
            "min_level": 1,
            "prompt_hint": "跳过",
            "once": True,
        },
        {
            "id": "ev_low",
            "title": "等级太低",
            "min_level": 4,
            "prompt_hint": "需要更熟络",
            "once": True,
        },
        {
            "id": "ev_high",
            "title": "等级过高",
            "min_level": 1,
            "max_level": 1,
            "prompt_hint": "仅限初识",
            "once": True,
        },
        {
            "id": "ev_scene",
            "title": "场景不符",
            "min_level": 1,
            "max_level": 5,
            "scene": "library/night",
            "prompt_hint": "必须在图书馆",
            "once": True,
        },
        {
            "id": "ev_kw",
            "title": "缺关键词",
            "min_level": 1,
            "keywords": ["咖啡"],
            "prompt_hint": "聊咖啡",
            "once": True,
        },
        {
            "id": "ev_hit",
            "title": "命中事件",
            "min_level": 2,
            "max_level": 3,
            "keywords": ["rain"],
            "scene": "rain",
            "prompt_hint": "雨中相遇",
            "choices": ["撑伞", "同行"],
            "once": False,
        },
        {
            "id": "ev_after",
            "title": "后面不会检查",
            "min_level": 1,
            "prompt_hint": "排队在后面",
            "once": False,
        },
    ]

    resp = await api_env.client.post(
        PREVIEW_URL.format(cid=1),
        json={
            "config": _sample_events_config(events),
            "level": 2,
            "message": "Look at the RAIN today",
            "scene": "cafe/rain",
            "seen_event_ids": ["ev_seen", "ev_hit"],  # ev_hit has once=False so must still trigger
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["triggered"] == {
        "id": "ev_hit",
        "title": "命中事件",
        "prompt_hint": "雨中相遇",
        "choices": ["撑伞", "同行"],
    }
    reasons = [item["reason"] for item in data["checks"]]
    assert reasons == [
        "once_seen",
        "level_low",
        "level_high",
        "scene_mismatch",
        "keyword_missing",
        "triggered",
        "not_reached",
    ]
    assert all(isinstance(item["message"], str) and item["message"].strip() for item in data["checks"])
    assert [item["triggered"] for item in data["checks"]] == [False, False, False, False, False, True, False]


@pytest.mark.asyncio
async def test_story_preview_allows_builtin_character_and_returns_404_for_missing(api_env) -> None:
    payload = {
        "config": _sample_events_config(),
        "level": 2,
        "message": "看星星吧",
        "scene": None,
        "seen_event_ids": [],
    }
    builtin_resp = await api_env.client.post(PREVIEW_URL.format(cid=2), json=payload)
    assert builtin_resp.status_code == 200
    assert builtin_resp.json()["triggered"]["id"] == "ev_stars"

    missing_resp = await api_env.client.post(PREVIEW_URL.format(cid=999), json=payload)
    assert missing_resp.status_code == 404


@pytest.mark.asyncio
async def test_story_preview_rejects_invalid_config_with_chinese_422(api_env) -> None:
    # 1. min_level > max_level
    bad_bounds = _sample_events_config([
        {
            "id": "ev_bad",
            "title": "越界",
            "min_level": 4,
            "max_level": 2,
            "prompt_hint": "不可能触发",
        }
    ])
    resp = await api_env.client.post(PREVIEW_URL.format(cid=1), json={"config": bad_bounds, "level": 2, "message": ""})
    assert resp.status_code == 422
    assert "行为配置校验失败" in resp.json()["detail"]
    assert "min_level" in resp.json()["detail"]

    # 2. blank title
    bad_title = _sample_events_config([{"id": "ev_t", "title": "   ", "prompt_hint": "有提示"}])
    resp2 = await api_env.client.post(PREVIEW_URL.format(cid=1), json={"config": bad_title, "level": 2, "message": ""})
    assert resp2.status_code == 422
    assert "行为配置校验失败" in resp2.json()["detail"]

    # 3. duplicate id
    dup_id = _sample_events_config([
        {"id": "same", "title": "一", "prompt_hint": "提示一"},
        {"id": "same", "title": "二", "prompt_hint": "提示二"},
    ])
    resp3 = await api_env.client.post(PREVIEW_URL.format(cid=1), json={"config": dup_id, "level": 2, "message": ""})
    assert resp3.status_code == 422
    assert "duplicate story event id" in resp3.json()["detail"]

    # 4. choice exceeding 80 chars
    long_choice = _sample_events_config([
        {"id": "ev_c", "title": "长选项", "prompt_hint": "提示", "choices": ["选" * 81, "短"]}
    ])
    resp4 = await api_env.client.post(PREVIEW_URL.format(cid=1), json={"config": long_choice, "level": 2, "message": ""})
    assert resp4.status_code == 422
    assert "行为配置校验失败" in resp4.json()["detail"]

    # 5. non-object config
    resp5 = await api_env.client.post(PREVIEW_URL.format(cid=1), json={"config": ["bad"], "level": 2, "message": ""})
    assert resp5.status_code == 422
    assert "JSON 对象" in resp5.json()["detail"]


@pytest.mark.asyncio
async def test_story_preview_is_strictly_read_only(api_env) -> None:
    behavior_path = api_env.alice_dir / "behavior.json"
    bytes_before = behavior_path.read_bytes()
    mtime_before = behavior_path.stat().st_mtime_ns
    db_before = _snapshot_db(api_env.db_path)

    # Preview with unsaved draft different from disk
    draft = _sample_events_config([
        {
            "id": "ev_unsaved_only",
            "title": "草稿事件",
            "min_level": 1,
            "prompt_hint": "仅草稿",
            "once": True,
        }
    ])
    resp = await api_env.client.post(
        PREVIEW_URL.format(cid=1),
        json={"config": draft, "level": 5, "message": "hello", "scene": "beach", "seen_event_ids": []},
    )
    assert resp.status_code == 200
    assert resp.json()["triggered"]["id"] == "ev_unsaved_only"

    assert behavior_path.read_bytes() == bytes_before
    assert behavior_path.stat().st_mtime_ns == mtime_before
    assert _snapshot_db(api_env.db_path) == db_before


@pytest.mark.asyncio
async def test_story_preview_matches_select_triggered_story_event_across_parity_table(api_env) -> None:
    base_events = _sample_events_config()["story_events"]
    swapped_events = [base_events[2], base_events[1], base_events[0]]
    cases = [
        # (name, events, level, message, scene, seen_event_ids, expected_id)
        ("empty_list", [], 3, "星星", "cafe/rain", [], None),
        ("scene_exact_first", base_events, 2, "星星", "cafe/rain", [], "ev_once_rain"),
        ("scene_suffix_first", base_events, 2, "星星", "rain", [], "ev_stars"),
        ("scene_mismatch_falls_to_kw", base_events, 2, "今晚的星星真亮", "library", [], "ev_stars"),
        ("scene_missing_falls_to_fallback", base_events, 1, "你好", None, [], "ev_fallback"),
        ("once_seen_skips_first", base_events, 2, "看星星", "cafe/rain", ["ev_once_rain"], "ev_stars"),
        ("once_false_not_skipped", base_events, 2, "看星星", "library", ["ev_stars"], "ev_stars"),
        ("kw_case_insensitive", base_events, 3, "wish upon a STAR", None, [], "ev_stars"),
        ("kw_missing_falls_to_fallback", base_events, 3, "今天天气不错", None, [], "ev_fallback"),
        ("level_low_for_stars", base_events, 1, "星星", None, [], "ev_fallback"),
        ("level_high_for_rain_and_stars", base_events, 5, "星星", "cafe/rain", [], "ev_fallback"),
        ("level_high_only_rain_max_3", base_events, 4, "hello", "cafe/rain", [], "ev_fallback"),
        ("rain_at_max_level_3", base_events, 3, "hello", "cafe/rain", [], "ev_once_rain"),
        ("stars_at_min_level_2", base_events, 2, "star", None, [], "ev_stars"),
        ("stars_at_max_level_4", base_events, 4, "star", None, [], "ev_stars"),
        ("swapped_order_changes_winner", swapped_events, 2, "star", "cafe/rain", [], "ev_fallback"),
        ("suffix_match_work_prefix", base_events, 2, "hi", "alt_work/cafe/rain", [], "ev_fallback"),
    ]
    # Add explicit short-suffix match case
    short_scene_events = [
        {"id": "ev_short", "title": "短后缀", "min_level": 1, "scene": "beach", "prompt_hint": "海边", "once": False},
    ]
    cases.append(("short_suffix_match", short_scene_events, 1, "", "summer/beach", [], "ev_short"))
    cases.append(("short_suffix_no_match", short_scene_events, 1, "", None, [], None))

    for name, events, level, message, scene, seen, expected_id in cases:
        cfg_dict = _sample_events_config(events)
        cfg_model = CharacterBehaviorConfig.model_validate(cfg_dict)
        runtime_hit = select_triggered_story_event(
            cfg_model,
            level=level,
            user_message=message,
            scene_id=scene,
            seen_event_ids=seen,
        )
        resp = await api_env.client.post(
            PREVIEW_URL.format(cid=1),
            json={
                "config": cfg_dict,
                "level": level,
                "message": message,
                "scene": scene,
                "seen_event_ids": seen,
            },
        )
        assert resp.status_code == 200, f"case {name} failed: {resp.text}"
        body = resp.json()
        first_triggered = next((c["id"] for c in body["checks"] if c["reason"] == "triggered"), None)
        runtime_id = runtime_hit.id if runtime_hit is not None else None
        api_id = body["triggered"]["id"] if body["triggered"] is not None else None
        assert first_triggered == runtime_id == api_id == expected_id, (
            f"case {name}: checks={first_triggered}, runtime={runtime_id}, api={api_id}, expected={expected_id}"
        )


@pytest.mark.asyncio
async def test_put_reordered_events_with_and_without_max_level_validates_on_disk(api_env) -> None:
    reordered = [
        {
            "id": "ev_second_now_first",
            "title": "新第一",
            "min_level": 2,
            "max_level": 4,
            "keywords": ["花火"],
            "scene": None,
            "prompt_hint": "夏日烟花",
            "choices": ["看烟花", "去摊位"],
            "once": True,
        },
        {
            "id": "ev_no_cap",
            "title": "不设上限",
            "min_level": 1,
            "keywords": [],
            "scene": "cafe/rain",
            "prompt_hint": "没有 max_level 字段",
            "once": False,
        },
    ]
    payload = _sample_events_config(reordered)
    put_resp = await api_env.client.put("/api/characters/1/behavior", json=payload)
    assert put_resp.status_code == 200

    loaded_cfg, loaded_path, err = validate_behavior_file(api_env.alice_dir)
    assert err is None
    assert loaded_path is not None
    assert loaded_cfg is not None
    assert [ev.id for ev in loaded_cfg.story_events] == ["ev_second_now_first", "ev_no_cap"]
    assert loaded_cfg.story_events[0].max_level == 4
    assert loaded_cfg.story_events[1].max_level is None
    assert loaded_cfg.story_events[0].choices == ["看烟花", "去摊位"]


@pytest.mark.asyncio
async def test_story_preview_unnamed_once_event_allocated_id_matches_once_seen(api_env) -> None:
    """Matches buildGuidedPayload output when event 0 is 'intro' and event 1 was unnamed (-> 'event_1')."""
    draft = _sample_events_config([
        {
            "id": "intro",
            "title": "开场",
            "min_level": 5,
            "keywords": [],
            "scene": None,
            "prompt_hint": "高好感开场",
            "once": True,
        },
        {
            "id": "event_1",
            "title": "无名一次性事件",
            "min_level": 1,
            "keywords": [],
            "scene": None,
            "prompt_hint": "第一次触发",
            "once": True,
        },
    ])
    resp = await api_env.client.post(
        PREVIEW_URL.format(cid=1),
        json={
            "config": draft,
            "level": 2,
            "message": "你好",
            "scene": None,
            "seen_event_ids": ["event_1"],
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["triggered"] is None
    assert data["checks"][1]["id"] == "event_1"
    assert data["checks"][1]["reason"] == "once_seen"
    assert data["checks"][1]["triggered"] is False
