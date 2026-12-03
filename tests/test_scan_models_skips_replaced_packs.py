"""The custom-voice picker must not offer files from a replaced character pack's backup.

Overwriting a pack moves the old folder to data/replaced_characters, and the next
overwrite deletes that backup. A voice built on weights from it lost its files then.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from galgame2voice.config import get_settings
from galgame2voice.routers import voice
from tests.test_character_voice_catalog import _app_http, _init_isolated_env, _install_character_package


@pytest.mark.asyncio
async def test_picker_skips_replaced_pack_backups(tmp_path: Path, isolate_test_database, monkeypatch):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    live = _install_character_package(tmp_path, "ann", "Ann")
    backup = get_settings().data_dir / "replaced_characters" / "ann-20261201-120000"
    backup.mkdir(parents=True)
    for name in ("old.ckpt", "old.pth", "old.wav"):
        (backup / name).write_bytes(b"x")
    monkeypatch.setattr(voice, "_scan_cache", {})
    monkeypatch.setattr(voice, "_discover_gpt_sovits_roots", lambda: [])

    async with _app_http() as http:
        res = await http.get("/api/voice/scan-models")
    assert res.status_code == 200, res.text
    scanned = res.json()

    paths = [Path(x["path"]) for kind in ("gpt_weights", "sovits_weights", "audio_files") for x in scanned[kind]]
    assert not [p for p in paths if p.is_relative_to(backup.parent)]
    assert {live / "gpt.ckpt", live / "sovits.pth", live / "gentle.wav"} <= {p for p in paths}
