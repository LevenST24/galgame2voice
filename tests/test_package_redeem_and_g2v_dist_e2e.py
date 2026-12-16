"""End-to-end integration tests for package_redeem and g2v_dist."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
import zipfile

from fastapi import HTTPException
import pytest

from galgame2voice.services import package_redeem

_DIST_DIR = Path(__file__).resolve().parents[1] / "scripts" / "g2v_dist"
if str(_DIST_DIR) not in sys.path:
    sys.path.insert(0, str(_DIST_DIR))

import g2v_dist  # noqa: E402


def _make_package_zip(path: Path, name: str = "TestChar") -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"name": name, "version": "1.0"}))
        zf.writestr("voice/hello.txt", "hello")
    return path


@contextlib.contextmanager
def _running_dist_server(state_dir: Path, *, prefix: str = "/_g2v"):
    srv = g2v_dist.create_server(host="127.0.0.1", port=0, prefix=prefix, state_dir=state_dir)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = srv.server_address[:2]
        yield srv, f"http://{host}:{port}{prefix}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_e2e_mint_list_download_and_sqlite_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "app_data"
    data_dir.mkdir()
    monkeypatch.setattr(package_redeem, "get_settings", lambda: SimpleNamespace(data_dir=data_dir))
    package_redeem._KEPT.clear()
    package_redeem._PARTIAL.clear()

    imported: list[tuple[Path, str]] = []

    async def _fake_import(_request, file_path: Path, *, filename: str, overwrite: bool = False, same_name: str = ""):
        imported.append((Path(file_path), filename))
        return {"status": "ok", "filename": filename}

    monkeypatch.setattr(package_redeem, "import_character_archive_file", _fake_import)

    pkg_zip = _make_package_zip(tmp_path / "heroine.zip", name="Heroine")
    with _running_dist_server(tmp_path / "dist") as (srv, base_url):
        meta = srv.store.add_package(pkg_zip, package_id="heroine")
        code, code_id = srv.store.create_code(server_url=base_url, packages=["heroine"], max_downloads=2)

        with contextlib.closing(sqlite3.connect(srv.store.db_path)) as conn:
            row = conn.execute("SELECT code_id, max_downloads, revoked FROM codes WHERE code_id = ?", (code_id,)).fetchone()
            assert row == (code_id, 2, 0)

        parsed = package_redeem.parse_redeem_code(code)
        pkgs = await package_redeem._packages(parsed)
        assert len(pkgs) == 1
        assert pkgs[0]["id"] == "heroine"
        assert pkgs[0]["sha256"] == meta["sha256"]
        assert pkgs[0]["remaining"] == 2

        res = await package_redeem.redeem_download(SimpleNamespace(), code=code, package_id="heroine")
        assert res["status"] == "ok"
        assert len(imported) == 1

        with contextlib.closing(sqlite3.connect(srv.store.db_path)) as conn:
            dl = conn.execute(
                "SELECT download_count FROM downloads WHERE code_id = ? AND package_id = ?",
                (code_id, "heroine"),
            ).fetchone()
            assert dl == (1,)


@pytest.mark.asyncio
async def test_e2e_checksum_mismatch_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "app_data"
    data_dir.mkdir()
    monkeypatch.setattr(package_redeem, "get_settings", lambda: SimpleNamespace(data_dir=data_dir))
    package_redeem._KEPT.clear()
    package_redeem._PARTIAL.clear()

    pkg_zip = _make_package_zip(tmp_path / "badpkg.zip", name="BadPkg")
    with _running_dist_server(tmp_path / "dist") as (srv, base_url):
        srv.store.add_package(pkg_zip, package_id="badpkg")
        code, _ = srv.store.create_code(server_url=base_url, packages=["badpkg"], max_downloads=2)

        # Tamper with the stored zip on the distribution server without updating its metadata sha256.
        stored_zip = srv.store.packages_dir / "badpkg.zip"
        stored_zip.write_bytes(stored_zip.read_bytes() + b"corrupted")

        with pytest.raises(HTTPException) as exc_info:
            await package_redeem.redeem_download(SimpleNamespace(), code=code, package_id="badpkg")
        assert exc_info.value.status_code in (400, 502)


def test_ssrf_guard_and_tampered_code_rejected() -> None:
    secret_b64 = base64.urlsafe_b64encode(b"a" * 32).rstrip(b"=").decode("ascii")

    # Non-loopback http:// must be rejected by SSRF/transport guard.
    bad_url_b64 = base64.urlsafe_b64encode(b"http://169.254.169.254/_g2v").rstrip(b"=").decode("ascii")
    with pytest.raises(package_redeem.RedeemCodeError):
        package_redeem.parse_redeem_code(f"G2V1.{bad_url_b64}.{secret_b64}")

    # Public https:// and loopback http:// are allowed.
    https_b64 = base64.urlsafe_b64encode(b"https://dist.example.com/_g2v").rstrip(b"=").decode("ascii")
    assert package_redeem.parse_redeem_code(f"G2V1.{https_b64}.{secret_b64}").server_url == "https://dist.example.com/_g2v"

    loop_b64 = base64.urlsafe_b64encode(b"http://127.0.0.1:8765/_g2v").rstrip(b"=").decode("ascii")
    assert package_redeem.parse_redeem_code(f"G2V1.{loop_b64}.{secret_b64}").server_url == "http://127.0.0.1:8765/_g2v"

    # Tampered/wrong-length secret rejected.
    short_secret = base64.urlsafe_b64encode(b"short").rstrip(b"=").decode("ascii")
    with pytest.raises(package_redeem.RedeemCodeError):
        package_redeem.parse_redeem_code(f"G2V1.{loop_b64}.{short_secret}")

    # Verify sha256 helper consistency.
    assert len(hashlib.sha256(b"a" * 32).hexdigest()) == 64
