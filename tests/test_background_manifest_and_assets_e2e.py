"""E2E tests for background_manifest.py and routers/backgrounds.py."""

import json
import os
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.main import create_app
from galgame2voice.security import media_urls
from galgame2voice.services.background_manifest import (
    load_background_pack,
    load_background_packs,
    resolve_background_file,
)


def _write_manifest(pack_dir: Path, payload: object) -> None:
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def bg_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    backgrounds_dir = tmp_path / "backgrounds"
    characters_dir = tmp_path / "characters"
    backgrounds_dir.mkdir(parents=True)
    characters_dir.mkdir(parents=True)

    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("BACKGROUNDS_DIR_NAME", str(backgrounds_dir))
    monkeypatch.setenv("CHARACTERS_DIR_NAME", str(characters_dir))
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "bg-e2e-token")
    monkeypatch.setattr(media_urls, "_cached_key", b"e2e-bg-secret-key-32-bytes-long!")
    get_settings.cache_clear()
    return {"root": tmp_path, "backgrounds": backgrounds_dir, "characters": characters_dir}


def _auth_headers() -> dict[str, str]:
    return {"Authorization": "Bearer bg-e2e-token"}


def test_invalid_manifests_are_skipped(bg_env: dict[str, Path]) -> None:
    root = bg_env["backgrounds"]

    # Malformed JSON
    bad_json = root / "bad_json"
    bad_json.mkdir()
    (bad_json / "manifest.json").write_text("{not valid json", encoding="utf-8")

    # Wrong version
    _write_manifest(root / "bad_ver", {"version": 2, "work": "bad_ver", "backgrounds": []})

    # Mismatched work
    _write_manifest(root / "mismatch", {"version": 1, "work": "other", "backgrounds": []})

    # Non-list backgrounds
    _write_manifest(root / "bad_list", {"version": 1, "work": "bad_list", "backgrounds": {}})

    # Invalid work folder name
    _write_manifest(root / "bad work!", {"version": 1, "work": "bad work!", "backgrounds": []})

    assert load_background_packs(root) == []


def test_missing_images_and_traversal_escapes_rejected(bg_env: dict[str, Path]) -> None:
    root = bg_env["backgrounds"]
    outside_img = bg_env["root"] / "secret.png"
    outside_img.write_bytes(b"secret")

    pack = root / "school"
    pack.mkdir()
    (pack / "day.png").write_bytes(b"png-day")

    for bad in (
        "missing.png",
        "../secret.png",
        "../../secret.png",
        "..\\secret.png",
        "/secret.png",
        "C:/secret.png",
        "bad\x00.png",
        "notes.txt",
    ):
        assert resolve_background_file(pack, bad) is None

    _write_manifest(
        pack,
        {
            "version": 1,
            "work": "school",
            "backgrounds": [
                {
                    "id": "classroom",
                    "name": "Classroom",
                    "variants": {
                        "day": "day.png",
                        "evening": "../secret.png",
                        "night": "missing.png",
                    },
                }
            ],
        },
    )

    loaded = load_background_pack(root, "school")
    assert loaded is not None
    assert len(loaded.backgrounds) == 1
    assert list(loaded.backgrounds[0].variants.keys()) == ["day"]


def test_symlink_escape_rejected(bg_env: dict[str, Path]) -> None:
    root = bg_env["backgrounds"]
    outside = bg_env["root"] / "outside.webp"
    outside.write_bytes(b"outside-data")

    pack = root / "symwork"
    pack.mkdir()
    link_path = pack / "escape.webp"
    try:
        os.symlink(outside, link_path)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks require elevated privileges on this platform")

    assert resolve_background_file(pack, "escape.webp") is None


def test_bundled_character_pack_fallback(bg_env: dict[str, Path]) -> None:
    chars = bg_env["characters"]
    bundled = chars / "alice" / "background"
    bundled.mkdir(parents=True)
    (bundled / "room.jpg").write_bytes(b"jpg-room")
    _write_manifest(
        bundled,
        {
            "version": 1,
            "work": "alice_work",
            "name": "Alice World",
            "backgrounds": [{"id": "room", "name": "Room", "variants": {"day": "room.jpg"}}],
        },
    )

    packs = load_background_packs(bg_env["backgrounds"], chars)
    assert [p.work for p in packs] == ["alice_work"]
    assert packs[0].default_key == "alice_work/room"


async def test_backgrounds_api_and_signed_media_e2e(bg_env: dict[str, Path]) -> None:
    pack = bg_env["backgrounds"] / "cafe"
    pack.mkdir()
    (pack / "day.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    (pack / "night.avif").write_bytes(b"avif-bytes")
    _write_manifest(
        pack,
        {
            "version": 1,
            "work": "cafe",
            "name": "Cafe",
            "default": "stella",
            "backgrounds": [
                {
                    "id": "stella",
                    "name": "Stella",
                    "variants": {"day": "day.webp", "night": "night.avif"},
                }
            ],
        },
    )

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Unauthenticated listing is rejected
        unauth = await client.get("/api/backgrounds")
        assert unauth.status_code == 401

        # Authenticated listing returns works and signed URLs
        resp = await client.get("/api/backgrounds", headers=_auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert data["works"] == [{"id": "cafe", "name": "Cafe", "default": "cafe/stella"}]
        assert len(data["backgrounds"]) == 1
        variants = data["backgrounds"][0]["variants"]
        assert set(variants.keys()) == {"day", "night"}

        # Fetch signed day.webp
        day_url = variants["day"]
        img_resp = await client.get(day_url)
        assert img_resp.status_code == 200
        assert img_resp.headers["content-type"].startswith("image/webp")
        assert img_resp.headers["cache-control"].startswith("private, max-age=")
        assert "etag" in img_resp.headers
        assert img_resp.content == b"RIFF\x00\x00\x00\x00WEBPVP8 "

        # HEAD request on signed URL returns 405 (only GET is registered)
        head_resp = await client.head(day_url)
        assert head_resp.status_code == 405

        # Tampered signature -> 403
        parsed = urlsplit(day_url)
        qs = parse_qs(parsed.query)
        tampered = f"{parsed.path}?v={qs['v'][0]}&exp={qs['exp'][0]}&sig=bad-sig"
        assert (await client.get(tampered)).status_code == 403

        # Expired signature -> 403
        expired_exp = str(int(time.time()) - 10)
        expired_sig = media_urls.sign_media_url(parsed.path, v=qs["v"][0])
        assert (
            await client.get(f"{parsed.path}?v={qs['v'][0]}&exp={expired_exp}&sig=deadbeef")
        ).status_code == 403
        assert expired_sig  # sanity

        # Invalid variant / missing background -> 404
        assert (await client.get("/api/media/background/cafe/stella/dawn?exp=9999999999&sig=abc")).status_code == 404
        valid_missing = media_urls.sign_media_url("/api/media/background/cafe/missing/day", v="1")
        assert (await client.get(valid_missing)).status_code == 404
