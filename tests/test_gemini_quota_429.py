"""Gemini answers 429 "You exceeded your current quota" for its per-minute and per-day request limits.

Neither is an empty balance, so neither should tell the player to top up.
"""

import json

import pytest

from galgame2voice.utils.error_diagnostics import chat_error_payload

_MESSAGE = (
    "You exceeded your current quota, please check your plan and billing details. "
    "For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits.\n"
    "* Quota exceeded for metric: generativelanguage.googleapis.com/{metric}, limit: {limit}, model: gemini-2.0-flash\n"
    "Please retry in 41.6s."
)


def _body(metric, limit, quota_ids, details=True):
    error = {"code": 429, "message": _MESSAGE.format(metric=metric, limit=limit), "status": "RESOURCE_EXHAUSTED"}
    if details:
        error["details"] = [
            {
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [
                    {
                        "quotaMetric": f"generativelanguage.googleapis.com/{metric}",
                        "quotaId": quota_id,
                        "quotaDimensions": {"location": "global", "model": "gemini-2.0-flash"},
                        "quotaValue": str(limit),
                    }
                    for quota_id in quota_ids
                ],
            },
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "41s"},
        ]
    # The OpenAI-compatible endpoint wraps Google's error in a JSON array.
    return json.dumps([{"error": error}], ensure_ascii=False)


PER_MINUTE = _body("generate_content_free_tier_requests", 10, ["GenerateRequestsPerMinutePerProjectPerModel-FreeTier"])
PER_MINUTE_TOKENS = _body(
    "generate_content_free_tier_input_token_count", 250000, ["GenerateContentInputTokensPerModelPerMinute-FreeTier"],
)
PER_DAY = _body("generate_content_free_tier_requests", 50, ["GenerateRequestsPerDayPerProjectPerModel-FreeTier"])
PER_MINUTE_AND_DAY = _body(
    "generate_content_free_tier_requests", 50,
    ["GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "GenerateRequestsPerDayPerProjectPerModel-FreeTier"],
)
NO_DETAILS = _body("generate_content_free_tier_requests", 10, [], details=False)

SHORT_MESSAGE = (
    "You exceeded your current quota, please check your plan and billing details. "
    "For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits."
)
SHORT_NO_DETAILS = json.dumps(
    [{"error": {"code": 429, "message": SHORT_MESSAGE, "status": "RESOURCE_EXHAUSTED"}}],
    ensure_ascii=False,
)
SHORT_PER_DAY_DETAILS = json.dumps(
    [{
        "error": {
            "code": 429,
            "message": SHORT_MESSAGE,
            "status": "RESOURCE_EXHAUSTED",
            "details": [{
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [{
                    "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                    "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                }],
            }],
        },
    }],
    ensure_ascii=False,
)
CLASSIC_RESOURCE_EXHAUSTED = json.dumps(
    [{"error": {"code": 429, "message": "Resource has been exhausted (e.g. check quota).", "status": "RESOURCE_EXHAUSTED"}}],
    ensure_ascii=False,
)


def _payload(body, provider_id):
    return chat_error_payload(
        RuntimeError(f"Rate limit exceeded (429): {body}"), provider_id=provider_id, api_key_configured=True,
    )


@pytest.mark.parametrize("provider_id", ["gemini", "custom"])
@pytest.mark.parametrize("body", [PER_MINUTE, PER_MINUTE_TOKENS, NO_DETAILS], ids=["requests", "tokens", "no_details"])
def test_a_gemini_per_minute_limit_says_wait_not_top_up(body, provider_id):
    payload = _payload(body, provider_id)
    assert payload["diagnostic_code"] == "GEMINI_RATE_LIMIT"
    assert payload["retryable"] is True
    assert "充值" not in payload["error"]
    assert "一分钟" in payload["error"]


@pytest.mark.parametrize("provider_id", ["gemini", "custom"])
@pytest.mark.parametrize("body", [PER_DAY, PER_MINUTE_AND_DAY], ids=["per_day", "minute_and_day"])
def test_a_gemini_daily_free_limit_says_tomorrow_or_another_model(body, provider_id):
    payload = _payload(body, provider_id)
    assert payload["diagnostic_code"] == "GEMINI_DAILY_LIMIT"
    assert payload["retryable"] is False
    assert "充值" not in payload["error"]
    assert "今天" in payload["error"]
    assert "换用其他模型" in payload["error"]


def test_openai_running_out_of_quota_still_says_top_up():
    body = (
        '{"error":{"message":"You exceeded your current quota, please check your plan and billing details.",'
        '"type":"insufficient_quota","code":"insufficient_quota"}}'
    )
    payload = _payload(body, "openai")
    assert payload["diagnostic_code"] == "QUOTA_EXCEEDED"
    assert payload["retryable"] is False


@pytest.mark.parametrize("provider_id", ["gemini", "custom"])
@pytest.mark.parametrize(
    ("body", "expected_code", "expected_retryable"),
    [
        (SHORT_NO_DETAILS, "GEMINI_RATE_LIMIT", True),
        (SHORT_PER_DAY_DETAILS, "GEMINI_DAILY_LIMIT", False),
    ],
    ids=["short_no_details", "short_per_day_details"],
)
def test_gemini_resource_exhausted_without_metric_line_is_not_empty_balance(
    body, provider_id, expected_code, expected_retryable,
):
    payload = _payload(body, provider_id)
    assert payload["diagnostic_code"] == expected_code
    assert payload["retryable"] is expected_retryable
    assert "充值" not in payload["error"]


def test_gemini_classic_resource_exhausted_and_relay_billing_429():
    classic = _payload(CLASSIC_RESOURCE_EXHAUSTED, "gemini")
    assert classic["diagnostic_code"] == "GEMINI_RATE_LIMIT"
    assert classic["retryable"] is True
    assert "充值" not in classic["error"]

    relay_empty = _payload(
        '{"error":{"message":"You exceeded your current quota, please check your plan and billing details.","code":"insufficient_quota"}}',
        "gemini",
    )
    assert relay_empty["diagnostic_code"] == "QUOTA_EXCEEDED"
    assert relay_empty["retryable"] is False
