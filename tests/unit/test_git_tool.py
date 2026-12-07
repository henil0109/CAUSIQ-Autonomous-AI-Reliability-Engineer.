"""`GitCommitsTool` - the tool's own contract, in isolation (P1.4)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from causiq.authz import Permission
from causiq.domain import EvidenceSource, RiskLevel
from causiq.errors import ToolExecutionError
from causiq.tools.git import GitCommitsInput, GitCommitsTool

pytestmark = pytest.mark.unit


@pytest.fixture
def tool() -> GitCommitsTool:
    return GitCommitsTool()


def _input(**overrides: object) -> GitCommitsInput:
    payload: dict[str, object] = {"repository": "shipment-writer", "reason": "investigate"}
    payload.update(overrides)
    return GitCommitsInput.model_validate(payload)


def test_spec_declares_artifacts_read_and_is_not_mutating(tool: GitCommitsTool) -> None:
    assert tool.spec.permission == Permission.ARTIFACTS_READ
    assert tool.spec.mutating is False
    assert tool.spec.source == EvidenceSource.GIT
    assert tool.spec.risk == RiskLevel.LOW
    assert tool.spec.name == "query_git_commits"
    assert tool.spec.timeout_seconds > 0


def test_input_model_is_git_commits_input(tool: GitCommitsTool) -> None:
    assert tool.input_model is GitCommitsInput


def test_valid_lookup_returns_the_repository_history_newest_first(tool: GitCommitsTool) -> None:
    output = tool.run(_input())
    assert output.content_type == "application/json"
    assert output.truncated is False

    parsed = json.loads(output.content)
    assert parsed["repository"] == "shipment-writer"
    commits = parsed["commits"]
    assert len(commits) >= 1
    assert {"sha", "parent_sha", "author", "committed_at", "subject", "branch", "files"} <= set(
        commits[0]
    )
    times = [commit["committed_at"] for commit in commits]
    assert times == sorted(times, reverse=True)
    assert {"path", "change_type"} == set(commits[0]["files"][0])


def test_output_never_carries_diffs_or_emails(tool: GitCommitsTool) -> None:
    content = tool.run(_input()).content
    assert "@" not in content
    assert '"diff"' not in content
    assert '"email"' not in content


def test_output_is_deterministic_across_calls(tool: GitCommitsTool) -> None:
    assert tool.run(_input()).content == tool.run(_input()).content


def test_other_repositories_are_also_reachable(tool: GitCommitsTool) -> None:
    parsed = json.loads(tool.run(_input(repository="checkout-web")).content)
    assert parsed["repository"] == "checkout-web"


def test_unknown_but_well_formed_repository_raises_tool_execution_error(
    tool: GitCommitsTool,
) -> None:
    with pytest.raises(ToolExecutionError, match="no repository named"):
        tool.run(_input(repository="not-a-real-repo"))


def test_unknown_repository_error_names_the_repositories_that_do_exist(
    tool: GitCommitsTool,
) -> None:
    with pytest.raises(ToolExecutionError) as caught:
        tool.run(_input(repository="not-a-real-repo"))
    assert "shipment-writer" in str(caught.value.context.get("known_repositories", ""))


@pytest.mark.parametrize(
    "hostile_repository",
    [
        "../etc/passwd",
        "../../secrets",
        "..\\..\\windows\\system32",
        "/etc/passwd",
        "C:\\Windows\\System32",
        "a/b",
        "a\\b",
        "repo with spaces",
        "repo\nname",
        "repo;name",
        "repo.name",
        "",
    ],
)
def test_path_traversal_and_malformed_repositories_are_rejected_at_the_schema_level(
    hostile_repository: str,
) -> None:
    with pytest.raises(ValidationError):
        GitCommitsInput.model_validate({"repository": hostile_repository, "reason": "r"})


def test_run_never_touches_the_filesystem(
    tool: GitCommitsTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empirical proof, not just an inference from reading the code."""

    def forbidden(*args: object, **kwargs: object) -> None:
        del args, kwargs
        msg = "GitCommitsTool.run() must not touch the filesystem"
        raise AssertionError(msg)

    monkeypatch.setattr("builtins.open", forbidden)
    assert json.loads(tool.run(_input()).content)["repository"] == "shipment-writer"
    with pytest.raises(ToolExecutionError):
        tool.run(_input(repository="not-a-real-repo"))


def test_overlong_repository_is_rejected() -> None:
    with pytest.raises(ValidationError):
        GitCommitsInput.model_validate({"repository": "a" * 201, "reason": "r"})


def test_valid_repository_shapes_are_accepted() -> None:
    for value in ("shipment-writer", "checkout_web", "a", "a_b-c", "A1_2"):
        assert (
            GitCommitsInput.model_validate({"repository": value, "reason": "r"}).repository == value
        )


def test_input_requires_a_reason() -> None:
    with pytest.raises(ValidationError):
        GitCommitsInput.model_validate({"repository": "shipment-writer"})
