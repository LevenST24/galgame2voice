"""Redeem codes against a real distribution server: list, download, resume, reuse, and what the player is told."""

from __future__ import annotations

from contextlib import closing
import errno
import json
import logging
from pathlib import Path
import secrets
import sqlite3
import threading
from types import SimpleNamespace

import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.services import character_package_import as cpi, package_redeem
from galgame2voice.services.package_redeem import ParsedCode, RedeemCodeError, parse_redeem_code
from scripts.g2v_dist.g2v_dist import DistRequestHandler, create_server, encode_code, parse_code
from tests.test_character_package_import import GPT, _make_package_bytes, _manifest_of, env  # noqa: F401
from tests.test_character_package_refusals import hold_files


@pytest.fixture()
def shop(tmp_path, monkeypatch, env):  # noqa: F811
    """The app of `env` plus a distribution server whose package downloads the test can cut off after 64 bytes."""
    httpd = create_server(tmp_path / "state", host="127.0.0.1", port=0, prefix="/_g2v")
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}/_g2v"
    monkeypatch.setattr(package_redeem, "_KEPT", {})
    monkeypatch.setattr(package_redeem, "_PARTIAL", {})
    net = SimpleNamespace(cut_after=None, ranges=[], replies=[])
    real_get, real_bytes = DistRequestHandler.do_GET, httpx.Response.aiter_bytes

    def do_get(self):
        if "/v1/packages/" in self.path:
            net.ranges.append(self.headers.get("Range"))
            if net.replies:
                return self._send_json(net.replies.pop(0), {"error": "busy"})
        return real_get(self)

    async def aiter_bytes(self, chunk_size=None):
        async for chunk in real_bytes(self, chunk_size):
            if net.cut_after is not None and "/v1/packages/" in str(self.request.url):
                if net.cut_after:
                    yield chunk[: net.cut_after]
                raise httpx.RemoteProtocolError("drop")
            yield chunk

    monkeypatch.setattr(DistRequestHandler, "do_GET", do_get)
    monkeypatch.setattr(httpx.Response, "aiter_bytes", aiter_bytes)

    def publish(pkg_id: str, name: str, downloads: int = 1) -> str:
        path = tmp_path / f"{pkg_id}.zip"
        path.write_bytes(_make_package_bytes("zip", pkg_id, name, prefix=f"{pkg_id}/"))
        httpd.store.add_package(path, package_id=pkg_id)
        return httpd.store.create_code(server_url=base, packages=[pkg_id], max_downloads=downloads)[0]

    def download(code: str, pkg_id: str, **body):
        payload = {"code": code, "package_id": pkg_id, **body}
        return env.client.post("/api/characters/redeem/download", json=payload)

    def list_(code: str):
        return env.client.post("/api/characters/redeem/list", json={"code": code})

    def counts() -> dict[str, int]:
        with closing(sqlite3.connect(tmp_path / "state" / "dist.db")) as db:
            return dict(db.execute("SELECT package_id, SUM(download_count) FROM downloads GROUP BY package_id"))

    def restart() -> None:  # closing the program loses what was in memory; the files stay
        package_redeem._PARTIAL.clear()
        package_redeem._KEPT.clear()

    temp = get_settings().data_dir / "character_import"
    yield SimpleNamespace(
        store=httpd.store, state=tmp_path / "state", base=base, net=net, publish=publish, download=download, list=list_,
        counts=counts, restart=restart, part=lambda pkg_id: temp / f"dl-{pkg_id}.zip.part",
        leftovers=lambda: sorted(p.name for p in temp.glob("*")) if temp.exists() else [],
    )
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=3)


async def test_code_lists_and_installs_the_package_without_logging_the_code(shop, env, caplog):  # noqa: F811
    code = shop.publish("alice", "爱丽丝", downloads=3)
    caplog.set_level(logging.INFO, logger="galgame2voice.services.package_redeem")
    (listed,) = (await shop.list(f" {code[:20]}\u200b\n{code[20:]}\r ")).json()["packages"]  # as chat apps paste it
    assert (listed["id"], listed["name"], listed["remaining"]) == ("alice", "爱丽丝", 3)
    saved = await shop.download(code, "alice")
    assert saved.status_code == 200 and saved.json()["imported"][0]["name"] == "爱丽丝"
    assert _manifest_of(env.chars / "alice")["name"] == "爱丽丝" and shop.leftovers() == []
    progress = (await env.client.get("/api/characters/redeem/progress")).json()
    assert progress == {"phase": "idle", "done": 0, "total": 0, "name": ""}
    assert code not in caplog.text and parse_code(code).code_secret not in caplog.text
    revoked, code_id = shop.store.create_code(server_url=shop.base, packages=["alice"], max_downloads=1)
    shop.store.revoke_code(code_id)
    denied = await shop.list(revoked)
    assert denied.status_code == 400 and denied.json()["detail"] == "兑换码无效或已过期"
    assert (await shop.download(code, "../x")).status_code == 400


async def test_bad_codes_say_to_paste_the_whole_code(shop, caplog):
    secret = secrets.token_bytes(32)
    for url in ("https://example.com/_g2v/", "http://127.0.0.1:9/_g2v", "http://localhost:9", "http://[::1]:9"):
        assert parse_redeem_code(encode_code(url, secret)) == parse_code(encode_code(url, secret))
    with pytest.raises(RedeemCodeError, match="必须使用 https"):  # a code must not send its secret in the clear
        parse_redeem_code(encode_code("http://example.com/_g2v", secret))
    good = encode_code("https://example.com/_g2v", secret)
    for bad in ("bad", "G2V1.not_base64!.my-secret-segment", good[:-5], good.replace("G2V1", "G2V2")):
        for res in (await shop.list(bad), await shop.download(bad, "a")):
            assert res.status_code == 400
            assert res.json()["detail"] == "兑换码不完整或有误。请把收到的整段兑换码原样粘贴进来（以 G2V1. 开头）。"
    assert "my-secret-segment" not in caplog.text


def test_server_and_network_errors_are_explained_in_chinese(caplog):
    parsed = ParsedCode("https://dist.example.com/_g2v", "top-secret-token")
    for exc, expected in (
        (httpx.ConnectError("Name or service not known (top-secret-token)"), "无法连接分发服务器"),
        (httpx.ReadTimeout("timed out"), "连接分发服务器超时"),
        (httpx.RemoteProtocolError("Server disconnected"), "连接中断"),
    ):
        error = package_redeem._net_error(exc, parsed, "dist.example.com")
        assert error.status_code == 502 and expected in error.detail
    assert "top-secret-token" not in caplog.text
    for status, message, code, expected in (
        (403, "invalid or expired code", 400, "兑换码无效或已过期"),
        (403, "该兑换码已达到下载上限", 400, "该兑换码已达到下载上限"),
        (413, "too large", 413, "角色包文件过大"),
        (503, "Service Unavailable", 502, "分发服务器暂时不可用（HTTP 503），请稍后重试。"),
    ):
        error = package_redeem._dist_error(status, json.dumps({"error": message}).encode())
        assert error.status_code == code and expected in error.detail


async def test_tampered_download_is_not_installed(shop, env):  # noqa: F811
    code = shop.publish("bad", "坏包")
    stored = shop.state / "packages" / "bad.zip"
    stored.write_bytes(stored.read_bytes() + b"x")
    denied = await shop.download(code, "bad")
    assert denied.status_code == 502 and denied.json()["detail"] == "下载的文件校验失败，请重试"
    assert not env.chars.exists() and shop.leftovers() == []


@pytest.mark.parametrize("hardlinks", [True, False])
async def test_confirming_an_overwrite_does_not_download_again(shop, env, monkeypatch, hardlinks):  # noqa: F811
    """The character is installed in another folder under the same name; the player restarts before confirming."""
    if not hardlinks:
        monkeypatch.setattr(Path, "hardlink_to", lambda *_a: (_ for _ in ()).throw(OSError("not supported")))
    code, other = shop.publish("alice-new", "爱丽丝"), shop.publish("bob", "鲍勃")
    await env.install(_make_package_bytes("zip", "alice-old", "爱丽丝", prefix="alice-old/"), "a.zip")
    clash = await shop.download(code, "alice-new")
    assert clash.status_code == 409 and clash.json()["names"] == ["alice-old"]
    shop.restart()
    assert [p["name"] for p in (await shop.list(code)).json()["packages"]] == ["爱丽丝"]
    assert [p["id"] for p in (await shop.list(other)).json()["packages"]] == ["bob"]
    assert (await shop.download(other, "alice-new")).status_code == 400  # someone else's code cannot use the kept file
    assert (await shop.download(other, "bob")).status_code == 200
    assert (await shop.download(code, "alice-new", overwrite=True)).status_code == 200
    assert sorted(p.name for p in env.chars.iterdir()) == ["alice-new", "bob"]
    assert shop.net.ranges == [None, None] and shop.counts() == {"alice-new": 1, "bob": 1}
    assert shop.leftovers() == []


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_dropped_download_resumes_without_using_another_count(shop, env, restarted):  # noqa: F811
    code, other = shop.publish("flaky", "断网"), shop.publish("other", "其他")
    shop.net.cut_after = 64
    failed = await shop.download(code, "flaky")
    assert failed.status_code == 502 and "连接中断" in failed.json()["detail"]
    assert shop.net.ranges == [None, "bytes=64-", "bytes=128-", "bytes=192-"]
    assert shop.part("flaky").stat().st_size == 256
    saved = [p.read_text("utf-8") for p in shop.part("flaky").parent.glob("*.json")]
    assert saved and all(parse_code(code).code_secret not in text for text in saved)
    if restarted:
        shop.restart()
    assert (await shop.download(other, "flaky")).status_code == 400
    assert [p["id"] for p in (await shop.list(other)).json()["packages"]] == ["other"]
    (listed,) = (await shop.list(code)).json()["packages"]
    assert (listed["name"], listed["remaining"], listed["resumable"]) == ("断网", 0, True)
    shop.net.cut_after, shop.net.ranges[:] = None, []
    # A busy server is no reason to throw the partial file away.
    shop.net.replies = [503, 429]
    assert [(await shop.download(code, "flaky")).status_code for _ in range(3)] == [502, 400, 200]
    assert shop.net.ranges == ["bytes=256-"] * 3 and shop.counts() == {"flaky": 1}
    assert (env.chars / "flaky" / "gpt.ckpt").read_bytes() == GPT and shop.leftovers() == []


async def test_a_download_starts_over_when_it_cannot_be_resumed(shop, monkeypatch):
    code = shop.publish("stale", "过期", downloads=3)
    shop.net.cut_after = 0
    assert (await shop.download(code, "stale")).status_code == 502
    assert shop.leftovers() == [], "nothing arrived, so there is nothing to resume"
    shop.net.cut_after = 64
    assert (await shop.download(code, "stale")).status_code == 502
    now = shop.store._clock
    monkeypatch.setattr(shop.store, "_clock", lambda: now() + 2 * 86400)
    shop.net.cut_after, shop.net.ranges[:] = None, []
    assert (await shop.download(code, "stale")).status_code == 200
    assert shop.net.ranges == ["bytes=256-", None]


async def test_a_full_disk_or_long_path_keeps_the_checked_download_for_the_next_try(shop, monkeypatch):
    code, real_open, broken = shop.publish("alice", "爱丽丝"), Path.open, {}

    def fake_open(self, *args, **kwargs):
        for part, error in broken.items():
            if part in (self.suffix, *self.parts):
                raise OSError(error, "failed", str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open)
    for part, error, status, expected, kept in (
        (".part", errno.ENOSPC, 507, "磁盘空间不足", False),
        ("extracted", errno.ENOSPC, 507, "磁盘空间不足", True),
        ("extracted", errno.ENAMETOOLONG, 409, "路径太长", True),
    ):
        broken = {part: error}
        res = await shop.download(code, "alice")
        assert res.status_code == status and expected in res.json()["detail"]
        assert shop.part("alice").exists() is kept
    broken = {}
    assert (await shop.download(code, "alice")).status_code == 200
    assert shop.net.ranges == [None] and shop.counts() == {"alice": 1}


@pytest.mark.parametrize("held", ["dl-alice.zip.part", "dl-alice.zip.import"])
async def test_downloads_install_while_antivirus_holds_the_files(shop, env, monkeypatch, held):  # noqa: F811
    monkeypatch.setattr(cpi, "TEMP_FILE_DELETE_WAIT_SECONDS", 0.2)
    hold_files(monkeypatch, held)
    first, second = shop.publish("alice", "爱丽丝"), shop.publish("bob", "鲍勃")
    await env.install(_make_package_bytes("zip", "alice", "爱丽丝"), "alice.zip")
    assert (await shop.download(first, "alice")).status_code == 409
    for code, pkg_id in ((first, "alice"), (second, "bob")):
        assert (await shop.download(code, pkg_id, overwrite=True)).status_code == 200
    assert shop.counts() == {"alice": 1, "bob": 1}
