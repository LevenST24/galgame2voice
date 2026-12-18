"""Storage, redemption code codec, and rate-limiting store for g2v_dist (stdlib only)."""

import base64
from collections import namedtuple
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlsplit
import zipfile

CHUNK_BYTES = 65536
PACKAGE_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_B64_RE = re.compile(r"^[A-Za-z0-9_-]+$")
ParsedCode = namedtuple("ParsedCode", ("server_url", "code_secret"))


class CodeFormatError(ValueError):
    """Malformed redemption code, server URL, or secret."""


def _b64d(seg: str, err: str) -> bytes:
    if not seg or len(seg) % 4 == 1 or not _B64_RE.fullmatch(seg):
        raise CodeFormatError(err)
    raw = base64.urlsafe_b64decode((seg + "=" * ((4 - len(seg) % 4) % 4)).encode("ascii"))
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != seg:
        raise CodeFormatError(err)
    return raw


def _norm_url(url: str) -> str:
    s = url.strip() if isinstance(url, str) else ""
    with suppress(ValueError):
        p = urlsplit(s)
        _ = p.port
        if (
            s
            and not any(c.isspace() for c in s)
            and p.scheme in ("http", "https")
            and p.hostname
            and not p.query
            and not p.fragment
        ):
            return s.rstrip("/")
    raise CodeFormatError("服务器地址必须为合法的 http(s) 根地址")


def encode_code(url: str, secret: bytes | bytearray | str) -> str:
    raw = (
        bytes(secret)
        if isinstance(secret, (bytes, bytearray))
        else _b64d(secret.strip(), "密钥编码无效")
        if isinstance(secret, str)
        else b""
    )
    if len(raw) != 32:
        raise CodeFormatError("密钥格式无效：必须为 32 字节随机密钥")
    u_b64 = base64.urlsafe_b64encode(_norm_url(url).encode("utf-8")).rstrip(b"=").decode("ascii")
    return f"G2V1.{u_b64}.{base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')}"


def parse_code(text: str) -> ParsedCode:
    s = text.strip() if isinstance(text, str) else ""
    parts = s.split(".") if s and not any(c.isspace() for c in s) else []
    if len(parts) != 3 or parts[0] != "G2V1":
        raise CodeFormatError("兑换码格式无效，应为 G2V1.<地址>.<密钥>")
    try:
        url = _norm_url(_b64d(parts[1], "兑换码地址段编码无效").decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise CodeFormatError("兑换码地址段不是有效的 UTF-8 文本") from exc
    if len(_b64d(parts[2], "兑换码密钥段编码无效")) != 32:
        raise CodeFormatError("兑换码密钥长度必须为 32 字节")
    return ParsedCode(url, parts[2])


def _fmt_utc(ts: float | None) -> str:
    return "永不过期" if ts is None else datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DistStore:
    def __init__(self, state_dir: str | os.PathLike[str], *, clock=time.time) -> None:
        self.state_dir = Path(state_dir)
        self.packages_dir, self.db_path = self.state_dir / "packages", self.state_dir / "dist.db"
        self._clock, self._lock = clock, threading.RLock()
        self.packages_dir.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                "PRAGMA journal_mode=WAL; CREATE TABLE IF NOT EXISTS codes (code_id TEXT PRIMARY KEY, secret_hash TEXT NOT NULL UNIQUE, allowed_packages TEXT NOT NULL, max_downloads INTEGER NOT NULL, expires_at REAL, revoked INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);"
                "CREATE TABLE IF NOT EXISTS downloads (code_id TEXT NOT NULL, package_id TEXT NOT NULL, download_count INTEGER NOT NULL DEFAULT 0, last_download_at REAL, PRIMARY KEY (code_id, package_id)); CREATE TABLE IF NOT EXISTS rate_limits (ip TEXT PRIMARY KEY, fail_count INTEGER NOT NULL DEFAULT 0, window_start REAL NOT NULL DEFAULT 0, blocked_until REAL);"
            )

    @contextmanager
    def _conn(self, write: bool = False):
        with self._lock, closing(sqlite3.connect(self.db_path, timeout=10.0)) as c, c:
            c.row_factory = sqlite3.Row
            if write:
                c.execute("BEGIN IMMEDIATE")
            yield c

    def add_package(
        self, zip_file: str | os.PathLike[str], *, package_id: str | None = None, name: str | None = None
    ) -> dict:
        src = Path(zip_file)
        if not src.is_file():
            raise ValueError(f"找不到角色包文件: {src}")
        pkg_id = (
            package_id
            if package_id is not None
            else re.sub(r"[^a-z0-9_-]+", "_", src.stem.strip().lower()).strip("_-")[:64].rstrip("_-")
        )
        if not PACKAGE_ID_RE.fullmatch(pkg_id):
            raise ValueError("角色包 ID 无效，只允许 [a-z0-9_-]{1,64}")
        manifest_name = None
        try:
            with zipfile.ZipFile(src) as zf:
                member = next(
                    (
                        n
                        for n in zf.namelist()
                        if not n.endswith("/") and n.replace("\\", "/").rsplit("/", 1)[-1] == "manifest.json"
                    ),
                    None,
                )
                if not member:
                    raise ValueError("角色包 zip 中未找到 manifest.json")
                with suppress(Exception):
                    d = json.loads(zf.read(member).decode("utf-8-sig"))
                    manifest_name = (
                        d["name"].strip() if isinstance(d, dict) and isinstance(d.get("name"), str) else None
                    )
        except zipfile.BadZipFile as exc:
            raise ValueError("无效的 zip 压缩文件") from exc
        zp, jp, tmp = (
            self.packages_dir / f"{pkg_id}.zip",
            self.packages_dir / f"{pkg_id}.json",
            self.packages_dir / f".{pkg_id}.{os.getpid()}.tmp",
        )
        h, total = hashlib.sha256(), 0
        with self._lock:
            with src.open("rb") as rf, tmp.open("wb") as wf:
                while chunk := rf.read(CHUNK_BYTES):
                    h.update(chunk)
                    total += wf.write(chunk)
            tmp.replace(zp)
            meta = {
                "id": pkg_id,
                "name": (name and name.strip()) or manifest_name or pkg_id,
                "size": total,
                "sha256": h.hexdigest(),
                "created_at": _fmt_utc(self._clock()),
            }
            jp.write_text(json.dumps(meta, ensure_ascii=False) + "\n", encoding="utf-8")
        return {**meta, "zip_path": zp}

    def remove_package(self, pkg_id: str) -> None:
        with self._lock:
            if not (
                targets := [
                    p
                    for ext in (".json", ".zip")
                    if PACKAGE_ID_RE.fullmatch(pkg_id) and (p := self.packages_dir / f"{pkg_id}{ext}").is_file()
                ]
            ):
                raise ValueError(f"角色包不存在或 ID 无效: {pkg_id}")
            for p in targets:
                p.unlink()

    def get_package(self, pkg_id: str) -> dict | None:
        zp, jp = self.packages_dir / f"{pkg_id}.zip", self.packages_dir / f"{pkg_id}.json"
        with suppress(Exception):
            d = json.loads(jp.read_text(encoding="utf-8"))
            if zp.is_file():
                return {
                    "id": pkg_id,
                    "name": str(d.get("name") or pkg_id),
                    "size": int(d.get("size", zp.stat().st_size)),
                    "sha256": str(d["sha256"]),
                    "created_at": str(d.get("created_at") or ""),
                    "zip_path": zp,
                }
        return None

    def list_packages(self) -> list[dict]:
        return [
            m
            for f in sorted(self.packages_dir.glob("*.json"))
            if PACKAGE_ID_RE.fullmatch(f.stem) and (m := self.get_package(f.stem)) is not None
        ]

    def create_code(
        self,
        *,
        server_url: str,
        packages: list[str] | None = None,
        allow_all: bool = False,
        max_downloads: int = 3,
        expires_days: float | None = 30.0,
        note: str = "",
    ) -> tuple[str, str]:
        if isinstance(max_downloads, bool) or not isinstance(max_downloads, int) or max_downloads < 1:
            raise ValueError("最多下载次数必须大于等于 1")
        cleaned = (
            None if allow_all or packages is None else list(dict.fromkeys(p.strip() for p in packages if p.strip()))
        )
        if cleaned is not None and (not cleaned or any(not PACKAGE_ID_RE.fullmatch(p) for p in cleaned)):
            raise ValueError("角色包 ID 列表无效")
        if expires_days is not None and (
            isinstance(expires_days, bool) or not (0 < float(expires_days) < float("inf"))
        ):
            raise ValueError("有效天数必须大于 0")
        now, raw_secret = float(self._clock()), secrets.token_bytes(32)
        expires_at = None if expires_days is None else now + float(expires_days) * 86400.0
        full_code, sec_hash = encode_code(server_url, raw_secret), hashlib.sha256(raw_secret).hexdigest()
        with self._conn(True) as c:
            c.execute(
                "INSERT INTO codes VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    sec_hash[:8],
                    sec_hash,
                    "*" if cleaned is None else json.dumps(cleaned, ensure_ascii=False),
                    max_downloads,
                    expires_at,
                    note.strip(),
                    now,
                ),
            )
        return full_code, sec_hash[:8]

    def revoke_code(self, code_id: str) -> None:
        cid = code_id.strip().lower()
        with self._conn(True) as c:
            if c.execute("UPDATE codes SET revoked = 1 WHERE code_id = ?", (cid,)).rowcount == 0:
                raise ValueError(f"未找到兑换码编号: {cid}")

    def authenticate(self, ip: str, code_secret: str) -> tuple[int, sqlite3.Row | dict, dict[str, str]]:
        now, raw = float(self._clock()), b""
        with suppress(CodeFormatError):
            raw = _b64d(code_secret.strip(), "") if code_secret else b""
        with self._conn(True) as c:
            rl = c.execute(
                "SELECT fail_count, window_start, blocked_until FROM rate_limits WHERE ip = ?", (ip,)
            ).fetchone()
            if rl and rl["blocked_until"] is not None and now < float(rl["blocked_until"]):
                return (
                    429,
                    {"error": "请求过于频繁，请稍后再试"},
                    {"Retry-After": str(max(1, -int((now - float(rl["blocked_until"])) // 1)))},
                )
            row = (
                c.execute("SELECT * FROM codes WHERE secret_hash = ?", (hashlib.sha256(raw).hexdigest(),)).fetchone()
                if len(raw) == 32
                else None
            )
            if row is not None and not row["revoked"] and (row["expires_at"] is None or now < float(row["expires_at"])):
                return 200, row, {}
            cnt, ws = (
                (int(rl["fail_count"]) + 1, float(rl["window_start"]))
                if rl and 0 <= now - float(rl["window_start"]) < 3600.0
                else (1, now)
            )
            c.execute(
                "INSERT OR REPLACE INTO rate_limits VALUES (?, ?, ?, ?)",
                (ip, cnt, ws, now + 3600.0 if cnt > 10 else None),
            )
        return 401, {"error": "兑换码无效或已过期"}, {}

    def authorize_download(self, code: sqlite3.Row, pkg_id: str, *, is_resume: bool) -> str | None:
        now, cid = float(self._clock()), str(code["code_id"])
        if not is_resume:
            with self._conn(True) as c:
                c.execute("INSERT OR IGNORE INTO downloads VALUES (?, ?, 0, NULL)", (cid, pkg_id))
                if (
                    c.execute(
                        "UPDATE downloads SET download_count = download_count + 1, last_download_at = ? WHERE code_id = ? AND package_id = ? AND download_count < ?",
                        (now, cid, pkg_id, int(code["max_downloads"])),
                    ).rowcount
                    == 0
                ):
                    return "这个角色包的下载次数已用完"
            return None
        with self._conn() as c:
            row = c.execute(
                "SELECT download_count, last_download_at FROM downloads WHERE code_id = ? AND package_id = ?",
                (cid, pkg_id),
            ).fetchone()
        if row is None or int(row["download_count"]) <= 0 or row["last_download_at"] is None:
            return "断点续传无效：尚未发起过完整下载"
        return (
            None
            if 0 <= now - float(row["last_download_at"]) <= 86400.0
            else "断点续传已超过 24 小时有效期，请重新发起完整下载"
        )
