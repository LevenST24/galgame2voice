"""Portrait routes: signed picture addresses, refused paths, saved layer offsets, changing a picture in the page."""

import io
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from urllib.parse import urlsplit
import zipfile

import pytest

from galgame2voice.config import get_settings
from galgame2voice.routers import characters
from galgame2voice.security.media_urls import sign_media_url
from galgame2voice.services import character_manager, portrait_layer_offsets
from galgame2voice.services.portrait_manifest import clear_portrait_manifest_cache, load_portrait_manifest
from tests.test_character_identity import client, edit_manifest, install, project, rescan
from tests.test_portrait_manifests import make_v2_pack, make_v3_pack, png, write_json

TOKEN = {"Authorization": "Bearer portrait-test-token"}


@pytest.fixture
async def heroine(project, client):
    """A layered character that also carries a whole-image pack."""
    package = install(project, "heroine", "Heroine", ["分身"], work="cafe_stella", default_voice_params={"speed": 0.8})
    (package / "secret.txt").write_text("PRIVATE", encoding="utf-8")
    make_v3_pack(package / "portrait")
    make_v2_pack(package / "portrait")
    return SimpleNamespace(package=package, art=package / "portrait", id=(await rescan(client))["Heroine"]["id"])


async def _portrait(client, character_id, **kwargs):
    response = await client.get(f"/api/characters/{character_id}/portrait", **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def _addresses(portrait):
    return portrait["layers"]["A/body"]["file"], portrait["legacy"]["sprites"]["uniform"]["01"]["file"]


# --- Picture addresses ---


@pytest.mark.parametrize("signed", [True, False])
async def test_portrait_addresses_load_and_change_with_the_file(client, heroine, monkeypatch, signed):
    if not signed:
        monkeypatch.setattr(characters, "get_media_signing_key", lambda: None)
    portrait = await _portrait(client, heroine.id)
    assert (portrait["enabled"], portrait["version"], portrait["writable"]) == (True, 3, True)
    assert (portrait["character_name"], portrait["work"]) == ("Heroine", "cafe_stella")
    layer, sprite = _addresses(portrait)
    prefix = f"/api/media/portrait/{heroine.id}/" if signed else f"/api/characters/{heroine.id}/portrait/"
    assert layer.startswith(prefix + "layers/A/body.webp?v=")
    assert sprite.startswith(prefix + ("uniform/01.png?v=" if signed else "file/uniform/01.png?v="))
    for url, content in ((layer, png(tail=b"body")), (sprite, png(100, 100))):
        assert all((f"{key}=" in url) is signed for key in ("exp", "sig"))
        image = await client.get(url)
        assert (image.status_code, image.content) == (200, content)
        if signed:
            assert image.headers["cache-control"].startswith("private, max-age=")
    (heroine.art / "uniform" / "01.png").write_bytes(png(100, 100, b"corrected"))
    changed = [new.split("&")[0] != old.split("&")[0]
               for new, old in zip(_addresses(await _portrait(client, heroine.id)), (layer, sprite))]
    assert changed == [False, True]


async def test_only_the_signed_address_works_without_the_console_token(client, heroine, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "portrait-test-token")
    get_settings.cache_clear()
    layer, sprite = _addresses(await _portrait(client, heroine.id, headers=TOKEN))
    for url in (layer, sprite):
        assert (await client.get(url)).status_code == 200
        assert (await client.get(urlsplit(url).path)).status_code == 403
    for path in ("portrait", "portrait/layers/A/body.webp", "portrait/file/uniform/01.png"):
        url = f"/api/characters/{heroine.id}/{path}"
        assert (await client.get(url)).status_code == 401
        assert (await client.get(url, headers=TOKEN)).status_code == 200


@pytest.mark.parametrize("route", ["/api/media/portrait/{}/", "/api/characters/{}/portrait/file/"])
@pytest.mark.parametrize("path", [
    "uniform/..%2F..%2Fsecret.txt", "uniform/..%5C..%5Csecret.txt", "uniform/%2e%2e/secret.txt",
    "uniform/%252e%252e%252fsecret.txt", "..%2Funiform/01.png", "uniform/C:01.png", "uniform/note.txt",
    "uniform/evil.svg", "uniform/gone.png",
])
async def test_sprite_routes_serve_only_pictures_inside_the_pack(client, heroine, route, path):
    (heroine.art / "uniform" / "note.txt").write_text("PRIVATE", encoding="utf-8")
    (heroine.art / "uniform" / "evil.svg").write_text("PRIVATE", encoding="utf-8")
    base = route.format(heroine.id)
    ok = await client.get(sign_media_url(f"{base}uniform/01.png"))
    assert (ok.status_code, ok.headers["content-type"]) == (200, "image/png")
    refused = await client.get(sign_media_url(base + path))
    assert refused.status_code in (400, 404) and b"PRIVATE" not in refused.content
    assert refused.status_code == 400 or "C:" not in path


@pytest.mark.parametrize("route", ["/api/media/portrait/{}/layers/", "/api/characters/{}/portrait/layers/"])
async def test_layer_routes_serve_only_the_named_canvas(client, heroine, route, monkeypatch):
    base = route.format(heroine.id)
    (heroine.art / "outside.webp").write_bytes(b"PRIVATE")
    assert (await client.get(sign_media_url(route.format(0) + "A/body.webp"))).status_code == 404
    for path in ("B/body.webp", "A/outside.webp", "A/body.jpg", "A/bad name.png", "A%2fB/body.webp", "A/one..png",
                 "A/..%2foutside.webp", "A/%2e%2e%5coutside.webp", "A/%252e%252e%252foutside.webp", "A.B/body.webp"):
        refused = await client.get(sign_media_url(base + path))
        assert refused.status_code in (400, 404) and b"PRIVATE" not in refused.content, path
    target, resolve = heroine.art / "layers" / "A" / "body.webp", Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: (
        heroine.art / "outside.webp" if self == target else resolve(self, *a, **kw)))
    assert (await client.get(sign_media_url(f"{base}A/body.webp"))).status_code == 404


@pytest.mark.parametrize("file", ["layers/A/body.webp", "uniform/01.png"])
async def test_a_changed_or_expired_signature_is_refused(client, heroine, file):
    path = f"/api/media/portrait/{heroine.id}/{file}"
    url = sign_media_url(path, v="1")
    exp, sig = url.split("exp=")[1].split("&sig=")
    assert (await client.get(url)).status_code == 200
    for query in (f"v=2&exp={exp}&sig={sig}", f"v=1&exp={int(exp) + 3600}&sig={sig}", f"v=1&exp={exp}&sig={'0' * 64}",
                  f"v=1&exp=bad&sig={sig}", f"v=1&exp={exp}", f"v=1&sig={sig}", f"v=1&exp={exp}&sig={'非' * 64}"):
        assert (await client.get(f"{path}?{query}")).status_code == 403, query
    assert (await client.get(sign_media_url(path, now=1))).status_code == 403
    other = path.replace("body", "coat").replace("01", "02")
    assert (await client.get(f"{other}?{urlsplit(url).query}")).status_code == 403


async def test_names_with_percent_signs_and_other_letter_case_still_load(project, client, monkeypatch):
    package = install(project, "heroine", "Heroine")
    art = package / "portrait"
    make_v3_pack(art)
    data = make_v2_pack(art)
    folder = art / "summer%20outfit"
    folder.mkdir()
    (folder / "pose%2B%zz.png").write_bytes(png(tail=b"percent"))
    data["costumes"][folder.name] = {"name": "夏装", "sprites": {"01": {"file": "pose%2B%zz.png"}}}
    write_json(art / "expressions.json", data)
    # A pack zipped on Windows may say uniform/01.png for the file Uniform/01.PNG.
    for old, new in (("uniform/01.png", "01.PNG"), ("uniform", "Uniform"),
                     ("layers/A/body.webp", "body.WEBP"), ("layers", "Layers")):
        (art / old).rename((art / old).with_name(new))
    character_id = (await rescan(client))["Heroine"]["id"]
    for signing_key in (characters.get_media_signing_key, lambda: None):
        monkeypatch.setattr(characters, "get_media_signing_key", signing_key)
        portrait = await _portrait(client, character_id)
        assert (await client.get(portrait["layers"]["A/body"]["file"])).content == png(tail=b"body")
        sprites = portrait["legacy"]["sprites"]
        assert "/summer%2520outfit/pose%252B%25zz.png?v=" in sprites[folder.name]["01"]["file"]
        assert (await client.get(sprites[folder.name]["01"]["file"])).content == png(tail=b"percent")
        assert (await client.get(sprites["uniform"]["01"]["file"])).content == png(100, 100)


async def test_a_custom_voice_under_a_package_alias_gets_nothing_from_the_package(client, heroine):
    created = await client.post("/api/voice/profiles", json={
        "name": "分身", "gpt_weights_path": "voices/mine.ckpt", "sovits_weights_path": "voices/mine.pth",
        "ref_audio_path": "voices/mine.wav", "prompt_text": "わたしの声", "system_prompt": "我自己的角色",
    })
    assert created.status_code == 201, created.text
    mine = created.json()["id"]
    assert (await _portrait(client, mine))["enabled"] is False
    listed = {c["name"]: c for c in (await client.get("/api/characters")).json()["characters"]}
    assert (listed["Heroine"]["work"], listed["Heroine"]["portrait"]["version"]) == ("cafe_stella", 3)
    assert (listed["分身"]["work"], listed["分身"]["portrait"]) == (None, None)
    voices = {p["name"]: p for p in (await client.get("/api/voice/profiles")).json()["profiles"]}
    assert (voices["Heroine"]["work"], voices["Heroine"]["default_tts_speed"]) == ("cafe_stella", 0.8)
    assert (voices["分身"]["work"], voices["分身"]["default_tts_speed"]) == (None, None)
    edit_manifest(heroine.package, work="../etc")
    await rescan(client)
    assert character_manager.get_character_work("Heroine") is None
    assert (await client.get("/api/characters/999999/portrait")).status_code == 404


# --- Saved layer offsets ---


def _put_offsets(client, character_id, offsets, version=1, **kwargs):
    return client.put(f"/api/characters/{character_id}/portrait/layer-offsets",
                      json={"version": version, "offsets": offsets}, **kwargs)


async def test_saved_offsets_show_at_once_travel_with_the_pack_and_can_be_reset(client, heroine):
    index = (heroine.art / "layers.json").read_bytes()
    before = (await _portrait(client, heroine.id))["layers"]["A/calm"]["rect"]
    moved = {"A/calm": {"dx": 6, "dy": -3}}
    saved = await _put_offsets(client, heroine.id, {**moved, "A/body": {"dx": 0, "dy": 0}})
    assert saved.status_code == 200, saved.text
    assert (saved.json()["layer_offsets"], saved.json()["writable"]) == (moved, True)
    portrait = await _portrait(client, heroine.id)
    assert portrait["layer_offsets"] == moved
    assert portrait["layers"]["A/calm"]["rect"] == {**before, "x": before["x"] + 6, "y": before["y"] - 3}
    assert (heroine.art / "layers.json").read_bytes() == index and not list(heroine.art.glob("*.tmp"))
    exported = await client.get(f"/api/characters/{heroine.id}/export")
    with zipfile.ZipFile(io.BytesIO(exported.content)) as pack:
        assert json.loads(pack.read("portrait/layer_offsets.json")) == {"version": 1, "offsets": moved}
    for _ in range(2):  # Resetting what is already reset is fine too.
        assert (await _put_offsets(client, heroine.id, {})).json()["layer_offsets"] == {}
    assert not (heroine.art / "layer_offsets.json").exists()
    assert (await _portrait(client, heroine.id))["layers"]["A/calm"]["rect"] == before


@pytest.mark.parametrize("version,offsets,reason", [
    (1, {"A/ghost": {"dx": 1, "dy": 0}}, "未知的图层"), (1, {"A/calm": {"dx": 201, "dy": 0}}, "超出允许范围"),
    (1, {"A/calm": {"dx": 0, "dy": -201}}, "超出允许范围"), (1, {"A/calm": {"dx": 1.5, "dy": 0}}, "必须是整数"),
    (1, {"A/calm": {"dx": True, "dy": 0}}, "必须是整数"), (1, {"A/calm": {"dx": 1}}, "整数 dx 和 dy"),
    (2, {}, "版本号"), (1, "bad", "offsets"),
    (1, {f"A/k{i}": {"dx": 1, "dy": 1} for i in range(20000)}, "512 KiB"),
])
async def test_wrong_offsets_are_refused_in_chinese(client, heroine, version, offsets, reason):
    refused = await _put_offsets(client, heroine.id, offsets, version)
    assert refused.status_code == 422 and reason in refused.json()["detail"], refused.text
    assert not (heroine.art / "layer_offsets.json").exists()


async def test_offsets_need_a_layered_portrait_of_a_local_pack(project, client, heroine, monkeypatch):
    make_v2_pack(install(project, "whole", "Whole") / "portrait")
    install(project, "bare", "Bare")
    ids = {name: row["id"] for name, row in (await rescan(client)).items()}
    for name in ("Mine", "分身"):
        created = await client.post("/api/voice/profiles", json={
            "name": name, "gpt_weights_path": "a.ckpt", "sovits_weights_path": "a.pth", "ref_audio_path": "a.wav"})
        ids[name] = created.json()["id"]
    listed = (await client.get("/api/characters")).json()["characters"]
    builtin = next(c["id"] for c in listed if c["is_builtin"])
    good = {"A/calm": {"dx": 1, "dy": 0}}
    for character_id, status, reason in (
        (ids["Whole"], 422, "没有分层立绘"), (ids["Bare"], 422, "没有分层立绘"), (builtin, 422, "内置角色"),
        (ids["Mine"], 400, "本地角色包"), (ids["分身"], 400, "本地角色包"), (99999, 404, "not found"),
    ):
        refused = await _put_offsets(client, character_id, good)
        assert refused.status_code == status and reason in refused.json()["detail"], refused.text
    image = {"image": ("a.png", png(4, 8), "image/png")}
    for character_id in (builtin, ids["Mine"]):
        assert (await client.put(f"/api/characters/{character_id}/portrait/image", files=image)).status_code == 422
    monkeypatch.setattr(portrait_layer_offsets.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("read-only")))
    failed = await _put_offsets(client, heroine.id, good)
    assert failed.status_code == 500 and "写入权限" in failed.json()["detail"]
    assert not list(heroine.art.glob(".layer_offsets*"))


async def _assert_linked_art_is_refused(client, heroine, reason):
    clear_portrait_manifest_cache()
    for offsets in ({"A/calm": {"dx": 4, "dy": 4}}, {}):
        refused = await _put_offsets(client, heroine.id, offsets)
        assert refused.status_code == 422 and reason in refused.json()["detail"], refused.text


async def test_art_reached_through_a_link_is_neither_read_nor_written(client, heroine, tmp_path):
    outside = tmp_path / "elsewhere" / "portrait"
    saved = {"version": 1, "offsets": {"A/calm": {"dx": 9, "dy": 9}}}
    outside.parent.mkdir()
    heroine.art.rename(outside)
    write_json(outside / "layer_offsets.json", saved)
    assert load_portrait_manifest(outside, package_root=heroine.package) is None
    try:
        os.symlink(outside, heroine.art, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this system cannot create directory links")
    await _assert_linked_art_is_refused(client, heroine, "符号链接")
    assert (await _portrait(client, heroine.id))["enabled"] is False
    heroine.art.unlink()
    shutil.copytree(outside, heroine.art)
    for name in ("layer_offsets.json", "layers.json"):
        (heroine.art / name).unlink()
        os.symlink(outside / name, heroine.art / name)
        await _assert_linked_art_is_refused(client, heroine, f"{name} 不能是符号链接")
        portrait = await _portrait(client, heroine.id)
        assert portrait.get("version") == (3 if name == "layer_offsets.json" else None)
        assert portrait.get("layer_offsets", {}) == {}
    assert json.loads((outside / "layer_offsets.json").read_text(encoding="utf-8")) == saved


@pytest.mark.parametrize("linked", ["art", "package"])
async def test_a_folder_the_system_reports_as_a_link_is_refused(client, heroine, monkeypatch, linked):
    """Runs where directory links cannot be created, such as Windows without the privilege."""
    is_symlink, link = Path.is_symlink, getattr(heroine, linked)
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == link or is_symlink(self))
    await _assert_linked_art_is_refused(client, heroine, "符号链接")
    assert (await _portrait(client, heroine.id))["enabled"] is False


# --- Changing a whole-image portrait in the page ---


@pytest.fixture
async def ruri(project, client):
    package = install(project, "ruri", "琉璃")
    return SimpleNamespace(package=package, art=package / "portrait", id=(await rescan(client))["琉璃"]["id"])


def _write_whole_art(ruri, **pools):
    faces = {"default": "默认", **({"smile": "微笑"} if pools else {})}
    for face in faces:
        (ruri.art / "default").mkdir(parents=True, exist_ok=True)
        (ruri.art / "default" / f"{face}.png").write_bytes(png(4, 8, face.encode()))
    index = {
        "default_costume": "default",
        "costumes": {"default": {"name": "默认服装", "sprites": {
            face: {"file": f"{face}.png", "width": 4, "height": 8} for face in faces}}},
        "faces": {face: {"label": label} for face, label in faces.items()},
        "expression_sets": {"gentle": [{"id": "default", "strength": 1}], **pools},
    }
    write_json(ruri.art / "expressions.json", index)
    return index


def _put_image(client, ruri, image, emotion="", name="a.png"):
    return client.put(f"/api/characters/{ruri.id}/portrait/image", data={"emotion": emotion},
                      files={"image": (name, image, "image/png")})


async def _shown(client, portrait, face):
    return (await client.get(portrait["sprites"]["default"][face]["file"])).content


async def test_a_character_without_art_gets_a_default_picture_first(client, ruri):
    before = await _portrait(client, ruri.id)
    assert (before["enabled"], before["writable"]) == (False, True)
    early = await _put_image(client, ruri, png(5, 9), "happy")
    assert early.status_code == 422 and "默认立绘" in early.json()["detail"]
    assert (await _put_image(client, ruri, png(5, 9))).status_code == 200
    portrait = await _portrait(client, ruri.id)
    sprite = portrait["sprites"]["default"]["default"]
    assert (portrait["enabled"], sprite["width"], sprite["height"]) == (True, 5, 9)
    assert await _shown(client, portrait, "default") == png(5, 9)


async def test_emotion_and_default_pictures_change_without_each_other(client, ruri):
    _write_whole_art(ruri)
    for picture in (png(4, 8, b"happy-1"), png(4, 8, b"happy-2")):
        assert (await _put_image(client, ruri, picture, "happy")).status_code == 200
        portrait = await _portrait(client, ruri.id)
        assert portrait["expression_sets"]["happy"] == [{"id": "happy", "strength": 2}, {"id": "default", "strength": 1}]
        assert await _shown(client, portrait, "happy") == picture
        assert portrait["expression_sets"]["gentle"] == [{"id": "default", "strength": 1}]
        assert len(list((ruri.art / "default").iterdir())) == 2, "the replaced picture is removed"
    assert (await _put_image(client, ruri, png(6, 12))).status_code == 200
    portrait = await _portrait(client, ruri.id)
    assert await _shown(client, portrait, "default") == png(6, 12)
    assert await _shown(client, portrait, "happy") == png(4, 8, b"happy-2")
    assert not (ruri.art / "default" / "default.png").exists()


async def test_a_face_shared_by_two_emotions_is_not_changed_for_the_other(client, ruri):
    shared = [{"id": "smile", "strength": 2}]
    _write_whole_art(ruri, happy=shared, shy=shared)
    assert (await _put_image(client, ruri, png(4, 8, b"new"), "happy")).status_code == 200
    portrait = await _portrait(client, ruri.id)
    assert portrait["expression_sets"]["shy"] == shared
    assert portrait["expression_sets"]["happy"] == [{"id": "happy", "strength": 3}, *shared]
    assert await _shown(client, portrait, "smile") == png(4, 8, b"smile")


@pytest.mark.parametrize("image,emotion,name,reason", [
    (b"not an image", "", "a.png", "不是有效的"), (png(4, 8), "", "a.gif", "格式不支持"),
    (png(4, 8), "../x", "a.png", "不认识的情绪"), ("disk", "", "a.png", "写入角色包失败"),
    ("costumes", "", "a.png", "多套服装"), ("layers", "", "a.png", "分层立绘"), ("legacy", "", "a.png", "旧格式立绘"),
    ("broken", "", "a.png", "内容不对"),
])
async def test_a_refused_picture_changes_nothing(client, ruri, monkeypatch, image, emotion, name, reason):
    index = _write_whole_art(ruri)
    if image == "costumes":
        index["costumes"]["summer"] = {"name": "夏装", "sprites": {}}
        write_json(ruri.art / "expressions.json", index)
    elif image == "broken":
        write_json(ruri.art / "expressions.json", {"costumes": {}})
    elif image == "layers":
        write_json(ruri.art / "layers.json", {})
    elif image == "legacy":
        (ruri.art / "expressions.json").rename(ruri.art / "manifest.json")
    elif image == "disk":
        real_replace = os.replace
        monkeypatch.setattr(os, "replace", lambda source, target: (
            (_ for _ in ()).throw(OSError("disk full")) if Path(target).name == "expressions.json"
            else real_replace(source, target)))
    before = {path: path.read_bytes() for path in ruri.art.rglob("*") if path.is_file()}
    refused = await _put_image(client, ruri, image if isinstance(image, bytes) else png(4, 8), emotion, name)
    assert refused.status_code == (500 if image == "disk" else 422) and reason in refused.json()["detail"], refused.text
    assert {path: path.read_bytes() for path in ruri.art.rglob("*") if path.is_file()} == before
