"""`DeploymentsTool` - the tool's own contract, in isolation (P1.4)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from causiq.authz import Permission
from causiq.domain import EvidenceSource, RiskLevel
from causiq.errors import ToolExecutionError
from causiq.tools.deployments import DeploymentsInput, DeploymentsTool

pytestmark = pytest.mark.unit


@pytest.fixture
def tool() -> DeploymentsTool:
    return DeploymentsTool()


def _input(**overrides: object) -> DeploymentsInput:
    payload: dict[str, object] = {"environment": "production", "reason": "investigate"}
    payload.update(overrides)
    return DeploymentsInput.model_validate(payload)


def test_spec_declares_artifacts_read_and_is_not_mutating(tool: DeploymentsTool) -> None:
    assert tool.spec.permission == Permission.ARTIFACTS_READ
    assert tool.spec.mutating is False
    assert tool.spec.source == EvidenceSource.DEPLOYMENT
    assert tool.spec.risk == RiskLevel.LOW
    assert tool.spec.name == "query_deployments"
    assert tool.spec.timeout_seconds > 0


def test_input_model_is_deployments_input(tool: DeploymentsTool) -> None:
    assert tool.input_model is DeploymentsInput


def test_valid_lookup_returns_every_deployment_newest_first(tool: DeploymentsTool) -> None:
    output = tool.run(_input())
    assert output.content_type == "application/json"
    assert output.truncated is False

    parsed = json.loads(output.content)
    assert parsed["environment"] == "production"
    deployments = parsed["deployments"]
    assert {
        "deployment_id",
        "service",
        "repository",
        "environment",
        "version",
        "commit_sha",
        "started_at",
        "finished_at",
        "status",
        "rollback_of",
    } == set(deployments[0])
    assert all(d["environment"] == "production" for d in deployments)
    started = [d["started_at"] for d in deployments]
    assert started == sorted(started, reverse=True)


def test_failure_and_rollback_information_is_reachable(tool: DeploymentsTool) -> None:
    deployments = json.loads(tool.run(_input()).content)["deployments"]
    assert {"succeeded", "failed", "rolled_back"} == {d["status"] for d in deployments}
    assert any(d["rollback_of"] is not None for d in deployments)


def test_staging_is_reachable_and_separate_from_production(tool: DeploymentsTool) -> None:
    parsed = json.loads(tool.run(_input(environment="staging")).content)
    assert parsed["environment"] == "staging"
    assert all(d["environment"] == "staging" for d in parsed["deployments"])


def test_output_is_deterministic_across_calls(tool: DeploymentsTool) -> None:
    assert tool.run(_input()).content == tool.run(_input()).content


def test_environment_with_no_recorded_deployments_raises_tool_execution_error(
    tmp_path: Path,
) -> None:
    only_production = {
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
    fixture = tmp_path / "deployments.json"
    fixture.write_text(json.dumps(only_production), encoding="utf-8")
    tool = DeploymentsTool(fixture_path=fixture)

    with pytest.raises(ToolExecutionError, match="no deployments recorded") as caught:
        tool.run(_input(environment="staging"))
    assert caught.value.context.get("known_environments") == "production"


@pytest.mark.parametrize(
    "bad_environment",
    ["prod", "dev", "Production", "../etc/passwd", "production/../x", "/etc/passwd", "", " "],
)
def test_anything_but_the_closed_environment_values_is_rejected(bad_environment: str) -> None:
    with pytest.raises(ValidationError):
        DeploymentsInput.model_validate({"environment": bad_environment, "reason": "r"})


def test_run_never_touches_the_filesystem(
    tool: DeploymentsTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        del args, kwargs
        msg = "DeploymentsTool.run() must not touch the filesystem"
        raise AssertionError(msg)

    monkeypatch.setattr("builtins.open", forbidden)
    assert json.loads(tool.run(_input()).content)["environment"] == "production"


def test_input_requires_a_reason() -> None:
    with pytest.raises(ValidationError):
        DeploymentsInput.model_validate({"environment": "production"})
