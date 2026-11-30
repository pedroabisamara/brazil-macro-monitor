# 🇧🇷 Brazil Macro Monitor

An automated dashboard that tracks Brazil's economy with nine indicators from **primary sources only**
(Banco Central do Brasil and IBGE, plus the U.S. BLS – via FRED or the BLS API – for the US CPI used in the
real exchange rate). Data refreshes automatically every weekday through GitHub Actions and can also be refreshed
from the app.

**Question:** How well is Brazil's economy doing under the current government, and what does that imply for
investing in Brazilian assets?

**Live app:** https://brazil-macro-monitor-pedro.streamlit.app · **Repository:** https://github.com/pedroabisamara/brazil-macro-monitor

## Indicators

| # | Panel | Units · frequency | Source (series) | Class framework |
|---|---|---|---|---|
| 1 | Real GDP growth | % y/y · quarterly | IBGE SIDRA table 5932, var 6561 | Growth; output gap in the Taylor rule |
| 2 | Unemployment rate | % · monthly (rolling quarter) | IBGE SIDRA table 6381, var 4099 (PNAD Contínua) | Slack in the economy |
| 3 | Headline and core inflation vs target | % over 12 months · monthly | BCB SGS 13522; core SGS 11427, 27839, 4466, 16122, 28750 | Quantity theory, inflation targeting, core inflation |
| 4 | Selic target and ex-ante real rate | % p.a. · daily | BCB SGS 432; BCB Focus (Olinda API) | Fisher equation, Taylor rule |
| 5 | ≈10-year government yield and slope | % p.a. · daily | BCB/Demab secondary-market trades of LTN and NTN-F (monthly NegE files) | Yield curve |
| 6 | BRL per USD and volatility | BRL/USD · daily | BCB SGS 1 (PTAX, selling) | Volatility, confidence intervals, random walk |
| 7 | Real exchange rate | Index, 2010-latest avg = 100 · monthly | SGS 1, SGS 433 (IPCA), US CPI-U SA (FRED CPIAUCSL / BLS CUSR0000SA0) | Relative PPP / real exchange rate |
| 8 | Primary balance and gross debt | % of GDP · monthly | BCB SGS 5793 (sign flipped), SGS 13762 | Fiscal sustainability |
| 9 | Current account | % of GDP, 12-month · monthly | BCB SGS 23079 | External balance |

**Sample:** January 2010 onward (adjustable in the sidebar). Every chart shows its units, frequency, source with
links and series codes, latest observation date, and any transformation.
**Exchange-rate convention:** BRL per USD; an increase = depreciation of the real.

### Transformations
- **Core inflation:** each of BCB's five core measures (monthly % change) is compounded to a 12-month change, then the five are averaged.
- **Ex-ante real rate:** (1 + Selic) / (1 + Focus median expected IPCA over the next 12 months) − 1.
- **≈10-year yield:** from BCB's daily file of outright secondary-market trades (extra-group). LTN: BCB's average traded rate. NTN-F: yield solved from the average traded price (10% p.a. coupon paid semiannually, discounting (1+y)^(du/252) on Brazilian business days; the day count reproduces BCB's published LTN rates exactly). For each day, linear interpolation between the two bonds that bracket 10 years; if none reaches 10 years, the longest bond is used. Slope = 10-year yield − Selic.
- **Volatility:** standard deviation of daily log changes over 63 business days × √252. 95% one-year range = spot × exp(±1.96σ).
- **Real exchange rate:** (monthly-average PTAX × US CPI) / IPCA index, rebased so the 2010-latest average = 100. Up = real depreciation.
- **Primary balance:** −1 × NFSP primary result, so a surplus is positive.

## Files

```
app.py               Streamlit dashboard (reads data/, "Refresh now" button)
fetch_data.py        Downloads all series from the primary sources → data/
transforms.py        Transformations (unit-tested)
series_config.py     Series codes, units, frequencies, source links, inflation targets
data/                Raw data, metadata.json, refresh_log.csv, latest_raw.json (written by the refresh)
.github/workflows/refresh.yml   Scheduled refresh (weekdays 21:00 UTC = 18:00 Brasília)
tests/               pytest suite with mocked sources (python -m pytest -q)
requirements.txt
```

## Deploy (about 15 minutes)

### 1. Create the GitHub repository
1. On GitHub: **New repository** → name it, e.g. `brazil-macro-monitor` → **Public** → Create.
2. **Add file → Upload files** → drag in `app.py`, `fetch_data.py`, `transforms.py`, `series_config.py`,
   `requirements.txt`, `README.md`, `.gitignore` and the `tests/`, `data/` and `.streamlit/` folders → Commit.
3. The `.github` folder is hidden on Mac/Windows, so create the workflow by hand: **Add file → Create new file**,
   name it `.github/workflows/refresh.yml`, paste the contents of `refresh.yml`, and commit.
   (Or with git: `git add . && git commit -m "init" && git push`.)

### 2. Allow the workflow to commit data
**Settings → Actions → General → Workflow permissions → "Read and write permissions" → Save.**

### 3. Run the first refresh
**Actions → Refresh data → Run workflow → Run workflow.** It takes about 1–2 minutes. When it finishes, the repo
has a new commit "Data refresh … [workflow_dispatch]" that contains `data/raw/*.csv` and `data/refresh_log.csv`.

### 4. Deploy on Streamlit Community Cloud
[share.streamlit.io](https://share.streamlit.io) → **Create app** → choose the repository, branch `main`,
main file `app.py` → **Advanced settings: Python 3.12** → **Deploy**. Streamlit redeploys automatically after
every data commit.

### 5. Optional: enable the "Run the scheduled job now" button
Create a fine-grained GitHub token (**Settings → Developer settings → Fine-grained tokens**) with access to this
repository only and **Actions: Read and write**. In Streamlit: **App → Settings → Secrets**:
```toml
GITHUB_TOKEN = "github_pat_..."
GITHUB_REPO = "your-user/brazil-macro-monitor"
```

## Testing the scheduled refresh
1. **Manual trigger:** Actions → Refresh data → Run workflow. Check that the run is green and that a new commit appears.
2. **In the app:** the header shows **Last successful data refresh** (Brasília time and UTC). The **Refresh log**
   tab has a new row with the trigger `workflow_dispatch (GitHub Actions)` and status **Success**, even when no
   source has released new data (`new_observations = none (no new releases)`). Take your screenshot here.
3. **Scheduled run:** after 21:00 UTC on a weekday, a row with trigger `schedule (GitHub Actions)` appears.
   GitHub can delay scheduled runs by up to about an hour at busy times.
4. **In-app refresh:** sidebar → **Refresh now** adds a row with trigger `manual (app button)`.
   This updates the running app only; the scheduled job is what commits the data to the repository.

## Verifying an observation
Open **Data verification**. For each series it lists the latest raw record exactly as returned by the source, plus
a direct API link. For example, SGS 432 returns `[{"data": "dd/mm/yyyy", "valor": "…"}]`. Compare it with the
value and date shown in the chart. For the 10-year yield, the expander lists the Tesouro quotes for the latest
day, so you can redo the interpolation by hand.

## Troubleshooting
| Symptom | Cause and fix |
|---|---|
| Workflow fails at `git push` (403) | Step 2 (read and write permissions) was not done |
| Log shows **Partial**, with some series failed | A source was down or slow. Previous data is kept and the next run retries. BCB's API occasionally throttles foreign cloud IPs; re-run the workflow |
| BCB error "janela de consulta de, no máximo, 10 anos" | Handled: daily series are fetched in 9-year chunks |
| US CPI from FRED times out | FRED's CSV endpoint stalls for some cloud servers; the job automatically uses the BLS API instead |
| Why not Tesouro Direto for the 10-year yield? | Tesouro Transparente refuses connections from GitHub's servers, so the yield is built from BCB trade data instead |
| Scheduled runs stopped | GitHub pauses schedules after 60 days without repository activity; the daily data commits normally prevent this. Re-enable it in the Actions tab |

## Limitations
Government yields include term and default premia, and the 10-year yield uses daily average traded prices. The real exchange
rate is bilateral (USD only) and uses consumer prices. Monthly series are not seasonally adjusted. Economic
outcomes also reflect global shocks and policy lags, not only the current government's decisions.

*Built with AI assistance (Claude). Series codes and API formats were checked against the live sources on
30 Nov 2026; the transformations are covered by `tests/`.*
