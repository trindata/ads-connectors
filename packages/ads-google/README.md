# ads-google

Google Ads connector: GAQL through `GoogleAdsService.SearchStream`, API v26
(`google-ads` 35.x).

```python
from ads_google import (fetch_google_entities, fetch_google_metrics,
                        fetch_google_query, load_client_from_env)

client = load_client_from_env()          # GOOGLE_ADS_* environment variables

costs = fetch_google_metrics(client, "1234567890", level="campaign",
                             since="2026-09-01", until="2026-09-30")
campaigns = fetch_google_entities(client, "1234567890", "campaign")
custom = fetch_google_query(client, "1234567890",
                            "SELECT campaign.id, metrics.conversions, segments.date "
                            "FROM campaign WHERE segments.date DURING LAST_30_DAYS")
```

## What it guarantees

- **Complete or loud:** the stream is consumed to the end inside each attempt.
  A failure mid-stream throws that attempt's rows away and retries from the
  start; the function never returns a truncated result.
- **Retry-aware:** quota errors wait the `retry_delay` Google sends (30 s when
  it sends none); internal and network errors back off; everything else fails
  at once. Exceptions are typed (`GoogleFatalError`, `GoogleRateLimitError`,
  `GoogleRetriesExhaustedError`), carry Google's `request_id` and chain the
  original exception. A quota wait above `max_wait` (the Basic-access daily
  quota asks for hours) raises `GoogleRateLimitError` with `retry_after` at once.
- **Lossless raw contract:** IDs as text, money as integer **micros**
  (`metrics_cost_micros = 1_500_000` is 1.50 in the account currency), counts
  as `Int64`, enums as names (`"PAUSED"`), `segments_date` parsed strictly.
  Dividing by 1,000,000 is a transformation-layer rule.
- **Schema even when empty:** a range with no data returns an empty DataFrame
  with the expected columns.
- **No silent typos:** GAQL rejects unknown fields, and that surfaces as
  `GoogleFatalError` naming the field.

Columns are the GAQL field paths with dots as underscores
(`campaign.id` -> `campaign_id`), plus `fetched_at` (UTC).

## Things to know

- **Dates are in the account's time zone.** `until` = today returns a partial
  day; compute "today" in the account's zone (stage 0 of the validation prints it).
- **Zero rows are omitted.** A campaign-day with no impressions and no cost
  does not come back.
- **No status filter on entities.** Paused and removed campaigns come back, so
  the dimension covers every ID in the metrics history.
- **Manager accounts:** when access goes through an MCC, set
  `GOOGLE_ADS_LOGIN_CUSTOMER_ID` to the MCC; `customer_id` is the client account.
- **API version:** Google sunsets each version about a year after release. Bump
  `API_VERSION` in `endpoints.py` together with the `google-ads` pin, then run
  the live validation.

## Tests

```bash
uv run pytest packages/ads-google          # offline unit tests
```

Live validation against the real API (about 6 queries):

```bash
export GOOGLE_ADS_DEVELOPER_TOKEN=... GOOGLE_ADS_CLIENT_ID=... \
       GOOGLE_ADS_CLIENT_SECRET=... GOOGLE_ADS_REFRESH_TOKEN=... \
       GOOGLE_ADS_USE_PROTO_PLUS=True GOOGLE_ADS_CUSTOMER_ID=1234567890
# plus GOOGLE_ADS_LOGIN_CUSTOMER_ID=... when going through a manager account
uv run python packages/ads-google/scripts/validate_live.py        # all stages
uv run python packages/ads-google/scripts/validate_live.py 2 3    # only 2 and 3
```
