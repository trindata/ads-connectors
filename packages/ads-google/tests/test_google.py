"""Offline tests for ads-google: raw contract, query building, error
classification and retry. Built on the library's real proto types, with a fake
GoogleAdsService instead of the network. No real data.
"""

from __future__ import annotations

import importlib
from datetime import timedelta
from decimal import Decimal

import grpc
import pandas as pd
import pytest
from ads_google import (
    GoogleFatalError,
    GoogleRateLimitError,
    GoogleRetriesExhaustedError,
    Outcome,
    classify_exception,
    fetch_google_entities,
    fetch_google_metrics,
    fetch_google_query,
)
from ads_google import retry as retry_module
from ads_google.endpoints import API_VERSION
from ads_google.retry import execute_with_retry
from google.ads.googleads.errors import GoogleAdsException
from google.auth import exceptions as auth_exceptions


def _types(module: str):
    return importlib.import_module(f"google.ads.googleads.{API_VERSION}.{module}")


svc = _types("services.types.google_ads_service")
err_types = _types("errors.types.errors")
quota_error = _types("errors.types.quota_error")
internal_error = _types("errors.types.internal_error")
query_error = _types("errors.types.query_error")
campaign_status = _types("enums.types.campaign_status")
ad_group_type = _types("enums.types.ad_group_type")

CUSTOMER = "1234567890"
BIG_ID = 23_456_789_012_345_678  # beyond float64's exact integer range


# ==============================================================================
# Fakes
# ==============================================================================


class FakeService:
    """GoogleAdsService stand-in. Each call pops the next outcome: a list of
    batches, or an exception (raised up front or mid-stream)."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.queries: list[str] = []

    def search_stream(self, *, customer_id, query):
        self.queries.append(query)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return iter(outcome)


class MidStreamFailure:
    """A stream that yields some batches, then fails."""

    def __init__(self, batches, exc):
        self.batches, self.exc = batches, exc

    def __iter__(self):
        yield from self.batches
        raise self.exc


class FakeClient:
    def __init__(self, service, use_proto_plus=True):
        self.service = service
        self.use_proto_plus = use_proto_plus
        self.versions: list[str] = []

    def get_service(self, name, version=None):
        assert name == "GoogleAdsService"
        self.versions.append(version)
        return self.service


class FakeRpcError(grpc.RpcError):
    def __init__(self, code, details="boom"):
        self._code, self._details = code, details

    def code(self):
        return self._code

    def details(self):
        return self._details


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda _s: None)


def campaign_row(cid=BIG_ID, name="Brand", cost=1_500_000, day="2026-09-01",
                 impressions=10, clicks=2):
    row = svc.GoogleAdsRow()
    row.campaign.id = cid
    row.campaign.name = name
    row.metrics.cost_micros = cost
    row.metrics.impressions = impressions
    row.metrics.clicks = clicks
    row.segments.date = day
    return row


def batch(*rows):
    return svc.SearchGoogleAdsStreamResponse(results=list(rows))


def ads_exception(*errors, request_id="req-1", code=grpc.StatusCode.INVALID_ARGUMENT):
    failure = err_types.GoogleAdsFailure(errors=list(errors))
    return GoogleAdsException(FakeRpcError(code), None, failure, request_id)


def quota(name="RESOURCE_TEMPORARILY_EXHAUSTED", delay_s=None):
    details = None
    if delay_s is not None:
        details = err_types.ErrorDetails(
            quota_error_details=err_types.QuotaErrorDetails(
                retry_delay=timedelta(seconds=delay_s)))
    return err_types.GoogleAdsError(
        error_code=err_types.ErrorCode(
            quota_error=getattr(quota_error.QuotaErrorEnum.QuotaError, name)),
        message="Too many requests.",
        details=details,
    )


def internal(name="TRANSIENT_ERROR"):
    return err_types.GoogleAdsError(
        error_code=err_types.ErrorCode(
            internal_error=getattr(internal_error.InternalErrorEnum.InternalError, name)),
        message="Internal error.",
    )


def bad_field():
    return err_types.GoogleAdsError(
        error_code=err_types.ErrorCode(
            query_error=query_error.QueryErrorEnum.QueryError.UNRECOGNIZED_FIELD),
        message="Unrecognized field in the query: 'campaign.nme'.",
    )


# ==============================================================================
# Raw contract
# ==============================================================================


def test_metrics_raw_contract():
    service = FakeService([batch(campaign_row(), campaign_row(cost=0, day="2026-09-02"))])
    df = fetch_google_metrics(FakeClient(service), CUSTOMER,
                              since="2026-09-01", until="2026-09-02")

    assert list(df.columns) == ["campaign_id", "campaign_name", "metrics_cost_micros",
                                "metrics_impressions", "metrics_clicks",
                                "segments_date", "fetched_at"]
    # IDs as exact text, never through a float.
    assert df["campaign_id"].tolist() == [str(BIG_ID)] * 2
    # Money stays in integer micros: no division, no rounding.
    assert str(df["metrics_cost_micros"].dtype) == "Int64"
    assert df["metrics_cost_micros"].tolist() == [1_500_000, 0]
    assert str(df["metrics_impressions"].dtype) == "Int64"
    assert df["segments_date"].tolist() == [pd.Timestamp("2026-09-01"),
                                            pd.Timestamp("2026-09-02")]
    assert df["fetched_at"].dt.tz is not None


def test_micros_convert_exactly_downstream():
    # The contract exists so this division is exact in the transformation layer.
    service = FakeService([batch(campaign_row(cost=123_456_789))])
    df = fetch_google_metrics(FakeClient(service), CUSTOMER,
                              since="2026-09-01", until="2026-09-01")
    assert Decimal(int(df["metrics_cost_micros"][0])) / 1_000_000 == Decimal("123.456789")


def test_rows_across_batches_are_concatenated():
    service = FakeService([batch(campaign_row(day="2026-09-01")),
                           batch(campaign_row(day="2026-09-02"),
                                 campaign_row(day="2026-09-03"))])
    df = fetch_google_metrics(FakeClient(service), CUSTOMER,
                              since="2026-09-01", until="2026-09-03")
    assert len(df) == 3


def test_empty_result_keeps_schema():
    service = FakeService([])
    df = fetch_google_metrics(FakeClient(service), CUSTOMER,
                              since="2026-09-01", until="2026-09-30")
    assert df.empty
    assert "metrics_cost_micros" in df.columns and "segments_date" in df.columns


def test_entities_enums_become_names_and_type_field_is_read():
    camp = svc.GoogleAdsRow()
    camp.campaign.id = 42
    camp.campaign.name = "Removida"
    camp.campaign.status = campaign_status.CampaignStatusEnum.CampaignStatus.REMOVED
    service = FakeService([batch(camp)])
    df = fetch_google_entities(FakeClient(service), CUSTOMER, "campaign",
                               fields=["campaign.id", "campaign.name", "campaign.status"])
    assert df["campaign_status"].tolist() == ["REMOVED"]
    assert df["campaign_id"].tolist() == ["42"]
    # No status filter: removed entities stay visible.
    assert "WHERE" not in service.queries[0]

    grp = svc.GoogleAdsRow()
    grp.ad_group.id = 7
    grp.ad_group.type_ = ad_group_type.AdGroupTypeEnum.AdGroupType.SEARCH_STANDARD
    service = FakeService([batch(grp)])
    df = fetch_google_entities(FakeClient(service), CUSTOMER, "ad_group",
                               fields=["ad_group.id", "ad_group.type"])
    assert df["ad_group_type"].tolist() == ["SEARCH_STANDARD"]


def test_malformed_date_fails_loud():
    service = FakeService([batch(campaign_row(day="01/09/2026"))])
    with pytest.raises(ValueError, match="segments_date"):
        fetch_google_metrics(FakeClient(service), CUSTOMER,
                             since="2026-09-01", until="2026-09-01")


# ==============================================================================
# Query building and input validation
# ==============================================================================


def test_metrics_query_and_pinned_version():
    service = FakeService([])
    client = FakeClient(service)
    fetch_google_metrics(client, CUSTOMER, level="ad_group",
                         since="2024-01-01", until="2026-11-30")
    query = service.queries[0]
    assert "FROM ad_group " in query
    assert "segments.date BETWEEN '2024-01-01' AND '2026-11-30'" in query
    assert query.count("segments.date") == 2  # selected once, filtered once
    assert client.versions == [API_VERSION]


@pytest.mark.parametrize("customer_id", ["123-456-7890", "123", 1234567890, ""])
def test_customer_id_must_be_ten_digits(customer_id):
    with pytest.raises(ValueError, match="10 digits"):
        fetch_google_entities(FakeClient(FakeService()), customer_id, "campaign")


@pytest.mark.parametrize("since, until", [("2026-09-30", "2026-09-01"),
                                          ("2026-9-1", "2026-09-30"),
                                          ("2026-09-01", "2026-02-30")])
def test_bad_dates_rejected(since, until):
    with pytest.raises(ValueError):
        fetch_google_metrics(FakeClient(FakeService()), CUSTOMER, since=since, until=until)


def test_field_injection_rejected():
    with pytest.raises(ValueError, match="invalid GAQL field"):
        fetch_google_entities(FakeClient(FakeService()), CUSTOMER, "campaign",
                              fields=["campaign.id FROM customer --"])


def test_unknown_level_and_resource_rejected():
    with pytest.raises(ValueError, match="level"):
        fetch_google_metrics(FakeClient(FakeService()), CUSTOMER, level="keyword",
                             since="2026-09-01", until="2026-09-01")
    with pytest.raises(ValueError, match="resource"):
        fetch_google_entities(FakeClient(FakeService()), CUSTOMER, "campaigns")


def test_client_without_proto_plus_rejected():
    with pytest.raises(ValueError, match="use_proto_plus"):
        fetch_google_query(FakeClient(FakeService(), use_proto_plus=False), CUSTOMER,
                           "SELECT campaign.id FROM campaign")


def test_raw_query_columns_follow_select_order():
    service = FakeService([batch(campaign_row())])
    df = fetch_google_query(FakeClient(service), CUSTOMER,
                            "select segments.date, campaign.id\nfrom campaign "
                            "where segments.date during LAST_7_DAYS")
    assert list(df.columns) == ["segments_date", "campaign_id", "fetched_at"]


# ==============================================================================
# Error classification
# ==============================================================================


def test_quota_uses_google_retry_delay():
    verdict = classify_exception(ads_exception(quota(delay_s=45)))
    assert verdict.outcome is Outcome.RETRYABLE
    assert verdict.retry_after == 45
    assert verdict.request_id == "req-1"


def test_quota_without_delay_uses_default():
    verdict = classify_exception(ads_exception(quota("RESOURCE_EXHAUSTED")))
    assert verdict.outcome is Outcome.RETRYABLE and verdict.retry_after == 30


def test_transient_internal_error_is_retryable_without_quota_wait():
    verdict = classify_exception(ads_exception(internal()))
    assert verdict.outcome is Outcome.RETRYABLE and verdict.retry_after is None


def test_one_fatal_error_makes_the_failure_fatal():
    verdict = classify_exception(ads_exception(internal(), bad_field()))
    assert verdict.outcome is Outcome.FATAL
    assert "query_error.UNRECOGNIZED_FIELD" in verdict.reason
    assert "campaign.nme" in verdict.reason and "req-1" in verdict.reason


def test_quota_error_that_needs_a_person_is_fatal():
    verdict = classify_exception(ads_exception(quota("ACCESS_PROHIBITED")))
    assert verdict.outcome is Outcome.FATAL


@pytest.mark.parametrize("code, outcome", [
    (grpc.StatusCode.UNAVAILABLE, Outcome.RETRYABLE),
    (grpc.StatusCode.DEADLINE_EXCEEDED, Outcome.RETRYABLE),
    (grpc.StatusCode.UNAUTHENTICATED, Outcome.FATAL),
    (grpc.StatusCode.PERMISSION_DENIED, Outcome.FATAL),
])
def test_bare_grpc_errors(code, outcome):
    assert classify_exception(FakeRpcError(code)).outcome is outcome


def test_auth_errors():
    assert classify_exception(auth_exceptions.RefreshError("invalid_grant")).outcome \
        is Outcome.FATAL
    assert classify_exception(auth_exceptions.TransportError("dns")).outcome \
        is Outcome.RETRYABLE


def test_unknown_exception_is_fatal():
    assert classify_exception(KeyError("x")).outcome is Outcome.FATAL


# ==============================================================================
# Retry behaviour through the public functions
# ==============================================================================


def test_mid_stream_failure_retries_from_scratch_without_duplicates():
    first = MidStreamFailure([batch(campaign_row(day="2026-09-01"))],
                             FakeRpcError(grpc.StatusCode.UNAVAILABLE))
    second = [batch(campaign_row(day="2026-09-01"), campaign_row(day="2026-09-02"))]
    service = FakeService(first, second)
    df = fetch_google_metrics(FakeClient(service), CUSTOMER,
                              since="2026-09-01", until="2026-09-02")
    assert len(df) == 2  # the first attempt's row is not kept twice
    assert len(service.queries) == 2


def test_fatal_error_is_not_retried():
    service = FakeService(ads_exception(bad_field()), [])
    with pytest.raises(GoogleFatalError) as info:
        fetch_google_entities(FakeClient(service), CUSTOMER, "campaign")
    assert len(service.queries) == 1
    assert info.value.request_id == "req-1"
    assert isinstance(info.value.__cause__, GoogleAdsException)


def test_retries_exhausted():
    service = FakeService(*[FakeRpcError(grpc.StatusCode.UNAVAILABLE)] * 3)
    with pytest.raises(GoogleRetriesExhaustedError):
        fetch_google_entities(FakeClient(service), CUSTOMER, "campaign", max_attempts=3)


def test_quota_wait_above_max_wait_fails_fast():
    # Basic-access daily quota: Google asks to come back in hours.
    service = FakeService(ads_exception(quota("RESOURCE_EXHAUSTED", delay_s=6 * 3600)))
    with pytest.raises(GoogleRateLimitError) as info:
        fetch_google_entities(FakeClient(service), CUSTOMER, "campaign")
    assert info.value.retry_after == 6 * 3600
    assert len(service.queries) == 1


def test_quota_waits_what_google_asks():
    waits: list[float] = []
    outcomes = iter([ads_exception(quota(delay_s=40)), "ok"])

    def operation():
        value = next(outcomes)
        if isinstance(value, BaseException):
            raise value
        return value

    assert execute_with_retry(operation, sleep=waits.append) == "ok"
    assert len(waits) == 1 and 40 <= waits[0] <= 48


def test_still_throttled_at_the_end_is_a_rate_limit_error():
    service = FakeService(*[ads_exception(quota(delay_s=1))] * 2)
    with pytest.raises(GoogleRateLimitError):
        fetch_google_entities(FakeClient(service), CUSTOMER, "campaign", max_attempts=2)
