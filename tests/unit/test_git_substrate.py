"""The Git artifact substrate - loading, validating, and indexing a static,
committed fixture (P1.4). Mirrors `test_dq_substrate.py`'s discipline."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from causiq.errors import ConfigurationError
from causiq.git_substrate import (
    DEFAULT_GIT_FIXTURE_PATH,
    GitFixture,
    GitRepositoryIndex,
    load_git_fixture,
)

pytestmark = pytest.mark.unit


def _digest_of(fixture: GitFixture) -> str:
    return hashlib.sha256(fixture.model_dump_json().encode("utf-8")).hexdigest()


_SHA_A = "a" * 40
_SHA_B = "b" * 40


def _commit(
    sha: str = _SHA_A, committed_at: str = "2026-09-01T00:00:00+00:00"
) -> dict[str, object]:
    return {
        "sha": sha,
        "parent_sha": None,
        "author": "someone",
        "committed_at": committed_at,
        "subject": "a change",
        "branch": "main",
        "files": [{"path": "src/a.py", "change_type": "modified"}],
    }


def _repo(name: str = "repo", *commits: dict[str, object]) -> dict[str, object]:
    return {"repository": name, "commits": list(commits) or [_commit()]}


def _write(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "git.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Deterministic loading (I6)
# --------------------------------------------------------------------------- #
def test_valid_fixture_loads() -> None:
    fixture = load_git_fixture()
    assert isinstance(fixture, GitFixture)
    names = {repo.repository for repo in fixture.repositories}
    assert {"shipment-writer", "checkout-web"} <= names


def test_loading_twice_produces_byte_identical_content() -> None:
    first = load_git_fixture()
    second = load_git_fixture()
    assert first == second
    assert _digest_of(first) == _digest_of(second)


def test_default_fixture_path_points_at_a_real_committed_file() -> None:
    assert DEFAULT_GIT_FIXTURE_PATH.is_file()
    assert DEFAULT_GIT_FIXTURE_PATH.name == "commits.json"


def test_fixture_is_small_and_bounded() -> None:
    """The history is a bounded scenario fixture, not a repository dump."""
    fixture = load_git_fixture()
    assert sum(len(repo.commits) for repo in fixture.repositories) <= 12


def test_loading_does_not_write_or_modify_anything(tmp_path: Path) -> None:
    copy_path = tmp_path / "commits.json"
    copy_path.write_bytes(DEFAULT_GIT_FIXTURE_PATH.read_bytes())
    before_mtime = copy_path.stat().st_mtime_ns
    before_bytes = copy_path.read_bytes()
    load_git_fixture(copy_path)
    load_git_fixture(copy_path)
    assert copy_path.stat().st_mtime_ns == before_mtime
    assert copy_path.read_bytes() == before_bytes


def test_committed_fixture_plants_facts_only() -> None:
    """No causal conclusion is encoded as data (Phase 1 plan section 3)."""
    text = DEFAULT_GIT_FIXTURE_PATH.read_text(encoding="utf-8").lower()
    assert "root_cause" not in text
    assert "caused" not in text


# --------------------------------------------------------------------------- #
# Ordering is deterministic and independent of how the file was authored
# --------------------------------------------------------------------------- #
def test_commits_are_held_newest_first_regardless_of_file_order(tmp_path: Path) -> None:
    older = _commit(_SHA_A, "2026-09-01T00:00:00+00:00")
    newer = _commit(_SHA_B, "2026-09-02T00:00:00+00:00")
    fixture = load_git_fixture(_write(tmp_path, {"repositories": [_repo("r", older, newer)]}))
    assert [c.sha for c in fixture.repositories[0].commits] == [_SHA_B, _SHA_A]


# --------------------------------------------------------------------------- #
# Rejection of malformed input
# --------------------------------------------------------------------------- #
def test_malformed_json_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="not valid JSON"):
        load_git_fixture(path)


def test_missing_file_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="could not read"):
        load_git_fixture(tmp_path / "does_not_exist.json")


def test_wrong_top_level_shape_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="does not match the expected structure"):
        load_git_fixture(_write(tmp_path, {"not_repositories": []}))


def test_empty_repositories_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_git_fixture(_write(tmp_path, {"repositories": []}))


def test_repository_with_no_commits_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_git_fixture(_write(tmp_path, {"repositories": [{"repository": "r", "commits": []}]}))


def test_commit_with_no_files_is_rejected(tmp_path: Path) -> None:
    commit = _commit()
    commit["files"] = []
    with pytest.raises(ConfigurationError):
        load_git_fixture(_write(tmp_path, {"repositories": [_repo("r", commit)]}))


@pytest.mark.parametrize("bad_sha", ["abc123", "A" * 40, "g" * 40, "a" * 39, "a" * 41, ""])
def test_malformed_sha_is_rejected(tmp_path: Path, bad_sha: str) -> None:
    with pytest.raises(ConfigurationError):
        load_git_fixture(_write(tmp_path, {"repositories": [_repo("r", _commit(bad_sha))]}))


def test_naive_timestamp_is_rejected(tmp_path: Path) -> None:
    commit = _commit(committed_at="2026-09-01T00:00:00")
    with pytest.raises(ConfigurationError):
        load_git_fixture(_write(tmp_path, {"repositories": [_repo("r", commit)]}))


def test_unknown_change_type_is_rejected(tmp_path: Path) -> None:
    commit = _commit()
    commit["files"] = [{"path": "a.py", "change_type": "teleported"}]
    with pytest.raises(ConfigurationError):
        load_git_fixture(_write(tmp_path, {"repositories": [_repo("r", commit)]}))


def test_unknown_field_is_rejected(tmp_path: Path) -> None:
    commit = _commit()
    commit["root_cause"] = "should never be encoded as data"
    with pytest.raises(ConfigurationError):
        load_git_fixture(_write(tmp_path, {"repositories": [_repo("r", commit)]}))


def test_duplicate_commit_sha_within_a_repository_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="duplicate commit sha"):
        load_git_fixture(
            _write(tmp_path, {"repositories": [_repo("r", _commit(_SHA_A), _commit(_SHA_A))]})
        )


def test_duplicate_repository_name_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="duplicate repository name"):
        load_git_fixture(_write(tmp_path, {"repositories": [_repo("dup"), _repo("dup")]}))


# --------------------------------------------------------------------------- #
# The in-memory index
# --------------------------------------------------------------------------- #
def test_index_looks_up_a_known_repository() -> None:
    repository = GitRepositoryIndex.load().get("shipment-writer")
    assert repository is not None
    assert repository.repository == "shipment-writer"


def test_index_returns_none_for_an_unknown_repository_rather_than_raising() -> None:
    assert GitRepositoryIndex.load().get("no-such-repo") is None


def test_index_reports_every_repository_name() -> None:
    assert GitRepositoryIndex.load().repository_names() == {
        "shipment-writer",
        "checkout-web",
        "analytics-models",
        "billing-api",
    }
