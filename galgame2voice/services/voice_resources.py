"""Shared resource policy for explicit and per-inference model preparation."""
import os
from collections.abc import Callable

from galgame2voice.services.engine_supervisor import get_managed_engine_precision
from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint
from galgame2voice.utils.hardware import (
    get_system_memory_status,
    get_gpu_vram_status,
    release_system_memory,
)

_MIN_FREE_MEMORY_RATIO = 0.06
_MIN_FREE_MEMORY_FLOOR_GB = 0.8
_MIN_FREE_MEMORY_CEILING_GB = 1.5
_MIN_FREE_VRAM_FLOOR_GB = 0.45
_OFF_VALUES = frozenset({'', '0', 'false', 'no', 'off'})


def memory_check_skipped() -> bool:
    """True when GALGAME2VOICE_SKIP_MEM_CHECK asks to skip the check; 0, false, no and off do not.

    A system environment variable wins; otherwise .env is read the way Settings reads it. Fresh
    settings rather than the cached ones, so the current environment always decides.
    """
    value = os.getenv('GALGAME2VOICE_SKIP_MEM_CHECK')
    if value is None:
        from galgame2voice.config import Settings
        value = Settings().skip_mem_check
    return value.strip().lower() not in _OFF_VALUES


class InsufficientMemoryError(RuntimeError):
    """A model load cannot safely fit in the available RAM/VRAM."""


class VoiceResourceGuard:
    def __init__(self, *, memory_status: Callable | None = None,
                 gpu_status: Callable | None = None, release: Callable | None = None,
                 engine_url: str | None = None):
        self.memory_status = memory_status or get_system_memory_status
        self.gpu_status = gpu_status or get_gpu_vram_status
        self.release = release or release_system_memory
        self.engine_url = engine_url

    def _engine_uses(self) -> tuple[bool, bool]:
        """Whether the engine loads models into this computer's (RAM, VRAM); unknown means both."""
        if not self.engine_url:
            return True, True
        try:
            endpoint = parse_sovits_endpoint(self.engine_url, source="runtime")
        except ValueError:
            return True, True
        if not endpoint.is_loopback:
            return False, False
        return True, get_managed_engine_precision(endpoint) != "CPU"

    def minimum_memory_gb(self) -> float:
        try:
            value = os.getenv('GALGAME2VOICE_MIN_FREE_MEM_GB')
            if value is not None:
                return float(value)
        except (ValueError, TypeError):
            pass
        total_gb, _ = self.memory_status()
        if total_gb:
            return min(_MIN_FREE_MEMORY_CEILING_GB, max(_MIN_FREE_MEMORY_FLOOR_GB,
                       round(total_gb * _MIN_FREE_MEMORY_RATIO, 2)))
        return _MIN_FREE_MEMORY_FLOOR_GB

    @staticmethod
    def minimum_vram_gb() -> float:
        try:
            value = os.getenv('GALGAME2VOICE_MIN_FREE_VRAM_GB')
            if value is not None:
                return float(value)
        except (ValueError, TypeError):
            pass
        return _MIN_FREE_VRAM_FLOOR_GB

    def check_vram(self, minimum_gb: float | None = None) -> None:
        _, free_gb = self.gpu_status()
        if free_gb is None:
            return
        threshold = minimum_gb if minimum_gb is not None else self.minimum_vram_gb()
        if free_gb < threshold:
            self.release()
            _, free_gb = self.gpu_status()
            if free_gb is not None and free_gb < threshold:
                raise InsufficientMemoryError(
                    f'显卡可用显存不足（{free_gb:.2f} GB < {threshold:.2f} GB 安全阈值），'
                    '加载新模型权重可能导致显存溢出崩溃。请关闭占用显存的应用或清理后重试。'
                )

    def check(self, force: bool = False) -> None:
        if force or memory_check_skipped():
            return
        uses_ram, uses_vram = self._engine_uses()
        if not uses_ram:
            return
        self.release()
        _, free_gb = self.memory_status()
        threshold = self.minimum_memory_gb()
        if free_gb is not None and free_gb < threshold:
            raise InsufficientMemoryError(
                f'系统空闲内存不足（{free_gb:.2f} GB < {threshold:.2f} GB），'
                '加载新模型权重可能导致语音引擎崩溃。请关闭占内存的程序后重试。'
            )
        if uses_vram:
            self.check_vram()
