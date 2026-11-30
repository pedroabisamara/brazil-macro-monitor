"""Run with:  python -m pytest -q   (no network needed – sources are mocked)."""
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import fetch_data  # noqa: E402
import transforms as tf  # noqa: E402
from tests import mock_sources  # noqa: E402


# ---------------- transforms ----------------
def test_compound_12m():
    s = pd.Series([1.0] * 12, index=pd.date_range("2020-01-01", periods=12, freq="MS"))
    assert math.isclose(tf.compound_12m(s).iloc[-1], (1.01 ** 12 - 1) * 100)


def test_fisher_exact():
    idx = pd.to_datetime(["2026-01-02"])
    real = tf.ex_ante_real_rate(pd.Series([15.0], idx), pd.Series([4.0], idx))
    assert math.isclose(real.iloc[0], (1.15 / 1.04 - 1) * 100)


def test_primary_balance_sign():
    # BCB NFSP: Dec-2022 = -1.25 (a surplus) -> +1.25 on the chart
    assert tf.primary_balance(pd.Series([-1.25])).iloc[0] == 1.25


def test_volatility_constant_returns():
    fx = pd.Series(np.exp(np.arange(300) * 0.001), index=pd.bdate_range("2020-01-01", periods=300))
    assert tf.rolling_volatility(fx).abs().max() < 1e-8


def test_fx_interval():
    lo, hi = tf.fx_interval(5.0, 15.0)
    assert math.isclose(lo, 5 * math.exp(-1.96 * 0.15)) and math.isclose(hi, 5 * math.exp(1.96 * 0.15))


def test_rer_rebased_and_direction():
    m = pd.date_range("2010-01-01", periods=24, freq="MS")
    ptax = pd.Series(np.linspace(2, 4, len(pd.bdate_range(m[0], m[-1] + pd.offsets.MonthEnd(0)))),
                     index=pd.bdate_range(m[0], m[-1] + pd.offsets.MonthEnd(0)))
    flat = pd.Series(100.0, index=m)
    rer = tf.real_exchange_rate(ptax, flat, flat)
    assert math.isclose(rer.mean(), 100)
    assert rer.iloc[-1] > rer.iloc[0]  # more BRL per USD with equal inflation = real depreciation


def test_inflation_target_table():
    t = tf.inflation_target(pd.to_datetime(["2015-06-01", "2023-06-01", "2026-06-01"]))
    assert list(t["centre"]) == [4.5, 3.25, 3.0] and list(t["upper"]) == [6.5, 4.75, 4.5]


def test_business_day_count_matches_bcb_ltn_rates():
    # BCB published LTN TAXA MED on 27/11/2026: 14.8875 (Jan-2032, PU 495.231549), 13.8762 (Jan-2028, PU 867.793212)
    s = pd.Timestamp("2026-11-27").date()
    for mat, pu, rate in [("2032-01-01", 495.231549, 14.8875), ("2028-01-01", 867.793212, 13.8762)]:
        du = fetch_data.business_days(s, pd.Timestamp(mat).date())
        assert abs(((1000 / pu) ** (252 / du) - 1) * 100 - rate) < 0.001


def test_ntnf_yield_roundtrip():
    s, m = pd.Timestamp("2026-11-27"), pd.Timestamp("2037-01-01")
    pays, d = [], m
    while d > s:
        pays.append(d)
        d -= pd.DateOffset(months=6)
    pays = sorted(pays)
    t = fetch_data.business_days([s.date()] * len(pays), [p.date() for p in pays]) / 252
    cf = np.full(len(pays), fetch_data.NTNF_COUPON)
    cf[-1] += 1000
    price = (cf / 1.15 ** t).sum()
    assert abs(fetch_data.ntnf_yield(price, s, m) - 15.0) < 1e-6


def test_constant_maturity_interpolation_and_longest_rule():
    d = pd.Timestamp("2027-01-01")
    pts = pd.DataFrame({"date": [d, d], "SIGLA": ["LTN", "NTN-F"], "ttm": [4.0, 10.0], "taxa": [13.0, 14.0],
                        "maturity": [pd.Timestamp("2031-01-01"), pd.Timestamp("2037-01-01")]})
    assert math.isclose(fetch_data.constant_maturity(pts)["value"].iloc[0], 14.0)
    pts.loc[1, "ttm"] = 9.0
    out = fetch_data.constant_maturity(pts)
    assert out["method"].iloc[0].startswith("longest bond") and out["value"].iloc[0] == 14.0


def test_strip_rows_are_ignored():
    d = pd.Timestamp("2026-08-14")
    trades = pd.DataFrame({
        "date": [d] * 4, "SIGLA": ["NTN-F"] * 4,
        "maturity": pd.to_datetime(["2035-01-01", "2037-01-01", "2037-01-01", "2036-07-01"]),
        "pu": [802.43895, 778.99009, 11.872478, 12.742048], "taxa": [np.nan] * 4, "n_oper": [14, 15, 1, 1]})
    y = fetch_data.bond_yields(trades)
    assert len(y) == 2 and y["taxa"].between(14, 17).all()  # strips (PU ~12) and July maturity dropped


def test_sidra_period_codes():
    assert fetch_data.sidra_period_to_date("202602", quarterly=True) == pd.Timestamp("2026-06-01")
    assert fetch_data.sidra_period_to_date("202610", quarterly=False) == pd.Timestamp("2026-10-01")


# ---------------- end-to-end refresh with mocked sources ----------------
@pytest.fixture()
def tmp_data(tmp_path, monkeypatch):
    for name, sub in [("DATA", ""), ("RAW", "raw")]:
        monkeypatch.setattr(fetch_data, name, tmp_path / sub if sub else tmp_path)
    monkeypatch.setattr(fetch_data, "META_FILE", tmp_path / "metadata.json")
    monkeypatch.setattr(fetch_data, "LOG_FILE", tmp_path / "refresh_log.csv")
    monkeypatch.setattr(fetch_data, "LATEST_FILE", tmp_path / "latest_raw.json")
    monkeypatch.setattr(fetch_data, "SESSION", mock_sources.MockSession())
    return tmp_path


def test_full_refresh_and_log(tmp_data):
    row = fetch_data.run_refresh(trigger="test")
    assert row["status"] == "Success", row["notes"]
    assert row["series_ok"] == len(fetch_data.SOURCES)
    selic = pd.read_csv(tmp_data / "raw" / "selic.csv")
    assert pd.to_datetime(selic["date"]).max() <= pd.Timestamp.today()  # forward-dated rows removed
    # second run: no new observations, but a new log row is still written
    row2 = fetch_data.run_refresh(trigger="test-2")
    log = pd.read_csv(tmp_data / "refresh_log.csv")
    assert len(log) == 2 and row2["new_observations"].startswith("none")


def test_focus_url_uses_percent20(tmp_data):
    fetch_data.run_refresh(trigger="t", keys=["focus_ipca12"])
    url = [u for u in mock_sources.REQUEST_LOG if "olinda" in u][-1]
    assert "%20" in url and "+" not in url


def test_fred_stall_falls_back_to_bls(tmp_data, monkeypatch):
    class StallingFred(mock_sources.MockSession):
        def get(self, url, params=None, **kw):
            if "fred.stlouisfed.org" in url:
                raise fetch_data.requests.exceptions.ReadTimeout("stalled")
            return mock_sources.fake_get(url, params=params)
    monkeypatch.setattr(fetch_data, "SESSION", StallingFred())
    row = fetch_data.run_refresh(trigger="t", keys=["us_cpi"])
    assert row["status"] == "Success"
    df = pd.read_csv(tmp_data / "raw" / "us_cpi.csv")
    assert df["date"].min() <= "2008-01-01" and len(df) > 200  # full history backfilled via POST
    assert "2025-10-01" not in set(df["date"])  # BLS '-' (missing month) is dropped


def test_demab_skips_missing_current_month(tmp_data, monkeypatch):
    real = mock_sources.fake_get
    def no_current_month(url, params=None, **kw):
        if f"NegE{mock_sources.TODAY:%Y%m}" in url:
            return mock_sources.FakeResponse(status=404)
        return real(url, params=params)
    class S(mock_sources.MockSession):
        def get(self, url, params=None, **kw):
            return no_current_month(url, params=params)
    monkeypatch.setattr(fetch_data, "SESSION", S())
    row = fetch_data.run_refresh(trigger="t", keys=["yield_10y"])
    assert row["status"] == "Success"


def test_non_json_reply_is_retried(tmp_data, monkeypatch):
    monkeypatch.setattr(fetch_data.time, "sleep", lambda s: None)
    calls = {"n": 0}
    class Flaky(mock_sources.MockSession):
        def get(self, url, params=None, **kw):
            if "bcdata.sgs.432" in url and calls["n"] < 1:
                calls["n"] += 1
                return mock_sources.FakeResponse(text="")  # empty body, like BCB's occasional hiccup
            return mock_sources.fake_get(url, params=params)
    monkeypatch.setattr(fetch_data, "SESSION", Flaky())
    assert fetch_data.run_refresh(trigger="t", keys=["selic"])["status"] == "Success"


def test_partial_failure_keeps_previous_data(tmp_data, monkeypatch):
    fetch_data.run_refresh(trigger="seed")
    class Broken(mock_sources.MockSession):
        def get(self, url, params=None, **kw):
            if "apisidra" in url:
                raise fetch_data.requests.exceptions.ConnectionError("IBGE down")
            return mock_sources.fake_get(url, params=params)
    monkeypatch.setattr(fetch_data, "SESSION", Broken())
    row = fetch_data.run_refresh(trigger="partial")
    assert row["status"] == "Partial" and "gdp_yoy" in row["failed_series"]
    assert (tmp_data / "raw" / "gdp_yoy.csv").exists()  # previous good file kept
