"""Benchmark cross-session message search (`crud.search_messages`) on a synthetic SQLite DB.

Usage:
    uv run python scripts/bench_session_search.py
    uv run python scripts/bench_session_search.py --rows 50000 --runs 7 --warmup 1 --seed 42
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import random
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

from galgame2voice.database import crud
from galgame2voice.database.crud_modules.session_search import _encode_cursor
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db


def _build_synthetic_dataset(
    rows: int,
    seed: int,
) -> tuple[list[str], list[tuple[str, str, int]], list[tuple[str, str, str, str, str | None, str]]]:
    """Generates deterministic profiles, sessions, and messages matching production storage format."""
    rng = random.Random(seed)
    profile_names = ["Sakura", "Yuki", "Shiori", "Aoi"]
    num_sessions = 100
    sessions: list[tuple[str, str, int]] = []
    for i in range(num_sessions):
        title = "" if i % 3 == 0 else f"会话标题 {i}"
        sessions.append((f"s_{i:03d}", title, (i % len(profile_names)) + 1))

    zh_pool = [
        "今天天气真好，我们一起去海边散步吧。",
        "晚风轻轻吹过樱花树梢，天空变成了淡淡的橘红色。",
        "你刚才说的那本书我也想看看，借我两天好不好？",
        "放学后去天台看日落吧，顺便带两罐热饮。",
        "平常的对话内容，记录着每天的点点滴滴。",
        "雨停了以后空气里有一股泥土和青草的味道。",
        "明天早上有测验，今晚得早点复习才行。",
        "刚才在商店街看到一只特别亲人的三花猫。",
    ]
    ja_pool = [
        "今日もいい天気だね、一緒に海辺を散歩しよう。",
        "夜風が桜の梢を揺らして、空が淡いオレンジ色に染まった。",
        "さっき話していた本、私も読んでみたいな。",
        "放課後に屋上で夕日を見ようよ、温かい飲み物も買って。",
        "普通の会話メッセージだけど、大切な思い出だよ。",
        "雨が上がって、土と草の匂いがしてきたね。",
        "明日の朝は小テストだから、今夜は早めに復習しないと。",
        "さっき商店街で人懐っこい三毛猫を見かけたよ。",
    ]
    emotions = ("neutral", "happy", "gentle", "shy", "surprised")
    faces = ("smile", "normal", "blush", "think")

    # Evenly spaced timestamps so cursor pages behave deterministically, with occasional ties.
    base_year = 2026
    rare_step = max(1, rows // 50)
    many_step = 5
    lines_only_step = max(1, rows // 200)
    japanese_step = max(1, rows // 200)
    ascii_special_step = max(1, rows // 50)
    unicode_escaped_step = max(1, rows // 200)
    corrupt_indices = {
        rows // 10,
        rows // 4,
        rows // 2,
        (rows * 3) // 4,
        max(0, rows - 5),
    }

    messages: list[tuple[str, str, str, str, str | None, str]] = []
    for i in range(rows):
        sid = f"s_{i % num_sessions:03d}"
        is_assistant = i % 2 == 1
        role = "assistant" if is_assistant else "user"

        # Construct ISO-like SQLite timestamps (oldest -> newest) with occasional ties.
        bucket = i // 2
        month = (bucket // 4000) % 12 + 1
        day = (bucket // 140) % 28 + 1
        hour = (bucket // 60) % 24
        minute = bucket % 60
        second = (i % 4) * 15
        created_at = f"{base_year}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d}"

        zh = rng.choice(zh_pool)
        ja = rng.choice(ja_pool) if is_assistant else ""

        if i % many_step == 0:
            zh = f"今天天气真好！{zh}（#{i}）"
        else:
            zh = f"{zh}（#{i}）"

        if i % rare_step == 7:
            zh = f"{zh} 稀有流星雨"

        if i % ascii_special_step == 11:
            zh = f"{zh} 100%_Star\\Path HelloWorld\t\"quoted\"\nnext"

        lines_json: str | None = None
        if is_assistant:
            if i in corrupt_indices:
                lines_json = "{corrupt_json"
            else:
                line_count = 2 if (i % 3 != 0) else 3
                extra_zh = ""
                extra_ja = ""
                if i % lines_only_step == 13:
                    extra_zh = " 隐藏分句彩蛋"
                if i % japanese_step == 17:
                    extra_ja = " 秘密の約束だよ"
                lines = [
                    {
                        "index": 0,
                        "zh": zh,
                        "ja": ja,
                        "emotion": rng.choice(emotions),
                        "act": {"face": rng.choice(faces)},
                        "audio": {"status": "skipped", "chunks": []},
                    },
                    {
                        "index": 1,
                        "zh": f"第二句台词，{rng.choice(zh_pool)}{extra_zh}",
                        "ja": f"二番目のセリフ、{rng.choice(ja_pool)}{extra_ja}",
                        "emotion": rng.choice(emotions),
                        "act": {},
                        "audio": {"status": "skipped", "chunks": []},
                    },
                ]
                if line_count == 3:
                    lines.append(
                        {
                            "index": 2,
                            "zh": f"第三句补充：{rng.choice(zh_pool)}",
                            "ja": f"三番目：{rng.choice(ja_pool)}",
                            "emotion": rng.choice(emotions),
                            "act": {},
                            "audio": {"status": "skipped", "chunks": []},
                        }
                    )
                ensure_ascii = i % unicode_escaped_step == 19
                lines_json = json.dumps(lines, ensure_ascii=ensure_ascii)

        messages.append((sid, role, zh, ja, lines_json, created_at))

    return profile_names, sessions, messages


async def _populate_db(db_path: Path, rows: int, seed: int) -> tuple[int, int, str]:
    await init_db(db_path)
    profile_names, sessions, messages = _build_synthetic_dataset(rows, seed)
    lines_json_count = sum(1 for row in messages if row[4] is not None)

    async with get_db(db_path) as conn:
        profile_ids: list[int] = []
        for name in profile_names:
            profile = await crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name=name,
                    gpt_weights_path="",
                    sovits_weights_path="",
                    prompt_text="",
                ),
            )
            profile_ids.append(profile.id)
        remapped_sessions = [
            (sid, title, profile_ids[(slot - 1) % len(profile_ids)])
            for sid, title, slot in sessions
        ]
        await conn.executemany(
            "INSERT INTO sessions (id, title, voice_profile_id) VALUES (?, ?, ?);",
            remapped_sessions,
        )
        await conn.executemany(
            """
            INSERT INTO messages (session_id, role, content_chinese, content_japanese, lines_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            messages,
        )
        await conn.commit()

        mid_id = max(1, rows // 2)
        cur = await conn.execute("SELECT id, created_at FROM messages WHERE id = ?;", (mid_id,))
        mid_row = await cur.fetchone()
        fallback_cursor = _encode_cursor(mid_row[1], mid_row[0]) if mid_row else _encode_cursor("2026-06-01 00:00:00", 1)

    return len(messages), lines_json_count, fallback_cursor


async def _measure_case(
    conn,
    *,
    query: str,
    limit: int,
    offset: int,
    cursor: str | None,
    warmup: int,
    runs: int,
) -> tuple[float, float, float, int | None, int, str | None]:
    for _ in range(warmup):
        await crud.search_messages(conn, query, limit=limit, offset=offset, cursor=cursor)

    timings_ms: list[float] = []
    last_res = None
    for _ in range(runs):
        t0 = time.perf_counter()
        last_res = await crud.search_messages(conn, query, limit=limit, offset=offset, cursor=cursor)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)

    assert last_res is not None
    return (
        statistics.median(timings_ms),
        min(timings_ms),
        max(timings_ms),
        last_res["total"],
        len(last_res["results"]),
        last_res["next_cursor"],
    )


async def _run_benchmark(rows: int, runs: int, warmup: int, seed: int, limit: int) -> None:
    with tempfile.TemporaryDirectory(prefix="g2v_bench_search_") as tmpdir:
        db_path = Path(tmpdir) / "bench_search.db"
        t_build = time.perf_counter()
        total_rows, lines_json_count, fallback_cursor = await _populate_db(db_path, rows, seed)
        build_s = time.perf_counter() - t_build
        db_size_mb = db_path.stat().st_size / (1024 * 1024)

        cpu_name = platform.processor() or os.environ.get("PROCESSOR_IDENTIFIER", "unknown")
        print(f"OS: {platform.platform()}")
        print(f"CPU: {cpu_name} ({os.cpu_count()} logical cores)")
        print(f"Python: {sys.version.split()[0]} | SQLite: {sqlite3.sqlite_version}")
        print(
            f"Dataset: rows={total_rows}, lines_json={lines_json_count}, "
            f"db_size={db_size_mb:.2f} MB, seed={seed}, build={build_s:.2f}s"
        )
        print(f"Params: limit={limit}, warmup={warmup}, runs={runs}")
        print()

        cases: list[tuple[str, str, int]] = [
            ("rare", "稀有流星雨", 0),
            ("many", "今天天气真好", 0),
            ("miss", "完全不存在的关键词xyz", 0),
            ("lines_only", "隐藏分句彩蛋", 0),
            ("japanese", "秘密の約束", 0),
            ("ascii_special", "100%_star\\path", 0),
            ("meta_false_pos", "skipped", 0),
            ("past_end_offset", "稀有流星雨", 100),
        ]

        header = "| case | page | median_ms | min_ms | max_ms | total | returned |"
        sep = "| --- | --- | ---: | ---: | ---: | ---: | ---: |"
        print(header)
        print(sep)

        async with get_db(db_path) as conn:
            for label, query, offset in cases:
                med1, min1, max1, total1, ret1, next_cursor = await _measure_case(
                    conn,
                    query=query,
                    limit=limit,
                    offset=offset,
                    cursor=None,
                    warmup=warmup,
                    runs=runs,
                )
                print(
                    f"| {label} | p1 (off={offset}) | {med1:.2f} | {min1:.2f} | {max1:.2f} | "
                    f"{total1} | {ret1} |"
                )

                if offset == 0:
                    page2_cursor = next_cursor or fallback_cursor
                    cursor_kind = "p2 (next)" if next_cursor else "p2 (mid)"
                    med2, min2, max2, total2, ret2, _ = await _measure_case(
                        conn,
                        query=query,
                        limit=limit,
                        offset=0,
                        cursor=page2_cursor,
                        warmup=warmup,
                        runs=runs,
                    )
                    print(
                        f"| {label} | {cursor_kind} | {med2:.2f} | {min2:.2f} | {max2:.2f} | "
                        f"{total2} | {ret2} |"
                    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark cross-session search performance.")
    parser.add_argument("--rows", type=int, default=50000, help="Number of synthetic messages (default: 50000)")
    parser.add_argument("--runs", type=int, default=7, help="Measured runs per case (default: 7)")
    parser.add_argument("--warmup", type=int, default=1, help="Warmup runs per case (default: 1)")
    parser.add_argument("--seed", type=int, default=42, help="PRNG seed (default: 42)")
    parser.add_argument("--limit", type=int, default=30, help="Page size limit (default: 30)")
    args = parser.parse_args()
    asyncio.run(_run_benchmark(args.rows, args.runs, args.warmup, args.seed, args.limit))


if __name__ == "__main__":
    main()
