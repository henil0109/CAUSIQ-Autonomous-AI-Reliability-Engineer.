"""`causiq.runner` - the thin operator layer behind the CLI (P0.7).

These tests exercise the *real* stack throughout: the real `Investigator`,
the real `ToolRegistry`/`ToolExecutor`/AuthZ path, and a real (temp) DuckDB
warehouse. Only the model is scripted, via `FakeModelClient`, so every test
here is offline and deterministic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from causiq.authz import Permission
from causiq.clock import FrozenClock
from causiq.config import Settings
from causiq.domain import InvestigationRun, RunState
from causiq.errors import ConfigurationError
from causiq.evidence_substrate import DEFAULT_INCIDENT_DIR
from causiq.ids import FixedIdGenerator
from causiq.llm.anthropic_client import AnthropicModelClient
from causiq.llm.fake_client import FakeModelClient
from causiq.runner import (
    _AGENT_PERMISSIONS,
    _DRY_RUN_SCRIPTS,
    build_model_client,
    build_registry,
    run_investigation,
)

pytestmark = pytest.mark.unit


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        audit_dir=tmp_path / "audit",
        runs_dir=tmp_path / "runs",
        **overrides,  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------- #
# Model client selection
# --------------------------------------------------------------------------- #
def test_dry_run_selects_the_fake_model_client(tmp_path: Path) -> None:
    client = build_model_client(dry_run=True, settings=_settings(tmp_path), incident_id="INC-001")
    assert isinstance(client, FakeModelClient)


def test_live_selects_the_anthropic_model_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-real-key-000000000000")
    settings = _settings(tmp_path)
    client = build_model_client(dry_run=False, settings=settings, incident_id="INC-001")
    assert isinstance(client, AnthropicModelClient)


def test_live_without_a_key_raises_configuration_error(tmp_path: Path) -> None:
    settings = _settings(tmp_path, anthropic_api_key=None)
    with pytest.raises(ConfigurationError, match="ANTHROPIC_API_KEY is not set"):
        build_model_client(dry_run=False, settings=settings, incident_id="INC-001")


# --------------------------------------------------------------------------- #
# Registry / warehouse
# --------------------------------------------------------------------------- #
def test_build_registry_creates_the_warehouse_file_if_missing(tmp_path: Path) -> None:
    warehouse_path = tmp_path / "warehouse" / "inc001.duckdb"
    assert not warehouse_path.exists()
    registry = build_registry(warehouse_path=warehouse_path)
    assert warehouse_path.exists()
    assert "query_warehouse" in registry.names()


def test_build_registry_does_not_rebuild_an_existing_warehouse(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    """Idempotent: a second call against an already-built file must not try
    to recreate it (`build_warehouse_db` refuses to overwrite)."""
    before = warehouse_db_path.stat().st_mtime
    build_registry(warehouse_path=warehouse_db_path)
    assert warehouse_db_path.stat().st_mtime == before


# --------------------------------------------------------------------------- #
# run_investigation - the real stack, offline
# --------------------------------------------------------------------------- #
def test_dry_run_investigation_completes_and_persists_both_artifacts(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    settings = _settings(tmp_path)
    artifacts = run_investigation(
        "INC-001",
        dry_run=True,
        settings=settings,
        id_generator=FixedIdGenerator(),
        clock=FrozenClock(),
        warehouse_path=warehouse_db_path,
    )

    run = artifacts.run
    assert run.state is RunState.COMPLETED
    assert len(run.evidence) == 3
    assert run.analysis is not None

    assert artifacts.audit_path.exists()
    assert artifacts.audit_path.read_text(encoding="utf-8").strip() != ""
    assert "run.started" in artifacts.audit_path.read_text(encoding="utf-8")

    assert artifacts.result_path.exists()
    persisted = InvestigationRun.model_validate_json(
        artifacts.result_path.read_text(encoding="utf-8")
    )
    # Read back from disk, not just held in memory - this is the actual
    # AC-9 property: the evidence survives the process, not merely the call.
    assert persisted == run
    assert len(persisted.evidence) == 3
    for evidence in persisted.evidence:
        assert evidence.verify()


def test_unknown_incident_raises_before_touching_the_warehouse(tmp_path: Path) -> None:
    warehouse_path = tmp_path / "warehouse" / "inc001.duckdb"
    settings = _settings(tmp_path)
    with pytest.raises(FileNotFoundError):
        run_investigation(
            "NOT-A-REAL-INCIDENT",
            dry_run=True,
            settings=settings,
            warehouse_path=warehouse_path,
        )
    assert not warehouse_path.exists(), "the warehouse must not be built for an unknown incident"
    # No audit/result artifacts for an investigation that never started.
    assert not settings.audit_dir.exists() or not any(settings.audit_dir.iterdir())
    assert not settings.runs_dir.exists() or not any(settings.runs_dir.iterdir())


def test_live_without_key_raises_before_touching_the_warehouse(tmp_path: Path) -> None:
    warehouse_path = tmp_path / "warehouse" / "inc001.duckdb"
    settings = _settings(tmp_path, anthropic_api_key=None)
    with pytest.raises(ConfigurationError):
        run_investigation(
            "INC-001",
            dry_run=False,
            settings=settings,
            warehouse_path=warehouse_path,
        )
    assert not warehouse_path.exists(), "the warehouse must not be built when the key check fails"


def test_budget_exceeded_run_still_persists_its_partial_evidence(
    tmp_path: Path, warehouse_db_path: Path
) -> None:
    """AC-9's critical case: a run that never reaches a final analysis must
    still leave a result record on disk, containing whatever real evidence
    it collected before the budget stopped it."""
    settings = _settings(tmp_path, budget_max_turns=1)
    artifacts = run_investigation(
        "INC-001",
        dry_run=True,
        settings=settings,
        id_generator=FixedIdGenerator(),
        clock=FrozenClock(),
        warehouse_path=warehouse_db_path,
    )

    run = artifacts.run
    assert run.state is RunState.BUDGET_EXCEEDED
    assert run.analysis is None
    assert len(run.evidence) == 1  # the one tool call the single allowed turn made

    persisted = InvestigationRun.model_validate_json(
        artifacts.result_path.read_text(encoding="utf-8")
    )
    assert persisted.state is RunState.BUDGET_EXCEEDED
    assert len(persisted.evidence) == 1
    assert persisted.evidence[0].verify()


# --------------------------------------------------------------------------- #
# P1.3.1 - the operator surface must never attribute one incident's RCA to another
# --------------------------------------------------------------------------- #
def test_every_incident_fixture_has_its_own_dry_run_script() -> None:
    """Derived from the fixture directory, in both directions: a new incident
    fixture without a script fails here (the P1.3.1 bug class), and a script
    for a fixture that no longer exists fails here too."""
    fixture_ids = {path.stem for path in DEFAULT_INCIDENT_DIR.glob("*.json")}
    assert fixture_ids >= {"INC-001", "INC-002", "INC-003", "INC-004"}
    assert fixture_ids == set(_DRY_RUN_SCRIPTS)


def test_dry_run_selects_a_fresh_script_per_call(tmp_path: Path) -> None:
    """`FakeModelClient` consumes its script in place - two clients for the
    same incident must not share one."""
    settings = _settings(tmp_path)
    first = build_model_client(dry_run=True, settings=settings, incident_id="INC-002")
    second = build_model_client(dry_run=True, settings=settings, incident_id="INC-002")
    assert isinstance(first, FakeModelClient)
    assert isinstance(second, FakeModelClient)
    assert first.remaining == second.remaining == 5


def test_dry_run_for_an_incident_without_a_script_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="no deterministic dry-run script") as excinfo:
        build_model_client(dry_run=True, settings=_settings(tmp_path), incident_id="INC-999")
    assert "INC-999" in str(excinfo.value)
    assert "INC-001, INC-002, INC-003, INC-004" in str(excinfo.value)


def test_live_mode_ignores_the_dry_run_script_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-real-key-000000000000")
    client = build_model_client(dry_run=False, settings=_settings(tmp_path), incident_id="INC-999")
    assert isinstance(client, AnthropicModelClient)


def test_dry_run_without_a_script_never_touches_the_warehouse_or_writes_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture exists (INC-002) but its script is removed: the run must
    fail closed before the registry, warehouse, audit or result files exist."""
    monkeypatch.delitem(_DRY_RUN_SCRIPTS, "INC-002")
    warehouse_path = tmp_path / "warehouse" / "inc002.duckdb"
    settings = _settings(tmp_path)
    with pytest.raises(ConfigurationError, match="no deterministic dry-run script"):
        run_investigation("INC-002", dry_run=True, settings=settings, warehouse_path=warehouse_path)
    assert not warehouse_path.exists()
    assert not settings.audit_dir.exists()
    assert not settings.runs_dir.exists()


def test_agent_permissions_are_read_only_and_cover_every_registered_tool(
    tmp_path: Path,
) -> None:
    expected = frozenset({Permission.WAREHOUSE_READ, Permission.ARTIFACTS_READ})
    assert expected == set(_AGENT_PERMISSIONS)
    assert Permission.WAREHOUSE_WRITE not in _AGENT_PERMISSIONS
    registry = build_registry(warehouse_path=tmp_path / "warehouse" / "w.duckdb")
    assert set(registry.names()) == {
        "query_warehouse",
        "query_airflow_runs",
        "query_dbt_run_results",
        "query_dq_check_results",
        "query_git_commits",
        "query_deployments",
    }
    for tool in registry:
        assert not tool.spec.mutating, tool.spec.name
        assert tool.spec.permission in _AGENT_PERMISSIONS, tool.spec.name
