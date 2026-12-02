"""User-facing guidance from engine logs, without exposing tracebacks or keys."""

from pathlib import Path

from galgame2voice.services.sovits_installation import SOURCE_ENGINE_HINT

ENGINE_LOG_START = "=== Galgame2Voice engine start ==="
# Written after ENGINE_LOG_START when a source engine falls back to this program's own Python off Windows.
ENGINE_ON_HOST_PYTHON = "[Galgame2Voice] engine started with this program's own Python"


def engine_failure_message(log_path: Path) -> str:
    try:
        with log_path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            tail = handle.read(8192).decode("utf-8", errors="replace")
            tail = tail.rsplit(ENGINE_LOG_START, 1)[-1].lower()
    except OSError:
        tail = ""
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
    return "语音引擎未能启动。请确认选择的是完整解压的引擎目录，或在「语音服务」把「计算方式」改为「CPU 模式」后再启动；文字聊天仍可使用。详细原因保存在 logs/gpt_sovits.log，可随问题反馈一并提供。"
