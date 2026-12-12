"""Signed media URLs (sign/verify, expiry, tampering, traversal, auth) and face-window metadata pass-through."""

from contextlib import closing
import hashlib
import json
import sqlite3
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import HTTPException

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.routers import characters as characters_router
from galgame2voice.security.media_urls import (
    compute_bucketed_expiry,
    generate_media_signature,
    get_media_signing_key,
    sign_media_url,
    verify_media_url_signature,
)
from galgame2voice.services.portrait_manifest import _normalize, load_portrait_manifest

TEST_CONSOLE_TOKEN = "test_adv_p3_console_token"

# Valid 100x100 PNG header for sprite bounds tests
TINY_PNG_100x100 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x64\x00\x00\x00\x64"  # 100 x 100
    b"\x08\x06\x00\x00\x00\x70\xe1\xd5\x12"
    b"\x00\x00\x00\x0bIDATx\x9cc\xf8\x0f\x00\x01\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
PORTRAIT = "/api/media/portrait/1/casual/gentle.png"


def _client(base_url="http://127.0.0.1:8080"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url=base_url)


@pytest.fixture(autouse=True)
def fresh_media_key(monkeypatch):
    """Each test derives its own key instead of reusing the process-wide cache."""
    from galgame2voice.security import media_urls
    monkeypatch.setattr(media_urls, "_cached_key", None)


@pytest.fixture
def auth_enabled(monkeypatch):
    """Enables console token auth for the duration of the test."""
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    yield


@pytest.fixture
def test_character_pack(tmp_path, monkeypatch):
    """Creates a temporary character package with valid portrait sprites and a secret file."""
    package_dir = tmp_path / "characters" / "TestHeroine"
    portrait_dir = package_dir / "portrait"
    casual_dir = portrait_dir / "casual"
    uniform_dir = portrait_dir / "uniform"
    casual_dir.mkdir(parents=True)
    uniform_dir.mkdir(parents=True)
    (casual_dir / "gentle.png").write_bytes(TINY_PNG_100x100)
    (casual_dir / "happy.webp").write_bytes(TINY_PNG_100x100)
    (uniform_dir / "normal.png").write_bytes(TINY_PNG_100x100)
    # Secret file outside portrait/
    (package_dir / "secret.txt").write_text("SUPER_SECRET_PACKAGE_FILE", encoding="utf-8")
    manifest = {
        "id": "heroine",
        "name": "TestHeroine",
        "description": "Test heroine for signed media tests",
    }
    (package_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    expressions = {
        "version": 2,
        "default_costume": "casual",
        "pose": "pose_a",
        "costumes": {
            "casual": {
                "id": "casual",
                "name": "Casual Outfit",
                "icon": "👗",
                "faceRect": {"x": 10, "y": 10, "width": 40, "height": 40},
                "headAnchor": {"x": 30, "y": 20},
                "crop": {"left": 0, "top": 0, "width": 100, "height": 100},
                "sprites": {
                    "gentle": {"file": "gentle.png", "width": 100, "height": 100},
                    "happy": {"file": "happy.webp", "width": 100, "height": 100},
                },
            },
            "uniform": {
                "id": "uniform",
                "name": "School Uniform",
                "icon": "🎒",
                "sprites": {
                    "normal": {"file": "normal.png", "width": 100, "height": 100},
                },
            },
        },
        "faces": {
            "gentle": {"primary": "gentle", "label": "Gentle", "parts": []},
            "happy": {"primary": "happy", "label": "Happy", "parts": []},
            "normal": {"primary": "normal", "label": "Normal", "parts": []},
        },
        "expression_sets": {
            "gentle": [{"id": "gentle", "strength": 1}],
            "happy": [{"id": "happy", "strength": 1}],
        },
    }
    (portrait_dir / "expressions.json").write_text(json.dumps(expressions), encoding="utf-8")
    pkg_obj = SimpleNamespace(folder=package_dir, manifest=SimpleNamespace(id="heroine", name="TestHeroine"))
    monkeypatch.setattr(
        characters_router,
        "get_character_manager",
        lambda: SimpleNamespace(
            get_character=lambda name: pkg_obj if name in ("TestHeroine", "heroine") else None,
            discover_characters=lambda: [pkg_obj],
            sync_with_db=lambda conn: 1,
        ),
    )
    return SimpleNamespace(package_dir=package_dir, portrait_dir=portrait_dir, pkg_obj=pkg_obj)


@pytest.fixture
async def setup_test_character_db(isolate_test_database, test_character_pack):
    """Inserts a matching voice profile in SQLite."""
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.execute(
            "INSERT INTO settings (id, console_token) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET console_token = excluded.console_token;",
            (TEST_CONSOLE_TOKEN,),
        )
    async with get_db(isolate_test_database) as db_conn:
        profile = await crud.create_voice_profile(
            db_conn,
            VoiceProfileCreate(
                name="TestHeroine",
                gpt_weights_path="heroine.ckpt",
                sovits_weights_path="heroine.pth",
                ref_audio_path="heroine.wav",
                prompt_text="こんにちは",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )
    return profile


def _query(url):
    params = parse_qs(urlsplit(url).query)
    return int(params["exp"][0]), params["sig"][0], params.get("v", [None])[0]


def test_sign_and_verify_round_trip():
    v = "18cf78b8a00-12ab"
    t0 = 1700000000.0
    url = sign_media_url(PORTRAIT, v=v, now=t0)
    assert url.startswith(PORTRAIT + "?")
    assert "sig=" in url
    assert "exp=" in url
    assert f"v={v}" in url
    exp, sig, extracted_v = _query(url)
    assert extracted_v == v
    assert len(sig) == 64  # HMAC-SHA256 hex length
    assert verify_media_url_signature(PORTRAIT, exp, extracted_v, sig, now=t0) is True


def test_sign_and_verify_without_v():
    t0 = 1700000000.0
    url = sign_media_url(PORTRAIT, v=None, now=t0)
    assert "sig=" in url
    assert "exp=" in url
    assert "v=" not in url
    exp, sig, _ = _query(url)
    assert verify_media_url_signature(PORTRAIT, exp, None, sig, now=t0) is True
    assert verify_media_url_signature(PORTRAIT, exp, "", sig, now=t0) is True


def test_key_derivation_cross_worker_consistency(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_MASTER_KEY", "deterministic_test_master_key_12345")
    key1 = get_media_signing_key()
    assert key1 is not None
    assert key1 == get_media_signing_key()
    assert len(key1) == 32
    assert key1 != hashlib.sha256(b"deterministic_test_master_key_12345").digest()


def test_expiry_bucketing():
    """Requests within the same hour bucket receive the exact same expiry and URL."""
    base_hour = 360000.0
    t1, t2, t3, next_hour_t = base_hour + 10.0, base_hour + 1800.0, base_hour + 3599.0, base_hour + 3601.0
    exp1 = compute_bucketed_expiry(t1)
    assert exp1 == compute_bucketed_expiry(t2) == compute_bucketed_expiry(t3)
    assert compute_bucketed_expiry(next_hour_t) > exp1
    assert exp1 - t1 >= 12 * 3600
    url1 = sign_media_url(PORTRAIT, v="test_v", now=t1)
    assert url1 == sign_media_url(PORTRAIT, v="test_v", now=t2)
    assert url1 != sign_media_url(PORTRAIT, v="test_v", now=next_hour_t)


def test_expiry_boundary_just_before_and_after():
    v = "cache_v"
    exp = compute_bucketed_expiry(1700000000.0)
    sig = generate_media_signature(PORTRAIT, exp, v=v)
    assert sig is not None
    for now, valid in ((exp - 1, True), (exp, True), (exp + 1, False), (exp + 1000, False)):
        assert verify_media_url_signature(PORTRAIT, exp, v, sig, now=now) is valid


def test_tampering_signature_or_params():
    v = "version1"
    exp = 1750000000
    sig = generate_media_signature(PORTRAIT, exp, v=v)
    assert sig is not None
    bad_sig = ("0" if sig[0] != "0" else "1") + sig[1:]
    for path, e, vv, sg in (
        (PORTRAIT, exp, v, bad_sig),
        (PORTRAIT, exp + 3600, v, sig),
        (PORTRAIT, exp - 3600, v, sig),
        (PORTRAIT, exp, "version2", sig),
        (PORTRAIT, exp, "", sig),
        ("/api/media/portrait/2/casual/gentle.png", exp, v, sig),
        ("/api/media/portrait/1/uniform/gentle.png", exp, v, sig),
        ("/api/media/portrait/1/casual/happy.webp", exp, v, sig),
    ):
        assert verify_media_url_signature(path, e, vv, sg, now=1700000000) is False


async def test_endpoint_expiry_and_cache_control(setup_test_character_db, monkeypatch):
    t0 = 1700000000.0
    async with _client() as client:
        monkeypatch.setattr(time, "time", lambda: t0)
        signed_url = sign_media_url(f"/api/media/portrait/{setup_test_character_db.id}/casual/gentle.png", v="testv", now=t0)
        resp = await client.get(signed_url)
        assert resp.status_code == 200
        assert resp.content == TINY_PNG_100x100
        cc = resp.headers.get("Cache-Control", "")
        assert "private" in cc
        assert "max-age=" in cc
        exp, _, _ = _query(signed_url)
        monkeypatch.setattr(time, "time", lambda: exp + 1.0)
        expired_resp = await client.get(signed_url)
    assert expired_resp.status_code == 403
    assert expired_resp.json()["detail"] == "Forbidden"


async def test_endpoint_tampering_rejected_with_403(setup_test_character_db):
    profile = setup_test_character_db
    path = f"/api/media/portrait/{profile.id}/casual/gentle.png"
    signed_url = sign_media_url(path, v="v1", now=1700000000.0)
    query = urlsplit(signed_url).query
    exp, sig, _ = _query(signed_url)
    async with _client() as client:
        res = await client.get(signed_url[:-4] + "ffff")
        assert res.status_code == 403
        assert res.json()["detail"] == "Forbidden"
        for url in (
            f"{path}?v=v1&exp={exp + 100}&sig={sig}",
            f"{path}?v=v2&exp={exp}&sig={sig}",
            f"/api/media/portrait/{profile.id}/uniform/gentle.png?{query}",
            f"{path}?v=v1&exp={exp}",
            f"{path}?v=v1&sig={sig}",
        ):
            assert (await client.get(url)).status_code == 403, url


async def test_endpoint_path_traversal_rejection(setup_test_character_db):
    profile = setup_test_character_db
    base = f"/api/media/portrait/{profile.id}"
    exp = compute_bucketed_expiry()
    async with _client() as client:
        for target in (
            f"{base}/casual/../secret.txt",
            f"{base}/casual/..%2Fsecret.txt",
            f"{base}/casual/..%5Csecret.txt",
            f"{base}/casual/%2e%2e/secret.txt",
            f"{base}/..%2Fcasual/gentle.png",
            f"{base}/casual%2fother/gentle.png",
            f"{base}/casual\\other/gentle.png",
            f"{base}/casual/secret.txt",  # non-whitelisted extension (.txt)
            f"{base}/casual/C:/secret.txt",
        ):
            # Even a validly signed traversal path is rejected by the handler.
            sig = generate_media_signature(target, exp, v="")
            resp = await client.get(f"{target}?exp={exp}&sig={sig}")
            assert resp.status_code in (400, 404), f"Traversal target {target} should be rejected, got {resp.status_code}"
            assert b"SUPER_SECRET" not in resp.content
            unsigned_resp = await client.get(target)
            assert unsigned_resp.status_code in (400, 403, 404)
            assert b"SUPER_SECRET" not in unsigned_resp.content
    for costume, file_name in (
        ("..", "secret.txt"), ("casual", ".."), ("casual", "../../secret.txt"),
        ("casual", r"..\..\secret.txt"), ("casual", "secret.txt"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await characters_router.get_media_portrait(
                request=SimpleNamespace(scope={"raw_path": b"/api/media/portrait/1/"}),
                character_id=profile.id, costume=costume, file_name=file_name, sig="0" * 64, exp=str(exp),
            )
        assert exc_info.value.status_code in (400, 403, 404)


async def test_token_on_img_loading_under_auth(auth_enabled, setup_test_character_db):
    """With auth on, the signed media route needs no token, unsigned is 403, the old file route needs the token."""
    profile = setup_test_character_db
    media_path = f"/api/media/portrait/{profile.id}/casual/gentle.png"
    old_file_path = f"/api/characters/{profile.id}/portrait/file/casual/gentle.png"
    async with _client("http://test") as client:
        img_resp = await client.get(sign_media_url(media_path, v="stat_hash"))
        assert img_resp.status_code == 200
        assert img_resp.content == TINY_PNG_100x100
        assert (await client.get(media_path)).status_code == 403
        assert (await client.get(old_file_path)).status_code == 401
        old_authed_resp = await client.get(old_file_path, headers={"Authorization": f"Bearer {TEST_CONSOLE_TOKEN}"})
        assert old_authed_resp.status_code == 200
        assert old_authed_resp.content == TINY_PNG_100x100


def _gentle_sprite_url():
    data = characters_router._resolve_character_portrait("TestHeroine", 1)
    assert data is not None
    return data["sprites"]["casual"]["gentle"]["file"]


def test_manifest_returns_signed_urls_and_buckets(test_character_pack, monkeypatch):
    t0 = 1700000000.0
    monkeypatch.setattr(time, "time", lambda: t0)
    sprite_file1 = _gentle_sprite_url()
    assert sprite_file1.startswith("/api/media/portrait/1/casual/gentle.png?")
    assert "sig=" in sprite_file1
    assert "exp=" in sprite_file1
    assert "v=" in sprite_file1
    assert sprite_file1 == _gentle_sprite_url()  # same hour bucket -> same URL
    monkeypatch.setattr(time, "time", lambda: t0 + 3600.0)
    sprite_file3 = _gentle_sprite_url()
    assert sprite_file1 != sprite_file3
    # A re-exported file changes v and the URL.
    time.sleep(0.01)
    (test_character_pack.portrait_dir / "casual" / "gentle.png").write_bytes(TINY_PNG_100x100 + b"extra")
    assert sprite_file3 != _gentle_sprite_url()


def test_manifest_fallback_when_key_unavailable(test_character_pack, monkeypatch):
    monkeypatch.setattr(characters_router, "get_media_signing_key", lambda: None)
    sprite_file = _gentle_sprite_url()
    assert sprite_file.startswith("/api/characters/1/portrait/file/casual/gentle.png")
    assert "sig=" not in sprite_file


def _normalize_casual(tmp_path, extra_fields):
    root = tmp_path / "portrait"
    (root / "casual").mkdir(parents=True, exist_ok=True)
    (root / "casual" / "01.png").write_bytes(TINY_PNG_100x100)
    data = {
        "version": 2,
        "default_costume": "casual",
        "pose": "pose_a",
        "costumes": {"casual": {
            "name": "Casual", "sprites": {"01": {"file": "01.png", "width": 100, "height": 100}}, **extra_fields,
        }},
        "faces": {"01": {"primary": "01", "label": "Normal", "parts": []}},
        "expression_sets": {"gentle": [{"id": "01", "strength": 1}]},
    }
    normalized = _normalize(root, data, legacy=False)
    assert normalized is not None
    return normalized["costumes"][0]


def test_face_window_metadata_pass_through_valid(tmp_path):
    fields = {
        "faceRect": {"x": 10, "y": 15, "width": 50, "height": 60},
        "headAnchor": {"x": 35, "y": 25},
        "crop": {"left": 0, "top": 0, "width": 100, "height": 100},
    }
    costume_entry = _normalize_casual(tmp_path, fields)
    for key, value in fields.items():
        assert costume_entry[key] == value


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"faceRect": {"x": 80, "y": 80, "width": 50, "height": 50}},  # outside 100x100 sprite
        {"faceRect": {"x": -5, "y": 10, "width": 30, "height": 30}},
        {"faceRect": {"x": 10, "y": 10, "width": 0, "height": 30}},
        {"faceRect": {"x": 10, "y": 10, "width": 30, "height": -10}},
        {"faceRect": {"x": "10", "y": 10, "width": 30, "height": 30}},
        {"faceRect": {"x": True, "y": 10, "width": 30, "height": 30}},
        {"faceRect": {"x": float("nan"), "y": 10, "width": 30, "height": 30}},
        {"faceRect": {"x": float("inf"), "y": 10, "width": 30, "height": 30}},
        {"headAnchor": {"x": "20", "y": 10}},
        {"headAnchor": {"x": 20}},
        {"headAnchor": "not_a_dict"},
        {"crop": {"left": 0, "top": 0, "width": 100}},  # missing height
        {"crop": {"left": 0, "top": "bad", "width": 100, "height": 100}},
    ],
)
def test_face_window_metadata_drops_invalid_values(tmp_path, bad_fields):
    costume_entry = _normalize_casual(tmp_path, bad_fields)
    for key in bad_fields:
        assert key not in costume_entry, f"Field {key} with value {bad_fields[key]} was not dropped"


def test_legacy_manifest_json_unchanged_by_pass_through(tmp_path):
    root = tmp_path / "portrait"
    (root / "casual").mkdir(parents=True)
    (root / "casual" / "gentle.png").write_bytes(TINY_PNG_100x100)
    (root / "manifest.json").write_text(json.dumps({
        "default_costume": "casual",
        "costumes": [{
            "id": "casual", "name": "Casual",
            "faceRect": {"x": 10, "y": 10, "width": 40, "height": 40},
            "headAnchor": {"x": 30, "y": 20},
            "crop": {"left": 0, "top": 0, "width": 100, "height": 100},
        }],
        "sprites": {"casual": {"gentle": {"file": "gentle.png"}}},
    }), encoding="utf-8")
    loaded = load_portrait_manifest(root)
    assert loaded is not None
    for key in ("faceRect", "headAnchor", "crop"):
        assert key not in loaded["costumes"][0]


async def test_signed_portrait_with_percent_hex_literal_and_double_encoding_defense(
    setup_test_character_db, test_character_pack
):
    profile = setup_test_character_db
    portrait_dir = test_character_pack.portrait_dir
    expr_file = portrait_dir / "expressions.json"
    expr = json.loads(expr_file.read_text(encoding="utf-8"))
    # Literal '%20'/'%2B' (and a non-hex '%zz') in costume and file names, with the expected URL encoding.
    cases = [
        ("summer%20outfit", "pose%2Bsmile.png", "smile", b"special_percent_image",
         ("summer%2520outfit", "pose%252Bsmile.png", "sig=")),
        ("autumn%2Bkimono", "look%20neutral%zz.png", "neutral", b"second_percent_image",
         ("autumn%252Bkimono", "look%2520neutral%25zz.png")),
    ]
    for costume, file_name, face, suffix, _ in cases:
        (portrait_dir / costume).mkdir(parents=True, exist_ok=True)
        (portrait_dir / costume / file_name).write_bytes(TINY_PNG_100x100 + suffix)
        expr["costumes"][costume] = {
            "id": costume, "name": costume, "sprites": {face: {"file": file_name, "width": 100, "height": 100}},
        }
        expr["faces"][face] = {"primary": face, "label": face, "parts": []}
        expr["expression_sets"][face] = [{"id": face, "strength": 1}]
    expr_file.write_text(json.dumps(expr), encoding="utf-8")
    async with _client() as client:
        resp = await client.get(f"/api/characters/{profile.id}/portrait")
        assert resp.status_code == 200
        manifest = resp.json()
        assert manifest["enabled"] is True
        for costume, _, face, suffix, needles in cases:
            signed_url = manifest["sprites"][costume][face]["file"]
            for needle in needles:
                assert needle in signed_url
            img_resp = await client.get(signed_url)
            assert img_resp.status_code == 200
            assert img_resp.content == TINY_PNG_100x100 + suffix
        exp = compute_bucketed_expiry()
        for bad_path in (
            f"/api/media/portrait/{profile.id}/%252e%252e/gentle.png",
            f"/api/media/portrait/{profile.id}/%252E%252E/gentle.png",
            f"/api/media/portrait/{profile.id}/casual/%252e%252e%252fsecret.txt",
            f"/api/media/portrait/{profile.id}/casual/%252e%252e%255csecret.txt",
            f"/api/media/portrait/{profile.id}/%252e%252e%252fcasual/gentle.png",
            f"/api/media/portrait/{profile.id}/casual/gentle%2500.png",
        ):
            sig = generate_media_signature(bad_path, exp, v="")
            bad_resp = await client.get(f"{bad_path}?exp={exp}&sig={sig}")
            assert bad_resp.status_code == 400, f"Double encoded path {bad_path} should return 400, got {bad_resp.status_code}"
            assert bad_resp.json()["detail"] == "Invalid sprite path"
