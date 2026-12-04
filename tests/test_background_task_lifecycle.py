"""A coroutine spawned and never awaited must still have its exception retrieved and logged.

Otherwise the failure is deferred to garbage collection, where the interpreter reports a
context-free "Task exception was never retrieved" and the original cause is lost.
"""

import asyncio
import gc
import logging

from galgame2voice.services.voice_manager import VoiceManager


async def _boom(message: str):
    raise ValueError(message)


async def _settle(times: int = 3) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


def _bare_manager() -> VoiceManager:
    manager = VoiceManager.__new__(VoiceManager)
    manager._bg_tasks = set()
    manager._warmup_tasks = {}
    return manager


async def test_voice_manager_logs_background_failure(caplog):
    manager = _bare_manager()
    with caplog.at_level(logging.WARNING, logger="galgame2voice.services.voice_manager"):
        task = manager._spawn_background(_boom("warmup exploded"))
        await _settle()
    assert task.done()
    assert isinstance(task.exception(), ValueError)
    assert "warmup exploded" in caplog.text
    assert not manager._bg_tasks, "finished task must not be retained"


async def test_voice_manager_background_failure_is_not_deferred_to_gc():
    reported = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, context: reported.append(context))
    manager = _bare_manager()
    manager._spawn_background(_boom("dropped silently"))
    await _settle()
    manager._bg_tasks.clear()
    gc.collect()
    await _settle()
    assert reported == [], f"unretrieved task exception leaked: {reported}"
