# trindata-connectors

A toolkit of separately installable packages for data pipelines. Each pipeline
installs only the packages it uses: sources that extract from a platform, sinks
that load into a destination. Orchestration and transformation live in their
own layers.

## Roles

- **Source:** reads one platform's API and returns typed DataFrames. Never
  writes anywhere.
- **Sink:** receives DataFrames plus an explicit schema and writes them to one
  destination. Never calls a source platform's API and never applies business
  rules.
- **Boundary:** no package imports another package from this repo; the
  contract between them is a DataFrame plus a schema. Code shared by two or
  more packages moves to a `core` package only once a second package needs it.

| Package | Role | Platform | Status |
| --- | --- | --- | --- |
| [`ads-meta`](packages/ads-meta) | Source | Meta Ads (Graph API v27.0) | Validated against Ads Manager |
| [`ads-google`](packages/ads-google) | Source | Google Ads (API v26, GAQL) | Validated against the live API |
| [`bq-loader`](packages/bq-loader) | Sink | BigQuery | Unit-tested; live validation pending |
| [`crm-hubspot`](packages/crm-hubspot) | Source | HubSpot (UI exports via Playwright) | Ported from the legacy service; live validation pending |

## Naming

- Sources: `<domain>-<platform>` (`ads-meta`, `ads-google`, `crm-hubspot`).
- Sinks: `<destination>-loader` (`bq-loader`).
- Distribution names are kebab-case; import names are snake_case (`ads_meta`).

## Layout

```
packages/
  ads-meta/
    src/ads_meta/       # package code
    tests/              # unit tests, no network
    scripts/            # live validation against the real API (manual)
  ads-google/
    src/ads_google/
    tests/
    scripts/
  bq-loader/
    src/bq_loader/
    tests/
    scripts/
```

Each package has its own `pyproject.toml` and dependencies.

## Installation (consumers)

Install from Git, pointing at the package's subdirectory:

```bash
uv add "ads-meta @ git+https://github.com/trindata/trindata-connectors@v0.1.0#subdirectory=packages/ads-meta"
uv add "ads-google @ git+https://github.com/trindata/trindata-connectors@v0.1.0#subdirectory=packages/ads-google"
uv add "bq-loader @ git+https://github.com/trindata/trindata-connectors@v0.1.0#subdirectory=packages/bq-loader"
uv add "crm-hubspot @ git+https://github.com/trindata/trindata-connectors@v0.1.0#subdirectory=packages/crm-hubspot"
```

Install only the packages the pipeline uses; each one brings only its own SDK.

## Development

```bash
uv sync --all-packages       # install every package and the dev tools
uv run pytest                # unit tests for every package (offline)
uv run ruff check .          # lint
```

## Principles

- **Complete or loud.** A package either finishes the whole job or raises;
  never a partial result that looks complete.
- **Lossless raw.** Only conversions that lose nothing (exact decimals,
  integers, strict dates, UTC). Business rules such as currency units belong
  to the transformation layer.
- **No secrets, no real data in the repo.** Credentials come from environment
  variables; tests use synthetic data.
