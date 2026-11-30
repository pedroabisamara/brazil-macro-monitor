"""Fake HTTP responses that reproduce the exact formats returned by each source (checked live on
2026-11-30): BCB SGS JSON, BCB Olinda (Focus) OData JSON, IBGE SIDRA JSON, FRED CSV, BLS JSON, BCB Demab ZIP."""
from __future__ import annotations

import io
import json
import zipfile
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd
import requests

RNG = np.random.default_rng(0)
TODAY = pd.Timestamp.today().normalize()
BDAYS = pd.bdate_range("2008-01-01", TODAY)
MONTHS = pd.date_range("2008-01-01", TODAY - pd.offsets.MonthBegin(1), freq="MS")


def _monthly(mean, sd):
    return pd.Series(RNG.normal(mean, sd, len(MONTHS)).round(2), index=MONTHS)


SGS = {
    433: _monthly(0.4, 0.25), 13522: _monthly(5, 1.5), 11427: _monthly(0.35, 0.15), 27839: _monthly(0.35, 0.15),
    4466: _monthly(0.35, 0.1), 16122: _monthly(0.35, 0.1), 28750: _monthly(0.35, 0.1),
    5793: _monthly(0.5, 1.5), 13762: _monthly(75, 5), 23079: _monthly(-2.5, 1),
    1: pd.Series(np.round(3.5 * np.exp(np.cumsum(RNG.normal(0, 0.008, len(BDAYS)))), 4), index=BDAYS),
    # Selic includes forward-dated rows, like the real series
    432: pd.Series(13.75, index=pd.bdate_range("2008-01-01", TODAY + pd.Timedelta(days=10))),
}
REQUEST_LOG: list[str] = []


class FakeResponse:
    def __init__(self, payload=None, text=None, content=None, status=200):
        self._payload, self.status_code = payload, status
        self.text = text if text is not None else (json.dumps(payload) if payload is not None else "")
        self.content = content if content is not None else self.text.encode("latin1", errors="replace")

    def json(self):
        return self._payload if self._payload is not None else json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}")


def _demab_zip(ym: str) -> bytes:
    """One month of BCB 'NegE' trades: LTN (with rate) and NTN-F (price only), like the real files."""
    import fetch_data
    y, mo = int(ym[:4]), int(ym[4:])
    lines = ["DATA MOV;SIGLA;CODIGO;CODIGO ISIN;EMISSAO;VENCIMENTO;NUM DE OPER;QUANT NEGOCIADA;VALOR NEGOCIADO;"
             "PU MIN;PU MED;PU MAX;PU LASTRO;VALOR PAR;TAXA MIN;TAXA MED;TAXA MAX"]
    for d in pd.bdate_range(pd.Timestamp(y, mo, 1), pd.Timestamp(y, mo, 1) + pd.offsets.MonthEnd(0)):
        if d > TODAY:
            break
        lines.append(f"{d:%d/%m/%Y};LTN;100000;X;01/01/2020;01/01/{d.year + 6};5;100;;0;600,0;0;0;1000;0;12,5000;0")
        for yrs in (9, 11):
            mat = pd.Timestamp(d.year + yrs, 1, 1)
            pu = sum(c / (1.13) ** t for c, t in [(fetch_data.NTNF_COUPON, k / 2) for k in range(1, 2 * yrs)]
                     ) + (1000 + fetch_data.NTNF_COUPON) / 1.13 ** yrs
            lines.append(f"{d:%d/%m/%Y};NTN-F;950199;X;01/01/2020;{mat:%d/%m/%Y};5;100;;0;{pu:.6f};0;0;1000;;;"
                         .replace(".", ","))
        # stripped pieces listed under the same name, like the real files (1 trade, tiny prices)
        lines.append(f"{d:%d/%m/%Y};NTN-F;950199;X;01/01/2020;01/01/{d.year + 11};1;20000;;0;11,87;0;0;1000;;;")
        lines.append(f"{d:%d/%m/%Y};NTN-F;950199;X;01/01/2020;01/07/{d.year + 10};1;20000;;0;12,74;0;0;1000;;;")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"NegE{ym}.CSV", "\r\n".join(lines).encode("latin1"))
    return buf.getvalue()


def fake_bls_post(url: str, payload: dict):
    """BLS API v1 POST: years startyear..endyear (max 10), newest first; October 2025 is reported as '-'."""
    REQUEST_LOG.append(url)
    a, b = int(payload["startyear"]), int(payload["endyear"])
    if b - a > 9:
        return FakeResponse({"status": "REQUEST_NOT_PROCESSED", "message": ["max 10 years"]})
    data = [{"year": str(y), "period": f"M{m:02d}", "value": f"{200 + (y - 2008) * 5 + m * 0.3:.3f}"}
            for y in range(b, a - 1, -1) for m in range(12, 0, -1)
            if pd.Timestamp(year=y, month=m, day=1) <= TODAY - pd.offsets.MonthBegin(2)]
    data = [{**d, "value": "-"} if (d["year"], d["period"]) == ("2025", "M10") else d for d in data]
    return FakeResponse({"status": "REQUEST_SUCCEEDED", "message": [],
                         "Results": {"series": [{"seriesID": "CUSR0000SA0", "data": data}]}})


class MockSession:
    def get(self, url, params=None, **kw):
        return fake_get(url, params=params)

    def post(self, url, json=None, **kw):
        return fake_bls_post(url, json)


def fake_get(url: str, params=None, **_):
    REQUEST_LOG.append(url)
    params = params or {}
    if "api.bcb.gov.br" in url:
        code = int(url.split("bcdata.sgs.")[1].split("/")[0])
        s = SGS[code]
        if code in (1, 432):
            a = pd.to_datetime(params["dataInicial"], format="%d/%m/%Y")
            b = pd.to_datetime(params["dataFinal"], format="%d/%m/%Y")
            if (b - a).days > 3653:
                return FakeResponse({"error": "janela máxima de 10 anos"}, status=406)
            s = s[(s.index >= a) & (s.index <= b)]
        recs = [{"data": d.strftime("%d/%m/%Y"), "valor": f"{v}"} for d, v in s.items()]
        return FakeResponse(recs)
    if "olinda.bcb.gov.br" in url:
        days = pd.bdate_range("2010-01-04", TODAY - pd.Timedelta(days=3))
        return FakeResponse({"value": [{"Data": f"{d:%Y-%m-%d}", "Mediana": round(4 + RNG.normal(0, 0.5), 4)}
                                       for d in days]})
    if "apisidra.ibge.gov.br" in url:
        hdr = {"D3C": "Trimestre (Código)", "D3N": "Trimestre", "V": "Valor", "D2N": "Variável", "MN": "Unidade"}
        if "/t/5932/" in url:
            rows = [{"D3C": f"{y}0{q}", "D3N": f"{q}º trimestre {y}", "V": f"{RNG.normal(2, 2):.1f}",
                     "D2N": "Taxa trimestral", "MN": "%"} for y in range(2008, TODAY.year) for q in range(1, 5)]
        else:
            rows = [{"D3C": f"{d:%Y%m}", "D3N": f"trimestre móvel {d:%m/%Y}", "V": f"{RNG.normal(9, 2):.1f}",
                     "D2N": "Taxa de desocupação", "MN": "%"} for d in MONTHS if d.year >= 2012]
        return FakeResponse([hdr] + rows)
    if "fred.stlouisfed.org" in url:
        idx = pd.date_range("1947-01-01", TODAY - pd.offsets.MonthBegin(2), freq="MS")
        vals = 21.48 * np.exp(np.arange(len(idx)) * 0.003)
        return FakeResponse(text="observation_date,CPIAUCSL\n" +
                            "\n".join(f"{d:%Y-%m-%d},{v:.3f}" for d, v in zip(idx, vals)))
    if "www4.bcb.gov.br/pom/demab" in url:
        ym = url.split("NegE")[1][:6]
        if pd.Timestamp(int(ym[:4]), int(ym[4:]), 1) > TODAY:
            return FakeResponse(status=404)
        return FakeResponse(content=_demab_zip(ym))
    raise RuntimeError(f"unexpected URL {url}")
