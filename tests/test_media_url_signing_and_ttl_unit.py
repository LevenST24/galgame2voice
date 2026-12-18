"""Unit tests for media URL HMAC signing, TTL bucketing, and edge cases."""

from __future__ import annotations

from urllib.parse import parse_qs, unquote, urlparse

from galgame2voice.security import media_urls


def test_compute_bucketed_expiry_hour_boundary_and_min_ttl() -> None:
    # 10:05:00 -> next hour is 11:00:00 (39600), plus min 12h (43200) = 82800
    exp_early = media_urls.compute_bucketed_expiry(now=36300.0, validity_hours=1)
    exp_late = media_urls.compute_bucketed_expiry(now=39599.0, validity_hours=12)
    assert exp_early == 39600 + 12 * 3600
    assert exp_late == exp_early

    # Crossing the hour boundary advances expiry by 1 hour
    exp_next = media_urls.compute_bucketed_expiry(now=39600.0, validity_hours=12)
    assert exp_next == exp_early + 3600


def test_verify_media_url_signature_clock_skew_and_expiry() -> None:
    key = b"k" * 32
    path = "/api/v1/characters/alice/portrait.png"
    exp = 100_000
    sig = media_urls.generate_media_signature(path, exp, v="1", key=key)
    assert sig is not None

    # Valid before and exactly at expiry
    assert media_urls.verify_media_url_signature(path, exp, "1", sig, now=99_999.0, key=key)
    assert media_urls.verify_media_url_signature(path, exp, "1", sig, now=100_000.0, key=key)

    # Expired once now > exp
    assert not media_urls.verify_media_url_signature(path, exp, "1", sig, now=100_000.1, key=key)
    assert not media_urls.verify_media_url_signature(path, exp, "1", sig, now=100_001.0, key=key)


def test_sign_media_url_path_normalization_and_unicode(monkeypatch) -> None:
    key = b"u" * 32
    monkeypatch.setattr(media_urls, "get_media_signing_key", lambda: key)

    encoded_path = "/api/v1/characters/%E5%92%B2%E5%A4%9C/portrait%20%E7%AC%91%E9%A1%94.png"
    signed = media_urls.sign_media_url(encoded_path, v="42", now=1000.0)

    parsed = urlparse(signed)
    qs = parse_qs(parsed.query)
    exp = int(qs["exp"][0])
    sig = qs["sig"][0]
    v = qs["v"][0]

    decoded = unquote(parsed.path)
    assert decoded == "/api/v1/characters/咲夜/portrait 笑顔.png"
    assert media_urls.verify_media_url_signature(decoded, exp, v, sig, now=1000.0, key=key)
    # Tampering with path invalidates signature
    assert not media_urls.verify_media_url_signature(
        "/api/v1/characters/咲夜/other.png", exp, v, sig, now=1000.0, key=key
    )


def test_key_rotation_invalidates_old_tokens() -> None:
    old_key = b"1" * 32
    new_key = b"2" * 32
    path = "/api/v1/characters/reimu/sprite.png"
    exp = 200_000

    sig = media_urls.generate_media_signature(path, exp, v="v1", key=old_key)
    assert sig is not None
    assert media_urls.verify_media_url_signature(path, exp, "v1", sig, now=190_000.0, key=old_key)
    assert not media_urls.verify_media_url_signature(path, exp, "v1", sig, now=190_000.0, key=new_key)


def test_verify_rejects_malformed_and_non_ascii_signatures() -> None:
    key = b"m" * 32
    path = "/api/v1/characters/marisa/sprite.png"
    assert not media_urls.verify_media_url_signature(path, 200_000, None, "", now=100.0, key=key)
    assert not media_urls.verify_media_url_signature(path, 200_000, None, "a" * 63, now=100.0, key=key)
    assert not media_urls.verify_media_url_signature(path, "not-an-int", None, "a" * 64, now=100.0, key=key)
    assert not media_urls.verify_media_url_signature(path, 200_000, None, "咲" * 64, now=100.0, key=key)
