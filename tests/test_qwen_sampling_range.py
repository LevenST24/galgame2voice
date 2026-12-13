"""Qwen (DashScope) takes temperature in [0, 2) and top_p in (0, 1]; the session sliders reach 2.0 and 0."""

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.registry import get_llm_adapter

MSGS = [ChatMessage(role="user", content="你好")]


def test_qwen_payload_stays_inside_dashscope_sampling_ranges():
    adapter = get_llm_adapter("qwen", api_key="sk-synthetic")
    # Setup: an ordinary slider value goes out unchanged.
    normal = adapter._build_payload(MSGS, "qwen-max-latest", temperature=0.7, extra={"top_p": 0.9})
    assert (normal["temperature"], normal["top_p"]) == (0.7, 0.9)

    # The 「温度」 slider's right end (2.0) and the 「Top P」 slider's left end (0).
    edge = adapter._build_payload(MSGS, "qwen-max-latest", temperature=2.0, extra={"top_p": 0.0})
    assert edge["temperature"] < 2.0 and edge.get("top_p", 1.0) > 0, (
        f"DashScope rejects temperature={edge['temperature']} / top_p={edge.get('top_p')}"
    )
