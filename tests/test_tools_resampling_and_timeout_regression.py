"""Regression tests for Pillow Resampling enum usage and subprocess timeout."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_pillow_resampling_enum_used() -> None:
    gallery = (ROOT / "scripts" / "tools" / "build_portrait_gallery.py").read_text(
        encoding="utf-8"
    )
    visibility = (ROOT / "scripts" / "tools" / "build_face_visibility.py").read_text(
        encoding="utf-8"
    )

    assert "Image.Resampling.LANCZOS" in gallery
    assert "Image.LANCZOS" not in gallery

    assert "Image.Resampling.BILINEAR" in visibility
    assert "Image.BILINEAR" not in visibility


def test_build_windows_portable_subprocess_run_has_timeout() -> None:
    script = ROOT / "scripts" / "build_windows_portable.py"
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))

    run_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
    ]
    assert run_calls, "Expected at least one subprocess.run call"
    for call in run_calls:
        kw_names = {kw.arg for kw in call.keywords}
        assert "timeout" in kw_names, (
            f"subprocess.run at line {call.lineno} is missing explicit timeout"
        )
