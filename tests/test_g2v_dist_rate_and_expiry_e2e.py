"""End-to-end tests for g2v_dist rate limiting, expiry, revocation, and download limits."""

from __future__ import annotations

import base64
import contextlib
import json
from pathlib import Path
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


def _make_package_zip(path: Path, name: str = "RateChar") -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"name": name, "version": "1.0"}))
        zf.writestr("voice/line.txt", "line")
    return path


@contextlib.contextmanager
def _running_dist_server(state_dir: Path, *, clock):
    srv = g2v_dist.create_server(host="127.0.0.1", port=0, prefix="/_g2v", state_dir=state_dir, clock=clock)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = srv.server_address[:2]
        yield srv, f"http://{host}:{port}/_g2v"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_e2e_code_expiry_and_revocation(tmp_path: Path) -> None:
    now = [1_700_000_000.0]
    pkg_zip = _make_package_zip(tmp_path / "pkg.zip")
    with _running_dist_server(tmp_path / "dist", clock=lambda: now[0]) as (srv, base_url):
        srv.store.add_package(pkg_zip, package_id="pkg")
        exp_code, _ = srv.store.create_code(server_url=base_url, packages=["pkg"], expires_days=1.0)
        rev_code, rev_id = srv.store.create_code(server_url=base_url, packages=["pkg"], expires_days=30.0)

        # Valid before expiry.
        assert len(await package_redeem._packages(package_redeem.parse_redeem_code(exp_code))) == 1

        # Advance past 1 day -> expired.
        now[0] += 86401.0
        with pytest.raises(HTTPException) as exc_info:
            await package_redeem._packages(package_redeem.parse_redeem_code(exp_code))
        assert exc_info.value.status_code == 400

        # Revoke active code -> rejected.
        srv.store.revoke_code(rev_id)
        with pytest.raises(HTTPException) as exc_info:
            await package_redeem._packages(package_redeem.parse_redeem_code(rev_code))
        assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_e2e_max_downloads_exhausted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1_700_000_000.0]
    data_dir = tmp_path / "app_data"
    data_dir.mkdir()
    monkeypatch.setattr(package_redeem, "get_settings", lambda: SimpleNamespace(data_dir=data_dir))
    package_redeem._KEPT.clear()
    package_redeem._PARTIAL.clear()

    async def _fake_import(_request, _file_path: Path, *, filename: str, overwrite: bool = False, same_name: str = ""):
        return {"status": "ok", "filename": filename}

    monkeypatch.setattr(package_redeem, "import_character_archive_file", _fake_import)

    pkg_zip = _make_package_zip(tmp_path / "once.zip")
    with _running_dist_server(tmp_path / "dist", clock=lambda: now[0]) as (srv, base_url):
        srv.store.add_package(pkg_zip, package_id="once")
        code, _ = srv.store.create_code(server_url=base_url, packages=["once"], max_downloads=1)

        res = await package_redeem.redeem_download(SimpleNamespace(), code=code, package_id="once")
        assert res["status"] == "ok"

        with pytest.raises(HTTPException) as exc_info:
            await package_redeem.redeem_download(SimpleNamespace(), code=code, package_id="once")
        assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_e2e_rate_limit_blocks_and_recovers(tmp_path: Path) -> None:
    now = [1_700_000_000.0]
    pkg_zip = _make_package_zip(tmp_path / "rl.zip")
    with _running_dist_server(tmp_path / "dist", clock=lambda: now[0]) as (srv, base_url):
        srv.store.add_package(pkg_zip, package_id="rl")
        valid_code, _ = srv.store.create_code(server_url=base_url, packages=["rl"])
        wrong_secret = base64.urlsafe_b64encode(b"z" * 32).rstrip(b"=").decode("ascii")
        url_b64 = base64.urlsafe_b64encode(base_url.encode("utf-8")).rstrip(b"=").decode("ascii")
        bad_parsed = package_redeem.parse_redeem_code(f"G2V1.{url_b64}.{wrong_secret}")

        # 11 failed attempts trigger rate limit (429 -> mapped to HTTPException 400).
        for _ in range(11):
            with pytest.raises(HTTPException) as exc_info:
                await package_redeem._packages(bad_parsed)
            assert exc_info.value.status_code == 400

        # Even valid code is blocked while rate-limited.
        with pytest.raises(HTTPException) as exc_info:
            await package_redeem._packages(package_redeem.parse_redeem_code(valid_code))
        assert exc_info.value.status_code == 400

        # Advance past 1-hour block window -> valid code succeeds again.
        now[0] += 3601.0
        pkgs = await package_redeem._packages(package_redeem.parse_redeem_code(valid_code))
        assert len(pkgs) == 1
