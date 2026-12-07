"""INC-003, end to end, through the real bounded agent (P1.4).

A real `Investigator` driving a real `ToolExecutor` / `ToolRegistry` /
`AuthZ` / `EvidenceLedger` stack and the real tools - `query_warehouse` (twice),
`query_deployments`, `query_git_commits` - against real fixtures, with only the
*model* replaced by a deterministic `FakeModelClient` script. No evidence id is
ever hardcoded: the final turn reads them out of the conversation history.

Also holds the cross-source fixture consistency checks: the Git, deployment
and warehouse fixtures are authored independently, so nothing in the code
guarantees they describe one coherent scenario - these tests do.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from causiq.agents import Investigator
from causiq.audit import InMemoryAuditSink
from causiq.authz import AgentIdentity, Permission
from causiq.clock import FrozenClock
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
    RunState,
)
from causiq.evidence_substrate import load_incident_by_id
from causiq.git_substrate import load_git_fixture
from causiq.ids import EvidenceId, FixedIdGenerator
from causiq.llm.fake_client import FakeModelClient
from causiq.llm.ports import ConversationMessage, ModelTurn, ToolCallBlock, ToolResultBlock
from causiq.runner import build_registry
from causiq.tools import ToolRegistry

pytestmark = pytest.mark.integration

_DEPLOYED_COMMIT = "9f2c41e7a85d3b06c9f1e27d4a83b5c06e19d7f2"


def _evidence_ids_in(history: tuple[ConversationMessage, ...]) -> list[EvidenceId]:
    ids: list[EvidenceId] = []
    for message in history:
        for block in message.content:
            if isinstance(block, ToolResultBlock) and "evidence_id:" in block.content:
                line = next(
                    ln for ln in block.content.splitlines() if ln.startswith("evidence_id:")
                )
                ids.append(EvidenceId(line.split(":", 1)[1].strip()))
    return ids


def _final_analysis(history: tuple[ConversationMessage, ...]) -> ModelTurn:
    ids = _evidence_ids_in(history)
    assert len(ids) == 4, "expected exactly four prior tool results in this script"
    ingest, columns, deployments, commits = ids
    return ModelTurn(
        analysis=Analysis(
            outcome=AnalysisOutcome.COMPLETED,
            summary="Writes to raw.shipment_events failed after a production deployment.",
            root_cause=(
                "The production deployment of shipment-writer v3.8.0 finished at 13:58; "
                "its commit writes a carrier_code column that raw.shipment_events lacks, "
                "and every write since 14:00 failed with an error naming that column."
            ),
            claims=(
                Claim(
                    statement="Writes failed from 14:00 with a Binder Error; last success 13:50.",
                    citations=(ingest,),
                ),
                Claim(
                    statement="raw.shipment_events has no carrier_code column.",
                    citations=(columns,),
                ),
                Claim(
                    statement="A production deployment finished at 13:58, between them.",
                    citations=(ingest, deployments),
                ),
                Claim(
                    statement="The deployed commit adds carrier_code writing and migration 0042.",
                    citations=(deployments, commits),
                ),
            ),
            confidence=Confidence.HIGH,
            limitations=(
                "No migration-execution record exists, so why the column is missing is "
                "not established."
            ),
        )
    )


def _script() -> FakeModelClient:
    return FakeModelClient(
        [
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
                            "reason": "When did writes start failing, and with what error?",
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
                                "SELECT column_name FROM information_schema.columns "
                                "WHERE table_schema = 'raw' AND table_name = 'shipment_events' "
                                "ORDER BY ordinal_position"
                            ),
                            "reason": "Does the table have the column the error names?",
                        },
                    ),
                )
            ),
            ModelTurn(
                tool_calls=(
                    ToolCallBlock(
                        call_id="toolu_3",
                        tool_name="query_deployments",
                        arguments={"environment": "production", "reason": "What shipped?"},
                    ),
                )
            ),
            ModelTurn(
                tool_calls=(
                    ToolCallBlock(
                        call_id="toolu_4",
                        tool_name="query_git_commits",
                        arguments={"repository": "shipment-writer", "reason": "What changed?"},
                    ),
                )
            ),
            _final_analysis,
        ]
    )


def _agent(registry: ToolRegistry, model: FakeModelClient) -> Investigator:
    return Investigator(
        model=model,
        registry=registry,
        identity=AgentIdentity(
            agent_id="agent_investigator_0",
            role=AgentRole.INVESTIGATOR,
            permissions=frozenset({Permission.WAREHOUSE_READ, Permission.ARTIFACTS_READ}),
        ),
        id_generator=FixedIdGenerator(),
        clock=FrozenClock(),
        system_prompt="test investigator - see this file",
    )


_BUDGET = Budget(max_turns=8, max_tool_calls=8, max_total_tokens=1_000_000, deadline_seconds=120)


def test_inc003_completes_end_to_end_through_the_real_stack(warehouse_db_path: Path) -> None:
    sink = InMemoryAuditSink()
    run = _agent(build_registry(warehouse_path=warehouse_db_path), _script()).investigate(
        load_incident_by_id("INC-003"), budget=_BUDGET, audit_sink=sink
    )

    assert run.state is RunState.COMPLETED
    assert len(run.evidence) == 4
    for evidence in run.evidence:
        assert evidence.verify()
        assert evidence.agent_id == "agent_investigator_0"

    # Three independent sources, four records.
    assert {e.source for e in run.evidence} == {
        EvidenceSource.WAREHOUSE,
        EvidenceSource.DEPLOYMENT,
        EvidenceSource.GIT,
    }
    assert [e.source for e in run.evidence].count(EvidenceSource.WAREHOUSE) == 2

    assert run.analysis is not None
    cited = run.analysis.cited_evidence()
    assert cited == run.evidence_ids(), "every collected record is cited, and every citation real"
    assert run.analysis.limitations is not None
    assert "not established" in run.analysis.limitations

    events = sink.events()
    assert events[0] is AuditEventType.RUN_STARTED
    assert events[-1] is AuditEventType.RUN_ENDED
    assert events.count(AuditEventType.TOOL_AUTHORIZED) == 4
    assert events.count(AuditEventType.EVIDENCE_RECORDED) == 4
    assert AuditEventType.ANALYSIS_VALIDATED in events
    assert AuditEventType.TOOL_DENIED not in events


def test_inc003_evidence_content_supports_each_claim(warehouse_db_path: Path) -> None:
    """The scripted claims are only as good as what the tools actually
    returned - read it back from the ledger and check the facts themselves."""
    run = _agent(build_registry(warehouse_path=warehouse_db_path), _script()).investigate(
        load_incident_by_id("INC-003"), budget=_BUDGET, audit_sink=InMemoryAuditSink()
    )
    ingest, columns, deployments, commits = (json.loads(e.content) for e in run.evidence)

    by_status = {row[0]: row for row in ingest["rows"]}
    assert by_status["ok"][1] == 12
    assert by_status["failed"][1] == 13
    assert str(by_status["ok"][3]).startswith("2026-09-10 13:50")
    assert str(by_status["failed"][2]).startswith("2026-09-10 14:00")
    assert "carrier_code" in by_status["failed"][4]

    assert [row[0] for row in columns["rows"]] == ["event_id", "order_id", "event_ts", "event_type"]

    sw = next(d for d in deployments["deployments"] if d["deployment_id"] == "dep_sw_20260910")
    assert sw["status"] == "succeeded"
    assert sw["finished_at"].startswith("2026-09-10T13:58")
    assert sw["commit_sha"] == _DEPLOYED_COMMIT
    cw = next(d for d in deployments["deployments"] if d["deployment_id"] == "dep_cw_20260910")
    assert cw["status"] == "failed"

    deployed = next(c for c in commits["commits"] if c["sha"] == _DEPLOYED_COMMIT)
    assert deployed["subject"] == "Write carrier_code on shipment events"
    assert {f["path"] for f in deployed["files"]} >= {
        "src/shipment_writer/events.py",
        "migrations/0042_add_shipment_carrier_code.sql",
    }
    assert commits["commits"][0]["sha"] != _DEPLOYED_COMMIT  # the newest commit was not deployed


def test_inc003_run_is_byte_deterministic(warehouse_db_path: Path) -> None:
    def once() -> str:
        run = _agent(build_registry(warehouse_path=warehouse_db_path), _script()).investigate(
            load_incident_by_id("INC-003"), budget=_BUDGET, audit_sink=InMemoryAuditSink()
        )
        return run.model_dump_json()

    assert once() == once()


def test_fabricated_citation_against_the_real_inc003_stack_is_rejected(
    warehouse_db_path: Path,
) -> None:
    model = FakeModelClient(
        [
            ModelTurn(
                tool_calls=(
                    ToolCallBlock(
                        call_id="t1",
                        tool_name="query_deployments",
                        arguments={"environment": "production", "reason": "sanity check"},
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
    run = _agent(build_registry(warehouse_path=warehouse_db_path), model).investigate(
        load_incident_by_id("INC-003"), budget=_BUDGET, audit_sink=sink
    )

    assert run.state is RunState.FAILED
    assert run.failure_reason is not None and "ev_does_not_exist" in run.failure_reason
    assert AuditEventType.ANALYSIS_REJECTED in sink.events()
    assert AuditEventType.ANALYSIS_VALIDATED not in sink.events()
    assert len(run.evidence) == 1
    assert run.evidence[0].source == EvidenceSource.DEPLOYMENT


# --------------------------------------------------------------------------- #
# Cross-source consistency of the independently authored fixtures
# --------------------------------------------------------------------------- #
def test_every_deployed_commit_exists_in_the_git_fixture() -> None:
    """The deployment fixture was authored independently of the Git fixture
    (neither is generated from the other); this is the check that the two
    still describe one world."""
    git = {
        repo.repository: {c.sha for c in repo.commits} for repo in load_git_fixture().repositories
    }
    for deployment in load_deployment_fixture().deployments:
        assert deployment.repository in git, deployment.deployment_id
        assert deployment.commit_sha in git[deployment.repository], deployment.deployment_id


def test_the_scenario_timeline_is_coherent() -> None:
    deployments = {d.deployment_id: d for d in load_deployment_fixture().deployments}
    production = deployments["dep_sw_20260910"]
    staging = deployments["dep_sw_stg_20260909"]
    decoy = deployments["dep_cw_20260910"]
    repo = next(r for r in load_git_fixture().repositories if r.repository == "shipment-writer")
    deployed = next(c for c in repo.commits if c.sha == production.commit_sha)
    newest = repo.commits[0]

    assert production.commit_sha == staging.commit_sha == _DEPLOYED_COMMIT
    assert deployed.committed_at < staging.started_at < production.started_at
    # The newest commit landed after the deploy finished and was never deployed.
    assert newest.committed_at > production.finished_at
    assert newest.sha not in {d.commit_sha for d in deployments.values()}
    # The near-onset decoy never went live and started after the first failure (14:00).
    assert decoy.status == "failed"
    assert decoy.started_at.isoformat().startswith("2026-09-10T14:01")


def test_the_incident_fixture_plants_symptoms_only() -> None:
    from causiq.evidence_substrate import DEFAULT_INCIDENT_DIR

    text = (DEFAULT_INCIDENT_DIR / "INC-003.json").read_text(encoding="utf-8").lower()
    assert "root_cause" not in text
    for giveaway in ("carrier_code", "migration", "deploy", "commit", "shipment-writer"):
        assert giveaway not in text, giveaway
