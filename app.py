"""Brazil Macro Monitor – Streamlit dashboard.

Reads the data committed by the scheduled GitHub Actions refresh (data/), and can refresh live
from the primary sources with the "Refresh now" button.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st
from plotly.subplots import make_subplots

import transforms as tf
from fetch_data import DATA, LATEST_FILE, LOG_FILE, META_FILE, RAW, run_refresh
from series_config import SOURCES, TARGET_SOURCE, source_label, source_links

BRT = ZoneInfo("America/Sao_Paulo")
UTC = ZoneInfo("UTC")
SAMPLE_START = "2010-01-01"
DATA_REPO = os.environ.get("DATA_REPO", "pedroabisamara/brazil-macro-monitor")  # where the scheduled job commits
RAW_GITHUB = "https://raw.githubusercontent.com/{repo}/main/data/"

st.set_page_config(page_title="Brazil Macro Monitor", page_icon="🇧🇷", layout="wide")

BLUE, ORANGE, GREY, GREEN, RED = "#1f5fa8", "#d9822b", "#8a8f98", "#2e8b57", "#c0392b"


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------
def _data_version() -> float:
    files = list(RAW.glob("*.csv")) + [META_FILE, LOG_FILE]
    return max((f.stat().st_mtime for f in files if f.exists()), default=0.0)


@st.cache_data(ttl=600, show_spinner=False)
def sync_from_github() -> str:
    """Pull the data committed by the scheduled GitHub Actions job (checked at most every 10 minutes), so new
    refreshes appear without redeploying the app. Only overwrites local files if the remote refresh is newer."""
    base = RAW_GITHUB.format(repo=DATA_REPO)
    bust = f"?t={int(time.time() // 60)}"  # bypass GitHub's raw-file CDN cache
    try:
        remote = requests.get(base + "metadata.json" + bust, timeout=15)
        remote.raise_for_status()
        remote_meta = remote.json()
    except Exception as e:  # noqa: BLE001
        return f"GitHub sync unavailable ({type(e).__name__})"
    local_meta = json.loads(META_FILE.read_text()) if META_FILE.exists() else {}
    r_ts, l_ts = remote_meta.get("last_attempt_utc", ""), local_meta.get("last_attempt_utc", "")
    if r_ts <= l_ts:
        return f"up to date; GitHub copy from {r_ts[:16].replace('T', ' ')} UTC"
    RAW.mkdir(parents=True, exist_ok=True)
    for name in ["refresh_log.csv", "latest_raw.json"] + [f"raw/{k}.csv" for k in SOURCES]:
        r = requests.get(base + name + bust, timeout=30)
        if r.ok:
            (DATA / name).write_bytes(r.content)
    META_FILE.write_bytes(remote.content)
    return f"synced the {r_ts[:16].replace('T', ' ')} UTC refresh from GitHub"


@st.cache_data(show_spinner=False)
def load_all(_version: float) -> tuple[dict[str, pd.DataFrame], dict, dict, pd.DataFrame]:
    raw = {}
    for key in SOURCES:
        f = RAW / f"{key}.csv"
        if f.exists():
            df = pd.read_csv(f)
            df["date"] = pd.to_datetime(df["date"])
            raw[key] = df
    meta = json.loads(META_FILE.read_text()) if META_FILE.exists() else {}
    latest = json.loads(LATEST_FILE.read_text()) if LATEST_FILE.exists() else {}
    log = pd.read_csv(LOG_FILE, dtype=str) if LOG_FILE.exists() else pd.DataFrame()
    return raw, meta, latest, log


def fmt_ts(iso: str | None) -> str:
    if not iso:
        return "never"
    t = datetime.fromisoformat(iso)
    return f"{t.astimezone(BRT):%d %b %Y, %H:%M} Brasília time (UTC−3) · {t.astimezone(UTC):%H:%M} UTC"


def trigger_github_workflow() -> tuple[bool, str]:
    try:
        token, repo = st.secrets["GITHUB_TOKEN"], st.secrets["GITHUB_REPO"]
    except Exception:  # noqa: BLE001
        return False, "GITHUB_TOKEN / GITHUB_REPO secrets not configured (see README)."
    branch = st.secrets.get("GITHUB_BRANCH", "main")
    r = requests.post(
        f"https://api.github.com/repos/{repo}/actions/workflows/refresh.yml/dispatches",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        json={"ref": branch}, timeout=30)
    if r.status_code == 204:
        return True, "Workflow started. The new data is committed and the app redeploys in ~2–4 minutes."
    return False, f"GitHub API returned {r.status_code}: {r.text[:200]}"


# ---------------------------------------------------------------------------
# Chart helpers
# ---------------------------------------------------------------------------
def base_layout(fig: go.Figure, y_title: str, height: int = 360) -> go.Figure:
    fig.update_layout(height=height, margin=dict(l=10, r=10, t=30, b=10), hovermode="x unified",
                      legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0),
                      yaxis_title=y_title, template="plotly_white")
    return fig


def caption_block(units: str, freq: str, keys: list[str], latest: str, transform: str,
                  extra: str | None = None) -> None:
    src = " · ".join(f"[{source_label(k)}]({source_links(k)[0]})" for k in keys)
    lines = [f"**Units:** {units} &nbsp;|&nbsp; **Frequency:** {freq} &nbsp;|&nbsp; "
             f"**Latest observation:** {latest}",
             f"**Source:** {src}",
             f"**Transformation:** {transform}"]
    if extra:
        lines.append(extra)
    st.caption("  \n".join(lines))


def quarter_label(d: pd.Timestamp) -> str:
    return f"Q{(d.month - 1) // 3 + 1} {d.year}"


def rolling_quarter_label(d: pd.Timestamp) -> str:
    start = d - pd.DateOffset(months=2)
    return f"{start:%b}–{d:%b %Y}"


def obs_label(series: pd.Series, how: str = "%b %Y") -> str:
    return series.index.max().strftime(how) if len(series) else "n/a"


def missing(keys: list[str], raw: dict) -> list[str]:
    return [k for k in keys if k not in raw]


def panel(title: str, keys: list[str], raw: dict):
    """Context manager-ish helper: returns a bordered container, or None if data is missing."""
    box = st.container(border=True)
    box.markdown(f"#### {title}")
    gone = missing(keys, raw)
    if gone:
        box.warning(f"No data yet for: {', '.join(gone)}. Run a refresh (sidebar).")
        return None
    return box


# ---------------------------------------------------------------------------
# Panels
# ---------------------------------------------------------------------------
def p_gdp(raw, start):
    box = panel("1 · Real GDP growth", ["gdp_yoy"], raw)
    if box is None:
        return
    df = raw["gdp_yoy"][raw["gdp_yoy"]["date"] >= start]
    with box:
        colors = [GREEN if v >= 0 else RED for v in df["value"]]
        fig = go.Figure(go.Bar(x=df["date"], y=df["value"], marker_color=colors, name="Real GDP, % y/y",
                               customdata=[quarter_label(d) for d in df["date"]],
                               hovertemplate="%{customdata}: %{y:.1f}%<extra></extra>"))
        st.plotly_chart(base_layout(fig, "% y/y"), width="stretch")
        caption_block("% change vs the same quarter of the previous year (real, chained volumes)", "Quarterly",
                      ["gdp_yoy"], quarter_label(df["date"].iloc[-1]),
                      "None – published by IBGE as a real growth rate. Bars are dated at the quarter's last month.")


def p_unemployment(raw, start):
    box = panel("2 · Unemployment rate", ["unemployment"], raw)
    if box is None:
        return
    df = raw["unemployment"][raw["unemployment"]["date"] >= start]
    with box:
        fig = go.Figure(go.Scatter(x=df["date"], y=df["value"], line=dict(color=BLUE, width=2),
                                   name="Unemployment rate", customdata=[rolling_quarter_label(d) for d in df["date"]],
                                   hovertemplate="%{customdata}: %{y:.1f}%<extra></extra>"))
        st.plotly_chart(base_layout(fig, "% of labour force"), width="stretch")
        caption_block("% of the labour force (persons aged 14+)", "Monthly, rolling 3-month periods",
                      ["unemployment"], rolling_quarter_label(df["date"].iloc[-1]),
                      "None. Each point is the 3-month moving period ending in that month; not seasonally "
                      "adjusted. PNAD Contínua starts in 2012.")


def p_inflation(raw, start):
    box = panel("3 · Inflation vs target: headline and core IPCA", ["ipca_12m"] + tf.CORE_KEYS, raw)
    if box is None:
        return
    head = tf.to_series(raw["ipca_12m"]).loc[start:]
    core = tf.core_average_12m({k: tf.to_series(raw[k]) for k in tf.CORE_KEYS}).loc[start:]
    tgt = tf.inflation_target(head.index)
    with box:
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=tgt.index, y=tgt["upper"], line=dict(width=0), showlegend=False,
                                 hoverinfo="skip"))
        fig.add_trace(go.Scatter(x=tgt.index, y=tgt["lower"], fill="tonexty", line=dict(width=0),
                                 fillcolor="rgba(46,139,87,0.15)", name="Tolerance band",
                                 hovertemplate="Band floor %{y:.2f}%<extra></extra>"))
        fig.add_trace(go.Scatter(x=tgt.index, y=tgt["centre"], line=dict(color=GREEN, dash="dash", width=1),
                                 name="Target centre"))
        fig.add_trace(go.Scatter(x=head.index, y=head, line=dict(color=RED, width=2.5), name="Headline IPCA"))
        fig.add_trace(go.Scatter(x=core.index, y=core, line=dict(color=BLUE, width=2), name="Core (avg of 5)"))
        st.plotly_chart(base_layout(fig, "% over 12 months"), width="stretch")
        caption_block("% change over 12 months", "Monthly", ["ipca_12m"] + tf.CORE_KEYS,
                      obs_label(head),
                      "Headline: published 12-month IPCA. Core: each of BCB's five core measures (EX0, EX3, MS, "
                      "DP, P55) is compounded from monthly % changes to a 12-month change, then averaged.",
                      f"Target and band set by the National Monetary Council ([history]({TARGET_SOURCE})); "
                      "continuous 3.0% ± 1.5 pp target since 2025.")


def p_rates(raw, start):
    box = panel("4 · Monetary policy: Selic target and ex-ante real interest rate", ["selic", "focus_ipca12"], raw)
    if box is None:
        return
    selic = tf.to_series(raw["selic"])
    exp = tf.to_series(raw["focus_ipca12"])
    real = tf.ex_ante_real_rate(selic, exp).loc[start:]
    selic = selic.loc[start:]
    exp = exp.loc[start:]
    with box:
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=selic.index, y=selic, line=dict(color=BLUE, width=2, shape="hv"),
                                 name="Selic target"))
        fig.add_trace(go.Scatter(x=exp.index, y=exp, line=dict(color=GREY, width=1.5, dash="dot"),
                                 name="Expected inflation, next 12m (Focus)"))
        fig.add_trace(go.Scatter(x=real.index, y=real, line=dict(color=ORANGE, width=2),
                                 name="Ex-ante real rate"))
        st.plotly_chart(base_layout(fig, "% per year"), width="stretch")
        caption_block("% per year", "Daily (Selic changes only at Copom meetings; Focus is a weekly-to-daily survey)",
                      ["selic", "focus_ipca12"],
                      f"Selic {obs_label(selic, '%d %b %Y')} · Focus {obs_label(exp, '%d %b %Y')}",
                      "Ex-ante real rate = (1 + Selic) / (1 + expected inflation over the next 12 months) − 1 "
                      "(exact Fisher equation), computed on each Focus survey date.")


def p_yield(raw, start):
    box = panel("5 · 10-year government bond yield (fixed-rate)", ["yield_10y", "selic"], raw)
    if box is None:
        return
    df = raw["yield_10y"][raw["yield_10y"]["date"] >= start]
    y = pd.Series(df["value"].values, index=df["date"])
    selic = tf.to_series(raw["selic"]).loc[start:]
    slope = (y - selic.reindex(y.index, method="ffill")).dropna()
    with box:
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=y.index, y=y, line=dict(color=BLUE, width=2), name="≈10-year yield",
                                 customdata=df[["method", "bonds"]].values,
                                 hovertemplate="%{y:.2f}% (%{customdata[0]}: %{customdata[1]})<extra></extra>"))
        fig.add_trace(go.Scatter(x=selic.index, y=selic, line=dict(color=GREY, width=1.5, shape="hv"),
                                 name="Selic target (reference)"))
        fig.add_trace(go.Scatter(x=slope.index, y=slope, line=dict(color=ORANGE, width=1.2), name="Slope: 10y − Selic",
                                 yaxis="y2"))
        fig.update_layout(yaxis2=dict(title="Slope, pp", overlaying="y", side="right", showgrid=False,
                                      zeroline=True))
        st.plotly_chart(base_layout(fig, "% per year"), width="stretch")
        caption_block("% per year (slope in percentage points, right axis)", "Daily (business days)",
                      ["yield_10y"], obs_label(y, "%d %b %Y"),
                      "Constant-maturity ≈10-year yield from actual secondary-market trades of fixed-rate federal "
                      "bonds (BCB/Demab, extra-group trades): LTN = BCB's average traded rate; NTN-F = yield "
                      "solved from the average traded price (10% coupon, du/252, Brazilian business days). Linear "
                      "interpolation between the two bonds bracketing 10 years; if none reaches 10 years "
                      "(maturities have ranged ~9–11 years since 2010) the longest bond is used. Slope = 10y "
                      "yield − Selic target (negative = inverted curve).")


def p_fx(raw, start):
    box = panel("6 · Nominal exchange rate and volatility", ["ptax"], raw)
    if box is None:
        return
    fx = tf.to_series(raw["ptax"])
    vol = tf.rolling_volatility(fx)
    fx, vol = fx.loc[start:], vol.loc[start:]
    lo, hi = tf.fx_interval(fx.iloc[-1], vol.iloc[-1])
    with box:
        c1, c2, c3 = st.columns(3)
        c1.metric("BRL per USD", f"{fx.iloc[-1]:.3f}", f"{(fx.iloc[-1] / fx.iloc[-22] - 1) * 100:+.1f}% 1m",
                  delta_color="inverse", help="Red/up = the real weakened over the last ~22 business days")
        c2.metric("Volatility, 3m ann.", f"{vol.iloc[-1]:.1f}%")
        c3.metric("95% range, 1 year", f"{lo:.2f}–{hi:.2f}", help="spot × exp(±1.96 × annual volatility)")
        fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.65, 0.35], vertical_spacing=0.06)
        fig.add_trace(go.Scatter(x=fx.index, y=fx, line=dict(color=BLUE, width=1.5), name="BRL per USD"), 1, 1)
        fig.add_trace(go.Scatter(x=vol.index, y=vol, line=dict(color=ORANGE, width=1.5),
                                 name="Volatility, % annualised"), 2, 1)
        fig.update_yaxes(title_text="BRL per USD", row=1, col=1)
        fig.update_yaxes(title_text="% p.a.", row=2, col=1)
        st.plotly_chart(base_layout(fig, "", height=440), width="stretch")
        caption_block("BRL per USD (top); % per year (bottom)", "Daily (business days)", ["ptax"],
                      obs_label(fx, "%d %b %Y"),
                      "Volatility = standard deviation of daily log changes over the last 63 business days (~3 "
                      "months) × √252. The 95% range assumes normally distributed log changes: "
                      "spot × exp(±1.96 × σ).",
                      "**Quotation convention: BRL per USD.** An increase means the real *depreciates* "
                      "(more reais per dollar); a decrease means it appreciates.")


def p_rer(raw, start):
    box = panel("7 · Real exchange rate vs the US dollar", ["ptax", "ipca_m", "us_cpi"], raw)
    if box is None:
        return
    rer = tf.real_exchange_rate(tf.to_series(raw["ptax"]), tf.price_index(tf.to_series(raw["ipca_m"])),
                                tf.to_series(raw["us_cpi"]), base_start=SAMPLE_START).loc[start:]
    with box:
        fig = go.Figure()
        fig.add_hrect(y0=rer.min(), y1=100, fillcolor="rgba(31,95,168,0.05)", line_width=0)
        fig.add_hline(y=100, line=dict(color=GREY, dash="dash"),
                      annotation_text="Average since 2010 = 100", annotation_position="top left")
        fig.add_trace(go.Scatter(x=rer.index, y=rer, line=dict(color=BLUE, width=2), name="Real exchange rate"))
        st.plotly_chart(base_layout(fig, "Index, 2010–latest average = 100"), width="stretch")
        caption_block("Index, average since Jan 2010 = 100", "Monthly", ["ptax", "ipca_m", "us_cpi"],
                      obs_label(rer),
                      "RER = (monthly-average PTAX BRL per USD × US CPI) / Brazil IPCA price index (IPCA index "
                      "built by chaining monthly % changes), rebased so its 2010–latest average = 100.",
                      "**Convention:** an increase = real *depreciation* of the BRL (US goods cost more in "
                      "Brazil). Above 100 = the real is cheap relative to its average (undervalued in relative-PPP "
                      "terms); below 100 = expensive (overvalued).")


def p_fiscal(raw, start):
    box = panel("8 · Public finances: primary balance and gross debt", ["nfsp_primary", "gross_debt"], raw)
    if box is None:
        return
    pb = tf.primary_balance(tf.to_series(raw["nfsp_primary"])).loc[start:]
    debt = tf.to_series(raw["gross_debt"]).loc[start:]
    with box:
        fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.08,
                            subplot_titles=("Primary balance (+ = surplus)", "General government gross debt"))
        fig.add_trace(go.Bar(x=pb.index, y=pb, marker_color=[GREEN if v >= 0 else RED for v in pb],
                             name="Primary balance"), 1, 1)
        fig.add_trace(go.Scatter(x=debt.index, y=debt, line=dict(color=BLUE, width=2), name="Gross debt"), 2, 1)
        fig.update_yaxes(title_text="% of GDP", row=1, col=1)
        fig.update_yaxes(title_text="% of GDP", row=2, col=1)
        fig = base_layout(fig, "", height=460)
        fig.update_layout(showlegend=False, margin=dict(t=40))
        st.plotly_chart(fig, width="stretch")
        caption_block("% of GDP (primary balance: 12-month sum)", "Monthly", ["nfsp_primary", "gross_debt"],
                      f"Primary {obs_label(pb)} · Debt {obs_label(debt)}",
                      "Primary balance = −1 × NFSP primary result (BCB reports a borrowing requirement, where "
                      "positive = deficit; the sign is flipped so a surplus plots above zero). Consolidated public "
                      "sector, excluding interest. Gross debt as published (2008 methodology).")


def p_current_account(raw, start):
    box = panel("9 · Current account balance", ["current_account"], raw)
    if box is None:
        return
    ca = tf.to_series(raw["current_account"]).loc[start:]
    with box:
        fig = go.Figure(go.Scatter(x=ca.index, y=ca, line=dict(color=BLUE, width=2), fill="tozeroy",
                                   fillcolor="rgba(31,95,168,0.12)", name="Current account"))
        fig.add_hline(y=0, line=dict(color=GREY))
        st.plotly_chart(base_layout(fig, "% of GDP"), width="stretch")
        caption_block("% of GDP, 12-month sum (negative = deficit)", "Monthly", ["current_account"], obs_label(ca),
                      "None – published by BCB as the 12-month current-account balance relative to 12-month GDP "
                      "in US dollars.")


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
def main() -> None:
    sync_status = sync_from_github()
    raw, meta, latest, log = load_all(_data_version())

    # ---- Sidebar: refresh controls ----
    with st.sidebar:
        st.header("Refresh")
        if st.button("🔄 Refresh now (live fetch)", width="stretch",
                     help="Downloads every series from its primary source and appends a row to the refresh log."):
            with st.spinner("Fetching from BCB, IBGE, FRED and Tesouro Nacional…"):
                row = run_refresh(trigger="manual (app button)")
            st.cache_data.clear()
            st.session_state["last_manual"] = row
            st.rerun()
        if "last_manual" in st.session_state:
            r = st.session_state["last_manual"]
            (st.success if r["status"] == "Success" else st.warning)(
                f"{r['status']}: {r['series_ok']} series OK, {r['series_failed']} failed "
                f"({r['duration_s']} s).")
        st.caption("The in-app refresh updates this running app. The scheduled GitHub Actions job commits the "
                   f"data to the repository, and the app syncs it from GitHub every 10 minutes ({sync_status}).")
        if st.button("⚙️ Run the scheduled job now (GitHub)", width="stretch"):
            ok, msg = trigger_github_workflow()
            (st.success if ok else st.error)(msg)
        st.divider()
        start_year = st.slider("Chart sample starts in", 2010, 2024, 2010)
        st.caption("Default sample: Jan 2010 onward – long enough to cover the 2015-16 recession, the "
                   "pandemic and recent policy cycles.")

    start = f"{start_year}-01-01"

    # ---- Header ----
    st.title("🇧🇷 Brazil Macro Monitor")
    st.markdown("**Question:** How well is Brazil's economy doing under the current government, and what does that "
                "imply for investing in Brazilian assets? Nine indicators: growth and jobs, inflation and monetary "
                "policy, the currency, and fiscal and external balances.")

    status = meta.get("last_attempt_status", "—")
    badge = {"Success": "🟢", "Partial": "🟠", "Fail": "🔴"}.get(status, "⚪")
    c1, c2 = st.columns([3, 2])
    with c1:
        st.info(f"**Last successful data refresh:** {fmt_ts(meta.get('last_refresh_utc'))}  \n"
                f"Last attempt: {fmt_ts(meta.get('last_attempt_utc'))} · {badge} {status}")
    with c2:
        st.caption("The refresh time is when the dashboard last downloaded the data. It differs from each "
                   "series' **latest observation date** (shown under every chart), which depends on the source's "
                   "release calendar – e.g. GDP is quarterly and published with a ~2-month lag.")

    if not raw:
        st.warning("No data has been downloaded yet. Click **Refresh now** in the sidebar, or run the GitHub "
                   "Actions workflow.")
        st.stop()

    # ---- Snapshot ----
    st.subheader("Snapshot")
    snap = []

    def add(label, key, fmt="{:.1f}%", transform=None):
        if key in raw:
            s = tf.to_series(raw[key])
            if transform is not None:
                s = transform(s)
            d = s.index[-1]
            when = quarter_label(d) if key == "gdp_yoy" else (
                rolling_quarter_label(d) if key == "unemployment" else
                (f"{d:%d %b %Y}" if SOURCES[key]["freq"].startswith("Daily") else f"{d:%b %Y}"))
            snap.append((label, fmt.format(s.iloc[-1]), when))

    add("Real GDP, y/y", "gdp_yoy")
    add("Unemployment", "unemployment")
    add("IPCA, 12m", "ipca_12m", "{:.2f}%")
    add("Selic target", "selic", "{:.2f}%")
    add("≈10y yield", "yield_10y", "{:.2f}%")
    add("BRL per USD", "ptax", "{:.3f}")
    add("Primary bal., % GDP", "nfsp_primary", "{:+.2f}%", tf.primary_balance)
    add("Gross debt, % GDP", "gross_debt")
    add("Current acct, % GDP", "current_account", "{:+.2f}%")
    for chunk in (snap[:5], snap[5:]):
        cols = st.columns(5)
        for c, (label, val, when) in zip(cols, chunk):
            c.metric(label, val, help="Latest observation of the source series")
            c.caption(f"Latest obs.: {when}")

    # ---- Panels ----
    st.header("Growth and jobs")
    a, b = st.columns(2)
    with a:
        p_gdp(raw, start)
    with b:
        p_unemployment(raw, start)

    st.header("Inflation, monetary policy and interest rates")
    p_inflation(raw, start)
    a, b = st.columns(2)
    with a:
        p_rates(raw, start)
    with b:
        p_yield(raw, start)

    st.header("The currency")
    a, b = st.columns(2)
    with a:
        p_fx(raw, start)
    with b:
        p_rer(raw, start)

    st.header("Public finances and the external balance")
    a, b = st.columns(2)
    with a:
        p_fiscal(raw, start)
    with b:
        p_current_account(raw, start)

    # ---- Refresh log / verification / method ----
    st.header("Refresh log and data verification")
    t1, t2, t3 = st.tabs(["🗒️ Refresh log", "🔍 Data verification", "📘 Methods and class frameworks"])

    with t1:
        st.markdown(f"**Last successful refresh:** {fmt_ts(meta.get('last_refresh_utc'))}  \n"
                    f"**Last fully successful refresh (all series OK):** {fmt_ts(meta.get('last_full_success_utc'))}")
        if not log.empty:
            st.dataframe(log.iloc[::-1], width="stretch", hide_index=True,
                         column_config={"notes": st.column_config.TextColumn("errors / notes", width="large")})
        st.markdown("**Status by series**")
        rows = []
        for key, s in SOURCES.items():
            m = meta.get("series", {}).get(key, {})
            rows.append({"series": key, "name": s["name"], "status": m.get("status", "—"),
                         "last successful fetch (UTC)": m.get("last_success_utc", "—"),
                         "latest observation": m.get("latest_obs", "—"), "observations": m.get("n_obs", "—"),
                         "error": m.get("error") or ""})
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

    with t2:
        st.markdown("Latest **raw** observation of every source series, exactly as returned by the source on the "
                    "last refresh. Open the API link (machine-readable) or the source page to verify it.")
        rows = []
        for key, s in SOURCES.items():
            m = meta.get("series", {}).get(key, {})
            lr = latest.get(key, {})
            page, api = source_links(key)
            rows.append({"series": s["name"], "provider / code": source_label(key), "units": s["unit"],
                         "frequency": s["freq"], "latest date": m.get("latest_obs", "—"),
                         "latest value": m.get("latest_value", "—"),
                         "raw record from source": json.dumps(lr.get("record", {}), ensure_ascii=False)[:400],
                         "API URL": api, "source page": page})
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True,
                     column_config={"API URL": st.column_config.LinkColumn(),
                                    "source page": st.column_config.LinkColumn()})
        st.caption("How to verify: open the API URL – BCB SGS returns the last observation as JSON "
                   "{'data': dd/mm/yyyy, 'valor': …}; IBGE SIDRA returns the last period (field V = value); FRED "
                   "returns the full CSV (check the last line); for the 10-year yield, the BCB trades used on the "
                   "latest date are listed below, so the interpolation can be recomputed by hand.")
        if "yield_10y" in latest:
            with st.expander("10-year yield: BCB secondary-market trades used on the latest date"):
                st.json(latest["yield_10y"].get("record", {}))
        st.download_button("Download all raw data (CSV, long format)",
                           pd.concat([df.assign(series=k)[["series", "date", "value"]] for k, df in raw.items()])
                           .to_csv(index=False).encode(), "brazil_macro_raw.csv", "text/csv")

    with t3:
        st.markdown("""
| Panel | Framework from class |
|---|---|
| Real GDP growth, unemployment | Output gap term of the **Taylor rule**; overall performance of the economy |
| Headline vs core inflation and target | **Quantity theory** and central bank credibility; central banks steer by **core inflation** |
| Selic and ex-ante real rate | **Fisher equation** (R ≈ r + π); policy stance vs a **Taylor rule**; carry for BRL investors |
| 10-year yield and slope | **Yield curve**: an inverted curve (10y < Selic) often signals expected easing or a slowdown |
| BRL/USD and volatility | **Volatility** and confidence intervals; the **random walk** is the hard-to-beat short-run forecast |
| Real exchange rate | **Relative PPP / real exchange rate**: deviations from the average signal over/undervaluation |
| Primary balance and gross debt | Fiscal sustainability; pressure on monetary policy and the sovereign risk premium |
| Current account | External financing needs; vulnerability to sudden stops and currency depreciation |

**Limitations.** Government yields include term and default premia; the 10-year yield is built from average
traded prices on each day, so thinly traded days are noisier.
The bilateral RER uses consumer price indices (not traded-goods prices) and the USD only. Monthly data are not
seasonally adjusted except where noted. Macro outcomes reflect global shocks and policy lags, not only
current-government decisions.
""")


if __name__ == "__main__":
    main()
