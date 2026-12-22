"""Structural invariants and contract equivalence for error diagnostics and LLM adapters."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import httpx
import pytest

from galgame2voice.adapters import base as adapter_base
from galgame2voice.adapters.registry import PROVIDER_PRESETS, resolve_preset_default_model_by_url
from galgame2voice.utils import error_diagnostics, provider_diagnostics

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PACKAGE_ROOT = _REPO_ROOT / "galgame2voice"
_CONTRACTS_DIR = Path(__file__).resolve().parent / "contracts"


def _module_name_for(path: Path) -> str:
    rel = path.relative_to(_REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _internal_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    deps: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("galgame2voice"):
                    deps.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("galgame2voice"):
            deps.add(node.module)
    return deps


def _strongly_connected_components(graph: dict[str, set[str]]) -> list[list[str]]:
    index_counter = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index_counter
        indices[node] = lowlinks[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)

        for dep in sorted(graph.get(node, ())):
            if dep not in graph:
                continue
            if dep not in indices:
                strongconnect(dep)
                lowlinks[node] = min(lowlinks[node], lowlinks[dep])
            elif dep in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[dep])

        if lowlinks[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                sccs.append(sorted(component))

    for mod in sorted(graph):
        if mod not in indices:
            strongconnect(mod)
    return sccs


def test_utils_never_imports_adapters_and_adapter_diagnostics_ring_is_acyclic():
    """galgame2voice/utils/ must never import galgame2voice/adapters/, breaking the 14-module cycle."""
    utils_dir = _PACKAGE_ROOT / "utils"
    for path in sorted(utils_dir.rglob("*.py")):
        deps = _internal_imports(path)
        forbidden = sorted(d for d in deps if d == "galgame2voice.adapters" or d.startswith("galgame2voice.adapters."))
        assert forbidden == [], f"{path.relative_to(_REPO_ROOT)} imports adapters: {forbidden}"

    # Leaf module stays completely free of internal galgame2voice imports.
    leaf_deps = _internal_imports(utils_dir / "provider_diagnostics.py")
    assert leaf_deps == set(), f"provider_diagnostics.py must remain a pure leaf module, got {leaf_deps}"

    # Neither OpenAI nor Anthropic adapter imports registry back.
    for adapter_name in ("openai_adapter.py", "anthropic_adapter.py"):
        deps = _internal_imports(_PACKAGE_ROOT / "adapters" / "llm" / adapter_name)
        assert "galgame2voice.adapters.registry" not in deps, f"{adapter_name} must not import adapters.registry"

    # Full AST import graph across utils + adapters contains zero circular SCCs touching adapters or diagnostics.
    graph = {_module_name_for(p): _internal_imports(p) for p in _PACKAGE_ROOT.rglob("*.py")}
    adapter_or_diag_sccs = [
        scc
        for scc in _strongly_connected_components(graph)
        if any(
            m.startswith("galgame2voice.adapters")
            or m in {"galgame2voice.utils.error_diagnostics", "galgame2voice.utils.provider_diagnostics"}
            for m in scc
        )
    ]
    assert adapter_or_diag_sccs == [], f"Circular dependency remains in adapters/diagnostics: {adapter_or_diag_sccs}"


def test_provider_metadata_single_source_of_truth_and_url_resolution():
    """Registry PROVIDER_PRESETS stays in exact lockstep with leaf BUILTIN_PROVIDER_METADATA."""
    metadata = provider_diagnostics.BUILTIN_PROVIDER_METADATA
    assert list(PROVIDER_PRESETS.keys()) == list(metadata.keys())
    for pid, meta in metadata.items():
        preset = PROVIDER_PRESETS[pid]
        assert provider_diagnostics.get_provider_display_name(pid) == meta["name"] == preset["name"]
        assert provider_diagnostics.get_provider_default_chat_model(pid) == meta["default_chat_model"]
        assert preset["default_base_url"] == meta["default_base_url"]
        assert preset["default_chat_model"] == meta["default_chat_model"]
        assert preset["default_stt_model"] == meta["default_stt_model"]
        assert preset["preset_models"] == list(meta["preset_models"])
        assert preset["description"] == meta["description"]
        assert preset.get("default_reasoning_effort") == meta.get("default_reasoning_effort")

    assert provider_diagnostics.get_provider_display_name(None) == ""
    assert provider_diagnostics.get_provider_display_name("unknown-provider") == ""
    assert resolve_preset_default_model_by_url is provider_diagnostics.resolve_preset_default_model_by_url


def test_error_diagnostics_preserves_all_public_symbols_and_removes_dead_telegram_guard():
    """All public and contract-tested symbols remain exported from error_diagnostics."""
    expected_exports = (
        "RETRYABLE_DIAGNOSTIC_CODES",
        "CONTENT_FILTER_FINISH_REASONS",
        "EMPTY_REPLY_CONTENT_FILTERED",
        "STREAM_TRUNCATED_CONTENT_FILTERED",
        "STREAM_TRUNCATED_ON_LENGTH",
        "EMPTY_REPLY_STOPPED_ON_LENGTH",
        "EMPTY_REPLY_UNREADABLE",
        "EMPTY_REPLY_DEFAULT",
        "WEBPAGE_ENDPOINT_SUMMARY_ZH",
        "WEBPAGE_ENDPOINT_ACTION_ZH",
        "DiagnosticResult",
        "EmptyReplyError",
        "StreamIncompleteError",
        "StreamTruncatedError",
        "RateLimitedError",
        "ConfigurationSelectionError",
        "WebpageEndpointError",
        "normalize_diagnostic_code",
        "is_retryable_diagnostic_code",
        "format_provider_error",
        "chat_error_payload",
        "diagnose_llm_error",
        "is_out_of_balance",
        "retry_delay_from_body",
        "_clean_html_text",
        "_extract_status_code",
    )
    for name in expected_exports:
        assert hasattr(error_diagnostics, name), f"Missing export {name} on error_diagnostics"

    source = (_PACKAGE_ROOT / "utils" / "error_diagnostics.py").read_text(encoding="utf-8")
    assert "bot token" not in source


def test_provider_diagnostics_v1_contract_direct_equivalence():
    """Direct diagnostics engine outputs match every upstream_http and chat sample in provider_diagnostics_v1.json."""
    contract = json.loads((_CONTRACTS_DIR / "provider_diagnostics_v1.json").read_text(encoding="utf-8"))
    for sample in contract["samples"]:
        kind, expected, sid = sample["kind"], sample["expected"], sample["id"]
        if kind == "upstream_http":
            result = error_diagnostics.format_provider_error(
                provider_id=sample["provider_id"],
                status_code=sample["upstream_status"],
                raw_error=sample["upstream_body"],
                api_key_configured=True,
            )
        elif kind == "transport_timeout":
            exc = httpx.ReadTimeout(sample["exception_message"], request=httpx.Request("POST", sample["base_url"]))
            result = error_diagnostics.chat_error_payload(
                exc, provider_id=sample["provider_id"], api_key_configured=True
            )
        elif kind == "chat_empty_reply":
            result = error_diagnostics.chat_error_payload(
                error_diagnostics.EmptyReplyError(stopped_on_length=sample["stopped_on_length"])
            )
        elif kind == "chat_stream_incomplete":
            result = error_diagnostics.chat_error_payload(error_diagnostics.StreamIncompleteError())
        else:
            continue

        assert result["diagnostic_code"] == expected["diagnostic_code"], sid
        assert result["error_code"] == expected["legacy_error_code"], sid
        assert result["retryable"] is expected["retryable"], sid
        assert result["summary_zh"] == expected["summary_zh"], sid
        assert result["action_zh"] == expected["action_zh"], sid


@pytest.mark.parametrize(
    ("provider_id", "status_code", "body", "expected_code"),
    [
        ("gemini", 400, "API key not valid. Please pass a valid API key.", "GEMINI_KEY_INVALID"),
        ("gemini", 400, "temperature must be between 0 and 2", "PROVIDER_ERROR"),
        ("xai", 400, "Incorrect API key provided", "XAI_AUTH_FAILED"),
        ("xai", 400, "temperature must be between 0 and 2", "PROVIDER_ERROR"),
        ("openai", 400, "invalid_api_key", "OPENAI_AUTH_FAILED"),
        ("openai", 400, "temperature must be between 0 and 2", "PROVIDER_ERROR"),
        ("anthropic", 401, "authentication_error", "ANTHROPIC_AUTH_FAILED"),
        ("anthropic", 429, "rate_limit_error", "ANTHROPIC_RATE_LIMIT"),
    ],
)
def test_provider_auth_rules_distinguish_auth_from_generic_400(provider_id, status_code, body, expected_code):
    diag = error_diagnostics.diagnose_llm_error(body, provider_id=provider_id, status_code=status_code)
    assert diag.error_code == expected_code


def test_shared_http_client_helper_omits_trust_env_kwarg_for_remote_urls():
    """Remote URLs call get_shared(factory=...) without trust_env; local/LAN URLs force trust_env=False."""
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_get_shared(*args: object, **kwargs: object) -> str:
        calls.append((args, kwargs))
        return "client"

    def fake_factory() -> str:
        return "created"

    assert (
        adapter_base.get_llm_http_client(
            "https://api.openai.com/v1/chat/completions",
            get_shared=fake_get_shared,
            factory=fake_factory,
        )
        == "client"
    )
    assert calls[-1] == ((), {"factory": fake_factory})

    assert (
        adapter_base.get_llm_http_client(
            "http://127.0.0.1:11434/v1/chat/completions",
            get_shared=fake_get_shared,
            factory=fake_factory,
        )
        == "client"
    )
    assert calls[-1] == ((), {"factory": fake_factory, "trust_env": False})
