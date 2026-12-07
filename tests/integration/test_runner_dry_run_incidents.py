"""The shipped dry-run scripts, through the real runner (P1.3.1).

`test_inc001_agent_investigation.py` / `test_inc002_agent_investigation.py`
prove the *agent* against test-local scripts and test-local identities. This
file proves what the `causiq` operator actually ships: `run_investigation`'s
own identity, registry and per-incident dry-run script, end to end - real
`Investigator`, `ToolExecutor`, AuthZ, `EvidenceLedger`, DuckDB and artifact
fixtures, with only the model faked.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from causiq.clock import FrozenClock
from causiq.config import Settings
from causiq.domain import (
    Analysis,
    AnalysisOutcome,
    Claim,
    Confidence,
    EvidenceSource,
    InvestigationRun,
    RunState,
)
from causiq.ids import EvidenceId, FixedIdGenerator
from causiq.llm.fake_client import ScriptEntry
from causiq.llm.ports import ModelTurn
from causiq.runner import _DRY_RUN_SCRIPTS, RunArtifacts, run_investigation

pytestmark = pytest.mark.integration


def _run(incident_id: str, tmp_path: Path, warehouse_db_path: Path) -> RunArtifacts:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        audit_dir=tmp_path / "audit",
        runs_dir=tmp_path / "runs",
    )
    return run_investigation(
        incident_id,
        dry_run=True,
        settings=settings,
        id_generator=FixedIdGenerator(),
        clock=FrozenClock(),
        warehouse_path=warehouse_db_path,
    )


def _assert_citations_resolve_to_ledger_evidence(run: InvestigationRun) -> None:
    assert run.analysis is not None
    cited = run.analysis.cited_evidence()
    assert cited, "a completed analysis must cite evidence"
    assert cited <= run.evidence_ids(), "every citation must be ledger-minted this run"
    for evidence in run.evidence:
        assert evidence.verify()


def test_inc001_dry_run_is_unchanged(tmp_path: Path, warehouse_db_path: Path) -> None:
    run = _run("INC-001", tmp_path, warehouse_db_path).run

    assert run.state is RunState.COMPLETED
    assert len(run.evidence) == 3
    assert {e.source for e in run.evidence} == {EvidenceSource.WAREHOUSE}
    assert run.analysis is not None
    assert run.analysis.root_cause is not None
    assert "PENDING_CAPTURE" in run.analysis.root_cause
    _assert_citations_resolve_to_ledger_evidence(run)


def test_inc002_dry_run_uses_all_four_independent_evidence_sources(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    artifacts = _run("INC-002", tmp_path, warehouse_db_path)
    run = artifacts.run

    assert run.state is RunState.COMPLETED
    assert run.incident_id == "inc_INC-002"
    assert len(run.evidence) == 4
    assert {e.source for e in run.evidence} == {
        EvidenceSource.DATA_QUALITY,
        EvidenceSource.WAREHOUSE,
        EvidenceSource.DBT,
        EvidenceSource.AIRFLOW,
    }

    assert run.analysis is not None
    assert run.analysis.outcome is AnalysisOutcome.COMPLETED
    assert run.analysis.root_cause is not None
    assert "load_orders" in run.analysis.root_cause
    assert "PENDING_CAPTURE" not in run.analysis.root_cause
    _assert_citations_resolve_to_ledger_evidence(run)
    # Every collected source is cited, not merely collected.
    assert run.analysis.cited_evidence() == run.evidence_ids()


def test_inc002_dry_run_is_authorized_for_every_tool_and_denies_nothing(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    artifacts = _run("INC-002", tmp_path, warehouse_db_path)
    journal = artifacts.audit_path.read_text(encoding="utf-8")

    assert journal.count("tool.authorized") == 4
    assert journal.count("evidence.recorded") == 4
    assert "tool.denied" not in journal
    assert "analysis.rejected" not in journal
    assert "analysis.validated" in journal


def test_inc002_dry_run_persists_a_record_that_round_trips(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    artifacts = _run("INC-002", tmp_path, warehouse_db_path)
    persisted = InvestigationRun.model_validate_json(
        artifacts.result_path.read_text(encoding="utf-8")
    )
    assert persisted == artifacts.run


def test_inc002_dry_run_is_byte_deterministic(tmp_path: Path, warehouse_db_path: Path) -> None:
    first = _run("INC-002", tmp_path / "a", warehouse_db_path)
    second = _run("INC-002", tmp_path / "b", warehouse_db_path)
    assert first.audit_path.read_bytes() == second.audit_path.read_bytes()
    assert first.result_path.read_bytes() == second.result_path.read_bytes()


def test_fabricated_citation_in_the_shipped_inc002_script_is_rejected(
    tmp_path: Path, warehouse_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The critical negative case against the script the operator actually
    ships (not the test-local one in `test_inc002_agent_investigation.py`):
    keep the real INC-002 script's four tool calls, replace only its final
    turn with an analysis citing an id the ledger never minted."""
    genuine_factory = _DRY_RUN_SCRIPTS["INC-002"]
    fabricated = EvidenceId("ev_does_not_exist")

    def tampered_script() -> list[ScriptEntry]:
        *tool_turns, _genuine_final = genuine_factory()
        forged = ModelTurn(
            analysis=Analysis(
                outcome=AnalysisOutcome.COMPLETED,
                summary="s",
                root_cause="rc",
                confidence=Confidence.HIGH,
                claims=(Claim(statement="x", citations=(fabricated,)),),
            )
        )
        return [*tool_turns, forged]

    monkeypatch.setitem(_DRY_RUN_SCRIPTS, "INC-002", tampered_script)
    artifacts = _run("INC-002", tmp_path, warehouse_db_path)
    run = artifacts.run

    assert run.state is RunState.FAILED
    assert run.failure_reason is not None and str(fabricated) in run.failure_reason
    journal = artifacts.audit_path.read_text(encoding="utf-8")
    assert "analysis.rejected" in journal
    assert "analysis.validated" not in journal

    # The four genuine tool results are in the ledger, untouched; the
    # fabricated id never entered it.
    assert len(run.evidence) == 4
    assert fabricated not in run.evidence_ids()
    for evidence in run.evidence:
        assert evidence.verify()


# --------------------------------------------------------------------------- #
# INC-003 (P1.4): the shipped script through the real runner
# --------------------------------------------------------------------------- #
def test_inc003_dry_run_uses_three_independent_sources_and_states_its_limits(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    artifacts = _run("INC-003", tmp_path, warehouse_db_path)
    run = artifacts.run

    assert run.state is RunState.COMPLETED
    assert run.incident_id == "inc_INC-003"
    assert len(run.evidence) == 4
    assert {e.source for e in run.evidence} == {
        EvidenceSource.WAREHOUSE,
        EvidenceSource.DEPLOYMENT,
        EvidenceSource.GIT,
    }

    assert run.analysis is not None
    assert run.analysis.outcome is AnalysisOutcome.COMPLETED
    assert run.analysis.root_cause is not None
    assert "carrier_code" in run.analysis.root_cause
    assert "PENDING_CAPTURE" not in run.analysis.root_cause
    _assert_citations_resolve_to_ledger_evidence(run)
    assert run.analysis.cited_evidence() == run.evidence_ids()

    # What the evidence cannot show is stated, and no cause for the missing
    # column is asserted anywhere.
    assert run.analysis.limitations is not None
    assert "not established" in run.analysis.limitations
    assert "no migration-execution record" in run.analysis.limitations.lower()
    assert "was not applied" not in run.analysis.root_cause.lower()
    assert "skipped" not in run.analysis.root_cause.lower()


def test_inc003_dry_run_is_authorized_for_every_tool_and_denies_nothing(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    journal = _run("INC-003", tmp_path, warehouse_db_path).audit_path.read_text(encoding="utf-8")
    assert journal.count("tool.authorized") == 4
    assert journal.count("evidence.recorded") == 4
    assert "tool.denied" not in journal
    assert "tool.failed" not in journal
    assert "analysis.rejected" not in journal
    assert "analysis.validated" in journal


def test_inc003_dry_run_is_byte_deterministic_and_round_trips(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    first = _run("INC-003", tmp_path / "a", warehouse_db_path)
    second = _run("INC-003", tmp_path / "b", warehouse_db_path)
    assert first.audit_path.read_bytes() == second.audit_path.read_bytes()
    assert first.result_path.read_bytes() == second.result_path.read_bytes()
    persisted = InvestigationRun.model_validate_json(first.result_path.read_text(encoding="utf-8"))
    assert persisted == first.run


def test_fabricated_citation_in_the_shipped_inc003_script_is_rejected(
    tmp_path: Path, warehouse_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the real INC-003 script's four tool calls; replace only its final
    turn with an analysis citing an id the ledger never minted."""
    genuine_factory = _DRY_RUN_SCRIPTS["INC-003"]
    fabricated = EvidenceId("ev_does_not_exist")

    def tampered_script() -> list[ScriptEntry]:
        *tool_turns, _genuine_final = genuine_factory()
        forged = ModelTurn(
            analysis=Analysis(
                outcome=AnalysisOutcome.COMPLETED,
                summary="s",
                root_cause="rc",
                confidence=Confidence.HIGH,
                claims=(Claim(statement="x", citations=(fabricated,)),),
            )
        )
        return [*tool_turns, forged]

    monkeypatch.setitem(_DRY_RUN_SCRIPTS, "INC-003", tampered_script)
    artifacts = _run("INC-003", tmp_path, warehouse_db_path)
    run = artifacts.run

    assert run.state is RunState.FAILED
    assert run.failure_reason is not None and str(fabricated) in run.failure_reason
    journal = artifacts.audit_path.read_text(encoding="utf-8")
    assert "analysis.rejected" in journal
    assert "analysis.validated" not in journal
    assert len(run.evidence) == 4
    assert fabricated not in run.evidence_ids()
    for evidence in run.evidence:
        assert evidence.verify()


# --------------------------------------------------------------------------- #
# INC-004 (P1.6): the shipped script through the real runner
# --------------------------------------------------------------------------- #
def test_inc004_dry_run_uses_four_independent_sources_and_states_its_limits(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    run = _run("INC-004", tmp_path, warehouse_db_path).run

    assert run.state is RunState.COMPLETED
    assert run.incident_id == "inc_INC-004"
    assert len(run.evidence) == 5
    assert {e.source for e in run.evidence} == {
        EvidenceSource.WAREHOUSE,
        EvidenceSource.DBT,
        EvidenceSource.DEPLOYMENT,
        EvidenceSource.GIT,
    }

    assert run.analysis is not None
    assert run.analysis.outcome is AnalysisOutcome.COMPLETED
    assert run.analysis.confidence is Confidence.MEDIUM
    assert run.analysis.root_cause is not None
    assert "fan-out" in run.analysis.root_cause
    assert "carrier_code" not in run.analysis.root_cause
    assert "PENDING_CAPTURE" not in run.analysis.root_cause
    _assert_citations_resolve_to_ledger_evidence(run)
    assert run.analysis.cited_evidence() == run.evidence_ids()
    assert run.analysis.limitations is not None
    assert "exact sql change is not directly available" in run.analysis.limitations.lower()


def test_inc004_dry_run_is_authorized_for_every_tool_and_denies_nothing(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    journal = _run("INC-004", tmp_path, warehouse_db_path).audit_path.read_text(encoding="utf-8")
    assert journal.count("tool.authorized") == 5
    assert journal.count("evidence.recorded") == 5
    assert "tool.denied" not in journal
    assert "tool.failed" not in journal
    assert "analysis.rejected" not in journal
    assert "analysis.validated" in journal


def test_inc004_dry_run_is_byte_deterministic_and_round_trips(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    first = _run("INC-004", tmp_path / "a", warehouse_db_path)
    second = _run("INC-004", tmp_path / "b", warehouse_db_path)
    assert first.audit_path.read_bytes() == second.audit_path.read_bytes()
    assert first.result_path.read_bytes() == second.result_path.read_bytes()
    persisted = InvestigationRun.model_validate_json(first.result_path.read_text(encoding="utf-8"))
    assert persisted == first.run


def test_fabricated_citation_in_the_shipped_inc004_script_is_rejected(
    tmp_path: Path, warehouse_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the real INC-004 script's five tool calls; replace only its final
    turn with an analysis citing an id the ledger never minted."""
    genuine_factory = _DRY_RUN_SCRIPTS["INC-004"]
    fabricated = EvidenceId("ev_does_not_exist")

    def tampered_script() -> list[ScriptEntry]:
        *tool_turns, _genuine_final = genuine_factory()
        forged = ModelTurn(
            analysis=Analysis(
                outcome=AnalysisOutcome.COMPLETED,
                summary="s",
                root_cause="rc",
                confidence=Confidence.HIGH,
                claims=(Claim(statement="x", citations=(fabricated,)),),
            )
        )
        return [*tool_turns, forged]

    monkeypatch.setitem(_DRY_RUN_SCRIPTS, "INC-004", tampered_script)
    artifacts = _run("INC-004", tmp_path, warehouse_db_path)
    run = artifacts.run

    assert run.state is RunState.FAILED
    assert run.failure_reason is not None and str(fabricated) in run.failure_reason
    journal = artifacts.audit_path.read_text(encoding="utf-8")
    assert "analysis.rejected" in journal
    assert "analysis.validated" not in journal
    assert len(run.evidence) == 5
    assert fabricated not in run.evidence_ids()
    for evidence in run.evidence:
        assert evidence.verify()


# --------------------------------------------------------------------------- #
# Cross-incident regression (P1.6): earlier incidents are unchanged by INC-004
# --------------------------------------------------------------------------- #
#: SHA-256 of each evidence record's content for INC-001 and INC-002, captured
#: before INC-004's fixtures were added. INC-004 only appends to shared fixture
#: files (a new dbt model, new repositories, new deployments, new tables), and
#: neither earlier incident's tools read what it appended - so these must not
#: move. A future change that legitimately alters one of them should update the
#: constant on purpose, in the same commit.
_PINNED_EVIDENCE_SHA256 = {
    "INC-001": (
        "313461d14e67fb722a7051c475fd15fb0cb24feb51a26449eb74ea3457fb6895",
        "f8f28c78683f5a115e32a801145be3efbbe17a9a29dc8894306c368fd2561169",
        "9c289347b77facc5b65a27426a9f7db3a64f5bc0a18b8214865513f775ccd4ed",
    ),
    "INC-002": (
        "c17f35b3ff6a13e22f51eaee93810254b4170181db480778314639024e596242",
        "098efa36cd717f6f2439b00deb574a96fb8f48b907ca454582a553b0a46c102b",
        "44154fdb9b00df7246b80723898f63a3374cd447237f99f518ebf6ca290c088f",
        "4b059dbf72cf5247534713ff95ddde5a3aecc7a9b80e1be5bc18f09b9fb24bc8",
    ),
}


@pytest.mark.parametrize("incident_id", sorted(_PINNED_EVIDENCE_SHA256))
def test_inc001_and_inc002_evidence_is_byte_identical_after_inc004(
    incident_id: str, tmp_path: Path, warehouse_db_path: Path
) -> None:
    run = _run(incident_id, tmp_path, warehouse_db_path).run
    assert run.state is RunState.COMPLETED
    digests = tuple(hashlib.sha256(e.content.encode("utf-8")).hexdigest() for e in run.evidence)
    assert digests == _PINNED_EVIDENCE_SHA256[incident_id]


def test_inc003_conclusion_is_unchanged_although_its_deployment_evidence_grew(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    """`query_deployments("production")` returns every production deployment, so
    INC-004's three additive deployments now appear in INC-003's evidence. All
    predate INC-003's first failure, and its RCA, claims, confidence and
    limitations are exactly what they were."""
    run = _run("INC-003", tmp_path, warehouse_db_path).run
    assert run.state is RunState.COMPLETED
    assert len(run.evidence) == 4

    deployments = json.loads(run.evidence[2].content)["deployments"]
    added = {"dep_am_20260901", "dep_ba_20260903", "dep_am_20260903"}
    assert added <= {d["deployment_id"] for d in deployments}  # the additive effect
    onset = datetime(2026, 9, 10, 13, 50, tzinfo=UTC)
    for deployment in deployments:
        if deployment["deployment_id"] in added:
            assert datetime.fromisoformat(deployment["finished_at"]) < onset

    analysis = run.analysis
    assert analysis is not None
    assert analysis.confidence is Confidence.HIGH
    assert analysis.root_cause is not None
    assert analysis.root_cause.startswith(
        "Production deployment dep_sw_20260910 (shipment-writer v3.8.0, commit "
        "9f2c41e7a85d3b06c9f1e27d4a83b5c06e19d7f2, finished 13:58) shipped a change "
        "whose subject is 'Write carrier_code on shipment events'."
    )
    assert len(analysis.claims) == 6
    assert [len(c.citations) for c in analysis.claims] == [1, 1, 2, 2, 2, 2]
    assert analysis.cited_evidence() == run.evidence_ids()
    assert analysis.limitations is not None
    assert "no migration-execution record" in analysis.limitations.lower()
    # Nothing about INC-004 leaked into INC-003's conclusion.
    text = " ".join([analysis.root_cause, *(c.statement for c in analysis.claims)])
    for foreign in ("analytics-models", "invoice", "billing-api", "dep_am_", "dep_ba_"):
        assert foreign not in text, foreign


def test_each_incident_reaches_its_own_root_cause_and_no_other(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    markers = {
        "INC-001": "PENDING_CAPTURE",
        "INC-002": "load_orders",
        "INC-003": "carrier_code",
        "INC-004": "invoice_tax_lines",
    }
    for incident_id in markers:
        run = _run(incident_id, tmp_path / incident_id, warehouse_db_path).run
        assert run.analysis is not None and run.analysis.root_cause is not None
        for other, marker in markers.items():
            assert (marker in run.analysis.root_cause) == (other == incident_id), (
                incident_id,
                other,
            )


def test_earlier_incidents_still_use_only_their_own_sources(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    """Regression: registering two more tools must not change what INC-001 and
    INC-002 collect."""
    one = _run("INC-001", tmp_path / "a", warehouse_db_path).run
    two = _run("INC-002", tmp_path / "b", warehouse_db_path).run
    assert {e.source for e in one.evidence} == {EvidenceSource.WAREHOUSE}
    assert {e.source for e in two.evidence} == {
        EvidenceSource.DATA_QUALITY,
        EvidenceSource.WAREHOUSE,
        EvidenceSource.DBT,
        EvidenceSource.AIRFLOW,
    }
