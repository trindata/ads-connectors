"""Tests for the robustness fixes: date slicing, window dates, timestamps,
typed exceptions and truncated pagination. No network.
"""

from __future__ import annotations

import pytest
from ads_meta import endpoints, http
from ads_meta.errors import (
    MetaApiError,
    MetaFatalError,
    MetaPaginationError,
    MetaRateLimitError,
    MetaRetriesExhaustedError,
)
from ads_meta.http import RateLimiter, execute_with_retry


class FakeResponse:
    def __init__(self, status_code, body, headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self._responses = iter(responses)

    def get(self, *args, **kwargs):
        return next(self._responses)


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    monkeypatch.setattr(http, "_default_limiter", RateLimiter(0))


def no_sleep(_seconds):
    pass


# --- _date_slicer ------------------------------------------------------------

def test_range_of_exactly_day_chunks_days_is_not_split():
    # 2026-01-01..2026-03-31 holds 90 days.
    assert endpoints._date_slicer(1, "2026-01-01", "2026-03-31", day_chunks=90) == [
        ("2026-01-01", "2026-03-31")]


def test_range_one_day_longer_is_split():
    # 91 days: before the fix this came back as a single 91-day window.
    assert endpoints._date_slicer(1, "2026-01-01", "2026-04-01", day_chunks=90) == [
        ("2026-01-01", "2026-03-31"), ("2026-04-01", "2026-04-01")]


def test_chunks_cover_range_without_gaps_or_overlap():
    chunks = endpoints._date_slicer(1, "2024-01-01", "2026-11-30", day_chunks=90)
    assert chunks[0][0] == "2024-01-01" and chunks[-1][1] == "2026-11-30"
    days = sum((endpoints.date.fromisoformat(b) - endpoints.date.fromisoformat(a)).days + 1
               for a, b in chunks)
    assert days == (endpoints.date(2026, 11, 30) - endpoints.date(2024, 1, 1)).days + 1
    assert all((endpoints.date.fromisoformat(b) - endpoints.date.fromisoformat(a)).days + 1 <= 90
               for a, b in chunks)


def test_helper_default_matches_public_function():
    import inspect
    public = inspect.signature(endpoints.fetch_meta_insights).parameters["day_chunks"].default
    assert endpoints._date_slicer.__defaults__ == (public,)


# --- _to_dataframe: window dates and timestamps ------------------------------

def test_malformed_window_date_fails_loud():
    rows = [{"ad_id": "1", "spend": "10", "date_start": "2026-09-01", "date_stop": "2026-09-01"},
            {"ad_id": "2", "spend": "5", "date_start": "01/09/2026", "date_stop": "2026-09-01"}]
    with pytest.raises(ValueError, match="window column 'date_start'"):
        endpoints._to_dataframe(rows, ["ad_id", "spend", "date_start", "date_stop"])


def test_missing_window_date_fails_loud():
    rows = [{"ad_id": "1", "spend": "10", "date_stop": "2026-09-01"}]
    with pytest.raises(ValueError, match="window column 'date_start'"):
        endpoints._to_dataframe(rows, ["ad_id", "spend", "date_start", "date_stop"])


def test_timestamps_with_mixed_offsets_become_utc():
    rows = [{"id": "1", "updated_time": "2026-08-04T10:00:00-0300"},
            {"id": "2", "updated_time": "2026-08-04T10:00:00+0000"}]
    df = endpoints._to_dataframe(rows, ["id", "updated_time"])
    assert str(df["updated_time"].dt.tz) == "UTC"
    assert df["updated_time"].iloc[0].hour == 13


def test_one_api_version_for_both_endpoints():
    import inspect
    for fn in (endpoints.fetch_meta_entities, endpoints.fetch_meta_insights):
        assert inspect.signature(fn).parameters["api_version"].default == endpoints.API_VERSION


# --- typed exceptions --------------------------------------------------------

def test_fatal_verdict_raises_meta_fatal_error():
    body = {"error": {"code": 190, "message": "Invalid OAuth access token"}}
    with pytest.raises(MetaFatalError) as info:
        execute_with_retry(lambda: FakeResponse(400, body), sleep=no_sleep)
    assert isinstance(info.value, RuntimeError)      # old handlers keep working
    assert info.value.verdict.status_code == 400


def test_still_throttled_at_the_end_raises_rate_limit_with_wait():
    body = {"error": {"code": 17, "message": "User request limit reached"}}
    with pytest.raises(MetaRateLimitError) as info:
        execute_with_retry(lambda: FakeResponse(400, body), max_attempts=1, sleep=no_sleep)
    assert info.value.retry_after == 300.0


def test_transient_failures_raise_retries_exhausted():
    with pytest.raises(MetaRetriesExhaustedError):
        execute_with_retry(lambda: FakeResponse(503, {}), max_attempts=2, sleep=no_sleep)


# --- pagination --------------------------------------------------------------

def test_next_page_without_cursor_raises_instead_of_truncating():
    page_1 = FakeResponse(200, {"data": [{"id": "1"}], "paging": {"next": "https://x?after="}})
    with pytest.raises(MetaPaginationError, match="no cursor; 1 rows"):
        endpoints._paginate_result(FakeSession([page_1]), "https://x/ads", {}, {},
                                   max_attempts=1, timeout=(1, 1), debug=False)


def test_page_failure_keeps_its_exception_type():
    page_1 = FakeResponse(200, {"data": [{"id": "1"}],
                                "paging": {"next": "x", "cursors": {"after": "c1"}}})
    throttled = FakeResponse(400, {"error": {"code": 17, "message": "limit"}})
    with pytest.raises(MetaRateLimitError, match="Page 2 failed after 1 rows") as info:
        endpoints._paginate_result(FakeSession([page_1, throttled]), "https://x/ads", {}, {},
                                   max_attempts=1, timeout=(1, 1), debug=False)
    assert info.value.retry_after == 300.0
    assert isinstance(info.value, MetaApiError)


# --- error detail, debug output, max_wait pass-through -----------------------

def test_reason_carries_subcode_user_message_and_trace_id():
    body = {"error": {"message": "Invalid parameter", "code": 100, "error_subcode": 1815001,
                      "error_user_title": "Cannot request deleted objects",
                      "error_user_msg": "Deleted objects are not supported on this endpoint",
                      "fbtrace_id": "AcDwZuKQ"}}
    with pytest.raises(MetaFatalError) as info:
        execute_with_retry(lambda: FakeResponse(400, body), sleep=no_sleep)
    message = str(info.value)
    for part in ("code 100", "subcode 1815001", "Cannot request deleted objects",
                 "Deleted objects are not supported", "fbtrace_id=AcDwZuKQ"):
        assert part in message


def test_reason_without_optional_fields_stays_short():
    body = {"error": {"message": "Invalid OAuth access token", "code": 190}}
    with pytest.raises(MetaFatalError, match=r"\(code 190\): Invalid OAuth access token$"):
        execute_with_retry(lambda: FakeResponse(400, body), sleep=no_sleep)


def test_debug_prints_body_of_failed_attempts(capsys):
    body = {"error": {"message": "Invalid parameter", "code": 100}}
    with pytest.raises(MetaFatalError):
        execute_with_retry(lambda: FakeResponse(400, body), debug=True, sleep=no_sleep)
    out = capsys.readouterr().out
    assert "status 400 body:" in out and "Invalid parameter" in out


def test_public_functions_pass_max_wait_through():
    throttled = FakeResponse(400, {"error": {"code": 17, "message": "limit"}})
    with pytest.raises(MetaRateLimitError, match="above max_wait=60s"):
        endpoints.fetch_meta_entities("token", "act_1", "ads", session=FakeSession([throttled]),
                                      max_attempts=3, max_wait=60.0)
