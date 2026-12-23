"""The small server that hands out character packs for a code (scripts/g2v_dist)."""

import base64
from contextlib import closing
import hashlib
import io
import json
import secrets
import sqlite3
import threading
from types import SimpleNamespace
import urllib.error
import urllib.request
import zipfile

import pytest

from scripts.g2v_dist.g2v_dist import CodeFormatError, create_server, encode_code, main, parse_code, resolve_client_ip


def make_pack(path, name):
    with zipfile.ZipFile(path, "w") as pack:
        pack.writestr("pkg/manifest.json", json.dumps({"name": name}, ensure_ascii=False))
        pack.writestr("pkg/voice.bin", b"synthetic-character-package-data-" * 2500)
    return path.read_bytes()


def fetch(url, *, body=None, **headers):
    request = urllib.request.Request(url, data=body, headers={k.replace("_", "-"): v for k, v in headers.items()})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.headers, error.read()


@pytest.fixture
def server(tmp_path):
    env = SimpleNamespace(now=1_700_000_000.0, folder=tmp_path / "state")
    httpd = create_server(env.folder, host="127.0.0.1", port=0, prefix="/_g2v", clock=lambda: env.now)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    env.store, env.url = httpd.store, f"http://127.0.0.1:{httpd.server_address[1]}/_g2v"

    def add(name, **limits):
        """Publish a pack and return its bytes and the secret of a code for it."""
        content = make_pack(tmp_path / f"{name}.zip", name)
        env.store.add_package(tmp_path / f"{name}.zip", package_id=name)
        return content, parse_code(env.store.create_code(server_url=env.url, packages=[name], **limits)[0])[1]

    env.add = add
    env.redeem = lambda secret, **headers: fetch(
        f"{env.url}/v1/redeem", body=json.dumps({"code_secret": secret}).encode(), **headers)
    env.download = lambda name, secret, **headers: fetch(
        f"{env.url}/v1/packages/{name}", Authorization=f"Bearer {secret}", **headers)
    yield env
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=3)


def test_code_carries_the_address_and_a_broken_one_is_explained():
    secret = secrets.token_bytes(32)
    code = encode_code("https://example.com/_g2v/", secret)
    url, code_secret = parse_code(f" \n\t{code}\r\n ")
    assert url == "https://example.com/_g2v" and encode_code(url, code_secret) == code
    for bad in ("", "G2V1.two", f"{code}=", "G2V1.aHR0cHM6Ly9leGFtcGxlLmNvbQ.c2hvcnQ", f"G2V1.bm90LWEtdXJs.{'A' * 43}"):
        with pytest.raises(CodeFormatError) as error:
            parse_code(bad)
        assert any("\u4e00" <= char <= "\u9fff" for char in str(error.value))


def test_code_opens_only_its_own_packs_and_only_while_valid(server):
    _, secret = server.add("pack_a")
    server.add("pack_b")
    status, _, body = server.redeem(secret)
    assert status == 200 and [pack["id"] for pack in json.loads(body)["packages"]] == ["pack_a"]
    expiring, _ = server.store.create_code(server_url=server.url, allow_all=True, expires_days=1)
    revoked, revoked_id = server.store.create_code(server_url=server.url, allow_all=True)
    server.store.revoke_code(revoked_id)
    server.now += 2 * 86400
    for bad in (expiring, revoked, encode_code(server.url, secrets.token_bytes(32))):
        status, _, body = server.redeem(parse_code(bad)[1])
        assert status == 401 and json.loads(body) == {"error": "兑换码无效或已过期"}
    assert server.download("pack_b", secret)[0] in (401, 403, 404)
    assert fetch(f"{server.url}/v1/redeem", body=b"{" + b" " * 5000 + b"}")[0] == 413


def test_download_is_intact_counted_and_can_be_resumed(server):
    content, secret = server.add("heroine", max_downloads=2)
    assert server.download("heroine", secret, Range="bytes=100-199")[0] == 403, "nothing to go on with yet"
    status, headers, body = server.download("heroine", secret)
    assert status == 200 and body == content
    assert headers["ETag"] == f'"{hashlib.sha256(content).hexdigest()}"'
    assert headers["Cache-Control"] == "private, no-store"
    assert server.download("heroine", secret, Range="bytes=50-")[0] == 206
    assert server.download("heroine", secret, Range="bytes=0-99")[2] == content[:100]
    server.now += 3600
    status, _, rest = server.download("heroine", secret, Range="bytes=100-")  # going on is not a new download
    assert status == 206 and rest == content[100:]
    status, _, body = server.download("heroine", secret)
    assert status == 403 and json.loads(body) == {"error": "这个角色包的下载次数已用完"}
    server.now += 24 * 3600 + 1
    assert server.download("heroine", secret, Range="bytes=100-199")[0] == 403


def test_guessing_codes_and_paths_gets_nowhere(server):
    (server.folder / "outside.zip").write_bytes(b"SENSITIVE-OUTSIDE")
    outside = json.dumps({"id": "outside", "name": "o", "size": 17, "sha256": "0" * 64})
    (server.folder / "outside.json").write_text(outside, encoding="utf-8")
    secret = parse_code(server.store.create_code(server_url=server.url, allow_all=True)[0])[1]
    for name in ("../outside", "..%2foutside", "a/b", "..", "UPPER"):
        status, _, body = server.download(name, secret)
        assert status == 404 and b"SENSITIVE" not in body
    visitor = {"CF_Connecting_IP": "198.51.100.10"}
    assert [server.redeem("bad", **visitor)[0] for _ in range(12)] == [401] * 11 + [429]
    assert server.redeem("bad")[0] == 401  # another visitor is not locked out
    behind = {"CF-Connecting-IP": "198.51.100.1", "X-Forwarded-For": "198.51.100.2, 10.0.0.1"}
    assert resolve_client_ip("127.0.0.1", behind) == "198.51.100.1"
    assert resolve_client_ip("::1", {"X-Forwarded-For": behind["X-Forwarded-For"]}) == "198.51.100.2"
    assert resolve_client_ip("203.0.113.77", behind) == "203.0.113.77"
    with pytest.raises(ValueError, match="非回环地址"):
        create_server(server.folder, host="0.0.0.0", port=0)


def test_owner_manages_packs_and_codes_from_the_command_line(server, tmp_path):
    def command(*argv):
        out = io.StringIO()
        assert main(["--state-dir", str(server.folder), *argv], stdout=out, clock=lambda: server.now) == 0
        return out.getvalue()

    make_pack(tmp_path / "Sakura Pack!.zip", "樱")
    command("add-package", str(tmp_path / "Sakura Pack!.zip"))
    secret = parse_code(command("new-code", "--server-url", server.url, "--packages", "sakura_pack", "--note", "好友"))[1]
    stored = (server.folder / "dist.db").read_bytes()
    assert secret.encode() not in stored and base64.urlsafe_b64decode(secret + "=") not in stored
    with closing(sqlite3.connect(server.folder / "dist.db")) as conn:
        code_id = conn.execute("SELECT code_id FROM codes").fetchone()[0]
    listed = command("list")
    assert "sakura_pack" in listed and code_id in listed and secret not in listed
    assert server.redeem(secret)[0] == 200
    command("revoke", code_id)
    assert server.redeem(secret)[0] == 401
    command("remove-package", "sakura_pack")
    assert "sakura_pack" not in command("list").split(code_id)[0]
