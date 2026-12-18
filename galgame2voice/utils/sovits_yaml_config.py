"""SoVITS YAML configuration helpers for tts_infer.yaml."""

import logging
import re
from pathlib import Path

logger = logging.getLogger("galgame2voice.utils.precision")

_RE_YAML_CUSTOM_DEVICE = re.compile(r"custom:\s*\n(?:[ \t]+[^\n]*\n)*?[ \t]+device:\s*([a-zA-Z0-9_]+)")
_RE_YAML_DEVICE = re.compile(r"device:\s*([a-zA-Z0-9_]+)")
_RE_YAML_CUSTOM_IS_HALF = re.compile(r"custom:\s*\n(?:[ \t]+[^\n]*\n)*?[ \t]+is_half:\s*(true|false|True|False)")
_RE_YAML_IS_HALF = re.compile(r"is_half:\s*(true|false|True|False)")
_RE_YAML_SUB_HALF = re.compile(r"(custom:\s*\n(?:[ \t]+[^\n]*\n)*?[ \t]+is_half:\s*)(?:true|false|True|False)")
_RE_YAML_SUB_DEVICE = re.compile(r"(custom:\s*\n(?:[ \t]+[^\n]*\n)*?[ \t]+device:\s*)(?:cuda|cpu|mps|auto|[a-zA-Z0-9_]+)")


def find_sovits_yaml_path(sovits_dir: str | Path | None) -> Path | None:
    """Locates the tts_infer.yaml configuration inside the GPT-SoVITS directory."""
    if not sovits_dir:
        return None
    s_dir = Path(sovits_dir)
    candidates = [
        s_dir / "GPT_SoVITS" / "configs" / "tts_infer.yaml",
        s_dir / "configs" / "tts_infer.yaml",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def read_sovits_yaml_device(sovits_dir: str | Path | None) -> str | None:
    """Reads the custom.device setting ('cuda' | 'cpu') directly from tts_infer.yaml."""
    yaml_path = find_sovits_yaml_path(sovits_dir)
    if not yaml_path:
        return None
    try:
        content = yaml_path.read_text(encoding="utf-8")
        m = _RE_YAML_CUSTOM_DEVICE.search(content)
        if m:
            return m.group(1).lower().strip()
        m2 = _RE_YAML_DEVICE.search(content)
        if m2:
            return m2.group(1).lower().strip()
    except Exception as e:
        logger.debug("Could not read device from %s: %s", yaml_path, e)
    return None


def read_sovits_yaml_is_half(sovits_dir: str | Path | None) -> bool | None:
    """Reads the custom.is_half setting directly from tts_infer.yaml."""
    yaml_path = find_sovits_yaml_path(sovits_dir)
    if not yaml_path:
        return None
    try:
        content = yaml_path.read_text(encoding="utf-8")
        m = _RE_YAML_CUSTOM_IS_HALF.search(content)
        if m:
            return m.group(1).lower() == "true"
        m2 = _RE_YAML_IS_HALF.search(content)
        if m2:
            return m2.group(1).lower() == "true"
    except Exception as e:
        logger.debug("Could not read is_half from %s: %s", yaml_path, e)
    return None


def write_sovits_yaml_config(
    sovits_dir: str | Path | None,
    is_half: bool,
    device: str | None = None,
    *,
    output_path: Path | None = None,
) -> Path | None:
    """
    Synchronizes custom.is_half and custom.device, optionally into a writable copy.
    This YAML is the channel the launcher hands to api_v2.py via -c;
    scripts/run_server.py additionally exports the same resolved is_half into the engine
    child process environment (build_gpt_sovits_env), keeping both channels in agreement.
    """
    yaml_path = find_sovits_yaml_path(sovits_dir)
    if not yaml_path:
        return None
    try:
        content = yaml_path.read_text(encoding="utf-8")
        target_half = "true" if is_half else "false"

        # 1. Synchronize is_half
        content, count_half = _RE_YAML_SUB_HALF.subn(rf"\g<1>{target_half}", content, count=1)
        if count_half == 0:
            if "custom:" in content:
                content = content.replace("custom:\n", f"custom:\n  is_half: {target_half}\n", 1)
            else:
                content = f"custom:\n  is_half: {target_half}\n" + content

        # 2. Synchronize device if requested
        if device:
            dev_target = device.lower().strip()
            content, count_dev = _RE_YAML_SUB_DEVICE.subn(rf"\g<1>{dev_target}", content, count=1)
            if count_dev == 0:
                if "custom:" in content:
                    content = content.replace("custom:\n", f"custom:\n  device: {dev_target}\n", 1)
                else:
                    content = f"custom:\n  device: {dev_target}\n" + content

        target = output_path or yaml_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        logger.info("Synchronized %s with is_half=%s, device=%s", target, is_half, device)
        return target
    except Exception as e:
        if output_path is not None:
            raise RuntimeError("无法准备语音引擎配置副本。请确认 G2V 数据目录可写，并检查 data/engine_cache/tts_infer.yaml 是否被其他程序占用。") from e
        logger.warning(
            "Failed to write config to %s: %s. "
            "The engine will use its existing config. "
            "If this is a permission error, run as administrator or check write "
            "permissions on the GPT-SoVITS directory.",
            yaml_path,
            e,
        )
        return None
