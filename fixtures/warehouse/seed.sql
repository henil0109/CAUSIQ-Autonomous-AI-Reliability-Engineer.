-- Causiq evidence substrate: the INC-001 seeded incident (ADR-0003).
--
-- Executed once, at build time, against a fresh read-write DuckDB file by
-- causiq.evidence_substrate.build_warehouse_db(). The resulting file is then
-- reopened READ-ONLY for every investigation (causiq.tools.warehouse) - this
-- script is the only code path in the project that ever writes to it.
--
-- Determinism (invariant I6): no RANDOM(), no NOW()/CURRENT_DATE/CURRENT_TIMESTAMP,
-- no UUID(). Every value is a pure function of two small integer loop variables
-- (day index, order index) and literal constants, so re-running this script
-- against a fresh file always produces byte-identical data.
--
-- The planted defect (PHASE_0_PLAN.md 2): analytics.revenue_daily aggregates
-- raw.orders WHERE status = 'COMPLETED'. On 2026-09-07 the upstream order
-- service begins emitting PENDING_CAPTURE for most orders. Total order VOLUME
-- that day is unchanged - this is a semantic filter defect, not data loss.
--
-- This file plants the RAW FACTS ONLY. It does not encode a "root cause" as
-- data - analytics.revenue_daily is populated by literally running the
-- COMPLETED-only aggregation against raw.orders, so the causal relationship
-- between the two tables is real and independently re-derivable by any query
-- that reads raw.orders, not a value asserted by fiat.

CREATE SCHEMA raw;
CREATE SCHEMA analytics;

-- --------------------------------------------------------------------------
-- raw.orders - one row per order, exactly as the upstream order service would
-- emit it. 14 days x 45 orders/day = 630 rows, 2026-08-25 through 2026-09-07
-- (the incident date is the 14th and final day, day index 13).
-- --------------------------------------------------------------------------
CREATE TABLE raw.orders (
    order_id BIGINT PRIMARY KEY,
    customer_id BIGINT NOT NULL,
    order_ts TIMESTAMP NOT NULL,
    status VARCHAR NOT NULL,
    amount_usd DECIMAL(10, 2) NOT NULL
);

-- Status assignment, by day:
--   days 0..12 (2026-08-25 .. 2026-09-06, "normal"):
--     order_index % 20 = 0  -> CANCELLED   (routine background noise, 1/day)
--     otherwise             -> COMPLETED   (~95% of volume)
--   day 13 (2026-09-07, the incident date):
--     order_index % 5 = 0   -> COMPLETED         (20% - unhandled legacy path)
--     otherwise             -> PENDING_CAPTURE   (80% - the new upstream status)
--
-- amount_usd is a deterministic sawtooth over order_index so revenue is not
-- perfectly uniform per order, without introducing any randomness.
INSERT INTO raw.orders
SELECT
    d * 1000 + i                                                    AS order_id,
    (d * 1000 + i) % 200                                            AS customer_id,
    (DATE '2026-08-25' + INTERVAL (d) DAY) + INTERVAL (i * 32) MINUTE AS order_ts,
    CASE
        WHEN d = 13 THEN
            CASE WHEN i % 5 = 0 THEN 'COMPLETED' ELSE 'PENDING_CAPTURE' END
        ELSE
            CASE WHEN i % 20 = 0 THEN 'CANCELLED' ELSE 'COMPLETED' END
    END                                                              AS status,
    CAST(20.00 + (i % 15) * 3.37 AS DECIMAL(10, 2))                  AS amount_usd
FROM range(14) AS days(d), range(45) AS orders_per_day(i);

-- --------------------------------------------------------------------------
-- analytics.revenue_daily - the downstream aggregate that silently drops.
--
-- Populated by literally executing the production aggregation logic
-- (`WHERE status = 'COMPLETED' GROUP BY order_date`) against raw.orders. The
-- defect is a property of THIS FILTER, expressed here exactly as it would be
-- in the real dbt model - not a separately-authored, hand-typed set of
-- numbers that merely looks consistent.
-- --------------------------------------------------------------------------
CREATE TABLE analytics.revenue_daily (
    order_date DATE PRIMARY KEY,
    order_count BIGINT NOT NULL,
    total_revenue_usd DECIMAL(12, 2) NOT NULL
);

INSERT INTO analytics.revenue_daily
SELECT
    CAST(order_ts AS DATE) AS order_date,
    count(*)               AS order_count,
    sum(amount_usd)        AS total_revenue_usd
FROM raw.orders
WHERE status = 'COMPLETED'
GROUP BY 1
ORDER BY 1;

-- --------------------------------------------------------------------------
-- analytics.model_refresh_log - P1.3 (INC-002): the one freshness fact the
-- warehouse did not previously carry. Fully additive - raw.orders and
-- analytics.revenue_daily above are untouched by this section.
--
-- An independently authored warehouse-side observation, in the same spirit
-- as a warehouse's own internal write-audit log or a dbt source-freshness
-- table: it records, per model and date, when that model's output last
-- received a successful write - a fact the warehouse itself would plausibly
-- track, regardless of what any other system reports. It is planted here by
-- hand, exactly like raw.orders above, and is not computed from, generated
-- from, or kept in sync with any other fixture file. It happens to show a
-- gap for daily_revenue_pipeline on 2026-09-05 and for customer_ltv on
-- 2026-09-07 - whether that gap correlates with what the Airflow or dbt
-- evidence separately shows is exactly the kind of connection the
-- Investigator is meant to discover by reasoning across independent
-- evidence sources, not something asserted or encoded by this fixture.
--
-- Concretely, one row per (model, date) that DID receive a successful
-- write:
--   stg_orders             - 09-03, 09-04, 09-05, 09-06 (4 rows)
--   daily_revenue_pipeline - 09-03, 09-04, 09-06 (no row for 09-05)
--   customer_ltv           - 09-06 (no row for 09-07)
-- --------------------------------------------------------------------------
CREATE TABLE analytics.model_refresh_log (
    model_name VARCHAR NOT NULL,
    order_date DATE NOT NULL,
    refreshed_at TIMESTAMP NOT NULL,
    PRIMARY KEY (model_name, order_date)
);

INSERT INTO analytics.model_refresh_log (model_name, order_date, refreshed_at) VALUES
    ('stg_orders',             DATE '2026-09-03', TIMESTAMP '2026-09-03 00:16:00'),
    ('stg_orders',             DATE '2026-09-04', TIMESTAMP '2026-09-04 00:16:00'),
    ('stg_orders',             DATE '2026-09-05', TIMESTAMP '2026-09-05 00:16:00'),
    ('stg_orders',             DATE '2026-09-06', TIMESTAMP '2026-09-06 00:16:00'),
    ('daily_revenue_pipeline', DATE '2026-09-03', TIMESTAMP '2026-09-03 00:21:00'),
    ('daily_revenue_pipeline', DATE '2026-09-04', TIMESTAMP '2026-09-04 00:21:00'),
    -- daily_revenue_pipeline / 2026-09-05: no successful write recorded.
    ('daily_revenue_pipeline', DATE '2026-09-06', TIMESTAMP '2026-09-06 00:21:00'),
    ('customer_ltv',           DATE '2026-09-06', TIMESTAMP '2026-09-06 01:01:00');
    -- customer_ltv / 2026-09-07: no successful write recorded.

-- --------------------------------------------------------------------------
-- raw.shipment_events and raw.shipment_ingest_log - P1.4 (INC-003): a table a
-- writer service inserts into, and that writer's own attempt log. Fully
-- additive - nothing above is touched.
--
-- Independently authored warehouse-side observations, planted by hand like
-- raw.orders above: they are not computed from, generated from, or kept in
-- sync with the Git or deployment fixtures, and they carry no root cause.
--
-- The facts planted here: the shipment_events table has exactly four columns
-- (no carrier_code). The writer attempts a write every 10 minutes from 12:00
-- to 16:00 on 2026-09-10 (25 attempts). The attempts through 13:50 succeed
-- (12 attempts, each leaving one row in shipment_events); every attempt from
-- 14:00 on fails with a Binder Error naming a carrier_code column. Attempt
-- volume itself never changes.
-- --------------------------------------------------------------------------
CREATE TABLE raw.shipment_events (
    event_id BIGINT PRIMARY KEY,
    order_id BIGINT NOT NULL,
    event_ts TIMESTAMP NOT NULL,
    event_type VARCHAR NOT NULL
);

INSERT INTO raw.shipment_events
SELECT
    9000 + i                                                  AS event_id,
    100000 + i * 7                                            AS order_id,
    TIMESTAMP '2026-09-10 12:00:00' + INTERVAL (i * 10) MINUTE AS event_ts,
    CASE i % 3 WHEN 0 THEN 'DISPATCHED' WHEN 1 THEN 'IN_TRANSIT' ELSE 'DELIVERED' END
                                                              AS event_type
FROM range(12) AS events(i);

CREATE TABLE raw.shipment_ingest_log (
    attempted_at TIMESTAMP PRIMARY KEY,
    status VARCHAR NOT NULL,
    error_message VARCHAR
);

INSERT INTO raw.shipment_ingest_log
SELECT
    attempted_at,
    CASE WHEN attempted_at <= TIMESTAMP '2026-09-10 13:50:00' THEN 'ok' ELSE 'failed' END,
    CASE WHEN attempted_at <= TIMESTAMP '2026-09-10 13:50:00' THEN NULL
         ELSE 'Binder Error: table "shipment_events" does not have a column named "carrier_code"'
    END
FROM (
    SELECT TIMESTAMP '2026-09-10 12:00:00' + INTERVAL (i * 10) MINUTE AS attempted_at
    FROM range(25) AS attempts(i)
);

-- --------------------------------------------------------------------------
-- raw.invoices, raw.invoice_tax_lines and analytics.invoice_summary_daily -
-- P1.6 (INC-004): a billing source table, its one-to-many child table, and a
-- daily summary built from them. Fully additive - nothing above is touched.
--
-- Independently authored warehouse-side observations, planted by hand like
-- raw.orders above: they are not computed from, generated from, or kept in
-- sync with the Git, deployment or dbt fixtures, and they carry no root cause.
--
-- The facts planted here:
--   * raw.invoices holds 9 business dates (2026-08-29 .. 2026-09-06), 20
--     invoices a day, with stable volume and stable amounts.
--   * raw.invoice_tax_lines holds one tax line per invoice, plus a second line
--     for every invoice whose index within its day is a multiple of 3 (7 of 20
--     invoices a day, on EVERY day - the raw layer never changes shape).
--   * analytics.invoice_summary_daily holds one row per business date and
--     records when that row was materialized (loaded_at). The partition for
--     business date D is materialized at 03:01 UTC on D+1: the model's daily
--     03:00 run (dbt run time) is followed one minute later by the write, the
--     same convention analytics.model_refresh_log uses above.
--   * Partitions for 2026-08-29 .. 2026-09-02 (materialized 08-30 .. 09-03)
--     are the plain aggregate of raw.invoices. Partitions for 2026-09-03 ..
--     2026-09-06 (materialized 09-04 .. 09-07) are computed by an aggregate
--     that also joins raw.invoice_tax_lines - the figures below are the real
--     result of running it, not typed in.
-- --------------------------------------------------------------------------
CREATE TABLE raw.invoices (
    invoice_id BIGINT PRIMARY KEY,
    invoice_date DATE NOT NULL,
    amount_usd DECIMAL(10, 2) NOT NULL
);

INSERT INTO raw.invoices
SELECT
    70000 + d * 100 + i                                               AS invoice_id,
    DATE '2026-08-29' + INTERVAL (d) DAY                              AS invoice_date,
    CAST(40.00 + (i % 10) * 7.25 + (d % 3) * 2.50 AS DECIMAL(10, 2))  AS amount_usd
FROM range(9) AS days(d), range(20) AS invoices_per_day(i);

CREATE TABLE raw.invoice_tax_lines (
    line_id BIGINT PRIMARY KEY,
    invoice_id BIGINT NOT NULL,
    jurisdiction VARCHAR NOT NULL,
    rate_pct DECIMAL(5, 2) NOT NULL
);

INSERT INTO raw.invoice_tax_lines
SELECT
    (70000 + d * 100 + i) * 10 + 1 AS line_id,
    70000 + d * 100 + i            AS invoice_id,
    'STATE'                        AS jurisdiction,
    CAST(6.00 AS DECIMAL(5, 2))    AS rate_pct
FROM range(9) AS days(d), range(20) AS invoices_per_day(i)
UNION ALL
SELECT
    (70000 + d * 100 + i) * 10 + 2,
    70000 + d * 100 + i,
    'COUNTY',
    CAST(1.50 AS DECIMAL(5, 2))
FROM range(9) AS days(d), range(20) AS invoices_per_day(i)
WHERE i % 3 = 0;

CREATE TABLE analytics.invoice_summary_daily (
    invoice_date DATE PRIMARY KEY,
    invoice_count BIGINT NOT NULL,
    total_billed_usd DECIMAL(12, 2) NOT NULL,
    loaded_at TIMESTAMP NOT NULL
);

-- Business dates 2026-08-29 .. 2026-09-02: the plain aggregate.
INSERT INTO analytics.invoice_summary_daily
SELECT
    invoice_date,
    count(*)        AS invoice_count,
    sum(amount_usd) AS total_billed_usd,
    CAST(invoice_date AS TIMESTAMP) + INTERVAL 1 DAY + INTERVAL 3 HOUR + INTERVAL 1 MINUTE
                    AS loaded_at
FROM raw.invoices
WHERE invoice_date <= DATE '2026-09-02'
GROUP BY invoice_date
ORDER BY invoice_date;

-- Business dates 2026-09-03 .. 2026-09-06: the aggregate that also joins the
-- tax lines.
INSERT INTO analytics.invoice_summary_daily
SELECT
    i.invoice_date,
    count(*)          AS invoice_count,
    sum(i.amount_usd) AS total_billed_usd,
    CAST(i.invoice_date AS TIMESTAMP) + INTERVAL 1 DAY + INTERVAL 3 HOUR + INTERVAL 1 MINUTE
                      AS loaded_at
FROM raw.invoices AS i
LEFT JOIN raw.invoice_tax_lines AS t ON t.invoice_id = i.invoice_id
WHERE i.invoice_date >= DATE '2026-09-03'
GROUP BY i.invoice_date
ORDER BY i.invoice_date;
