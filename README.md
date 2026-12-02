# ads-connectors

Extraction connectors for ad platforms, one installable package per platform.
Each connector reads from the platform API and returns typed DataFrames; it
never writes anywhere. Loading, orchestration and transformation live in their
own layers.

| Package | Platform | Status |
| --- | --- | --- |
| [`ads-meta`](packages/ads-meta) | Meta Ads (Graph API v27.0) | Validated against Ads Manager |
| [`ads-google`](packages/ads-google) | Google Ads (API v26, GAQL) | Unit-tested; live validation pending |

## Layout

```
packages/
  ads-meta/
    src/ads_meta/     # connector code
    tests/            # unit tests, no network
    scripts/          # live validation against the real API (manual)
```

Each package has its own `pyproject.toml` and dependencies, so installing one
connector never pulls another platform's SDK. Code shared by more than one
connector moves to an `ads-core` package once a second connector needs it.

## Development

```bash
uv sync --all-packages       # install every connector and the dev tools
uv run pytest                # unit tests for every package (offline)
uv run ruff check .          # lint
```

## Principles

- **Complete or loud.** A connector returns the full result or raises; never a
  partial result that looks complete.
- **Lossless raw.** Connectors only make conversions that lose nothing (exact
  decimals, integers, strict dates, UTC). Business rules such as currency units
  belong to the transformation layer.
- **No secrets, no real data in the repo.** Credentials come from environment
  variables; tests use synthetic data.
