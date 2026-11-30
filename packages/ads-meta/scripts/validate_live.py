"""Live validation of the Meta Ads connector against the real Graph API.

Read-only: it never creates or changes anything in the ad account. It checks
what the unit tests cannot: the token, real responses in the current API
version, chunked insights against the local cache, how far back Meta still
restates numbers, entity coverage and hierarchy, pacing between requests, and
how a real API error is classified.

Credentials come from environment variables, never from a file in the repo:

    META_ACCESS_TOKEN    token with ads_read
    META_AD_ACCOUNT_ID   ad account, with the act_ prefix
    META_APP_ID          optional; when set, the token must belong to this app

Run from the repository root, with the workspace installed (uv sync):

    uv run python packages/ads-meta/scripts/validate_live.py          # all stages
    uv run python packages/ads-meta/scripts/validate_live.py 4 5      # only 4 and 5

Stages: 0 token, 1 September x Ads Manager, 2 multi-window insights x cache,
3 restatement snapshot, 4 entities, 5 error path.

Cost: about 50 API calls, roughly 6 minutes at the development-tier pacing
(one call every 6 s). Stage 5 makes TWO deliberately odd calls (a node that
does not exist and a field that does not exist); set RUN_ERROR_PATH = False to
skip them if the error rate matters for App Review.

Every check prints OK or FALHOU; a summary is printed and saved as CSV at the
end. Exit code 1 when any check fails.
"""

from __future__ import annotations

import functools
import os
import sys
import time
import warnings
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

# openpyxl warns on every Ads Manager export; the warning is harmless.
warnings.filterwarnings("ignore", message="Workbook contains no default style")

from ads_meta import (  # noqa: E402
    MetaFatalError,
    MetaFieldWarning,
    MetaRateLimitError,
    fetch_meta_entities,
    fetch_meta_insights,
)
from ads_meta import http as meta_http  # noqa: E402
from ads_meta.endpoints import API_VERSION, TIMESTAMP_COLUMNS, _date_slicer  # noqa: E402
from ads_meta.http import execute_with_retry  # noqa: E402

# ==============================================================================
# Configuration
# ==============================================================================

try:
    ACCESS_TOKEN = os.environ["META_ACCESS_TOKEN"]
    AD_ACCOUNT_ID = os.environ["META_AD_ACCOUNT_ID"]
except KeyError as missing:
    sys.exit(f"Defina a variável de ambiente {missing} antes de rodar a validação.")
EXPECTED_APP_ID = os.environ.get("META_APP_ID")   # optional
CACHE_PATH = Path("data/cache/meta_insights.parquet")
OUTPUT_DIR = Path("data")
SNAPSHOT_DIR = OUTPUT_DIR / "restatement"


def _find_report() -> Path:
    """Ads Manager export for September; accents and spaces in the name vary."""
    for folder in (Path("data/validation"), Path("data")):
        found = sorted(folder.glob("Relat*set*2026*.xlsx"))
        if found:
            return found[0]
    return Path("data/validation/relatorio_setembro_2026.xlsx")


REPORT_PATH = _find_report()

SEPTEMBER = ("2026-09-01", "2026-09-30")
MULTI_WINDOW = ("2026-06-01", "2026-09-30")   # 122 days: two windows of up to 90
RESTATEMENT_DAYS = 28                         # days back from yesterday
TOL = 0.01                                    # R$ tolerance per comparison
MAX_ATTEMPTS = 2                              # survive one rate-limit block (~5 min)
RUN_ERROR_PATH = True                         # two deliberately odd calls

# ==============================================================================
# Helpers
# ==============================================================================

results: list[dict] = []


def check(stage: str, name: str, ok: bool, detail: str = "") -> bool:
    """Record and print one check."""
    results.append({"etapa": stage, "verificação": name, "ok": bool(ok), "detalhe": detail})
    print(f"  [{'OK' if ok else 'FALHOU'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


class RecordingSession(requests.Session):
    """Session that records when each request starts, to verify pacing."""

    def __init__(self) -> None:
        super().__init__()
        self.starts: list[float] = []

    def request(self, *args, **kwargs):
        self.starts.append(time.monotonic())
        return super().request(*args, **kwargs)


def check_pacing(stage: str, session: RecordingSession) -> None:
    """Every gap between request starts must respect the limiter interval."""
    interval = meta_http._default_limiter.min_interval
    if len(session.starts) < 2:
        check(stage, "ritmo entre chamadas", True, "só 1 chamada, nada a medir")
        return
    gaps = [b - a for a, b in zip(session.starts, session.starts[1:], strict=False)]
    check(stage, f"ritmo entre chamadas (mínimo {interval:.1f}s)",
          min(gaps) >= interval - 0.1,
          f"{len(session.starts)} chamadas, menor intervalo {min(gaps):.2f}s")


def load_cache() -> pd.DataFrame:
    """Daily ad-level insights cache, normalized for comparisons."""
    cache = pd.read_parquet(CACHE_PATH)
    return cache.assign(
        ad_id=cache["ad_id"].astype(str),
        adset_id=cache["adset_id"].astype(str),
        campaign_id=cache["campaign_id"].astype(str),
        day=pd.to_datetime(cache["date_start"]).dt.strftime("%Y-%m-%d"),
        spend=pd.to_numeric(cache["spend"]),
    )


def normalize_insights(df: pd.DataFrame) -> pd.DataFrame:
    return df.assign(
        ad_id=df["ad_id"].astype(str),
        day=pd.to_datetime(df["date_start"]).dt.strftime("%Y-%m-%d"),
        spend=pd.to_numeric(df["spend"]),
    )


def compare_spend(left: pd.DataFrame, right: pd.DataFrame, keys: list[str],
                  names: tuple[str, str]) -> pd.DataFrame:
    """Outer-join spend summed by `keys`; adds a `dif` column (right - left)."""
    a = left.groupby(keys, as_index=False)["spend"].sum().rename(columns={"spend": names[0]})
    b = right.groupby(keys, as_index=False)["spend"].sum().rename(columns={"spend": names[1]})
    out = a.merge(b, on=keys, how="outer").fillna({names[0]: 0.0, names[1]: 0.0})
    out["dif"] = (out[names[1]] - out[names[0]]).round(2)
    return out


# ==============================================================================
# Stages
# ==============================================================================


def stage_token() -> None:
    stage = "0 token"
    print("\n[0] Token de acesso")
    send = functools.partial(
        requests.get,
        f"https://graph.facebook.com/{API_VERSION}/debug_token",
        params={"input_token": ACCESS_TOKEN},
        headers={"Authorization": f"Bearer {ACCESS_TOKEN}"},
        timeout=60,
    )
    data = execute_with_retry(send, max_attempts=MAX_ATTEMPTS).json().get("data", {})

    check(stage, "token válido", data.get("is_valid") is True)
    if EXPECTED_APP_ID:
        check(stage, "token pertence ao app esperado", str(data.get("app_id")) == EXPECTED_APP_ID,
              f"app_id={data.get('app_id')} (esperado {EXPECTED_APP_ID})")
    else:
        check(stage, "app do token", True,
              f"app_id={data.get('app_id')} (META_APP_ID não definido)")

    scopes = data.get("scopes") or []
    check(stage, "permissão de leitura de anúncios",
          "ads_read" in scopes or "ads_management" in scopes, f"scopes={scopes}")

    expires = data.get("expires_at") or 0
    if expires == 0:
        check(stage, "validade do token", True, "não expira")
    else:
        days_left = (datetime.fromtimestamp(expires, UTC) - datetime.now(UTC)).days
        check(stage, "validade do token (> 7 dias)", days_left > 7,
              f"expira em {days_left} dias ({datetime.fromtimestamp(expires):%Y-%m-%d})")


def stage_september() -> None:
    stage = "1 setembro"
    print("\n[1] Setembro: API (v-atual) x Gerenciador de Anúncios")
    if not REPORT_PATH.exists():
        check(stage, "relatório do Gerenciador encontrado", False, f"não achei {REPORT_PATH}")
        return
    try:
        gm = pd.read_excel(REPORT_PATH)
    except ImportError:
        check(stage, "leitura do relatório", False, "instale openpyxl: pip install openpyxl")
        return
    gm = gm.rename(columns={"Nome da campanha": "campaign_name",
                            "Nome do conjunto de anúncios": "adset_name",
                            "Valor gasto (BRL)": "spend"})

    api = fetch_meta_insights(
        ACCESS_TOKEN, AD_ACCOUNT_ID,
        fields=["campaign_id", "campaign_name", "adset_id", "adset_name", "spend"],
        level="adset", time_increment="all_days",
        since=SEPTEMBER[0], until=SEPTEMBER[1], max_attempts=MAX_ATTEMPTS,
    )
    # spend comes back as exact Decimal; the Excel export is float.
    api = api.assign(spend=pd.to_numeric(api["spend"]))
    api = api[api["spend"] > 0]

    check(stage, "mesmo número de conjuntos", len(api) == len(gm),
          f"API {len(api)} | Gerenciador {len(gm)}")
    total_dif = round(api["spend"].sum() - gm["spend"].sum(), 2)
    check(stage, "mesmo gasto total", abs(total_dif) <= TOL,
          f"API R$ {api['spend'].sum():,.2f} | Gerenciador R$ {gm['spend'].sum():,.2f}")

    keys = ["campaign_name", "adset_name"]
    cmp = compare_spend(gm, api, keys, ("gerenciador", "api"))
    bad = cmp[cmp["dif"].abs() > TOL]
    check(stage, "gasto igual por (campanha, conjunto)", bad.empty, f"{len(bad)} divergentes")


def stage_multi_window(cache: pd.DataFrame) -> None:
    stage = "2 multi-janela"
    since, until = MULTI_WINDOW
    windows = _date_slicer(1, since, until, day_chunks=90)
    print(f"\n[2] Insights diários por anúncio {since}..{until} em {len(windows)} janelas x cache")

    session = RecordingSession()
    fresh = normalize_insights(fetch_meta_insights(
        ACCESS_TOKEN, AD_ACCOUNT_ID, level="ad", time_increment=1,
        since=since, until=until, session=session, max_attempts=MAX_ATTEMPTS,
    ))
    check_pacing(stage, session)

    check(stage, "consulta fatiada em mais de uma janela", len(windows) > 1, str(windows))
    dups = fresh.duplicated(["ad_id", "day"]).sum()
    check(stage, "sem linha duplicada (anúncio, dia)", dups == 0, f"{dups} duplicadas")

    first, last = date.fromisoformat(since), date.fromisoformat(until)
    expected_days = {(first + timedelta(d)).isoformat() for d in range((last - first).days + 1)}
    fresh_days = set(fresh["day"])
    cached = cache[cache["day"].between(since, until)]
    cache_days = set(cached["day"])
    check(stage, "API traz os mesmos dias que o cache", fresh_days == cache_days,
          f"API {len(fresh_days)} dias | cache {len(cache_days)} | período {len(expected_days)}")

    boundary = [windows[0][1], windows[1][0]]
    check(stage, "dias da fronteira entre janelas presentes", set(boundary) <= fresh_days,
          str(boundary))

    cmp = compare_spend(cached, fresh, ["ad_id", "day"], ("cache", "api"))
    bad = cmp[cmp["dif"].abs() > TOL]
    check(stage, "gasto igual por (anúncio, dia)", bad.empty,
          f"{len(bad)} de {len(cmp)} divergentes; total API R$ {fresh['spend'].sum():,.2f} | "
          f"cache R$ {cached['spend'].sum():,.2f}")
    if not bad.empty:
        print(bad.sort_values("dif", key=abs, ascending=False).head(10).to_string(index=False))


def stage_restatement(cache: pd.DataFrame) -> None:
    stage = "3 reprocessamento"
    until = date.today() - timedelta(days=1)
    since = until - timedelta(days=RESTATEMENT_DAYS - 1)
    print(f"\n[3] Quanto o Meta ainda muda: {since}..{until} x cache e x snapshots anteriores")

    fresh = normalize_insights(fetch_meta_insights(
        ACCESS_TOKEN, AD_ACCOUNT_ID, level="ad", time_increment=1,
        since=since.isoformat(), until=until.isoformat(), max_attempts=MAX_ATTEMPTS,
    ))
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M")
    snap_path = SNAPSHOT_DIR / f"insights_{since}_{until}_{stamp}.parquet"
    fresh[["ad_id", "day", "spend"]].to_parquet(snap_path, index=False)
    check(stage, "snapshot salvo para comparar nos próximos dias", True, str(snap_path))

    def per_day_changes(old: pd.DataFrame, label: str) -> None:
        overlap = old[old["day"].between(since.isoformat(), until.isoformat())]
        if overlap.empty:
            check(stage, f"comparação com {label}", True, "sem dias em comum")
            return
        by_day = compare_spend(overlap, fresh, ["day"], ("antes", "agora"))
        changed = by_day[by_day["dif"].abs() > TOL]
        oldest = changed["day"].min() if not changed.empty else "-"
        check(stage, f"dias que mudaram desde {label}", True,
              f"{len(changed)} de {len(by_day)} dias; o mais antigo que mudou: {oldest}")
        if not changed.empty:
            print(changed.to_string(index=False))

    per_day_changes(cache, "o cache")
    previous = sorted(p for p in SNAPSHOT_DIR.glob("insights_*.parquet") if p != snap_path)
    if previous:
        per_day_changes(pd.read_parquet(previous[-1]), f"o snapshot {previous[-1].name}")


def stage_entities(cache: pd.DataFrame) -> None:
    stage = "4 entities"
    print("\n[4] Entities: campanhas, conjuntos e anúncios")
    snaps: dict[str, pd.DataFrame] = {}

    for edge, cache_col in (("campaigns", "campaign_id"), ("adsets", "adset_id"), ("ads", "ad_id")):
        session = RecordingSession()
        df = fetch_meta_entities(ACCESS_TOKEN, AD_ACCOUNT_ID, edge, session=session,
                                 max_attempts=MAX_ATTEMPTS)
        df["id"] = df["id"].astype(str)
        snaps[edge] = df
        print(f"  {edge}: {len(df)} linhas em {len(session.starts)} chamadas")

        check(stage, f"{edge}: ids únicos e não nulos",
              df["id"].is_unique and df["id"].notna().all() and len(df) > 0)
        check_pacing(stage, session)

        for col in sorted(TIMESTAMP_COLUMNS & set(df.columns)):
            tz = getattr(df[col].dt, "tz", None)
            check(stage, f"{edge}.{col} em UTC", str(tz) == "UTC", f"tz={tz}")

        for col in ("daily_budget", "lifetime_budget", "budget_remaining"):
            if col in df.columns:
                check(stage, f"{edge}.{col} numérico", pd.api.types.is_numeric_dtype(df[col]))

        missing = set(cache[cache_col]) - set(df["id"])
        share = cache.loc[cache[cache_col].isin(missing), "spend"].sum() / cache["spend"].sum()
        check(stage, f"{edge}: cobre todos os ids com gasto no cache", not missing,
              f"{len(missing)} faltando, {share:.2%} do gasto")

    ads, adsets, camps = snaps["ads"], snaps["adsets"], snaps["campaigns"]
    orphan_ads = (~ads["adset_id"].astype(str).isin(adsets["id"])).sum()
    orphan_adsets = (~adsets["campaign_id"].astype(str).isin(camps["id"])).sum()
    check(stage, "hierarquia: todo anúncio tem conjunto", orphan_ads == 0, f"{orphan_ads} órfãos")
    check(stage, "hierarquia: todo conjunto tem campanha", orphan_adsets == 0,
          f"{orphan_adsets} órfãos")

    def has_budget(frame: pd.DataFrame) -> pd.Series:
        return (frame["daily_budget"].fillna(0) > 0) | (frame["lifetime_budget"].fillna(0) > 0)

    camp_budget = dict(zip(camps["id"], has_budget(camps), strict=True))
    adset_has = has_budget(adsets)
    camp_has = adsets["campaign_id"].astype(str).map(camp_budget).fillna(False).astype(bool)
    none = (~adset_has & ~camp_has).sum()
    both = (adset_has & camp_has).sum()
    check(stage, "budget em exatamente um nível (conjunto ou campanha)", none == 0 and both == 0,
          f"sem budget: {none} | nos dois: {both}")


def stage_error_path() -> None:
    stage = "5 erros"
    print("\n[5] Caminho de erro")

    local = [
        ("conta sem act_", lambda: fetch_meta_entities(ACCESS_TOKEN, "123", "ads")),
        ("status inválido para o edge",
         lambda: fetch_meta_entities(ACCESS_TOKEN, AD_ACCOUNT_ID, "campaigns",
                                     status_inclusion=["ADSET_PAUSED"])),
        ("datas invertidas",
         lambda: fetch_meta_insights(ACCESS_TOKEN, AD_ACCOUNT_ID, since="2026-09-30",
                                     until="2026-09-01")),
    ]
    for name, call in local:
        try:
            call()
            check(stage, f"validação local: {name}", False, "não levantou ValueError")
        except ValueError:
            check(stage, f"validação local: {name}", True, "barrado antes de gastar chamada")

    if not RUN_ERROR_PATH:
        check(stage, "erro real da API classificado como fatal", True,
              "pulado (RUN_ERROR_PATH=False)")
        return

    # A node that cannot exist: Meta must refuse it, and the connector must
    # call that fatal (no retries) with the full error detail.
    send = functools.partial(
        requests.get,
        f"https://graph.facebook.com/{API_VERSION}/0",
        params={"fields": "id"},
        headers={"Authorization": f"Bearer {ACCESS_TOKEN}"},
        timeout=60,
    )
    try:
        execute_with_retry(send, max_attempts=MAX_ATTEMPTS)
        check(stage, "erro real da API classificado como fatal", False, "a chamada não falhou")
    except MetaFatalError as exc:
        detail = str(exc)
        check(stage, "erro real da API classificado como fatal", "code " in detail, detail[:160])
        check(stage, "mensagem traz fbtrace_id para suporte", "fbtrace_id=" in detail)

    # An unknown field: the API may reject it or ignore it. Either way the
    # connector must not hand back a silent all-empty column.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            df = fetch_meta_entities(ACCESS_TOKEN, AD_ACCOUNT_ID, "campaigns",
                                     fields=["id", "campo_que_nao_existe"],
                                     max_attempts=MAX_ATTEMPTS)
            warned = any(issubclass(w.category, MetaFieldWarning) for w in caught)
            empty = df["campo_que_nao_existe"].isna().all()
            check(stage, "campo desconhecido não passa em silêncio", warned,
                  f"API ignorou o campo (coluna vazia: {empty}); "
                  f"{'MetaFieldWarning emitido' if warned else 'nenhum aviso'}")
        except MetaFatalError as exc:
            check(stage, "campo desconhecido não passa em silêncio", True,
                  f"API recusou o campo: {str(exc)[:120]}")


# ==============================================================================
# Main
# ==============================================================================


def main() -> int:
    # The parquet cache is read once, and only if a selected stage needs it.
    get_cache = functools.lru_cache(maxsize=1)(load_cache)

    stages = [
        ("0 token", stage_token),
        ("1 setembro", stage_september),
        ("2 multi-janela", lambda: stage_multi_window(get_cache())),
        ("3 reprocessamento", lambda: stage_restatement(get_cache())),
        ("4 entities", lambda: stage_entities(get_cache())),
        ("5 erros", stage_error_path),
    ]

    # Optional stage filter: python -m validate_meta_live 4 5
    selected = set(sys.argv[1:])
    known = {name.split()[0] for name, _ in stages}
    unknown = selected - known
    if unknown:
        print(f"Etapa(s) desconhecida(s): {sorted(unknown)}. Use: {sorted(known)}")
        return 2
    if selected:
        stages = [(name, run) for name, run in stages if name.split()[0] in selected]

    print(f"Validação ao vivo do conector Meta | API {API_VERSION} | conta {AD_ACCOUNT_ID}")
    print(f"Intervalo entre chamadas: {meta_http._default_limiter.min_interval:.1f}s")
    print(f"Etapas: {', '.join(name for name, _ in stages)}")
    started = time.monotonic()

    for name, run in stages:
        try:
            run()
        except MetaRateLimitError as exc:
            check(name, "etapa concluída", False,
                  f"conta bloqueada; tente de novo em ~{(exc.retry_after or 300) / 60:.0f} min")
            print("\nInterrompido: novas chamadas agora só prolongariam o bloqueio.")
            break
        except Exception as exc:  # noqa: BLE001 - report and continue with the next stage
            check(name, "etapa concluída", False, f"{type(exc).__name__}: {exc}"[:300])

    summary = pd.DataFrame(results)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUTPUT_DIR / f"live_validation_{datetime.now():%Y%m%dT%H%M}.csv"
    summary.to_csv(out, index=False, encoding="utf-8-sig")

    failed = summary[~summary["ok"]]
    print("\n" + "=" * 78)
    print(f"{len(summary) - len(failed)} OK | {len(failed)} FALHOU | "
          f"{(time.monotonic() - started) / 60:.1f} min | resumo em {out}")
    if not failed.empty:
        print(failed[["etapa", "verificação", "detalhe"]].to_string(index=False))
    return 1 if not failed.empty else 0


if __name__ == "__main__":
    sys.exit(main())
