"""Tests for pacing, tier-aware rate-limit waits and page-aware errors.

No network: responses and sessions are fakes. Every test injects a no-op
sleep or a zero-interval limiter, so the suite never waits for real.
"""

from __future__ import annotations

import json

import pytest
from ads_meta import endpoints, http
from ads_meta.errors import Outcome, classify_response
from ads_meta.http import RateLimiter, execute_with_retry


class FakeResponse:
    def __init__(self, status_code, body, headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    def json(self):
        return self._body


RATE_LIMIT_BODY = {"error": {"code": 17, "message": "User request limit reached",
                             "is_transient": False}}

DEV_TIER_ZEROS = {"x-ad-account-usage": json.dumps(
    {"acc_id_util_pct": 0, "reset_time_duration": 0,
     "ads_api_access_tier": "development_access"})}


# --- errors: how long a rate limit asks us to wait ---------------------------

def test_dev_tier_without_estimate_waits_block_time():
    verdict = classify_response(FakeResponse(400, RATE_LIMIT_BODY, DEV_TIER_ZEROS))
    assert verdict.outcome is Outcome.RETRYABLE
    assert verdict.retry_after == 300.0


def test_standard_tier_without_estimate_waits_block_time():
    headers = {"x-ad-account-usage": json.dumps(
        {"acc_id_util_pct": 0, "reset_time_duration": 0,
         "ads_api_access_tier": "standard_access"})}
    assert classify_response(FakeResponse(400, RATE_LIMIT_BODY, headers)).retry_after == 60.0


def test_missing_headers_assume_strictest_block():
    assert classify_response(FakeResponse(400, RATE_LIMIT_BODY)).retry_after == 300.0


def test_header_estimate_wins_and_minutes_become_seconds():
    headers = {
        "x-business-use-case-usage": json.dumps(
            {"123": [{"type": "ads_management", "estimated_time_to_regain_access": 12}]}),
        "x-ad-account-usage": json.dumps({"reset_time_duration": 120}),
    }
    assert classify_response(FakeResponse(400, RATE_LIMIT_BODY, headers)).retry_after == 720.0


def test_non_rate_limit_errors_carry_no_wait():
    body = {"error": {"code": 2, "message": "Service temporarily unavailable"}}
    assert classify_response(FakeResponse(500, body)).retry_after is None


# --- http: pacing and retry waits --------------------------------------------

def test_rate_limiter_sleeps_only_the_remaining_interval():
    now = [100.0]
    slept = []
    limiter = RateLimiter(6.0, clock=lambda: now[0])

    limiter.wait(slept.append)          # first call: no wait
    now[0] += 2.0
    limiter.wait(slept.append)          # 2 s later: waits the other 4 s
    assert slept == [pytest.approx(4.0)]


def test_retry_waits_the_tier_block_not_the_short_backoff():
    responses = iter([FakeResponse(400, RATE_LIMIT_BODY, DEV_TIER_ZEROS),
                      FakeResponse(200, {"data": []})])
    slept = []
    response = execute_with_retry(lambda: next(responses), limiter=RateLimiter(0),
                                  sleep=slept.append)
    assert response.status_code == 200
    assert len(slept) == 1 and 300.0 <= slept[0] <= 360.0


def test_wait_above_max_wait_fails_fast():
    calls = []

    def send():
        calls.append(1)
        return FakeResponse(400, RATE_LIMIT_BODY, DEV_TIER_ZEROS)

    with pytest.raises(RuntimeError, match="above max_wait"):
        execute_with_retry(send, max_wait=60.0, limiter=RateLimiter(0),
                           sleep=lambda s: None)
    assert len(calls) == 1              # no second call inside the block


# --- endpoints: the error says where pagination stopped ----------------------

class FakeSession:
    def __init__(self, responses):
        self._responses = iter(responses)

    def get(self, *args, **kwargs):
        return next(self._responses)


def test_pagination_error_names_page_and_rows(monkeypatch):
    monkeypatch.setattr(http, "_default_limiter", RateLimiter(0))
    page_1 = FakeResponse(200, {"data": [{"id": "1"}, {"id": "2"}],
                                "paging": {"next": "x", "cursors": {"after": "c1"}}})
    fatal = FakeResponse(400, {"error": {"code": 100, "message": "Invalid parameter"}})

    with pytest.raises(RuntimeError, match=r"Page 2 failed after 2 rows"):
        endpoints._paginate_result(FakeSession([page_1, fatal]), "https://x/ads", {}, {},
                                   max_attempts=1, timeout=(1, 1), debug=False)
