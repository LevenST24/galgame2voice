from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_ROOT = REPO_ROOT / "galgame2voice"

RESTRICTED_LAYER_PREFIXES = (
    "galgame2voice.schemas",
    "galgame2voice.security",
    "galgame2voice.utils",
)
FORBIDDEN_TARGET_PREFIX = "galgame2voice.routers"


def _file_to_module(path: Path) -> str:
    rel = path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_type_checking_guard(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _iter_top_level_import_nodes(
    stmts: list[ast.stmt],
) -> list[ast.Import | ast.ImportFrom]:
    nodes: list[ast.Import | ast.ImportFrom] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            nodes.append(stmt)
        elif isinstance(stmt, ast.If):
            if _is_type_checking_guard(stmt):
                continue
            nodes.extend(_iter_top_level_import_nodes(stmt.body))
            nodes.extend(_iter_top_level_import_nodes(stmt.orelse))
        elif isinstance(stmt, ast.Try):
            nodes.extend(_iter_top_level_import_nodes(stmt.body))
            for handler in stmt.handlers:
                nodes.extend(_iter_top_level_import_nodes(handler.body))
            nodes.extend(_iter_top_level_import_nodes(stmt.orelse))
            nodes.extend(_iter_top_level_import_nodes(stmt.finalbody))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            nodes.extend(_iter_top_level_import_nodes(stmt.body))
    return nodes


def _resolve_import_from(
    current_module: str, is_pkg: bool, node: ast.ImportFrom
) -> list[str]:
    if node.level == 0:
        base = node.module or ""
    else:
        parts = current_module.split(".")
        if not is_pkg:
            parts = parts[:-1]
        up = node.level - 1
        if up > 0:
            parts = parts[:-up] if up < len(parts) else []
        if node.module:
            parts = [*parts, *node.module.split(".")]
        base = ".".join(parts)

    if not base:
        return []

    targets = [base]
    for alias in node.names:
        if alias.name != "*":
            targets.append(f"{base}.{alias.name}")
    return targets


def _collect_top_level_imports() -> dict[str, set[str]]:
    py_files = sorted(PACKAGE_ROOT.rglob("*.py"))
    known_modules = {_file_to_module(p) for p in py_files}
    graph: dict[str, set[str]] = defaultdict(set)

    for path in py_files:
        mod = _file_to_module(path)
        is_pkg = path.name == "__init__.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in _iter_top_level_import_nodes(tree.body):
            if isinstance(node, ast.Import):
                candidates = [alias.name for alias in node.names]
            else:
                candidates = _resolve_import_from(mod, is_pkg, node)

            for cand in candidates:
                if cand == mod:
                    continue
                if cand in known_modules:
                    graph[mod].add(cand)
                elif cand.startswith("galgame2voice."):
                    # Also record package-prefix matches for layering checks
                    graph[mod].add(cand)

    return graph


def _find_cycles(graph: dict[str, set[str]], known_modules: set[str]) -> list[list[str]]:
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            if nxt not in known_modules:
                continue
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                idx = stack.index(nxt)
                cycles.append([*stack[idx:], nxt])
            elif nxt_state == 0:
                dfs(nxt)
        stack.pop()
        state[node] = 2

    for mod in sorted(known_modules):
        if state.get(mod, 0) == 0:
            dfs(mod)
    return cycles


def test_no_top_level_circular_imports() -> None:
    py_files = sorted(PACKAGE_ROOT.rglob("*.py"))
    known_modules = {_file_to_module(p) for p in py_files}
    graph = _collect_top_level_imports()
    cycles = _find_cycles(graph, known_modules)
    assert not cycles, f"Top-level circular imports detected: {cycles}"


def test_lower_layers_never_import_routers() -> None:
    graph = _collect_top_level_imports()
    violations: list[tuple[str, str]] = []
    for mod, deps in sorted(graph.items()):
        if not any(
            mod == prefix or mod.startswith(f"{prefix}.")
            for prefix in RESTRICTED_LAYER_PREFIXES
        ):
            continue
        for dep in sorted(deps):
            if dep == FORBIDDEN_TARGET_PREFIX or dep.startswith(
                f"{FORBIDDEN_TARGET_PREFIX}."
            ):
                violations.append((mod, dep))

    assert not violations, (
        "Layering violation: schemas/security/utils must not import routers: "
        f"{violations}"
    )
