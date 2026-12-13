"""A player whose PATH Python is 3.8/3.9 must see the launcher's Chinese version message.

启动.bat runs scripts/run_server.py with whatever ``python`` is on PATH and has no
version check of its own. run_server.py carries a friendly guard
("当前 Python 版本为 3.9，低于最低要求 (3.10+)"), but it only runs inside main(),
after module-level imports that need 3.10: galgame2voice/runtime_paths.py
evaluates a PEP 604 annotation (``str | None``) when the module is imported,
which raises TypeError on Python 3.9 and older. The player then gets an English
traceback instead of the guidance.
"""

import ast
import builtins
import runpy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "run_server.py"
RUNTIME_PATHS = ROOT / "galgame2voice" / "runtime_paths.py"


def _evaluates_pep604_annotation_at_import(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    if any(isinstance(node, ast.ImportFrom) and node.module == "__future__"
           and any(alias.name == "annotations" for alias in node.names) for node in tree.body):
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            annotations = [node.returns, *(a.annotation for a in node.args.args)]
            for annotation in annotations:
                if annotation is not None and any(
                    isinstance(part, ast.BinOp) and isinstance(part.op, ast.BitOr) for part in ast.walk(annotation)
                ):
                    return True
    return False


def test_python_39_gets_the_chinese_version_message_not_a_traceback(monkeypatch, capsys):
    # Precondition: the launcher imports runtime_paths at module level, and that module's
    # annotations are evaluated at import, so on Python 3.9 the import itself raises TypeError.
    assert "from galgame2voice.runtime_paths import" in LAUNCHER.read_text(encoding="utf-8")
    assert _evaluates_pep604_annotation_at_import(RUNTIME_PATHS)
    assert "低于最低要求 (3.10+)" in LAUNCHER.read_text(encoding="utf-8")

    real_import = builtins.__import__

    def python39_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "galgame2voice.runtime_paths" or (name == "galgame2voice" and "runtime_paths" in (fromlist or ())):
            # What Python 3.9 raises while defining low_disk_hint(...) -> str | None.
            raise TypeError("unsupported operand type(s) for |: 'type' and 'NoneType'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(sys, "version_info", (3, 9, 13, "final", 0))
    monkeypatch.setattr(sys, "version", "3.9.13 (tags/v3.9.13:6de2ca5, May 17 2022) [MSC v.1929 64 bit (AMD64)]")
    monkeypatch.setattr(builtins, "__import__", python39_import)
    saved_module = sys.modules.get("scripts.run_server")
    try:
        with pytest.raises((SystemExit, TypeError)) as outcome:
            runpy.run_path(str(LAUNCHER), run_name="__main__")
    finally:
        monkeypatch.setattr(builtins, "__import__", real_import)
        if saved_module is not None:
            sys.modules["scripts.run_server"] = saved_module
    printed = capsys.readouterr().out
    assert "当前 Python 版本为 3.9.13，低于最低要求 (3.10+)" in printed, (
        f"launcher died with {outcome.type.__name__}: {outcome.value} before printing the version guidance"
    )
