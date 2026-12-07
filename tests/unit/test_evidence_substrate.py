"""The evidence substrate builder - invariant I6, "reproducible offline".

`build_warehouse_db` is the one function in the project allowed to write to
the warehouse file. These tests are about that write path and the fixtures it
consumes; `causiq.tools.warehouse` (read-only) is tested separately.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import duckdb
import pytest

from causiq.domain import Incident, Severity
from causiq.evidence_substrate import (
    DEFAULT_INCIDENT_DIR,
    DEFAULT_SEED_SQL_PATH,
    build_warehouse_db,
    load_incident,
    load_incident_by_id,
)

pytestmark = pytest.mark.unit


def _digest_of(db_path: Path) -> str:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        orders = con.execute("SELECT * FROM raw.orders ORDER BY order_id").fetchall()
        revenue = con.execute(
            "SELECT * FROM analytics.revenue_daily ORDER BY order_date"
        ).fetchall()
    finally:
        con.close()
    return hashlib.sha256(f"{orders!r}{revenue!r}".encode()).hexdigest()


# --------------------------------------------------------------------------- #
# Deterministic fixture creation (I6)
# --------------------------------------------------------------------------- #
def test_two_independent_builds_produce_byte_identical_data(tmp_path: Path) -> None:
    """The same seed must produce the same database state - no RANDOM(), no
    NOW(), no UUID() anywhere in seed.sql."""
    first = tmp_path / "a.duckdb"
    second = tmp_path / "b.duckdb"
    build_warehouse_db(first, seed_sql_path=DEFAULT_SEED_SQL_PATH)
    build_warehouse_db(second, seed_sql_path=DEFAULT_SEED_SQL_PATH)
    assert _digest_of(first) == _digest_of(second)


def test_seed_sql_contains_no_nondeterministic_functions() -> None:
    """Belt-and-braces: assert the banned functions are simply absent from the
    fixture's SQL (comment lines excluded, since this file's own docstring-style
    header names every one of them while explaining why they are absent), so a
    future edit that reintroduces one fails immediately rather than only
    showing up as a flaky digest mismatch."""
    lines = DEFAULT_SEED_SQL_PATH.read_text(encoding="utf-8").splitlines()
    sql_only = "\n".join(line for line in lines if not line.strip().startswith("--")).upper()
    for forbidden in ("RANDOM(", "UUID(", "NOW(", "CURRENT_TIMESTAMP", "CURRENT_DATE"):
        assert forbidden not in sql_only, forbidden


def test_build_refuses_to_overwrite_an_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "warehouse.duckdb"
    build_warehouse_db(path, seed_sql_path=DEFAULT_SEED_SQL_PATH)
    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        build_warehouse_db(path, seed_sql_path=DEFAULT_SEED_SQL_PATH)


def test_build_creates_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "dir" / "warehouse.duckdb"
    build_warehouse_db(path, seed_sql_path=DEFAULT_SEED_SQL_PATH)
    assert path.exists()


# --------------------------------------------------------------------------- #
# Expected tables and seeded data exist
# --------------------------------------------------------------------------- #
def test_expected_tables_exist(warehouse_db_path: Path) -> None:
    con = duckdb.connect(str(warehouse_db_path), read_only=True)
    try:
        tables = {
            (row[0], row[1])
            for row in con.execute(
                "SELECT table_schema, table_name FROM information_schema.tables"
            ).fetchall()
        }
    finally:
        con.close()
    assert ("raw", "orders") in tables
    assert ("analytics", "revenue_daily") in tables


def test_orders_table_has_the_expected_row_count(warehouse_db_path: Path) -> None:
    """14 days x 45 orders/day."""
    con = duckdb.connect(str(warehouse_db_path), read_only=True)
    try:
        (count,) = con.execute("SELECT count(*) FROM raw.orders").fetchone()  # type: ignore[misc]
    finally:
        con.close()
    assert count == 630


def test_revenue_daily_has_fourteen_days(warehouse_db_path: Path) -> None:
    con = duckdb.connect(str(warehouse_db_path), read_only=True)
    try:
        (count,) = con.execute("SELECT count(*) FROM analytics.revenue_daily").fetchone()  # type: ignore[misc]
    finally:
        con.close()
    assert count == 14


# --------------------------------------------------------------------------- #
# analytics.model_refresh_log - P1.3 (INC-002)
# --------------------------------------------------------------------------- #
def test_model_refresh_log_has_eight_rows(warehouse_db_path: Path) -> None:
    """The planted warehouse-side write-audit fact has the expected shape:
    8 recorded successful writes across the three models and their covered
    dates (see seed.sql's own comment for exactly which)."""
    con = duckdb.connect(str(warehouse_db_path), read_only=True)
    try:
        (count,) = con.execute("SELECT count(*) FROM analytics.model_refresh_log").fetchone()  # type: ignore[misc]
    finally:
        con.close()
    assert count == 8


def test_daily_revenue_pipeline_has_no_refresh_on_the_incident_date(
    warehouse_db_path: Path,
) -> None:
    """The one fact INC-002 exists to prove is queryable: no successful
    refresh of `daily_revenue_pipeline` is recorded for 2026-09-05, while the
    surrounding days are present."""
    con = duckdb.connect(str(warehouse_db_path), read_only=True)
    try:
        rows = con.execute(
            "SELECT order_date FROM analytics.model_refresh_log "
            "WHERE model_name = 'daily_revenue_pipeline' ORDER BY order_date"
        ).fetchall()
    finally:
        con.close()
    dates = [row[0].isoformat() for row in rows]
    assert dates == ["2026-09-03", "2026-09-04", "2026-09-06"]
    assert "2026-09-05" not in dates


def test_incident_date_shows_pending_capture_and_prior_days_do_not(
    warehouse_db_path: Path,
) -> None:
    con = duckdb.connect(str(warehouse_db_path), read_only=True)
    try:
        before = con.execute(
            "SELECT count(*) FROM raw.orders "
            "WHERE status = 'PENDING_CAPTURE' AND order_ts < DATE '2026-09-07'"
        ).fetchone()
        on_incident_day = con.execute(
            "SELECT count(*) FROM raw.orders "
            "WHERE status = 'PENDING_CAPTURE' AND CAST(order_ts AS DATE) = DATE '2026-09-07'"
        ).fetchone()
    finally:
        con.close()
    assert before == (0,)
    assert on_incident_day is not None and on_incident_day[0] > 0


# --------------------------------------------------------------------------- #
# INC-001 incident fixture
# --------------------------------------------------------------------------- #
def test_inc001_fixture_loads_as_a_valid_incident() -> None:
    incident = load_incident_by_id("INC-001")
    assert isinstance(incident, Incident)
    assert incident.incident_id == "inc_INC-001"
    assert incident.severity == Severity.HIGH
    assert "analytics.revenue_daily" in incident.affected_assets


def test_inc001_fixture_file_exists_at_the_documented_path() -> None:
    path = DEFAULT_INCIDENT_DIR / "INC-001.json"
    assert path.exists()
    incident = load_incident(path)
    assert incident.incident_id == "inc_INC-001"


def test_incident_detected_at_is_timezone_aware() -> None:
    incident = load_incident_by_id("INC-001")
    assert incident.detected_at.tzinfo is not None


# --------------------------------------------------------------------------- #
# raw.shipment_events / raw.shipment_ingest_log - P1.4 (INC-003)
# --------------------------------------------------------------------------- #
def _query(warehouse_db_path: Path, sql: str) -> list[tuple[object, ...]]:
    con = duckdb.connect(str(warehouse_db_path), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_shipment_events_has_exactly_four_columns_and_no_carrier_code(
    warehouse_db_path: Path,
) -> None:
    rows = _query(
        warehouse_db_path,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'raw' AND table_name = 'shipment_events' ORDER BY ordinal_position",
    )
    assert [r[0] for r in rows] == ["event_id", "order_id", "event_ts", "event_type"]


def test_shipment_events_stop_at_the_last_successful_write(warehouse_db_path: Path) -> None:
    ((count, last),) = _query(
        warehouse_db_path, "SELECT count(*), max(event_ts) FROM raw.shipment_events"
    )
    assert count == 12
    assert str(last) == "2026-09-10 13:50:00"


def test_ingest_log_attempts_continue_every_ten_minutes_but_fail_from_1400(
    warehouse_db_path: Path,
) -> None:
    rows = _query(
        warehouse_db_path,
        "SELECT status, count(*), min(attempted_at), max(attempted_at), max(error_message) "
        "FROM raw.shipment_ingest_log GROUP BY status ORDER BY status",
    )
    by_status = {r[0]: r for r in rows}
    assert by_status["ok"][1] == 12
    assert str(by_status["ok"][3]) == "2026-09-10 13:50:00"
    assert by_status["failed"][1] == 13
    assert str(by_status["failed"][2]) == "2026-09-10 14:00:00"
    assert str(by_status["failed"][3]) == "2026-09-10 16:00:00"
    assert "carrier_code" in str(by_status["failed"][4])
    assert by_status["ok"][4] is None

    gaps = _query(
        warehouse_db_path,
        "SELECT DISTINCT date_diff('minute', lag(attempted_at) OVER (ORDER BY attempted_at), "
        "attempted_at) FROM raw.shipment_ingest_log",
    )
    assert {g[0] for g in gaps} == {None, 10}


def test_inc001_and_inc002_data_is_untouched_by_the_additive_tables(
    warehouse_db_path: Path,
) -> None:
    assert _query(warehouse_db_path, "SELECT count(*) FROM raw.orders") == [(630,)]
    assert _query(warehouse_db_path, "SELECT count(*) FROM analytics.revenue_daily") == [(14,)]
    assert _query(warehouse_db_path, "SELECT count(*) FROM analytics.model_refresh_log") == [(8,)]
