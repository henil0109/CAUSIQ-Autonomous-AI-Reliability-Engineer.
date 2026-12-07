"""`DeploymentsTool`, through the real capability layer (P1.4), plus the
six-tool registry the real runner builds."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import JsonValue

from causiq.audit import AuditJournal, InMemoryAuditSink
from causiq.authz import AgentIdentity, Permission
from causiq.clock import FrozenClock
from causiq.domain import AgentRole, AuditEventType, EvidenceSource
from causiq.evidence import EvidenceLedger
from causiq.runner import build_registry
from causiq.tools import ToolExecutor, ToolRegistry, ToolRequest, ToolResultStatus, tool_schema
from causiq.tools.deployments import DeploymentsTool
from tests.conftest import RUN_ID, T0

pytestmark = pytest.mark.integration

_TOOL = "query_deployments"


def _setup(
    permissions: frozenset[Permission], registry: ToolRegistry | None = None
) -> tuple[ToolExecutor, EvidenceLedger, InMemoryAuditSink]:
    if registry is None:
        registry = ToolRegistry()
        registry.register(DeploymentsTool())
    ledger = EvidenceLedger(RUN_ID)
    sink = InMemoryAuditSink()
    clock = FrozenClock(T0)
    identity = AgentIdentity(
        agent_id="agent_investigator_0", role=AgentRole.INVESTIGATOR, permissions=permissions
    )
    executor = ToolExecutor(
        registry=registry,
        identity=identity,
        ledger=ledger,
        journal=AuditJournal(RUN_ID, clock, sink),
        clock=clock,
    )
    return executor, ledger, sink


def _request(**arguments: JsonValue) -> ToolRequest:
    return ToolRequest(tool_use_id="t1", tool_name=_TOOL, arguments=dict(arguments))


def test_authorized_call_produces_verified_evidence() -> None:
    executor, ledger, sink = _setup(frozenset({Permission.ARTIFACTS_READ}))

    result = executor.execute(_request(environment="production", reason="what shipped?"))

    assert result.status is ToolResultStatus.OK
    assert result.evidence_id is not None
    assert str(result.evidence_id) in result.content
    evidence = ledger.snapshot()[0]
    assert evidence.verify()
    assert evidence.source == EvidenceSource.DEPLOYMENT
    assert evidence.agent_id == "agent_investigator_0"
    assert evidence.request.arguments == {"environment": "production"}
    assert evidence.request.reason == "what shipped?"
    assert json.loads(evidence.content)["environment"] == "production"
    assert AuditEventType.EVIDENCE_RECORDED in sink.events()
    assert AuditEventType.TOOL_DENIED not in sink.events()


def test_identity_without_artifacts_read_is_denied_and_records_nothing() -> None:
    executor, ledger, sink = _setup(frozenset({Permission.WAREHOUSE_READ}))

    result = executor.execute(_request(environment="production", reason="r"))

    assert result.status is ToolResultStatus.DENIED
    assert result.evidence_id is None
    assert len(ledger) == 0
    assert AuditEventType.TOOL_DENIED in sink.events()


def test_no_deployments_for_an_environment_fails_without_creating_evidence(
    tmp_path: Path,
) -> None:
    fixture = tmp_path / "deployments.json"
    fixture.write_text(
        json.dumps(
            {
                "deployments": [
                    {
                        "deployment_id": "d1",
                        "service": "s",
                        "repository": "s",
                        "environment": "production",
                        "version": "v1",
                        "commit_sha": "d" * 40,
                        "started_at": "2026-09-01T10:00:00+00:00",
                        "finished_at": "2026-09-01T10:05:00+00:00",
                        "status": "succeeded",
                        "rollback_of": None,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    registry = ToolRegistry()
    registry.register(DeploymentsTool(fixture_path=fixture))
    executor, ledger, sink = _setup(frozenset({Permission.ARTIFACTS_READ}), registry)

    result = executor.execute(_request(environment="staging", reason="r"))

    assert result.status is ToolResultStatus.FAILED
    assert result.evidence_id is None
    assert len(ledger) == 0
    assert AuditEventType.TOOL_FAILED in sink.events()


@pytest.mark.parametrize("bad_environment", ["prod", "../../etc/passwd", ""])
def test_anything_but_a_closed_environment_is_rejected_as_invalid_input(
    bad_environment: str,
) -> None:
    executor, ledger, sink = _setup(frozenset({Permission.ARTIFACTS_READ}))

    result = executor.execute(_request(environment=bad_environment, reason="r"))

    assert result.status is ToolResultStatus.INVALID_INPUT
    assert result.evidence_id is None
    assert len(ledger) == 0
    assert AuditEventType.TOOL_INPUT_REJECTED in sink.events()


# --------------------------------------------------------------------------- #
# The six-tool registry the real runner builds
# --------------------------------------------------------------------------- #
def test_runner_registry_holds_all_six_tools_in_sorted_order(warehouse_db_path: Path) -> None:
    registry = build_registry(warehouse_path=warehouse_db_path)
    names = [schema["name"] for schema in registry.schemas()]
    assert names == sorted(names)
    assert names == [
        "query_airflow_runs",
        "query_dbt_run_results",
        "query_deployments",
        "query_dq_check_results",
        "query_git_commits",
        "query_warehouse",
    ]


def test_registry_schema_digest_is_stable_with_all_six_tools(warehouse_db_path: Path) -> None:
    registry = build_registry(warehouse_path=warehouse_db_path)
    assert registry.schema_digest() == registry.schema_digest()
    assert registry.schemas() == registry.schemas()


def test_new_tools_do_not_change_the_existing_tools_own_schemas(warehouse_db_path: Path) -> None:
    from causiq.tools.airflow import AirflowDagRunsTool
    from causiq.tools.dbt import DbtRunResultsTool
    from causiq.tools.dq import DqCheckResultsTool
    from causiq.tools.warehouse import QueryWarehouseTool

    registry = build_registry(warehouse_path=warehouse_db_path)
    by_name = {schema["name"]: schema for schema in registry.schemas()}
    for tool in (
        QueryWarehouseTool(warehouse_db_path),
        AirflowDagRunsTool(),
        DbtRunResultsTool(),
        DqCheckResultsTool(),
    ):
        assert by_name[tool.spec.name] == tool_schema(tool)
