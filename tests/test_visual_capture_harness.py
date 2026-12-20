"""Unit tests for the asset-free browser visual scene capture harness."""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
import struct
from typing import Any

import pytest

import scripts.capture_visual_scenes as harness
from scripts.capture_visual_scenes import (
    DEFAULT_OUTPUT_DIR,
    FORBIDDEN_PORTS,
    LAYOUT_TOLERANCE_PX,
    SCALED_SCENES,
    SCALED_VIEWPORTS,
    SCENE_LAYOUT_RULES,
    SCENES,
    VIEWPORTS,
    _capture_viewports,
    allocate_ephemeral_ports,
    build_capture_plan,
    create_synthetic_character,
    evaluate_scene_layout_metrics,
    layout_exit_code,
    main,
    resolve_output_dir,
    summarize_layout_audit,
    validate_port,
    viewports_for_scene,
    write_capture_manifest,
    write_synthetic_png,
)
from galgame2voice.services.portrait_manifest import load_portrait_manifest
from galgame2voice.schemas.character_manifest import validate_character_package

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _read_png_ihdr(path: Path) -> tuple[int, int, int, int]:
    raw = path.read_bytes()
    assert raw[:8] == PNG_SIGNATURE
    length, chunk_type = struct.unpack(">I4s", raw[8:16])
    assert length == 13
    assert chunk_type == b"IHDR"
    width, height, bit_depth, color_type = struct.unpack(">IIBB", raw[16:26])
    return width, height, bit_depth, color_type


def test_synthetic_character_portrait_and_package_valid(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sample_png = tmp_path / "sample.png"
    write_synthetic_png(sample_png, 32, 48, [(4, 6, 12, 20, (80, 140, 220, 255))])
    assert _read_png_ihdr(sample_png) == (32, 48, 8, 6)
    char_dir = create_synthetic_character(tmp_path / "characters")
    assert (char_dir / "manifest.json").is_file()
    assert (char_dir / "gentle.wav").is_file()
    expected_layers = (
        "body.png",
        "eyes_open.png",
        "eyes_closed.png",
        "mouth_closed.png",
        "mouth_open.png",
        "blush.png",
    )
    for layer_name in expected_layers:
        layer_path = char_dir / "portrait" / "layers" / "c1" / layer_name
        assert layer_path.is_file(), f"Missing synthetic layer {layer_name}"
        assert _read_png_ihdr(layer_path) == (600, 1200, 8, 6)
    with caplog.at_level(logging.WARNING, logger="galgame2voice.services.portrait_manifest"):
        portrait = load_portrait_manifest(char_dir / "portrait")
    assert portrait is not None
    assert portrait["version"] == 3
    assert portrait["enabled"] is True
    assert caplog.records == []
    is_valid, errors = validate_character_package(char_dir)
    assert is_valid is True, f"Character package validation failed: {errors}"
    assert errors == []


def test_capture_plan_output_paths_and_port_guards(tmp_path: Path) -> None:
    assert SCENES == ("title", "stage", "settings", "log", "loading", "error")
    assert VIEWPORTS == (
        ("1920x1080", 1920, 1080),
        ("1366x768", 1366, 768),
        ("narrow_900x700", 900, 700),
        ("portrait_390x844", 390, 844),
    )
    assert SCALED_SCENES == ("title", "stage", "settings")
    assert SCALED_VIEWPORTS == (
        ("1920x1080@125%", 1536, 864, 1.25),
        ("1920x1080@150%", 1280, 720, 1.5),
        ("1366x768@125%", 1093, 614, 1.25),
    )
    out_dir = tmp_path / "captures"
    plan = build_capture_plan(out_dir)
    assert len(plan) == 33
    expected_pairs = {(vp[0], scene) for vp in VIEWPORTS for scene in SCENES} | {
        (vp[0], scene) for vp in SCALED_VIEWPORTS for scene in SCALED_SCENES
    }
    assert {(item["viewport_id"], item["scene"]) for item in plan} == expected_pairs
    scaled_ids = {vp[0] for vp in SCALED_VIEWPORTS}
    for non_scaled_scene in ("log", "loading", "error"):
        assert not any(
            item["scene"] == non_scaled_scene and item["viewport_id"] in scaled_ids
            for item in plan
        )
    expected_scales = {vp[0]: 1.0 for vp in VIEWPORTS} | {vp[0]: vp[3] for vp in SCALED_VIEWPORTS}
    for item in plan:
        assert item["device_scale_factor"] == expected_scales[item["viewport_id"]]
        assert item["path"] == out_dir / item["viewport_id"] / f"{item['scene']}.png"
    assert [vp[0] for vp in viewports_for_scene("title")] == [vp[0] for vp in VIEWPORTS] + [vp[0] for vp in SCALED_VIEWPORTS]
    assert [vp[0] for vp in viewports_for_scene("log")] == [vp[0] for vp in VIEWPORTS]
    with pytest.raises(ValueError, match="scene"):
        build_capture_plan(out_dir, scenes=("stage", "nonexistent"))
    with pytest.raises(ValueError, match="viewport"):
        build_capture_plan(out_dir, viewports=(("unknown_vp", 800, 600),))
    with pytest.raises(ValueError, match="viewport"):
        build_capture_plan(out_dir, scaled_viewports=(("1920x1080@125%", 1536, 864, 0),))
    with pytest.raises(ValueError, match="viewport"):
        build_capture_plan(out_dir, scaled_viewports=(("1920x1080@125%", 1536, 864, -1.25),))
    with pytest.raises(ValueError, match="viewport"):
        build_capture_plan(out_dir, scaled_viewports=(("1920x1080@125%", 1536, 864, True),))  # type: ignore[arg-type]
    assert DEFAULT_OUTPUT_DIR.parts[0] == ".local"
    resolved_default = resolve_output_dir(DEFAULT_OUTPUT_DIR, project_root=tmp_path)
    assert resolved_default == (tmp_path / ".local" / "visual-captures").resolve()
    for forbidden_rel in (
        Path("."),
        Path("characters"),
        Path("characters/synth_heroine"),
        Path("backgrounds/pack"),
        Path("skins/custom"),
        Path("galgame2voice/static"),
        Path("galgame2voice/static/captures"),
        Path("frontend/screenshots"),
        Path("data/shots"),
        Path("audio/shots"),
    ):
        with pytest.raises(ValueError):
            resolve_output_dir(forbidden_rel, project_root=tmp_path)
    assert FORBIDDEN_PORTS == frozenset({8080, 8081, 9880, 18080, 18996, 18997, 18998})
    for bad_port in (*FORBIDDEN_PORTS, 0, -1, 70000):
        with pytest.raises(ValueError):
            validate_port(bad_port)
    assert validate_port(24567) == 24567
    ports = allocate_ephemeral_ports(3)
    assert len(ports) == 3
    assert len(set(ports)) == 3
    assert all(20000 <= p <= 29999 and p not in FORBIDDEN_PORTS for p in ports)
    code_forbidden_port = main(["--output-dir", str(tmp_path / "out_port"), "--app-port", "8080"])
    assert code_forbidden_port == 2


def test_missing_browser_exits_nonzero_with_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(harness, "find_browser", lambda: None)
    code = main(["--output-dir", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert code == 2
    assert "--browser" in captured.err
    assert any(name in captured.err for name in ("Chrome", "Chromium", "Edge"))
    code_explicit = main(
        [
            "--output-dir",
            str(tmp_path / "out2"),
            "--browser",
            str(tmp_path / "does_not_exist_browser.exe"),
        ]
    )
    captured_explicit = capsys.readouterr()
    assert code_explicit == 2
    assert "--browser" in captured_explicit.err


def _box(left: float, top: float, width: float, height: float, **extra: object) -> dict[str, object]:
    return {
        "found": True,
        "left": left,
        "top": top,
        "right": left + width,
        "bottom": top + height,
        "width": width,
        "height": height,
        "visible": True,
        "text_length": 12,
        "scroll_height": int(height),
        "client_height": int(height),
        "overflow_y": "auto",
        **extra,
    }


def _healthy_metrics(scene: str, width: int, height: int) -> dict[str, object]:
    rules = SCENE_LAYOUT_RULES[scene]
    elements: dict[str, dict[str, object]] = {}
    for idx, (role, sel) in enumerate(rules["elements"].items()):
        top = 24 + idx * 90
        h = min(80, max(24, height - top - 48))
        elements[role] = _box(24, top, min(400, width - 48), h, selector=sel)
    for idx, (role, sel) in enumerate(rules.get("optional_elements", {}).items(), start=len(elements)):
        top = 24 + idx * 90
        h = min(80, max(24, height - top - 48))
        elements[role] = _box(24, top, min(400, width - 48), h, selector=sel)
    buttons = [
        {**_box(24 + idx * 110, height - 48, 96, 36), "selector": sel, "label": f"btn-{idx}"}
        for idx, sel in enumerate(rules["buttons"])
    ]
    return {
        "viewport": {"width": width, "height": height},
        "document": {"scroll_width": width, "client_width": width},
        "elements": elements,
        "buttons": buttons,
    }


@pytest.mark.parametrize(("vp_id", "width", "height"), VIEWPORTS)
@pytest.mark.parametrize("scene", SCENES)
def test_evaluate_scene_layout_metrics_passes_healthy_layouts(vp_id: str, width: int, height: int, scene: str) -> None:
    metrics = _healthy_metrics(scene, width, height)
    assert evaluate_scene_layout_metrics(scene, (width, height), metrics) == [], f"{vp_id}/{scene}"


@pytest.mark.parametrize(("vp_id", "width", "height", "scale"), SCALED_VIEWPORTS)
@pytest.mark.parametrize("scene", SCALED_SCENES)
def test_evaluate_scene_layout_metrics_passes_healthy_scaled_layouts(
    vp_id: str, width: int, height: int, scale: float, scene: str
) -> None:
    metrics = _healthy_metrics(scene, width, height)
    metrics["viewport"]["device_pixel_ratio"] = scale  # type: ignore[index]
    assert evaluate_scene_layout_metrics(scene, (width, height), metrics) == [], f"{vp_id}/{scene}"


def test_capture_viewports_sends_device_scale_factor_and_limits_scaled_scenes(tmp_path: Path) -> None:
    tiny_png = tmp_path / "tiny.png"
    write_synthetic_png(tiny_png, 2, 2, [(0, 0, 2, 2, (10, 20, 30, 255))])
    tiny_b64 = base64.b64encode(tiny_png.read_bytes()).decode("ascii")

    class FakeCdpClient:
        def __init__(self, scene: str) -> None:
            self.scene = scene
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self.current_size = (1920, 1080)
            self.current_scale = 1.0

        def send_command(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((method, dict(params)))
            if method == "Emulation.setDeviceMetricsOverride":
                self.current_size = (int(params["width"]), int(params["height"]))
                self.current_scale = float(params["deviceScaleFactor"])
                return {}
            if method == "Page.captureScreenshot":
                return {"data": tiny_b64}
            if method == "Runtime.evaluate":
                expr = str(params.get("expression", ""))
                if "scroll_width" in expr:
                    m = _healthy_metrics(self.scene, self.current_size[0], self.current_size[1])
                    m["viewport"]["device_pixel_ratio"] = self.current_scale  # type: ignore[index]
                    return {"result": {"value": m}}
                return {"result": {"value": None}}
            raise AssertionError(f"Unexpected CDP method: {method}")

    title_client = FakeCdpClient("title")
    title_audits: list[dict[str, Any]] = []
    _capture_viewports(title_client, "title", tmp_path, title_audits)
    title_metrics_calls = [
        (p["width"], p["height"], p["deviceScaleFactor"], p["mobile"])
        for m, p in title_client.calls
        if m == "Emulation.setDeviceMetricsOverride"
    ]
    assert title_metrics_calls == [
        (1920, 1080, 1.0, False),
        (1366, 768, 1.0, False),
        (900, 700, 1.0, False),
        (390, 844, 1.0, True),
        (1536, 864, 1.25, False),
        (1280, 720, 1.5, False),
        (1093, 614, 1.25, False),
        (1920, 1080, 1, False),
    ]
    assert len(title_audits) == 7
    assert [(a["viewport_id"], a["device_scale_factor"]) for a in title_audits] == [
        ("1920x1080", 1.0),
        ("1366x768", 1.0),
        ("narrow_900x700", 1.0),
        ("portrait_390x844", 1.0),
        ("1920x1080@125%", 1.25),
        ("1920x1080@150%", 1.5),
        ("1366x768@125%", 1.25),
    ]
    for a in title_audits:
        assert (tmp_path / a["viewport_id"] / "title.png").is_file()

    log_client = FakeCdpClient("log")
    log_audits: list[dict[str, Any]] = []
    _capture_viewports(log_client, "log", tmp_path, log_audits)
    log_metrics_calls = [
        (p["width"], p["height"], p["deviceScaleFactor"], p["mobile"])
        for m, p in log_client.calls
        if m == "Emulation.setDeviceMetricsOverride"
    ]
    assert log_metrics_calls == [
        (1920, 1080, 1.0, False),
        (1366, 768, 1.0, False),
        (900, 700, 1.0, False),
        (390, 844, 1.0, True),
        (1920, 1080, 1, False),
    ]
    assert len(log_audits) == 4
    assert all("@" not in a["viewport_id"] for a in log_audits)


def test_evaluate_scene_layout_metrics_detects_horizontal_overflow_and_respects_tolerance() -> None:
    base = _healthy_metrics("stage", 900, 700)
    # Within 2px tolerance -> still passes
    base["document"] = {"scroll_width": 900 + LAYOUT_TOLERANCE_PX, "client_width": 900}
    assert evaluate_scene_layout_metrics("stage", (900, 700), base) == []
    # Exceeding tolerance -> flagged
    base["document"] = {"scroll_width": 900 + LAYOUT_TOLERANCE_PX + 1, "client_width": 900}
    issues = evaluate_scene_layout_metrics("stage", (900, 700), base)
    assert len(issues) == 1
    assert "horizontal overflow" in issues[0]


def test_evaluate_scene_layout_metrics_detects_zero_area_hidden_missing_and_clipped_elements() -> None:
    # Zero-height textbox
    m_zero = _healthy_metrics("stage", 1366, 768)
    m_zero["elements"]["textbox"] = _box(0, 500, 1366, 0, selector=".adv-textbox-root")  # type: ignore[index]
    issues_zero = evaluate_scene_layout_metrics("stage", (1366, 768), m_zero)
    assert any("textbox" in i and "zero-area" in i for i in issues_zero)

    # Missing critical selector
    m_missing = _healthy_metrics("log", 1920, 1080)
    m_missing["elements"]["log_close"] = {"selector": ".adv-log-close-btn", "found": False}  # type: ignore[index]
    issues_missing = evaluate_scene_layout_metrics("log", (1920, 1080), m_missing)
    assert any("log_close" in i and "missing" in i for i in issues_missing)

    # Hidden critical element
    m_hidden = _healthy_metrics("loading", 1920, 1080)
    m_hidden["elements"]["thinking_indicator"]["visible"] = False  # type: ignore[index]
    issues_hidden = evaluate_scene_layout_metrics("loading", (1920, 1080), m_hidden)
    assert any("thinking_indicator" in i and "hidden" in i for i in issues_hidden)

    # Clipped bottom/right/left element
    m_clip = _healthy_metrics("stage", 900, 700)
    m_clip["elements"]["quick_menu"] = _box(-10, 680, 930, 40, selector=".adv-quick-menu")  # type: ignore[index]
    issues_clip = evaluate_scene_layout_metrics("stage", (900, 700), m_clip)
    assert any("quick_menu" in i and "left" in i and "right" in i and "bottom" in i for i in issues_clip)


def test_evaluate_scene_layout_metrics_checks_buttons_error_text_and_settings_scroll() -> None:
    # Off-screen bottom & overlapping primary buttons
    m_btn = _healthy_metrics("stage", 900, 700)
    m_btn["buttons"] = [
        {**_box(100, 680, 100, 36), "selector": ".adv-qm-btn", "label": "设置"},
        {**_box(150, 640, 100, 36), "selector": ".adv-qm-btn", "label": "记录"},
        {**_box(160, 650, 100, 36), "selector": '[data-action="input"]', "label": "输入"},
    ]
    issues_btn = evaluate_scene_layout_metrics("stage", (900, 700), m_btn)
    assert any("设置" in i and "off-screen" in i and "bottom" in i for i in issues_btn)
    assert any("记录" in i and "输入" in i and "overlap" in i for i in issues_btn)

    # Empty error banner text
    m_err = _healthy_metrics("error", 1366, 768)
    m_err["elements"]["error_banner"]["text_length"] = 0  # type: ignore[index]
    issues_err = evaluate_scene_layout_metrics("error", (1366, 768), m_err)
    assert any("error_banner" in i and "no text" in i for i in issues_err)

    # Overflowing settings modal body that cannot scroll vs scrollable
    m_set = _healthy_metrics("settings", 900, 700)
    body = m_set["elements"]["modal_body"]  # type: ignore[index]
    body["scroll_height"] = 1200
    body["client_height"] = 500
    body["overflow_y"] = "hidden"
    issues_set = evaluate_scene_layout_metrics("settings", (900, 700), m_set)
    assert any("modal_body" in i and "cannot scroll" in i for i in issues_set)
    body["overflow_y"] = "auto"
    assert evaluate_scene_layout_metrics("settings", (900, 700), m_set) == []

    # Non-overlapping element pairs on title & error scenes (catches portrait collisions)
    m_title = _healthy_metrics("title", 390, 844)
    m_title["elements"]["excerpt"] = _box(16, 120, 358, 220, selector=".home-excerpt")  # type: ignore[index]
    m_title["elements"]["recents"] = _box(16, 260, 358, 80, selector=".home-recents")  # type: ignore[index]
    issues_title = evaluate_scene_layout_metrics("title", (390, 844), m_title)
    assert any("excerpt" in i and "recents" in i and "overlap" in i for i in issues_title)

    m_err_overlap = _healthy_metrics("error", 390, 844)
    m_err_overlap["elements"]["error_banner"] = _box(16, 180, 358, 40, selector=".adv-error-wrap:not(.is-hidden)")  # type: ignore[index]
    m_err_overlap["elements"]["quick_menu"] = _box(0, 198, 390, 20, selector=".adv-quick-menu")  # type: ignore[index]
    issues_err_overlap = evaluate_scene_layout_metrics("error", (390, 844), m_err_overlap)
    assert any("error_banner" in i and "quick_menu" in i and "overlap" in i for i in issues_err_overlap)

    # Unknown scene rejected
    with pytest.raises(ValueError, match="Unknown scene"):
        evaluate_scene_layout_metrics("nonexistent", (1920, 1080), {})


def test_fail_on_layout_issues_cli_exit_behavior_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_browser = tmp_path / "chrome.exe"
    fake_browser.write_bytes(b"")

    clean_audit = [
        {"scene": "stage", "viewport_id": "1920x1080", "width": 1920, "height": 1080, "issues": [], "metrics": {}}
    ]
    failing_audit = [
        {
            "scene": "stage",
            "viewport_id": "narrow_900x700",
            "width": 900,
            "height": 700,
            "issues": ["horizontal overflow: scrollWidth 940 > clientWidth 900"],
            "metrics": {},
        }
    ]
    assert layout_exit_code(summarize_layout_audit(failing_audit), fail_on_layout_issues=False) == 0
    assert layout_exit_code(summarize_layout_audit(failing_audit), fail_on_layout_issues=True) == 1
    assert layout_exit_code(summarize_layout_audit(clean_audit), fail_on_layout_issues=True) == 0

    # With issues and --fail-on-layout-issues: exit 1, manifest still written with layout_audit
    out_fail = tmp_path / "out_fail"
    monkeypatch.setattr(harness, "_run_capture_session", lambda _o, _b, _p: failing_audit)
    code_fail = main(["--output-dir", str(out_fail), "--browser", str(fake_browser), "--fail-on-layout-issues"])
    captured = capsys.readouterr()
    assert code_fail == 1
    assert "narrow_900x700/stage" in captured.err
    manifest = json.loads((out_fail / "capture_manifest.json").read_text(encoding="utf-8"))
    assert manifest["layout_audit"]["passed"] is False
    assert manifest["layout_audit"]["issue_count"] == 1
    assert manifest["layout_audit"]["failing"] == ["narrow_900x700/stage"]

    # Without --fail-on-layout-issues: exit 0 even when layout issues exist
    out_warn = tmp_path / "out_warn"
    code_warn = main(["--output-dir", str(out_warn), "--browser", str(fake_browser)])
    assert code_warn == 0

    # Clean audit with --fail-on-layout-issues: exit 0
    out_ok = tmp_path / "out_ok"
    monkeypatch.setattr(harness, "_run_capture_session", lambda _o, _b, _p: clean_audit)
    code_ok = main(["--output-dir", str(out_ok), "--browser", str(fake_browser), "--fail-on-layout-issues"])
    assert code_ok == 0
    manifest_ok = json.loads((out_ok / "capture_manifest.json").read_text(encoding="utf-8"))
    assert manifest_ok["layout_audit"]["passed"] is True
    assert manifest_ok["layout_audit"]["issue_count"] == 0

    # write_capture_manifest standalone check
    plan = build_capture_plan(tmp_path / "standalone")
    written = write_capture_manifest(tmp_path / "standalone", plan, clean_audit)
    assert written["layout_audit"]["passed"] is True
    assert len(written["captures"]) == 33
    assert len(written["viewports"]) == 7
    vp_by_id = {v["id"]: v for v in written["viewports"]}
    for vp_id, w, h in VIEWPORTS:
        assert vp_by_id[vp_id] == {
            "id": vp_id,
            "width": w,
            "height": h,
            "device_scale_factor": 1.0,
            "scenes": list(SCENES),
        }
    for vp_id, w, h, scale in SCALED_VIEWPORTS:
        assert vp_by_id[vp_id] == {
            "id": vp_id,
            "width": w,
            "height": h,
            "device_scale_factor": scale,
            "scenes": ["title", "stage", "settings"],
        }
    expected_scales = {vp[0]: 1.0 for vp in VIEWPORTS} | {vp[0]: vp[3] for vp in SCALED_VIEWPORTS}
    assert all(c["device_scale_factor"] == expected_scales[c["viewport_id"]] for c in written["captures"])

