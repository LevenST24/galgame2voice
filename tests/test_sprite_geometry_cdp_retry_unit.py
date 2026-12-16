"""Unit tests for CDP transient retry helper in test_sprite_geometry_browser."""

import warnings

import pytest

from test_sprite_geometry_browser import _run_sprite_geometry_with_retry


def test_retry_helper_immediate_success_makes_one_call_and_no_warnings():
    calls = 0
    resets = 0

    def attempt():
        nonlocal calls
        calls += 1
        return "ok"

    def reset():
        nonlocal resets
        resets += 1

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = _run_sprite_geometry_with_retry(attempt, reset=reset)

    assert result == "ok"
    assert calls == 1
    assert resets == 0
    assert caught == []


def test_retry_helper_retries_once_on_transient_timeout_and_calls_reset():
    calls = 0
    resets = 0

    def attempt():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("transient cdp timeout")
        return "recovered"

    def reset():
        nonlocal resets
        resets += 1

    with pytest.warns(RuntimeWarning, match="Retrying sprite geometry CDP attempt"):
        result = _run_sprite_geometry_with_retry(attempt, reset=reset)

    assert result == "recovered"
    assert calls == 2
    assert resets == 1


def test_retry_helper_reraises_persistent_timeout_after_exhausting_retries():
    calls = 0
    resets = 0

    def attempt():
        nonlocal calls
        calls += 1
        raise TimeoutError("persistent cdp timeout")

    def reset():
        nonlocal resets
        resets += 1

    with pytest.warns(RuntimeWarning, match="Retrying sprite geometry CDP attempt"):
        with pytest.raises(TimeoutError, match="persistent cdp timeout"):
            _run_sprite_geometry_with_retry(attempt, reset=reset)

    assert calls == 2
    assert resets == 1


def test_retry_helper_fails_immediately_on_non_transient_assertion_error():
    calls = 0
    resets = 0

    def attempt():
        nonlocal calls
        calls += 1
        raise AssertionError("pixel mismatch")

    def reset():
        nonlocal resets
        resets += 1

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(AssertionError, match="pixel mismatch"):
            _run_sprite_geometry_with_retry(attempt, reset=reset)

    assert calls == 1
    assert resets == 0
    assert caught == []
