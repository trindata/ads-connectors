# ads-meta

Meta Ads connector for the Graph API (v27.0).

```python
from ads_meta import fetch_meta_insights, fetch_meta_entities

insights = fetch_meta_insights(token, "act_123", level="ad", time_increment=1,
                               since="2026-09-01", until="2026-09-30")
ads = fetch_meta_entities(token, "act_123", "ads")
```

## What it guarantees

- **Complete or loud:** every page or nothing; a next page without a cursor,
  a malformed date or a non-numeric metric raises instead of returning less.
- **Paced:** at least 6 s between requests across the whole process (Marketing
  API development tier). Lower it with `configure_rate_limit()` after a tier
  upgrade.
- **Retry-aware:** rate limits wait the tier's block time; transient failures
  back off; everything else fails at once. Exceptions are typed
  (`MetaFatalError`, `MetaRateLimitError`, `MetaRetriesExhaustedError`,
  `MetaPaginationError`) so an orchestrator knows whether to retry.
- **Lossless raw contract:** IDs as text, `spend` as exact `Decimal`, counts and
  budgets as integers (budgets in the currency's minor unit), window dates
  strict, timestamps in UTC.
- **No silent typos:** a requested field that never comes back raises
  `MetaFieldWarning`.

## Tests

```bash
uv run pytest packages/ads-meta            # offline unit tests
```

Live validation against the real API (spends ~50 calls, ~6 min). It needs the
`validation` extras (pyarrow, openpyxl):

```bash
uv sync --all-packages --all-extras
export META_ACCESS_TOKEN=...  META_AD_ACCOUNT_ID=act_...
uv run python packages/ads-meta/scripts/validate_live.py        # all stages
uv run python packages/ads-meta/scripts/validate_live.py 4 5    # only 4 and 5
```
