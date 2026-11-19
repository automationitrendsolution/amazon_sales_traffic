# amazon_sales_traffic

Amazon **Business Reports → Sales and Traffic** for every accessible marketplace, pulled through
the Selling Partner API and stored date-wise in one MySQL table, **`amazon_sales_traffic`**
(database `powerbidb`). A cron job keeps it current; new metrics Amazon adds are detected and
stored automatically.

| | |
| --- | --- |
| Source | SP-API Reports API 2021-06-30, report type `GET_SALES_AND_TRAFFIC_REPORT` |
| Grain | one row per **marketplace × day × child ASIN** (same grain as `business_reports`) |
| Marketplaces | every marketplace the configured refresh tokens are authorised for |
| Brand | `brandname` from the SP-API Catalog Items API (reused from stored rows) |
| Tables | **one**: `amazon_sales_traffic` - nothing else is created in the database |
| History | up to two years back (Amazon's limit; nightly backfill, also by `--year` / dates), then a Sunday 7-day re-fetch |
| Writes | upsert only (unique key `marketplace, Date, asin_granularity, row_key`: re-runs update, never duplicate) - never `DELETE`, `TRUNCATE` or `DROP` |

---

## Contents

1. [Architecture](#architecture)
2. [Prerequisites and setup](#prerequisites-and-setup)
3. [Configuration (.env)](#configuration-env)
4. [SP-API permissions and report facts](#sp-api-permissions-and-report-facts)
5. [Marketplaces](#marketplaces)
6. [Database schema](#database-schema)
7. [Dynamic column mapping](#dynamic-column-mapping)
8. [Brand mapping](#brand-mapping)
9. [Historical and incremental synchronisation](#historical-and-incremental-synchronisation)
10. [CLI](#cli)
11. [Bash scripts](#bash-scripts)
12. [Cron](#cron)
13. [Logs, monitoring and troubleshooting](#logs-monitoring-and-troubleshooting)
14. [Retry and recovery](#retry-and-recovery)
15. [Testing](#testing)
16. [Production deployment](#production-deployment)
17. [Known limitations](#known-limitations)

---

## Architecture

```text
cron ─▶ run_weekly_sync.sh ─────────────▶ uv run python -m amazon_sales_traffic.cli --sync --days 7
          (flock, UTF-8 locale, logs/)                       │
                                                             ▼
        marketplace_service ── Sellers API: which marketplaces each token can sell in
                                                             │
                     ┌───────────────── one worker thread per SP-API region ────────────────┐
                     │  NA (US, CA, MX)            EU (UK, DE, FR, IT, ES)          FE (...)  │
                     │  for each marketplace-day:                                           │
                     │    createReport → poll → download (gzip) → parse                     │
                     │    → field detection / schema evolution → brand lookup               │
                     │    → one transaction per marketplace-day                             │
                     └──────────────────────────────────────────────────────────────────────┘
                                                             │
                                                             ▼
                                   powerbidb.amazon_sales_traffic (the only table)
```

```text
amazon_sales_traffic/
├── src/amazon_sales_traffic/
│   ├── cli.py                     command line (all commands below)
│   ├── config/
│   │   ├── settings.py            .env loading + validation, table names, secret redaction
│   │   ├── marketplaces.py        every marketplace: ID, region/host, currency, timezone
│   │   └── field_mappings.py      verified Amazon field → column aliases, category rules
│   ├── api/
│   │   ├── sp_api_client.py       LWA tokens, throttling (429), retries, timeouts
│   │   ├── reports.py             createReport / getReport / document download
│   │   ├── sellers.py             marketplace participations (authorisation check)
│   │   └── catalog.py             Catalog Items brand lookup (20 ASINs per call)
│   ├── parsers/
│   │   ├── report_parser.py       report JSON → flat rows, nothing assumed about fields
│   │   └── normalizer.py          column names, categories, types, safe value coercion
│   ├── services/
│   │   ├── sales_traffic_service.py    the run: planning, region workers, loading, history
│   │   ├── field_detection_service.py  new / missing / renamed / ambiguous field rules
│   │   ├── schema_evolution_service.py applies them: ALTER, mapping rows, audit trail
│   │   ├── brand_mapping_service.py    child → parent → NULL brand resolution
│   │   └── marketplace_service.py      configured ∩ token ∩ authorised
│   ├── database/
│   │   ├── models.py              CREATE TABLE amazon_sales_traffic
│   │   ├── migrations.py          the only DDL: create, add column, widen INT→DECIMAL
│   │   ├── repository.py          all queries (parameterised)
│   │   └── connection.py          connections, transactions with deadlock retry, GET_LOCK
│   └── utils/                     logger (live terminal panel), retry/backoff, validators
├── run_*.sh                       cron / manual entry points (weekly, historical, incremental, any)
├── scripts/                       setup.sh, health_check.sh, _common.sh
├── tests/                         125 tests (SP-API mocked; MySQL tests on a disposable DB)
├── .env.example                   every setting, documented
├── pyproject.toml, uv.lock
└── logs/                          dated run logs, cron.log, lock file (git-ignored)
```

Why this is a separate project and not a copy of `iTrend-Cron-Scripts/amazon_fba_inventory`:
this repository was set up on its own. It follows the same conventions as those jobs
(`.env` names, region tokens, exit codes, flock wrapper, upsert-only writes) so the jobs are
operated the same way, and its `.env` variables are interchangeable with theirs.

---

## Prerequisites and setup

| | |
| --- | --- |
| OS | Linux with bash, cron and `flock` (util-linux) |
| Python | 3.10+ (uv downloads one if the host has none) |
| [uv](https://docs.astral.sh/uv/) | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| MySQL | 8.0.19+ (uses `INSERT … AS new_row ON DUPLICATE KEY UPDATE`); tested on 8.0.46 and 8.4 |
| Network | HTTPS to `api.amazon.com`, `sellingpartnerapi-{na,eu,fe}.amazon.com`, Amazon S3 |

```bash
cd /path/to/amazon_sales_traffic
scripts/setup.sh                  # uv, .venv (uv sync --frozen), .env permissions, --check, tables
scripts/setup.sh --print-cron     # show the recommended crontab block
scripts/setup.sh --install-cron   # install it (only its own marked block is replaced)
```

By hand: `uv sync`, `cp .env.example .env && chmod 600 .env`, fill it in,
`uv run python -m amazon_sales_traffic.cli --check`.

---

## Configuration (.env)

`.env` sits in the project root, is git-ignored and must be `chmod 600` (the scripts enforce it).
Values already present in the process environment win. Startup validates every setting and exits
with status **2** naming the missing/invalid variable. Every variable is documented in
[.env.example](.env.example); the essentials:

| Variable | Purpose |
| --- | --- |
| `WAREHOUSE_DB_HOST/PORT/NAME/USER/PASSWORD` | MySQL target (`powerbidb`) |
| `SP_API_LWA_CLIENT_ID`, `SP_API_LWA_CLIENT_SECRET` | the LWA app (same for every region) |
| `SP_API_REFRESH_TOKEN_NA` / `_EU` / `_FE` | one refresh token per region's seller account |
| `SP_API_REFRESH_TOKEN_<CODE>` | optional per-marketplace token (e.g. a separate `_AE` account) |
| `AMAZON_MARKETPLACES` | `US,UK,…` or `ALL` (= every authorised marketplace) |
| `AMAZON_SALES_TRAFFIC_LOOKBACK_DAYS` | days re-fetched by each `--sync` (default 14) |
| `AMAZON_SALES_TRAFFIC_HISTORICAL_DAYS` | `--historical` depth (default and max 730) |
| `AMAZON_SALES_TRAFFIC_ASIN_GRANULARITY` | `CHILD` (default), `SKU`, `PARENT` |
| `AMAZON_SALES_TRAFFIC_AUTO_APPROVE_FIELDS` | auto-create columns for new numeric fields (default true) |
| `AMAZON_SALES_TRAFFIC_BACKFILL_MINUTES` | time budget per `run_historical_sync.sh` run (default 600) - shell environment / crontab, not `.env` |
| `AMAZON_SALES_TRAFFIC_WEEKLY_DAYS` | days re-fetched by `run_weekly_sync.sh` (default 7) - shell environment / crontab, not `.env` |

Names also accepted, so an existing `.env` works unchanged: `SP_API_REFRESH_TOKEN` +
`SP_API_REGION` (amazon_fba_inventory layout), `AMAZON_SP_API_CLIENT_ID/SECRET`,
`AMAZON_DB_HOST/…`. **No AWS keys or role ARN are needed** - SP-API has used LWA tokens alone
since October 2023.

---

## SP-API permissions and report facts

The app needs the **Brand Analytics** (or Selling Partner Insights) role for this report and
**Product Listing** for brand names; Sellers API needs no extra role. Facts the design relies on,
from Amazon's report schema (`sellerSalesAndTrafficReport.json`) and live measurements on
2026-11-18:

* **One marketplace per report.**
* **The per-ASIN section is aggregated over the whole requested range** - there is no date per
  ASIN row. A date-wise table therefore needs one report per day
  (`dataStartTime = dataEndTime = day`); the job never loads a multi-day report as a day.
* **A report starting more than two years back is cancelled** - the backfill limit.
* `createReport` and `getReportDocument`: **1 request/minute, burst 15**
  (`x-amzn-RateLimit-Limit: 0.0167`), shared by every job using this app for the same seller
  (a live `createReport` was throttled on the first try because another job had used the burst).
  `getReport`: 2/s. Catalog Items: 2/s.
* A one-day report is usually `DONE` in under a minute; documents are GZIP JSON, not encrypted.
* `CANCELLED` means Amazon had no data for that day (stored as `NO_DATA`, not an error).
* **Live reports carry more fields than the published schema**: per ASIN `unitsShipped`,
  `ordersShipped`, `shippedProductSales`, `unitsRefunded`, `refundRate` (+B2B); per day
  `claimsGrantedB2B`, `feedbackReceivedB2B`, … - the dynamic mapping stores them.
* **Amazon revises recent days**: US 2026-11-12 showed 2,196 units in `business_reports` and
  2,223 in a fresh report six days later (sessions unchanged). Hence the 14-day lookback.

---

## Marketplaces

Configured in one place, [config/marketplaces.py](src/amazon_sales_traffic/config/marketplaces.py):
code, marketplace ID, region/host, currency, timezone. Each run resolves its targets:

1. requested (`AMAZON_MARKETPLACES` or `--marketplace`), or ALL;
2. a refresh token exists for the marketplace's region - else **skipped** (logged, not an error);
3. the token's `getMarketplaceParticipations` lists the marketplace - else **skipped**;
4. pseudo-marketplaces in that list ("Non-Amazon US", Amazon Pay, Invoicing Shadow) are ignored.

Live status on 2026-11-18 (`--list-marketplaces`):

| Region | Token | Authorised |
| --- | --- | --- |
| NA | `SP_API_REFRESH_TOKEN_NA` | US, CA, MX, BR |
| EU | `SP_API_REFRESH_TOKEN_EU` | UK, DE, FR, IT, ES, NL, SE, PL, BE, IE, TR, AE, SA |
| FE | not set | JP, AU, SG skipped until `SP_API_REFRESH_TOKEN_FE` is added |

With the configured `US,UK,IT,DE,FR,ES,CA,MX,JP,AU`, eight marketplaces load and JP/AU are
skipped. Set `AMAZON_MARKETPLACES=ALL` to include every authorised marketplace (BR, NL, SE, …).
To add JP/AU: Seller Central Far East → Apps and Services → Develop Apps → Authorize →
`SP_API_REFRESH_TOKEN_FE=Atzr|…`. Nothing else changes.

---

## Database schema

All tables are created by the job (`CREATE TABLE IF NOT EXISTS`); `--print-sql` prints the DDL.
Timestamps are UTC.

### `amazon_sales_traffic` - the data

| Column | Notes |
| --- | --- |
| `id` | auto-increment |
| `marketplace`, `marketplace_id` | `US`, `ATVPDKIKX0DER` |
| `brandname` | Catalog Items brand; NULL when unknown (never guessed) |
| `Date` | report day (marketplace calendar), `DATE` |
| `Parent_ASIN`, `Child_ASIN`, `SKU` | SKU only at SKU granularity, else NULL |
| `asin_granularity`, `row_key` | CHILD: `row_key` = child ASIN; SKU: `child|sku`; PARENT: parent |
| `currency_code` | from the report's money fields |
| the 18 `business_reports` metrics | **same names**: `Sessions__Total`, `Sessions__Total__B2B`, `Session_Percentage__Total`, …, `Ordered_Product_Sales`, `Total_Order_Items__B2B` |
| more Amazon metrics | `Browser_Sessions`, `Mobile_App_Sessions`, `…_Page_Views_Percentage`, `Units_Shipped`, `Refund_Rate`, … (+ `__B2B`) |
| `extra_json` | fields without an approved column, and values that did not fit theirs |
| `report_id`, `created_at`, `updated_at` | lineage |

Types: counts `INT`, money `DECIMAL(18,2)`, percentages/rates/averages `DECIMAL(14,4)`.
NULL means "Amazon did not report it" - never converted to 0.

**Unique key** `(marketplace, Date, asin_granularity, row_key)`. Neither ASIN nor SKU is unique on
its own (one ASIN sells in every marketplace, every day). `Parent_ASIN` is deliberately not in
the key: Amazon re-parents variations, and a re-fetch would otherwise leave a stale second row.
Indexes: `Date`, `(Child_ASIN, Date)`, `(Parent_ASIN, Date)`, `SKU`, `(brandname, Date)`,
`(marketplace, brandname, Date)`.

Migrating a `business_reports` query: add `marketplace = 'US'` (and `asin_granularity = 'CHILD'`)
- the metric columns are numeric here, so `CAST(NULLIF(…,'') …)` and `REPLACE(…,'$','')`
are no longer needed.

### Nothing else in the database

There is deliberately only this one table. What support tables would otherwise hold:

| Need | Where it lives |
| --- | --- |
| Amazon field → column mapping | the **COMMENT of each metric column** is the Amazon field it holds (`trafficByAsin.sessionsB2B`); the mapping is rebuilt from `information_schema` on every run |
| was a day loaded, and when? | the table's own rows and `updated_at` (`report_id` is replaced on every fetch) |
| days Amazon had no data for | `logs/no_data_days.json` (no rows to remember them by; keeps backfills from asking again) |
| brand cache | brands already stored on rows of the same marketplace + ASIN |
| run / schema-change history | the dated log file `logs/amazon_sales_traffic_YYYYMMDD.log` |

---

## Dynamic column mapping

Every report is compared field by field with the mapping held in the column comments
([field_detection_service.py](src/amazon_sales_traffic/services/field_detection_service.py)):

| Situation | What happens |
| --- | --- |
| known field | stored in its column |
| **new numeric field**, clean name, no doubt | column created (`ALTER TABLE … ADD COLUMN … NULL COMMENT '<Amazon field>'`), values stored, WARNING in the log with the exact statement |
| new field that is text / boolean / nested | held, values kept in `extra_json` (logged on each run until decided) |
| new field whose column name another field already owns (**ambiguous**) | held |
| a known field disappears **and** a similar new one appears (**possible rename**) | held - never merged on name similarity; the missing field is logged |
| new field seen only as null | kept in `extra_json`; decided when a value arrives |
| known field missing from a report | logged; the column and its history are kept (B2B fields can be absent where Amazon Business is not offered) |
| INT field starts reporting decimals | column widened INT → DECIMAL(14,4) (lossless) |
| value not a number / would overflow its column | NULL in the column, raw value in `extra_json._invalid` - the batch never fails |

Names follow the existing convention: the nine `business_reports` metrics keep their verified
legacy names (`sessions` → `Sessions__Total`, `buyBoxPercentage` →
`Featured_Offer_Buy_Box_Percentage`, …); everything else is derived mechanically
(`browserSessionsB2B` → `Browser_Sessions__B2B`). Categories for UI grouping: Sessions, Page
Views, Featured Offer / Buy Box, Units Ordered, Conversion, Ordered Product Sales, Order Items,
Shipments, Refunds, A-to-z Claims, Customer Feedback, Averages, Listings, **Newly Introduced
Metrics**; the `segment` column says Total or B2B.

Safety: every generated identifier must match `^[A-Za-z][A-Za-z0-9_]{0,63}$` and avoid reserved
and structural names; DDL is only issued for the job's own table; nothing is ever renamed,
narrowed or dropped. Column changes are serialised by a MySQL `GET_LOCK`, so parallel workers or
an overlapping manual run cannot create a column twice.

Deciding on held fields:

```bash
uv run python -m amazon_sales_traffic.cli --check-schema   # held fields + how many rows hold them
uv run python -m amazon_sales_traffic.cli --approve-field salesByAsin.newMetric
uv run python -m amazon_sales_traffic.cli --map-field trafficByAsin.sessionz=Sessions_Z
```

Approving or mapping creates the column **and moves the values earlier runs parked in
`extra_json` into it**, so nothing collected while the field was on hold is lost. A field you
do not want as a column needs no action: it simply stays in `extra_json`.

---

## Brand mapping

Inspected sources (2026-11-18): `product_categorisation*` and `master_asin` have no brand;
`gen_ai_db.pm_product.brand` is empty for 3,716 of 3,717 products; `asin_brand_name`,
`keepa_product_metadata`, `sales_change_automation_all_asins` are scraped mixes of our and
competitor ASINs without a marketplace. None is authoritative, so the brand comes from Amazon:

* Catalog Items API `searchCatalogItems` (`includedData=summaries,relationships`), 20 ASINs
  per call, per marketplace (verified: B0D97RGB59 on amazon.co.uk → `EcoNour`);
* priority: **child ASIN's brand → parent ASIN's brand → NULL**;
* no cache table: a brand already stored for the same marketplace + child ASIN is reused, so
  only ASINs seen for the first time are looked up - a daily sync makes few or no catalog calls;
* rows stored before a brand was known are filled from other days of the same ASIN at the end
  of each run;
* if the app lacks the Product Listing role, brand lookup switches itself off with a warning and
  `brandname` stays NULL - the sync itself is unaffected.

---

## Historical and incremental synchronisation

| | `--sync` (daily) | `--historical` (backfill) |
| --- | --- | --- |
| days | yesterday (marketplace time) and the `LOOKBACK_DAYS - 1` days before | `HISTORICAL_DAYS` back (≤ 730) to yesterday |
| already loaded days | **re-fetched** (Amazon revises them) unless loaded in the last 12 h (`AMAZON_SALES_TRAFFIC_FRESH_HOURS`) | **skipped** (also days Amazon had no data for) |
| order | newest first | newest first |

Upsert, never duplicates: every row is written with `INSERT … ON DUPLICATE KEY UPDATE` on the
unique key `(marketplace, Date, asin_granularity, row_key)`. Re-fetching a day - weekly sync,
`--year`, a date range, `--force` - updates that day's rows in place and inserts only new ASINs.

**Weekly (Sunday) sync:** `./run_weekly_sync.sh` = `--sync --days 7`: the 7 days ending
yesterday (marketplace time) are fetched again and upserted, picking up Amazon's late revisions.
The nightly backfill meanwhile loads each new day as soon as it is complete.

**Year-wise / date-wise:** `--year 2025`, `--year 2024-2026` (or `2024,2025`) = whole calendar
years; `--start-date/--end-date` = any days. Both are clamped to what Amazon keeps: on
2026-11-19 the earliest fetchable day is 2024-11-20, so `--year 2024-2026` loads 2024-11-20 →
yesterday and `--year 2023` finds nothing (logged). Add `--resume` (or use
`run_historical_sync.sh`, which includes it) to skip days already loaded and save report quota;
without it the days are re-fetched and upserted.

Common to all: `--force` requests fresh reports for everything; `--resume` skips loaded days in
any mode. Each marketplace-day commits in one transaction, so an interrupted run leaves every
day fully loaded or untouched.

Duration: about one report per minute per region once the burst of 15 is used. The weekly sync
of 3 NA + 5 EU marketplaces × 7 days is ~21 NA and ~35 EU reports: well under an hour, regions in
parallel. The first two-year backfill is ~730 reports per marketplace - several nights; the
nightly `run_historical_sync.sh` slices it into 10-hour runs that end before the weekly sync.

---

## CLI

```bash
uv run python -m amazon_sales_traffic.cli --check                    # settings, login per region, DB
uv run python -m amazon_sales_traffic.cli --list-marketplaces        # token / authorisation / last day
uv run python -m amazon_sales_traffic.cli --sync                     # incremental
uv run python -m amazon_sales_traffic.cli --historical               # backfill
uv run python -m amazon_sales_traffic.cli --sync --marketplace US
uv run python -m amazon_sales_traffic.cli --sync --marketplace US,UK,DE
uv run python -m amazon_sales_traffic.cli --start-date 2026-01-01 --end-date 2026-11-17
uv run python -m amazon_sales_traffic.cli --sync --days 7            # what the Sunday cron runs
uv run python -m amazon_sales_traffic.cli --year 2025 --resume       # one year, gaps only
uv run python -m amazon_sales_traffic.cli --historical --year 2024-2026   # = all Amazon keeps
uv run python -m amazon_sales_traffic.cli --inspect-fields [--marketplace UK] [--start-date D]
uv run python -m amazon_sales_traffic.cli --check-schema
uv run python -m amazon_sales_traffic.cli --migrate                  # create/upgrade tables
uv run python -m amazon_sales_traffic.cli --health [--max-age-hours 36]
uv run python -m amazon_sales_traffic.cli --file report.json.gz [--dry-run]   # load a saved report
uv run python -m amazon_sales_traffic.cli --print-sql
```

Options: `--dry-run` (fetch and parse, write nothing), `--force`, `--resume`, `--verbose`,
`--marketplace`, `--start-date`, `--end-date`, `--max-minutes N` (time budget),
`--env-file`, `--no-animation`.

Exit status: **0** ok (also for skipped inaccessible marketplaces and a time-budget stop) ·
**1** a marketplace-day failed or the region quota ran out · **2** configuration error ·
**3** authorisation refused (a person must re-authorise) · **130** interrupted.

### Terminal UI

Run by hand on a terminal, a sync shows:

```text
╭─ Amazon Sales & Traffic ─────────────────────────────────────────────── v1.0.0 ─╮
│ Mode              Incremental sync · last 14 days re-fetched                    │
│ Report days       2026-11-04 → 2026-11-17                                       │
│ Marketplaces      US  CA  MX  UK  DE  FR  IT  ES   skipped: JP AU               │
│ Reports to fetch  112  (NA 42, EU 70)                                           │
│ Destination       powerbidb · amazon_sales_traffic                              │
╰─────────────────────────────────────────────────────────────────────────────────╯
12:01:07 INFO    [EU] UK 2026-11-16: 131 rows · 0 new · 3 updated · 128 unchanged
╭─ Amazon Sales & Traffic · sync ──────────────────────────────────────── 0:07:42 ─
│ ⠹ NA   █████████▌············  18/42      19,113 rows  0:07:42  eta 0:10:16  US 2026-11-05 · Amazon: in_progress
│        ✓ US 14/14   ⠹ CA 4/14   ○ MX 0/14
│ ⠼ EU   ██████▊···············  22/70       2,410 rows  0:07:42  eta 0:16:48  DE 2026-11-09 · saving 41 rows
│        ✓ UK 14/14   ⠼ DE 8/14   ○ FR 0/14   ○ IT 0/14   ○ ES 0/14
╰─ 36%  40/112 reports  ·  21,523 rows saved
```

- a header card for the run;
- a live panel per SP-API region: spinner, smooth progress bar, rows saved, elapsed time, ETA,
  the marketplace/day/step in progress, and a chip per marketplace (`✓` done, spinner = working,
  `○` waiting, `✗` failed);
- log lines scrolling above the panel;
- a framed summary table at the end (status badge, days, new/updated/unchanged rows, failures,
  new fields, note per marketplace).

`--check` and `--list-marketplaces` use coloured ticks and status badges. Under cron, in a pipe,
with `TERM=dumb`, `--no-animation` or `AST_NO_ANIMATION=1`, none of this is drawn: plain
timestamped lines only, so the log files never contain escape codes. `NO_COLOR` keeps the layout
without colour.

---

## Bash scripts

All resolve the project directory themselves (call them from anywhere, including cron), set a
UTF-8 locale, enforce `chmod 600 .env`, take one shared `flock` (a second run of any mode exits
0 with "still in progress"), find `uv` even with cron's bare `PATH`, and `exec` the Python
process so signals reach it and its exit status is the script's.

| Script | Runs |
| --- | --- |
| `./run_weekly_sync.sh [args]` | `--sync --days $AMAZON_SALES_TRAFFIC_WEEKLY_DAYS` (7) - the Sunday cron |
| `./run_incremental_sync.sh [args]` | `--sync` (`LOOKBACK_DAYS`, 14) - for a daily schedule if wanted |
| `./run_historical_sync.sh [args]` | `--historical --resume --max-minutes $AMAZON_SALES_TRAFFIC_BACKFILL_MINUTES` |
| `./run_sales_traffic.sh <args>` | anything, e.g. `--sync --marketplace UK`, `--inspect-fields` |
| `scripts/health_check.sh` | `--health` (exit 1 if data is stale) |
| `scripts/setup.sh [--print-cron\|--install-cron]` | host setup |

---

## Cron

`scripts/setup.sh --install-cron` installs (host timezone IST; adjust if the host is UTC):

```cron
# >>> amazon_sales_traffic (managed by scripts/setup.sh) >>>
30 15 * * 0 /path/to/amazon_sales_traffic/run_weekly_sync.sh
30 2 * * * /path/to/amazon_sales_traffic/run_historical_sync.sh
30 17 * * * /path/to/amazon_sales_traffic/scripts/health_check.sh >/dev/null || echo "amazon_sales_traffic data is stale"
# <<< amazon_sales_traffic <<<
```

* **Sunday 15:30 IST weekly sync** - last 7 days re-fetched and upserted, after Amazon's US day
  closes (13:30 IST = midnight Pacific).
* **02:30 IST nightly backfill slice** (≤ 10 h): fills the two years once, then each night only
  the newly completed day - so the table never lags more than a day between Sundays.
* Year-wise backfill by hand: `./run_historical_sync.sh --year 2025` (or `2024-2026`).
* Want a daily re-fetch too? Add `30 15 * * 1-6 …/run_incremental_sync.sh`.
* The shared lock means they can never overlap; if one still runs, the other skips and logs it.
* Marketplace-specific example: `0 16 * * * …/run_sales_traffic.sh --sync --marketplace UK,DE`.
* Periodic schema discovery happens on every sync; for a report-free look at the mapping add
  `0 9 * * 1 …/run_sales_traffic.sh --check-schema`.
* Avoid scheduling it at the same minute as the other Amazon report jobs on this app
  (`amazon_fba_inventory` 09:15/21:15, `amazon_storage_fees` 10:15) - they share the quota.

---

## Logs, monitoring and troubleshooting

* `logs/amazon_sales_traffic_YYYYMMDD.log` - every run, full detail, one line per event with
  execution ID, region thread, marketplace, day, report ID, row counts. Kept 30 days.
* `logs/cron.log` - only warnings/errors from cron runs (empty on a healthy host).
* `--health` reads the table itself: newest day and last write per marketplace.
* Secrets are redacted (`***`) in every log line and exception.

```sql
SELECT marketplace, MAX(Date) FROM amazon_sales_traffic GROUP BY marketplace;
SELECT marketplace, MAX(updated_at) FROM amazon_sales_traffic GROUP BY marketplace;
SELECT column_name, column_comment FROM information_schema.columns       -- the field mapping
 WHERE table_schema = DATABASE() AND table_name = 'amazon_sales_traffic';
```

| Symptom | Cause / action |
| --- | --- |
| `SP-API 429 … retry n/8` in the log | normal: the 1/minute report quota (shared with other jobs) |
| exit 1, `createReport quota still exhausted` | the region's quota was used up elsewhere; remaining days load next run |
| exit 3, `Login with Amazon refused` / HTTP 403 | token revoked or app de-authorised: re-authorise in that region's Seller Central, update `.env` |
| `JP skipped: no refresh token` | expected until `SP_API_REFRESH_TOKEN_FE` is set |
| `NEW Amazon field … new column …` | Amazon added a metric; it is being stored - nothing to do |
| `field held for review` | decide with `--approve-field` / `--map-field`, or leave it in `extra_json` |
| report `CANCELLED` | no sales/traffic that day in that marketplace (`NO_DATA`) |
| `another amazon_sales_traffic run is still in progress` | the previous run holds the lock; only a concern if it repeats |

---

## Retry and recovery

* API: 429 → wait `Retry-After` or one quota interval (~60 s), exponential with jitter;
  5xx / network → exponential backoff; 401/403 → one token renewal then fail; 8 attempts
  (`AMAZON_SALES_TRAFFIC_RETRY_COUNT`); timeouts 15 s connect / 90 s read.
* Database: deadlock, lock wait, lost connection → transaction retried up to 5 times.
* A failed day leaves no rows, so the next run (sync or backfill) requests it again.
* `SIGTERM`/`Ctrl-C`: the current step finishes, progress is kept, exit 130; a second signal
  aborts. Days not yet loaded are requested again by the next run.
* Re-run anything at any time - every write is an idempotent upsert.

```bash
./run_sales_traffic.sh --sync --marketplace CA --start-date 2026-11-01 --end-date 2026-11-05 --force
./run_historical_sync.sh --marketplace UK          # continue a backfill now
```

---

## Testing

```bash
uv run pytest                      # 95 tests run; SP-API fully mocked; 24 MySQL tests skipped
```

The 24 MySQL tests (tables, indexes, upsert counts, duplicate prevention, NULL preservation,
rollback, schema evolution, brand reuse, full sync runs with failures/quota/no-data/interrupt)
need a disposable database. Each test uses a random table prefix and drops only its own tables:

```bash
AST_TEST_DB_HOST=127.0.0.1 AST_TEST_DB_PORT=33999 AST_TEST_DB_USER=root \
AST_TEST_DB_NAME=ast_test uv run pytest           # all 119 tests
```

A throwaway server needs no root: `mysqld --initialize-insecure --datadir=/tmp/ast-db` then
`mysqld --datadir=/tmp/ast-db --port=33999 --socket=/tmp/ast.sock`. Never point the tests at
production.

---

## Production deployment

1. Copy the project to the cron host (e.g. `/home/cronhander/workspace/amazon_sales_traffic`).
2. `scripts/setup.sh` - installs uv and `.venv`, creates `.env` from the template if missing.
3. Fill `.env`, run `scripts/setup.sh` again: `--check` must pass, tables are created.
4. Dry run: `./run_sales_traffic.sh --sync --dry-run --marketplace US`.
5. One real day: `./run_sales_traffic.sh --sync --marketplace US,UK --start-date <yesterday>`.
6. `scripts/setup.sh --install-cron`.
7. Start the backfill now instead of waiting for the night (optional):
   `./run_historical_sync.sh`.
8. Narrow the database account: the job needs `SELECT, INSERT, UPDATE, CREATE, ALTER` on
   `powerbidb.amazon_sales_traffic` only. The account in `.env` today has global `ALL PRIVILEGES`
   + `SUPER`; the job never uses them (all DDL is whitelisted to its own table), but a scoped
   account would make that guarantee enforced by MySQL rather than by code.

After a `git pull`: `uv sync --frozen` (or re-run `scripts/setup.sh`).

---

## Known limitations

* **JP / AU / SG** need a Far East refresh token; until then they are skipped.
* Amazon allows **two years** of history; older days cannot be fetched.
* Reports are limited to ~1/minute per region and shared with the other jobs on this SP-API app,
  so a full backfill takes several nights.
* Business Reports figures for recent days keep changing for a while; days older than the
  7-day window are not re-fetched by the weekly sync (a date range or `--year` without
  `--resume` refreshes any period; rows are upserted, never duplicated).
* A metric Amazon stops reporting keeps its last stored value (NULL never overwrites).
* `asin_granularity` is part of the key; switching `CHILD` → `SKU` stores SKU rows alongside, so
  filter on `asin_granularity` in queries.
* `business_reports` / `business_reports_Uk` are not modified or migrated; both tables coexist.
