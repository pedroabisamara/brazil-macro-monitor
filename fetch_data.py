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
import zipfile
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from series_config import (DEMAB_ZIP, FETCH_START, FOCUS_ENDPOINT, FRED_CSV, SGS_API, SIDRA_API, SOURCES,
                           YIELD_START, source_links)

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
BLS_API = "https://api.bls.gov/publicAPI/v1/timeseries/data/"  # POST {"seriesid", "startyear", "endyear"}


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


def _get_json(url: str, **kw):
    """GET + parse JSON, retrying when a source briefly answers with an empty/HTML page instead of JSON."""
    for attempt in range(3):
        r = _get(url, **kw)
        try:
            return r.json()
        except ValueError:
            if attempt == 2:
                raise ValueError(f"non-JSON reply from {urlparse(url).netloc} (HTTP {r.status_code}): "
                                 f"{r.text[:120]!r}") from None
            time.sleep(3 * (attempt + 1))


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
            frames.append(parse_sgs(_get_json(url, params=params)))
            chunk_start = chunk_end + pd.Timedelta(days=1)
    else:
        params = {"formato": "json", "dataInicial": start.strftime("%d/%m/%Y")}
        frames.append(parse_sgs(_get_json(url, params=params)))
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
    js = _get_json(url)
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
    rows = _get_json(SIDRA_API + s["path"])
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
    """BLS public API v1 (no key). A date range needs a POST (GET only returns the last 3 years); up to 10
    years per request. Series CUSR0000SA0 = CPIAUCSL on FRED."""
    this_year = date.today().year
    prev_file = RAW / f"{key}.csv"
    prev = pd.read_csv(prev_file, parse_dates=["date"]) if prev_file.exists() else pd.DataFrame()
    have_history = len(prev) and prev["date"].min() <= pd.Timestamp(FETCH_START)
    first = int(FETCH_START[:4])
    windows = ([(this_year - 2, this_year)] if have_history
               else [(a, min(a + 9, this_year)) for a in range(first, this_year + 1, 10)])
    frames, last_js = [prev[["date", "value"]]] if have_history else [], None
    for a, b in windows:
        r = SESSION.post(BLS_API, json={"seriesid": ["CUSR0000SA0"], "startyear": str(a), "endyear": str(b)},
                         timeout=(10, 30))
        r.raise_for_status()
        last_js = r.json()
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


# ---------------------------------------------------------------------------
# 10-year yield from BCB secondary-market trades (Demab)
# ---------------------------------------------------------------------------
def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e, f = b // 4, b % 4, (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    return date(y, (h + l - 7 * m + 114) // 31, (h + l - 7 * m + 114) % 31 + 1)


def br_holidays(y0: int = 2000, y1: int = 2075) -> np.ndarray:
    """Brazilian national (bank) holidays used for the business-day count (du/252)."""
    out = []
    for y in range(y0, y1 + 1):
        e = _easter(y)
        out += [date(y, 1, 1), e - timedelta(48), e - timedelta(47), e - timedelta(2), date(y, 4, 21),
                date(y, 5, 1), e + timedelta(60), date(y, 9, 7), date(y, 10, 12), date(y, 11, 2),
                date(y, 11, 15), date(y, 12, 25)]
        if y >= 2024:
            out.append(date(y, 11, 20))  # national holiday since 2024
    return np.array(out, dtype="datetime64[D]")


HOLIDAYS = br_holidays()
NTNF_COUPON = round(1000 * (1.10 ** 0.5 - 1), 6)  # 48.808848 per semester (10% p.a.)
YIELD_CALC_VERSION = "v2"  # bump to force a full rebuild of the stored 10-year history


def business_days(start, end) -> np.ndarray:
    return np.busday_count(np.asarray(start, dtype="datetime64[D]"), np.asarray(end, dtype="datetime64[D]"),
                           holidays=HOLIDAYS)


def ntnf_yield(price: float, settle: pd.Timestamp, maturity: pd.Timestamp) -> float:
    """Yield (% p.a.) of an NTN-F from its price: PU = sum CF / (1 + y)^(du/252)."""
    pays, d = [], maturity
    while d > settle:
        pays.append(d)
        d = d - pd.DateOffset(months=6)
    pays = sorted(pays)
    cf = np.full(len(pays), NTNF_COUPON)
    cf[-1] += 1000
    t = business_days([settle.date()] * len(pays), [p.date() for p in pays]) / 252
    lo, hi = -0.5, 3.0
    for _ in range(100):  # bisection: PV is decreasing in y
        mid = (lo + hi) / 2
        if (cf / (1 + mid) ** t).sum() > price:
            lo = mid
        else:
            hi = mid
    return mid * 100


def parse_demab(content: bytes) -> pd.DataFrame:
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        raw = pd.read_csv(z.open(z.namelist()[0]), sep=";", encoding="latin1", dtype=str)
    raw.columns = [c.strip() for c in raw.columns]
    df = raw[raw["SIGLA"].isin(["LTN", "NTN-F"])].copy()
    df["date"] = pd.to_datetime(df["DATA MOV"], format="%d/%m/%Y")
    df["maturity"] = pd.to_datetime(df["VENCIMENTO"], format="%d/%m/%Y")
    num = lambda c: pd.to_numeric(df[c].str.strip().str.replace(",", "."), errors="coerce")  # noqa: E731
    df["pu"], df["taxa"], df["n_oper"] = num("PU MED"), num("TAXA MED"), num("NUM DE OPER")
    return df[["date", "SIGLA", "maturity", "pu", "taxa", "n_oper"]].dropna(subset=["pu"])


def bond_yields(trades: pd.DataFrame, min_years: float = 5.0) -> pd.DataFrame:
    """LTN: BCB's published average rate. NTN-F: yield computed from the average traded price.

    The files also list stripped coupons/principal of NTN-F under the same name and maturity (prices of ~12 or
    ~250 instead of ~800). For each day and maturity only the main line (most trades) is kept, NTN-F must mature
    on 1 January (standard issues), and yields outside 1-40% or > 3 pp from the day's median are dropped.
    """
    df = trades.copy()
    df["ttm"] = (df["maturity"] - df["date"]).dt.days / 365.25
    df = df[df["ttm"] >= min_years]
    df = df[(df["SIGLA"] != "NTN-F") | ((df["maturity"].dt.month == 1) & (df["maturity"].dt.day == 1))]
    df = (df.sort_values("n_oper", ascending=False)
          .drop_duplicates(["date", "SIGLA", "maturity"]).sort_values(["date", "maturity"]))
    ntnf = df["SIGLA"] == "NTN-F"
    df.loc[ntnf, "taxa"] = [ntnf_yield(p, d, m) for p, d, m in df.loc[ntnf, ["pu", "date", "maturity"]].values]
    df = df.dropna(subset=["taxa"])
    df = df[(df["taxa"] > 1) & (df["taxa"] < 40)]
    med = df.groupby("date")["taxa"].transform("median")
    return df[(df["taxa"] - med).abs() <= 3]


def constant_maturity(points: pd.DataFrame, target: float = 10.0, min_longest: float = 8.5) -> pd.DataFrame:
    """Per date: linear interpolation at the target maturity (years) between the two bonds that bracket it;
    if none reaches it, the longest bond (>= min_longest years) is used."""
    out = []
    for d, g in points.groupby("date"):
        g = g.sort_values("ttm")
        lo, hi = g[g["ttm"] <= target], g[g["ttm"] >= target]
        if len(lo) and len(hi):
            a, b = lo.iloc[-1], hi.iloc[0]
            w = 0.0 if b["ttm"] == a["ttm"] else (target - a["ttm"]) / (b["ttm"] - a["ttm"])
            out.append((d, a["taxa"] + w * (b["taxa"] - a["taxa"]), "interpolated",
                        f"{a['SIGLA']} {a['maturity']:%Y-%m} & {b['SIGLA']} {b['maturity']:%Y-%m}"))
        elif len(g) and g["ttm"].max() >= min_longest:
            b = g.iloc[-1]
            out.append((d, b["taxa"], f"longest bond ({b['ttm']:.1f}y)", f"{b['SIGLA']} {b['maturity']:%Y-%m}"))
    return pd.DataFrame(out, columns=["date", "value", "method", "bonds"])


def fetch_demab(key: str) -> tuple[pd.DataFrame, dict]:
    """Monthly BCB files of outright secondary-market trades (extra-group, 'NegE'); refetches only the last
    two months when the history is already on file."""
    prev_file = RAW / f"{key}.csv"
    prev = pd.read_csv(prev_file, parse_dates=["date"]) if prev_file.exists() else pd.DataFrame()
    today = pd.Timestamp(date.today())
    first = pd.Timestamp(YIELD_START)
    have_history = (len(prev) and prev["date"].min() <= first + pd.Timedelta(days=45)
                    and "calc" in prev and (prev["calc"] == YIELD_CALC_VERSION).all())
    start = (today - pd.DateOffset(months=1)).replace(day=1) if have_history else first
    months = pd.date_range(start, today, freq="MS")
    frames, last_url, last_trades = [], None, None
    for m in months:
        url = DEMAB_ZIP.format(ym=f"{m:%Y%m}")
        try:
            content = _get(url, timeout=(10, 60)).content
        except requests.exceptions.HTTPError:
            continue  # file for the current month may not exist yet
        trades = parse_demab(content)
        frames.append(constant_maturity(bond_yields(trades)).assign(calc=YIELD_CALC_VERSION))
        last_url, last_trades = url, trades
    if not frames:
        raise ValueError("no Demab files downloaded")
    new = pd.concat(frames)
    df = pd.concat([prev, new]).drop_duplicates("date", keep="last") if have_history else new
    df = df.sort_values("date").reset_index(drop=True)
    day = last_trades["date"].max()
    rows = bond_yields(last_trades[last_trades["date"] == day])
    latest = {"file": last_url, "date": f"{day:%d/%m/%Y}",
              "bonds": [{"SIGLA": r.SIGLA, "VENCIMENTO": f"{r.maturity:%d/%m/%Y}", "PU MED": r.pu,
                         "TAXA MED (LTN) / computed yield (NTN-F)": round(r.taxa, 4)}
                        for r in rows.sort_values("maturity").itertuples()],
              "computed_10y": {"value": round(float(df.iloc[-1]["value"]), 4), "method": df.iloc[-1]["method"],
                               "bonds": df.iloc[-1]["bonds"]}}
    return df, latest


PROVIDERS = {"sgs": fetch_sgs, "focus": fetch_focus, "sidra": fetch_sidra, "fred": fetch_fred,
             "demab": fetch_demab}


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
