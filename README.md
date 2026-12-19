# gb-power-dash

Data pipeline for a GB power-market dashboard built on public data. This first layer
collects, cleans and stores the data. The website reads from the same store later.

```
 GitHub Actions (cron, every 30 min)          Object storage (Cloudflare R2 / B2 / S3)
 ┌───────────────────────────────┐            ┌──────────────────────────────────────┐
 │ gbdash update                 │  Parquet   │ catalog.json                         │
 │  fetch → validate → upsert ───┼──────────► │ generation_fuelinst/2026-11.parquet  │
 │ gbdash status --fail-on-stale │            │ system_prices/_manifest.json  ...    │
 └───────────────────────────────┘            └──────────────────┬───────────────────┘
        ▲ Elexon Insights API (free, no key)                     │ read directly
                                                                 ▼
                                                     Website / dashboard (next step)
```

No server of your own needs to be running. GitHub runs the job on its machines, and the data lives in a bucket.

## Datasets (v1)

| name | what | resolution |
|---|---|---|
| `generation_fuelinst` | generation by fuel type, including interconnectors (FUELINST) | 5 min |
| `demand_indo` | initial national demand outturn (INDO) | 30 min |
| `market_index_mid` | Market Index Data price and volume (MID) | 30 min |
| `system_prices` | system (imbalance) price and net imbalance volume | 30 min |

To add a dataset, add a block to `config/datasets.yaml`. For a new *source* (NESO, ENTSO-E,
Carbon Intensity), add a client in `src/gbdash/sources/` that implements `fetch(spec, start, end)`.

## How robustness is handled

- **Idempotent upserts.** Rows are de-duplicated on `keys`. When a row is published more than
  once, the latest `version_column` (e.g. `publishTime`) wins, so re-runs never create duplicates.
- **Revisions and late data.** Every update re-fetches `lookback_days` before the newest stored row.
- **Schema guard.** Only the declared columns are kept and their types are enforced. If a key or
  time column disappears upstream, the run fails loudly and the error lists the columns the API actually returned.
- **Retries.** 429 and 5xx responses are retried with exponential back-off, and `Retry-After` is honoured.
- **Atomic writes and no overlapping runs.** Files are replaced whole, and the workflow `concurrency` group serialises writers.
- **Resumable backfill.** History loads month by month. Months that are already complete are skipped, so you can just re-run after a failure.
- **Monitoring.** `gbdash status --fail-on-stale` fails the job when data is older than
  `max_staleness_hours`, and GitHub then emails you. `_manifest.json` and `catalog.json` record rows, time range and last update.
- **Keep-alive.** GitHub disables cron jobs after 60 days with no repo activity. The workflow re-enables itself on every run.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q                                   # offline tests (mocked API)
gbdash list
gbdash update                               # first run: last 7 days into ./data
gbdash backfill system_prices --start 2025-01-01
gbdash status
```

## Deploy (one-off, about 15 minutes)

1. **Bucket.** Create a Cloudflare R2 bucket, e.g. `gb-power-data`. The free tier gives 10 GB and free egress.
   Create an R2 API token with *Object Read & Write* on that bucket.
2. **GitHub repo.** Push this folder. Then go to *Settings → Secrets and variables → Actions*:
   - Variable `GBDASH_STORE` = `s3://gb-power-data`
   - Secret `GBDASH_S3_ENDPOINT` = `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`
   - Secrets `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` = the R2 token's keys
3. **History.** Go to *Actions → backfill → Run workflow*.
4. **Live updates.** The `update-data` workflow now runs at :07 and :37 every hour.

## Licence and attribution

Elexon data is used under the BMRS Data Licence. Show *"Contains BMRS data © Elexon Limited
copyright and database right"* wherever the data is displayed (the manifests carry this text).
Check each source's terms before any commercial use.

## Prices tab (`site/prices.html`)

| dataset | source | notes |
|---|---|---|
| `da_gb_n2ex` | NESO Data Portal (Nord Pool N2EX) | GB day-ahead £/MWh, published daily; NESO Open Data Licence |
| `da_europe` | ENTSO-E Transparency Platform (A44) | FR, BE, NL, NO2, DK1, IE-SEM, DE-LU in EUR; needs the `ENTSOE_API_TOKEN` secret |
| `fx_eurgbp` | ECB reference rate | GBP per EUR, used to convert continental prices |

`gbdash export` also writes `web/prices.json` (hourly, 30 days back plus tomorrow).
If `ENTSOE_API_TOKEN` is missing, the ENTSO-E dataset is skipped with a warning rather than failing the run.

## Strategies tab (`site/strategies.html`)

A backtest of buying 1 MW in the N2EX day-ahead auction for each hour of a block (EFA 1–6, Peak, Baseload),
then closing the position by selling at MID or by settling at the system price. `gbdash export` writes
`web/strategies.json` with daily P&L, traded MWh, possible MWh and an hour × month spread heatmap, starting from `da_gb_n2ex.start`.
MID is a volume-weighted index rather than an executable price, and the backtest includes no fees or slippage.

## Balancing tab (`site/balancing.html`)

| dataset | Elexon endpoint | notes |
|---|---|---|
| `bm_stack` | `/balancing/settlement/stack/all/{offer\|bid}/{date}/{period}` | indicative imbalance price stack, one request per period and side |
| `bm_volumes` | `/balancing/settlement/indicative/volumes/all/{side}/{date}[/{period}]` | accepted MWh per BM unit ("Tagged" data type = total accepted) |
| `bm_cashflows` | `/balancing/settlement/indicative/cashflows/all/{side}/{date}[/{period}]` | indicative £ per BM unit |

BM unit reference data (`/reference/bmunits/all`) is cached in the store at `ref/bmunits.json` and refreshed daily; it maps
units to technology and lead party. `gbdash export` writes `web/bm/summary.json` plus one stack file per day
(`web/bm/stack/YYYY-MM-DD.json`, last 30 days). History starts at the datasets' `start` (2026-09-01); load it with the
backfill workflow (datasets `bm_stack bm_volumes bm_cashflows`, about an hour because the stack needs one request per period).

**Longer history.** `bm_stack` and `derated_margin` start in January 2025. The stack needs about one request per half hour and
side, so load it in chunks that each fit in one backfill run (about 2 hours each), e.g. `bm_stack` with start/end
`2025-01-01`/`2025-08-01`, then `2025-08-01`/`2026-03-01`, then `2026-03-01`/`2026-09-01`. A run that is stopped can be
re-run: finished months are skipped. The price-setter file picks up backfilled months automatically: it rebuilds any
month whose stack partition has changed.

**Price setters.** `web/bm/price_setters.json` holds one row per settlement period since the start of the data:
`[half-hours since epoch, category index (-1 = none), side (1 offer / -1 bid), system price]`. The category is the
technology of the accepted action(s) carrying the PAR volume (the last MWh left after tagging, which sets the price); if that
MWh is split, the technology with most of it wins. The file is updated incrementally (last 2 days recomputed each run);
bump `SETTER_VERSION` in `export_bm.py` after changing the technology mapping to rebuild it from scratch.

**Unit explorer.** The BM units tab (`site/units.html`; its script, `site/bm.js`, is shared with the Balancing tab) shows one BM unit for one settlement day: PN, MEL/MIL, the level after
accepted bids and offers (rebuilt from BOALF, latest acceptance wins from its start time), submitted bid-offer prices, and the
day's indicative volumes and cashflows. The page fetches this live from the Elexon API in the browser (the API allows
cross-origin requests), so none of it is stored. `gbdash export` only writes the search list, `web/bm/units.json`. Link to a
unit with `units.html?unit=T_SEAB-1&day=2026-12-17#unit-explorer`.

**Batteries** have no fuel type in Elexon's reference data. `tech_of` picks them out by unit name ("battery", "BESS",
"storage"), lead party, and unit codes of the form `T_xxxxB-n` / `E_xxxxB-n`. It is a best-effort heuristic, so some batteries
may still show as Other.

## Guide tab (`site/guide.html`)

A static, hand-written guide to the GB power market. It loads no data. When adding a section, give its heading an `id` and add a
matching link to the contents list at the top of the file; `guide.html#balancing-mechanism` style links go straight to a section.

## Website (`site/`)

A static page (`site/index.html` with ECharts) that reads `web/overview.json` from the bucket.
`gbdash export` writes that file, and the `update-data` workflow runs it after every update. The file holds
30 days of half-hourly data, already aggregated, so the page loads quickly.

- **Data URL:** set in `site/config.js`. Add `?data=<url>` to the page address to point it elsewhere.
- **Hosting:** GitHub Pages via `.github/workflows/pages.yml`. One-off setup: *Settings → Pages → Source: GitHub Actions*.
- **Local preview:** run `gbdash update`, then `gbdash export`, then `python -m http.server 8000` from the repo root, and open
  `http://localhost:8000/site/?data=/data/web/overview.json`.

## Flexibility & capacity tab

`site/flexibility.html` reads `web/flex/summary.json`, written by `gbdash export` (`src/gbdash/export_flex.py`).

* **Ancillary-service auctions** (`as_auctions`): NESO's Enduring Auction Capability results -- Dynamic Containment,
  Moderation and Regulation, Quick, Slow and Balancing Reserve -- cleared MW and clearing price per product and delivery
  window. Read through the NESO Data Portal SQL API (`sources/neso_sql.py`); the current financial year and the yearly
  archives are separate resources, found by name each run.
* **Capacity Market** (`cm_auctions`, `cm_capacity`): auction clearing prices, target and awarded MW, storage de-rating
  factors, and capacity obligations won by fuel, from NESO's Capacity Market Register. Both tables are small and re-read
  whole on every update.
* **Battery revenue comparison**: £ per MW per day for a 1 MW / 2 MWh battery doing one thing all day. The method for each
  stream is in the docstring of `export_flex.py` and in the note under the chart.

History: run the backfill workflow once with datasets `as_auctions` and a start of `2024-01-01`. The Capacity Market
tables need no backfill.
