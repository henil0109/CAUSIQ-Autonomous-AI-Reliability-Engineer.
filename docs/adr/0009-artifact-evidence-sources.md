# ADR-0009 — Artifact evidence sources: one Tool per source, no new abstraction layer

**Status:** Accepted
**Date:** 2026-09-24
**Requirements served:** 7 (software incident investigation), 8 (data engineering / DQ
investigation, P1 half), 9 (evidence-backed RCA)

## Context

Phase 0 has exactly one evidence source (`query_warehouse`, ADR-0007). Phase 1's exit criterion
is solving three distinct seeded incident classes, which requires evidence from systems the
warehouse tool cannot see: Airflow, dbt, git, deployment records, and data-quality results
(`EvidenceSource`'s own docstring reserved these names since P0.3, deliberately undeclared until
their tools existed). P1.1 is the first slice: prove that a *non-warehouse* source can flow
through the existing P0 machinery - `Investigator`, `ToolExecutor`, `authz`, `EvidenceLedger`,
`AuditJournal`, citation validation - without changing any of it, using Airflow as the
representative case.

## Decision

**Each evidence source sits behind its own `Tool` implementation.** This is not a new decision;
it restates ADR-0003's integration path ("each evidence source sits behind a tool... swapping the
implementation is a new adapter behind the same tool contract; the agent layer does not change")
and applies it to a source that isn't the warehouse. Concretely, for P1.1:

- `src/causiq/tools/airflow.py` — `AirflowRunsInput(ToolInput)` + `AirflowDagRunsTool`, structured
  exactly like `causiq.tools.warehouse.WarehouseQueryInput`/`QueryWarehouseTool`: a `ToolSpec`
  declaring `permission`, `mutating`, `risk`, `source`, `timeout_seconds`; a typed input model; a
  `run()` that returns `ToolOutput` and touches nothing else.
- `src/causiq/artifact_substrate.py` — the fixture-loading counterpart to
  `causiq.evidence_substrate`, but for a static, already-committed JSON file rather than a
  database that must be *built*. Owns exactly three things: locate the fixed fixture path, parse
  and pydantic-validate it, and build an in-memory `AirflowDagIndex`.
- `EvidenceSource.AIRFLOW` — the only new domain change. `DBT`, `GIT`, `DEPLOYMENT`, and
  `DATA_QUALITY` remain undeclared until their own tools land, exactly as the enum's docstring has
  said since P0.3.
- `Permission.ARTIFACTS_READ` — already declared in P0.3, unused until now. Every P1 artifact
  source shares this one permission; sources are distinguished by `EvidenceSource`/tool name for
  attribution, not by a separate permission each. A read is a read; the security-relevant
  distinction P0 already draws is read vs. write (`WAREHOUSE_READ`/`WAREHOUSE_WRITE`), not
  warehouse vs. Airflow vs. dbt.

**Explicitly not introduced:** an `ArtifactTool` base class, a `SourceAdapter` framework, a
`SourceRegistry`, an `EvidenceSourceManager`, or any generic artifact abstraction layer. The
existing `Tool` protocol (`tools/base.py`) already *is* the source contract — it says nothing
warehouse-specific, and `ToolExecutor`/`ToolRegistry`/`authz.authorize`/`EvidenceLedger` already
treat it as the only contract that matters. A base class or framework with exactly one concrete
user (`AirflowDagRunsTool`) would be premature generality with no second user to validate its
shape against - the same reasoning P0.6 used to defer a shared `ArtifactFixtureTool` mixin until a
second source tool exists to justify it. When P1.2 adds a second source, whatever genuinely
duplicates between the two tools gets extracted then, informed by two real implementations rather
than a guess.

### The filesystem-path-injection guard

The one security property this ADR states explicitly, because it is the one genuinely new risk a
file-backed (rather than SQL-backed) tool introduces: **a model-supplied string must never become
a filesystem path.** Two independent layers enforce it, neither alone sufficient:

1. **Structural.** `AirflowDagIndex` is built once, at tool construction, from
   `DEFAULT_AIRFLOW_FIXTURE_PATH` - a constant, never a value derived from a request. Every
   subsequent lookup (`AirflowDagRunsTool.run()` → `AirflowDagIndex.get(dag_id)`) is a plain
   `dict.get`. There is no line of code, anywhere in this path, that joins, formats, or resolves a
   `Path` from `dag_id`. A hostile string cannot reach the filesystem because there is no code path
   by which any string reaches the filesystem after construction.
2. **Schema-level, defense in depth.** `AirflowRunsInput.dag_id` is constrained by
   `causiq.tools.airflow.DAG_ID_PATTERN` (`^[A-Za-z0-9_-]{1,200}$`) - excluding `/`, `\`, `.`, and
   whitespace outright, stricter than real Airflow's own naming rules. This means a path-traversal
   or absolute-path-shaped argument is rejected by `ToolExecutor`'s existing input-validation gate
   (`ToolResultStatus.INVALID_INPUT`) before `run()` is ever called - the same "reject before
   execution" discipline `sql_policy.py` applies to SQL, applied here to a simpler, closed
   identifier space instead of a query language.

An **unknown but well-formed** `dag_id` (one that matches the pattern but isn't in the fixture) is
a different, ordinary case: `AirflowDagIndex.get()` returns `None`, `run()` raises the existing
`causiq.errors.ToolExecutionError`, and `ToolExecutor` classifies it as `ToolResultStatus.FAILED` -
audited, no evidence recorded. No new error taxonomy member exists or is needed; this is exactly
the path a failed `query_warehouse` call already takes.

### Cross-source correlation without changing `Evidence`

P1's incident classes require reasoning about *when* a fact occurred in the source system (a task's
execution date), not merely when Causiq collected it (`Evidence.collected_at`). Rather than adding
a field to the hardened, 100%-covered `Evidence` model, each source's own `content` carries its
own event timestamps - `AirflowDagRun.execution_date`/`start_date`/`end_date` are already present
in every Airflow evidence record's JSON content, exactly as `raw.orders.order_ts` already is inside
`query_warehouse` results. The model correlates timing by reading data it already has, the same way
it already does for the warehouse. `Evidence`, `EvidenceRequest`, `Hypothesis`, `Incident`, and
`Analysis` all required zero changes for P1.1 - confirmed by inspection before this ADR was written,
not assumed.

## Alternatives considered

**A generic `ArtifactSource` protocol distinct from `Tool`, with tools adapting to it.** Rejected:
it would duplicate `Tool`'s existing responsibilities (permission, schema, evidence source tag) for
no behavioral gain, and `ToolExecutor` would need to know about two contracts instead of one.

**A per-source `Permission` (`AIRFLOW_READ`, `DBT_READ`, ...).** Rejected for now: P1's artifact
sources carry identical risk (read-only, low-risk metadata), so a finer-grained permission buys no
security distinction yet, only more enum members to keep in sync across every future read-only
tool. Worth revisiting once P5's mutating remediation tools exist alongside these and a real case
for finer read scopes appears.

**Loading the fixture per-call instead of once at construction.** Rejected: there is no live system
to poll - the fixture is static and committed - so re-reading it on every call would be pure
overhead with no correctness benefit, and would reopen the (structurally already-closed) question
of whether a call-time value could ever influence which file gets read.

## Consequences

**Positive.** `Investigator`, `ToolExecutor`, `authz.decision`, `evidence.ledger`, and
`audit.journal` needed zero changes - confirmed by `git diff` showing none of those files touched.
A second source tool (P1.2+) follows this same pattern with no architectural decision left to
relitigate.

**Negative.** Every new source needs its own small loader module (`artifact_substrate.py`'s
pattern, not yet shared code) until a second concrete tool justifies extracting the common parts.
This is an accepted, deliberate cost - see "Alternatives considered."

**Guard against drift.** If a second artifact tool (P1.2) finds itself copy-pasting real logic from
`artifact_substrate.py` rather than merely following its shape, that is the trigger to extract a
shared loader - not before.

## How we test it

`tests/unit/test_artifact_substrate.py` - fixture loading, determinism (two loads produce
byte-identical content), and rejection of malformed JSON, malformed structure, naive timestamps,
unknown states, and duplicate `dag_id`s. `tests/unit/test_airflow_tool.py` - the tool's own
contract: valid lookup, deterministic output, unknown-DAG failure, and a parametrized set of
path-traversal/absolute-path/malformed `dag_id` shapes proving schema-level rejection, plus an
empirical test that severs `open()` entirely and proves both a successful and a failing lookup
never touch it. `tests/integration/test_airflow_evidence.py` - the same three cases
(`test_inc001_agent_investigation.py`'s pattern) through the real `ToolExecutor`/`authz`/
`EvidenceLedger`/`AuditJournal`, plus a coexistence test proving the warehouse and Airflow tools
share one registry cleanly and a schema-stability test proving adding a second tool doesn't change
the first tool's own emitted schema or break `ToolRegistry.schema_digest()`'s determinism.

## Review script

*"Airflow is a `Tool`, exactly like the warehouse - nothing downstream of the registry knows or
cares that this one reads a JSON file instead of a SQL database. The one new risk a file-backed
tool introduces - a model turning a string into a path - is closed twice over: there's no code path
that ever builds a path from the model's input at all, and the input schema rejects anything
path-shaped before that code would even run."*

## Amendment (2026-09-29, during P1.2)

dbt followed exactly the pattern this ADR describes, confirming it generalizes rather than being
an Airflow-specific accident: `src/causiq/dbt_substrate.py` (a new sibling loader, not a merge
into `artifact_substrate.py`) and `src/causiq/tools/dbt.py` (`DbtRunResultsTool`, `source=
EvidenceSource.DBT`, `permission=Permission.ARTIFACTS_READ` - the same shared permission, no new
one). The one deliberate divergence: dbt's real `unique_id` grammar
(`<resource_type>.<package>.<name>`) needs dots, so `DbtRunResultsInput`'s pattern
(`^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$`) permits single dots between segments where Airflow's
excludes them entirely - it still cannot produce `..`, a leading/trailing dot, or any path
separator, so the path-injection guarantee holds identically. No new abstraction, error type,
`RunState`, or `AuditEventType` was needed. `EvidenceSource.DBT` is now delivered; `GIT` and
`DEPLOYMENT` remain undeclared until their own tools land.

## Amendment (2026-09-29, during P1.3)

Data quality followed the same pattern a third time: `src/causiq/dq_substrate.py` (a third sibling
loader - the "guard against drift" note above was reconsidered at this point and no shared base
class was extracted, because the three loaders' actual duplication - a few lines of JSON parsing
and a `ConfigurationError`-wrapping try/except - remains smaller than a shared abstraction would
cost in indirection) and `src/causiq/tools/dq.py` (`DqCheckResultsTool`, `source=
EvidenceSource.DATA_QUALITY`, `permission=Permission.ARTIFACTS_READ`). `DqCheckResultsInput`
reused Airflow's identifier pattern (`^[A-Za-z0-9_-]{1,200}$`) rather than dbt's dotted one - DQ
check names are conventionally simple identifiers, not namespaced.

This milestone also exercised the pattern's first real multi-source consumer: `INC-002`
(`fixtures/incidents/INC-002.json`) is investigated using all four tools
(`query_warehouse`/`query_airflow_runs`/`query_dbt_run_results`/`query_dq_check_results`) in one
run, through the unmodified `Investigator`/`ToolExecutor`/citation-validation path -
`tests/integration/test_inc002_agent_investigation.py` is the proof. `EvidenceSource.DATA_QUALITY`
is now delivered; `GIT` and `DEPLOYMENT` remain undeclared until their own tools land (P1.4).

## Amendment (2026-12-07, during P1.4)

Git and deployment records followed the pattern a fourth and fifth time: sibling loaders
`src/causiq/git_substrate.py` and `src/causiq/deployment_substrate.py`, and tools
`src/causiq/tools/git.py` (`GitCommitsTool`, `source=EvidenceSource.GIT`) and
`src/causiq/tools/deployments.py` (`DeploymentsTool`, `source=EvidenceSource.DEPLOYMENT`), both
`permission=Permission.ARTIFACTS_READ`, `mutating=False`. `EvidenceSource.GIT` and `DEPLOYMENT`
are now delivered. Two points worth recording:

- **Lookup keys.** Git is keyed by repository name (the same identifier pattern as Airflow's
  `dag_id`). Deployments are keyed by *environment*, a closed `Literal["production", "staging"]`
  rather than a service name, because the incident question is "what shipped to production around
  the failure?" and a service key would hand the model the culprit. A closed enum cannot be a path.
  Both tools return the whole bounded history for their key, like the other three: no date range,
  no filters.
- **Independence.** The Git and deployment fixtures are authored separately and neither loader
  knows the other exists; that a deployment names a commit present in the Git fixture is asserted
  by an integration test over the two committed files, never by generating one from the other.
- **Schema history is not a tool.** The Phase 1 plan deferred this decision. `INC-003` needs "does
  the table have the column the error names?", and `query_warehouse` already answers that through
  `information_schema.columns`; a migration's *existence* is visible in a commit's changed files.
  No migration-execution evidence exists, and none is invented.

The "guard against drift" note was reconsidered again: the five loaders now repeat a few dozen
lines of identical read/parse/validate boilerplate each. That duplication is real but still
shallow, the hardened loaders were deliberately not refactored in P1.4, and the question is left
to the P1.7 ADR consolidation.


## Amendment (2026-12-07, Phase 1 closure): the shared-loader question is closed

**Question left open.** Five artifact sources now each have their own substrate loader
(`artifact_substrate.py`, `dbt_substrate.py`, `dq_substrate.py`, `git_substrate.py`,
`deployment_substrate.py`) and tool, and the "guard against drift" above says to extract a shared
loader once a later tool copies real logic rather than a shape. P1.4 deferred the question to the
Phase 1 closure review.

**Decision: keep the five loaders separate. Do not extract a shared helper or base class.**

**What is actually duplicated.** Inspected at Phase 1 close, per module: the read / parse /
validate function (about 20 lines, differing only in the noun in three error messages), a
five-line `_require_timezone` validator, a one-line `REPO_ROOT`, and a small index class (a `dict`
built once, `load`, `get`, a names accessor). The tools' `run()` bodies share a similar
lookup-or-raise shape. That is mechanical boilerplate, roughly a quarter of each ~160-line module.
Everything else in each module - the pydantic models, their validators and the index semantics
(Git is newest-first and unique by sha; deployments are keyed by environment, newest first, with
`rollback_of` resolution; dbt and Airflow have their own result shapes) - differs and cannot be
shared.

**Why not extract.**
- **The saving is small and the abstraction is not free.** A shared `load(path, model, label)`
  plus a generic index would remove perhaps 25 lines per module while adding a generic type under
  strict mypy, one more module that five hardened, 100%-covered files depend on, and parametrized
  error text that existing tests pin.
- **It would weaken the property each file states about itself.** Every loader documents and
  enforces, in one readable place, that a model-supplied string never becomes a filesystem path
  (a constant fixture path, a `dict.get`). Moving the reading code elsewhere splits that argument
  across two files for no gain in safety.
- **No harm from drift has occurred.** Across five sources there has been no defect traced to the
  loaders diverging. The trigger in this ADR was copying *logic*; what is copied is boilerplate
  that encodes no policy.
- **Refactoring hardened modules at the close of a phase** adds risk without adding capability,
  against the project's rule that every new component needs a concrete requirement.

**Reopen if** any one of these happens: a sixth artifact source is added; a cross-cutting change
must be applied identically to three or more loaders (for example a fixture size limit or a shared
error context); or a defect is traced to the loaders having diverged. If reopened, extract a
single plain function, not a base class, and keep each module's path-injection statement in
place.

The earlier amendment's note that the duplication "is left to the P1.7 ADR consolidation" is
resolved by this decision. Status remains Accepted.
