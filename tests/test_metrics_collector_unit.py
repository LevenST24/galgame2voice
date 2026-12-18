"""Unit tests for galgame2voice.services.metrics_collector."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from galgame2voice.services.metrics_collector import (
    MetricsCollector,
    _RECENT_LATENCY_BUFFER_MAX,
    _safe_nonneg_float,
    _safe_nonneg_int,
    _safe_optional_bool,
    _safe_optional_nonneg_float,
    get_metrics_collector,
)


class TestSafeCoercions:
    def test_safe_nonneg_int(self) -> None:
        assert _safe_nonneg_int(None) == 0
        assert _safe_nonneg_int(-5) == 0
        assert _safe_nonneg_int("bad") == 0
        assert _safe_nonneg_int("42") == 42

    def test_safe_nonneg_float(self) -> None:
        assert _safe_nonneg_float(None) == 0.0
        assert _safe_nonneg_float(-1.5) == 0.0
        assert _safe_nonneg_float("bad") == 0.0
        assert _safe_nonneg_float("3.25") == 3.25

    def test_safe_optional_nonneg_float(self) -> None:
        assert _safe_optional_nonneg_float(None) is None
        assert _safe_optional_nonneg_float(True) is None
        assert _safe_optional_nonneg_float(float("nan")) is None
        assert _safe_optional_nonneg_float(float("inf")) is None
        assert _safe_optional_nonneg_float("bad") is None
        assert _safe_optional_nonneg_float(-2.3) == 0.0
        assert _safe_optional_nonneg_float(12.345) == 12.3

    def test_safe_optional_bool(self) -> None:
        assert _safe_optional_bool(True) is True
        assert _safe_optional_bool(False) is False
        assert _safe_optional_bool(1) is None
        assert _safe_optional_bool(None) is None


class TestCostAndTokenEstimation:
    def test_calculate_cost_known_default_and_fallback(self) -> None:
        mc = MetricsCollector(db_path=":memory:")

        # Known provider + model: deepseek-chat (0.14, 0.28) per 1M
        usd, cny = mc.calculate_cost(" DeepSeek ", " deepseek-chat ", 1_000_000, 1_000_000)
        assert usd == 0.42
        assert cny == round(0.42 * 7.20, 4)

        # Known provider, unknown model -> provider default (openai default: 0.15, 0.60)
        usd_oai, _ = mc.calculate_cost("openai", "unknown-model", 1_000_000, 0)
        assert usd_oai == 0.15

        # Unknown provider -> global fallback (0.15, 0.60)
        usd_fb, _ = mc.calculate_cost("unknown-provider", "m", 0, 1_000_000)
        assert usd_fb == 0.6

        # Custom local model -> free
        assert mc.calculate_cost("custom", "local", 5000, 5000) == (0.0, 0.0)

        # Negative tokens clamped to 0
        assert mc.calculate_cost("deepseek", "deepseek-chat", -100, -200) == (0.0, 0.0)

    def test_estimate_tokens(self) -> None:
        assert MetricsCollector.estimate_tokens("") == 0
        assert MetricsCollector.estimate_tokens(None) == 0  # type: ignore[arg-type]
        assert MetricsCollector.estimate_tokens("   \n\t ") >= 1
        assert MetricsCollector.estimate_tokens("こんにちは世界") > MetricsCollector.estimate_tokens("hi")

        # Exercise >2048 char chunking with both repetitive and high-uniqueness chunks
        repetitive = "あ" * 2500
        assert MetricsCollector.estimate_tokens(repetitive) == int(2500 * 1.1 + 1)

        unique_block = "".join(chr(0x4E00 + i) for i in range(256)) * 9
        assert MetricsCollector.estimate_tokens(unique_block) == int(len(unique_block) * 1.1 + 1)


class TestRecordMetricAndChatTurn:
    @pytest.mark.asyncio
    async def test_record_metric_persists_and_buffers(self) -> None:
        mc = MetricsCollector(db_path=":memory:")
        fake_conn = object()

        @asynccontextmanager
        async def fake_get_db(_path: str):
            yield fake_conn

        insert_mock = AsyncMock()
        with (
            patch("galgame2voice.services.metrics_collector.get_db", side_effect=fake_get_db),
            patch("galgame2voice.services.metrics_collector.crud.insert_token_metric", insert_mock),
        ):
            rec = await mc.record_metric(
                session_id="s1",
                channel="web",
                provider_id="deepseek",
                model_name="deepseek-chat",
                prompt_tokens=100,
                completion_tokens=-5,
                ttft_ms=123.456,
                tts_first_chunk_ms=200.0,
                total_latency_ms=500.0,
                first_tts_queue_wait_ms=10.56,
                first_tts_synth_ms=float("nan"),
                first_tts_cached=True,
            )

        assert rec["total_tokens"] == 100
        assert rec["completion_tokens"] == 0
        assert rec["ttft_ms"] == 123.5
        assert rec["first_tts_queue_wait_ms"] == 10.6
        assert rec["first_tts_synth_ms"] is None
        assert rec["first_tts_cached"] is True
        insert_mock.assert_awaited_once()
        assert len(mc.get_recent_latency_metrics()) == 1

    @pytest.mark.asyncio
    async def test_record_metric_db_failure_is_non_fatal_and_buffer_bounded(self) -> None:
        mc = MetricsCollector(db_path=":memory:")

        @asynccontextmanager
        async def failing_get_db(_path: str):
            raise RuntimeError("db locked")
            yield  # pragma: no cover

        with patch("galgame2voice.services.metrics_collector.get_db", side_effect=failing_get_db):
            for i in range(_RECENT_LATENCY_BUFFER_MAX + 5):
                rec = await mc.record_metric(session_id=f"s{i}", prompt_tokens=10, completion_tokens=5)
                assert rec["session_id"] == f"s{i}"

        assert len(mc.get_recent_latency_metrics()) == _RECENT_LATENCY_BUFFER_MAX

    @pytest.mark.asyncio
    async def test_record_chat_turn_estimates_tokens(self) -> None:
        mc = MetricsCollector(db_path=":memory:")
        mc.record_metric = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]
        msgs = [SimpleNamespace(content="こんにちは"), SimpleNamespace(content="world")]

        res = await mc.record_chat_turn(
            session_id="s1",
            provider_id="openai",
            model_name="gpt-4o-mini",
            messages=msgs,
            chinese="你好",
            japanese="こんにちは",
            ttft_ms=50.0,
            tts_first_chunk_ms=100.0,
            total_latency_ms=200.0,
        )
        assert res == {"ok": True}
        mc.record_metric.assert_awaited_once()
        kwargs = mc.record_metric.call_args.kwargs
        assert kwargs["prompt_tokens"] > 0
        assert kwargs["completion_tokens"] > 0


def test_get_metrics_collector_singleton() -> None:
    c1 = get_metrics_collector(db_path=":memory:")
    c2 = get_metrics_collector(db_path=":memory:")
    assert c1 is c2
