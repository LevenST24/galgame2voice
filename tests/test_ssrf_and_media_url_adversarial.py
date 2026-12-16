"""Adversarial security regression tests for url_guard and media_urls."""

from __future__ import annotations

import socket
import time

import pytest

from galgame2voice.security import media_urls, url_guard


@pytest.fixture(autouse=True)
def _clear_dns_cache() -> None:
    url_guard.clear_dns_cache()


class TestUrlGuardAdversarial:
    @pytest.mark.parametrize(
        "url",
        [
            "http://[::ffff:127.0.0.1]/v1",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "http://[::ffff:10.0.0.1]/v1",
            "http://127.0.0.1:8080/v1",
            "http://[::1]:8080/v1",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/v1",
            "http://172.16.0.1/v1",
            "http://192.168.1.1/v1",
            "http://100.64.0.1/v1",
        ],
    )
    def test_blocks_ipv4_mapped_ipv6_loopback_link_local_and_metadata(self, url: str) -> None:
        ok, _reason = url_guard.validate_llm_base_url(url, allow_private=False)
        assert ok is False

    @pytest.mark.parametrize(
        "url",
        [
            "http://2130706433/v1",
            "http://0x7f000001/v1",
            "http://0177.0.0.1/v1",
        ],
    )
    def test_blocks_decimal_hex_octal_ip_when_resolved_to_loopback(
        self, monkeypatch: pytest.MonkeyPatch, url: str
    ) -> None:
        def _fake_getaddrinfo(*_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]

        monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
        ok, _reason = url_guard.validate_llm_base_url(url, allow_private=False)
        assert ok is False

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "gopher://127.0.0.1:6379/_INFO",
            "ftp://example.com/model",
            "javascript:alert(1)",
        ],
    )
    def test_blocks_non_http_schemes(self, url: str) -> None:
        ok, _reason = url_guard.validate_llm_base_url(url, allow_private=False)
        assert ok is False
        ok_local, _reason_local = url_guard.validate_local_service_url(url)
        assert ok_local is False

    @pytest.mark.parametrize(
        "url",
        [
            "https://user:secret@api.openai.com/v1",
            "https://admin@example.com/v1",
        ],
    )
    def test_blocks_credentialed_urls(self, url: str) -> None:
        ok, _reason = url_guard.validate_llm_base_url(url, allow_private=False)
        assert ok is False



class TestMediaUrlsAdversarial:
    def test_signature_tampering_rejected(self) -> None:
        key = b"A" * 32
        now = 1_700_000_000.0
        exp = media_urls.compute_bucketed_expiry(now=now)
        sig = media_urls.generate_media_signature("/media/char/portrait.png", exp, v="1", key=key)
        assert sig is not None

        # Flip one hex character
        tampered_sig = ("0" if sig[0] != "0" else "1") + sig[1:]
        assert (
            media_urls.verify_media_url_signature(
                "/media/char/portrait.png", exp, "1", tampered_sig, now=now, key=key
            )
            is False
        )

        # Tamper path
        assert (
            media_urls.verify_media_url_signature(
                "/media/other/portrait.png", exp, "1", sig, now=now, key=key
            )
            is False
        )

        # Tamper cache-buster v
        assert (
            media_urls.verify_media_url_signature(
                "/media/char/portrait.png", exp, "2", sig, now=now, key=key
            )
            is False
        )

    def test_expired_token_rejected(self) -> None:
        key = b"B" * 32
        issued_at = 1_700_000_000.0
        exp = media_urls.compute_bucketed_expiry(now=issued_at, validity_hours=12)
        sig = media_urls.generate_media_signature("/media/char/bg.png", exp, v=None, key=key)
        assert sig is not None

        assert (
            media_urls.verify_media_url_signature(
                "/media/char/bg.png", exp, None, sig, now=float(exp + 1), key=key
            )
            is False
        )

    def test_path_traversal_inside_signed_token_does_not_verify_canonical_path(self) -> None:
        key = b"C" * 32
        now = time.time()
        exp = media_urls.compute_bucketed_expiry(now=now)
        sig = media_urls.generate_media_signature("/media/char/../../secret.txt", exp, v="1", key=key)
        assert sig is not None

        assert (
            media_urls.verify_media_url_signature(
                "/secret.txt", exp, "1", sig, now=now, key=key
            )
            is False
        )

    def test_wrong_secret_rejected(self) -> None:
        key_a = b"X" * 32
        key_b = b"Y" * 32
        now = 1_700_000_000.0
        exp = media_urls.compute_bucketed_expiry(now=now)
        sig = media_urls.generate_media_signature("/media/char/voice.wav", exp, v="1", key=key_a)
        assert sig is not None

        assert (
            media_urls.verify_media_url_signature(
                "/media/char/voice.wav", exp, "1", sig, now=now, key=key_b
            )
            is False
        )
