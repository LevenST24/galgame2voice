"""Two packages with different ids but the same display name are reported after a scan."""

import io
import zipfile

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database.session import init_db
from test_character_package_import import _make_package_bytes, _setup_app


@pytest.mark.asyncio
async def test_scan_warns_when_two_packages_share_a_display_name(tmp_path, monkeypatch):
    _root, app = _setup_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        await init_db()
        res = await client.post(
            "/api/characters/import",
            params={"filename": "nanami_a.zip"},
            content=_make_package_bytes("zip", "work_a_nanami", "七海"),
        )
        assert res.status_code == 200, res.text
        assert not res.json().get("catalog_warning")

        # The player unzips another work's 七海 into characters/ and presses 扫描.
        with zipfile.ZipFile(io.BytesIO(_make_package_bytes("zip", "work_b_nanami", "七海"))) as zf:
            zf.extractall(tmp_path / "characters" / "nanami_b")
        rescan = await client.post("/api/characters/rescan")

        assert rescan.status_code == 200, rescan.text
        expected = (
            "角色包「nanami_a」「nanami_b」的角色名都是「七海」，请修改其中一个 manifest.json 中的 name，"
            "然后到「设置中心 → 角色与会话」点「扫描」。"
        )
        assert rescan.json()["catalog_warning"] == expected
        profiles = (await client.get("/api/voice/profiles")).json()
        assert profiles["catalog_warning"] == expected
