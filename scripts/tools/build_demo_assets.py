"""Build and verify built-in offline demo assets (sprites, background, Japanese MP3s).

Usage (from repository root, without modifying pyproject.toml / uv.lock):
    uv run --with pillow --with numpy --with pyopenjtalk-plus --with imageio-ffmpeg \\
        python scripts/tools/build_demo_assets.py --raw-dir <path-to-local-greenscreen-originals>

After regenerating assets in frontend/public/demo/, sync galgame2voice/static/demo/:
    cd frontend && npm run deploy

Raw image files expected in --raw-dir (never committed to Git):
    gentle.jpg|png, happy.jpg|png, shy.jpg|png, tsundere.jpg|png, cool.jpg|png, bg.jpg|png

Generation prompts used for the original AI placeholder assets
--------------------------------------------------------------
1. Base sprite (gentle.jpg, 2:3 vertical portrait, 832x1248):
   "Original cel-shaded anime visual novel heroine bust-up sprite (waist up),
    friendly ~18yo girl with warm chestnut-brown medium-length hair, small navy
    ribbon clip on one side, amber-gold eyes, navy-and-cream cardigan over white
    blouse with thin coral ribbon tie, standing naturally facing front-3/4,
    soft closed-mouth gentle expression, crisp dark line art, flat uniform solid
    #00FF00 pure chroma-key green background, no text, no watermark."

2. Expression variants (edited directly from gentle.jpg, keeping pose/outfit/hands/#00FF00 identical):
   - happy.jpg: warm cheerful smile, slightly curved happy eyes, open smiling mouth, light rosy blush.
   - shy.jpg: upturned bashful eyebrows, soft glancing amber eyes, rosy hatched cheek blush, small shy parted mouth.
   - tsundere.jpg: angled furrowed brows, side-glancing amber eyes, light blush, cute puffed-cheek pouting frown.
   - cool.jpg: calm level brows, slightly half-lidded composed attentive amber eyes, clear cheeks, small neutral mouth.

3. Background (bg.jpg, 16:9 widescreen):
   "Original painted Japanese anime visual novel background of a peaceful seaside
    stone promenade at sunset, weathered railing and golden sunset glow on the
    left-to-center third, soft distant cape, open calm twilight sky and shimmering
    sea on the right side for a standing character sprite; no characters, no text,
    no brands, no logos, no watermark."
"""

from __future__ import annotations

import argparse
from collections import deque
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import wave

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT_DIR = PROJECT_ROOT / "frontend" / "public" / "demo"
SPRITE_NAMES = ("gentle", "happy", "shy", "tsundere", "cool")
SPRITE_SIZE = (832, 1248)
BG_SIZE = (1920, 1080)
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
MAX_BG_BYTES = 250 * 1024
MP3_BITRATE = "64k"
DEFAULT_TTS_SPEED = 1.1


def _find_raw_file(raw_dir: Path, stem: str) -> Path:
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        candidate = raw_dir / f"{stem}{ext}"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"Missing raw source image for '{stem}' in {raw_dir}")


def chroma_key_despill(img_rgb):
    """Remove solid #00FF00 background (including enclosed hair/arm gaps) with soft-edge despill."""
    import numpy as np
    from PIL import Image

    arr = np.asarray(img_rgb, dtype=np.float32)
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    max_rb = np.maximum(r, b)
    g_excess = g - max_rb

    # Seed from every high-confidence pure chroma-green pixel so enclosed gaps
    # (between arm/waist and stray hair strands) are cleared alongside the exterior.
    bg_candidate = g_excess > 15.0
    seeds = (g_excess > 110.0) & (g > 150.0)
    height, width = g_excess.shape
    visited = seeds.copy()
    ys, xs = np.nonzero(seeds)
    queue: deque[tuple[int, int]] = deque(zip(ys.tolist(), xs.tolist(), strict=True))
    while queue:
        cy, cx = queue.popleft()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < height and 0 <= nx < width and not visited[ny, nx] and bg_candidate[ny, nx]:
                visited[ny, nx] = True
                queue.append((ny, nx))

    dilated = visited.copy()
    for _ in range(2):
        pad = np.pad(dilated, 1, mode="constant", constant_values=False)
        dilated = (
            pad[:-2, 1:-1]
            | pad[2:, 1:-1]
            | pad[1:-1, :-2]
            | pad[1:-1, 2:]
            | pad[:-2, :-2]
            | pad[:-2, 2:]
            | pad[2:, :-2]
            | pad[2:, 2:]
            | dilated
        )

    alpha = 1.0 - np.clip((g_excess - 20.0) / (100.0 - 20.0), 0.0, 1.0)
    alpha = np.where(dilated, alpha, 1.0)

    r_out = r.copy()
    g_out = g.copy()
    b_out = b.copy()
    edge = dilated & (alpha > 0.0) & (alpha < 1.0)
    g_unmix = np.where(alpha > 0.05, (g - 255.0 * (1.0 - alpha)) / np.maximum(alpha, 0.05), 0.0)
    g_out = np.where(edge, np.clip(np.minimum(g_unmix, max_rb), 0.0, 255.0), g_out)
    near_edge = dilated & (alpha >= 1.0) & (g_excess > 0)
    g_out = np.where(near_edge, np.minimum(g_out, max_rb), g_out)

    zero = alpha <= 0.004
    r_out = np.where(zero, 0.0, r_out)
    g_out = np.where(zero, 0.0, g_out)
    b_out = np.where(zero, 0.0, b_out)
    alpha = np.where(zero, 0.0, alpha)

    rgba = np.stack([r_out, g_out, b_out, alpha * 255.0], axis=-1).clip(0, 255).astype(np.uint8)
    return Image.fromarray(rgba, mode="RGBA")


def crop_to_aspect_and_resize(img_rgb, target_size: tuple[int, int]):
    """Center-crop to target aspect ratio and resize with Lanczos filtering."""
    from PIL import Image

    tw, th = target_size
    sw, sh = img_rgb.size
    target_ratio = tw / th
    src_ratio = sw / sh
    if abs(src_ratio - target_ratio) > 1e-4:
        if src_ratio > target_ratio:
            new_w = round(sh * target_ratio)
            left = (sw - new_w) // 2
            img_rgb = img_rgb.crop((left, 0, left + new_w, sh))
        else:
            new_h = round(sw / target_ratio)
            top = (sh - new_h) // 2
            img_rgb = img_rgb.crop((0, top, sw, top + new_h))
    if img_rgb.size != target_size:
        img_rgb = img_rgb.resize(target_size, Image.Resampling.LANCZOS)
    return img_rgb


def build_images(raw_dir: Path, out_dir: Path, preview_path: Path | None = None) -> None:
    """Process 5 greenscreen sprites and 1 sunset background into optimized WebP files."""
    from PIL import Image

    sprites_out = out_dir / "sprites"
    sprites_out.mkdir(parents=True, exist_ok=True)

    cutouts: dict[str, Image.Image] = {}
    for name in SPRITE_NAMES:
        src = _find_raw_file(raw_dir, name)
        with Image.open(src) as handle:
            rgb = handle.convert("RGB")
        rgba = chroma_key_despill(rgb)
        if rgba.size != SPRITE_SIZE:
            rgba = rgba.resize(SPRITE_SIZE, Image.Resampling.LANCZOS)
        dst = sprites_out / f"{name}.webp"
        rgba.save(dst, format="WEBP", quality=85, method=6)
        cutouts[name] = rgba
        print(f"sprite {name}: {rgba.size[0]}x{rgba.size[1]}, {dst.stat().st_size:,} B")

    bg_src = _find_raw_file(raw_dir, "bg")
    with Image.open(bg_src) as handle:
        bg_rgb = crop_to_aspect_and_resize(handle.convert("RGB"), BG_SIZE)
    bg_dst = out_dir / "bg.webp"
    for quality in (84, 80, 76, 72):
        bg_rgb.save(bg_dst, format="WEBP", quality=quality, method=6)
        if bg_dst.stat().st_size <= MAX_BG_BYTES:
            break
    print(f"background: {bg_rgb.size[0]}x{bg_rgb.size[1]}, {bg_dst.stat().st_size:,} B (q={quality})")

    if preview_path is not None:
        _render_composite_preview(bg_rgb, cutouts, preview_path)


def _render_composite_preview(bg_rgb, cutouts: dict, preview_path: Path) -> None:
    """Overlay all 5 transparent sprites side-by-side over the 1920x1080 background."""
    from PIL import Image

    canvas = bg_rgb.convert("RGBA")
    count = len(SPRITE_NAMES)
    slot_w = BG_SIZE[0] // count
    target_h = int(BG_SIZE[1] * 0.78)
    for idx, name in enumerate(SPRITE_NAMES):
        sprite = cutouts[name]
        scale = target_h / sprite.height
        new_size = (round(sprite.width * scale), target_h)
        resized = sprite.resize(new_size, Image.Resampling.LANCZOS)
        x = idx * slot_w + (slot_w - resized.width) // 2
        y = BG_SIZE[1] - resized.height
        canvas.alpha_composite(resized, dest=(x, y))
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(preview_path, format="PNG")
    print(f"preview saved: {preview_path} ({preview_path.stat().st_size:,} B)")


def _resolve_ffmpeg() -> str:
    """Locate FFmpeg via FFMPEG_PATH, PATH, or imageio-ffmpeg."""
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    env_value = os.environ.get("FFMPEG_PATH", "").strip().strip('"').strip("'").strip()
    if env_value:
        candidate = Path(env_value)
        if candidate.is_dir():
            for inner in (candidate / exe_name, candidate / "bin" / exe_name):
                if inner.is_file():
                    return str(inner.resolve())
        elif candidate.is_file():
            return str(candidate.resolve())
        elif resolved := shutil.which(env_value):
            return resolved

    system_ffmpeg = shutil.which("ffmpeg") or (shutil.which("ffmpeg.exe") if sys.platform == "win32" else None)
    if system_ffmpeg:
        return system_ffmpeg

    try:
        import imageio_ffmpeg

        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled:
            return str(bundled)
    except (ImportError, RuntimeError):
        pass

    raise RuntimeError(
        "FFmpeg executable not found. Run with `--with imageio-ffmpeg`, "
        "set FFMPEG_PATH, or ensure `ffmpeg` is available on PATH."
    )


def synthesize_demo_audio(script_path: Path, out_dir: Path) -> list[tuple[int, float, int]]:
    """Synthesize every line's Japanese audio with pyopenjtalk-plus (mei_normal) to 64k mono MP3."""
    import numpy as np
    import pyopenjtalk

    script = json.loads(script_path.read_text(encoding="utf-8"))
    lines = script.get("lines") or []
    audio_out = out_dir / "audio"
    audio_out.mkdir(parents=True, exist_ok=True)
    ffmpeg = _resolve_ffmpeg()

    stats: list[tuple[int, float, int]] = []
    with tempfile.TemporaryDirectory(prefix="g2v-demo-tts-") as tmp:
        tmp_dir = Path(tmp)
        for line in lines:
            idx = int(line["index"])
            tts_text = str(line.get("tts") or line.get("ja") or "").strip()
            if not tts_text:
                raise ValueError(f"Line {idx} has empty Japanese TTS text")
            half_tone = float(line.get("halfTone", 1.0))
            speed = float(line.get("speed", DEFAULT_TTS_SPEED))
            wav_data, sr = pyopenjtalk.tts(tts_text, half_tone=half_tone, speed=speed)
            pcm = np.clip(wav_data, -32768, 32767).astype(np.int16)
            duration = len(pcm) / float(sr)

            wav_path = tmp_dir / f"{idx:02d}.wav"
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(int(sr))
                wf.writeframes(pcm.tobytes())

            mp3_path = audio_out / f"{idx:02d}.mp3"
            subprocess.run(
                [ffmpeg, "-y", "-i", str(wav_path), "-ac", "1", "-b:a", MP3_BITRATE, str(mp3_path)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
            size = mp3_path.stat().st_size
            stats.append((idx, duration, size))
            print(f"audio {idx:02d}.mp3: {duration:.2f}s, {size:,} B (half_tone={half_tone:g})")

    total_sec = sum(d for _, d, _ in stats)
    total_bytes = sum(s for _, _, s in stats)
    print(f"audio total: {len(stats)} clips, {total_sec:.2f}s, {total_bytes:,} B")
    return stats


def verify_demo_bundle(out_dir: Path, max_bytes: int = MAX_BUNDLE_BYTES) -> int:
    """Validate completeness and enforce the <= 2 MB bundle budget."""
    script_path = out_dir / "script.json"
    if not script_path.is_file():
        raise FileNotFoundError(f"Missing {script_path}")
    script = json.loads(script_path.read_text(encoding="utf-8"))
    for name in SPRITE_NAMES:
        p = out_dir / "sprites" / f"{name}.webp"
        if not p.is_file():
            raise FileNotFoundError(f"Missing sprite: {p}")
    if not (out_dir / "bg.webp").is_file():
        raise FileNotFoundError(f"Missing background: {out_dir / 'bg.webp'}")
    if not (out_dir / "ATTRIBUTION.txt").is_file():
        raise FileNotFoundError(f"Missing attribution: {out_dir / 'ATTRIBUTION.txt'}")
    for line in script.get("lines") or []:
        idx = int(line["index"])
        mp3 = out_dir / "audio" / f"{idx:02d}.mp3"
        if not mp3.is_file():
            raise FileNotFoundError(f"Missing audio clip: {mp3}")

    total_bytes = sum(p.stat().st_size for p in out_dir.rglob("*") if p.is_file())
    if total_bytes > max_bytes:
        raise ValueError(f"Demo asset bundle exceeds budget: {total_bytes:,} B > {max_bytes:,} B")
    print(f"bundle OK: {total_bytes:,} B ({total_bytes / 1024:.1f} KiB) <= {max_bytes:,} B")
    return total_bytes


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build built-in offline demo assets.")
    parser.add_argument("--raw-dir", type=Path, default=None, help="Directory with raw greenscreen sprites & bg")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output demo asset directory")
    parser.add_argument("--skip-images", action="store_true", help="Skip sprite and background processing")
    parser.add_argument("--skip-audio", action="store_true", help="Skip Japanese TTS synthesis")
    parser.add_argument("--preview", type=Path, default=None, help="Optional path for composite PNG preview")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.skip_images:
        if args.raw_dir is None:
            print("Error: --raw-dir is required unless --skip-images is set.", file=sys.stderr)
            return 2
        build_images(args.raw_dir, args.out_dir, preview_path=args.preview)
    if not args.skip_audio:
        synthesize_demo_audio(args.out_dir / "script.json", args.out_dir)
    verify_demo_bundle(args.out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
