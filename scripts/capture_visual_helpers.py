"""Layout audit and synthetic character/PNG helpers for capture_visual_scenes."""

from __future__ import annotations

from array import array
import json
import math
from pathlib import Path
import struct
import sys
from typing import Any, Mapping, Sequence
import wave
import zlib

LAYOUT_TOLERANCE_PX = 2
SCENE_LAYOUT_RULES: dict[str, dict[str, Any]] = {
    "title": {
        "elements": {"topbar": ".home-topbar", "excerpt": ".home-excerpt", "continue_btn": ".home-continue", "gear_btn": ".home-gear"},
        "optional_elements": {"recents": ".home-recents"},
        "non_overlapping": (("topbar", "excerpt"), ("excerpt", "recents")),
        "buttons": (".home-continue", ".home-gear"),
    },
    "stage": {"elements": {"textbox": ".adv-textbox-root", "quick_menu": ".adv-quick-menu", "input_entry": '[data-action="input"]'},
              "buttons": (".adv-qm-btn", '[data-action="input"]')},
    "settings": {"elements": {"modal_body": "#globalModal .modal-body", "modal_close": "#globalModal [data-close]"},
                 "optional_elements": {"modal_foot": "#globalModal > .modal > .modal-foot"},
                 "scrollable": ("modal_body",), "buttons": ("#globalModal .settings-header-actions button", "#globalModal > .modal > .modal-foot button")},
    "log": {"elements": {"log_overlay": ".adv-log-overlay", "log_close": ".adv-log-close-btn"}, "buttons": (".adv-log-close-btn",)},
    "loading": {"elements": {"textbox": ".adv-textbox-root", "thinking_indicator": ".adv-thinking-dots:not(.is-hidden)"},
                "buttons": (".adv-qm-btn",)},
    "error": {"elements": {"error_banner": ".adv-error-wrap:not(.is-hidden)", "error_action": ".adv-error-btn"},
              "optional_elements": {"quick_menu": ".adv-quick-menu"},
              "non_overlapping": (("error_banner", "quick_menu"),),
              "nonempty": ("error_banner",), "buttons": (".adv-error-btn",)},
}
# Collects the geometry evaluate_scene_layout_metrics() checks; %s is the scene's rules as JSON.
LAYOUT_PROBE_JS = """((rules) => {
  const de = document.documentElement;
  const box = (el) => { const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height,
      visible: r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0.05,
      text_length: (el.innerText || el.textContent || '').trim().length,
      scroll_height: el.scrollHeight, client_height: el.clientHeight, overflow_y: cs.overflowY }; };
  const elements = {};
  for (const [role, sel] of Object.entries({ ...(rules.elements || {}), ...(rules.optional_elements || {}) })) {
    const el = document.querySelector(sel);
    elements[role] = el ? { selector: sel, found: true, ...box(el) } : { selector: sel, found: false };
  }
  const buttons = [];
  for (const sel of rules.buttons) for (const el of document.querySelectorAll(sel)) {
    const b = box(el);
    if (b.visible) buttons.push({ selector: sel, label: (el.getAttribute('aria-label') || el.title || el.textContent || '').trim().slice(0, 40), ...b });
  }
  return { viewport: { width: window.innerWidth, height: window.innerHeight, device_pixel_ratio: window.devicePixelRatio },
    document: { scroll_width: Math.max(de.scrollWidth, document.body ? document.body.scrollWidth : 0), client_width: de.clientWidth },
    elements, buttons };
})(%s)"""


def _offscreen_edges(box: Mapping[str, Any], width: int, height: int) -> list[str]:
    tol, edges = LAYOUT_TOLERANCE_PX, []
    if float(box.get("left", 0)) < -tol:
        edges.append(f"left {float(box['left']):.0f} < 0")
    if float(box.get("top", 0)) < -tol:
        edges.append(f"top {float(box['top']):.0f} < 0")
    if float(box.get("right", 0)) > width + tol:
        edges.append(f"right {float(box['right']):.0f} > {width}")
    if float(box.get("bottom", 0)) > height + tol:
        edges.append(f"bottom {float(box['bottom']):.0f} > {height}")
    return edges


def evaluate_scene_layout_metrics(scene: str, viewport: tuple[int, int], metrics: Mapping[str, Any]) -> list[str]:
    """Returns human-readable layout regressions found in one scene's LAYOUT_PROBE_JS metrics (empty = pass)."""
    if scene not in SCENE_LAYOUT_RULES:
        raise ValueError(f"Unknown scene {scene!r}; expected one of {tuple(SCENE_LAYOUT_RULES)}")
    rules, (width, height), tol, issues = SCENE_LAYOUT_RULES[scene], viewport, LAYOUT_TOLERANCE_PX, []
    doc = metrics.get("document") or {}
    scroll_width, client_width = int(doc.get("scroll_width", 0)), int(doc.get("client_width", 0) or width)
    if scroll_width > client_width + tol:
        issues.append(f"horizontal overflow: scrollWidth {scroll_width} > clientWidth {client_width}")
    elements = metrics.get("elements") or {}
    for role, selector in rules["elements"].items():
        el = elements.get(role) or {}
        if not el.get("found"):
            issues.append(f"{role}: critical element missing ({selector})")
            continue
        if float(el.get("width", 0)) <= 0 or float(el.get("height", 0)) <= 0:
            issues.append(f"{role}: zero-area element ({float(el.get('width', 0)):.0f}x{float(el.get('height', 0)):.0f}) ({selector})")
            continue
        if not el.get("visible", True):
            issues.append(f"{role}: element hidden (display/visibility/opacity) ({selector})")
            continue
        edges = _offscreen_edges(el, width, height)
        if edges:
            issues.append(f"{role}: clipped by viewport {width}x{height}: {', '.join(edges)} ({selector})")
        if role in rules.get("nonempty", ()) and int(el.get("text_length", 0)) <= 0:
            issues.append(f"{role}: element has no text ({selector})")
        if (role in rules.get("scrollable", ()) and int(el.get("scroll_height", 0)) > int(el.get("client_height", 0)) + tol
                and el.get("overflow_y") not in ("auto", "scroll", "overlay")):
            issues.append(f"{role}: content overflows ({el.get('scroll_height')} > {el.get('client_height')}px) but overflow-y is "
                          f"{el.get('overflow_y')!r}, so it cannot scroll ({selector})")
    for role_a, role_b in rules.get("non_overlapping", ()):
        a, b = elements.get(role_a) or {}, elements.get(role_b) or {}
        if a.get("found") and b.get("found") and a.get("visible", True) and b.get("visible", True):
            overlap_w = min(float(a.get("right", 0)), float(b.get("right", 0))) - max(float(a.get("left", 0)), float(b.get("left", 0)))
            overlap_h = min(float(a.get("bottom", 0)), float(b.get("bottom", 0))) - max(float(a.get("top", 0)), float(b.get("top", 0)))
            if overlap_w > tol and overlap_h > tol:
                issues.append(f"elements {role_a} and {role_b} overlap by {overlap_w:.0f}x{overlap_h:.0f}px")
    buttons = [b for b in (metrics.get("buttons") or []) if b.get("visible", True)]
    for b in buttons:
        edges = _offscreen_edges(b, width, height)
        if edges:
            issues.append(f"button {b.get('label') or b.get('selector')!r}: off-screen: {', '.join(edges)}")
    for i, a in enumerate(buttons):
        for b in buttons[i + 1:]:
            overlap_w = min(float(a["right"]), float(b["right"])) - max(float(a["left"]), float(b["left"]))
            overlap_h = min(float(a["bottom"]), float(b["bottom"])) - max(float(a["top"]), float(b["top"]))
            if overlap_w > tol and overlap_h > tol:
                issues.append(f"buttons {a.get('label') or a.get('selector')!r} and {b.get('label') or b.get('selector')!r} overlap "
                              f"by {overlap_w:.0f}x{overlap_h:.0f}px")
    return issues


def summarize_layout_audit(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Builds the manifest's layout_audit section from per-capture {scene, viewport_id, width, height, issues, metrics}."""
    issue_count = sum(len(r["issues"]) for r in results)
    return {"passed": issue_count == 0, "issue_count": issue_count, "tolerance_px": LAYOUT_TOLERANCE_PX,
            "failing": [f"{r['viewport_id']}/{r['scene']}" for r in results if r["issues"]], "results": list(results)}


def layout_exit_code(layout_audit: Mapping[str, Any], fail_on_layout_issues: bool) -> int:
    return 1 if fail_on_layout_issues and not layout_audit.get("passed", False) else 0


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def write_synthetic_png(path: Path, width: int, height: int, boxes: Sequence[tuple[int, int, int, int, tuple[int, int, int, int]]]) -> None:
    buf = bytearray(width * height * 4)
    for bx, by, bw, bh, rgba in boxes:
        x0, y0, x1, y1 = max(0, bx), max(0, by), min(width, bx + bw), min(height, by + bh)
        if x1 > x0 and y1 > y0:
            tile, span = bytes(rgba) * (x1 - x0), (x1 - x0) * 4
            for y in range(y0, y1):
                buf[(y * width + x0) * 4 : (y * width + x0) * 4 + span] = tile
    mv, stride = memoryview(buf), width * 4
    raw = b"".join(b"\x00" + bytes(mv[y * stride : (y + 1) * stride]) for y in range(height))
    path.parent.mkdir(parents=True, exist_ok=True)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(raw, 6)) + _png_chunk(b"IEND", b""))


def create_synthetic_character(characters_dir: Path, char_id: str = "synth_heroine") -> Path:
    char_dir, layers_dir = Path(characters_dir) / char_id, Path(characters_dir) / char_id / "portrait" / "layers" / "c1"
    layers_dir.mkdir(parents=True, exist_ok=True)
    pcm = array("h", (round(600 * math.sin(2 * math.pi * 220 * i / 16000)) for i in range(16000 * 4)))
    if sys.byteorder != "little":
        pcm.byteswap()
    with wave.open(str(char_dir / "gentle.wav"), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.tobytes())
    (char_dir / "manifest.json").write_text(json.dumps({
        "id": char_id, "name": "合成测试角色", "is_default": True, "default_emotion": "gentle", "gpt_weights": "standin_gpt.bin", "sovits_weights": "standin_sovits.bin",
        "system_prompt": "你是用于界面视觉采集的合成测试角色。", "emotions": {"gentle": {"audio": "gentle.wav", "text": "こんにちは、テスト用の音声です。", "lang": "ja"}},
    }, ensure_ascii=False), encoding="utf-8")
    specs = {
        "body": (10, [(150, 340, 300, 860, (74, 112, 168, 255)), (175, 70, 250, 270, (56, 72, 112, 255)), (205, 110, 190, 210, (252, 228, 210, 255))]),
        "blush": (20, [(218, 224, 34, 16, (246, 146, 160, 180)), (348, 224, 34, 16, (246, 146, 160, 180))]),
        "eyes_open": (30, [(232, 185, 36, 22, (42, 64, 120, 255)), (332, 185, 36, 22, (42, 64, 120, 255))]),
        "eyes_closed": (30, [(230, 196, 40, 5, (60, 50, 55, 255)), (330, 196, 40, 5, (60, 50, 55, 255))]),
        "mouth_closed": (40, [(280, 268, 40, 6, (206, 102, 108, 255))]), "mouth_open": (40, [(276, 260, 48, 24, (214, 92, 104, 255))]),
    }
    layers_meta = {}
    for name, (z, boxes) in specs.items():
        write_synthetic_png(layers_dir / f"{name}.png", 600, 1200, boxes)
        layers_meta[name] = {"canvas": "c1", "rect": {"x": 0, "y": 0, "width": 600, "height": 1200}, "z": z, "opacity": 1, "file": f"layers/c1/{name}.png"}
    links = {"eyesClosed": False, "blink": {"closed": "blink_closed"}, "mouth": {"closed": "normal", "open": "mouth_open"}}
    (char_dir / "portrait" / "layers.json").write_text(json.dumps({
        "version": 3, "defaultOutfit": "default", "defaultPose": "a", "canvases": {"c1": {"width": 600, "height": 1200}},
        "outfits": {"default": {"name": "常服", "icon": "🎒"}}, "poses": {"a": {"name": "默认站姿", "canvas": "c1"}},
        "faces": {"normal": {"label": "平常", "emotion": "gentle", "weights": {"gentle": 3}}, "smile": {"label": "微笑", "emotion": "happy", "weights": {"happy": 3}}},
        "layers": layers_meta, "looks": {"a/default": {
            "pose": "a", "outfit": "default", "crop": {"left": 0, "top": 0, "width": 600, "height": 1200},
            "faceRect": {"x": 150, "y": 60, "width": 300, "height": 300}, "headAnchor": {"x": 300, "y": 80}, "body": ["body"], "blush": ["blush"], "defaultFace": "normal",
            "faces": {
                "normal": {"layers": ["eyes_open", "mouth_closed"], **links}, "smile": {"layers": ["eyes_open", "mouth_open"], **links},
                "blink_closed": {"frameOnly": True, "layers": ["eyes_closed", "mouth_closed"], "eyesClosed": True},
                "mouth_open": {"frameOnly": True, "layers": ["eyes_open", "mouth_open"], "eyesClosed": False},
            },
        }},
    }, ensure_ascii=False), encoding="utf-8")
    return char_dir
