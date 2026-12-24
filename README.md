# gb-power-dash

**What set the GB power price, and what was it worth?**

An open dashboard for the GB power market, built entirely on public data. It shows prices, generation and flows, works out
which technology set the imbalance price in each half hour, and tests what those prices would have been worth to a trader or
a battery.

**Live site: https://amun0905.github.io/gb-power-dash/** (data refreshed about every 30 minutes)

## What's on it

| tab | what it shows |
|---|---|
| [Overview](https://amun0905.github.io/gb-power-dash/) | generation mix and demand, market index vs system price, net imbalance volume, interconnector flows |
| [Prices](https://amun0905.github.io/gb-power-dash/prices.html) | GB day-ahead vs short-term prices, day-ahead prices in neighbouring markets, spreads and flows |
| [Strategies](https://amun0905.github.io/gb-power-dash/strategies.html) | backtest of simple day-ahead, intraday and imbalance positions, by EFA block, Peak and Baseload |
| [Balancing](https://amun0905.github.io/gb-power-dash/balancing.html) | imbalance price stack, price setters, de-rated margin, accepted volumes, cost of balancing, battery earnings |
| [BM units](https://amun0905.github.io/gb-power-dash/units.html) | most active units and lead parties, and an explorer for one unit on one day |
| [Flexibility](https://amun0905.github.io/gb-power-dash/flexibility.html) | what a battery could earn, ancillary-service auctions, Capacity Market auctions |
| [Guide](https://amun0905.github.io/gb-power-dash/guide.html) | an informal guide to how the GB power market works |

## How it works

```
 GitHub Actions (cron, every 30 min)          Object storage (Cloudflare R2 / B2 / S3)
 ┌───────────────────────────────┐            ┌──────────────────────────────────────┐
 │ gbdash update                 │  Parquet   │ <dataset>/2026-11.parquet            │
 │  fetch → validate → upsert ───┼──────────► │ <dataset>/_manifest.json             │
 │ gbdash export ────────────────┼──────────► │ web/*.json  (ready-made chart data)  │
 │ gbdash status --fail-on-stale │   JSON     │ catalog.json                         │
 └───────────────────────────────┘            └──────────────────┬───────────────────┘
        ▲ Elexon, NESO, ENTSO-E, ECB                             │ read by the browser
                                                                 ▼
                                               Static site on GitHub Pages (site/, ECharts)
```

There is no server to run. GitHub runs the jobs, the data lives in a bucket, and the pages load small pre-aggregated JSON
files. The unit explorer is the exception: it fetches its data live from the Elexon API in the browser.

## Data

| dataset | what | source | history from |
|---|---|---|---|
| `generation_fuelinst` | generation by fuel type and interconnector, 5 min | Elexon | Jan 2024 |
| `demand_indo` | initial national demand outturn, 30 min | Elexon | Jan 2024 |
| `market_index_mid` | Market Index Data price and volume, 30 min | Elexon | Jan 2024 |
| `system_prices` | system (imbalance) price and net imbalance volume, 30 min | Elexon | Jan 2024 |
| `derated_margin` | forecast de-rated margin and loss-of-load probability, 30 min | Elexon | Jan 2025 |
| `bm_stack` | indicative imbalance price stack, 30 min | Elexon | Jan 2025 |
| `bm_volumes` | accepted MWh per BM unit, 30 min | Elexon | Sep 2026 |
| `bm_cashflows` | indicative £ per BM unit, 30 min | Elexon | Sep 2026 |
| `da_gb_n2ex` | GB day-ahead price (Nord Pool N2EX), hourly | NESO Data Portal | Jan 2024 |
| `da_europe` | day-ahead prices for FR, BE, NL, NO2, DK1, IE-SEM, DE-LU | ENTSO-E | Jan 2024 |
| `fx_eurgbp` | GBP per EUR reference rate, daily | ECB | Jan 2024 |
| `as_auctions` | ancillary-service auction results (cleared MW, clearing price) | NESO Data Portal | Jan 2024 |
| `balancing_costs` | daily balancing (BSUoS) costs by category; published about a week in arrears | NESO Data Portal | Jan 2024 |
| `cm_auctions` | Capacity Market clearing prices, target and awarded MW, storage de-rating | NESO Data Portal | 2016 |
| `cm_capacity` | Capacity Market obligations by fuel | NESO Data Portal | 2016 |

"History from" is the configured start in `config/datasets.yaml`; the history has to be loaded once with a backfill.
The `da_europe` dataset needs an `ENTSOE_API_TOKEN`. Without it, the dataset is skipped with a warning.

## Methods and caveats

**Market Index Price (MIP).** The volume-weighted average of all Market Index Data providers' prices for each half hour. In
practice this is EPEX SPOT, because N2EX reports no volume.

**Price setters.** The technology of the accepted action(s) carrying the PAR volume, which is the last MWh left after tagging
and so sets the price. If that MWh is split, the technology with most of it wins. "None" means that no action was left after
tagging.

**Strategies.** 1 MW held in every hour of a block. Positions are bought day-ahead and closed at MIP or the system price, or
bought at MIP and settled at the system price. MIP is an index rather than an executable price, and there are no fees,
bid-ask spread or slippage. Treat the results as a description of past spreads, not as achievable returns.

**What could a battery earn?** £ per MW per day for a 1 MW / 2 MWh battery doing one thing all day, before costs. The streams
are alternatives, not a total, except the Capacity Market, which is paid on top. They are upper bounds: wholesale arbitrage
assumes perfect foresight of day-ahead prices, 88% round-trip efficiency and at most two cycles a day. The Balancing tab
shows what batteries earned in the Balancing Mechanism.

**Batteries.** Elexon's reference data has no battery fuel type, so batteries are identified from unit names, lead parties
and unit codes. Some may still show as Other.

**Balancing data is indicative.** Stacks, volumes and cashflows are Elexon's indicative figures.

## Reliability

- **Idempotent upserts.** Rows are de-duplicated on `keys`. When a row is published more than once, the latest
  `version_column` (e.g. `publishTime`) wins, so re-runs never create duplicates.
- **Revisions and late data.** Every update re-fetches `lookback_days` before the newest stored row.
- **Schema guard.** Only declared columns are kept and their types are enforced. If a key or time column disappears upstream,
  the run fails loudly and lists the columns the API returned.
- **Retries.** 429 and 5xx responses are retried with exponential back-off, and `Retry-After` is honoured.
- **Isolated failures.** One broken feed doesn't stop the others from updating.
- **No overlapping runs.** Files are replaced whole, and the workflow `concurrency` group serialises writers.
- **Resumable backfill.** History loads month by month and finished months are skipped, so re-run after a failure. The site
  shows a notice while a backfill pauses updates.
- **Monitoring.** `gbdash status --fail-on-stale` fails the job when data is older than `max_staleness_hours`, and GitHub
  then emails you.
- **Keep-alive.** GitHub disables cron jobs after 60 days with no repo activity, so the workflow re-enables itself on every run.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q                                   # offline tests (mocked API)
gbdash list
gbdash update                               # recent data into ./data
gbdash backfill system_prices --start 2025-01-01
gbdash export                               # JSON for the website
gbdash status
```

To preview the site, run `python -m http.server 8000` from the repo root and open
`http://localhost:8000/site/?data=/data/web/overview.json`. The `data` parameter points the Overview at
your local file. For the other tabs, temporarily set `DATA_URL` in `site/config.js` to `/data/web/overview.json`.

## Deploy your own

1. **Bucket.** Create a Cloudflare R2 bucket, e.g. `gb-power-data`, and an API token with *Object Read & Write* on it. The site
   reads `web/` in the browser, so the bucket needs public read access and a CORS rule that allows your site's address.
2. **Settings.** In *Settings → Secrets and variables → Actions*, add:
   - Variable `GBDASH_STORE` = `s3://gb-power-data`
   - Secret `GBDASH_S3_ENDPOINT` = `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`
   - Secrets `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` = the R2 token's keys
   - Secret `ENTSOE_API_TOKEN` (optional)
3. **History.** Run *Actions → backfill* with the datasets you want. `bm_stack` needs about one request per half hour and side,
   so load it in chunks of six to eight months (about 2 hours each), e.g. `2025-01-01` to `2025-08-01`.
4. **Live updates.** The `update-data` workflow runs at :07 and :37 every hour.
5. **Website.** Set your bucket's public URL in `site/config.js`, then choose *Settings → Pages → Source: GitHub Actions*.

## Extending it

| to change | look at |
|---|---|
| a dataset | a block in `config/datasets.yaml` |
| a data source | a client in `src/gbdash/sources/` that implements `fetch(spec, start, end)` |
| what a tab shows | `src/gbdash/export*.py` (the JSON) and `site/*.html` (the page) |
| the technology mapping | `tech_of` in `src/gbdash/export_bm.py`; bump `SETTER_VERSION` to rebuild the price-setter history |
| the guide | `site/guide.html`; give each new heading an `id` and add it to the contents list |

Link straight to a unit with `units.html?unit=T_SEAB-1&day=2026-12-17#unit-explorer`, or to a guide section with
`guide.html#balancing-mechanism`.

<details>
<summary>Implementation notes</summary>

- **Elexon balancing endpoints.** `bm_stack` uses `/balancing/settlement/stack/all/{offer|bid}/{date}/{period}`; `bm_volumes`
  and `bm_cashflows` use `/balancing/settlement/indicative/{volumes|cashflows}/all/{side}/{date}[/{period}]`. For volumes, the
  "Tagged" data type is the total accepted.
- **BM unit reference data** (`/reference/bmunits/all`) is cached in the store at `ref/bmunits.json` and refreshed daily.
- **`web/bm/price_setters.json`** holds one row per settlement period: `[half-hours since epoch, category index (-1 = none),
  side (1 offer / -1 bid), system price]`. Each run recomputes the last 2 days and any month whose stack partition has changed.
- **`web/bm/stack/YYYY-MM-DD.json`** is kept for the last 30 days.
- **Unit explorer.** The level after accepted bids and offers is rebuilt from BOALF; the latest acceptance wins from its start
  time. Its script, `site/bm.js`, is shared with the Balancing tab.
- **NESO Data Portal.** The current financial year and the yearly archives are separate resources, found by name on each run.
- **Battery revenue method.** See the docstring of `src/gbdash/export_flex.py`.

</details>

## Data credits

- Contains BMRS data © Elexon Limited copyright and database right, used under the BMRS Data Licence
- NESO Data Portal, NESO Open Data Licence
- ENTSO-E Transparency Platform
- European Central Bank reference rates

Keep these credits wherever the data is displayed, and check each source's terms before any commercial use.

For information only; not trading or investment advice.
