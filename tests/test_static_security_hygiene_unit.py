from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_ROOT = REPO_ROOT / "galgame2voice"


def _is_safe_yaml_loader(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "Loader":
            if isinstance(kw.value, ast.Name) and kw.value.id in (
                "SafeLoader",
                "CSafeLoader",
            ):
                return True
            if isinstance(kw.value, ast.Attribute) and kw.value.attr in (
                "SafeLoader",
                "CSafeLoader",
            ):
                return True
    return False


def _has_shell_true(call: ast.Call) -> bool:
    for kw in call.keywords:
        if (
            kw.arg == "shell"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is True
        ):
            return True
    return False


def _find_dangerous_calls(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    rel = path.relative_to(REPO_ROOT).as_posix()
    findings: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        lineno = getattr(node, "lineno", 0)

        if isinstance(func, ast.Name) and func.id in ("eval", "exec"):
            findings.append(f"{rel}:{lineno}: call to {func.id}()")
        elif isinstance(func, ast.Attribute):
            if (
                isinstance(func.value, ast.Name)
                and func.value.id == "builtins"
                and func.attr in ("eval", "exec")
            ):
                findings.append(f"{rel}:{lineno}: call to builtins.{func.attr}()")
            elif (
                isinstance(func.value, ast.Name)
                and func.value.id == "pickle"
                and func.attr == "loads"
            ):
                findings.append(f"{rel}:{lineno}: call to pickle.loads()")
            elif (
                isinstance(func.value, ast.Name)
                and func.value.id == "yaml"
                and func.attr == "load"
                and not _is_safe_yaml_loader(node)
            ):
                findings.append(
                    f"{rel}:{lineno}: call to yaml.load() without SafeLoader"
                )
            elif (
                isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
                and _has_shell_true(node)
            ):
                findings.append(
                    f"{rel}:{lineno}: call to subprocess.{func.attr}(..., shell=True)"
                )

    return findings


def test_no_dangerous_calls_in_package() -> None:
    py_files = sorted(PACKAGE_ROOT.rglob("*.py"))
    assert py_files, "Expected Python files under galgame2voice/"

    all_findings: list[str] = []
    for path in py_files:
        all_findings.extend(_find_dangerous_calls(path))

    assert not all_findings, "Dangerous calls detected:\n" + "\n".join(all_findings)
