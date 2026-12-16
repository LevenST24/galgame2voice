"""Unit tests for crypto key lifecycle, AES-GCM round-trips, tampering rejection, and error safety."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
from pathlib import Path
from types import SimpleNamespace

import pytest

from galgame2voice.security import crypto


@pytest.fixture(autouse=True)
def _isolate_crypto_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Isolate master key path, env vars, and fallback key cache per test."""
    monkeypatch.delenv("GALGAME2VOICE_SECRET_KEY", raising=False)
    monkeypatch.delenv("GALGAME2VOICE_MASTER_KEY", raising=False)
    monkeypatch.setattr(crypto, "_HAS_DPAPI", False)
    with crypto._FALLBACK_KEY_CACHE_LOCK:
        crypto._FALLBACK_KEY_CACHE.clear()

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "galgame2voice.config.get_settings",
        lambda: SimpleNamespace(data_dir=data_dir),
    )
    return data_dir


def test_fallback_key_env_var_precedence(monkeypatch: pytest.MonkeyPatch, _isolate_crypto_env: Path) -> None:
    monkeypatch.setenv("GALGAME2VOICE_SECRET_KEY", "  my-secret-passphrase  ")
    key1 = crypto._get_fallback_key()
    assert len(key1) == 32
    assert key1 == hashlib.sha256(b"my-secret-passphrase").digest()
    assert not (_isolate_crypto_env / ".master_key").exists()

    monkeypatch.delenv("GALGAME2VOICE_SECRET_KEY")
    monkeypatch.setenv("GALGAME2VOICE_MASTER_KEY", "master-passphrase")
    key2 = crypto._get_fallback_key()
    assert len(key2) == 32
    assert key2 == hashlib.sha256(b"master-passphrase").digest()


def test_fallback_key_file_creation_and_caching(_isolate_crypto_env: Path) -> None:
    key_path = _isolate_crypto_env / ".master_key"
    assert not key_path.exists()

    key1 = crypto._get_fallback_key(create=True)
    assert len(key1) == 32
    assert key_path.exists()
    assert key_path.read_bytes() == key1

    # Second call hits cache and returns identical key
    key2 = crypto._get_fallback_key(create=False)
    assert key2 == key1


def test_fallback_key_missing_or_invalid_raises_master_key_error(_isolate_crypto_env: Path) -> None:
    with pytest.raises(crypto.MasterKeyError, match="missing"):
        crypto._get_fallback_key(create=False)

    key_path = _isolate_crypto_env / ".master_key"
    key_path.write_bytes(b"too-short")
    with pytest.raises(crypto.MasterKeyError, match="expected 32 bytes"):
        crypto._get_fallback_key(create=False)


@pytest.mark.parametrize(
    "secret",
    [
        "sk-1234567890abcdef",
        "sk-测试密钥-日本語-🔑",
        "a",
        "line1\nline2\twith spaces",
    ],
)
def test_encrypt_decrypt_round_trip(secret: str) -> None:
    encrypted = crypto.encrypt_secret(secret)
    assert encrypted is not None
    assert encrypted.startswith("enc:")
    assert crypto.is_encrypted_secret(encrypted) is True
    if len(secret) > 4:
        assert secret not in encrypted
    assert crypto.decrypt_secret(encrypted) == secret


def test_encrypt_decrypt_empty_and_already_encrypted() -> None:
    assert crypto.encrypt_secret(None) is None
    assert crypto.encrypt_secret("") == ""
    assert crypto.encrypt_secret("   ") == "   "
    assert crypto.decrypt_secret(None) is None
    assert crypto.decrypt_secret("") == ""
    assert crypto.decrypt_secret("   ") == "   "

    enc = crypto.encrypt_secret("sk-already-encrypted")
    assert enc is not None
    assert crypto.encrypt_secret(enc) == enc
    assert crypto.encrypt_secret("dpapi:ZmFrZQ==") == "dpapi:ZmFrZQ=="
    assert crypto.is_encrypted_secret("dpapi:ZmFrZQ==") is True
    assert crypto.is_encrypted_secret("plaintext") is False

    # Legacy plaintext without prefix is returned as-is
    assert crypto.decrypt_secret("legacy-plain-key") == "legacy-plain-key"


def test_corrupted_ciphertext_and_tag_tampering_rejected(caplog: pytest.LogCaptureFixture) -> None:
    secret = "sk-super-secret-value-9999"
    encrypted = crypto.encrypt_secret(secret)
    assert encrypted is not None

    raw = bytearray(base64.b64decode(encrypted[len("enc:") :]))
    # Flip a bit in the authentication tag / ciphertext tail
    raw[-1] ^= 0xFF
    tampered = "enc:" + base64.b64encode(bytes(raw)).decode("ascii")

    with caplog.at_level(logging.ERROR, logger="galgame2voice.security.crypto"):
        result = crypto.decrypt_secret(tampered)

    assert result == ""
    assert secret not in caplog.text


def test_unknown_version_and_truncated_payload_rejected() -> None:
    crypto._get_fallback_key(create=True)
    bad_version = "enc:" + base64.b64encode(b"\x63" + b"0" * 32).decode("ascii")
    assert crypto.decrypt_secret(bad_version) == ""

    with pytest.raises(ValueError, match="Unknown encrypted payload version"):
        crypto._fallback_decrypt(b"\x63" + b"0" * 32)

    with pytest.raises(ValueError, match="Truncated legacy encrypted credential"):
        crypto._fallback_decrypt(b"\x02" + b"0" * 10)


def test_legacy_v2_decrypt_and_upgrade() -> None:
    key = crypto._get_fallback_key(create=True)
    nonce = secrets.token_bytes(16)
    plaintext = b"sk-legacy-v2-secret"

    keystream = bytearray()
    block_idx = 0
    while len(keystream) < len(plaintext):
        block_idx += 1
        keystream.extend(hmac.new(key, nonce + block_idx.to_bytes(4, "big"), hashlib.sha256).digest())
    ct = bytes(p ^ k for p, k in zip(plaintext, keystream[: len(plaintext)], strict=True))
    tag = hmac.new(key, b"auth" + nonce + ct, hashlib.sha256).digest()
    v2_payload = b"\x02" + nonce + tag + ct
    v2_token = "enc:" + base64.b64encode(v2_payload).decode("ascii")

    assert crypto.decrypt_secret(v2_token) == "sk-legacy-v2-secret"
    upgraded = crypto.upgrade_secret_encryption(v2_token)
    assert upgraded.startswith("enc:")
    assert upgraded != v2_token
    upgraded_raw = base64.b64decode(upgraded[len("enc:") :])
    assert upgraded_raw[0] == 1
    assert crypto.decrypt_secret(upgraded) == "sk-legacy-v2-secret"


def test_decrypt_raises_master_key_error_when_key_missing(_isolate_crypto_env: Path) -> None:
    encrypted = crypto.encrypt_secret("sk-will-lose-key")
    assert encrypted is not None
    (_isolate_crypto_env / ".master_key").unlink()
    with crypto._FALLBACK_KEY_CACHE_LOCK:
        crypto._FALLBACK_KEY_CACHE.clear()

    with pytest.raises(crypto.MasterKeyError):
        crypto.decrypt_secret(encrypted)
