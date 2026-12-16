"""Contract parity tests for SSE turn reply fixtures and provider/error diagnostics."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from galgame2voice.utils.error_diagnostics import (
    RETRYABLE_DIAGNOSTIC_CODES,
    DiagnosticResult,
    is_retryable_diagnostic_code,
    normalize_diagnostic_code,
)
from galgame2voice.utils.provider_diagnostics import (
    BUILTIN_PROVIDER_METADATA,
    get_provider_display_name,
)

_CONTRACTS_DIR = Path(__file__).resolve().parent / "contracts"


def _load_contract(name: str) -> dict:
    return json.loads((_CONTRACTS_DIR / name).read_text(encoding="utf-8"))


def test_sse_turn_reply_v1_required_events_and_headers_parity() -> None:
    contract = _load_contract("sse_turn_reply_v1.json")
    assert contract["schema_version"] == "sse_turn_reply_v1"

    headers = contract["stream_headers"]
    assert headers["X-G2V-Progress-Policy"] == "1"
    assert int(headers["X-G2V-Voice-Job-Timeout-Ms"]) > 0

    sse_events = contract["sse_events"]
    assert isinstance(sse_events, dict)
    assert len(sse_events) > 0

    expected_event_types = {
        "turn_started",
        "progress",
        "text",
        "line",
        "voice_job",
        "audio_chunk",
        "line_audio",
        "audio_chunk_error",
        "done",
        "error",
    }
    observed_event_types = {entry["event"] for entry in sse_events.values()}
    assert expected_event_types.issubset(observed_event_types)

    for key, entry in sse_events.items():
        assert isinstance(entry.get("event"), str) and entry["event"], f"{key} missing event"
        assert isinstance(entry.get("data"), dict), f"{key} missing data dict"


def test_sse_turn_reply_v1_line_and_voice_job_enums_parity() -> None:
    contract = _load_contract("sse_turn_reply_v1.json")
    sse_events = contract["sse_events"]

    for _key, entry in sse_events.items():
        event = entry["event"]
        data = entry["data"]
        if event == "progress":
            assert data["stage"] in {"queued", "thinking", "voice"}
        elif event == "voice_job":
            assert isinstance(data["index"], int)
            assert data["status"] in {"started", "finished"}
        elif event == "line_audio":
            assert isinstance(data["line"], int)
            assert data["status"] in {"ready", "skipped", "failed"}
            assert isinstance(data["chunks"], list)
        elif event == "line":
            assert isinstance(data["index"], int)
            assert isinstance(data["zh"], str)
            assert isinstance(data["ja"], str)
            assert isinstance(data["emotion"], str)
            act = data["act"]
            assert {"face", "pose", "motion", "blush", "fx"}.issubset(act.keys())
            assert isinstance(act["blush"], bool)


def test_sse_turn_reply_v1_error_events_carry_valid_diagnostic_codes() -> None:
    contract = _load_contract("sse_turn_reply_v1.json")
    sse_events = contract["sse_events"]

    error_entries = [
        (key, entry["data"])
        for key, entry in sse_events.items()
        if entry["event"] == "error"
    ]
    assert len(error_entries) >= 1

    for key, data in error_entries:
        code = data.get("diagnostic_code") or data.get("error_code")
        assert isinstance(code, str) and code.strip(), f"{key} missing diagnostic/error code"
        normalized = normalize_diagnostic_code(code)
        assert normalized == normalized.upper()
        if "retryable" in data:
            assert isinstance(data["retryable"], bool)


def test_provider_diagnostics_v1_fixture_and_engine_parity() -> None:
    contract = _load_contract("provider_diagnostics_v1.json")
    assert contract["schema_version"] == "provider_diagnostics_v1"
    samples = contract["samples"]
    assert len(samples) >= 10

    required_expected_keys = {
        "diagnostic_code",
        "legacy_error_code",
        "retryable",
        "summary_zh",
        "action_zh",
    }
    for sample in samples:
        expected = sample["expected"]
        assert required_expected_keys.issubset(expected.keys()), sample["id"]
        diag_code = expected["diagnostic_code"]
        assert normalize_diagnostic_code(diag_code) == diag_code
        assert isinstance(expected["legacy_error_code"], str) and expected["legacy_error_code"].strip()
        assert is_retryable_diagnostic_code(diag_code) is expected["retryable"]
        assert isinstance(expected["summary_zh"], str) and expected["summary_zh"].strip()
        assert isinstance(expected["action_zh"], str) and expected["action_zh"].strip()


@pytest.mark.parametrize("code", sorted(RETRYABLE_DIAGNOSTIC_CODES))
def test_retryable_diagnostic_codes_round_trip_to_dict(code: str) -> None:
    result = DiagnosticResult(
        error_code=code,
        message="测试错误摘要",
        guidance="测试处理建议",
        status_code=503,
    )
    payload = result.to_dict()
    assert payload["error_code"] == code
    assert payload["diagnostic_code"] == normalize_diagnostic_code(code)
    assert payload["retryable"] is True
    assert payload["summary_zh"] == "测试错误摘要"
    assert payload["action_zh"] == "测试处理建议"
    assert payload["status_code"] == 503


def test_provider_presets_v1_matches_builtin_provider_metadata() -> None:
    contract = _load_contract("provider_presets_v1.json")
    assert contract["schema_version"] == "provider_presets_v1"
    presets = contract["presets"]
    preset_ids = {p["id"] for p in presets}
    assert preset_ids == set(BUILTIN_PROVIDER_METADATA.keys())

    for preset in presets:
        pid = preset["id"]
        meta = BUILTIN_PROVIDER_METADATA[pid]
        assert preset["name"] == meta["name"]
        assert preset["default_base_url"] == meta["default_base_url"]
        assert preset["default_chat_model"] == meta["default_chat_model"]
        assert preset["default_stt_model"] == meta["default_stt_model"]
        assert tuple(preset["preset_models"]) == tuple(meta["preset_models"])
        assert get_provider_display_name(pid) == meta["name"]
