"""Tests for POST /api/characters/create (new-character wizard pack builder)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.session import init_db
from galgame2voice.main import create_app
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.portrait_manifest import clear_portrait_manifest_cache
from tests.helpers.audio import make_test_wav_bytes

BASE_URL = "http://127.0.0.1:8080"

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x03"
    b"\x08\x06\x00\x00\x00\x94\xa9\xd8\x17\x00\x00\x00\x11IDATx\x9cc\xf8\xcf"
    b"\xc0\xf0\x1f\x84\x19\x00\x00\x00\x00\xff\xff\x03\x00\x05\x00\x01\x01"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)

# Minimal valid lossless WebP (1x1) header accepted by portrait_geometry._read_webp_size.
_TINY_WEBP = (
    b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0d\x00\x00\x00"
    b"\x2f\x00\x00\x00\x00\x88\x88\x08\x00\x00\x00\x00\x00"
)


async def _bootstrap_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    chars_dir = tmp_path / "characters"
    data_dir.mkdir(parents=True, exist_ok=True)
    chars_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("DATA_DIR_NAME", str(data_dir))
    monkeypatch.setenv("CHARACTERS_DIR_NAME", str(chars_dir))
    monkeypatch.setenv("AUDIO_DIR_NAME", str(tmp_path / "audio"))
    monkeypatch.setenv("LOGS_DIR_NAME", str(tmp_path / "logs"))
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(data_dir / "galgame2voice.db"))
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    clear_behavior_cache()
    clear_portrait_manifest_cache()
    app = create_app()
    await init_db()
    return app, chars_dir


def _wav(duration_sec: float, half_period: int = 18) -> bytes:
    return make_test_wav_bytes(
        duration_sec=duration_sec,
        sample_rate=8000,
        waveform="square",
        amplitude=4000,
        half_period=half_period,
    )


def _base_form_fields(
    *,
    name: str = "星野 凛",
    character_id: str = "",
    work: str = "starlight_demo",
    description: str = "元气满满的原创测试角色",
    system_prompt: str = "你是星野 凛，一个喜欢星空的少女。",
    default_emotion: str = "gentle",
    emotions: list[dict] | None = None,
) -> dict[str, str]:
    emo_list = (
        [
            {"name": "gentle", "text": "こんにちは、星野凛です。", "lang": "ja", "description": "温柔"},
            {"name": "happy", "text": "やったあ、すごく嬉しいよ！", "lang": "ja", "description": "开心"},
        ]
        if emotions is None
        else emotions
    )
    return {
        "name": name,
        "character_id": character_id,
        "work": work,
        "description": description,
        "system_prompt": system_prompt,
        "default_emotion": default_emotion,
        "emotions": json.dumps(emo_list, ensure_ascii=False),
    }


def _base_files(
    *,
    default_portrait: tuple[str, bytes, str] | None = ("default.png", _TINY_PNG, "image/png"),
    emotion_portrait_1: tuple[str, bytes, str] | None = ("happy.png", _TINY_PNG, "image/png"),
    audio_0: bytes | None = None,
    audio_1: bytes | None = None,
) -> list[tuple[str, tuple[str, bytes, str]]]:
    files: list[tuple[str, tuple[str, bytes, str]]] = []
    if default_portrait is not None:
        files.append(("portrait_default", default_portrait))
    if emotion_portrait_1 is not None:
        files.append(("portrait_emotion_1", emotion_portrait_1))
    files.append(("emotion_audio_0", ("gentle.wav", audio_0 if audio_0 is not None else _wav(4.0, 18), "audio/wav")))
    files.append(("emotion_audio_1", ("happy.wav", audio_1 if audio_1 is not None else _wav(5.0, 26), "audio/wav")))
    return files


def _dir_entries(path: Path) -> list[str]:
    if not path.exists():
        return []
    return sorted(p.name for p in path.iterdir())


@pytest.mark.asyncio
async def test_create_character_happy_path_and_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        resp = await client.post("/api/characters/create", data=_base_form_fields(), files=_base_files())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "ok"
        assert isinstance(body["character_id"], int) and body["character_id"] >= 1
        assert body["name"] == "星野 凛"
        assert body["package_id"]
        assert body["folder"]

        check = body["check"]
        assert check["ok"] is True
        assert check["errors"] == 0
        assert any(i["code"] == "text_only_no_weights" for i in check["issues"])

        pack_dir = chars_dir / body["folder"]
        assert (pack_dir / "manifest.json").is_file()
        manifest = json.loads((pack_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["manifest_version"] == "2.0"
        assert manifest["id"] == body["package_id"]
        assert manifest["name"] == "星野 凛"
        assert manifest["work"] == "starlight_demo"
        assert manifest["default_emotion"] == "gentle"
        assert manifest["system_prompt"] == "你是星野 凛，一个喜欢星空的少女。"
        assert set(manifest["emotions"]) == {"gentle", "happy"}
        assert (pack_dir / manifest["emotions"]["gentle"]["audio"]).is_file()
        assert (pack_dir / manifest["emotions"]["happy"]["audio"]).is_file()

        assert (pack_dir / "portrait" / "expressions.json").is_file()
        expr = json.loads((pack_dir / "portrait" / "expressions.json").read_text(encoding="utf-8"))
        assert expr["default_costume"] == "default"
        assert "default" in expr["costumes"]["default"]["sprites"]
        assert "happy" in expr["expression_sets"]

        mgr = CharacterManager.get_instance()
        pkg = mgr.get_character("星野 凛")
        assert pkg is not None and pkg.is_valid

        listing = await client.get("/api/characters")
        assert listing.status_code == 200
        matched = [c for c in listing.json()["characters"] if c["id"] == body["character_id"]]
        assert len(matched) == 1
        assert matched[0]["portrait"] is not None
        assert matched[0]["portrait"]["enabled"] is True


@pytest.mark.asyncio
async def test_create_character_explicit_id_and_webp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        data = _base_form_fields(name="水月 遥", character_id="mizuki_haruka", work="")
        files = _base_files(
            default_portrait=("default.webp", _TINY_WEBP, "image/webp"),
            emotion_portrait_1=None,
        )
        resp = await client.post("/api/characters/create", data=data, files=files)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["package_id"] == "mizuki_haruka"
        assert body["folder"] == "mizuki_haruka"
        assert (chars_dir / "mizuki_haruka" / "portrait" / "default" / "default.webp").is_file()
        assert body["check"]["ok"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_duration", [1.5, 12.0])
async def test_create_character_audio_duration_out_of_range_422_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_duration: float
) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        files = _base_files(audio_0=_wav(bad_duration, 18), audio_1=_wav(4.0, 26))
        resp = await client.post("/api/characters/create", data=_base_form_fields(), files=files)
        assert resp.status_code == 422, resp.text
        detail = str(resp.json().get("detail", ""))
        assert "gentle" in detail
        assert _dir_entries(chars_dir) == []


@pytest.mark.asyncio
async def test_create_character_duplicate_audio_422_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    same_wav = _wav(4.0, 18)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        files = _base_files(audio_0=same_wav, audio_1=same_wav)
        resp = await client.post("/api/characters/create", data=_base_form_fields(), files=files)
        assert resp.status_code == 422, resp.text
        detail = str(resp.json().get("detail", ""))
        assert "happy" in detail or "gentle" in detail
        assert _dir_entries(chars_dir) == []


@pytest.mark.asyncio
async def test_create_character_invalid_image_422_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        # 1. Non-image bytes as default portrait
        files_bad_default = _base_files(default_portrait=("default.png", b"NOT_AN_IMAGE", "image/png"))
        r1 = await client.post("/api/characters/create", data=_base_form_fields(), files=files_bad_default)
        assert r1.status_code == 422, r1.text
        assert "默认立绘" in str(r1.json().get("detail", ""))
        assert _dir_entries(chars_dir) == []

        # 2. Unsupported .gif extension as emotion portrait
        files_bad_emo = _base_files(emotion_portrait_1=("happy.gif", b"GIF89a\x01\x00\x01\x00", "image/gif"))
        r2 = await client.post("/api/characters/create", data=_base_form_fields(), files=files_bad_emo)
        assert r2.status_code == 422, r2.text
        assert "happy" in str(r2.json().get("detail", ""))
        assert _dir_entries(chars_dir) == []


@pytest.mark.asyncio
async def test_create_character_missing_or_unknown_default_emotion_422_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        r1 = await client.post(
            "/api/characters/create",
            data=_base_form_fields(default_emotion=""),
            files=_base_files(),
        )
        assert r1.status_code == 422, r1.text
        assert _dir_entries(chars_dir) == []

        r2 = await client.post(
            "/api/characters/create",
            data=_base_form_fields(default_emotion="nonexistent"),
            files=_base_files(),
        )
        assert r2.status_code == 422, r2.text
        assert "nonexistent" in str(r2.json().get("detail", ""))
        assert _dir_entries(chars_dir) == []


@pytest.mark.asyncio
async def test_create_character_conflict_returns_409(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        first = await client.post(
            "/api/characters/create",
            data=_base_form_fields(name="星野 凛", character_id="hoshino_rin"),
            files=_base_files(),
        )
        assert first.status_code == 200, first.text
        before_entries = _dir_entries(chars_dir)

        # Duplicate name
        dup_name = await client.post(
            "/api/characters/create",
            data=_base_form_fields(name="星野 凛", character_id="another_id"),
            files=_base_files(),
        )
        assert dup_name.status_code == 409, dup_name.text
        assert dup_name.json().get("code") in {"package_exists", "own_voice_same_name"}

        # Duplicate id
        dup_id = await client.post(
            "/api/characters/create",
            data=_base_form_fields(name="其他名字", character_id="hoshino_rin"),
            files=_base_files(),
        )
        assert dup_id.status_code == 409, dup_id.text
        assert dup_id.json().get("code") in {"package_exists", "own_voice_same_name"}

        # Built-in character conflict (name & id)
        builtin_name = await client.post(
            "/api/characters/create",
            data=_base_form_fields(name="澄川 栞", character_id="my_shiori"),
            files=_base_files(),
        )
        assert builtin_name.status_code == 409, builtin_name.text

        builtin_id = await client.post(
            "/api/characters/create",
            data=_base_form_fields(name="我的看板娘", character_id="builtin_shiori"),
            files=_base_files(),
        )
        assert builtin_id.status_code == 409, builtin_id.text

        assert _dir_entries(chars_dir) == before_entries


@pytest.mark.asyncio
async def test_create_character_export_and_reimport_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        created = await client.post("/api/characters/create", data=_base_form_fields(), files=_base_files())
        assert created.status_code == 200, created.text
        info = created.json()
        profile_id = info["character_id"]
        folder = info["folder"]

        exported = await client.get(f"/api/characters/{profile_id}/export")
        assert exported.status_code == 200, exported.text
        zip_bytes = exported.content
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            assert any(n.endswith("manifest.json") for n in names)
            assert any(n.endswith("portrait/expressions.json") for n in names)

        # Re-import the exported zip into a clean environment to prove full portability.
        fresh_app, _fresh_chars = await _bootstrap_app(tmp_path / "fresh", monkeypatch)
        async with AsyncClient(transport=ASGITransport(app=fresh_app), base_url=BASE_URL) as fresh_client:
            reimported = await fresh_client.post(
                f"/api/characters/import?filename={folder}.zip",
                content=zip_bytes,
                headers={"Content-Type": "application/zip"},
            )
            assert reimported.status_code == 200, reimported.text
            imp_data = reimported.json()
            assert len(imp_data["imported"]) == 1
            assert imp_data["imported"][0]["name"] == "星野 凛"

            listing = await fresh_client.get("/api/characters")
            assert listing.status_code == 200
            matched = [c for c in listing.json()["characters"] if c["name"] == "星野 凛"]
            assert len(matched) == 1
            assert matched[0]["portrait"] is not None
            assert matched[0]["portrait"]["enabled"] is True


@pytest.mark.asyncio
async def test_create_character_duplicate_multipart_field_422_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        # Include all valid fields and files so only the duplicate "name" field triggers 422.
        boundary = "DUPBOUND"
        parts = []
        for k, v in _base_form_fields().items():
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
            )
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="name"\r\n\r\n另一个名字\r\n'.encode("utf-8")
        )
        for field_name, (filename, data, ctype) in _base_files():
            parts.append(
                (
                    f'--{boundary}\r\n'
                    f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
                    f"Content-Type: {ctype}\r\n\r\n"
                ).encode("utf-8")
                + data
                + b"\r\n"
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        resp = await client.post(
            "/api/characters/create",
            content=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        assert resp.status_code == 422, resp.text
        assert "重复" in str(resp.json().get("detail", "")), resp.text
        assert _dir_entries(chars_dir) == []
        assert _dir_entries(tmp_path / "data" / "character_create") == []


@pytest.mark.asyncio
async def test_create_character_too_many_multipart_parts_422_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        boundary = "MANYBOUND"
        # 120 file parts exceeds MAX_CREATE_MULTIPART_PARTS (109).
        parts = [
            (
                f'--{boundary}\r\n'
                f'Content-Disposition: form-data; name="f{i}"; filename="f{i}.bin"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\nx\r\n"
            ).encode("utf-8")
            for i in range(120)
        ]
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        resp = await client.post(
            "/api/characters/create",
            content=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        assert resp.status_code == 422, resp.text
        assert "数量过多" in str(resp.json().get("detail", "")), resp.text
        assert _dir_entries(chars_dir) == []
        assert _dir_entries(tmp_path / "data" / "character_create") == []


@pytest.mark.asyncio
async def test_a_character_can_be_made_without_any_audio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, chars_dir = await _bootstrap_app(tmp_path, monkeypatch)
    fields = _base_form_fields(emotions=[{"name": "gentle", "text": ""}, {"name": "happy", "text": ""}]) | {"text_only": "1"}
    portraits = [
        ("portrait_default", ("default.png", _TINY_PNG, "image/png")),
        ("portrait_emotion_1", ("happy.png", _TINY_PNG, "image/png")),
    ]
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        without_the_choice = await client.post(
            "/api/characters/create", data={**fields, "text_only": ""}, files=portraits)
        assert without_the_choice.status_code == 422, "a forgotten clip is still pointed out"

        created = await client.post("/api/characters/create", data=fields, files=portraits)
        assert created.status_code == 200, created.text
        info = created.json()
        assert info["check"]["errors"] == 0, info["check"]
        manifest = json.loads((chars_dir / info["folder"] / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["emotions"] == {}
        expressions = json.loads((chars_dir / info["folder"] / "portrait" / "expressions.json").read_text(encoding="utf-8"))
        assert expressions["expression_sets"]["happy"][0]["id"] == "happy"

        rescanned = await client.post("/api/characters/rescan")
        assert rescanned.status_code == 200, rescanned.text
        listed = {c["id"]: c for c in (await client.get("/api/characters")).json()["characters"]}
        assert listed[info["character_id"]]["text_only"] is True

        # The voice can come later, from the audition bench.
        added = await client.put(
            f"/api/characters/{info['character_id']}/emotions",
            data={"emotion": "gentle", "text": "こんにちは。", "lang": "ja"},
            files={"audio": ("gentle.wav", _wav(4.0), "audio/wav")},
        )
        assert added.status_code == 200, added.text
        manifest = json.loads((chars_dir / info["folder"] / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["emotions"]["gentle"]["text"] == "こんにちは。"
        profiles = {p["id"]: p for p in (await client.get("/api/voice/profiles")).json()["profiles"]}
        assert profiles[info["character_id"]]["ref_audio_path"], "the new clip is what the character speaks with"
        assert profiles[info["character_id"]]["prompt_text"] == "こんにちは。"


@pytest.mark.asyncio
async def test_a_character_without_audio_can_be_shared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = await _bootstrap_app(tmp_path, monkeypatch)
    fields = _base_form_fields(emotions=[{"name": "gentle"}]) | {"text_only": "1"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        created = await client.post("/api/characters/create", data=fields,
                                    files=[("portrait_default", ("default.png", _TINY_PNG, "image/png"))])
        exported = await client.get(f"/api/characters/{created.json()['character_id']}/export")
        assert exported.status_code == 200, exported.text
    fresh_app, _ = await _bootstrap_app(tmp_path / "fresh", monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=fresh_app), base_url=BASE_URL) as client:
        done = await client.post("/api/characters/import?filename=a.zip", content=exported.content,
                                 headers={"Content-Type": "application/zip"})
        assert done.status_code == 200, done.text
        assert [c["name"] for c in done.json()["imported"]] == ["星野 凛"]
