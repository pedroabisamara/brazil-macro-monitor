"""Transformations from raw source series to the dashboard's panels (pure functions, unit-tested)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from series_config import CONTINUOUS_TARGET, INFLATION_TARGET

CORE_KEYS = ["core_ex0", "core_ex3", "core_ms", "core_dp", "core_p55"]


def to_series(df: pd.DataFrame) -> pd.Series:
    return pd.Series(df["value"].values, index=pd.to_datetime(df["date"])).sort_index()


def compound_12m(monthly_pct: pd.Series) -> pd.Series:
    """12-month % change from monthly % changes: prod(1 + x/100) over 12 months − 1."""
    factors = 1 + monthly_pct / 100
    return (factors.rolling(12).apply(np.prod, raw=True) - 1) * 100


def core_average_12m(cores: dict[str, pd.Series], min_measures: int = 3) -> pd.Series:
    """Average of the 12-month change of BCB's core measures (EX0, EX3, MS, DP, P55)."""
    df = pd.DataFrame({k: compound_12m(v) for k, v in cores.items()})
    avg = df.mean(axis=1)
    return avg[df.notna().sum(axis=1) >= min_measures].dropna()


def price_index(monthly_pct: pd.Series) -> pd.Series:
    return (1 + monthly_pct / 100).cumprod()


def inflation_target(index: pd.DatetimeIndex) -> pd.DataFrame:
    rows = [INFLATION_TARGET.get(d.year, CONTINUOUS_TARGET) for d in index]
    centre = np.array([r[0] for r in rows])
    tol = np.array([r[1] for r in rows])
    return pd.DataFrame({"centre": centre, "lower": centre - tol, "upper": centre + tol}, index=index)


def ex_ante_real_rate(selic: pd.Series, expected_inflation: pd.Series) -> pd.Series:
    """Fisher equation, exact form: (1 + i) / (1 + πᵉ) − 1, on the dates of the Focus survey."""
    s = selic.sort_index()
    e = expected_inflation.sort_index()
    i = s.reindex(e.index, method="ffill")
    real = ((1 + i / 100) / (1 + e / 100) - 1) * 100
    return real.dropna()


def rolling_volatility(fx: pd.Series, window: int = 63, periods: int = 252) -> pd.Series:
    """Annualised standard deviation of daily log changes, in %."""
    r = np.log(fx).diff()
    return (r.rolling(window).std() * np.sqrt(periods) * 100).dropna()


def fx_interval(spot: float, annual_vol_pct: float, horizon_years: float = 1.0, z: float = 1.96):
    """Range for the spot rate under normally distributed log changes (Volatility slides)."""
    s = annual_vol_pct / 100 * np.sqrt(horizon_years)
    return spot * np.exp(-z * s), spot * np.exp(z * s)


def real_exchange_rate(ptax_daily: pd.Series, ipca_index: pd.Series, us_cpi: pd.Series,
                       base_start: str = "2010-01-01") -> pd.Series:
    """Bilateral RER = (BRL per USD × US CPI) / Brazil IPCA, rebased so the average since base_start = 100.

    Higher = more BRL needed for the same US basket = real depreciation of the real.
    """
    s = ptax_daily.resample("MS").mean()
    p_br = ipca_index.copy()
    p_br.index = p_br.index.to_period("M").to_timestamp()
    p_us = us_cpi.copy()
    p_us.index = p_us.index.to_period("M").to_timestamp()
    df = pd.concat({"s": s, "p_us": p_us, "p_br": p_br}, axis=1).dropna()
    rer = df["s"] * df["p_us"] / df["p_br"]
    base = rer[rer.index >= base_start]
    return (rer / base.mean() * 100).loc[base_start:]


def primary_balance(nfsp_primary: pd.Series) -> pd.Series:
    """NFSP is a borrowing requirement (+ = deficit); flip sign so + = surplus."""
    return -nfsp_primary
