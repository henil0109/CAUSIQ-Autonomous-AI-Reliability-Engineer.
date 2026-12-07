"""The deployment-records artifact substrate - loading, validating, and
indexing a static, committed fixture (P1.4)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from causiq.deployment_substrate import (
    DEFAULT_DEPLOYMENT_FIXTURE_PATH,
    DeploymentFixture,
    DeploymentIndex,
    load_deployment_fixture,
)
from causiq.errors import ConfigurationError

pytestmark = pytest.mark.unit


def _digest_of(fixture: DeploymentFixture) -> str:
    return hashlib.sha256(fixture.model_dump_json().encode("utf-8")).hexdigest()


_SHA = "c" * 40


def _record(deployment_id: str = "dep_1", **overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "deployment_id": deployment_id,
        "service": "svc",
        "repository": "svc",
        "environment": "production",
        "version": "v1",
        "commit_sha": _SHA,
        "started_at": "2026-09-01T10:00:00+00:00",
        "finished_at": "2026-09-01T10:05:00+00:00",
        "status": "succeeded",
        "rollback_of": None,
    }
    record.update(overrides)
    return record


def _write(tmp_path: Path, *records: dict[str, object]) -> Path:
    path = tmp_path / "deployments.json"
    path.write_text(json.dumps({"deployments": list(records)}), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Deterministic loading (I6)
# --------------------------------------------------------------------------- #
def test_valid_fixture_loads() -> None:
    fixture = load_deployment_fixture()
    assert isinstance(fixture, DeploymentFixture)
    assert {r.environment for r in fixture.deployments} == {"production", "staging"}
    assert {"succeeded", "failed", "rolled_back"} == {r.status for r in fixture.deployments}


def test_loading_twice_produces_byte_identical_content() -> None:
    first = load_deployment_fixture()
    second = load_deployment_fixture()
    assert first == second
    assert _digest_of(first) == _digest_of(second)


def test_default_fixture_path_points_at_a_real_committed_file() -> None:
    assert DEFAULT_DEPLOYMENT_FIXTURE_PATH.is_file()
    assert DEFAULT_DEPLOYMENT_FIXTURE_PATH.name == "deployments.json"


def test_loading_does_not_write_or_modify_anything(tmp_path: Path) -> None:
    copy_path = tmp_path / "deployments.json"
    copy_path.write_bytes(DEFAULT_DEPLOYMENT_FIXTURE_PATH.read_bytes())
    before_mtime = copy_path.stat().st_mtime_ns
    before_bytes = copy_path.read_bytes()
    load_deployment_fixture(copy_path)
    assert copy_path.stat().st_mtime_ns == before_mtime
    assert copy_path.read_bytes() == before_bytes


def test_committed_fixture_plants_facts_only() -> None:
    text = DEFAULT_DEPLOYMENT_FIXTURE_PATH.read_text(encoding="utf-8").lower()
    assert "root_cause" not in text
    assert "caused" not in text


# --------------------------------------------------------------------------- #
# Rejection of malformed input
# --------------------------------------------------------------------------- #
def test_malformed_json_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="not valid JSON"):
        load_deployment_fixture(path)


def test_missing_file_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="could not read"):
        load_deployment_fixture(tmp_path / "does_not_exist.json")


def test_wrong_top_level_shape_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "wrong.json"
    path.write_text(json.dumps({"not_deployments": []}), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="does not match the expected structure"):
        load_deployment_fixture(path)


def test_empty_deployments_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_deployment_fixture(_write(tmp_path))


@pytest.mark.parametrize("bad_sha", ["abc123", "C" * 40, "z" * 40, "c" * 39, ""])
def test_malformed_commit_sha_is_rejected(tmp_path: Path, bad_sha: str) -> None:
    with pytest.raises(ConfigurationError):
        load_deployment_fixture(_write(tmp_path, _record(commit_sha=bad_sha)))


def test_naive_timestamp_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_deployment_fixture(_write(tmp_path, _record(started_at="2026-09-01T10:00:00")))
    with pytest.raises(ConfigurationError):
        load_deployment_fixture(_write(tmp_path, _record(finished_at="2026-09-01T10:05:00")))


def test_unknown_environment_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_deployment_fixture(_write(tmp_path, _record(environment="qa")))


def test_unknown_status_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_deployment_fixture(_write(tmp_path, _record(status="pending")))


def test_unknown_field_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_deployment_fixture(_write(tmp_path, _record(root_cause="never as data")))


def test_a_deployment_that_finishes_before_it_starts_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="finish before it starts"):
        load_deployment_fixture(_write(tmp_path, _record(finished_at="2026-09-01T09:00:00+00:00")))


def test_duplicate_deployment_id_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="duplicate deployment_id"):
        load_deployment_fixture(_write(tmp_path, _record("dup"), _record("dup")))


def test_rollback_of_must_name_a_deployment_in_the_fixture(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="rollback_of"):
        load_deployment_fixture(_write(tmp_path, _record("a", rollback_of="ghost")))


def test_a_resolving_rollback_of_is_accepted(tmp_path: Path) -> None:
    fixture = load_deployment_fixture(
        _write(tmp_path, _record("a", status="rolled_back"), _record("b", rollback_of="a"))
    )
    assert len(fixture.deployments) == 2


# --------------------------------------------------------------------------- #
# The in-memory index
# --------------------------------------------------------------------------- #
def test_index_lists_an_environments_deployments_newest_first() -> None:
    production = DeploymentIndex.load().get("production")
    assert production is not None
    started = [record.started_at for record in production]
    assert started == sorted(started, reverse=True)
    assert all(record.environment == "production" for record in production)


def test_index_orders_by_start_time_independent_of_file_order(tmp_path: Path) -> None:
    older = _record("older", started_at="2026-09-01T10:00:00+00:00")
    newer = _record(
        "newer", started_at="2026-09-02T10:00:00+00:00", finished_at="2026-09-02T10:05:00+00:00"
    )
    index = DeploymentIndex.load(_write(tmp_path, older, newer))
    production = index.get("production")
    assert production is not None
    assert [r.deployment_id for r in production] == ["newer", "older"]


def test_index_returns_none_for_an_environment_with_no_deployments(tmp_path: Path) -> None:
    index = DeploymentIndex.load(_write(tmp_path, _record()))
    assert index.get("staging") is None
    assert index.environments() == {"production"}
