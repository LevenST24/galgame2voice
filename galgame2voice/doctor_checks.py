"""Pure diagnostic check helpers and report aggregation for ``galgame2voice doctor``."""

import dataclasses
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence

from galgame2voice.config import Settings
from galgame2voice.security.auth import LOCAL_ONLY_HOSTS, is_auth_disabled, is_local_only_host
from galgame2voice.utils.audio_converter import find_ffmpeg
from galgame2voice.utils.http_client import proxy_environment_is_usable

OK = "OK"
WARN = "WARN"
FAIL = "FAIL"
SKIP = "SKIP"

HEALTHY = "HEALTHY"
DEGRADED = "DEGRADED"
FAILED = "FAILED"

REQUIRED_PYTHON = (3, 10)
# Report labels; --json keeps the codes above so scripts and issue templates stay stable.
STATUS_LABELS = {OK: "正常", WARN: "注意", FAIL: "错误", SKIP: "跳过"}
OVERALL_LABELS = {HEALTHY: "一切正常", DEGRADED: "能运行，但有需要注意的项", FAILED: "有错误，需要先处理"}


@dataclasses.dataclass(frozen=True)
class Check:
    """A single diagnostic finding."""

    name: str
    status: str
    detail: str
    hint: str = ""


def _resolve_doctor_attr(name: str, default: Any) -> Any:
    """Allows tests that monkeypatch ``galgame2voice.doctor.<attr>`` to intercept calls."""
    doctor_mod = sys.modules.get("galgame2voice.doctor")
    if doctor_mod is not None and hasattr(doctor_mod, name):
        return getattr(doctor_mod, name)
    return default


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def summarize(checks: Sequence[Check]) -> str:
    """Collapses findings into HEALTHY / DEGRADED / FAILED."""
    statuses = {check.status for check in checks}
    if FAIL in statuses:
        return FAILED
    if WARN in statuses:
        return DEGRADED
    return HEALTHY


def exit_code(checks: Sequence[Check]) -> int:
    """1 when anything FAILed, else 0."""
    return 1 if any(check.status == FAIL for check in checks) else 0


def render(checks: Sequence[Check]) -> str:
    """Human-readable report, one line per finding."""
    lines = ["Galgame2Voice 环境检查", ""]
    for check in checks:
        lines.append(f"[{STATUS_LABELS.get(check.status, check.status)}] {check.name}：{check.detail}")
        if check.hint:
            lines.append(f"       -> {check.hint}")
    lines.append("")
    overall = summarize(checks)
    lines.append(f"总体结果：{OVERALL_LABELS.get(overall, overall)}（{overall}）")
    return "\n".join(lines)


def as_dicts(checks: Sequence[Check]) -> List[Dict[str, Any]]:
    """Machine-readable findings (for support tickets and scripts)."""
    return [dataclasses.asdict(check) for check in checks]


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def check_runtime() -> List[Check]:
    version = ".".join(str(part) for part in sys.version_info[:3])
    if sys.version_info[:2] >= REQUIRED_PYTHON:
        return [Check("Python", OK, f"{version}（需要 >= {'.'.join(map(str, REQUIRED_PYTHON))}）")]
    return [
        Check(
            "Python",
            FAIL,
            f"{version} 版本太旧（需要 >= {'.'.join(map(str, REQUIRED_PYTHON))}）",
            "请安装更新的 Python，再重新运行 uv sync --frozen 创建运行环境。",
        )
    ]


def _directory_check(label: str, path: Path) -> Check:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return Check(
            f"{label}目录",
            FAIL,
            f"无法创建 {path}（{exc.__class__.__name__}: {exc}）",
            "请给这个文件夹写入权限，或把程序文件夹移到可以写入的位置。",
        )

    probe = path / f".doctor_probe_{os.getpid()}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return Check(
            f"{label}目录",
            FAIL,
            f"{path} 不能写入（{exc.__class__.__name__}: {exc}）",
            "请给这个文件夹写入权限，或把程序文件夹移到可以写入的位置。",
        )
    return Check(f"{label}目录", OK, f"可写：{path}")


def check_directories(settings: Settings) -> List[Check]:
    return [
        _directory_check("数据", settings.data_dir),
        _directory_check("音频", settings.audio_dir),
        _directory_check("日志", settings.logs_dir),
        _directory_check("角色包", settings.characters_dir),
    ]


def check_ffmpeg() -> List[Check]:
    executable = _resolve_doctor_attr("find_ffmpeg", find_ffmpeg)()
    if not executable:
        return [
            Check(
                "ffmpeg",
                WARN,
                "在 PATH 里没有找到",
                "没有 ffmpeg 时无法把语音转成 OGG 语音消息。请安装 ffmpeg（winget install ffmpeg / "
                "apt install ffmpeg），或用 FFMPEG_PATH 指定 ffmpeg 的位置。",
            )
        ]
    return [Check("ffmpeg", OK, executable)]


def check_bind_and_auth(settings: Settings) -> List[Check]:
    # Same rule as startup: another loopback spelling (127.0.0.2, 0:0:0:0:0:0:0:1) is refused there.
    loopback = is_local_only_host(settings.host)

    auth_off = is_auth_disabled()
    bind = f"{settings.host}:{settings.port}"

    if loopback and auth_off:
        return [
            Check(
                "访问令牌",
                OK,
                f"未开启，只在本机 {bind} 监听（本机免令牌模式）",
            )
        ]
    if auth_off:
        return [
            Check(
                "访问令牌",
                FAIL,
                f"未开启，却在局域网地址 {bind} 监听",
                "这种状态下服务会拒绝启动。请在 .env 里设置 GALGAME2VOICE_AUTH_DISABLED=0，"
                f"或改回只在 {'、'.join(sorted(LOCAL_ONLY_HOSTS))} 之一监听。",
            )
        ]
    return [Check("访问令牌", OK, f"已开启，监听 {bind}")]


def check_proxy_environment() -> List[Check]:
    if _resolve_doctor_attr("proxy_environment_is_usable", proxy_environment_is_usable)():
        return [Check("代理环境变量", OK, "HTTP_PROXY/NO_PROXY 可以正常解析")]
    return [
        Check(
            "代理环境变量",
            WARN,
            "无法解析，联网请求会忽略这些设置",
            "请检查 NO_PROXY/HTTP_PROXY/HTTPS_PROXY 里写错的条目，例如带方括号的 IPv6 地址 '[::1]'。",
        )
    ]
