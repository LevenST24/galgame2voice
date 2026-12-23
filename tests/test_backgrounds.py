"""Background packs: which pictures the scene list offers by day, evening and night, and who may load them."""

import json
import os
from urllib.parse import urlsplit

import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.main import create_app
from galgame2voice.security import media_urls
from galgame2voice.services.background_manifest import load_background_pack as load_pack
from galgame2voice.services.background_manifest import load_background_packs, resolve_background_file

AUTH = {"Authorization": "Bearer background-test-token"}
URL = "/api/media/background/cafe/stella/day"


def entry(**overrides):
    variants = {variant: f"{variant}.webp" for variant in ("day", "evening", "night")}
    return {"id": "stella", "name": "咖啡店", "variants": variants, **overrides}


def write_pack(folder, entries, encoding="utf-8", **manifest):
    folder.mkdir(parents=True, exist_ok=True)
    for variant in ("day", "evening", "night"):
        (folder / f"{variant}.webp").write_bytes(f"{folder.parent.name}-{folder.name}-{variant}".encode())
    document = {"version": 1, "work": folder.name, "backgrounds": entries, **manifest}
    (folder / "manifest.json").write_text(json.dumps(document), encoding=encoding)
    return folder


@pytest.fixture
def library(tmp_path, monkeypatch):
    root = tmp_path / "backgrounds"
    for name, value in {
        "BACKGROUNDS_DIR_NAME": str(root), "CHARACTERS_DIR_NAME": str(tmp_path / "characters"),
        "GALGAME2VOICE_AUTH_DISABLED": "0", "GALGAME2VOICE_CONSOLE_TOKEN": "background-test-token",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(media_urls, "_cached_key", b"b" * 32)
    get_settings.cache_clear()
    write_pack(root / "cafe", [entry()], name="喫茶ステラ")
    return root


@pytest.fixture
async def client(library):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as http:
        yield http


@pytest.mark.parametrize("invalid", [
    None, {"id": "missing-fields"}, entry(id="../cafe"), entry(id="咖啡店"), entry(id="a" * 65), entry(id=1),
    entry(name="  "), entry(name=None), entry(variants={}), entry(variants=[]), entry(variants={"dawn": "day.webp"}),
    entry(variants={"day": 12}), entry(variants={"day": "readme.txt"}), entry(variants={"day": "missing.webp"}),
    entry(id="kept", name="duplicate"),
])
def test_a_wrong_entry_is_skipped_and_its_neighbours_stay(library, invalid, caplog):
    write_pack(library / "cafe", [entry(id="kept"), invalid, entry(id="a" * 64)])
    [pack] = load_background_packs(library)
    assert [(bg.key, bg.name) for bg in pack.backgrounds] == [("cafe/kept", "咖啡店"), ("cafe/" + "a" * 64, "咖啡店")]
    assert caplog.records


@pytest.mark.parametrize("path", [
    "missing.webp", "../outside.webp", "..\\outside.webp", "/outside.webp", "C:/outside.webp", "C:outside.webp",
    "bad\0.webp", "link.webp",
])
def test_a_picture_outside_the_pack_is_never_offered(library, path):
    (library / "outside.webp").write_bytes(b"private")
    if path == "link.webp":
        try:
            os.symlink(library / "outside.webp", library / "cafe" / path)
        except (OSError, NotImplementedError):
            pytest.skip("this system cannot create links")
    write_pack(library / "cafe", [entry(variants={"day": path, "night": "night.webp"})])
    assert resolve_background_file(library / "cafe", path) is None
    [background] = load_pack(library, "cafe").backgrounds
    assert background.variants == {"night": (library / "cafe" / "night.webp").resolve()}


@pytest.mark.parametrize("content", [
    "{broken", "[]", '{"version": 2, "work": "cafe", "backgrounds": [%s]}',
    '{"version": 1, "work": "other", "backgrounds": [%s]}', '{"version": 1, "work": "cafe", "backgrounds": {}}', None,
])
def test_a_broken_pack_is_skipped_and_the_others_load(library, content):
    write_pack(library / "beach", [entry()])
    write_pack(library / "咖啡店", [entry()])
    (library / "notes.txt").write_text("not a pack", encoding="utf-8")
    manifest = library / "cafe" / "manifest.json"
    if content is None:
        manifest.unlink()
    else:
        manifest.write_text(content.replace("%s", json.dumps(entry())), encoding="utf-8")
    assert [pack.work for pack in load_background_packs(library)] == ["beach"]
    assert [load_pack(library, work) for work in ("cafe", "gone", "../beach", "")] == [None] * 4
    assert load_background_packs(library / "missing") == []


@pytest.mark.parametrize("default,key", [("hall", "cafe/hall"), ("gone", "cafe/stella"), (7, "cafe/stella")])
def test_a_pack_names_its_first_scene_even_saved_by_notepad(library, default, key):
    entries = [entry(variants={"day": "day.webp"}), entry(id="hall")]
    write_pack(library / "cafe", entries, encoding="utf-8-sig", default=default)
    [pack] = load_background_packs(library)
    assert (pack.default_key, pack.name) == (key, "cafe")


async def test_the_list_merges_packs_and_signs_only_pictures_that_exist(client, library, tmp_path):
    for folder, work in (("甲", "beach"), ("乙", "cafe"), ("丙", "../bad")):
        write_pack(tmp_path / "characters" / folder / "background", [entry()], work=work)
    (library / "cafe" / "evening.webp").unlink()
    assert (await client.get("/api/backgrounds")).status_code == 401
    listed = (await client.get("/api/backgrounds", headers=AUTH)).json()
    assert listed["works"] == [
        {"id": "beach", "name": "beach", "default": "beach/stella"},
        {"id": "cafe", "name": "喫茶ステラ", "default": "cafe/stella"},
    ]
    beach, cafe = listed["backgrounds"]
    assert (cafe["key"], cafe["work"], cafe["id"], cafe["name"]) == ("cafe/stella", "cafe", "stella", "咖啡店")
    assert set(beach["variants"]) == {"day", "evening", "night"} and set(cafe["variants"]) == {"day", "night"}
    assert urlsplit(cafe["variants"]["day"]).path == URL
    # The library's pack wins over the one a character brings.
    for url, content in ((cafe["variants"]["night"], b"backgrounds-cafe-night"),
                         (beach["variants"]["evening"], "甲-background-evening".encode())):
        picture = await client.get(url)  # Signed pictures need no console token.
        assert (picture.status_code, picture.content) == (200, content)
        assert picture.headers["content-type"] == "image/webp"
        assert picture.headers["cache-control"].startswith("private, max-age=")


async def test_an_old_address_stops_working_when_the_picture_goes(client, library):
    url = media_urls.sign_media_url(URL)
    assert (await client.get(url)).status_code == 200
    write_pack(library / "cafe", [entry(variants={"day": "../outside.webp"})])
    (library / "outside.webp").write_bytes(b"private")
    assert (await client.get(url)).status_code == 404


@pytest.mark.parametrize("path", [
    "cafe/gone/day", "gone/stella/day", "cafe/stella/dawn", "%2e%2e/stella/day", "cafe%2f..%2fsecret/stella/day",
    "cafe/stella/day%5c..%5csecret", "C%3A/stella/day",
])
async def test_signed_but_wrong_addresses_are_refused(client, path):
    response = await client.get(media_urls.sign_media_url(f"/api/media/background/{path}"))
    assert response.status_code in (403, 404)


async def test_a_background_needs_an_untouched_unexpired_signature(client):
    exp, sig = media_urls.sign_media_url(URL, v="1").split("exp=")[1].split("&sig=")
    for query in ("", f"v=2&exp={exp}&sig={sig}", f"v=1&exp={int(exp) + 3600}&sig={sig}", f"v=1&exp=bad&sig={sig}",
                  f"v=1&exp={exp}&sig={'0' * 64}", f"v=1&exp={exp}&sig={'非' * 64}"):
        assert (await client.get(f"{URL}?{query}")).status_code == 403, query
    assert (await client.get(media_urls.sign_media_url(URL, now=1))).status_code == 403
    assert (await client.get(f"{URL[:-3]}night?v=1&exp={exp}&sig={sig}")).status_code == 403


# --- The signature itself ---


def test_signed_addresses_stay_the_same_for_an_hour_and_live_at_least_twelve(monkeypatch):
    monkeypatch.setattr(media_urls, "_cached_key", b"k" * 32)
    hour = 360000.0
    path = "/api/media/portrait/1/%E5%92%B2/a%20b.png"
    url = media_urls.sign_media_url(path, v="v 1", now=hour + 10)
    assert url == media_urls.sign_media_url(path, v="v 1", now=hour + 3599)
    assert url != media_urls.sign_media_url(path, v="v 1", now=hour + 3601)
    assert media_urls.compute_bucketed_expiry(hour + 10, validity_hours=1) == hour + 13 * 3600
    assert media_urls.compute_bucketed_expiry(hour + 10, validity_hours=24) == hour + 25 * 3600
    exp, sig = url.split("exp=")[1].split("&sig=")
    decoded = "/api/media/portrait/1/咲/a b.png"
    for changes, valid in (({}, True), ({"now": int(exp) + 1}, False), ({"sig": sig.upper()}, True),
                           ({"sig": "short"}, False), ({"key": b"o" * 32}, False), ({"v": None}, False)):
        call = {"exp": exp, "v": "v 1", "sig": sig, "now": int(exp), **changes}
        assert media_urls.verify_media_url_signature(decoded, **call) is valid, changes


def test_the_signing_key_survives_a_restart_and_its_loss_only_removes_signatures(library, monkeypatch):
    monkeypatch.setattr(media_urls, "_cached_key", None)
    derived = media_urls.get_media_signing_key()
    monkeypatch.setattr(media_urls, "_cached_key", None)
    assert media_urls.get_media_signing_key() == derived and len(derived) == 32

    def unavailable(**_kwargs):
        raise OSError("no key store")

    monkeypatch.setattr("galgame2voice.security.crypto._get_fallback_key", unavailable)
    monkeypatch.setattr(media_urls, "_cached_key", None)
    stored = media_urls.get_media_signing_key()
    monkeypatch.setattr(media_urls, "_cached_key", None)
    assert media_urls.get_media_signing_key() == stored != derived
    (get_settings().data_dir / ".media_url_key").unlink()
    monkeypatch.setattr(media_urls, "_cached_key", None)
    monkeypatch.setattr(media_urls.tempfile, "mkstemp", unavailable)
    assert media_urls.get_media_signing_key() is None
    assert media_urls.sign_media_url(URL, v="42") == f"{URL}?v=42" and media_urls.sign_media_url(URL) == URL
