"""PUT /api/characters/{id}/portrait/image: change whole-image portraits without editing expressions.json."""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from tests.helpers.audio import write_test_wav
from tests.test_character_pack_export import BASE_URL, _bootstrap_env, _rescan_and_get_id


def _png(width: int, height: int, shade: int = 0) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    rows = b"".join(b"\0" + bytes([shade]) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def _wizard_index() -> dict:
    return {
        "default_costume": "default",
        "costumes": {"default": {"name": "默认服装", "sprites": {"default": {"file": "default.png", "width": 4, "height": 8}}}},
        "faces": {"default": {"label": "默认"}},
        "expression_sets": {"gentle": [{"id": "default", "strength": 1}]},
    }


@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "env"
    root.mkdir()
    app = await _bootstrap_env(root, monkeypatch)
    pack = root / "characters" / "ruri"
    (pack / "refs").mkdir(parents=True)
    write_test_wav(pack / "refs/gentle.wav", duration_sec=4.0, sample_rate=16000, amplitude=4000)
    (pack / "manifest.json").write_text(json.dumps({
        "id": "ruri", "name": "琉璃", "system_prompt": "温柔。",
        "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "こんにちは", "lang": "ja"}},
    }, ensure_ascii=False), encoding="utf-8")
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        yield client, pack, await _rescan_and_get_id(client, "琉璃")


def _write_index(pack: Path, index: dict) -> Path:
    folder = pack / "portrait" / "default"
    folder.mkdir(parents=True)
    (folder / "default.png").write_bytes(_png(4, 8))
    (pack / "portrait" / "expressions.json").write_text(json.dumps(index), encoding="utf-8")
    return folder


async def _put(client: AsyncClient, cid: int, image: bytes, emotion: str = "", name: str = "a.png"):
    return await client.put(
        f"/api/characters/{cid}/portrait/image", data={"emotion": emotion}, files={"image": (name, image, "image/png")}
    )


async def _portrait(client: AsyncClient, cid: int) -> dict:
    return (await client.get(f"/api/characters/{cid}/portrait")).json()


async def test_a_character_without_art_gets_a_portrait(env) -> None:
    client, _pack, cid = env
    before = await _portrait(client, cid)
    assert (before["enabled"], before["writable"]) == (False, True)
    early = await _put(client, cid, _png(5, 9), "happy")
    assert early.status_code == 422 and "默认立绘" in early.json()["detail"]
    assert (await _put(client, cid, _png(5, 9))).status_code == 200
    after = await _portrait(client, cid)
    sprite = after["sprites"]["default"]["default"]
    assert (after["enabled"], sprite["width"], sprite["height"]) == (True, 5, 9)
    assert (await client.get(sprite["file"])).content == _png(5, 9)
    assert (await client.get(f"/api/characters/{cid}/check")).json()["errors"] == 0


async def test_an_emotion_gets_its_own_picture_and_can_change_it(env) -> None:
    client, pack, cid = env
    folder = _write_index(pack, _wizard_index())
    assert (await _put(client, cid, _png(4, 8, 1), "happy")).status_code == 200
    first = await _portrait(client, cid)
    assert [e["id"] for e in first["expression_sets"]["happy"]] == ["happy", "default"]
    assert (await _put(client, cid, _png(4, 8, 2), "happy")).status_code == 200
    second = await _portrait(client, cid)
    assert second["expression_sets"]["happy"] == first["expression_sets"]["happy"]
    assert (await client.get(second["sprites"]["default"]["happy"]["file"])).content == _png(4, 8, 2)
    assert len(list(folder.iterdir())) == 2, "the replaced picture is removed"
    assert second["expression_sets"]["gentle"] == [{"id": "default", "strength": 1}]


async def test_replacing_the_default_keeps_emotion_pictures(env) -> None:
    client, pack, cid = env
    folder = _write_index(pack, _wizard_index())
    await _put(client, cid, _png(4, 8, 1), "sad")
    assert (await _put(client, cid, _png(6, 12, 3))).status_code == 200
    data = await _portrait(client, cid)
    assert (await client.get(data["sprites"]["default"]["default"]["file"])).content == _png(6, 12, 3)
    assert (await client.get(data["sprites"]["default"]["sad"]["file"])).content == _png(4, 8, 1)
    assert not (folder / "default.png").exists()


async def test_a_face_two_emotions_share_is_not_changed_for_the_other(env) -> None:
    client, pack, cid = env
    index = _wizard_index()
    index["costumes"]["default"]["sprites"]["smile"] = {"file": "smile.png", "width": 4, "height": 8}
    index["faces"]["smile"] = {"label": "微笑"}
    index["expression_sets"].update(happy=[{"id": "smile", "strength": 2}], shy=[{"id": "smile", "strength": 2}])
    folder = _write_index(pack, index)
    (folder / "smile.png").write_bytes(_png(4, 8, 7))
    assert (await _put(client, cid, _png(4, 8, 1), "happy")).status_code == 200
    data = await _portrait(client, cid)
    assert data["expression_sets"]["shy"] == [{"id": "smile", "strength": 2}]
    assert data["expression_sets"]["happy"][0] == {"id": "happy", "strength": 3}
    assert (folder / "smile.png").is_file()


@pytest.mark.parametrize(("image", "emotion", "name", "expected"), [
    (b"not an image", "", "a.png", "不是有效的"),
    (_png(4, 8), "", "a.gif", "格式不支持"),
    (_png(4, 8), "../x", "a.png", "不认识的情绪"),
])
async def test_a_bad_upload_changes_nothing(env, image: bytes, emotion: str, name: str, expected: str) -> None:
    client, pack, cid = env
    folder = _write_index(pack, _wizard_index())
    before = (pack / "portrait/expressions.json").read_bytes()
    resp = await _put(client, cid, image, emotion, name)
    assert resp.status_code == 422 and expected in resp.json()["detail"], resp.text
    assert (pack / "portrait/expressions.json").read_bytes() == before
    assert [p.name for p in folder.iterdir()] == ["default.png"]


async def test_layered_and_multi_costume_art_is_left_alone(env) -> None:
    client, pack, cid = env
    index = _wizard_index()
    index["costumes"]["summer"] = {"name": "夏装", "sprites": {}}
    _write_index(pack, index)
    several = await _put(client, cid, _png(4, 8))
    assert several.status_code == 422 and "多套服装" in several.json()["detail"]
    (pack / "portrait/layers.json").write_text("{}", encoding="utf-8")
    layered = await _put(client, cid, _png(4, 8))
    assert layered.status_code == 422 and "分层立绘" in layered.json()["detail"]
