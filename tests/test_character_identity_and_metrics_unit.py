"""Unit tests for character_identity resolution/dedup and MetricsCollector invariants."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import pytest

from galgame2voice.database.session import init_db
from galgame2voice.services.character_identity import (
    UNBOUND_CHARACTER_ID,
    AmbiguousProfileName,
    CharacterIndex,
    DuplicateCharacterId,
    identity_key,
    memory_owner_id,
    own_voice_name,
    owned_package_for_profile,
    select_profile,
)
from galgame2voice.services.metrics_collector import MetricsCollector


@dataclass
class _StubManifest:
    aliases: tuple[str, ...] = ()


@dataclass
class _StubPackage:
    id: str
    name: str
    aliases: tuple[str, ...] = ()
    is_valid: bool = True
    manifest: _StubManifest = field(init=False)

    def __post_init__(self) -> None:
        self.manifest = _StubManifest(aliases=self.aliases)


class TestCharacterIdentity:
    def test_memory_owner_id_and_identity_key(self) -> None:
        assert memory_owner_id(None) == UNBOUND_CHARACTER_ID
        assert memory_owner_id(0) == UNBOUND_CHARACTER_ID
        assert memory_owner_id(-5) == UNBOUND_CHARACTER_ID
        assert memory_owner_id("bad") == UNBOUND_CHARACTER_ID
        assert memory_owner_id("42") == 42
        assert identity_key("  Ａｌｉｃｅ  ") == "alice"

    def test_own_voice_name_reserves_unique_names(self) -> None:
        taken = {identity_key("爱莉（自建）")}
        first = own_voice_name("爱莉", taken)
        second = own_voice_name("爱莉", taken)
        assert first == "爱莉（自建2）"
        assert second == "爱莉（自建3）"
        assert identity_key(first) in taken
        assert identity_key(second) in taken

    def test_select_profile_ranking_and_ambiguity(self) -> None:
        rows = [
            {"id": 1, "name": "爱莉(Airi)"},
            {"id": 2, "name": "Airi"},
            {"id": 3, "name": "爱莉"},
        ]
        assert select_profile(rows, "爱莉", ["Airi"])["id"] == 3
        assert select_profile(rows[:2], "爱莉", ["Airi"])["id"] == 2
        assert select_profile(rows[:1], "爱莉", ["Airi"])["id"] == 1
        assert select_profile([{"id": 4, "name": "爱莉(Other)"}], "爱莉", ["Airi"]) is None

        with pytest.raises(AmbiguousProfileName):
            select_profile(
                [{"id": 1, "name": "爱莉"}, {"id": 2, "name": " 爱莉 "}],
                "爱莉",
                [],
            )

    def test_character_index_resolution_and_conflicts(self) -> None:
        pkg_a = _StubPackage(id="char_a", name="小雪", aliases=("Yuki", "Snow"))
        pkg_b = _StubPackage(id="char_b", name="小雪", aliases=("Koyuki",))
        idx = CharacterIndex([pkg_a, pkg_b])

        # IDs remain unambiguous even when display names collide
        assert idx.resolve("char_a") is pkg_a
        assert idx.resolve("char_b") is pkg_b
        assert idx.is_conflicting("小雪") is True
        assert idx.resolve("小雪") is None
        assert idx.resolve("Yuki") is pkg_a
        assert idx.resolve("小雪(Yuki)") is None  # left side is conflicting
        assert idx.resolve("char_a(Yuki)") is pkg_a

        with pytest.raises(DuplicateCharacterId):
            CharacterIndex([pkg_a, _StubPackage(id="CHAR_A", name="Duplicate")])

    def test_owned_package_for_profile(self) -> None:
        pkg = _StubPackage(id="char_a", name="爱莉", aliases=("Airi",))

        class _Mgr:
            def resolve_identity(self, name: str):
                return pkg if identity_key(name) in {"aira", "airi", "爱莉"} else None

        profiles = [{"id": 1, "name": "爱莉"}, {"id": 2, "name": "Airi"}]
        assert owned_package_for_profile(profiles[0], profiles, _Mgr()) is pkg
        assert owned_package_for_profile(profiles[1], profiles, _Mgr()) is None


class TestMetricsCollectorUnit:
    def test_estimate_tokens_and_calculate_cost(self) -> None:
        mc = MetricsCollector(db_path=":memory:")
        assert mc.estimate_tokens("") == 0
        assert mc.estimate_tokens("你好世界") >= 4
        # Chunked path (> 2048 chars)
        long_text = "abcde" * 600
        assert mc.estimate_tokens(long_text) > 500

        usd, cny = mc.calculate_cost("deepseek", "deepseek-chat", 1_000_000, 1_000_000)
        assert usd == pytest.approx(0.42, abs=1e-6)
        assert cny == pytest.approx(0.42 * 7.20, abs=1e-4)

        custom_usd, custom_cny = mc.calculate_cost("custom", "local", 5000, 5000)
        assert (custom_usd, custom_cny) == (0.0, 0.0)

        neg_usd, neg_cny = mc.calculate_cost("unknown", "unknown", -100, -50)
        assert (neg_usd, neg_cny) == (0.0, 0.0)

    @pytest.mark.asyncio
    async def test_record_metric_sanitization_bounded_buffer_and_concurrency(self, tmp_path) -> None:
        db_file = tmp_path / "metrics_test.db"
        await init_db(db_file)
        mc = MetricsCollector(db_path=db_file)

        rec = await mc.record_metric(
            session_id="s1",
            provider_id="openai",
            model_name="gpt-4o-mini",
            prompt_tokens=-10,
            completion_tokens=20,
            ttft_ms=-5.0,
            tts_first_chunk_ms=12.345,
            total_latency_ms=100.0,
            first_tts_queue_wait_ms=float("nan"),
            first_tts_synth_ms=5.67,
            first_tts_cached="not_a_bool",  # type: ignore[arg-type]
        )
        assert rec["prompt_tokens"] == 0
        assert rec["completion_tokens"] == 20
        assert rec["ttft_ms"] == 0.0
        assert rec["tts_first_chunk_ms"] == 12.3
        assert rec["first_tts_queue_wait_ms"] is None
        assert rec["first_tts_synth_ms"] == 5.7
        assert rec["first_tts_cached"] is None

        # Concurrent writes stay bounded at _RECENT_LATENCY_BUFFER_MAX (50)
        await asyncio.gather(
            *[
                mc.record_metric(
                    session_id=f"s-{i}",
                    prompt_tokens=10,
                    completion_tokens=5,
                    total_latency_ms=float(i),
                )
                for i in range(60)
            ]
        )
        recent = mc.get_recent_latency_metrics()
        assert len(recent) == 50
