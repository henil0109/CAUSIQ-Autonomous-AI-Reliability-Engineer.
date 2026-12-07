"""INC-004, end to end, through the real bounded agent (P1.6).

A real `Investigator` driving a real `ToolExecutor` / `ToolRegistry` /
`AuthZ` / `EvidenceLedger` stack and the real tools - `query_warehouse` (twice),
`query_dbt_run_results`, `query_deployments`, `query_git_commits` - against real
fixtures, with only the *model* replaced by the shipped, deterministic
`FakeModelClient` script (`runner._DRY_RUN_SCRIPTS["INC-004"]`). No evidence id
is ever hardcoded: the final turn reads them out of the conversation history.

Also holds the cross-source fixture checks. The warehouse, dbt, Git and
deployment fixtures are authored independently - nothing in the code makes them
agree - so these tests are what keep them describing one coherent scenario,
and what check each fact the analysis states against the evidence itself.

The scenario timeline these tests pin down (UTC):

    09-02 03:01  business date 08-29..09-01 already loaded; 09-02 is the last
                 correct partition, materialized 09-03 03:01
    09-03 03:00  dbt run (PRE-deployment); builds business date 09-02
    09-03 10:41-10:46  analytics-models v2.15.0 deployed to production
    09-04 03:00  dbt run (first POST-deployment run); builds business date 09-03
    09-04 03:01  business date 09-03 materialized - the first incorrect partition
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest

from causiq.agents import Investigator
from causiq.audit import InMemoryAuditSink
from causiq.authz import AgentIdentity, Permission
from causiq.clock import FrozenClock
from causiq.dbt_substrate import load_dbt_fixture
from causiq.deployment_substrate import load_deployment_fixture
from causiq.domain import (
    AgentRole,
    Analysis,
    AnalysisOutcome,
    AuditEventType,
    Budget,
    Claim,
    Confidence,
    EvidenceSource,
    InvestigationRun,
    RunState,
)
from causiq.evidence_substrate import DEFAULT_INCIDENT_DIR, load_incident_by_id
from causiq.git_substrate import load_git_fixture
from causiq.ids import EvidenceId, FixedIdGenerator
from causiq.llm.fake_client import FakeModelClient
from causiq.llm.ports import ModelTurn, ToolCallBlock
from causiq.runner import _DRY_RUN_SCRIPTS, build_registry
from causiq.tools import ToolRegistry

pytestmark = pytest.mark.integration

_MODEL = "model.revenue_analytics.invoice_summary_daily"
_DEPLOYED_COMMIT = "4b9e27c0a1d85f36e7b2c90d4a1f68e3b5c7a920"
_FIRST_BAD_DATE = "2026-09-03"
_BUDGET = Budget(max_turns=10, max_tool_calls=10, max_total_tokens=1_000_000, deadline_seconds=120)


def _identity(*permissions: Permission) -> AgentIdentity:
    return AgentIdentity(
        agent_id="agent_investigator_0",
        role=AgentRole.INVESTIGATOR,
        permissions=frozenset(permissions),
    )


def _agent(registry: ToolRegistry, model: FakeModelClient, identity: AgentIdentity) -> Investigator:
    return Investigator(
        model=model,
        registry=registry,
        identity=identity,
        id_generator=FixedIdGenerator(),
        clock=FrozenClock(),
        system_prompt="test investigator - see this file",
    )


def _shipped_model() -> FakeModelClient:
    return FakeModelClient(_DRY_RUN_SCRIPTS["INC-004"]())


def _run(warehouse_db_path: Path) -> InvestigationRun:
    return _agent(
        build_registry(warehouse_path=warehouse_db_path),
        _shipped_model(),
        _identity(Permission.WAREHOUSE_READ, Permission.ARTIFACTS_READ),
    ).investigate(load_incident_by_id("INC-004"), budget=_BUDGET, audit_sink=InMemoryAuditSink())


def _contents(run: InvestigationRun) -> tuple[dict[str, Any], ...]:
    return tuple(json.loads(e.content) for e in run.evidence)


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _naive(text: str) -> datetime:
    """A warehouse TIMESTAMP, rendered by the tool as e.g. `2026-09-04 03:01:00`."""
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# --------------------------------------------------------------------------- #
# The investigation, through the real stack
# --------------------------------------------------------------------------- #
def test_inc004_completes_end_to_end_through_the_real_stack(warehouse_db_path: Path) -> None:
    sink = InMemoryAuditSink()
    run = _agent(
        build_registry(warehouse_path=warehouse_db_path),
        _shipped_model(),
        _identity(Permission.WAREHOUSE_READ, Permission.ARTIFACTS_READ),
    ).investigate(load_incident_by_id("INC-004"), budget=_BUDGET, audit_sink=sink)

    assert run.state is RunState.COMPLETED
    assert len(run.evidence) == 5
    for evidence in run.evidence:
        assert evidence.verify()
        assert evidence.agent_id == "agent_investigator_0"

    # Four independent sources, five records.
    assert [e.source for e in run.evidence] == [
        EvidenceSource.WAREHOUSE,
        EvidenceSource.WAREHOUSE,
        EvidenceSource.DBT,
        EvidenceSource.DEPLOYMENT,
        EvidenceSource.GIT,
    ]

    assert run.analysis is not None
    cited = run.analysis.cited_evidence()
    assert cited == run.evidence_ids(), "every collected record is cited, and every citation real"
    assert all(claim.citations for claim in run.analysis.claims)

    events = sink.events()
    assert events[0] is AuditEventType.RUN_STARTED
    assert events[-1] is AuditEventType.RUN_ENDED
    assert events.count(AuditEventType.TOOL_AUTHORIZED) == 5
    assert events.count(AuditEventType.EVIDENCE_RECORDED) == 5
    assert AuditEventType.ANALYSIS_VALIDATED in events
    assert AuditEventType.TOOL_DENIED not in events


def test_inc004_run_is_byte_deterministic(warehouse_db_path: Path) -> None:
    assert _run(warehouse_db_path).model_dump_json() == _run(warehouse_db_path).model_dump_json()


# --------------------------------------------------------------------------- #
# Each fact the analysis states, checked against the evidence it cites
# --------------------------------------------------------------------------- #
def test_the_first_incorrect_partition_has_the_right_business_date_and_loaded_at(
    warehouse_db_path: Path,
) -> None:
    summary_vs_raw, *_ = _contents(_run(warehouse_db_path))
    columns = [c["name"] for c in summary_vs_raw["columns"]]
    rows = [dict(zip(columns, row, strict=True)) for row in summary_vs_raw["rows"]]
    assert [r["invoice_date"] for r in rows] == [
        f"2026-{m}"
        for m in ("08-29", "08-30", "08-31", "09-01", "09-02", "09-03", "09-04", "09-05", "09-06")
    ]

    incorrect = [r for r in rows if Decimal(r["excess_usd"]) != 0]
    assert [r["invoice_date"] for r in incorrect] == [
        "2026-09-03",
        "2026-09-04",
        "2026-09-05",
        "2026-09-06",
    ]
    assert all(Decimal(r["excess_usd"]) == 0 for r in rows if r not in incorrect)

    # The business date is not the materialization time: every partition is
    # loaded the morning after its business date, and the first incorrect one
    # (business date 09-03) was loaded on 09-04, not 09-03.
    for r in rows:
        business = datetime.fromisoformat(r["invoice_date"]).replace(tzinfo=UTC)
        assert _naive(r["loaded_at"]) == business + timedelta(days=1, hours=3, minutes=1)
    first_bad = incorrect[0]
    assert first_bad["invoice_date"] == _FIRST_BAD_DATE
    assert _naive(first_bad["loaded_at"]) == datetime(2026, 9, 4, 3, 1, tzinfo=UTC)
    last_good = rows[rows.index(first_bad) - 1]
    assert last_good["invoice_date"] == "2026-09-02"
    assert _naive(last_good["loaded_at"]) == datetime(2026, 9, 3, 3, 1, tzinfo=UTC)


def test_the_raw_invoice_layer_is_stable_across_the_whole_window(warehouse_db_path: Path) -> None:
    _, raw, *_ = _contents(_run(warehouse_db_path))
    columns = [c["name"] for c in raw["columns"]]
    rows = [dict(zip(columns, row, strict=True)) for row in raw["rows"]]

    assert len(rows) == 9
    assert {r["invoices"] for r in rows} == {20}  # upstream volume never changes
    assert {r["multi_line_invoices"] for r in rows} == {7}  # nor does the child-table shape
    # Totals follow the planted three-day cycle with no break at the onset.
    totals = [Decimal(r["raw_total_usd"]) for r in rows]
    assert totals[:3] == totals[3:6] == totals[6:9]


def test_the_overcount_is_exactly_the_tax_line_multiplicity(warehouse_db_path: Path) -> None:
    """Recompute the excess independently of the evidence: a direct read of the
    warehouse, and a different formulation (a plain per-day sum over lines)."""
    summary_vs_raw, raw, *_ = _contents(_run(warehouse_db_path))
    summary_cols = [c["name"] for c in summary_vs_raw["columns"]]
    summary = {row[0]: dict(zip(summary_cols, row, strict=True)) for row in summary_vs_raw["rows"]}

    connection = duckdb.connect(str(warehouse_db_path), read_only=True)
    try:
        independent = {
            str(day): (Decimal(extra_amount), extra_lines)
            for day, extra_amount, extra_lines in connection.execute(
                "SELECT i.invoice_date, sum(i.amount_usd), count(*) "
                "FROM raw.invoice_tax_lines AS t JOIN raw.invoices AS i USING (invoice_id) "
                "WHERE t.jurisdiction <> 'STATE' GROUP BY i.invoice_date"
            ).fetchall()
        }
    finally:
        connection.close()

    for day in ("2026-09-03", "2026-09-04", "2026-09-05", "2026-09-06"):
        extra_amount, extra_lines = independent[day]
        assert Decimal(summary[day]["excess_usd"]) == extra_amount
        assert summary[day]["invoice_count"] - summary[day]["raw_invoice_count"] == extra_lines
    for day in ("2026-08-29", "2026-08-30", "2026-08-31", "2026-09-01", "2026-09-02"):
        assert Decimal(summary[day]["excess_usd"]) == 0

    # ... and it is the same figure the analysis's second query derives.
    raw_cols = [c["name"] for c in raw["columns"]]
    derived = {r[0]: dict(zip(raw_cols, r, strict=True)) for r in raw["rows"]}
    for day in ("2026-09-03", "2026-09-04", "2026-09-05", "2026-09-06"):
        assert Decimal(derived[day]["fanout_excess_usd"]) == Decimal(summary[day]["excess_usd"])


def test_every_dbt_run_succeeded_even_though_the_data_is_wrong(warehouse_db_path: Path) -> None:
    summary_vs_raw, _, dbt, *_ = _contents(_run(warehouse_db_path))
    assert dbt["name"] == "invoice_summary_daily"
    assert {r["status"] for r in dbt["results"]} == {"success"}
    # Not merely "all green": the green runs include the ones that materialized
    # the incorrect partitions (loaded one minute after each run).
    runs = {_ts(r["generated_at"]) for r in dbt["results"]}
    columns = [c["name"] for c in summary_vs_raw["columns"]]
    for row in summary_vs_raw["rows"]:
        record = dict(zip(columns, row, strict=True))
        if Decimal(record["excess_usd"]) != 0:
            assert _naive(record["loaded_at"]) - timedelta(minutes=1) in runs


# --------------------------------------------------------------------------- #
# Cross-source timeline: dbt run times vs the deployment vs the partitions
# --------------------------------------------------------------------------- #
def test_the_sept_3_run_predates_the_deployment_and_the_sept_4_run_follows_it() -> None:
    deployment = next(
        d for d in load_deployment_fixture().deployments if d.deployment_id == "dep_am_20260903"
    )
    model = next(m for m in load_dbt_fixture().models if m.unique_id == _MODEL)
    by_time = {r.generated_at: r for r in model.results}

    sept_3 = by_time[datetime(2026, 9, 3, 3, 0, tzinfo=UTC)]
    sept_4 = by_time[datetime(2026, 9, 4, 3, 0, tzinfo=UTC)]
    assert sept_3.generated_at < deployment.started_at
    assert deployment.finished_at < sept_4.generated_at
    assert deployment.finished_at == datetime(2026, 9, 3, 10, 46, tzinfo=UTC)

    # No run falls inside, or between, the deployment and the first post-deploy
    # run: sept_4 really is the first run after it, and sept_3 the last before.
    between = [
        r for r in model.results if sept_3.generated_at < r.generated_at < sept_4.generated_at
    ]
    assert between == []
    assert all(r.status == "success" for r in model.results)


def test_the_incorrect_partitions_are_exactly_those_materialized_after_the_deployment(
    warehouse_db_path: Path,
) -> None:
    deployment = next(
        d for d in load_deployment_fixture().deployments if d.deployment_id == "dep_am_20260903"
    )
    summary_vs_raw, *_ = _contents(_run(warehouse_db_path))
    columns = [c["name"] for c in summary_vs_raw["columns"]]
    for row in summary_vs_raw["rows"]:
        record = dict(zip(columns, row, strict=True))
        wrong = Decimal(record["excess_usd"]) != 0
        assert wrong == (_naive(record["loaded_at"]) > deployment.finished_at), record


def test_the_deployed_commit_changed_the_models_sql_and_the_decoys_did_not() -> None:
    deployments = {d.deployment_id: d for d in load_deployment_fixture().deployments}
    repos = {r.repository: r for r in load_git_fixture().repositories}
    prod = deployments["dep_am_20260903"]
    earlier = deployments["dep_am_20260901"]
    upstream = deployments["dep_ba_20260903"]

    assert prod.commit_sha == _DEPLOYED_COMMIT
    assert prod.service == "analytics-models" and prod.environment == "production"
    deployed = next(c for c in repos["analytics-models"].commits if c.sha == _DEPLOYED_COMMIT)
    assert "models/invoice_summary_daily.sql" in {f.path for f in deployed.files}
    # Authored a day before it shipped: commit time is not deploy time.
    assert deployed.committed_at.date() < prod.started_at.date()

    # The earlier analytics-models deploy touched a macro, not the model.
    macro = next(c for c in repos["analytics-models"].commits if c.sha == earlier.commit_sha)
    assert {f.path for f in macro.files} == {"macros/date_spine.sql"}
    assert earlier.finished_at < prod.started_at

    # The same-morning upstream deploy cannot be separated by timing alone ...
    assert upstream.finished_at < prod.started_at
    assert upstream.started_at.date() == prod.started_at.date()
    billing = next(c for c in repos["billing-api"].commits if c.sha == upstream.commit_sha)
    assert not any(
        "invoice_summary" in f.path or f.path.startswith("models/") for f in billing.files
    )

    # ... and the newest analytics-models commit landed after the deploy and never shipped.
    newest = repos["analytics-models"].commits[0]
    assert newest.committed_at > prod.finished_at
    assert newest.sha not in {d.commit_sha for d in deployments.values()}


# --------------------------------------------------------------------------- #
# What the analysis claims, and what it is careful not to
# --------------------------------------------------------------------------- #
def test_the_analysis_does_not_claim_to_know_the_exact_sql_change(
    warehouse_db_path: Path,
) -> None:
    analysis = _run(warehouse_db_path).analysis
    assert analysis is not None and analysis.root_cause is not None
    assert analysis.confidence is Confidence.MEDIUM

    assert analysis.root_cause.startswith("Most likely")
    assert "fan-out" in analysis.root_cause
    assert analysis.limitations is not None
    limitations = analysis.limitations.lower()
    assert "exact sql change is not directly available" in limitations
    assert "not its diff" in limitations
    assert "inferred" in limitations

    # No statement presents the SQL itself as known.
    statements = " ".join(
        [analysis.root_cause, analysis.summary, *(c.statement for c in analysis.claims)]
    )
    for sql_keyword in ("left join", "inner join", "select ", "group by"):
        assert sql_keyword not in statements.lower()


def test_the_analysis_separates_success_from_correctness_and_run_time_from_business_date(
    warehouse_db_path: Path,
) -> None:
    analysis = _run(warehouse_db_path).analysis
    assert analysis is not None and analysis.root_cause is not None
    statements = " ".join(c.statement for c in analysis.claims)

    assert "successful execution does not establish a correct result" in statements
    assert "business date is not the time it was materialized" in statements
    assert "2026-09-04 03:00" in analysis.root_cause  # the first post-deployment run
    assert "2026-09-03 03:00 dbt run predates it" in statements
    # The 09-03 03:00 run is never said to have run the new code.
    assert "03:00 run executed" not in statements.lower()


def test_decoys_are_addressed_and_not_named_as_the_cause(warehouse_db_path: Path) -> None:
    run = _run(warehouse_db_path)
    analysis = run.analysis
    assert analysis is not None and analysis.root_cause is not None
    assert "dep_am_20260903" in analysis.root_cause
    for decoy in ("dep_am_20260901", "dep_ba_20260903", "billing-api"):
        assert decoy not in analysis.root_cause, decoy

    decoy_claim = next(c for c in analysis.claims if "dep_ba_20260903" in c.statement)
    assert "dep_am_20260901" in decoy_claim.statement
    assert "not implicated" in decoy_claim.statement
    assert "never deployed" in decoy_claim.statement
    ids = [e.evidence_id for e in run.evidence]
    # The decoy claim rests on the raw layer, the deployments and the commits.
    assert set(decoy_claim.citations) == {ids[0], ids[1], ids[3], ids[4]}


def test_every_claim_cites_evidence_that_resolves_in_the_ledger(
    warehouse_db_path: Path,
) -> None:
    run = _run(warehouse_db_path)
    assert run.analysis is not None
    minted = run.evidence_ids()
    for claim in run.analysis.claims:
        assert claim.citations
        assert set(claim.citations) <= minted


# --------------------------------------------------------------------------- #
# Fabricated citations and authorization
# --------------------------------------------------------------------------- #
def test_fabricated_citation_against_the_real_inc004_stack_is_rejected(
    warehouse_db_path: Path,
) -> None:
    model = FakeModelClient(
        [
            ModelTurn(
                tool_calls=(
                    ToolCallBlock(
                        call_id="t1",
                        tool_name="query_dbt_run_results",
                        arguments={"unique_id": _MODEL, "reason": "sanity check"},
                    ),
                )
            ),
            ModelTurn(
                analysis=Analysis(
                    outcome=AnalysisOutcome.COMPLETED,
                    summary="s",
                    root_cause="rc",
                    confidence=Confidence.HIGH,
                    claims=(Claim(statement="x", citations=(EvidenceId("ev_does_not_exist"),)),),
                )
            ),
        ]
    )
    sink = InMemoryAuditSink()
    run = _agent(
        build_registry(warehouse_path=warehouse_db_path),
        model,
        _identity(Permission.WAREHOUSE_READ, Permission.ARTIFACTS_READ),
    ).investigate(load_incident_by_id("INC-004"), budget=_BUDGET, audit_sink=sink)

    assert run.state is RunState.FAILED
    assert run.failure_reason is not None and "ev_does_not_exist" in run.failure_reason
    assert AuditEventType.ANALYSIS_REJECTED in sink.events()
    assert AuditEventType.ANALYSIS_VALIDATED not in sink.events()
    assert [e.source for e in run.evidence] == [EvidenceSource.DBT]


def test_without_artifacts_read_the_artifact_calls_are_denied_and_warehouse_still_works(
    warehouse_db_path: Path,
) -> None:
    """The shipped INC-004 tool calls under a warehouse-only identity: the two
    SQL calls succeed; the dbt, deployment and Git calls are denied and leave no
    evidence. The agent then has nothing to conclude with but an INCONCLUSIVE
    result (invariant I8)."""
    *tool_turns, _final = _DRY_RUN_SCRIPTS["INC-004"]()
    model = FakeModelClient(
        [
            *tool_turns,
            ModelTurn(
                analysis=Analysis(
                    outcome=AnalysisOutcome.INCONCLUSIVE,
                    summary="artifact sources were not available",
                    limitations="dbt, deployment and git evidence could not be read",
                    confidence=Confidence.LOW,
                )
            ),
        ]
    )
    sink = InMemoryAuditSink()
    run = _agent(
        build_registry(warehouse_path=warehouse_db_path),
        model,
        _identity(Permission.WAREHOUSE_READ),
    ).investigate(load_incident_by_id("INC-004"), budget=_BUDGET, audit_sink=sink)

    events = sink.events()
    assert events.count(AuditEventType.TOOL_DENIED) == 3
    assert events.count(AuditEventType.TOOL_AUTHORIZED) == 2
    assert [e.source for e in run.evidence] == [EvidenceSource.WAREHOUSE] * 2
    assert run.state is RunState.INCONCLUSIVE


def test_a_write_attempt_against_the_inc004_tables_is_rejected(warehouse_db_path: Path) -> None:
    model = FakeModelClient(
        [
            ModelTurn(
                tool_calls=(
                    ToolCallBlock(
                        call_id="t1",
                        tool_name="query_warehouse",
                        arguments={
                            "sql": "DELETE FROM analytics.invoice_summary_daily",
                            "reason": "attempted write",
                        },
                    ),
                )
            ),
            ModelTurn(
                analysis=Analysis(
                    outcome=AnalysisOutcome.INCONCLUSIVE,
                    summary="s",
                    limitations="write was refused",
                    confidence=Confidence.LOW,
                )
            ),
        ]
    )
    run = _agent(
        build_registry(warehouse_path=warehouse_db_path),
        model,
        _identity(Permission.WAREHOUSE_READ, Permission.ARTIFACTS_READ),
    ).investigate(load_incident_by_id("INC-004"), budget=_BUDGET, audit_sink=InMemoryAuditSink())

    assert len(run.evidence) == 0
    connection = duckdb.connect(str(warehouse_db_path), read_only=True)
    try:
        (rows,) = connection.execute(
            "SELECT count(*) FROM analytics.invoice_summary_daily"
        ).fetchone() or (0,)
    finally:
        connection.close()
    assert rows == 9


# --------------------------------------------------------------------------- #
# The incident fixture
# --------------------------------------------------------------------------- #
def test_the_incident_fixture_plants_symptoms_only() -> None:
    raw = (DEFAULT_INCIDENT_DIR / "INC-004.json").read_text(encoding="utf-8")
    text = raw.lower()
    assert "root_cause" not in text
    for giveaway in (
        "deploy",
        "commit",
        "analytics-models",
        "billing-api",
        "join",
        "fan-out",
        "tax_lines",
        "invoice_tax",
        "4b9e27c0",
        "macro",
    ):
        assert giveaway not in text, giveaway
    incident = load_incident_by_id("INC-004")
    assert incident.incident_id == "inc_INC-004"
    assert incident.affected_assets == ("analytics.invoice_summary_daily", "raw.invoices")
