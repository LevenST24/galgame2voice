"""Opens the connection to a cloud model while the player is still typing.

Providers and proxies drop an idle connection after about a minute, which reading and typing
often take, so the next message would first wait for DNS, TCP and TLS again.
"""

import asyncio
import logging
from typing import Any

import httpx

from galgame2voice.adapters.base import assert_safe_llm_url, get_llm_http_client
from galgame2voice.utils.http_client import create_async_client, get_shared_async_client, is_local_or_lan_url

logger = logging.getLogger("galgame2voice.adapters.llm.connection_prewarm")

_PREWARM_TIMEOUT = httpx.Timeout(8.0)
_tasks: set[asyncio.Task[None]] = set()


async def prewarm_connection(base_url: str, *, allow_private: bool = False) -> None:
    """Leaves an open connection to the provider in the pool the chat request takes it from.

    Asks for the site root without the API key, so nothing is billed and no failed login is counted.
    """
    if not base_url or is_local_or_lan_url(base_url):
        return
    try:
        await assert_safe_llm_url(base_url, allow_private=allow_private)
        client = get_llm_http_client(base_url, get_shared=get_shared_async_client, factory=create_async_client)
        root = httpx.URL(base_url).copy_with(raw_path=b"/", fragment=None, username=None, password=None)
        await client.head(root, timeout=_PREWARM_TIMEOUT, follow_redirects=False)
    except Exception as exc:
        # The chat request meets the same problem and explains it to the player.
        logger.debug("Skipped opening the model connection early: %s", type(exc).__name__)


def schedule_connection_prewarm(adapter: Any) -> None:
    """Runs prewarm_connection in the background for a configured adapter."""
    if not getattr(adapter, "api_key_configured", False) or getattr(adapter, "mock_server", None):
        return
    if any(not task.done() for task in _tasks):
        return
    task = asyncio.get_running_loop().create_task(
        prewarm_connection(getattr(adapter, "base_url", ""), allow_private=bool(getattr(adapter, "_allow_private", False)))
    )
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
