"""Windows zips store GBK names without the UTF-8 flag; some GBK names (微笑, 笑, 怒) are also valid UTF-8 bytes."""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from galgame2voice.services.character_package_import import extract_archive_safely


def _legacy_zip(entries: dict[str, bytes], enc: str) -> bytes:
    """A zip whose names are stored in `enc` with the UTF-8 flag clear, as Explorer / 360压缩 write them."""
    buf = io.BytesIO()
    swaps = []
    with zipfile.ZipFile(buf, "w") as zf:
        for i, (name, data) in enumerate(entries.items()):
            raw = name.encode(enc)
            placeholder = (f"{i:02d}" + "q" * len(raw))[: len(raw)]
            swaps.append((placeholder.encode(), raw))
            zf.writestr(placeholder, data)
    blob = buf.getvalue()
    for placeholder, raw in swaps:
        blob = blob.replace(placeholder, raw)
    return blob


def _manifest(*audios: str) -> bytes:
    return json.dumps({
        "id": "yuzu", "name": "柚子",
        "emotions": {f"e{i}": {"audio": a, "text": "声。", "lang": "zh"} for i, a in enumerate(audios)},
    }, ensure_ascii=False).encode()


@pytest.mark.parametrize("audios", [
    ("refs/微笑.wav",),                      # every non-ASCII name happens to be valid UTF-8
    ("refs/温柔语气.wav", "refs/微笑.wav"),  # mixed: the archive is clearly GBK
    ("refs/温柔语气.wav", "refs/笑.wav"),
])
def test_gbk_names_that_are_also_valid_utf8_keep_their_chinese_name(tmp_path, audios):
    entries = {"yuzu/manifest.json": _manifest(*audios), **{f"yuzu/{a}": b"RIFF" for a in audios}}
    # Precondition: at least one GBK file name really is valid UTF-8 too.
    assert any(_valid_utf8(a.encode("gbk")) for a in audios)
    archive = tmp_path / "a.zip"
    archive.write_bytes(_legacy_zip(entries, "gbk"))
    with zipfile.ZipFile(archive) as zf:
        assert all(not info.flag_bits & 0x800 for info in zf.infolist())
    out = tmp_path / "out"
    extract_archive_safely(archive, "zip", out)
    names = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert names == sorted(entries)


def _valid_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


from tests.test_character_package_import import _wav_bytes, env  # noqa: E402,F401


async def test_windows_zip_with_a_smile_clip_imports(env):  # noqa: F811
    """A pack zipped by Explorer on Chinese Windows whose reference clip is 微笑.wav."""
    audio = "refs/微笑.wav"
    manifest = {
        "id": "yuzu", "name": "柚子", "system_prompt": "你是柚子",
        "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": audio, "text": "温柔的声音。", "lang": "zh"}},
    }
    blob = _legacy_zip({
        "yuzu/manifest.json": json.dumps(manifest, ensure_ascii=False).encode(),
        f"yuzu/{audio}": _wav_bytes(), "yuzu/gpt.ckpt": b"x" * 1024, "yuzu/sovits.pth": b"y" * 1024,
    }, "gbk")
    response = await env.post(blob, "yuzu.zip")
    assert response.status_code == 200, response.text
    assert (env.root / "characters" / "yuzu" / audio).is_file()
