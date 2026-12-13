"""User-facing guidance from engine logs, without exposing tracebacks or keys."""

import re
from pathlib import Path

from galgame2voice.services.sovits_installation import SOURCE_ENGINE_HINT

ENGINE_LOG_START = "=== Galgame2Voice engine start ==="
# Written after ENGINE_LOG_START when a source engine falls back to this program's own Python off Windows.
ENGINE_ON_HOST_PYTHON = "[Galgame2Voice] engine started with this program's own Python"


def _decode_log_tail(raw: bytes) -> str:
    lines = []
    for line in raw.splitlines():
        try:
            lines.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            lines.append(line.decode("gb18030", errors="replace"))
    return "\n".join(lines)


ENGINE_GENERIC_FAILURE_MESSAGE = (
    "语音引擎未能启动。请确认选择的是完整解压的引擎目录，或在「语音服务」把「计算方式」改为「CPU 模式」后再启动；"
    "文字聊天仍可使用。详细原因保存在 logs/gpt_sovits.log，可随问题反馈一并提供。"
)
# An engine that already ran and then exited with no recognised cause was closed (its window, or the
# process ended); it needs a plain start, not a different folder or CPU mode.
ENGINE_CLOSED_MESSAGE = "语音引擎已关闭（引擎窗口被关闭或进程已退出）。点击「启动 SoVITS 引擎」即可重新启动；文字聊天可继续使用。"


def engine_failure_message(log_path: Path) -> str:
    try:
        with log_path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            raw = handle.read(8192).rsplit(ENGINE_LOG_START.encode("ascii"), 1)[-1]
            tail = _decode_log_tail(raw).lower()
    except OSError:
        tail = ""
    if "winerror 1455" in tail or "paging file" in tail or "页面文件" in tail:
        return "语音引擎因内存或虚拟内存不足未能启动。请关闭占用内存的程序，或在 Windows 的虚拟内存设置中调大页面文件，再在「运行状态」页启动引擎。文字聊天可继续使用。"
    if "defaultcpuallocator" in tail or "not enough memory" in tail or re.search(r"(?<![a-z])memoryerror", tail):
        return "语音引擎因系统内存不足停止。请关闭占用内存的程序，再在「运行状态」页启动引擎。文字聊天可继续使用。"
    if "out of memory" in tail or "cuda oom" in tail:
        return "语音引擎因内存或显存不足停止。请关闭占用内存的程序，在「语音服务」把「计算方式」改为「CPU 模式」，再在「运行状态」页启动引擎。文字聊天可继续使用。"
    if ENGINE_ON_HOST_PYTHON.lower() in tail and ("modulenotfounderror" in tail or "no module named" in tail):
        return f"引擎是用本程序自己的 Python 启动的，缺少 GPT-SoVITS 依赖；{SOURCE_ENGINE_HINT}"
    if "modulenotfounderror" in tail or "no module named" in tail or "dll load failed" in tail:
        return "语音引擎的运行环境不完整。请重新完整解压包含 runtime 的 GPT-SoVITS 集成包，在「语音服务」重新选择文件夹后启动。"
    if "filenotfounderror" in tail or "no such file or directory" in tail:
        return "语音引擎缺少模型或配置文件。请完整解压引擎包，并在「设置中心 → 角色与会话」重新选择角色包的音色、点「导入角色包」重新导入完整角色包，或新建自定义音色。"
    if "permissionerror" in tail or "permission denied" in tail or "access is denied" in tail:
        return "语音引擎无法读写当前目录。请将完整引擎文件夹移到「文档」等可写位置，在「语音服务」重新选择目录后启动。"
    return ENGINE_GENERIC_FAILURE_MESSAGE
