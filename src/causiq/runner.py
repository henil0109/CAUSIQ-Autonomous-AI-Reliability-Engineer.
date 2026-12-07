"""The CLI-facing runner - the thin operator layer around `Investigator` (P0.7).

Maturity: hardened.

This module owns exactly four things: choosing a `ModelClient` (fake for
`--dry-run`, the real Anthropic adapter otherwise), assembling the same tool
registry and agent identity every investigation uses, invoking the *existing*
`Investigator` with the *existing* `Budget`/`Settings` abstractions, and
persisting the result. It does not decide authorization, does not touch
DuckDB, and does not read or write the evidence ledger - `Investigator`
already owns all of that, and this module is not permitted to duplicate or
bypass it (the same boundary P0.6's own module docstring states, restated
here because a runner is exactly the kind of layer that accretes shortcuts).

**AC-9 and the persistence boundary.** `InvestigationRun` (P0.3) already
carries the run's full evidence (`ledger.snapshot()`, threaded through
unchanged since P0.6) alongside its terminal state, budget usage, and
analysis - so "persist a partial ledger" does not require a new domain model
or a new field, only somewhere to write the record that already exists. This
module writes two files per run, both under `Settings`-configured
directories:

* `{audit_dir}/{run_id}.jsonl` - the append-only audit journal
  (`causiq.audit.JsonlAuditSink`, unchanged from P0.2/P0.4), flushed after
  every entry, so it survives a crash mid-run.
* `{runs_dir}/{run_id}.json` - the terminal `InvestigationRun` record,
  written once, after `Investigator.investigate()` returns. Because
  `investigate()` always returns (never raises) for every bounded outcome -
  `COMPLETED`, `INCONCLUSIVE`, `BUDGET_EXCEEDED`, or `FAILED` - this single
  write path persists the partial ledger for *every* terminal state alike,
  including a budget-exceeded run: no special-casing is needed because
  `InvestigationRun.evidence` already contains whatever was collected before
  the budget stopped the loop.

**Known limitation, stated plainly.** This is deliberately not a database or
a write-ahead log: if the process is killed between `investigate()` returning
and the result-file write completing, the audit journal (already flushed
incrementally throughout the run) survives, but the single-file result
record does not. That is an acceptable Phase 0 boundary - the journal alone
is sufficient to reconstruct what happened (invariant I7) - and is exactly
the kind of gap a real persistence layer would close in a later phase, not
something P0.7 needs to solve.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from causiq.agents import Investigator
from causiq.audit import JsonlAuditSink
from causiq.authz import AgentIdentity, Permission
from causiq.clock import Clock, SystemClock
from causiq.config import Settings, load_settings
from causiq.domain import (
    AgentRole,
    Analysis,
    AnalysisOutcome,
    Claim,
    Confidence,
    Incident,
    InvestigationRun,
)
from causiq.errors import ConfigurationError
from causiq.evidence_substrate import (
    DEFAULT_WAREHOUSE_PATH,
    build_warehouse_db,
    load_incident_by_id,
)
from causiq.ids import EvidenceId, IdGenerator, RunId, Uuid4IdGenerator
from causiq.llm.anthropic_client import AnthropicModelClient
from causiq.llm.fake_client import FakeModelClient, ScriptEntry
from causiq.llm.ports import (
    ConversationMessage,
    ModelClient,
    ModelTurn,
    ToolCallBlock,
    ToolResultBlock,
)
from causiq.tools import ToolRegistry
from causiq.tools.airflow import AirflowDagRunsTool
from causiq.tools.dbt import DbtRunResultsTool
from causiq.tools.deployments import DeploymentsTool
from causiq.tools.dq import DqCheckResultsTool
from causiq.tools.git import GitCommitsTool
from causiq.tools.warehouse import QueryWarehouseTool

#: The identity every CLI-driven investigation runs under. One fixed identity
#: is sufficient for Phase 0 (a single agent, a single read permission); a
#: multi-identity operator surface is out of scope until there is more than
#: one tool or one caller to distinguish (P1+).
_AGENT_ID = "agent_investigator_0"

#: The complete permission set of that identity: read-only access to the
#: warehouse and to every artifact-evidence source (Airflow, dbt, data
#: quality). `WAREHOUSE_WRITE` is deliberately absent - no registered tool is
#: mutating, and a write grant needs both an identity grant and human approval
#: (invariant I4). P1.1 added the artifact tools but this grant was not widened
#: with them, so the CLI's agent was denied every one of them (P1.3.1).
_AGENT_PERMISSIONS = frozenset({Permission.WAREHOUSE_READ, Permission.ARTIFACTS_READ})


class _PreGeneratedIdGenerator:
    """Yields exactly one, already-chosen run id.

    `Investigator.investigate()` mints its own run id internally
    (`self._id_generator.new_run_id()`), which the runner needs to know
    *before* that call so it can name the audit-journal path. Rather than
    have the runner guess a run id and hope, or have `Investigator` accept a
    pre-chosen id (widening its contract for a CLI-only concern), the runner
    generates the real id itself via `Uuid4IdGenerator` and hands the
    `Investigator` a trivial generator that just returns it - `IdGenerator`
    is a port precisely so a caller can supply the implementation its own
    context needs (ADR-0004).
    """

    def __init__(self, run_id: RunId) -> None:
        self._run_id = run_id

    def new_run_id(self) -> RunId:
        return self._run_id


@dataclass(frozen=True)
class RunArtifacts:
    """Where one investigation's durable records were written, plus the
    result itself. Not a domain type - purely a CLI-layer return value."""

    run: InvestigationRun
    audit_path: Path
    result_path: Path


def _evidence_ids_in(history: tuple[ConversationMessage, ...]) -> list[EvidenceId]:
    """Every evidence id the conversation actually contains, in collection
    order - read back from real tool results, never assumed. The same
    pattern `tests/integration/test_inc001_agent_investigation.py` uses,
    because the dry-run demo must earn its citations exactly as any other
    scripted investigation does (Engineering Contract, P0.6 9)."""
    ids: list[EvidenceId] = []
    for message in history:
        for block in message.content:
            if isinstance(block, ToolResultBlock) and "evidence_id:" in block.content:
                line = next(
                    ln for ln in block.content.splitlines() if ln.startswith("evidence_id:")
                )
                ids.append(EvidenceId(line.split(":", 1)[1].strip()))
    return ids


def _inc001_final_turn(history: tuple[ConversationMessage, ...]) -> ModelTurn:
    """The scripted dry-run's conclusion, built from whichever evidence ids
    the earlier scripted tool calls actually produced - never a hardcoded
    `ev_001` (Engineering Contract, P0.6 9)."""
    ids = _evidence_ids_in(history)
    return ModelTurn(
        analysis=Analysis(
            outcome=AnalysisOutcome.COMPLETED,
            summary=(
                "Revenue under-reported on 2026-09-07 because a new upstream order "
                "status is excluded by the revenue_daily filter."
            ),
            root_cause=(
                "analytics.revenue_daily aggregates only status = 'COMPLETED'. On "
                "2026-09-07 most orders were classified PENDING_CAPTURE instead, "
                "while total order volume was unaffected, so the aggregate silently "
                "excludes real revenue."
            ),
            claims=tuple(
                Claim(statement=statement, citations=(evidence_id,))
                for statement, evidence_id in zip(
                    (
                        "Order volume on 2026-09-07 matched prior days, not data loss.",
                        "PENDING_CAPTURE appeared only on 2026-09-07, displacing COMPLETED.",
                        "Reported revenue dropped sharply on the incident date.",
                    ),
                    ids,
                    strict=True,
                )
            ),
            confidence=Confidence.HIGH,
        )
    )


def _inc001_script() -> list[ScriptEntry]:
    """A deterministic, offline script that drives the *real* INC-001 stack -
    real DuckDB, real `ToolExecutor`/AuthZ, real citation validation - with
    only the model faked. Mirrors the queries a Phase 1 human investigator
    would run first; see `tests/integration/test_inc001_agent_investigation.py`
    for the same pattern under test.

    Deliberately INC-001-shaped rather than incident-generic: every incident
    has its own script, selected by id in `_DRY_RUN_SCRIPTS`. A script is
    never reused for a different incident - that would report one incident's
    root cause against another's evidence.
    """
    return [
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_1",
                    tool_name="query_warehouse",
                    arguments={
                        "sql": (
                            "SELECT CAST(order_ts AS DATE) AS order_date, count(*) AS n, "
                            "sum(amount_usd) AS gross FROM raw.orders GROUP BY 1 ORDER BY 1"
                        ),
                        "reason": "Confirm whether upstream order volume dropped that day.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_2",
                    tool_name="query_warehouse",
                    arguments={
                        "sql": (
                            "SELECT CAST(order_ts AS DATE) AS order_date, status, "
                            "count(*) AS n FROM raw.orders GROUP BY 1, 2 ORDER BY 1, 2"
                        ),
                        "reason": "Check whether the status mix changed around that date.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_3",
                    tool_name="query_warehouse",
                    arguments={
                        "sql": "SELECT * FROM analytics.revenue_daily ORDER BY order_date",
                        "reason": "Read the reported daily revenue trend directly.",
                    },
                ),
            )
        ),
        _inc001_final_turn,
    ]


def _inc002_final_turn(history: tuple[ConversationMessage, ...]) -> ModelTurn:
    """INC-002's scripted conclusion, citing the four evidence ids the earlier
    scripted tool calls actually produced - read back from the conversation,
    never hardcoded (Engineering Contract, P0.6 9)."""
    ids = _evidence_ids_in(history)
    return ModelTurn(
        analysis=Analysis(
            outcome=AnalysisOutcome.COMPLETED,
            summary=(
                "analytics.revenue_daily was not refreshed for 2026-09-05 because the "
                "upstream Airflow load task failed, which caused the dependent dbt "
                "model run to error - caught the next check cycle by the "
                "revenue_daily_freshness data-quality check."
            ),
            root_cause=(
                "The daily_revenue_pipeline DAG's load_orders task failed on "
                "2026-09-05, running far past its normal duration before failing. The "
                "dependent dbt model daily_revenue_pipeline, scheduled independently, "
                "errored quickly the same morning. As a result no successful refresh "
                "was recorded for that date, and the revenue_daily_freshness check "
                "failed once its measured staleness exceeded the threshold."
            ),
            claims=tuple(
                Claim(statement=statement, citations=(evidence_id,))
                for statement, evidence_id in zip(
                    (
                        "The revenue_daily_freshness check failed on 2026-09-05 with "
                        "measured staleness far exceeding its threshold.",
                        "analytics.model_refresh_log has no successful refresh recorded "
                        "for daily_revenue_pipeline on 2026-09-05.",
                        "The dbt daily_revenue_pipeline model run on 2026-09-05 errored "
                        "after only 2 seconds, far short of its normal runtime.",
                        "The Airflow load_orders task for daily_revenue_pipeline failed "
                        "on 2026-09-05 after running roughly 4x longer than normal.",
                    ),
                    ids,
                    strict=True,
                )
            ),
            confidence=Confidence.HIGH,
        )
    )


def _inc002_script() -> list[ScriptEntry]:
    """A deterministic, offline script for INC-002 (a freshness failure) that
    drives the real stack through all four independent evidence sources, in
    the order a human investigator would: the data-quality check that raised
    the incident, the warehouse's own refresh log, the dbt run, and the
    upstream Airflow DAG. Same pattern, under test, as
    `tests/integration/test_inc002_agent_investigation.py`."""
    return [
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_1",
                    tool_name="query_dq_check_results",
                    arguments={
                        "check_name": "revenue_daily_freshness",
                        "reason": "The incident was detected via this check - see its history.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_2",
                    tool_name="query_warehouse",
                    arguments={
                        "sql": (
                            "SELECT * FROM analytics.model_refresh_log "
                            "WHERE model_name = 'daily_revenue_pipeline' "
                            "ORDER BY order_date"
                        ),
                        "reason": "Confirm whether the table actually missed a refresh.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_3",
                    tool_name="query_dbt_run_results",
                    arguments={
                        "unique_id": "model.revenue_analytics.daily_revenue_pipeline",
                        "reason": "Check whether the transformation itself failed.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_4",
                    tool_name="query_airflow_runs",
                    arguments={
                        "dag_id": "daily_revenue_pipeline",
                        "reason": "Check whether an upstream task failed that day.",
                    },
                ),
            )
        ),
        _inc002_final_turn,
    ]


def _inc003_final_turn(history: tuple[ConversationMessage, ...]) -> ModelTurn:
    """INC-003's scripted conclusion, citing the four evidence ids the earlier
    scripted tool calls actually produced - read back from the conversation,
    never hardcoded (Engineering Contract, P0.6 9).

    Ids, in call order: [0] the ingest-log summary, [1] the table's columns,
    [2] the production deployments, [3] the shipment-writer commits. The
    analysis states what those four records show and, in `limitations`, what
    they do not: no evidence says whether or why migration 0042 was applied,
    and none records which service owns the table."""
    ids = _evidence_ids_in(history)
    claims = (
        (
            "Every write attempt from 14:00 on 2026-09-10 failed with a Binder Error "
            "naming a carrier_code column missing from shipment_events; the last "
            "success was at 13:50. Attempts continued every 10 minutes (12 ok, 13 "
            "failed), so attempt volume did not change.",
            (ids[0],),
        ),
        (
            "raw.shipment_events has the columns event_id, order_id, event_ts and "
            "event_type - there is no carrier_code column.",
            (ids[1],),
        ),
        (
            "Production deployment dep_sw_20260910 of shipment-writer v3.8.0 "
            "(commit 9f2c41e7a85d3b06c9f1e27d4a83b5c06e19d7f2) finished successfully "
            "at 13:58, after the last successful write (13:50) and before the first "
            "failed one (14:00).",
            (ids[0], ids[2]),
        ),
        (
            "That deployed commit is 'Write carrier_code on shipment events': it "
            "modifies src/shipment_writer/events.py and adds "
            "migrations/0042_add_shipment_carrier_code.sql.",
            (ids[2], ids[3]),
        ),
        (
            "The only other production deployment near the onset, checkout-web "
            "v8.2.0 (dep_cw_20260910), started at 14:01 - after the first failure - "
            "and has status failed, so it did not go live.",
            (ids[0], ids[2]),
        ),
        (
            "The latest shipment-writer commit, 'docs: update on-call runbook' "
            "(3c8e5a07f19d42b6c8e0a3f7d51b9e24a6c07f13), was committed at 14:22 "
            "after the onset and is not the deployed commit.",
            (ids[2], ids[3]),
        ),
    )
    return ModelTurn(
        analysis=Analysis(
            outcome=AnalysisOutcome.COMPLETED,
            summary=(
                "Writes to raw.shipment_events began failing at 14:00 on 2026-09-10, "
                "shortly after a production deployment of shipment-writer whose commit "
                "writes a carrier_code column that the table does not have."
            ),
            root_cause=(
                "Production deployment dep_sw_20260910 (shipment-writer v3.8.0, commit "
                "9f2c41e7a85d3b06c9f1e27d4a83b5c06e19d7f2, finished 13:58) shipped a "
                "change whose subject is 'Write carrier_code on shipment events'. "
                "raw.shipment_events has no carrier_code column, and every write "
                "attempt since 14:00 failed with an error naming that column."
            ),
            claims=tuple(
                Claim(statement=statement, citations=citations) for statement, citations in claims
            ),
            confidence=Confidence.HIGH,
            limitations=(
                "Nothing in the available evidence shows whether or why migration 0042 "
                "was applied to the warehouse - there is no migration-execution record - "
                "so the reason the column is missing is not established. No record "
                "states that shipment-writer owns raw.shipment_events; that link is "
                "inferred from the commit subject, its changed files and the error "
                "text."
            ),
        )
    )


def _inc003_script() -> list[ScriptEntry]:
    """A deterministic, offline script for INC-003 (a deployment/schema
    incompatibility) that drives the real stack through three independent
    sources, in the order a human investigator would: when and how the writes
    failed, whether the table has the column the error names, what was
    deployed to production around then, and what the deployed commit changed.
    Same pattern, under test, as
    `tests/integration/test_inc003_agent_investigation.py`."""
    return [
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_1",
                    tool_name="query_warehouse",
                    arguments={
                        "sql": (
                            "SELECT status, count(*) AS attempts, "
                            "min(attempted_at) AS first_attempt, "
                            "max(attempted_at) AS last_attempt, "
                            "max(error_message) AS error_message "
                            "FROM raw.shipment_ingest_log GROUP BY status ORDER BY status"
                        ),
                        "reason": "Establish when writes started failing and with what error.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_2",
                    tool_name="query_warehouse",
                    arguments={
                        "sql": (
                            "SELECT column_name, data_type FROM information_schema.columns "
                            "WHERE table_schema = 'raw' AND table_name = 'shipment_events' "
                            "ORDER BY ordinal_position"
                        ),
                        "reason": "Check whether the table has the column the error names.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_3",
                    tool_name="query_deployments",
                    arguments={
                        "environment": "production",
                        "reason": "See what was deployed to production around the onset.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_4",
                    tool_name="query_git_commits",
                    arguments={
                        "repository": "shipment-writer",
                        "reason": "See what the deployed commit changed.",
                    },
                ),
            )
        ),
        _inc003_final_turn,
    ]


def _inc004_final_turn(history: tuple[ConversationMessage, ...]) -> ModelTurn:
    """INC-004's scripted conclusion, citing the five evidence ids the earlier
    scripted tool calls actually produced - read back from the conversation,
    never hardcoded (Engineering Contract, P0.6 9).

    Ids, in call order: [0] summary vs raw by business date, [1] the raw layer
    and its tax-line multiplicity, [2] the model's dbt runs, [3] the production
    deployments, [4] the analytics-models commits. The analysis keeps four
    distinctions apart: a successful run is not a correct result; a business
    date is not the time its row was materialized; a fan-out pattern shown by
    the warehouse is not the SQL that produced it; and a changed file is not
    proof of what changed in it. Git carries no diff, so `limitations` says
    the exact SQL change is not available and confidence is MEDIUM."""
    ids = _evidence_ids_in(history)
    claims = (
        (
            "analytics.invoice_summary_daily matches the raw invoice totals exactly for "
            "business dates 2026-08-29 to 2026-09-02, and overstates them for "
            "2026-09-03 to 2026-09-06 (by 554.25, 519.25, 536.75 and 554.25 USD); "
            "its invoice_count is 27 against 20 raw invoices on each of those days.",
            (ids[0],),
        ),
        (
            "The first incorrect partition is business date 2026-09-03, whose row has "
            "loaded_at 2026-09-04 03:01 - the business date is not the time it was "
            "materialized. The last correct partition (2026-09-02) was loaded at "
            "2026-09-03 03:01.",
            (ids[0],),
        ),
        (
            "The raw layer did not change: raw.invoices has 20 invoices on every date "
            "with no break in totals, and 7 of 20 invoices carry two tax lines on "
            "every date, including the dates that reconcile correctly.",
            (ids[1],),
        ),
        (
            "Each incorrect day's overstatement equals the sum of invoice amount x "
            "(tax lines - 1) over that day's invoices, and the invoice_count excess "
            "equals the number of extra tax lines (7) - the signature of a join "
            "fan-out against the one-to-many raw.invoice_tax_lines.",
            (ids[0], ids[1]),
        ),
        (
            "Every dbt run of model.revenue_analytics.invoice_summary_daily "
            "succeeded, including the runs that produced the incorrect partitions: "
            "successful execution does not establish a correct result, and no run "
            "failed or was skipped.",
            (ids[2],),
        ),
        (
            "Production deployment dep_am_20260903 of analytics-models v2.15.0 (commit "
            "4b9e27c0a1d85f36e7b2c90d4a1f68e3b5c7a920) finished at 2026-09-03 10:46. "
            "The 2026-09-03 03:00 dbt run predates it; the 2026-09-04 03:00 run is the "
            "first after it, and it materialized the 2026-09-03 partition.",
            (ids[2], ids[3]),
        ),
        (
            "That deployed commit, 'Add tax jurisdiction breakdown to invoice "
            "summary', changed models/invoice_summary_daily.sql and models/schema.yml. "
            "It was authored on 2026-09-02, a day before it was deployed.",
            (ids[3], ids[4]),
        ),
        (
            "The earlier analytics-models deployment (dep_am_20260901, a date-spine "
            "macro refactor) is not implicated: the partitions materialized after it "
            "reconcile exactly. The billing-api deployment (dep_ba_20260903, 08:14) "
            "cannot be separated from the analytics-models deployment by timing "
            "alone, but the raw invoice layer is unchanged. The latest "
            "analytics-models commit, a docs change, was never deployed.",
            (ids[0], ids[1], ids[3], ids[4]),
        ),
    )
    return ModelTurn(
        analysis=Analysis(
            outcome=AnalysisOutcome.COMPLETED,
            summary=(
                "From business date 2026-09-03, analytics.invoice_summary_daily "
                "overstates billed totals and invoice counts although every dbt run "
                "succeeded and the raw invoices are unchanged."
            ),
            root_cause=(
                "Most likely a join fan-out introduced in the model's SQL by the commit "
                "deployed as dep_am_20260903 (analytics-models v2.15.0, finished "
                "2026-09-03 10:46). The overstatement equals invoice amount x (tax lines "
                "- 1) for each invoice, which a one-to-many join to raw.invoice_tax_lines "
                "would produce; it begins with the first dbt run after that deployment "
                "(2026-09-04 03:00, materializing business date 2026-09-03). The model "
                "ran successfully, so the defect is in its logic, not its execution."
            ),
            claims=tuple(
                Claim(statement=statement, citations=citations) for statement, citations in claims
            ),
            confidence=Confidence.MEDIUM,
            limitations=(
                "The exact SQL change is not directly available: git evidence lists the "
                "files a commit changed but not its diff, so the join fan-out is inferred "
                "from the warehouse data and the commit's changed model path, not read "
                "from the code. That models/invoice_summary_daily.sql is the file behind "
                "the dbt model is a naming-convention inference. The dbt run records do "
                "not state which commit a run executed, so that the 2026-09-04 run used "
                "the deployed code is inferred from timing; the billing-api deployment "
                "shares that timing and is excluded only because the raw layer is "
                "unchanged. No reconciliation or data-quality check record exists in the "
                "evidence, and nothing shows why the change was made."
            ),
        )
    )


def _inc004_script() -> list[ScriptEntry]:
    """A deterministic, offline script for INC-004 (a silent transformation
    regression) that drives the real stack through four independent sources,
    in the order a human investigator would: where the summary and the raw data
    diverge, whether the raw layer changed and what could explain the excess,
    whether the model's runs failed, what was deployed, and what the deployed
    commit changed. Same pattern, under test, as
    `tests/integration/test_inc004_agent_investigation.py`."""
    return [
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_1",
                    tool_name="query_warehouse",
                    arguments={
                        "sql": (
                            "SELECT s.invoice_date, s.invoice_count, "
                            "r.invoice_count AS raw_invoice_count, s.total_billed_usd, "
                            "r.raw_total_usd, s.total_billed_usd - r.raw_total_usd AS excess_usd, "
                            "s.loaded_at "
                            "FROM analytics.invoice_summary_daily AS s "
                            "JOIN (SELECT invoice_date, count(*) AS invoice_count, "
                            "sum(amount_usd) AS raw_total_usd FROM raw.invoices "
                            "GROUP BY invoice_date) AS r ON r.invoice_date = s.invoice_date "
                            "ORDER BY s.invoice_date"
                        ),
                        "reason": "Find where the summary and the raw invoices diverge.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_2",
                    tool_name="query_warehouse",
                    arguments={
                        "sql": (
                            "SELECT i.invoice_date, count(*) AS invoices, "
                            "sum(i.amount_usd) AS raw_total_usd, "
                            "sum(CASE WHEN n.tax_lines > 1 THEN 1 ELSE 0 END) "
                            "AS multi_line_invoices, "
                            "sum(i.amount_usd * (n.tax_lines - 1)) AS fanout_excess_usd "
                            "FROM raw.invoices AS i "
                            "JOIN (SELECT invoice_id, count(*) AS tax_lines "
                            "FROM raw.invoice_tax_lines GROUP BY invoice_id) AS n "
                            "ON n.invoice_id = i.invoice_id "
                            "GROUP BY i.invoice_date ORDER BY i.invoice_date"
                        ),
                        "reason": (
                            "Check whether the raw layer changed, and whether tax-line "
                            "multiplicity could explain the excess."
                        ),
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_3",
                    tool_name="query_dbt_run_results",
                    arguments={
                        "unique_id": "model.revenue_analytics.invoice_summary_daily",
                        "reason": "Did the model's scheduled runs fail or skip?",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_4",
                    tool_name="query_deployments",
                    arguments={
                        "environment": "production",
                        "reason": "See what was deployed to production before the first bad run.",
                    },
                ),
            )
        ),
        ModelTurn(
            tool_calls=(
                ToolCallBlock(
                    call_id="toolu_5",
                    tool_name="query_git_commits",
                    arguments={
                        "repository": "analytics-models",
                        "reason": "See what the deployed commit changed.",
                    },
                ),
            )
        ),
        _inc004_final_turn,
    ]


#: Incident id (the bare fixture id, e.g. `INC-001`) -> a factory for that
#: incident's deterministic dry-run script. A factory, not a shared list,
#: because `FakeModelClient` consumes its script in place. An incident absent
#: from this table has no dry-run support and fails closed
#: (`build_model_client`) - there is intentionally no default entry.
_DRY_RUN_SCRIPTS: dict[str, Callable[[], list[ScriptEntry]]] = {
    "INC-001": _inc001_script,
    "INC-002": _inc002_script,
    "INC-003": _inc003_script,
    "INC-004": _inc004_script,
}


def build_model_client(*, dry_run: bool, settings: Settings, incident_id: str) -> ModelClient:
    """The one place `--dry-run` and live mode diverge. Everything else - the
    registry, the identity, the budget, the audit sink - is identical.

    A dry run needs a script written for *this* incident. An incident without
    one raises `ConfigurationError` rather than borrowing another incident's
    script: a COMPLETED run reporting an unrelated root cause is exactly the
    unsupported claim this system exists to prevent. Live mode is
    incident-agnostic and ignores `incident_id`.
    """
    if dry_run:
        script_factory = _DRY_RUN_SCRIPTS.get(incident_id)
        if script_factory is None:
            raise ConfigurationError(
                f"no deterministic dry-run script for incident {incident_id!r}",
                supported=", ".join(sorted(_DRY_RUN_SCRIPTS)),
            )
        return FakeModelClient(script_factory())
    return AnthropicModelClient.from_settings(settings)


def build_registry(*, warehouse_path: Path = DEFAULT_WAREHOUSE_PATH) -> ToolRegistry:
    """The real tool registry: `query_warehouse` plus every registered
    artifact-evidence tool (P1.1 adds `query_airflow_runs`, P1.2 adds
    `query_dbt_run_results`, P1.3 adds `query_dq_check_results`, P1.4 adds
    `query_git_commits` and `query_deployments`).

    Building the warehouse file on first use (rather than requiring a
    separate manual step) is what lets a fresh clone reach a working
    `--dry-run` in one command - `build_warehouse_db` is the same,
    already-reviewed function `scripts/seed_warehouse.py` calls; this is not
    a new way of writing to the warehouse, only a convenience call to the
    existing one (`causiq.evidence_substrate` remains the only module that
    opens the file read-write). `AirflowDagRunsTool`/`DbtRunResultsTool`/
    `DqCheckResultsTool`/`GitCommitsTool`/`DeploymentsTool` need no equivalent
    bootstrap step - each fixture is a static, already-committed file (P1
    architecture plan §9), so each tool is simply constructed and registered.
    """
    if not warehouse_path.exists():
        build_warehouse_db(warehouse_path)
    registry = ToolRegistry()
    registry.register(QueryWarehouseTool(warehouse_path))
    registry.register(AirflowDagRunsTool())
    registry.register(DbtRunResultsTool())
    registry.register(DqCheckResultsTool())
    registry.register(GitCommitsTool())
    registry.register(DeploymentsTool())
    return registry


def _load_incident(incident_id: str) -> Incident:
    """Raises `FileNotFoundError` for an unknown incident id - allowed to
    propagate to the CLI layer, which turns it into a clean usage error
    rather than a traceback (this is an operator mistake, not a bug)."""
    return load_incident_by_id(incident_id)


def run_investigation(
    incident_id: str,
    *,
    dry_run: bool,
    settings: Settings | None = None,
    id_generator: IdGenerator | None = None,
    clock: Clock | None = None,
    warehouse_path: Path | None = None,
) -> RunArtifacts:
    """Investigate `incident_id` and persist the result.

    Raises `FileNotFoundError` for an unknown incident and
    `causiq.errors.ConfigurationError` for a live invocation with no
    `ANTHROPIC_API_KEY`, or a `--dry-run` for an incident that has no
    deterministic script - all before any tool registry or warehouse file is
    touched, so a misconfigured invocation fails before doing any work.

    `id_generator`/`clock`/`warehouse_path` are test seams only (so a test
    can inject `FixedIdGenerator`/`FrozenClock`/an isolated temp warehouse -
    e.g. for the real-agent determinism proof in
    `tests/integration/test_real_agent_determinism.py`); the CLI itself never
    passes them, and production use always gets `Uuid4IdGenerator`,
    `SystemClock`, and the shared `DEFAULT_WAREHOUSE_PATH`.
    """
    settings = settings if settings is not None else load_settings()
    incident = _load_incident(incident_id)
    model = build_model_client(dry_run=dry_run, settings=settings, incident_id=incident_id)
    registry = (
        build_registry(warehouse_path=warehouse_path)
        if warehouse_path is not None
        else build_registry()
    )
    identity = AgentIdentity(
        agent_id=_AGENT_ID,
        role=AgentRole.INVESTIGATOR,
        permissions=_AGENT_PERMISSIONS,
    )

    run_id_source = id_generator if id_generator is not None else Uuid4IdGenerator()
    run_id = run_id_source.new_run_id()
    run_clock = clock if clock is not None else SystemClock()

    investigator = Investigator(
        model=model,
        registry=registry,
        identity=identity,
        id_generator=_PreGeneratedIdGenerator(run_id),
        clock=run_clock,
    )

    settings.audit_dir.mkdir(parents=True, exist_ok=True)
    settings.runs_dir.mkdir(parents=True, exist_ok=True)
    audit_path = settings.audit_dir / f"{run_id}.jsonl"
    result_path = settings.runs_dir / f"{run_id}.json"

    with JsonlAuditSink(audit_path) as sink:
        run = investigator.investigate(incident, budget=settings.default_budget(), audit_sink=sink)

    # Written unconditionally, regardless of terminal state - a
    # BUDGET_EXCEEDED or FAILED run's partial evidence is exactly as real as
    # a COMPLETED one's, and AC-9 requires it survive the process (see the
    # module docstring's persistence boundary).
    result_path.write_text(run.model_dump_json(indent=2) + "\n", encoding="utf-8")

    return RunArtifacts(run=run, audit_path=audit_path, result_path=result_path)


__all__: Sequence[str] = (
    "RunArtifacts",
    "build_model_client",
    "build_registry",
    "run_investigation",
)
