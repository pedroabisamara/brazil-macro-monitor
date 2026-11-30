"""Source-series catalogue: one entry per series pulled from a primary source.

Every chart caption and the Data Verification tab are generated from this file,
so units, frequency, source and links live in one place.
"""

SGS_API = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{code}/dados"
SGS_LAST = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{code}/dados/ultimos/1?formato=json"
SGS_PAGE = ("https://www3.bcb.gov.br/sgspub/consultarvalores/consultarValoresSeries.do?"
            "method=consultarGraficoPorId&hdOidSeriesSelecionadas={code}")

FOCUS_ENDPOINT = ("https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/"
                  "ExpectativasMercadoInflacao12Meses")
FOCUS_PAGE = "https://www.bcb.gov.br/publicacoes/focus"
SIDRA_API = "https://apisidra.ibge.gov.br/values"
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={code}"
FRED_PAGE = "https://fred.stlouisfed.org/series/{code}"
DEMAB_ZIP = "https://www4.bcb.gov.br/pom/demab/negociacoes/download/NegE{ym}.ZIP"
DEMAB_PAGE = "https://dadosabertos.bcb.gov.br/dataset/negociacao-de-titulos-federais-no-mercado-secundario"

FETCH_START = "2008-01-01"  # earlier than the chart sample so 12-month transforms exist from 2010
YIELD_START = "2010-01-01"  # first month of BCB secondary-market files downloaded for the 10-year yield

SOURCES: dict[str, dict] = {
    # ---------------- BCB SGS ----------------
    "ipca_m": dict(provider="sgs", code=433, freq="Monthly", unit="% change, month on month",
                   name="IPCA – monthly % change", agency="IBGE, published via BCB SGS"),
    "ipca_12m": dict(provider="sgs", code=13522, freq="Monthly", unit="% change over 12 months",
                     name="IPCA – 12-month % change", agency="IBGE, published via BCB SGS"),
    "core_ex0": dict(provider="sgs", code=11427, freq="Monthly", unit="% m/m",
                     name="Core IPCA – EX0 (exclusion)", agency="BCB"),
    "core_ex3": dict(provider="sgs", code=27839, freq="Monthly", unit="% m/m",
                     name="Core IPCA – EX3 (exclusion)", agency="BCB"),
    "core_ms": dict(provider="sgs", code=4466, freq="Monthly", unit="% m/m",
                    name="Core IPCA – MS (smoothed trimmed mean)", agency="BCB"),
    "core_dp": dict(provider="sgs", code=16122, freq="Monthly", unit="% m/m",
                    name="Core IPCA – DP (double weighting)", agency="BCB"),
    "core_p55": dict(provider="sgs", code=28750, freq="Monthly", unit="% m/m",
                     name="Core IPCA – P55 (55th percentile)", agency="BCB"),
    "selic": dict(provider="sgs", code=432, freq="Daily", unit="% per year",
                  name="Selic target rate (Copom)", agency="BCB", daily=True),
    "ptax": dict(provider="sgs", code=1, freq="Daily (business days)", unit="BRL per USD",
                 name="BRL/USD exchange rate – PTAX, selling", agency="BCB", daily=True),
    "nfsp_primary": dict(provider="sgs", code=5793, freq="Monthly", unit="% of GDP, 12-month sum",
                         name="Public-sector borrowing requirement, primary (NFSP) – consolidated public sector",
                         agency="BCB"),
    "gross_debt": dict(provider="sgs", code=13762, freq="Monthly", unit="% of GDP",
                       name="General government gross debt (DBGG)", agency="BCB"),
    "current_account": dict(provider="sgs", code=23079, freq="Monthly", unit="% of GDP, 12-month sum",
                            name="Current account balance", agency="BCB"),
    # ---------------- BCB Focus ----------------
    "focus_ipca12": dict(provider="focus", code="ExpectativasMercadoInflacao12Meses · IPCA · median · smoothed",
                         freq="Daily (business days)", unit="% over the next 12 months",
                         name="Focus survey – expected IPCA inflation, next 12 months (median)", agency="BCB"),
    # ---------------- IBGE SIDRA ----------------
    "gdp_yoy": dict(provider="sidra", code="Table 5932 · var 6561 · GDP at market prices (c11255/90707)",
                    path="/t/5932/n1/all/v/6561/p/all/c11255/90707",
                    freq="Quarterly", unit="% change vs same quarter of previous year",
                    name="Real GDP growth (quarterly national accounts)", agency="IBGE",
                    page="https://sidra.ibge.gov.br/tabela/5932"),
    "unemployment": dict(provider="sidra", code="Table 6381 · var 4099",
                         path="/t/6381/n1/all/v/4099/p/all",
                         freq="Monthly (rolling 3-month period)", unit="% of labour force",
                         name="Unemployment rate, persons 14+ (PNAD Contínua)", agency="IBGE",
                         page="https://sidra.ibge.gov.br/tabela/6381"),
    # ---------------- FRED ----------------
    "us_cpi": dict(provider="fred", code="CPIAUCSL", freq="Monthly", unit="Index 1982-84=100, seasonally adjusted",
                   name="US CPI, all urban consumers", agency="U.S. BLS, via FRED (BLS API fallback)"),
    # ---------------- BCB Demab: secondary-market trades of federal bonds ----------------
    "yield_10y": dict(provider="demab", code="Demab NegE files · LTN rate + NTN-F yield from average price",
                      freq="Daily (business days)", unit="% per year",
                      name="≈10-year fixed-rate government bond yield", agency="BCB (Selic secondary-market trades)"),
}


def source_links(key: str) -> tuple[str, str]:
    """(human-readable page, machine API URL for the latest observation)."""
    s = SOURCES[key]
    p = s["provider"]
    if p == "sgs":
        return SGS_PAGE.format(code=s["code"]), SGS_LAST.format(code=s["code"])
    if p == "focus":
        api = (FOCUS_ENDPOINT + "?$filter=Indicador%20eq%20'IPCA'%20and%20Suavizada%20eq%20'S'%20and%20"
               "baseCalculo%20eq%200&$orderby=Data%20desc&$top=1&$format=json&$select=Data,Mediana")
        return FOCUS_PAGE, api
    if p == "sidra":
        return s["page"], SIDRA_API + s["path"].replace("/p/all", "/p/last%201")
    if p == "fred":
        return FRED_PAGE.format(code=s["code"]), FRED_CSV.format(code=s["code"])
    if p == "demab":
        from datetime import date
        return DEMAB_PAGE, DEMAB_ZIP.format(ym=f"{date.today():%Y%m}")
    raise KeyError(p)


def source_label(key: str) -> str:
    s = SOURCES[key]
    code = f"SGS {s['code']}" if s["provider"] == "sgs" else s["code"]
    return f"{s['agency']} · {code}"


# Inflation target (CMN). Centre and tolerance band, percentage points.
# 2010-2016: 4.5 ± 2.0; 2017-2018: 4.5 ± 1.5; then 4.25, 4.0, 3.75, 3.5, 3.25, 3.0 (± 1.5).
# From 2025 the target is continuous at 3.0 ± 1.5.
INFLATION_TARGET = {
    **{y: (4.5, 2.0) for y in range(2010, 2017)},
    2017: (4.5, 1.5), 2018: (4.5, 1.5), 2019: (4.25, 1.5), 2020: (4.0, 1.5),
    2021: (3.75, 1.5), 2022: (3.5, 1.5), 2023: (3.25, 1.5), 2024: (3.0, 1.5),
}
CONTINUOUS_TARGET = (3.0, 1.5)  # from 2025 onwards
TARGET_SOURCE = "https://www.bcb.gov.br/controleinflacao/historicometas"
