"""Architecture boundary and launcher import-hygiene regression tests."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _collect_imported_modules(path: Path) -> set[str]:
    """Return every module target imported anywhere in ``path`` (top-level or lazy)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if base:
                modules.add(base)
            for alias in node.names:
                modules.add(f"{base}.{alias.name}" if base else alias.name)
    return modules


def _has_import_prefix(modules: set[str], prefix: str) -> list[str]:
    return sorted(m for m in modules if m == prefix or m.startswith(f"{prefix}."))


def test_engine_supervisor_and_state_have_zero_router_imports():
    supervisor_imports = _collect_imported_modules(REPO_ROOT / "galgame2voice" / "services" / "engine_supervisor.py")
    state_imports = _collect_imported_modules(REPO_ROOT / "galgame2voice" / "services" / "engine_state.py")

    assert _has_import_prefix(supervisor_imports, "galgame2voice.routers") == []
    assert _has_import_prefix(state_imports, "galgame2voice.routers") == []
    assert _has_import_prefix(state_imports, "galgame2voice.services.engine_supervisor") == []


def test_japanese_phonetics_has_zero_service_or_router_imports():
    phonetics_imports = _collect_imported_modules(REPO_ROOT / "galgame2voice" / "utils" / "japanese_phonetics.py")

    assert _has_import_prefix(phonetics_imports, "galgame2voice.services") == []
    assert _has_import_prefix(phonetics_imports, "galgame2voice.routers") == []


@pytest.mark.requires_piped_subprocess
def test_japanese_phonetics_stage_cue_negation_does_not_import_services():
    probe_code = (
        "import json, sys\n"
        "from galgame2voice.utils.japanese_phonetics import extract_stage_directions_and_emotion\n"
        "r1 = extract_stage_directions_and_emotion('（不开心）你走吧。')\n"
        "r2 = extract_stage_directions_and_emotion('(not angry) Fine.')\n"
        "r3 = extract_stage_directions_and_emotion('（开心）太好了！')\n"
        "service_mods = sorted(m for m in sys.modules if m == 'galgame2voice.services' or m.startswith('galgame2voice.services.'))\n"
        "print(json.dumps({'r1': r1, 'r2': r2, 'r3': r3, 'service_mods': service_mods}))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["service_mods"] == []
    assert payload["r1"][1] != "happy"
    assert payload["r2"][1] != "angry"
    assert payload["r3"][1] == "happy"


@pytest.mark.asyncio
async def test_health_module_compat_syncs_with_engine_state_and_supervisor(monkeypatch):
    from galgame2voice.routers import health
    from galgame2voice.services import engine_state
    from galgame2voice.services.engine_supervisor import DefaultEngineSupervisor
    from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint

    endpoint = parse_sovits_endpoint("http://127.0.0.1:19881", source="db")
    custom_lock = threading.Lock()
    monkeypatch.setattr(health, "_engine_restart_lock", custom_lock)
    assert engine_state._engine_restart_lock is custom_lock

    async def fake_probe(url: str):
        return SimpleNamespace(status="busy", base_url=url)

    monkeypatch.setattr(health, "_probe_gpt_sovits", fake_probe)
    supervisor = DefaultEngineSupervisor()
    assert await supervisor.probe_endpoint(endpoint.base_url) == "busy"

    with supervisor.restart_guard(endpoint.base_url):
        assert custom_lock.locked()
        assert supervisor.is_restarting(endpoint) is True
        assert health._restarting_endpoint(endpoint) is True
        assert health._engine_restart_target == endpoint.base_url
    assert not custom_lock.locked()
    assert supervisor.is_restarting(endpoint) is False
    assert health._engine_restart_target is None


def test_run_server_has_no_top_level_side_effect_calls():
    source_path = REPO_ROOT / "scripts" / "run_server.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    forbidden_attrs = {"mkdir", "reconfigure", "SetConsoleTitleW"}

    def _walk_top_level(stmts: list[ast.stmt]) -> list[str]:
        found: list[str] = []
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if (
                isinstance(stmt, ast.If)
                and isinstance(stmt.test, ast.Compare)
                and isinstance(stmt.test.left, ast.Name)
                and stmt.test.left.id == "__name__"
            ):
                continue
            for node in ast.walk(stmt):
                if isinstance(node, ast.Attribute) and node.attr in forbidden_attrs:
                    found.append(f"{node.attr}@{node.lineno}")
        return found

    assert _walk_top_level(tree.body) == []


@pytest.mark.requires_piped_subprocess
def test_importing_run_server_creates_no_directories_and_mutates_no_stdio(tmp_path):
    probe_code = (
        "import json, pathlib, sys\n"
        "mkdir_calls = []\n"
        "orig_mkdir = pathlib.Path.mkdir\n"
        "def spy_mkdir(self, *args, **kwargs):\n"
        "    mkdir_calls.append(str(self))\n"
        "    return orig_mkdir(self, *args, **kwargs)\n"
        "pathlib.Path.mkdir = spy_mkdir\n"
        "reconfigure_calls = []\n"
        "for label, stream in (('stdout', sys.stdout), ('stderr', sys.stderr)):\n"
        "    if hasattr(stream, 'reconfigure'):\n"
        "        orig = stream.reconfigure\n"
        "        def _make_spy(lbl, fn):\n"
        "            def _spy(*a, **kw):\n"
        "                reconfigure_calls.append(lbl)\n"
        "                return fn(*a, **kw)\n"
        "            return _spy\n"
        "        try:\n"
        "            setattr(stream, 'reconfigure', _make_spy(label, orig))\n"
        "        except (AttributeError, TypeError):\n"
        "            pass\n"
        "import scripts.run_server as rs\n"
        "from galgame2voice.runtime_paths import get_install_root\n"
        "print(json.dumps({\n"
        "    'mkdir_calls': mkdir_calls,\n"
        "    'reconfigure_calls': reconfigure_calls,\n"
        "    'root_matches': str(rs.PROJECT_ROOT) == str(get_install_root()),\n"
        "}))\n"
    )
    env = os.environ.copy()
    env["GALGAME2VOICE_PROJECT_ROOT"] = str(tmp_path)
    res = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["mkdir_calls"] == []
    assert payload["reconfigure_calls"] == []
    assert payload["root_matches"] is True
    for dirname in ("logs", "data", "audio"):
        assert not (tmp_path / dirname).exists()


def test_run_server_explicit_runtime_dir_init_and_single_instance_guard(tmp_path):
    from scripts import desktop_entry, run_server

    run_server.ensure_runtime_directories(tmp_path)
    for dirname in ("logs", "data", "audio"):
        assert (tmp_path / dirname).is_dir()

    stale_file = tmp_path / "data" / "desktop_instance.json"
    stale_file.write_text('{"port": 8080}', encoding="utf-8")

    owned_lock = MagicMock()
    owned_lock.acquire.return_value = True
    fake_mod = SimpleNamespace(
        DesktopInstance=MagicMock(return_value=owned_lock),
        open_existing_instance=MagicMock(),
    )
    with desktop_entry.single_instance_guard(tmp_path, no_browser=True, instance_mod=fake_mod) as acquired:
        assert acquired is True
        assert not stale_file.exists()
    owned_lock.close.assert_called_once()
    fake_mod.open_existing_instance.assert_not_called()

    busy_lock = MagicMock()
    busy_lock.acquire.return_value = False
    events: list[str] = []
    busy_lock.close.side_effect = lambda: events.append("close")
    fake_busy_mod = SimpleNamespace(
        DesktopInstance=MagicMock(return_value=busy_lock),
        open_existing_instance=MagicMock(side_effect=lambda *a, **kw: events.append("open")),
    )
    with desktop_entry.single_instance_guard(tmp_path, no_browser=False, instance_mod=fake_busy_mod) as acquired:
        assert acquired is False
    assert events == ["close", "open"]
    busy_lock.close.assert_called_once()
    fake_busy_mod.open_existing_instance.assert_called_once_with(tmp_path, no_browser=False)
