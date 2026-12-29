# Olist E-commerce SQL Analysis

<div align="left">
  <img src="https://img.shields.io/badge/python-3670A0?style=for-the-badge&logo=python&logoColor=ffdd54" alt="Python" />
  <img src="https://img.shields.io/badge/SQL-336791?style=for-the-badge" alt="SQL" />
  <img src="https://img.shields.io/badge/PostgreSQL-316192?style=for-the-badge&logo=postgresql&logoColor=white" alt="PostgreSQL" />
  <img src="https://img.shields.io/badge/docker-%230db7ed.svg?style=for-the-badge&logo=docker&logoColor=white" alt="Docker" />
  <img src="https://img.shields.io/badge/GitHub%20Actions-2088FF?style=for-the-badge&logo=github-actions&logoColor=white" alt="GitHub Actions" />
  <img src="https://img.shields.io/badge/pytest-0A9EDC?style=for-the-badge&logo=pytest&logoColor=white" alt="pytest" />
  <img src="https://img.shields.io/badge/Ruff-D7FF64?style=for-the-badge&logo=ruff&logoColor=black" alt="Ruff" />
  <img src="https://img.shields.io/badge/GNU%20Make-A42E2B?style=for-the-badge" alt="Make" />
</div>

![CI](https://github.com/kaur-nel/olist-sql-analysis/actions/workflows/ci.yml/badge.svg)

End-to-end SQL analysis of the Olist Brazilian marketplace: about 99k orders from Sep 2016 to Aug 2018. Python loads the raw CSVs into PostgreSQL, SQL views clean the data, ten SQL files answer ten business questions, and the results are exported to CSV, charted and written up.

**One-line story:** slow delivery goes with bad reviews, customers rarely come back (3.04% repeat), and revenue is concentrated in a few states and categories.

## Recommendation and audience

- **Audience:** an operations lead responsible for delivery.
- **Decision:** review carriers and delivery estimates for AL, MA, PI and RJ, and alert on orders approaching 3 weeks.
- **Key numbers:** bad reviews are 38.19% for orders taking 3+ weeks against 7.45% under a week; AL has the highest late rate at 23.93%.
- **Caveats:** this is association, not proof that delay causes bad reviews, and the data does not show why orders are late.
- **Next action:** pilot the alert in one of these states and compare review scores with a control group.

## The problem

An online marketplace wants to know where its revenue comes from, where delivery is failing, and whether customers return. The ten questions:

1. Monthly revenue trend
2. Top product categories
3. Late deliveries by category and state
4. Delivery time vs review score
5. Repeat customers and cohort retention
6. Customer segments (RFM)
7. Seller performance
8. Payment methods and instalments
9. Freight cost vs price
10. Geographic concentration of revenue

## Data source

[Brazilian E-Commerce Public Dataset by Olist](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) on Kaggle (9 CSV files, anonymised real orders). Download it and put the nine CSVs in `data/raw/`. The data is not committed (`data/` is gitignored).

## How to run

Requirements: Python 3.12, Docker Desktop, and the nine CSVs in `data/raw/`.

```bash
cp .env.example .env              # Windows: copy .env.example .env
pip install -r requirements.txt
docker compose up -d --wait db
python -m src.pipeline            # load -> audit -> views -> 10 queries -> 5 charts
```

Windows without `make`: `.\run.ps1 setup` then `.\run.ps1 run`. With `make`: `make setup` then `make run`.

Run everything inside Docker instead:

```bash
docker compose --profile pipeline run --rm app
```

Extra steps after the pipeline has run:

- `make excel-data`: order-level `tblOrders` sheet for the hand-built workbook ([steps](docs/excel_guide.md)).
- `make nlp`: review sentiment baseline and delivery-complaint comparison, written to `docs/nlp_report.md`. Hand-label `data/labels/delivery_check.csv` (1 or 0 in `human`), then run it again for tagger precision and recall.

Other tasks: `test`, `lint`, `down` (for example `.\run.ps1 test` or `make test`).

Outputs: 20 CSVs in `outputs/`, 5 charts in `docs/images/`, a data-quality report in `docs/`.
Timed on a fresh clone (Windows, Docker Desktop, CSVs already downloaded, Postgres image already pulled): `pip install`, database start and the full pipeline took 3 min 50 s.

## Data model

```mermaid
erDiagram
    customers ||--o{ orders : places
    orders ||--o{ order_items : contains
    orders ||--o{ order_payments : "paid by"
    orders ||--o{ order_reviews : "reviewed in"
    products ||--o{ order_items : "sold as"
    sellers ||--o{ order_items : "sold by"
    product_category_name_translation ||..o{ products : "translates category"
    geolocation }o..o{ customers : "zip prefix"
    geolocation }o..o{ sellers : "zip prefix"

    customers {
        varchar customer_id PK
        varchar customer_unique_id
        int customer_zip_code_prefix
        varchar customer_state
    }
    orders {
        varchar order_id PK
        varchar customer_id FK
        varchar order_status
        timestamp order_purchase_timestamp
        timestamp order_delivered_customer_date
        timestamp order_estimated_delivery_date
    }
    order_items {
        varchar order_id PK
        int order_item_id PK
        varchar product_id FK
        varchar seller_id FK
        numeric price
        numeric freight_value
    }
    order_payments {
        varchar order_id PK
        int payment_sequential PK
        varchar payment_type
        int payment_installments
        numeric payment_value
    }
    order_reviews {
        varchar review_id
        varchar order_id FK
        int review_score
    }
    products {
        varchar product_id PK
        varchar product_category_name
    }
    sellers {
        varchar seller_id PK
        int seller_zip_code_prefix
        varchar seller_state
    }
    geolocation {
        int geolocation_zip_code_prefix
        double geolocation_lat
        double geolocation_lng
    }
    product_category_name_translation {
        varchar product_category_name PK
        varchar product_category_name_english
    }
```

Dotted lines are relationships with no foreign key in the database (zip prefix and category name joins). Only the key columns are shown.

## How it works

1. **Load** (`src/etl.py`, run as `python -m src.load_data`): extract, transform and load with upserts in one transaction. Bad rows go to `etl_quarantine` with a reason, and each run is recorded in `etl_run_log`.
2. **Audit** (`sql/00_quality_checks.sql`): duplicates, nulls, impossible dates, orphan keys. See `docs/data_quality_report.md` and the decisions in `docs/data_quality_findings.md`.
3. **Clean** (`sql/01_clean_views.sql`): 7 views, raw tables are never changed. `v_sales` is the main fact view.
4. **Analyse** (`sql/q01` to `q10`): CTEs and window functions, each file with a Question / Approach / Assumptions block.
5. **Chart** (`src/charts.py`): 5 PNGs built from the exported CSVs.

Key definitions: revenue = `SUM(price)` excluding freight, for orders that are not canceled or unavailable; a person = `customer_unique_id`; late = delivered after the estimated date; groups under 30 orders are flagged as low-sample and not ranked.

```mermaid
flowchart LR
    A[CSV files] --> B[extract] --> C[transform and validate]
    C -->|good rows| D[upsert into raw tables]
    C -->|bad rows| E[etl_quarantine]
    D --> F[audit, views, queries, charts]
    B -.-> G[etl_run_log]
    D -.-> G
```

A re-run updates and adds rows but does not delete rows that left a CSV (except `geolocation` and `order_reviews`, which are replaced). Use `python -m src.load_data --full-refresh` to rebuild. Orphan rows are quarantined only once the foreign keys exist, so a first load keeps them for the audit to report.

Exit codes: 0 success, 1 database error, 2 configuration, 3 bad data or file, 4 database unreachable.

## Results

Total revenue: R$13,494,400.74. Full write-up with actions and caveats: [docs/findings.md](docs/findings.md).

- **Late delivery is the clearest problem.** Bad reviews (score 1-2) are 7.45% of orders delivered in under a week and 38.19% of orders that took 3+ weeks. Correlation between delivery days and review score: -0.334.
- **Customers rarely come back.** 3.04% buy again; month-1 retention is below 1% in every cohort.
- **Revenue is concentrated.** SP customers bring 38.27% of revenue, SP sellers 64.38%, and the top 10 categories 62.37%.
- **Lapsed high spenders are a win-back pool.** 14,012 customers hold R$3.9M (28.87% of revenue) and have not bought for about 400 days.

| | |
|---|---|
| ![Monthly revenue](docs/images/01_monthly_revenue.png) | ![Category Pareto](docs/images/02_category_pareto.png) |
| ![Review by delivery time](docs/images/03_review_by_delivery.png) | ![Cohort retention](docs/images/04_cohort_retention.png) |
| ![Late rate by state](docs/images/05_late_rate_by_state.png) | |

## Tests and CI

107 tests with `pytest`: unit tests for the loader and helpers, integration tests on tiny hand-made data in a separate `olist_test` database (every expected number worked out by hand), static checks on the SQL files, and read-only checks on the real data that pin the revenue total. GitHub Actions runs `ruff` and `pytest` on a fresh PostgreSQL 16 container on every push.

## Limitations

- Correlation is not causation: slow delivery is associated with bad reviews, but stock-outs or product quality could drive both.
- Timestamps have no timezone; they are assumed to be Brazil local time.
- One dataset snapshot. The first and last months are partial, so the last full month is Aug 2018.
- RFM segment rules and the equal-weight seller score are judgement calls.
- 9 orders have a payment value of 0; they are kept on the unverified assumption that a voucher paid for them.
- The Nov 2017 revenue spike is probably seasonal, but this was not tested.

## Next steps

- DuckDB fallback so the analysis runs without Docker or PostgreSQL.
- Test the repeat-rate query on hand-made data.
- Test whether the Nov 2017 spike is seasonal (needs a second year of data).

## Project layout

```
configs/   settings (paths, seed, thresholds)
docs/      findings, data-quality report, charts
sql/       schema, constraints, audit, cleaning views, q01-q10
src/       loader, audit, views, query runner, charts, pipeline, healthcheck
tests/     unit, integration, static and full-data tests, mini fixtures
```
