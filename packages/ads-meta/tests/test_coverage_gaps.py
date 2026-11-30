"""Unit tests for paths not covered by test_rate_limits.py and test_robustness.py:
network failures, odd 200 responses, DataFrame conversion, input validation,
insights date columns and limiter configuration. No network.
"""

from __future__ import annotations

import pytest
import requests
from ads_meta import endpoints, http
from ads_meta.errors import (
    MetaFatalError,
    MetaRetriesExhaustedError,
    Outcome,
    classify_response,
)
from ads_meta.http import RateLimiter, configure_rate_limit, execute_with_retry


class FakeResponse:
    def __init__(self, status_code, body=None, headers=None, text=None, json_error=False):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.text = text
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not JSON")
        return self._body


class FakeSession:
    def __init__(self, responses):
        self._responses = iter(responses)
        self.calls = []

    def get(self, url, params=None, **kwargs):
        self.calls.append(dict(params or {}))
        return next(self._responses)


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    monkeypatch.setattr(http, "_default_limiter", RateLimiter(0))


def no_sleep(_seconds):
    pass


def scripted(*items):
    """send() that returns responses and raises exceptions, in order."""
    it = iter(items)

    def send():
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return item

    return send


# --- network failures --------------------------------------------------------

def test_network_error_then_success_returns_response():
    ok = FakeResponse(200, {"data": []})
    send = scripted(requests.ConnectionError("reset"), ok)
    assert execute_with_retry(send, max_attempts=3, sleep=no_sleep) is ok


def test_network_errors_until_exhausted_raise_retries_exhausted():
    send = scripted(*(requests.Timeout("slow") for _ in range(3)))
    with pytest.raises(MetaRetriesExhaustedError, match="network error") as info:
        execute_with_retry(send, max_attempts=3, sleep=no_sleep)
    assert isinstance(info.value.__cause__, requests.Timeout)


def test_network_error_after_a_retryable_response_reports_the_network_error():
    send = scripted(FakeResponse(503, {}), requests.ConnectionError("reset"))
    with pytest.raises(MetaRetriesExhaustedError, match="network error"):
        execute_with_retry(send, max_attempts=2, sleep=no_sleep)


def test_network_errors_use_short_backoff_not_tier_block():
    slept = []
    send = scripted(requests.ConnectionError("reset"), FakeResponse(200, {"data": []}))
    execute_with_retry(send, max_attempts=2, sleep=slept.append)
    assert len(slept) == 1 and slept[0] <= 45


# --- odd responses -----------------------------------------------------------

def test_200_with_error_body_is_judged_by_the_error():
    body = {"error": {"code": 190, "message": "Invalid OAuth access token"}}
    with pytest.raises(MetaFatalError, match="code 190"):
        execute_with_retry(scripted(FakeResponse(200, body)), sleep=no_sleep)


def test_200_with_non_json_body_is_fatal():
    verdict = classify_response(FakeResponse(200, json_error=True))
    assert verdict.outcome is Outcome.FATAL and "non-JSON" in verdict.reason


def test_503_without_json_body_is_retryable_with_backoff():
    verdict = classify_response(FakeResponse(503, json_error=True))
    assert verdict.outcome is Outcome.RETRYABLE and verdict.retry_after is None


def test_404_html_page_is_fatal():
    verdict = classify_response(FakeResponse(404, json_error=True))
    assert verdict.outcome is Outcome.FATAL


def test_429_without_meta_body_waits_like_a_rate_limit():
    verdict = classify_response(FakeResponse(429, json_error=True))
    assert verdict.outcome is Outcome.RETRYABLE and verdict.retry_after == 300.0


def test_malformed_usage_header_falls_back_to_strictest_block():
    headers = {"x-ad-account-usage": "{not json", "x-business-use-case-usage": "[]"}
    body = {"error": {"code": 17, "message": "limit"}}
    assert classify_response(FakeResponse(400, body, headers)).retry_after == 300.0


# --- _to_dataframe -----------------------------------------------------------

def test_budgets_stay_in_the_api_minor_unit_as_integers():
    rows = [{"id": "1", "daily_budget": "5000", "lifetime_budget": "0", "budget_remaining": "1234"},
            {"id": "2"}]   # CBO ad set: Meta omits the budget fields
    columns = ["id", "daily_budget", "lifetime_budget", "budget_remaining"]
    df = endpoints._to_dataframe(rows, columns)
    assert str(df["daily_budget"].dtype) == "Int64"
    assert df.loc[0, "daily_budget"] == 5000          # cents, not 50.0
    assert df.loc[0, "budget_remaining"] == 1234
    assert df["daily_budget"].isna().iloc[1]          # missing stays missing, not 0


def test_fractional_budget_fails_loud():
    rows = [{"id": "1", "daily_budget": "50.5"}]
    with pytest.raises(ValueError, match="not integers"):
        endpoints._to_dataframe(rows, ["id", "daily_budget"])


def test_spend_is_an_exact_decimal():
    from decimal import Decimal
    rows = [{"ad_id": "1", "spend": "0.10", "date_start": "2026-09-01", "date_stop": "2026-09-01"},
            {"ad_id": "2", "spend": "0.20", "date_start": "2026-09-01", "date_stop": "2026-09-01"}]
    df = endpoints._to_dataframe(rows, ["ad_id", "spend", "date_start", "date_stop"])
    assert df.loc[0, "spend"] == Decimal("0.10")
    assert df["spend"].sum() == Decimal("0.30")       # 0.1 + 0.2 != 0.3 in float


def test_counts_are_integers():
    rows = [{"ad_id": "1", "spend": "1", "impressions": "1500", "clicks": "12",
             "date_start": "2026-09-01", "date_stop": "2026-09-01"}]
    df = endpoints._to_dataframe(rows, ["ad_id", "spend", "impressions", "clicks",
                                        "date_start", "date_stop"])
    assert str(df["impressions"].dtype) == "Int64" and df.loc[0, "clicks"] == 12


def test_unparseable_spend_fails_loud():
    rows = [{"ad_id": "1", "spend": "12.50", "date_start": "2026-09-01", "date_stop": "2026-09-01"},
            {"ad_id": "2", "spend": "n/a", "date_start": "2026-09-01", "date_stop": "2026-09-01"}]
    with pytest.raises(ValueError, match="'spend'"):
        endpoints._to_dataframe(rows, ["ad_id", "spend", "date_start", "date_stop"])


def test_missing_spend_stays_missing_instead_of_failing():
    rows = [{"ad_id": "1", "date_start": "2026-09-01", "date_stop": "2026-09-01"}]
    df = endpoints._to_dataframe(rows, ["ad_id", "spend", "date_start", "date_stop"])
    assert df["spend"].isna().all()


def test_ids_stay_strings():
    rows = [{"ad_id": "120254230186930155", "spend": "1", "date_start": "2026-09-01",
             "date_stop": "2026-09-01"}]
    df = endpoints._to_dataframe(rows, ["ad_id", "spend", "date_start", "date_stop"])
    assert df.loc[0, "ad_id"] == "120254230186930155"


def test_empty_result_keeps_the_requested_schema():
    df = endpoints._to_dataframe([], ["id", "name", "daily_budget"])
    assert df.empty and list(df.columns) == ["id", "name", "daily_budget"]


def test_unrequested_keys_are_dropped():
    rows = [{"id": "1", "name": "x", "surprise": "y"}]
    assert list(endpoints._to_dataframe(rows, ["id", "name"]).columns) == ["id", "name"]


# --- input validation (no request is spent) ----------------------------------

def test_account_without_act_prefix_is_rejected_before_any_request():
    session = FakeSession([])
    with pytest.raises(ValueError, match="act_"):
        endpoints.fetch_meta_entities("t", "123", "ads", session=session)
    with pytest.raises(ValueError, match="act_"):
        endpoints.fetch_meta_insights("t", "123", since="2026-09-01", until="2026-09-02",
                                      session=session)
    assert session.calls == []


def test_unknown_edge_is_rejected():
    with pytest.raises(ValueError, match="invalid edge"):
        endpoints.fetch_meta_entities("t", "act_1", "creatives", session=FakeSession([]))


def test_status_not_valid_for_edge_is_rejected():
    with pytest.raises(ValueError, match="ADSET_PAUSED"):
        endpoints.fetch_meta_entities("t", "act_1", "campaigns",
                                      status_inclusion=["ADSET_PAUSED"], session=FakeSession([]))


def test_reversed_dates_and_bad_level_are_rejected():
    with pytest.raises(ValueError, match="cannot be later"):
        endpoints.fetch_meta_insights("t", "act_1", since="2026-09-30", until="2026-09-01",
                                      session=FakeSession([]))
    with pytest.raises(ValueError, match="invalid level"):
        endpoints.fetch_meta_insights("t", "act_1", level="creative", since="2026-09-01",
                                      until="2026-09-02", session=FakeSession([]))


def test_entities_send_the_edge_status_filter():
    session = FakeSession([FakeResponse(200, {"data": []})])
    endpoints.fetch_meta_entities("t", "act_1", "ads", session=session)
    sent = session.calls[0]["effective_status"]
    assert "ADSET_PAUSED" in sent and "DELETED" not in sent


# --- insights: date columns and windows --------------------------------------

def insight_row(ad_id, day):
    return {"ad_id": ad_id, "spend": "1.00", "date_start": day, "date_stop": day}


def test_insights_add_window_dates_even_when_not_requested():
    session = FakeSession([FakeResponse(200, {"data": [insight_row("1", "2026-09-01")]})])
    df = endpoints.fetch_meta_insights("t", "act_1", fields=["ad_id", "spend"],
                                       since="2026-09-01", until="2026-09-01", session=session)
    assert list(df.columns) == ["ad_id", "spend", "date_start", "date_stop", "fetched_at"]


def test_insights_do_not_duplicate_requested_window_dates():
    session = FakeSession([FakeResponse(200, {"data": [insight_row("1", "2026-09-01")]})])
    df = endpoints.fetch_meta_insights("t", "act_1", fields=["ad_id", "date_start", "spend"],
                                       since="2026-09-01", until="2026-09-01", session=session)
    assert list(df.columns).count("date_start") == 1


def test_insights_request_one_time_range_per_window_and_join_them():
    pages = [FakeResponse(200, {"data": [insight_row("1", "2026-01-01")]}),
             FakeResponse(200, {"data": [insight_row("1", "2026-04-01")]})]
    session = FakeSession(pages)
    df = endpoints.fetch_meta_insights("t", "act_1", since="2026-01-01", until="2026-04-01",
                                       fields=["ad_id", "spend"], session=session)
    ranges = [c["time_range"] for c in session.calls]
    assert ranges == ['{"since":"2026-01-01","until":"2026-03-31"}',
                      '{"since":"2026-04-01","until":"2026-04-01"}']
    assert len(df) == 2 and df["fetched_at"].nunique() == 1


def test_all_days_is_never_chunked():
    session = FakeSession([FakeResponse(200, {"data": []})])
    endpoints.fetch_meta_insights("t", "act_1", time_increment="all_days",
                                  since="2024-01-01", until="2026-11-30", session=session)
    assert len(session.calls) == 1


# --- limiter configuration ---------------------------------------------------

def test_negative_intervals_are_rejected():
    with pytest.raises(ValueError):
        RateLimiter(-1)
    with pytest.raises(ValueError):
        configure_rate_limit(-1)


def test_configure_rate_limit_changes_the_process_wide_limiter(monkeypatch):
    limiter = RateLimiter(6.0)
    monkeypatch.setattr(http, "_default_limiter", limiter)
    configure_rate_limit(1.5)
    assert limiter.min_interval == 1.5


def test_first_request_never_waits():
    slept = []
    RateLimiter(60.0).wait(slept.append)
    assert slept == []


# --- fields the API silently ignores -----------------------------------------

def test_field_missing_from_every_row_warns():
    from ads_meta import MetaFieldWarning
    session = FakeSession([FakeResponse(200, {"data": [{"id": "1", "name": "x"}]})])
    with pytest.warns(MetaFieldWarning, match="campo_que_nao_existe"):
        df = endpoints.fetch_meta_entities("t", "act_1", "campaigns",
                                           fields=["id", "name", "campo_que_nao_existe"],
                                           session=session)
    assert df["campo_que_nao_existe"].isna().all()


def test_field_present_in_some_row_does_not_warn(recwarn):
    rows = [{"id": "1", "name": "x"},
            {"id": "2", "name": "y", "stop_time": "2026-09-01T00:00:00-0300"}]
    session = FakeSession([FakeResponse(200, {"data": rows})])
    endpoints.fetch_meta_entities("t", "act_1", "campaigns", fields=["id", "name", "stop_time"],
                                  session=session)
    assert not [w for w in recwarn if "never came back" in str(w.message)]


def test_empty_result_does_not_warn(recwarn):
    session = FakeSession([FakeResponse(200, {"data": []})])
    endpoints.fetch_meta_entities("t", "act_1", "ads", session=session)
    assert not [w for w in recwarn if "never came back" in str(w.message)]


def test_insights_warn_about_missing_metric():
    from ads_meta import MetaFieldWarning
    rows = [{"ad_id": "1", "spend": "1", "date_start": "2026-09-01", "date_stop": "2026-09-01"}]
    session = FakeSession([FakeResponse(200, {"data": rows})])
    with pytest.warns(MetaFieldWarning, match="spned"):
        endpoints.fetch_meta_insights("t", "act_1", fields=["ad_id", "spend", "spned"],
                                      since="2026-09-01", until="2026-09-01", session=session)


def test_optional_field_absent_everywhere_does_not_warn(recwarn):
    # No campaign uses a lifetime budget: Meta omits the field from every row.
    rows = [{"id": "1", "name": "x", "daily_budget": "5000"}]
    session = FakeSession([FakeResponse(200, {"data": rows})])
    endpoints.fetch_meta_entities("t", "act_1", "campaigns",
                                  fields=["id", "name", "daily_budget", "lifetime_budget"],
                                  session=session)
    assert not [w for w in recwarn if "never came back" in str(w.message)]
