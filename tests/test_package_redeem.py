"""Redeem-code client against a real g2v_dist server and the import API."""

from __future__ import annotations

from contextlib import closing
import errno
import hashlib
import io
import json
import logging
from pathlib import Path
import secrets
import sqlite3
import threading
import zipfile

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database.session import init_db
from galgame2voice.main import create_app
from galgame2voice.services import package_redeem
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.package_redeem import (
    ParsedCode,
    RedeemCodeError,
    _dist_error,
    _net_error,
    parse_redeem_code,
)
from scripts.g2v_dist.g2v_dist import DistRequestHandler, create_server, encode_code, parse_code
from tests.helpers.audio import make_test_wav_bytes


def _package(path: Path, folder: str, name: str) -> None:
    wav_bytes = make_test_wav_bytes(duration_sec=4.0, sample_rate=8000, amplitude=1)
    manifest = {
        "id": folder,
        "name": name,
        "system_prompt": f"你是{name}",
        "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": f"{name}の優しい声。", "lang": "ja"}},
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{folder}/manifest.json", json.dumps(manifest, ensure_ascii=False))
        zf.writestr(f"{folder}/gpt.ckpt", b"x" * 1024)
        zf.writestr(f"{folder}/sovits.pth", b"y" * 1024)
        zf.writestr(f"{folder}/refs/gentle.wav", wav_bytes)
    path.write_bytes(buf.getvalue())


@pytest.fixture()
def dist_env(tmp_path: Path):
    state = tmp_path / "state"
    httpd = create_server(state, host="127.0.0.1", port=0, prefix="/_g2v")
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    try:
        yield {"store": httpd.store, "state": state, "base": f"http://{host}:{port}/_g2v", "tmp": tmp_path}
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


@pytest.fixture()
async def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path / "proj"))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    app = create_app()
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        yield client
    CharacterManager.reset_instance()
    get_settings.cache_clear()


def _publish(env: dict, folder: str, name: str, pkg_id: str, *, downloads: int = 3) -> str:
    path = env["tmp"] / f"{pkg_id}.zip"
    _package(path, folder, name)
    env["store"].add_package(path, package_id=pkg_id)
    code, _cid = env["store"].create_code(server_url=env["base"], packages=[pkg_id], max_downloads=downloads)
    return code


def _download(api: AsyncClient, code: str, package_id: str, overwrite: bool = False):
    return api.post("/api/characters/redeem/download", json={"code": code, "package_id": package_id, "overwrite": overwrite})


def _import_dir() -> Path:
    return get_settings().data_dir / "character_import"


def _installed(folder: str) -> bool:
    return (get_settings().characters_dir / folder / "manifest.json").is_file()


def _no_parts() -> None:
    root = _import_dir()
    assert not root.exists() or list(root.glob("*.part*")) == []


def _download_count(env: dict):
    with closing(sqlite3.connect(env["state"] / "dist.db")) as db:
        return db.execute("SELECT SUM(download_count) FROM downloads").fetchone()[0]


def _count_package_gets(monkeypatch: pytest.MonkeyPatch) -> dict:
    gets = {"n": 0}
    original = DistRequestHandler.do_GET

    def counting_get(self):
        if "/v1/packages/" in (self.path or ""):
            gets["n"] += 1
        return original(self)

    monkeypatch.setattr(DistRequestHandler, "do_GET", counting_get)
    return gets


async def _overwrite_reuses_verified_download(api, env, monkeypatch, folder, name) -> None:
    code = _publish(env, folder, name, "once", downloads=1)
    payload = (env["state"] / "packages" / "once.zip").read_bytes()
    installed = await api.post("/api/characters/import", params={"filename": "once.zip"}, content=payload)
    assert installed.status_code == 200, installed.text
    gets = _count_package_gets(monkeypatch)
    first = await _download(api, code, "once")
    assert first.status_code == 409, first.text
    assert first.json()["code"] == "package_exists"
    second = await _download(api, code, "once", overwrite=True)
    assert second.status_code == 200, second.text
    assert second.json()["imported"][0]["name"] == name
    assert gets["n"] == 1


def test_parse_matches_dist_and_rejects_public_http() -> None:
    secret = secrets.token_bytes(32)
    for url in ("https://example.com/_g2v/", "http://127.0.0.1:9/_g2v", "http://localhost:9/_g2v", "http://[::1]:9/_g2v"):
        code = encode_code(url, secret)
        assert parse_redeem_code(f" \n{code}\r ") == parse_code(code)
    with pytest.raises(RedeemCodeError, match="仅本机回环地址允许 http://"):
        parse_redeem_code(encode_code("http://example.com/_g2v", secret))


async def test_list_download_import_and_revoked_code(api: AsyncClient, dist_env: dict, caplog) -> None:
    code = _publish(dist_env, "alice", "爱丽丝", "alice")
    caplog.set_level(logging.INFO, logger="galgame2voice.services.package_redeem")
    listed = await api.post("/api/characters/redeem/list", json={"code": code})
    assert listed.status_code == 200, listed.text
    pkg = listed.json()["packages"][0]
    assert pkg["id"] == "alice" and pkg["name"] == "爱丽丝" and pkg["remaining"] == 3
    assert pkg["sha256"] == hashlib.sha256((dist_env["state"] / "packages" / "alice.zip").read_bytes()).hexdigest()
    saved = await _download(api, code, "alice")
    assert saved.status_code == 200, saved.text
    assert saved.json()["imported"][0]["name"] == "爱丽丝"
    assert _installed("alice")
    progress = await api.get("/api/characters/redeem/progress")
    assert progress.json() == {"phase": "idle", "done": 0, "total": 0, "name": ""}
    _no_parts()
    assert code not in caplog.text and parse_code(code).code_secret not in caplog.text
    revoked, cid = dist_env["store"].create_code(server_url=dist_env["base"], packages=["alice"], max_downloads=1)
    dist_env["store"].revoke_code(cid)
    denied = await api.post("/api/characters/redeem/list", json={"code": revoked})
    assert denied.status_code == 400 and denied.json()["detail"] == "兑换码无效或已过期"


async def test_sha256_mismatch_deletes_partial_and_imports_nothing(api: AsyncClient, dist_env: dict) -> None:
    code = _publish(dist_env, "badpack", "坏包", "bad")
    stored = dist_env["state"] / "packages" / "bad.zip"
    stored.write_bytes(stored.read_bytes() + b"x")
    denied = await _download(api, code, "bad")
    assert denied.status_code == 502 and denied.json()["detail"] == "下载的文件校验失败，请重试"
    assert not (get_settings().characters_dir / "badpack").exists()
    _no_parts()


async def test_download_resumes_once_with_range(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    code = _publish(dist_env, "resume", "续传", "resume", downloads=1)
    orig, seen = httpx.Response.aiter_bytes, {"n": 0, "ranges": []}

    async def aiter_bytes(self, chunk_size=None):
        if "/v1/packages/" not in str(self.request.url):
            async for chunk in orig(self, chunk_size):
                yield chunk
            return
        seen["n"] += 1
        seen["ranges"].append(self.request.headers.get("range"))
        first = seen["n"] == 1
        async for chunk in orig(self, chunk_size):
            if first:
                yield chunk[:64]
                raise httpx.RemoteProtocolError("drop")
            yield chunk

    monkeypatch.setattr(httpx.Response, "aiter_bytes", aiter_bytes)
    saved = await _download(api, code, "resume")
    assert saved.status_code == 200, saved.text
    assert _installed("resume")
    assert seen["ranges"][0] in (None, "") and seen["ranges"][1] == "bytes=64-"
    _no_parts()


async def test_overwrite_reuses_verified_download(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    await _overwrite_reuses_verified_download(api, dist_env, monkeypatch, "alice", "爱丽丝")
    assert _download_count(dist_env) == 1
    assert _installed("alice")
    _no_parts()


async def test_redeem_copies_when_hardlink_unsupported(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    def no_hardlink(self, target):
        raise OSError("operation not supported")

    monkeypatch.setattr(Path, "hardlink_to", no_hardlink)
    saved = await _download(api, _publish(dist_env, "alice", "爱丽丝", "alice"), "alice")
    assert saved.status_code == 200, saved.text
    assert saved.json()["imported"][0]["name"] == "爱丽丝"
    root = _import_dir()
    assert list(root.glob("*.part")) == [] and list(root.glob("*.import")) == []
    await _overwrite_reuses_verified_download(api, dist_env, monkeypatch, "bob", "鲍勃")
    assert list(root.glob("*.part")) == [] and list(root.glob("*.import")) == []


def test_parse_redeem_code_strips_whitespace_and_zero_width() -> None:
    clean = encode_code("https://example.com/_g2v", secrets.token_bytes(32))
    _, addr, secret = clean.split(".")
    dirty = f"G2\u200bV1.\n{addr[:6]}\u3000{addr[6:]}\u200c\u200d.\r\n {secret[:8]}\u2060\ufeff{secret[8:]}"
    assert parse_redeem_code(dirty) == parse_redeem_code(clean)


async def test_bad_redeem_code_returns_plain_message(api: AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    expected = "兑换码不完整或有误。请把收到的整段兑换码原样粘贴进来（以 G2V1. 开头）。"
    caplog.set_level(logging.INFO, logger="galgame2voice.services.package_redeem")
    bad_code = "G2V1.not_base64!.my-secret-segment"
    resp = await api.post("/api/characters/redeem/list", json={"code": bad_code})
    detail = resp.json()["detail"]
    assert resp.status_code == 400 and detail == expected
    assert not any(term in detail for term in ("地址段", "密钥", "G2V1.<地址>"))
    dl = await _download(api, "bad", "a")
    assert dl.status_code == 400 and dl.json()["detail"] == expected
    assert "兑换码地址段编码无效" in caplog.text
    assert bad_code not in caplog.text and "my-secret-segment" not in caplog.text


def test_redeem_network_errors_return_chinese_guidance_without_raw_exception(caplog: pytest.LogCaptureFixture) -> None:
    parsed = ParsedCode("https://dist.example.com/_g2v", "top-secret-token")
    caplog.set_level(logging.WARNING, logger="galgame2voice.services.package_redeem")
    conn_err = _net_error(
        httpx.ConnectError("[Errno -2] Name or service not known (top-secret-token)"), parsed, "dist.example.com",
    )
    assert conn_err.status_code == 502
    assert conn_err.detail == "无法连接分发服务器，请检查网络连接或确认兑换码无误后重试。"
    assert "top-secret-token" not in caplog.text
    timeout_err = _net_error(httpx.ReadTimeout("timed out"), parsed, "dist.example.com")
    assert timeout_err.status_code == 502
    assert timeout_err.detail == "连接分发服务器超时，请检查网络或代理设置后重试。"
    proto_err = _net_error(httpx.RemoteProtocolError("Server disconnected"), parsed, "dist.example.com")
    assert proto_err.status_code == 502
    assert proto_err.detail == "与分发服务器的连接中断，请检查网络后重试。"


@pytest.mark.parametrize("status,error,expected_status,expected_detail", [
    (403, "invalid or expired code", 400, "兑换码无效或已过期"),
    (503, "Service Unavailable", 502, "分发服务器暂时不可用（HTTP 503），请稍后重试。"),
    (403, "该兑换码已达到下载上限", 400, "该兑换码已达到下载上限"),
])
def test_redeem_dist_error_replaces_english_upstream_errors_with_chinese(status, error, expected_status, expected_detail) -> None:
    err = _dist_error(status, json.dumps({"error": error}).encode("utf-8"))
    assert err.status_code == expected_status
    assert err.detail == expected_detail


async def test_redeem_reuses_verified_download_after_disk_full(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    code, phase, real_open = _publish(dist_env, "alice", "爱丽丝", "once", downloads=1), "save", Path.open

    def fake_open(self, *a, **kw):
        if (phase == "save" and self.suffix == ".part") or (phase == "extract" and "extracted" in self.parts):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", fake_open)
    r0 = await _download(api, code, "once")
    assert r0.status_code == 507 and "磁盘空间不足" in r0.json()["detail"] and "续传" not in r0.json()["detail"]
    _no_parts()
    phase = "extract"
    r1 = await _download(api, code, "once")
    assert r1.status_code == 507 and (_import_dir() / "dl-once.zip.part").is_file()
    phase = "ok"
    monkeypatch.setattr(DistRequestHandler, "do_GET", lambda _self: pytest.fail("should not download again"))
    r2 = await _download(api, code, "once")
    assert r2.status_code == 200 and r2.json()["imported"][0]["name"] == "爱丽丝"
    _no_parts()


async def test_redeem_keeps_verified_download_on_long_path_error(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    code, real_open = _publish(dist_env, "alice", "爱丽丝", "long", downloads=1), Path.open

    def fake_open(self, *a, **kw):
        if "extracted" in self.parts:
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(self))
        return real_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", fake_open)
    res = await _download(api, code, "long")
    assert (_import_dir() / "dl-long.zip.part").is_file()
    assert res.status_code == 409 and "路径太长" in res.json()["detail"]


def _drop_package_reads(monkeypatch: pytest.MonkeyPatch, state: dict) -> None:
    """While state["drop"] is set, every package read stops after 64 bytes."""
    orig = httpx.Response.aiter_bytes

    async def aiter_bytes(self, chunk_size=None):
        if "/v1/packages/" not in str(self.request.url):
            async for chunk in orig(self, chunk_size):
                yield chunk
            return
        state["ranges"].append(self.request.headers.get("range"))
        async for chunk in orig(self, chunk_size):
            if state["drop"]:
                if state.get("take", 64):
                    yield chunk[:64]
                raise httpx.RemoteProtocolError("drop")
            yield chunk

    monkeypatch.setattr(httpx.Response, "aiter_bytes", aiter_bytes)


async def test_dropped_download_resumes_on_retry_without_another_count(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    code = _publish(dist_env, "flaky", "断网", "flaky", downloads=1)
    state = {"drop": True, "ranges": []}
    _drop_package_reads(monkeypatch, state)
    failed = await _download(api, code, "flaky")
    assert failed.status_code == 502, failed.text
    assert state["ranges"] == [None, "bytes=64-", "bytes=128-", "bytes=192-"]
    part = _import_dir() / "dl-flaky.zip.part"
    assert part.is_file() and part.stat().st_size == 256
    other, _ = dist_env["store"].create_code(server_url=dist_env["base"], packages=["flaky"], max_downloads=1)
    assert not (await api.post("/api/characters/redeem/list", json={"code": other})).json()["packages"][0].get("resumable")
    listed = (await api.post("/api/characters/redeem/list", json={"code": code})).json()["packages"]
    assert len(listed) == 1 and listed[0]["id"] == "flaky" and listed[0]["remaining"] == 0 and listed[0]["resumable"]
    state.update(drop=False, ranges=[])
    saved = await _download(api, code, "flaky")
    assert saved.status_code == 200, saved.text
    assert state["ranges"] == ["bytes=256-"], "the retry resumes instead of starting a counted download"
    assert _installed("flaky")
    _no_parts()


@pytest.mark.parametrize("downloads", [1, 3])
async def test_dropped_download_resumes_after_restart(
    api: AsyncClient, dist_env: dict, monkeypatch: pytest.MonkeyPatch, downloads: int
) -> None:
    monkeypatch.setattr(package_redeem, "_KEPT", {})
    monkeypatch.setattr(package_redeem, "_PARTIAL", {})
    code = _publish(dist_env, "flaky", "断网", "flaky", downloads=downloads)
    state = {"drop": True, "ranges": []}
    _drop_package_reads(monkeypatch, state)
    body = {"code": code, "package_id": "flaky", "overwrite": False}
    assert (await api.post("/api/characters/redeem/download", json=body)).status_code == 502
    root = get_settings().data_dir / "character_import"
    assert all(parse_redeem_code(code).code_secret not in p.read_text("utf-8") for p in root.glob("*.json"))

    def restart() -> None:  # closing the program loses what was in memory; the files stay
        package_redeem._PARTIAL.clear()
        package_redeem._KEPT.clear()

    restart()
    listed = (await api.post("/api/characters/redeem/list", json={"code": code})).json()["packages"]
    assert [(p["id"], p["remaining"], p.get("resumable")) for p in listed] == [("flaky", downloads - 1, True)]
    restart()
    state.update(drop=False, ranges=[])
    saved = await api.post("/api/characters/redeem/download", json=body)
    assert saved.status_code == 200, saved.text
    assert state["ranges"] == ["bytes=256-"], "the retry after a restart resumes instead of spending another download"
    _no_parts()


async def test_list_during_resumed_download_does_not_leak_partial_files(
    api: AsyncClient, dist_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(package_redeem, "_KEPT", {})
    monkeypatch.setattr(package_redeem, "_PARTIAL", {})
    code = _publish(dist_env, "flaky", "断网", "flaky", downloads=1)
    orig, state = httpx.Response.aiter_bytes, {"drop": True, "listed": False}

    async def aiter_bytes(self, chunk_size=None):
        if "/v1/packages/" not in str(self.request.url):
            async for chunk in orig(self, chunk_size):
                yield chunk
            return
        async for chunk in orig(self, chunk_size):
            if state["drop"]:
                yield chunk[:64]
                raise httpx.RemoteProtocolError("drop")
            if not state["listed"]:
                state["listed"] = True
                assert (await api.post("/api/characters/redeem/list", json={"code": code})).status_code == 200
            yield chunk

    monkeypatch.setattr(httpx.Response, "aiter_bytes", aiter_bytes)
    body = {"code": code, "package_id": "flaky", "overwrite": False}
    assert (await api.post("/api/characters/redeem/download", json=body)).status_code == 502
    package_redeem._PARTIAL.clear()
    package_redeem._KEPT.clear()
    state["drop"] = False
    saved = await api.post("/api/characters/redeem/download", json=body)
    assert saved.status_code == 200, saved.text
    assert state["listed"]
    assert "flaky" not in package_redeem._PARTIAL
    _no_parts()
    package_redeem._PARTIAL.clear()
    package_redeem._KEPT.clear()
    assert (await api.post("/api/characters/redeem/list", json={"code": code})).json()["packages"] == []


async def test_other_code_denied_after_restart_keeps_saved_partial(
    api: AsyncClient, dist_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(package_redeem, "_KEPT", {})
    monkeypatch.setattr(package_redeem, "_PARTIAL", {})
    code = _publish(dist_env, "flaky", "断网", "flaky", downloads=1)
    other = _publish(dist_env, "other", "其他", "other", downloads=1)
    state = {"drop": True, "ranges": []}
    _drop_package_reads(monkeypatch, state)
    body = {"code": code, "package_id": "flaky", "overwrite": False}
    assert (await api.post("/api/characters/redeem/download", json=body)).status_code == 502
    package_redeem._PARTIAL.clear()
    package_redeem._KEPT.clear()
    denied = await api.post("/api/characters/redeem/download", json={"code": other, "package_id": "flaky"})
    assert denied.status_code == 400
    state.update(drop=False, ranges=[])
    saved = await api.post("/api/characters/redeem/download", json=body)
    assert saved.status_code == 200, saved.text
    assert state["ranges"] == ["bytes=256-"]
    _no_parts()


async def test_dropped_download_starts_over_when_the_server_refuses_to_resume(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    code = _publish(dist_env, "stale", "过期", "stale", downloads=2)
    state = {"drop": True, "ranges": []}
    _drop_package_reads(monkeypatch, state)
    assert (await _download(api, code, "stale")).status_code == 502
    assert (_import_dir() / "dl-stale.zip.part").stat().st_size == 256
    real_clock = dist_env["store"]._clock
    monkeypatch.setattr(dist_env["store"], "_clock", lambda: real_clock() + 2 * 86400)
    seen, orig_get = [], DistRequestHandler.do_GET
    monkeypatch.setattr(DistRequestHandler, "do_GET", lambda s: (seen.append(s.headers.get("Range")), orig_get(s))[1])
    state.update(drop=False, ranges=[])
    saved = await _download(api, code, "stale")
    assert saved.status_code == 200, saved.text
    assert seen == ["bytes=256-", None], "a refused resume starts a fresh download"
    _no_parts()


async def test_resume_keeps_partial_on_transient_503_and_429(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    code, state = _publish(dist_env, "blip", "波动", "blip", downloads=1), {"drop": True, "ranges": []}
    _drop_package_reads(monkeypatch, state)
    assert (await _download(api, code, "blip")).status_code == 502
    part, reply, seen, orig_get = _import_dir() / "dl-blip.zip.part", [503, 429], [], DistRequestHandler.do_GET

    def flaky_get(self):
        seen.append(self.headers.get("Range"))
        return self._send_json(reply.pop(0), {"error": "busy"}) if reply else orig_get(self)

    monkeypatch.setattr(DistRequestHandler, "do_GET", flaky_get)
    state["drop"] = False
    for expected in (502, 400, 200):
        assert (await _download(api, code, "blip")).status_code == expected
        assert expected == 200 or (part.is_file() and part.stat().st_size == 256)
    assert seen == ["bytes=256-"] * 3 and _no_parts() is None


async def test_drop_before_first_byte_does_not_keep_zero_byte_partial(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    code = _publish(dist_env, "zero", "零字节", "zero", downloads=2)
    _drop_package_reads(monkeypatch, {"drop": True, "ranges": [], "take": 0})
    assert (await _download(api, code, "zero")).status_code == 502
    _no_parts()


async def test_same_display_name_keeps_zip_and_overwrite_replaces_other_folder(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    monkeypatch.setattr(package_redeem, "_KEPT", {})
    monkeypatch.setattr(package_redeem, "_PARTIAL", {})
    code = _publish(dist_env, "alice-new", "爱丽丝", "alice-new", downloads=1)
    old = dist_env["tmp"] / "alice-old.zip"
    _package(old, "alice-old", "爱丽丝")
    assert (await api.post("/api/characters/import", params={"filename": "alice-old.zip"}, content=old.read_bytes())).status_code == 200
    clash = await _download(api, code, "alice-new")
    assert clash.status_code == 409 and clash.json()["names"] == ["alice-old"]
    package_redeem._KEPT.clear()  # the player restarts the program before confirming the overwrite
    listed = (await api.post("/api/characters/redeem/list", json={"code": code})).json()["packages"]
    other, _ = dist_env["store"].create_code(server_url=dist_env["base"], packages=["bob"], max_downloads=1)
    others = (await api.post("/api/characters/redeem/list", json={"code": other})).json()["packages"]
    assert [i["name"] for i in listed if i["id"] == "alice-new"] == ["爱丽丝"]
    assert [i["id"] for i in others if i["id"] == "alice-new"] == []
    done = await _download(api, code, "alice-new", overwrite=True)
    assert done.status_code == 200 and not (get_settings().characters_dir / "alice-old").exists()
    assert list((get_settings().data_dir / "replaced_characters").glob("alice-old-*"))
    voice = next(p for p in (await api.get("/api/voice/profiles")).json()["profiles"] if p["name"] == "爱丽丝")
    assert "alice-new/" in voice["ref_audio_path"].replace("\\", "/")
    assert _download_count(dist_env) == 1


async def test_next_download_keeps_verified_and_partial_archives(api: AsyncClient, dist_env: dict, monkeypatch) -> None:
    monkeypatch.setattr(package_redeem, "_KEPT", {})
    monkeypatch.setattr(package_redeem, "_PARTIAL", {})
    alice, bob, carol = (_publish(dist_env, pid, name, pid, downloads=1)
                         for pid, name in (("alice", "爱丽丝"), ("bob", "鲍勃"), ("carol", "卡罗尔")))
    state = {"drop": False, "ranges": []}
    _drop_package_reads(monkeypatch, state)
    raw_alice = (dist_env["state"] / "packages" / "alice.zip").read_bytes()
    assert (await api.post("/api/characters/import", params={"filename": "alice.zip"}, content=raw_alice)).status_code == 200
    assert (await _download(api, alice, "alice")).status_code == 409
    state["drop"] = True
    assert (await _download(api, carol, "carol")).status_code == 502
    state["drop"] = False
    assert (await _download(api, bob, "bob")).status_code == 200
    assert (await _download(api, alice, "alice", True)).status_code == 200
    assert (await _download(api, carol, "carol")).status_code == 200
    with closing(sqlite3.connect(dist_env["state"] / "dist.db")) as db:
        assert dict(db.execute("SELECT package_id, download_count FROM downloads")) == {"alice": 1, "bob": 1, "carol": 1}


@pytest.mark.parametrize("held_name", ["dl-held.zip.part", "dl-held.zip.import"])
async def test_redeem_succeeds_when_antivirus_holds_the_download(
    api: AsyncClient, dist_env: dict, monkeypatch: pytest.MonkeyPatch, held_name: str
) -> None:
    from galgame2voice.services import character_package_import as cpi
    from tests.test_character_package_import import SharingViolation

    code = _publish(dist_env, "alice", "爱丽丝", "held", downloads=1)
    monkeypatch.setattr(cpi, "TEMP_FILE_DELETE_WAIT_SECONDS", 0.2, raising=False)
    real_unlink = Path.unlink

    def unlink(self, missing_ok=False):
        if self.name == held_name and self.exists():
            raise SharingViolation(self)
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    res = await api.post("/api/characters/redeem/download", json={"code": code, "package_id": "held"})
    assert res.status_code == 200, res.text
    assert res.json()["imported"][0]["name"] == "爱丽丝"
    assert (get_settings().characters_dir / "alice" / "manifest.json").is_file()


async def test_redeem_next_package_succeeds_when_previous_part_stays_locked(
    api: AsyncClient, dist_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from galgame2voice.services import character_package_import as cpi
    from tests.test_character_package_import import SharingViolation

    first = _publish(dist_env, "alice", "爱丽丝", "held", downloads=1)
    second = _publish(dist_env, "bob", "鲍勃", "next", downloads=1)
    monkeypatch.setattr(cpi, "TEMP_FILE_DELETE_WAIT_SECONDS", 0.2, raising=False)
    real_unlink = Path.unlink

    def unlink(self, missing_ok=False):
        if self.name == "dl-held.zip.part" and self.exists():
            raise SharingViolation(self)
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    r1 = await api.post("/api/characters/redeem/download", json={"code": first, "package_id": "held"})
    assert r1.status_code == 200, r1.text
    r2 = await api.post("/api/characters/redeem/download", json={"code": second, "package_id": "next"})
    assert r2.status_code == 200, r2.text
    assert (get_settings().characters_dir / "bob" / "manifest.json").is_file()


async def test_redeem_overwrite_confirm_succeeds_when_import_link_stays_locked(
    api: AsyncClient, dist_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from galgame2voice.services import character_package_import as cpi
    from tests.test_character_package_import import SharingViolation

    code = _publish(dist_env, "alice", "爱丽丝", "held", downloads=1)
    raw = (dist_env["state"] / "packages" / "held.zip").read_bytes()
    assert (await api.post("/api/characters/import", params={"filename": "alice.zip"}, content=raw)).status_code == 200

    monkeypatch.setattr(cpi, "TEMP_FILE_DELETE_WAIT_SECONDS", 0.2, raising=False)
    real_unlink = Path.unlink

    def unlink(self, missing_ok=False):
        if self.name == "dl-held.zip.import" and self.exists():
            raise SharingViolation(self)
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    clash = await api.post("/api/characters/redeem/download", json={"code": code, "package_id": "held", "overwrite": False})
    assert clash.status_code == 409, clash.text
    confirmed = await api.post("/api/characters/redeem/download", json={"code": code, "package_id": "held", "overwrite": True})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["imported"][0]["name"] == "爱丽丝"
    with closing(sqlite3.connect(dist_env["state"] / "dist.db")) as db:
        assert db.execute("SELECT download_count FROM downloads WHERE package_id = 'held'").fetchone()[0] == 1


async def test_redeem_save_disk_full_not_masked_when_part_is_locked(
    api: AsyncClient, dist_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from galgame2voice.services import character_package_import as cpi
    from tests.test_character_package_import import SharingViolation

    code = _publish(dist_env, "alice", "爱丽丝", "full", downloads=1)
    monkeypatch.setattr(cpi, "TEMP_FILE_DELETE_WAIT_SECONDS", 0.2, raising=False)
    real_open, real_unlink = Path.open, Path.unlink

    class _FullWriter:
        def __init__(self, inner):
            self._inner = inner

        def write(self, _chunk):
            raise OSError(errno.ENOSPC, "No space left on device")

        def close(self):
            self._inner.close()

        @property
        def closed(self):
            return self._inner.closed

    def fake_open(self, mode="r", *a, **kw):
        fh = real_open(self, mode, *a, **kw)
        if self.name == "dl-full.zip.part" and "w" in mode:
            return _FullWriter(fh)
        return fh

    def unlink(self, missing_ok=False):
        if self.name == "dl-full.zip.part" and self.exists():
            raise SharingViolation(self)
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "open", fake_open)
    monkeypatch.setattr(Path, "unlink", unlink)
    res = await api.post("/api/characters/redeem/download", json={"code": code, "package_id": "full"})
    assert res.status_code == 507, res.text
    assert "磁盘空间不足" in res.json()["detail"]
