"""`GitCommitsTool`, through the real capability layer (P1.4).

Real `ToolRegistry`, `ToolExecutor`, `authz.authorize`, `EvidenceLedger` and
`AuditJournal` - nothing about the security/evidence boundary is mocked.
"""

from __future__ import annotations

import json

import pytest
from pydantic import JsonValue

from causiq.audit import AuditJournal, InMemoryAuditSink
from causiq.authz import AgentIdentity, Permission
from causiq.clock import FrozenClock
from causiq.domain import AgentRole, AuditEventType, EvidenceSource
from causiq.evidence import EvidenceLedger
from causiq.tools import ToolExecutor, ToolRegistry, ToolRequest, ToolResultStatus
from causiq.tools.git import GitCommitsTool
from tests.conftest import RUN_ID, T0

pytestmark = pytest.mark.integration

_TOOL = "query_git_commits"


def _setup(
    permissions: frozenset[Permission],
) -> tuple[ToolExecutor, EvidenceLedger, InMemoryAuditSink]:
    registry = ToolRegistry()
    registry.register(GitCommitsTool())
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

    result = executor.execute(_request(repository="shipment-writer", reason="see recent changes"))

    assert result.status is ToolResultStatus.OK
    assert result.evidence_id is not None
    assert str(result.evidence_id) in result.content
    assert len(ledger) == 1
    evidence = ledger.snapshot()[0]
    assert evidence.verify()
    assert evidence.source == EvidenceSource.GIT
    assert evidence.agent_id == "agent_investigator_0"
    assert evidence.request.tool_name == _TOOL
    assert evidence.request.arguments == {"repository": "shipment-writer"}
    assert evidence.request.reason == "see recent changes"
    assert json.loads(evidence.content)["repository"] == "shipment-writer"

    events = sink.events()
    assert AuditEventType.TOOL_AUTHORIZED in events
    assert AuditEventType.EVIDENCE_RECORDED in events
    assert AuditEventType.TOOL_DENIED not in events


def test_identity_without_artifacts_read_is_denied_and_records_nothing() -> None:
    executor, ledger, sink = _setup(frozenset({Permission.WAREHOUSE_READ}))

    result = executor.execute(_request(repository="shipment-writer", reason="r"))

    assert result.status is ToolResultStatus.DENIED
    assert result.evidence_id is None
    assert len(ledger) == 0
    assert AuditEventType.TOOL_DENIED in sink.events()
    assert AuditEventType.EVIDENCE_RECORDED not in sink.events()


def test_unknown_repository_fails_without_creating_evidence() -> None:
    executor, ledger, sink = _setup(frozenset({Permission.ARTIFACTS_READ}))

    result = executor.execute(_request(repository="not-a-real-repo", reason="r"))

    assert result.status is ToolResultStatus.FAILED
    assert result.evidence_id is None
    assert len(ledger) == 0
    assert AuditEventType.TOOL_FAILED in sink.events()
    assert "shipment-writer" in result.content  # the known repositories help self-correction


def test_path_traversal_is_rejected_as_invalid_input_before_run() -> None:
    executor, ledger, sink = _setup(frozenset({Permission.ARTIFACTS_READ}))

    result = executor.execute(_request(repository="../../etc/passwd", reason="r"))

    assert result.status is ToolResultStatus.INVALID_INPUT
    assert result.evidence_id is None
    assert len(ledger) == 0
    assert AuditEventType.TOOL_INPUT_REJECTED in sink.events()


def test_a_second_identical_call_yields_identical_content_with_a_new_evidence_id() -> None:
    executor, ledger, _ = _setup(frozenset({Permission.ARTIFACTS_READ}))
    executor.execute(_request(repository="shipment-writer", reason="r"))
    executor.execute(_request(repository="shipment-writer", reason="r"))
    first, second = ledger.snapshot()
    assert first.content == second.content
    assert first.evidence_id != second.evidence_id
