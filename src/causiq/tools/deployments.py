"""`query_deployments` - the fifth non-warehouse investigation tool (P1.4).

Maturity: hardened.

Trust boundary, following `causiq.tools.dq`'s stated pattern exactly (ADR-0009
has the full design basis, amended to cover this source):

    model -> Tool Registry -> Tool Executor -> Authorization -> query_deployments
          -> DeploymentIndex (causiq.deployment_substrate - in-memory only)

The lookup key is the deployment *environment*, a closed two-value choice
(`production` / `staging`) rather than a service name: "what shipped to
production around the failure?" is the first question an incident asks, and
looking up by service would require the investigator to already know the
culprit. The key is a closed enum, so it can never be a filesystem path; `run()`
is a `dict` lookup against an index built once from a fixed fixture path. This
tool changes nothing, deploys nothing, and calls no deployment system: it reads
a committed fixture.

It never touches the evidence ledger or the audit journal: `run()` returns a
`ToolOutput`; the executor is the only code that turns it into `Evidence`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from pydantic import Field

from causiq.authz import Permission
from causiq.deployment_substrate import (
    DEFAULT_DEPLOYMENT_FIXTURE_PATH,
    DeploymentIndex,
    Environment,
)
from causiq.domain.enums import EvidenceSource, RiskLevel
from causiq.errors import ToolExecutionError
from causiq.tools.base import ToolInput, ToolOutput, ToolSpec, canonical_json

DEFAULT_TIMEOUT_SECONDS: Final = 5.0


class DeploymentsInput(ToolInput):
    """Arguments for `query_deployments`: one closed environment value."""

    environment: Environment = Field(
        description="The deployment environment: 'production' or 'staging'.",
    )


class DeploymentsTool:
    """Read-only lookup of every recorded deployment to one environment."""

    def __init__(
        self,
        name: str = "query_deployments",
        *,
        fixture_path: Path = DEFAULT_DEPLOYMENT_FIXTURE_PATH,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._index = DeploymentIndex.load(fixture_path)
        self._spec = ToolSpec(
            name=name,
            description=(
                "Look up the deployment history of one environment, across all "
                "services, newest first. Returns each deployment's id, service, "
                "repository, version, deployed commit sha, start and finish "
                "times, status (succeeded, failed or rolled_back), and which "
                "deployment it rolled back, if any. A failed deployment did not "
                "go live. State a clear reason: what you expect this to show "
                "and why."
            ),
            permission=Permission.ARTIFACTS_READ,
            mutating=False,
            risk=RiskLevel.LOW,
            source=EvidenceSource.DEPLOYMENT,
            timeout_seconds=timeout_seconds,
        )

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    @property
    def input_model(self) -> type[ToolInput]:
        return DeploymentsInput

    def run(self, payload: ToolInput) -> ToolOutput:
        """Look up `payload.environment` in the in-memory index.

        Raises `causiq.errors.ToolExecutionError` if the fixture holds no
        deployments for that (valid) environment; the executor classifies that
        as an ordinary tool failure, audits it, and records no evidence.
        """
        assert isinstance(payload, DeploymentsInput)
        deployments = self._index.get(payload.environment)
        if deployments is None:
            known = ", ".join(sorted(self._index.environments())) or "(none)"
            msg = f"no deployments recorded for environment {payload.environment!r}"
            raise ToolExecutionError(msg, environment=payload.environment, known_environments=known)

        content = canonical_json(
            {
                "environment": payload.environment,
                "deployments": [record.model_dump(mode="json") for record in deployments],
            }
        )
        return ToolOutput(content=content, content_type="application/json")


__all__ = ["DeploymentsInput", "DeploymentsTool"]
