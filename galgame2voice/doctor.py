"""
``galgame2voice doctor`` — one-shot environment diagnosis.

Why this exists
---------------
The README happy path is short, but the real runtime contract spans the Python
interpreter, four writable directories, a SQLite file, ffmpeg, an optional
GPT-SoVITS server, and an optional LLM/STT provider.
When one of those is missing or misconfigured the first symptom is usually a
stack trace deep inside a chat request — the most expensive place to learn about
it. ``doctor`` reports the same facts up front and puts the fix next to each
finding.

Statuses
--------
``OK``    works
``WARN``  works, but something is missing or worth knowing about
``FAIL``  blocks a feature or prevents startup
``SKIP``  not applicable / not enabled

Exit code is 0 when nothing FAILed and 1 otherwise, so it can gate a script.

Note: like application startup, ``doctor`` creates any missing data/audio/logs
/characters directories and writes a short-lived probe file to confirm they are
writable. It never modifies the database.
"""

import argparse
import asyncio
from contextlib import closing
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

from galgame2voice.config import Settings, get_settings, require_settings
from galgame2voice.database.backups import sqlite_readonly_uri
from galgame2voice.database.session import get_database_path
from galgame2voice.doctor_checks import (  # noqa: F401
    DEGRADED, FAIL, FAILED, HEALTHY, OK, OVERALL_LABELS, REQUIRED_PYTHON, SKIP, STATUS_LABELS, WARN,
    Check, _directory_check, as_dicts, check_bind_and_auth, check_directories, check_ffmpeg,
    check_proxy_environment, check_runtime, exit_code, render, summarize,
)
from galgame2voice.services.sovits_endpoint import resolve_sovits_url
from galgame2voice.utils.audio_converter import find_ffmpeg  # noqa: F401
from galgame2voice.utils.http_client import create_async_client, proxy_environment_is_usable  # noqa: F401

_SOVITS_PROBE_TIMEOUT_SECONDS = 3.0


def check_database(settings: Settings) -> List[Check]:
    # Report the database the app actually opens: session.get_database_path()
    # honours GALGAME2VOICE_DB_PATH, which settings.db_path does not.
    db_path = Path(get_database_path())
    if not db_path.exists():
        return [Check("数据库", WARN, f"还没有创建：{db_path}", "第一次启动前是正常的，启动时会自动创建。")]

    try:
        connection = sqlite3.connect(
            sqlite_readonly_uri(Path(db_path).resolve()), uri=True
        )
    except sqlite3.Error as exc:
        return [
            Check(
                "数据库",
                FAIL,
                f"无法以只读方式打开 {db_path}（{exc}）",
                "请确认这个文件是完整的数据库文件，并且可以读取。",
            )
        ]

    try:
        with closing(connection):
            journal_mode = connection.execute("PRAGMA journal_mode;").fetchone()
            mode = str(journal_mode[0]).upper() if journal_mode else "UNKNOWN"
            tables = connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table';"
            ).fetchone()
            table_count = int(tables[0]) if tables else 0
    except sqlite3.Error as exc:
        return [
            Check(
                "数据库",
                FAIL,
                f"{db_path} 不是可用的数据库（{exc}）",
                "请先另存这个文件，再从 data/backups 里的备份恢复（便携版可用「数据恢复.bat」）。",
            )
        ]

    if mode != "WAL":
        return [
            Check(
                "数据库",
                WARN,
                f"{db_path} 可以读取（{table_count} 张表），但 journal_mode={mode}",
                "下次启动时会自动切换到 WAL 模式。",
            )
        ]
    return [Check("数据库", OK, f"可以读取，已启用 WAL（{table_count} 张表）：{db_path}")]


def check_characters(settings: Settings) -> List[Check]:
    root = settings.characters_dir
    if not root.is_dir():
        return [
            Check(
                "角色包",
                WARN,
                f"文件夹不存在：{root}",
                "请在网页里导入角色包，或放入带 manifest.json 的角色文件夹。",
            )
        ]
    packages = sorted(child.name for child in root.iterdir() if (child / "manifest.json").is_file())
    if not packages:
        return [
            Check(
                "角色包",
                WARN,
                f"{root} 里没有角色包",
                "每个角色需要一个单独的文件夹，里面有 manifest.json 和 GPT/SoVITS 模型文件。",
            )
        ]
    return [Check("角色包", OK, f"找到 {len(packages)} 个：{', '.join(packages)}")]


def check_providers(providers: Optional[List[Any]]) -> List[Check]:
    if providers is None:
        return [Check("大模型服务", SKIP, "数据库暂时读不到")]
    configured = [getattr(provider, "id", "?") for provider in providers]
    if not configured:
        return [
            Check(
                "大模型服务",
                WARN,
                "还没有配置",
                "聊天需要至少一个大模型服务，请在网页「设置中心」里添加。",
            )
        ]
    return [Check("大模型服务", OK, f"已配置 {len(configured)} 个：{', '.join(str(c) for c in configured)}")]


async def check_gpt_sovits(base_url: str, *, offline: bool = False) -> List[Check]:
    target = (base_url or "").strip().rstrip("/")
    if offline:
        return [Check("GPT-SoVITS", SKIP, f"已跳过连通性检测（--offline）；配置的地址：{target or '未设置'}")]
    if not target:
        return [
            Check(
                "GPT-SoVITS",
                FAIL,
                "没有配置语音服务地址",
                "请在网页「设置中心 → 语音服务」填写地址，或设置 GALGAME2VOICE_GPT_SOVITS_BASE_URL（默认 http://127.0.0.1:9880）。",
            )
        ]
    if not target.startswith(("http://", "https://")):
        return [
            Check(
                "GPT-SoVITS",
                FAIL,
                f"语音服务地址无效：{target}",
                "地址必须以 http:// 或 https:// 开头。",
            )
        ]

    import httpx

    try:
        async with create_async_client(trust_env=False, timeout=_SOVITS_PROBE_TIMEOUT_SECONDS) as client:
            try:
                # Same probe as the app's health check: api_v2 has no route at "/" (404)
                # and answers 400 on /control without a command.
                response = await client.get(f"{target}/control")
            except httpx.HTTPError:
                response = None
    except Exception:  # pragma: no cover - defensive
        return [Check("GPT-SoVITS", WARN, "无法发起检测请求")]

    if response is not None and response.status_code in (200, 400):
        return [Check("GPT-SoVITS", OK, f"可以连接：{target}（HTTP {response.status_code}）")]
    return [
        Check(
            "GPT-SoVITS",
            WARN,
            f"连接不上：{target}" if response is None
            else f"{target}/control 返回 HTTP {response.status_code}，那里运行的不是 GPT-SoVITS 语音引擎",
            "请先启动语音引擎，或在网页「设置中心 → 语音服务」改正语音服务地址。",
        )
    ]


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _load_database_state(
    settings: Settings,
) -> Tuple[Optional[List[Any]], Optional[str]]:
    """Reads providers and gpt_sovits_url from the DB.

    Returns None for DB-derived fields when the database is unavailable.
    """
    db_path = get_database_path()
    if not await asyncio.to_thread(Path(db_path).exists):
        return None, None
    try:
        from galgame2voice.database import crud
        from galgame2voice.database.session import get_db

        async with get_db(db_path) as connection:
            row = await crud.get_settings_raw(connection)
            providers = await crud.list_providers(connection)
        db_sovits_url = (row.gpt_sovits_url or "").strip() or None
        return list(providers), db_sovits_url
    except Exception:
        return None, None


async def collect_checks(settings: Optional[Settings] = None, *, offline: bool = False) -> List[Check]:
    """Runs every check and returns the findings in report order."""
    settings = settings or get_settings()
    providers, db_sovits_url = await _load_database_state(settings)

    # A malformed address (say 127.0.0.1:9880 without http://) is a finding, not a crash.
    sovits_url_error: Optional[str] = None
    try:
        effective_sovits_url = resolve_sovits_url(
            db_url=db_sovits_url,
            settings_url=str(getattr(settings, "gpt_sovits_base_url", "") or ""),
        ).base_url
    except ValueError as exc:
        effective_sovits_url = ""
        sovits_url_error = str(exc)

    checks: List[Check] = []
    checks.extend(check_runtime())
    checks.extend(check_directories(settings))
    checks.extend(check_database(settings))
    checks.extend(check_ffmpeg())
    checks.extend(check_bind_and_auth(settings))
    checks.extend(check_proxy_environment())
    checks.extend(check_characters(settings))
    checks.extend(check_providers(providers))
    if sovits_url_error is not None:
        checks.append(
            Check(
                "GPT-SoVITS",
                FAIL,
                sovits_url_error,
                "地址必须以 http:// 或 https:// 开头，例如 http://127.0.0.1:9880。"
                "请改正 GALGAME2VOICE_GPT_SOVITS_BASE_URL、.env 或网页设置里的语音引擎地址。",
            )
        )
    else:
        checks.extend(await check_gpt_sovits(effective_sovits_url, offline=offline))
    return checks


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="galgame2voice doctor",
        description="检查本机 Galgame2Voice 的运行环境。",
    )
    parser.add_argument("--json", action="store_true", help="输出机器可读的 JSON")
    parser.add_argument("--offline", action="store_true", help="跳过联网检测")
    return parser


def _configure_stdout() -> None:
    """Keeps the report printable on legacy consoles.

    Character folder names are user data and may contain characters the console
    codepage cannot represent (a cp936 console given Japanese kana, for example).
    Replacing those is far better than crashing the diagnostic before it reports
    anything. The console's own encoding is kept.
    """
    stream = sys.stdout
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(errors="replace")
        except (ValueError, OSError):
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point. Returns the process exit code."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    _configure_stdout()

    checks = asyncio.run(collect_checks(settings=require_settings(), offline=args.offline))

    if args.json:
        # ensure_ascii keeps --json valid on any console encoding; JSON consumers
        # decode the escapes transparently.
        print(json.dumps({"overall": summarize(checks), "checks": as_dicts(checks)}, indent=2))
    else:
        print(render(checks))
    return exit_code(checks)


__all__ = [
    "Check", "OK", "WARN", "FAIL", "SKIP", "HEALTHY", "DEGRADED", "FAILED",
    "summarize", "exit_code", "render", "as_dicts", "collect_checks", "main",
]
