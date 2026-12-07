"""The deployment-records artifact substrate: a static fixture of deployments,
loaded into validated in-memory structures (P1.4, ADR-0009 amendment).

Maturity: hardened.

`causiq.git_substrate`'s sibling, and just as independent of it: this module
knows deployments (which service, which environment, which version and commit
sha, when, with what outcome) and nothing about Git. The deployment fixture is
authored by hand and never derived from the Git fixture.

**The security property** (identical to every other artifact substrate): a
model-supplied value can never become a filesystem path. The fixture is read
from `DEFAULT_DEPLOYMENT_FIXTURE_PATH`, a constant, and every lookup is a plain
`dict` lookup keyed by a closed `Environment` value.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError

from causiq.errors import ConfigurationError

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

DEFAULT_DEPLOYMENT_FIXTURE_PATH = (
    REPO_ROOT / "fixtures" / "artifacts" / "deployments" / "deployments.json"
)

#: A full, lowercase 40-hex git object name (the deployed commit).
SHA_PATTERN: Final = r"^[0-9a-f]{40}$"

#: The closed set of environments a deployment can target.
Environment = Literal["production", "staging"]

#: A deployment's outcome. `rolled_back` means it went live and was then
#: reverted by a later deployment (named by that deployment's `rollback_of`).
DeploymentStatus = Literal["succeeded", "failed", "rolled_back"]


def _require_timezone(value: datetime) -> datetime:
    """Every deployment timestamp must be timezone-aware."""
    if value.tzinfo is None:
        msg = "deployment fixture timestamps must be timezone-aware"
        raise ValueError(msg)
    return value


class DeploymentRecord(BaseModel):
    """One deployment of one service to one environment. Immutable, facts only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    deployment_id: str = Field(min_length=1)
    service: str = Field(min_length=1)
    repository: str = Field(min_length=1)
    environment: Environment
    version: str = Field(min_length=1)
    commit_sha: str = Field(pattern=SHA_PATTERN)
    started_at: datetime
    finished_at: datetime
    status: DeploymentStatus
    #: The earlier deployment this one reverted, if it was a rollback.
    rollback_of: str | None = None

    _validate_started_at = field_validator("started_at")(_require_timezone)
    _validate_finished_at = field_validator("finished_at")(_require_timezone)

    @model_validator(mode="after")
    def _finishes_after_it_starts(self) -> DeploymentRecord:
        if self.finished_at < self.started_at:
            msg = "a deployment cannot finish before it starts"
            raise ValueError(msg)
        return self


class DeploymentFixture(BaseModel):
    """The whole committed deployment fixture."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    deployments: tuple[DeploymentRecord, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _ids_are_unique_and_rollbacks_resolve(self) -> DeploymentFixture:
        ids = [record.deployment_id for record in self.deployments]
        if len(ids) != len(set(ids)):
            msg = "the deployment fixture contains a duplicate deployment_id"
            raise ValueError(msg)
        for record in self.deployments:
            if record.rollback_of is not None and record.rollback_of not in ids:
                msg = "a deployment's rollback_of names a deployment not in the fixture"
                raise ValueError(msg)
        return self


def load_deployment_fixture(
    path: Path = DEFAULT_DEPLOYMENT_FIXTURE_PATH,
) -> DeploymentFixture:
    """Read, parse, and validate the committed deployment fixture.

    Raises `causiq.errors.ConfigurationError` for anything wrong with the
    fixture itself - a startup-shaped failure, never reachable from a request.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        msg = f"could not read the deployment fixture at {path}"
        raise ConfigurationError(msg, path=str(path)) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        msg = f"the deployment fixture at {path} is not valid JSON"
        raise ConfigurationError(msg, path=str(path)) from exc
    try:
        return DeploymentFixture.model_validate(data)
    except PydanticValidationError as exc:
        msg = f"the deployment fixture at {path} does not match the expected structure"
        raise ConfigurationError(msg, path=str(path), problems=str(exc)) from exc


class DeploymentIndex:
    """An in-memory, validated index of the deployment fixture, keyed by
    environment. Each environment's deployments are held newest first (by
    start time, then id), so every lookup returns one deterministic ordering -
    the only thing `causiq.tools.deployments.DeploymentsTool.run()` consults."""

    def __init__(self, fixture: DeploymentFixture) -> None:
        by_environment: dict[str, list[DeploymentRecord]] = {}
        for record in fixture.deployments:
            by_environment.setdefault(record.environment, []).append(record)
        self._by_environment: dict[str, tuple[DeploymentRecord, ...]] = {
            environment: tuple(
                sorted(records, key=lambda r: (r.started_at, r.deployment_id), reverse=True)
            )
            for environment, records in by_environment.items()
        }

    @classmethod
    def load(cls, path: Path = DEFAULT_DEPLOYMENT_FIXTURE_PATH) -> Self:
        return cls(load_deployment_fixture(path))

    def get(self, environment: str) -> tuple[DeploymentRecord, ...] | None:
        """Every deployment to `environment`, newest first, or `None` if the
        fixture holds none - never raises."""
        return self._by_environment.get(environment)

    def environments(self) -> frozenset[str]:
        """Every environment this index holds deployments for."""
        return frozenset(self._by_environment)
