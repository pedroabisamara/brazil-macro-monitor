"""Download every source series from its primary provider and store it under data/.

Run by the GitHub Actions workflow (scheduled) and by the app's "Refresh now" button.

    python fetch_data.py --trigger schedule

Outputs
  data/raw/<key>.csv        date,value (+ provider-specific columns), as delivered by the source
  data/metadata.json        per-series fetch status, latest observation, last successful refresh
  data/refresh_log.csv      one row per run: timestamp, trigger, status, series updated/failed
  data/latest_raw.json      the exact latest raw record of every series (Data Verification tab)
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from series_config import (FETCH_START, FOCUS_ENDPOINT, FRED_CSV, SGS_API, SIDRA_API, SOURCES,
                           TESOURO_PACKAGE, source_links)

ROOT = Path(__file__).parent
DATA = ROOT / "data"
RAW = DATA / "raw"
META_FILE = DATA / "metadata.json"
LOG_FILE = DATA / "refresh_log.csv"
LATEST_FILE = DATA / "latest_raw.json"
BRT = ZoneInfo("America/Sao_Paulo")
LOG_COLUMNS = ["run_at_utc", "run_at_brasilia", "trigger", "status", "series_ok", "series_failed",
               "new_observations", "failed_series", "duration_s", "notes"]

HEADERS = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/124.0 Safari/537.36 brazil-macro-monitor/1.0"),
           "Accept": "application/json, text/csv, text/plain, */*",
           "Accept-Language": "en-US,en;q=0.9,pt-BR;q=0.8"}
BLS_API = "https://api.bls.gov/publicAPI/v1/timeseries/data/{code}?startyear={a}&endyear={b}"
TESOURO_CSV_FALLBACK = ("https://www.tesourotransparente.gov.br/ckan/dataset/df56aa42-484a-4a59-8184-7676580c81e3/"
                        "resource/796d2059-14e9-44e3-80c9-2d9e30b405c1/download/precotaxatesourodireto.csv")


def _session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=3, connect=2, read=2, backoff_factor=1.5,
                  status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET",))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.headers.update(HEADERS)
    return s


SESSION = _session()
TIMEOUT = (10, 60)  # (connect, read) seconds – fail fast if a host does not answer
DOWN_HOSTS: dict[str, str] = {}  # host -> first network error; later requests to it are skipped


def _get(url: str, timeout=TIMEOUT, **kw) -> requests.Response:
    host = urlparse(url).netloc
    if host in DOWN_HOSTS:
        raise ConnectionError(f"{host} unreachable earlier in this run ({DOWN_HOSTS[host]}); skipped")
    try:
        r = SESSION.get(url, timeout=timeout, **kw)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        DOWN_HOSTS[host] = type(e).__name__
        raise
    r.raise_for_status()
    return r


# ---------------------------------------------------------------------------
# Providers. Each returns (dataframe with 'date' and 'value', latest raw record as dict)
# ---------------------------------------------------------------------------
def parse_sgs(records: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(records)
    if df.empty:
        return pd.DataFrame(columns=["date", "value"])
    df["date"] = pd.to_datetime(df["data"], format="%d/%m/%Y")
    df["value"] = pd.to_numeric(df["valor"], errors="coerce")
    return df[["date", "value"]].dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)


def fetch_sgs(key: str) -> tuple[pd.DataFrame, dict]:
    s = SOURCES[key]
    url = SGS_API.format(code=s["code"])
    start = pd.Timestamp(FETCH_START)
    today = pd.Timestamp(date.today())
    frames = []
    if s.get("daily"):
        # BCB limits daily series to a 10-year window per request -> fetch in 9-year chunks
        chunk_start = start
        while chunk_start <= today:
            chunk_end = min(chunk_start + pd.DateOffset(years=9) - pd.Timedelta(days=1), today)
            params = {"formato": "json", "dataInicial": chunk_start.strftime("%d/%m/%Y"),
                      "dataFinal": chunk_end.strftime("%d/%m/%Y")}
            frames.append(parse_sgs(_get(url, params=params).json()))
            chunk_start = chunk_end + pd.Timedelta(days=1)
    else:
        params = {"formato": "json", "dataInicial": start.strftime("%d/%m/%Y")}
        frames.append(parse_sgs(_get(url, params=params).json()))
    df = pd.concat(frames).drop_duplicates("date").sort_values("date")
    # The Selic target series carries forward-dated rows (rate in force until the next meeting)
    df = df[df["date"] <= today].reset_index(drop=True)
    last = df.iloc[-1]
    raw = {"data": last["date"].strftime("%d/%m/%Y"), "valor": f"{last['value']}"}
    return df, raw


def fetch_focus(key: str) -> tuple[pd.DataFrame, dict]:
    flt = (f"Indicador eq 'IPCA' and Suavizada eq 'S' and baseCalculo eq 0 "
           f"and Data ge '{FETCH_START}'")
    params = {"$filter": flt, "$select": "Data,Mediana", "$orderby": "Data", "$format": "json",
              "$top": "100000"}
    # OData needs spaces encoded as %20 (requests' default '+' gives HTTP 400)
    url = FOCUS_ENDPOINT + "?" + urlencode(params, quote_via=quote, safe="$',")
    js = _get(url).json()
    df = pd.DataFrame(js["value"])
    df["date"] = pd.to_datetime(df["Data"])
    df["value"] = pd.to_numeric(df["Mediana"])
    df = df[["date", "value"]].drop_duplicates("date").sort_values("date").reset_index(drop=True)
    return df, js["value"][-1]


def sidra_period_to_date(code: str, quarterly: bool) -> pd.Timestamp:
    year, sub = int(code[:4]), int(code[4:])
    if quarterly:  # 202602 -> Q2 2026 -> stored as the quarter's last month
        return pd.Timestamp(year=year, month=sub * 3, day=1)
    return pd.Timestamp(year=year, month=sub, day=1)  # rolling quarter ending in that month


def parse_sidra(rows: list[dict], quarterly: bool) -> pd.DataFrame:
    body = rows[1:]  # first row holds column labels
    df = pd.DataFrame({"period_code": [r["D3C"] for r in body],
                       "period": [r["D3N"] for r in body],
                       "value": pd.to_numeric([r["V"] for r in body], errors="coerce")})
    df["date"] = [sidra_period_to_date(c, quarterly) for c in df["period_code"]]
    return df.dropna(subset=["value"]).sort_values("date").reset_index(drop=True)[
        ["date", "value", "period_code", "period"]]


def fetch_sidra(key: str) -> tuple[pd.DataFrame, dict]:
    s = SOURCES[key]
    rows = _get(SIDRA_API + s["path"]).json()
    df = parse_sidra(rows, quarterly=s["freq"] == "Quarterly")
    last_code = df.iloc[-1]["period_code"]
    raw = next(r for r in rows[1:] if r["D3C"] == last_code)
    raw = {k: raw[k] for k in ("D3C", "D3N", "D2N", "V", "MN") if k in raw}
    return df, raw


def parse_fred(text: str) -> pd.DataFrame:
    df = pd.read_csv(io.StringIO(text))
    df.columns = ["date", "value"]
    df["date"] = pd.to_datetime(df["date"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df.dropna().reset_index(drop=True)


def parse_bls(js: dict) -> pd.DataFrame:
    if js.get("status") != "REQUEST_SUCCEEDED":
        raise ValueError(f"BLS API: {js.get('status')} {js.get('message')}")
    rows = [(pd.Timestamp(year=int(d["year"]), month=int(d["period"][1:]), day=1), d["value"])
            for d in js["Results"]["series"][0]["data"] if d["period"].startswith("M") and d["period"] != "M13"]
    df = pd.DataFrame(rows, columns=["date", "value"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")  # BLS marks missing months with "-"
    return df.dropna().sort_values("date").reset_index(drop=True)


def fetch_bls_cpi(key: str) -> tuple[pd.DataFrame, dict]:
    """BLS public API v1 (no key; 3 years per request). Series CUSR0000SA0 = CPIAUCSL on FRED."""
    this_year = date.today().year
    prev_file = RAW / f"{key}.csv"
    prev = pd.read_csv(prev_file, parse_dates=["date"]) if prev_file.exists() else pd.DataFrame()
    have_history = len(prev) and prev["date"].min() <= pd.Timestamp(FETCH_START)
    starts = [this_year - 2] if have_history else list(range(int(FETCH_START[:4]), this_year + 1, 3))
    frames, last_js = [prev[["date", "value"]]] if have_history else [], None
    for a in starts:
        last_js = _get(BLS_API.format(code="CUSR0000SA0", a=a, b=min(a + 2, this_year)), timeout=(10, 30)).json()
        frames.append(parse_bls(last_js))
    df = pd.concat(frames).drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)
    latest = next(d for d in last_js["Results"]["series"][0]["data"] if d["period"] != "M13")
    return df, {"source": "BLS API v1, series CUSR0000SA0 (FRED unreachable)", **latest}


def fetch_fred(key: str) -> tuple[pd.DataFrame, dict]:
    try:  # FRED's CSV endpoint can stall for cloud IPs: short timeout, then fall back to BLS
        r = SESSION.get(FRED_CSV.format(code=SOURCES[key]["code"]), timeout=(10, 25))
        r.raise_for_status()
        text = r.text
    except Exception as e:  # noqa: BLE001
        print(f"       us_cpi: FRED failed ({type(e).__name__}); using the BLS API", flush=True)
        return fetch_bls_cpi(key)
    df = parse_fred(text)
    df = df[df["date"] >= FETCH_START].reset_index(drop=True)
    last_line = text.strip().splitlines()[-1]
    return df, {"source": "FRED fredgraph.csv", "csv_line": last_line}


def tesouro_10y(raw: pd.DataFrame, target: float = 10.0, min_longest: float = 8.5) -> pd.DataFrame:
    """Constant-maturity ~10y yield from Tesouro Direto fixed-rate bonds (LTN + NTN-F).

    For each date: linear interpolation of the purchase rate between the two bonds that bracket
    10 years to maturity; if no bond reaches 10 years, use the longest bond (>= 8.5 years).
    """
    df = raw[raw["Tipo Titulo"].str.startswith("Tesouro Prefixado")].copy()
    df["base"] = pd.to_datetime(df["Data Base"], format="%d/%m/%Y")
    df["mat"] = pd.to_datetime(df["Data Vencimento"], format="%d/%m/%Y")
    df["ttm"] = (df["mat"] - df["base"]).dt.days / 365.25
    df["rate"] = pd.to_numeric(df["Taxa Compra Manha"].astype(str).str.replace(",", "."), errors="coerce")
    df = df.dropna(subset=["rate"])
    df = df[(df["ttm"] > 0) & (df["rate"] > 0)]
    out = []
    for d, g in df.groupby("base"):
        g = g.sort_values("ttm")
        lo, hi = g[g["ttm"] <= target], g[g["ttm"] >= target]
        if len(lo) and len(hi):
            a, b = lo.iloc[-1], hi.iloc[0]
            w = 0.0 if b["ttm"] == a["ttm"] else (target - a["ttm"]) / (b["ttm"] - a["ttm"])
            out.append((d, a["rate"] + w * (b["rate"] - a["rate"]), "interpolated",
                        f"{a['mat']:%Y-%m} & {b['mat']:%Y-%m}"))
        elif g["ttm"].max() >= min_longest:
            b = g.iloc[-1]
            out.append((d, b["rate"], f"longest bond ({b['ttm']:.1f}y)", f"{b['mat']:%Y-%m}"))
    return pd.DataFrame(out, columns=["date", "value", "method", "bonds"])


def fetch_tesouro(key: str) -> tuple[pd.DataFrame, dict]:
    try:
        pkg = SESSION.get(TESOURO_PACKAGE, timeout=(10, 30))
        pkg.raise_for_status()
        res = next(r for r in pkg.json()["result"]["resources"]
                   if (r.get("format") or "").upper() == "CSV" or r["url"].lower().endswith(".csv"))
    except Exception as e:  # noqa: BLE001
        print(f"       yield_10y: CKAN API failed ({type(e).__name__}); trying the direct CSV link", flush=True)
        res = {"url": TESOURO_CSV_FALLBACK}
    content = _get(res["url"], timeout=(15, 120)).content
    raw = pd.read_csv(io.BytesIO(content), sep=";", encoding="latin1", dtype=str)
    raw.columns = [c.strip() for c in raw.columns]
    raw = raw.rename(columns={"Taxa Compra Manhã": "Taxa Compra Manha"})
    raw["_d"] = pd.to_datetime(raw["Data Base"], format="%d/%m/%Y")
    raw = raw[raw["_d"] >= FETCH_START]
    df = tesouro_10y(raw)
    last_day = raw["_d"].max()
    rows = raw[(raw["_d"] == last_day) & raw["Tipo Titulo"].str.startswith("Tesouro Prefixado")]
    latest = {"csv_url": res["url"],
              "rows": rows[["Tipo Titulo", "Data Vencimento", "Data Base", "Taxa Compra Manha"]]
              .to_dict("records"),
              "computed": {"date": df.iloc[-1]["date"].strftime("%Y-%m-%d"),
                           "value": round(float(df.iloc[-1]["value"]), 4),
                           "method": df.iloc[-1]["method"], "bonds": df.iloc[-1]["bonds"]}}
    return df, latest


PROVIDERS = {"sgs": fetch_sgs, "focus": fetch_focus, "sidra": fetch_sidra, "fred": fetch_fred,
             "tesouro": fetch_tesouro}


# ---------------------------------------------------------------------------
# Refresh orchestration
# ---------------------------------------------------------------------------
def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return {}


def append_log(row: dict) -> None:
    DATA.mkdir(exist_ok=True)
    new = pd.DataFrame([row], columns=LOG_COLUMNS)
    if LOG_FILE.exists():
        log = pd.concat([pd.read_csv(LOG_FILE, dtype=str), new.astype(str)], ignore_index=True)
    else:
        log = new
    log.to_csv(LOG_FILE, index=False)


def run_refresh(trigger: str = "manual", keys: list[str] | None = None) -> dict:
    """Fetch all series; keep the previous file for any series that fails. Returns the log row."""
    t0 = time.time()
    RAW.mkdir(parents=True, exist_ok=True)
    meta = _load_json(META_FILE)
    meta.setdefault("series", {})
    latest_raw = _load_json(LATEST_FILE)
    now_utc = datetime.now(ZoneInfo("UTC"))
    ok, failed, new_obs, errors = [], [], [], []

    DOWN_HOSTS.clear()
    for key in keys or list(SOURCES):
        s = SOURCES[key]
        prev = meta["series"].get(key, {})
        t_series = time.time()
        try:
            df, raw = PROVIDERS[s["provider"]](key)
            if df.empty:
                raise ValueError("source returned no observations")
            out = df.copy()
            out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
            out.to_csv(RAW / f"{key}.csv", index=False)
            latest_obs = out["date"].iloc[-1]
            if latest_obs != prev.get("latest_obs"):
                new_obs.append(key)
            page, api = source_links(key)
            meta["series"][key] = {
                "status": "ok", "last_success_utc": now_utc.isoformat(timespec="seconds"),
                "latest_obs": latest_obs, "latest_value": float(df["value"].iloc[-1]),
                "n_obs": int(len(df)), "error": None, "page": page, "api": api,
            }
            latest_raw[key] = {"fetched_utc": now_utc.isoformat(timespec="seconds"), "record": raw,
                               "api": api, "page": page}
            ok.append(key)
            print(f"[ok]   {key:16s} {len(df):6d} obs, latest {latest_obs} ({time.time() - t_series:.1f}s)", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[FAIL] {key:16s} {type(e).__name__}: {str(e)[:400]} ({time.time() - t_series:.1f}s)", flush=True)
            failed.append(key)
            errors.append(f"{key}: {type(e).__name__}: {str(e)[:160]}")
            meta["series"][key] = {**prev, "status": "failed", "error": f"{type(e).__name__}: {str(e)[:300]}",
                                   "last_attempt_utc": now_utc.isoformat(timespec="seconds")}

    status = "Success" if not failed else ("Fail" if not ok else "Partial")
    meta["last_attempt_utc"] = now_utc.isoformat(timespec="seconds")
    meta["last_attempt_status"] = status
    if ok:
        meta["last_refresh_utc"] = now_utc.isoformat(timespec="seconds")  # last run that updated data
        meta["last_refresh_status"] = status
    if status == "Success":
        meta["last_full_success_utc"] = now_utc.isoformat(timespec="seconds")

    DATA.mkdir(exist_ok=True)
    META_FILE.write_text(json.dumps(meta, indent=2, ensure_ascii=False))
    LATEST_FILE.write_text(json.dumps(latest_raw, indent=2, ensure_ascii=False, default=str))
    row = {
        "run_at_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "run_at_brasilia": now_utc.astimezone(BRT).strftime("%Y-%m-%d %H:%M:%S BRT"),
        "trigger": trigger, "status": status, "series_ok": len(ok), "series_failed": len(failed),
        "new_observations": ", ".join(new_obs) if new_obs else "none (no new releases)",
        "failed_series": ", ".join(failed) if failed else "",
        "duration_s": round(time.time() - t0, 1),
        "notes": " | ".join(errors)[:1000],
    }
    append_log(row)
    return row


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trigger", default="manual")
    args = ap.parse_args()
    row = run_refresh(trigger=args.trigger)
    print(json.dumps(row, indent=2))
    return 0 if row["status"] != "Fail" else 1


if __name__ == "__main__":
    sys.exit(main())
