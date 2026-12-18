"""Unit tests for galgame2voice.routers.backgrounds and galgame2voice.routers.system."""

from __future__ import annotations

import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import HTTPException

from galgame2voice.routers import backgrounds as backgrounds_router
from galgame2voice.routers import system as system_router
from galgame2voice.security.media_urls import sign_media_url


def test_list_backgrounds_signs_existing_variants_and_skips_missing(tmp_path, monkeypatch):
    pack_dir = tmp_path / "backgrounds" / "school"
    pack_dir.mkdir(parents=True)
    day_img = pack_dir / "classroom_day.png"
    day_img.write_bytes(b"pngdata")
    missing_img = pack_dir / "classroom_night.png"

    pack = SimpleNamespace(
        work="school",
        name="School Pack",
        default_key="school:classroom",
        folder=pack_dir,
        backgrounds=[
            SimpleNamespace(
                key="school:classroom",
                work="school",
                id="classroom",
                name="Classroom",
                variants={"day": day_img, "night": missing_img},
            ),
            SimpleNamespace(
                key="school:empty",
                work="school",
                id="empty",
                name="Empty",
                variants={"day": missing_img},
            ),
        ],
    )
    monkeypatch.setattr(
        backgrounds_router,
        "get_settings",
        lambda: SimpleNamespace(backgrounds_dir=tmp_path / "backgrounds", characters_dir=tmp_path / "chars"),
    )
    monkeypatch.setattr(backgrounds_router, "load_background_packs", lambda *_: [pack])

    result = backgrounds_router.list_backgrounds()
    assert result["works"] == [{"id": "school", "name": "School Pack", "default": "school:classroom"}]
    assert len(result["backgrounds"]) == 1
    bg = result["backgrounds"][0]
    assert bg["id"] == "classroom"
    assert set(bg["variants"].keys()) == {"day"}
    parsed = urlparse(bg["variants"]["day"])
    assert parsed.path == "/api/media/background/school/classroom/day"
    qs = parse_qs(parsed.query)
    assert "sig" in qs and "exp" in qs and "v" in qs


def test_get_media_background_guards_and_success(tmp_path, monkeypatch):
    pack_dir = tmp_path / "backgrounds" / "school"
    pack_dir.mkdir(parents=True)
    img_path = pack_dir / "room.webp"
    img_path.write_bytes(b"webp-bytes")
    outside_path = tmp_path / "secret.webp"
    outside_path.write_bytes(b"secret")

    # Invalid IDs / variant -> 404
    for work, bg_id, variant in [
        ("../etc", "room", "day"),
        ("school", "bad/id", "day"),
        ("school", "room", "invalid_variant"),
    ]:
        with pytest.raises(HTTPException) as exc_404:
            backgrounds_router.get_media_background(work, bg_id, variant, v="", exp="9999999999", sig="abc")
        assert exc_404.value.status_code == 404

    # Missing / non-ASCII / invalid signature -> 403
    for exp, sig in [(None, "abc"), ("9999999999", None), ("9999999999", "非ascii"), ("9999999999", "bad")]:
        with pytest.raises(HTTPException) as exc_403:
            backgrounds_router.get_media_background("school", "room", "day", v="1", exp=exp, sig=sig)
        assert exc_403.value.status_code == 403

    signed = sign_media_url("/api/media/background/school/room/day", v="1")
    qs = parse_qs(urlparse(signed).query)
    exp_val = qs["exp"][0]
    sig_val = qs["sig"][0]

    monkeypatch.setattr(
        backgrounds_router,
        "get_settings",
        lambda: SimpleNamespace(backgrounds_dir=tmp_path / "backgrounds", characters_dir=tmp_path / "chars"),
    )

    # Path outside pack_root -> 404
    bad_pack = SimpleNamespace(
        folder=pack_dir,
        backgrounds=[SimpleNamespace(id="room", variants={"day": outside_path})],
    )
    monkeypatch.setattr(backgrounds_router, "load_background_pack", lambda *_: bad_pack)
    with pytest.raises(HTTPException) as exc_escape:
        backgrounds_router.get_media_background("school", "room", "day", v="1", exp=exp_val, sig=sig_val)
    assert exc_escape.value.status_code == 404

    # Valid path -> FileResponse
    good_pack = SimpleNamespace(
        folder=pack_dir,
        backgrounds=[SimpleNamespace(id="room", variants={"day": img_path})],
    )
    monkeypatch.setattr(backgrounds_router, "load_background_pack", lambda *_: good_pack)
    resp = backgrounds_router.get_media_background("school", "room", "day", v="1", exp=exp_val, sig=sig_val)
    assert resp.path == img_path.resolve()
    assert resp.media_type == "image/webp"
    assert resp.headers["cache-control"].startswith("private, max-age=")
    assert int(resp.headers["cache-control"].split("=")[1]) <= 86400
    assert int(exp_val) >= int(time.time())


def test_parse_version():
    assert system_router._parse_version("1.2.3") == (1, 2, 3)
    assert system_router._parse_version("v2.10.0") == (2, 10, 0)
    assert system_router._parse_version("V0.0.1-beta") == (0, 0, 1)
    assert system_router._parse_version("invalid") is None
    assert system_router._parse_version("1.2") is None


@pytest.mark.asyncio
async def test_get_system_version_local_and_remote(monkeypatch):
    monkeypatch.setattr(system_router, "__version__", "3.11.1")
    monkeypatch.delattr(sys, "frozen", raising=False)
    local = await system_router.get_system_version(check_remote=False)
    assert local.current_version == "3.11.1"
    assert local.current_branch == "source"
    assert local.has_update is False
    assert local.error is None

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    portable = await system_router.get_system_version(check_remote=False)
    assert portable.current_branch == "portable"

    class _FakeClient:
        def __init__(self, resp=None, exc=None):
            self._resp = resp
            self._exc = exc

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *_args, **_kwargs):
            if self._exc is not None:
                raise self._exc
            return self._resp

    # Network error
    monkeypatch.setattr(
        system_router,
        "create_async_client",
        lambda **_kw: _FakeClient(exc=httpx.ConnectError("timeout")),
    )
    net_err = await system_router.get_system_version(check_remote=True)
    assert net_err.error is not None and "GitHub" in net_err.error

    # Rate limit 429
    monkeypatch.setattr(
        system_router,
        "create_async_client",
        lambda **_kw: _FakeClient(resp=SimpleNamespace(status_code=429)),
    )
    rate_err = await system_router.get_system_version(check_remote=True)
    assert rate_err.error is not None and "受限" in rate_err.error

    # Malformed JSON
    class _BadJsonResp:
        status_code = 200

        def json(self):
            raise ValueError("bad json")

    monkeypatch.setattr(
        system_router,
        "create_async_client",
        lambda **_kw: _FakeClient(resp=_BadJsonResp()),
    )
    bad_json = await system_router.get_system_version(check_remote=True)
    assert bad_json.error is not None

    # Newer release with untrusted html_url falls back to GITHUB_RELEASES_URL
    class _GoodResp:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    monkeypatch.setattr(
        system_router,
        "create_async_client",
        lambda **_kw: _FakeClient(
            resp=_GoodResp(
                {
                    "tag_name": "v99.0.0",
                    "html_url": "https://evil.example.com/release",
                    "published_at": "2026-12-16T00:00:00Z",
                }
            )
        ),
    )
    updated = await system_router.get_system_version(check_remote=True)
    assert updated.has_update is True
    assert updated.latest_version == "99.0.0"
    assert updated.release_url == system_router.GITHUB_RELEASES_URL
    assert updated.published_at == "2026-12-16T00:00:00Z"
