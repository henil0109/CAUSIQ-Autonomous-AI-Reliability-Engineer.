"""`query_git_commits` - the fourth non-warehouse investigation tool (P1.4).

Maturity: hardened.

Trust boundary, following `causiq.tools.dq`'s stated pattern exactly (ADR-0009
has the full design basis, amended to cover this source):

    model -> Tool Registry -> Tool Executor -> Authorization -> query_git_commits
          -> GitRepositoryIndex (causiq.git_substrate - in-memory only)

**The model is never trusted to turn a string into a filesystem path.**
`GitCommitsInput.repository` is constrained to a narrow identifier pattern at
the schema level (no `/`, `\\`, `.`, or whitespace), and `run()` only ever
performs a `dict`-backed lookup against an index built once, at construction,
from a fixed fixture path. This tool never runs `git`, never shells out, and
never touches a network: it reads a committed fixture, and that is all.

It never touches the evidence ledger or the audit journal: `run()` returns a
`ToolOutput`; the executor is the only code that turns it into `Evidence`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from pydantic import Field

from causiq.authz import Permission
from causiq.domain.enums import EvidenceSource, RiskLevel
from causiq.errors import ToolExecutionError
from causiq.git_substrate import DEFAULT_GIT_FIXTURE_PATH, GitRepositoryIndex
from causiq.tools.base import ToolInput, ToolOutput, ToolSpec, canonical_json

#: Repository names are simple identifiers - the same shape
#: `causiq.tools.dq.CHECK_NAME_PATTERN` uses. Excluding `/`, `\`, `.`, and
#: whitespace means no string that satisfies it could be misused as a path
#: fragment, even though `run()` never builds a path from it.
REPOSITORY_PATTERN: Final = r"^[A-Za-z0-9_-]{1,200}$"

DEFAULT_TIMEOUT_SECONDS: Final = 5.0


class GitCommitsInput(ToolInput):
    """Arguments for `query_git_commits`.

    A narrow, closed lookup like every other artifact tool: one bounded
    identifier, no query language, no filters.
    """

    repository: str = Field(
        min_length=1,
        max_length=200,
        pattern=REPOSITORY_PATTERN,
        description=(
            "The repository's name, e.g. 'shipment-writer'. "
            "Letters, digits, underscore and hyphen only."
        ),
    )


class GitCommitsTool:
    """Read-only lookup of one repository's bounded commit history."""

    def __init__(
        self,
        name: str = "query_git_commits",
        *,
        fixture_path: Path = DEFAULT_GIT_FIXTURE_PATH,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._index = GitRepositoryIndex.load(fixture_path)
        self._spec = ToolSpec(
            name=name,
            description=(
                "Look up the commit history of one named repository, newest "
                "first. Returns each commit's sha, parent sha, author, commit "
                "time, subject, branch, and the files it changed (path and "
                "change type). It shows what code changed and when - not what "
                "was deployed; use the deployment records for that. State a "
                "clear reason: what you expect this to show and why."
            ),
            permission=Permission.ARTIFACTS_READ,
            mutating=False,
            risk=RiskLevel.LOW,
            source=EvidenceSource.GIT,
            timeout_seconds=timeout_seconds,
        )

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    @property
    def input_model(self) -> type[ToolInput]:
        return GitCommitsInput

    def run(self, payload: ToolInput) -> ToolOutput:
        """Look up `payload.repository` in the in-memory index.

        Raises `causiq.errors.ToolExecutionError` for an unknown (but
        well-formed) repository; the executor classifies that as an ordinary
        tool failure, audits it, and records no evidence.
        """
        assert isinstance(payload, GitCommitsInput)
        repository = self._index.get(payload.repository)
        if repository is None:
            known = ", ".join(sorted(self._index.repository_names())) or "(none)"
            msg = f"no repository named {payload.repository!r} in the evidence substrate"
            raise ToolExecutionError(msg, repository=payload.repository, known_repositories=known)

        content = canonical_json(repository.model_dump(mode="json"))
        return ToolOutput(content=content, content_type="application/json")


__all__ = ["REPOSITORY_PATTERN", "GitCommitsInput", "GitCommitsTool"]
