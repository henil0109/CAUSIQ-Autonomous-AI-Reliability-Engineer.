"""The Git artifact substrate: a static fixture of commit history, loaded into
validated in-memory structures (P1.4, ADR-0009 amendment).

Maturity: hardened.

`causiq.dq_substrate`'s sibling for Git commit history, not an extension of
it: ADR-0009 decided each artifact source gets its own small loader following
the first one's shape. This module knows only repositories and their commits -
nothing about deployments. The deployment fixture is authored independently
and never derived from this one; whether a deployed commit sha exists here is
checked by a test over the two committed fixtures, not by this loader.

**The security property** (identical to every other artifact substrate): a
model-supplied value can never become a filesystem path. The fixture is read
from `DEFAULT_GIT_FIXTURE_PATH`, a constant; every lookup
(`GitRepositoryIndex.get`) is a plain `dict` lookup keyed by a string that has
already passed `GitCommitsInput`'s pattern validation.

Deliberately small: commit sha, parent, author name, timestamp, subject,
branch, and the changed files with a change type. No diffs, no author email,
no line counts - nothing an investigation here needs.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic import ValidationError as PydanticValidationError

from causiq.errors import ConfigurationError

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

DEFAULT_GIT_FIXTURE_PATH = REPO_ROOT / "fixtures" / "artifacts" / "git" / "commits.json"

#: A full, lowercase 40-hex git object name.
SHA_PATTERN: Final = r"^[0-9a-f]{40}$"

GitChangeType = Literal["added", "modified", "deleted", "renamed"]


def _require_timezone(value: datetime) -> datetime:
    """Every Git timestamp must be timezone-aware - a naive one would make
    cross-source timeline correlation ambiguous."""
    if value.tzinfo is None:
        msg = "Git fixture timestamps must be timezone-aware"
        raise ValueError(msg)
    return value


class GitFileChange(BaseModel):
    """One file touched by one commit. Immutable, facts only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    change_type: GitChangeType


class GitCommit(BaseModel):
    """One commit. Immutable, facts only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sha: str = Field(pattern=SHA_PATTERN)
    #: The history is bounded to what the fixture holds, so a parent may
    #: legitimately name a commit older than anything listed.
    parent_sha: str | None = Field(default=None, pattern=SHA_PATTERN)
    author: str = Field(min_length=1)
    committed_at: datetime
    subject: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    files: tuple[GitFileChange, ...] = Field(min_length=1)

    _validate_committed_at = field_validator("committed_at")(_require_timezone)


class GitRepository(BaseModel):
    """One repository's bounded commit history. Commits are held newest first
    regardless of the order they were authored in the file, so every lookup
    returns the same deterministic ordering."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    repository: str = Field(min_length=1)
    commits: tuple[GitCommit, ...] = Field(min_length=1)

    @field_validator("commits")
    @classmethod
    def _unique_shas_newest_first(cls, value: tuple[GitCommit, ...]) -> tuple[GitCommit, ...]:
        shas = [commit.sha for commit in value]
        if len(shas) != len(set(shas)):
            msg = "a Git repository in the fixture contains a duplicate commit sha"
            raise ValueError(msg)
        return tuple(sorted(value, key=lambda commit: commit.committed_at, reverse=True))


class GitFixture(BaseModel):
    """The whole committed Git fixture: every repository it describes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    repositories: tuple[GitRepository, ...] = Field(min_length=1)

    @field_validator("repositories")
    @classmethod
    def _repository_names_are_unique(
        cls, value: tuple[GitRepository, ...]
    ) -> tuple[GitRepository, ...]:
        names = [repo.repository for repo in value]
        if len(names) != len(set(names)):
            msg = "the Git fixture contains a duplicate repository name"
            raise ValueError(msg)
        return value


def load_git_fixture(path: Path = DEFAULT_GIT_FIXTURE_PATH) -> GitFixture:
    """Read, parse, and validate the committed Git fixture.

    Raises `causiq.errors.ConfigurationError` for anything wrong with the
    fixture itself - a startup-shaped failure, never something a model's tool
    call could trigger, since `path` is never derived from a request.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        msg = f"could not read the Git fixture at {path}"
        raise ConfigurationError(msg, path=str(path)) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        msg = f"the Git fixture at {path} is not valid JSON"
        raise ConfigurationError(msg, path=str(path)) from exc
    try:
        return GitFixture.model_validate(data)
    except PydanticValidationError as exc:
        msg = f"the Git fixture at {path} does not match the expected structure"
        raise ConfigurationError(msg, path=str(path), problems=str(exc)) from exc


class GitRepositoryIndex:
    """An in-memory, validated index of the Git fixture, keyed by repository
    name - the only thing `causiq.tools.git.GitCommitsTool.run()` consults."""

    def __init__(self, fixture: GitFixture) -> None:
        self._repositories: dict[str, GitRepository] = {
            repo.repository: repo for repo in fixture.repositories
        }

    @classmethod
    def load(cls, path: Path = DEFAULT_GIT_FIXTURE_PATH) -> Self:
        return cls(load_git_fixture(path))

    def get(self, repository: str) -> GitRepository | None:
        """The repository named `repository`, or `None` for a miss - never
        raises, matching every other artifact index."""
        return self._repositories.get(repository)

    def repository_names(self) -> frozenset[str]:
        """Every repository name this index holds - used to help the model
        self-correct after an unknown lookup."""
        return frozenset(self._repositories)
