import base64
import hashlib
import hmac
import secrets
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.exceptions import InvalidTag

from galgame2voice.security import crypto


@pytest.fixture(autouse=True)
def _clear_master_key_env(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_SECRET_KEY", raising=False)
    monkeypatch.delenv("GALGAME2VOICE_MASTER_KEY", raising=False)


def _make_v2_payload(key: bytes, plaintext: bytes, nonce: bytes | None = None) -> bytes:
    if nonce is None:
        nonce = secrets.token_bytes(16)
    keystream = bytearray()
    block_idx = 0
    while len(keystream) < len(plaintext):
        block_idx += 1
        counter = block_idx.to_bytes(4, "big")
        keystream.extend(hmac.new(key, nonce + counter, hashlib.sha256).digest())
    ct = bytes(p ^ k for p, k in zip(plaintext, keystream[: len(plaintext)], strict=True))
    tag = hmac.new(key, b"auth" + nonce + ct, hashlib.sha256).digest()
    return b"\x02" + nonce + tag + ct


def test_get_fallback_key_env_priority_and_whitespace(monkeypatch, tmp_path):
    monkeypatch.setenv("GALGAME2VOICE_MASTER_KEY", "master-secret")
    monkeypatch.setenv("GALGAME2VOICE_SECRET_KEY", "  primary-secret  ")
    expected = hashlib.sha256(b"primary-secret").digest()
    assert crypto._get_fallback_key() == expected

    monkeypatch.setenv("GALGAME2VOICE_SECRET_KEY", "")
    assert crypto._get_fallback_key() == hashlib.sha256(b"master-secret").digest()

    monkeypatch.delenv("GALGAME2VOICE_SECRET_KEY")
    monkeypatch.delenv("GALGAME2VOICE_MASTER_KEY")
    with patch("galgame2voice.config.get_settings", return_value=SimpleNamespace(data_dir=tmp_path)):
        key1 = crypto._get_fallback_key(create=True)
        key2 = crypto._get_fallback_key(create=False)
        assert len(key1) == 32
        assert key1 == key2
        assert (tmp_path / ".master_key").read_bytes() == key1


def test_get_fallback_key_errors(tmp_path):
    with patch("galgame2voice.config.get_settings", return_value=SimpleNamespace(data_dir=tmp_path)):
        with pytest.raises(crypto.MasterKeyError, match="missing"):
            crypto._get_fallback_key(create=False)

        key_file = tmp_path / ".master_key"
        key_file.write_bytes(b"short")
        with pytest.raises(crypto.MasterKeyError, match="expected 32 bytes"):
            crypto._get_fallback_key(create=False)

        key_file.write_bytes(b"0" * 32)
        with patch("pathlib.Path.read_bytes", side_effect=OSError("disk error")):
            with pytest.raises(crypto.MasterKeyError, match="Cannot read master key"):
                crypto._get_fallback_key(create=False)

        key_file.unlink()
        with patch("tempfile.mkstemp", side_effect=OSError("readonly")):
            with pytest.raises(crypto.MasterKeyError, match="Cannot persist master key"):
                crypto._get_fallback_key(create=True)


def test_fallback_encrypt_decrypt_roundtrip_and_tamper(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_SECRET_KEY", "unit-test-key")
    plaintext = "sk-test-密钥-12345".encode("utf-8")
    payload = crypto._fallback_encrypt(plaintext)
    assert payload[0] == 1
    assert crypto._fallback_decrypt(payload) == plaintext
    assert crypto._fallback_decrypt(b"") == b""

    # Tampering with ciphertext
    tampered_ct = bytearray(payload)
    tampered_ct[-1] ^= 0xFF
    with pytest.raises(InvalidTag):
        crypto._fallback_decrypt(bytes(tampered_ct))

    # Tampering with nonce
    tampered_nonce = bytearray(payload)
    tampered_nonce[2] ^= 0xFF
    with pytest.raises(InvalidTag):
        crypto._fallback_decrypt(bytes(tampered_nonce))

    # Unknown version
    with pytest.raises(ValueError, match="Unknown encrypted payload version"):
        crypto._fallback_decrypt(b"\x99" + payload[1:])


def test_fallback_decrypt_legacy_v2_and_tamper(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_SECRET_KEY", "legacy-key")
    key = crypto._get_fallback_key()
    plaintext = b"legacy-api-key-value"
    v2_payload = _make_v2_payload(key, plaintext)
    assert crypto._fallback_decrypt(v2_payload) == plaintext

    with pytest.raises(ValueError, match="Truncated"):
        crypto._fallback_decrypt(b"\x02" + b"0" * 10)

    tampered = bytearray(v2_payload)
    tampered[-1] ^= 0x01
    with pytest.raises(ValueError, match="Integrity check failed"):
        crypto._fallback_decrypt(bytes(tampered))


def test_public_encrypt_decrypt_and_is_encrypted(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_SECRET_KEY", "public-test-key")
    assert crypto.encrypt_secret(None) is None
    assert crypto.encrypt_secret("") == ""
    assert crypto.encrypt_secret("   ") == "   "
    assert crypto.decrypt_secret(None) is None
    assert crypto.decrypt_secret("") == ""
    assert crypto.is_encrypted_secret(None) is False
    assert crypto.is_encrypted_secret("") is False
    assert crypto.is_encrypted_secret("plain") is False

    with patch.object(crypto, "_HAS_DPAPI", False):
        encrypted = crypto.encrypt_secret("  my-secret  ")
        assert encrypted is not None
        assert encrypted.startswith("enc:")
        assert crypto.is_encrypted_secret(encrypted) is True
        assert crypto.encrypt_secret(encrypted) == encrypted
        assert crypto.decrypt_secret(encrypted) == "my-secret"

    # Legacy plaintext passthrough
    assert crypto.decrypt_secret("  legacy-plain  ") == "legacy-plain"

    # Corrupted base64 / tampered enc: returns ""
    assert crypto.decrypt_secret("enc:not-valid-base64!!!") == ""
    assert crypto.decrypt_secret("enc:" + base64.b64encode(b"\x01" + b"0" * 30).decode("ascii")) == ""


def test_decrypt_secret_reraises_master_key_error(tmp_path):
    with patch("galgame2voice.config.get_settings", return_value=SimpleNamespace(data_dir=tmp_path)):
        dummy_enc = "enc:" + base64.b64encode(b"\x01" + b"0" * 30).decode("ascii")
        with pytest.raises(crypto.MasterKeyError):
            crypto.decrypt_secret(dummy_enc)


def test_dpapi_paths_mocked(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_SECRET_KEY", "dpapi-fallback-key")
    with (
        patch.object(crypto, "_HAS_DPAPI", True),
        patch.object(crypto, "_dpapi_protect", return_value=b"dpapi-cipher") as mock_prot,
        patch.object(crypto, "_dpapi_unprotect", return_value=b"dpapi-plain") as mock_unprot,
    ):
        enc = crypto.encrypt_secret("secret")
        assert enc == "dpapi:" + base64.b64encode(b"dpapi-cipher").decode("ascii")
        assert crypto.is_encrypted_secret(enc) is True
        assert crypto.decrypt_secret(enc) == "dpapi-plain"
        mock_prot.assert_called_once_with(b"secret")
        mock_unprot.assert_called_once_with(b"dpapi-cipher")

    # DPAPI protect failure falls back to enc:
    with (
        patch.object(crypto, "_HAS_DPAPI", True),
        patch.object(crypto, "_dpapi_protect", side_effect=RuntimeError("dpapi error")),
    ):
        enc = crypto.encrypt_secret("secret")
        assert enc is not None and enc.startswith("enc:")

    # DPAPI unprotect failure returns ""
    with (
        patch.object(crypto, "_HAS_DPAPI", True),
        patch.object(crypto, "_dpapi_unprotect", side_effect=RuntimeError("dpapi error")),
    ):
        assert crypto.decrypt_secret("dpapi:" + base64.b64encode(b"bad").decode("ascii")) == ""


def test_upgrade_secret_encryption(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_SECRET_KEY", "upgrade-key")
    key = crypto._get_fallback_key()

    with patch.object(crypto, "_HAS_DPAPI", False):
        # Plaintext -> enc: v1
        upgraded_plain = crypto.upgrade_secret_encryption("plain-secret")
        assert upgraded_plain.startswith("enc:")
        assert crypto.decrypt_secret(upgraded_plain) == "plain-secret"

        # Already v1 -> unchanged
        assert crypto.upgrade_secret_encryption(upgraded_plain) == upgraded_plain

        # dpapi: -> unchanged
        assert crypto.upgrade_secret_encryption("dpapi:abc") == "dpapi:abc"

        # Legacy v2 -> migrated to v1
        v2_bytes = _make_v2_payload(key, b"v2-secret")
        v2_str = "enc:" + base64.b64encode(v2_bytes).decode("ascii")
        migrated = crypto.upgrade_secret_encryption(v2_str)
        assert migrated.startswith("enc:")
        assert migrated != v2_str
        raw_migrated = base64.b64decode(migrated[4:])
        assert raw_migrated[0] == 1
        assert crypto.decrypt_secret(migrated) == "v2-secret"

        # Tampered v2 raises rather than returning ""
        tampered = bytearray(v2_bytes)
        tampered[-1] ^= 0xFF
        tampered_str = "enc:" + base64.b64encode(bytes(tampered)).decode("ascii")
        with pytest.raises(ValueError, match="Integrity check failed"):
            crypto.upgrade_secret_encryption(tampered_str)
