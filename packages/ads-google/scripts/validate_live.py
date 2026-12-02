"""Live validation of the Google Ads connector against the real API.

Read-only: it never creates or changes anything in the account. It checks what
the unit tests cannot: the credentials and manager-account access, real rows
in the pinned API version, that removed campaigns come back, that campaign
cost adds up to account cost, and how a real API error is classified.

Credentials come from environment variables, never from a file in the repo:

    GOOGLE_ADS_DEVELOPER_TOKEN, GOOGLE_ADS_CLIENT_ID, GOOGLE_ADS_CLIENT_SECRET,
    GOOGLE_ADS_REFRESH_TOKEN, GOOGLE_ADS_USE_PROTO_PLUS=True
    GOOGLE_ADS_LOGIN_CUSTOMER_ID   manager account (MCC), when access goes through one
    GOOGLE_ADS_CUSTOMER_ID         account to validate, 10 digits

Run from the repository root, with the workspace installed (uv sync):

    uv run python packages/ads-google/scripts/validate_live.py        # all stages
    uv run python packages/ads-google/scripts/validate_live.py 2 3    # only 2 and 3

Stages: 0 access, 1 entities, 2 month x Google Ads UI, 3 campaign x account
totals, 4 error path.

Cost: about 6 queries. Stage 2 writes data/validation/google_<month>.csv with
cost per campaign in currency units, to compare by hand with the
Campaigns report of the Google Ads UI for the same month.

Every check prints OK or FALHOU; exit code 1 when any check fails.
"""

from __future__ import annotations

import os
import sys
from decimal import Decimal
from pathlib import Path

from ads_google import (
    API_VERSION,
    GoogleFatalError,
    fetch_google_entities,
    fetch_google_metrics,
    fetch_google_query,
    load_client_from_env,
)

try:
    CUSTOMER_ID = os.environ["GOOGLE_ADS_CUSTOMER_ID"]
except KeyError as missing:
    sys.exit(f"Defina a variável de ambiente {missing} antes de rodar a validação.")

MONTH = ("2026-09-01", "2026-09-30")
OUTPUT_DIR = Path("data/validation")

results: list[tuple[str, str, bool, str]] = []


def check(stage: str, name: str, ok: bool, detail: str = "") -> bool:
    results.append((stage, name, bool(ok), detail))
    print(f"  [{'OK' if ok else 'FALHOU'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def micros_to_units(micros) -> Decimal:
    return Decimal(int(micros)) / 1_000_000


def stage_0(client) -> None:
    print(f"\n== Etapa 0: acesso (API {API_VERSION}) ==")
    df = fetch_google_query(
        client, CUSTOMER_ID,
        "SELECT customer.id, customer.descriptive_name, customer.currency_code, "
        "customer.time_zone FROM customer",
    )
    if check("0", "conta responde", len(df) == 1, f"{len(df)} linha(s)"):
        row = df.iloc[0]
        check("0", "customer.id confere", row["customer_id"] == CUSTOMER_ID, row["customer_id"])
        print(f"  conta: {row['customer_descriptive_name']} | moeda "
              f"{row['customer_currency_code']} | fuso {row['customer_time_zone']}")


def stage_1(client) -> None:
    print("\n== Etapa 1: entidades ==")
    camps = fetch_google_entities(client, CUSTOMER_ID, "campaign")
    check("1", "campanhas retornadas", len(camps) > 0, f"{len(camps)} campanha(s)")
    check("1", "campaign_id único", camps["campaign_id"].is_unique)
    check("1", "IDs como texto", camps["campaign_id"].map(type).eq(str).all())
    statuses = camps["campaign_status"].value_counts().to_dict()
    check("1", "status como nomes", all(isinstance(s, str) for s in statuses), str(statuses))
    print("  (REMOVED deve aparecer se a conta tiver campanhas removidas)")

    groups = fetch_google_entities(client, CUSTOMER_ID, "ad_group")
    orphan = set(groups["campaign_id"]) - set(camps["campaign_id"])
    check("1", "todo ad_group aponta para uma campanha conhecida", not orphan,
          f"{len(orphan)} campanha(s) desconhecida(s)" if orphan else f"{len(groups)} grupos")


def stage_2(client) -> None:
    print(f"\n== Etapa 2: {MONTH[0]}..{MONTH[1]} x interface do Google Ads ==")
    df = fetch_google_metrics(client, CUSTOMER_ID, since=MONTH[0], until=MONTH[1])
    check("2", "linhas retornadas", len(df) > 0, f"{len(df)} linha(s)")
    in_range = df["segments_date"].between(MONTH[0], MONTH[1]).all()
    check("2", "todas as datas dentro do intervalo", in_range)
    check("2", "uma linha por campanha e dia",
          not df.duplicated(["campaign_id", "segments_date"]).any())
    check("2", "custo em micros inteiros", str(df["metrics_cost_micros"].dtype) == "Int64")

    per_campaign = (df.groupby(["campaign_id", "campaign_name"])["metrics_cost_micros"]
                    .sum().map(micros_to_units).rename("custo").reset_index()
                    .sort_values("custo", ascending=False))
    total = per_campaign["custo"].sum()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUTPUT_DIR / f"google_{MONTH[0][:7]}.csv"
    per_campaign.to_csv(out, index=False)
    print(f"  custo total: {total:,.2f} | por campanha em {out}")
    print("  Compare com Campanhas > mesmo período na interface do Google Ads.")


def stage_3(client) -> None:
    print("\n== Etapa 3: soma das campanhas = custo da conta ==")
    by_campaign = fetch_google_metrics(client, CUSTOMER_ID, since=MONTH[0], until=MONTH[1])
    by_account = fetch_google_metrics(client, CUSTOMER_ID, level="customer",
                                      since=MONTH[0], until=MONTH[1])
    a = int(by_campaign["metrics_cost_micros"].sum())
    b = int(by_account["metrics_cost_micros"].sum())
    check("3", "custo idêntico em micros", a == b,
          f"campanhas {micros_to_units(a):,.2f} x conta {micros_to_units(b):,.2f}")


def stage_4(client) -> None:
    print("\n== Etapa 4: caminho de erro ==")
    try:
        fetch_google_entities(client, CUSTOMER_ID, "campaign",
                              fields=["campaign.id", "campaign.field_that_does_not_exist"],
                              max_attempts=1)
    except GoogleFatalError as exc:
        check("4", "campo inexistente vira GoogleFatalError", True)
        check("4", "mensagem traz o erro e o request_id",
              "query_error" in str(exc) and exc.request_id is not None, str(exc)[:160])
    else:
        check("4", "campo inexistente vira GoogleFatalError", False, "nenhum erro levantado")


STAGES = {"0": stage_0, "1": stage_1, "2": stage_2, "3": stage_3, "4": stage_4}


def main() -> int:
    chosen = sys.argv[1:] or list(STAGES)
    unknown = [s for s in chosen if s not in STAGES]
    if unknown:
        sys.exit(f"Etapa(s) desconhecida(s): {unknown}. Use {list(STAGES)}.")

    client = load_client_from_env()
    for stage in chosen:
        try:
            STAGES[stage](client)
        except Exception as exc:  # noqa: BLE001 - report and keep validating
            check(stage, "etapa terminou sem exceção", False, f"{type(exc).__name__}: {exc}")

    failed = [r for r in results if not r[2]]
    print(f"\n{len(results) - len(failed)}/{len(results)} verificações OK.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
