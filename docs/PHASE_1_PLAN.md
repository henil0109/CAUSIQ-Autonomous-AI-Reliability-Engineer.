# Causiq — Phase 1 Evidence Surface Plan

**Phase:** P1 — Full Evidence Surface
**Status:** Approved — P1.1, P1.2, P1.3, the P1.3.1 operator-surface fix, P1.4 (git + deployment evidence + `INC-003`), P1.6 (`INC-004`) and P1.7 (cross-incident regression and closure review) complete - **Phase 1 is closed (§14)**; Phase 2 not started
**Depends on:** `ENGINEERING_CONTRACT.md` v1.0, `PHASE_0_PLAN.md` (Phase 0 complete, P0.1–P0.7)
**Last updated:** 2026-12-07

---

## 1. The Phase 1 Thesis

Phase 0 proved the architecture on one incident, one tool, one evidence source. That was a
deliberate simplification, not a design ceiling: `EvidenceSource`, `Permission.ARTIFACTS_READ`,
`Hypothesis`, and the `Tool` protocol were all already shaped in P0.3/P0.4 to carry more sources
without changing. Phase 1 exercises that headroom for real, by adding the evidence surface a real
data/software reliability investigation actually needs - Airflow, dbt, git, deployment records,
schema history, data-quality results - and by seeding three *distinct* incident classes so a
single incident's prompt can no longer be quietly overfit.

**Review script:** *"Phase 0 answers 'can this system make a claim it cannot back up?' Phase 1
answers a harder question: does the architecture that enforces that actually generalize past the
one tool and one incident it was proven on, or did P0 quietly bake in warehouse-shaped
assumptions? P1.1 is the test of that - a second, differently-shaped evidence source, through the
same unmodified machinery."*

## 2. P1 Exit Criterion

Per `ENGINEERING_CONTRACT.md` §12 (Requirement Traceability, Phase roadmap):

> Agent solves 3 distinct seeded incident classes with correct, cited root causes.

"Solves" means: the agent reaches `RunState.COMPLETED`, its `Analysis.root_cause` matches the
seeded (never-encoded-as-data) true cause, and every citation resolves against real evidence
collected that run — the same bar `INC-001` already met in Phase 0, applied three times, across
different evidence combinations.

## 3. The Three Seeded Incident Classes

All three are now delivered (`INC-002`, `INC-003`, `INC-004`). This section fixes the target shape
they were built toward, so each milestone followed a known, reviewed design rather than
improvising per-milestone.

Across all three, the Phase 0 discipline holds unchanged: fixtures plant **facts only** — no field
named `root_cause`, no causal conclusion encoded as data. The true cause must be a *derivable
relationship between planted facts* (a timestamp alignment, a status change, a query result),
exactly like `INC-001`'s `revenue_daily` filter defect.

### Class A — Pipeline / freshness failure — **solved by `INC-002` (P1.3)**

- **Symptom:** a warehouse table has not refreshed on schedule; no error is visible in application
  logs.
- **Evidence combination:** Airflow (a task failed or never ran) → dbt (the dependent model run is
  absent or skipped) → warehouse (the table's max timestamp/partition is frozen) → DQ (a freshness
  check fires).
- **Causal shape:** an *absence* — something that should have run did not, and the consequence is
  observed two systems downstream.
- **Distinguishing skill:** noticing a negative (nothing happened) and connecting it across
  systems that are never directly compared by default.

### Class B — Deployment / schema incompatibility — **solved by `INC-003` (P1.4)**

- **Symptom:** writes into a table begin failing (or silently corrupting) starting at a specific
  time, with no upstream volume change.
- **Evidence combination:** deployment record (pins the timestamp) → git commit (names the
  schema-relevant change) → schema history → warehouse evidence (failure onset aligned to the
  deploy timestamp).
- **Causal shape:** a *hard failure* with a precise timestamp anchor across systems that have no
  Airflow/dbt involvement at all.
- **Distinguishing skill:** precise temporal correlation — the failure must align with the exact
  deploy time, not merely "some code changed at some point."

### Class C — Transformation / data-quality regression — **solved by `INC-004` (P1.6)**

- **Symptom:** a model's values are wrong; the model's own scheduled runs report success.
- **Evidence combination:** git commit (a transformation-logic change) → dbt (the run
  *succeeded* — a ruling-out citation, not a confirming one) → DQ (a reconciliation/bounds check
  fails) → warehouse (the discrepancy, independently re-derivable — the same "re-execute by hand"
  property as `INC-001`).
- **Causal shape:** *silent* — nothing fails at the pipeline level; only a downstream check and
  the data itself reveal the regression.
- **Distinguishing skill:** citing evidence that rules a cause out (the successful dbt run) as
  part of the argument, and tracing a symptom back to a specific commit rather than stopping at
  "the logic is wrong."
- **As delivered (P1.6):** `INC-004` demonstrates this class with the warehouse, dbt, git and
  deployment tools - **without a DQ reconciliation tool**. The data-quality tool models a
  freshness check only, and nothing in the investigation needs a second check shape: the warehouse
  re-derives the discrepancy itself (§13). The DQ step in the sketch above was a target shape, not
  a requirement.

Each class exercises a different failure signature (absence / hard failure / silent regression)
and a different evidence combination, so solving all three is evidence the architecture
generalizes rather than evidence the agent memorized one shape.

## 4. Evidence Sources

| Source | `EvidenceSource` member | Status | Tool |
|---|---|---|---|
| Warehouse | `WAREHOUSE` | Delivered, P0.5 | `query_warehouse` |
| Airflow | `AIRFLOW` | **Delivered, P1.1** | `query_airflow_runs` |
| dbt | `DBT` | **Delivered, P1.2** | `query_dbt_run_results` |
| Data-quality results | `DATA_QUALITY` | **Delivered, P1.3** | `query_dq_check_results` |
| Git | `GIT` | **Delivered, P1.4** | `query_git_commits` |
| Deployment records | `DEPLOYMENT` | **Delivered, P1.4** | `query_deployments` |
| Schema history | *(no source of its own)* | **Decided, P1.4** | `information_schema` through `query_warehouse` (plus a commit's changed migration files); no further tool (§12) |

Every source is a `Tool` (ADR-0009). `Permission.ARTIFACTS_READ` is the one shared read
permission across every non-warehouse source — sources are attributed by `EvidenceSource`/tool
name, not by a separate permission each.

## 5. Milestone Sequence

| Milestone | Adds | Unlocks |
|---|---|---|
| **P1.1** | Airflow tool + artifact-fixture substrate + ADR-0009 | Proves the pattern generalizes past the warehouse |
| **P1.2** | dbt `run_results.json` tool | Second source; still no full incident wired |
| **P1.3** | DQ-results tool + `analytics.model_refresh_log` warehouse extension + `INC-002` + integration test (**this milestone, complete**) | First of the 3 required incident-class proofs (Class A) — **met** |
| **P1.3.1** | Operator-surface fix: `ARTIFACTS_READ` for the runner identity, a per-incident dry-run script (`INC-001`, `INC-002`), and fail-closed for any incident without one (**complete**) | The CLI now investigates `INC-002` with all four sources instead of reporting `INC-001`'s root cause |
| **P1.4** | Git tool + deployment tool + `INC-003` (fixtures, warehouse tables, dry-run script, integration tests) (**complete**) | Second of the 3 required incident-class proofs (Class B) — **met** |
| P1.5 | *Absorbed into P1.4* — `INC-003` and the schema-history decision were delivered there | — |
| **P1.6** | `INC-004` fixtures + integration test, reusing the warehouse, dbt, git and deployment tools; no new tool, source, permission or enum member (**complete**) | Third proof (Class C) — P1 exit criterion met |
| **P1.7** | Cross-incident regression gate over all four incidents, this document finalized, the ADR-0009 loader decision, final P1 acceptance review (**complete - §14**) | Phase close |

Each milestone is scoped to be independently reviewable and committable, matching the discipline
Phase 0's sub-phases (P0.1–P0.7) already established.

## 6. P1.1 Scope

**Delivered:** evidence-source contract proof + deterministic fixture framework + one
representative Airflow source adapter.

**What P1.1 deliberately does not do:**

- Wire a complete seeded incident. `INC-002` (Class A) needs dbt and DQ evidence too — that is
  P1.3.
- Add a second source (dbt, git, deployment, DQ).
- Introduce any shared "artifact tool base class" — see ADR-0009's "Alternatives considered" and
  the guard-against-drift note: extracted only once a second tool would otherwise duplicate real
  code.
- Touch `Investigator`, `ToolExecutor`, `authz/decision.py`, `evidence/ledger.py`,
  `audit/journal.py`, or any P0 security invariant. `runner.py` gained exactly one line
  registering the new tool.

### Files delivered

- `fixtures/artifacts/airflow/dag_runs.json` — static, hand-authored, deterministic (fixed
  timestamps, no `RANDOM()`/`NOW()`/`UUID()`-equivalent, no `root_cause` field).
- `src/causiq/artifact_substrate.py` — fixture loading, pydantic validation, in-memory
  `AirflowDagIndex`.
- `src/causiq/tools/airflow.py` — `AirflowRunsInput`, `AirflowDagRunsTool` (`query_airflow_runs`).
- `src/causiq/domain/enums.py` — `EvidenceSource.AIRFLOW` added; `DBT`/`GIT`/`DEPLOYMENT`/
  `DATA_QUALITY` remain undeclared.
- `src/causiq/runner.py` — `AirflowDagRunsTool()` registered alongside `QueryWarehouseTool` in
  `build_registry()`.
- `tests/unit/test_artifact_substrate.py`, `tests/unit/test_airflow_tool.py`,
  `tests/integration/test_airflow_evidence.py` — substrate determinism/rejection, tool contract
  and input-safety, and real-executor evidence/authorization/failure behavior respectively.
- `docs/adr/0009-artifact-evidence-sources.md` — the design record.

## 7. P1.1 Acceptance Criteria

- **P1.1-AC-1** `query_airflow_runs` is registered; its emitted schema is byte-stable across calls
  (`ToolRegistry.schema_digest()` unchanged across two calls), and adding it does not change the
  warehouse tool's own emitted schema.
- **P1.1-AC-2** An authorized call for a real `dag_id` produces a verified `Evidence` record with
  `source == EvidenceSource.AIRFLOW`, correct `agent_id`, and the original request/response
  preserved verbatim.
- **P1.1-AC-3** An identity lacking `ARTIFACTS_READ` is denied (`TOOL_DENIED`, audited), and
  produces no evidence.
- **P1.1-AC-4** A path-traversal- or absolute-path-shaped `dag_id` is rejected at the input-schema
  level (`ToolResultStatus.INVALID_INPUT`), never reaching `run()`.
- **P1.1-AC-5** An unknown but well-formed `dag_id` fails cleanly (`ToolResultStatus.FAILED`,
  audited, no evidence) — no new error taxonomy member.
- **P1.1-AC-6** Fixture loading is deterministic (two loads produce byte-identical content), and
  malformed JSON / malformed structure / naive timestamps / unknown states / duplicate `dag_id`s
  are all rejected at load time.
- **P1.1-AC-7** Coverage gates hold: ≥85% overall, 100% on `domain/`, `evidence/`, `authz/`,
  `tools/` (including the new `tools/airflow.py`).
- **P1.1-AC-8** `ruff`/`mypy --strict` clean; no new third-party dependency.
- **P1.1-AC-9** Every pre-existing Phase 0 test continues passing unmodified; the offline suite
  remains network-free and API-key-free by default.

## 8. Explicit Deferrals

Listing these is as important as the scope itself — each is deferred for a stated reason.
*(Recorded at P1.1. The dbt, DQ, git and deployment tools and the three incidents were delivered
later - §5 holds the delivered state; the multi-agent, observability, evaluation, remediation and
deployment rows remain deferred beyond Phase 1.)*

| Not building yet | Why not yet |
|---|---|
| dbt, git, deployment, DQ tools | P1.2–P1.4. One source proves the pattern; the rest follow it without re-litigating the design. |
| A shared artifact-tool base class | No second concrete tool exists yet to validate its shape against (ADR-0009). |
| `INC-002`/`INC-003`/`INC-004` | *(delivered in P1.3, P1.4 and P1.6; kept as a record of the original deferral.)* |
| A per-source `Permission` (e.g. `AIRFLOW_READ`) | No security distinction it would buy yet; revisit at P5 if mutating remediation tools change the calculus. |
| A sixth tool for "schema history" | Decided at P1.4: not needed — `information_schema` is already readable through `query_warehouse` (§12). |
| Multi-agent orchestration, A2A, MCP | P2/P6. |
| OpenTelemetry, Langfuse exporters | P3. The `Tracer` port and span vocabulary already exist (P0.4); only the exporter is deferred. |
| Evaluation harness, LLM-as-Judge | P4. |
| Remediation planning, approval workflow execution | P5. The approval *gate* already exists and is tested (P0, AC-8). |
| Docker/ECS/Kubernetes | P7. |

## 9. Security Invariants Preserved

Confirmed by inspection, not merely asserted (`git diff --stat` shows none of these files changed
by P1.1):

- **I1 — no claim without evidence.** `validate_citations`/`require_valid_citations` unchanged;
  Airflow evidence resolves exactly like warehouse evidence.
- **I2 — evidence is immutable and attributable.** `Evidence`/`EvidenceRequest`/`digest`/`verify()`
  unchanged; Airflow evidence is verified the same way.
- **I3 — the model never touches a system directly.** `AirflowDagRunsTool` is reached only through
  `ToolRegistry`/`ToolExecutor`, exactly like every other tool.
- **I4 — read is default; write is granted and requires human approval.**
  `AirflowDagRunsTool.spec.mutating` is `False`; no P1.1 tool is mutating, so the approval gate
  (already proven in P0, AC-8) has nothing new to gate yet.
- `ToolExecutor` remains the single tool-execution boundary; `authz.authorize` remains the single
  authorization decision point; `EvidenceLedger` remains the only evidence-creation path;
  citation validation, budget enforcement, and the audit lifecycle are all unchanged.
- No source adapter may, and none does, bypass any of the above — `AirflowDagRunsTool.run()`
  touches only its own in-memory fixture index, never the ledger, the journal, or the filesystem
  based on model input (ADR-0009).

---

## 10. Definition of Done for P1.1

- [x] `AirflowDagRunsTool` registered and reachable via `runner.build_registry()`
- [x] All P1.1-AC-1 … AC-9 pass
- [x] ADR-0009 committed
- [x] This document committed
- [x] Every pre-existing Phase 0 test still passes, unmodified
- [x] No P0 security-relevant module (`agents/`, `tools/executor.py`, `tools/registry.py`,
      `authz/`, `evidence/`) touched
- [x] Reviewed and committed

P1.2 (`DbtRunResultsTool`) followed this same pattern and is also complete. P1.3
(`DqCheckResultsTool` + `analytics.model_refresh_log` + `INC-002`) closed the first of the three
required incident-class proofs — `Investigator`, `ToolExecutor`, `ToolRegistry`, `authz`,
`EvidenceLedger`, and `evidence/ledger.py` all remained unmodified through all three milestones.
P1.4 (`GitCommitsTool`, `DeploymentsTool`, `INC-003`) then closed the second class (§12).

## 11. P1.3.1 — Operator Surface Reliability

P1.3 proved `INC-002` through the library layer, but the `causiq` operator path had three defects
in `runner.py`, found in the 2026-12-07 audit: the runner identity held `WAREHOUSE_READ` only (so
the Airflow, dbt and data-quality tools were denied), the single dry-run script was written for
`INC-001`, and nothing checked that a script matched its incident - so
`causiq investigate INC-002 --dry-run` reported `completed` with `INC-001`'s root cause.

Delivered, in `runner.py` only (`Investigator`, `ToolExecutor`, `authz`, `EvidenceLedger`, the
domain models and the fixtures are unchanged):

- `_AGENT_PERMISSIONS = {WAREHOUSE_READ, ARTIFACTS_READ}` - read-only; no write permission.
- `_DRY_RUN_SCRIPTS`, an incident-id -> script-factory table with scripts for `INC-001` and
  `INC-002`. The `INC-002` script uses all four sources and cites the evidence ids the ledger
  minted, read back from the conversation.
- `build_model_client(..., incident_id=...)` is required and raises `ConfigurationError` (CLI exit
  code `2`) for a dry run with no script, before any registry, warehouse or artifact is touched.
  There is no default script.

Tests: `tests/integration/test_runner_dry_run_incidents.py` (the shipped scripts through the real
runner), plus additions to `tests/unit/test_runner.py` and `tests/unit/test_cli.py`.

## 12. P1.4 — Git + Deployment evidence and INC-003

Delivered, through the unmodified `Investigator`, `ToolExecutor`, `ToolRegistry`, `authz`,
`EvidenceLedger` and citation validation (the only domain change is two new `EvidenceSource`
members, `GIT` and `DEPLOYMENT`; the two golden schemas that embed that enum were regenerated):

- **`query_git_commits(repository)`** (`tools/git.py`, `git_substrate.py`,
  `fixtures/artifacts/git/commits.json`) - one repository's bounded commit history, newest first:
  sha, parent, author, commit time, subject, branch and changed files (path + change type).
- **`query_deployments(environment)`** (`tools/deployments.py`, `deployment_substrate.py`,
  `fixtures/artifacts/deployments/deployments.json`) - every deployment to `production` or
  `staging`, across services, newest first: id, service, repository, version, deployed commit
  sha, start/finish, status (`succeeded`/`failed`/`rolled_back`) and `rollback_of`. The key is the
  environment, not a service, because "what shipped to production?" is the question an incident
  asks first and a service key would require already knowing the culprit.
- Both are `ARTIFACTS_READ`, `mutating=False`, fixture-backed (no `git`, no network, no deployment
  system), and follow ADR-0009's per-source loader pattern. No new permission, base class or
  abstraction; `_AGENT_PERMISSIONS` is unchanged.
- **`INC-003`** (`fixtures/incidents/INC-003.json`; symptoms only - it names no service, commit or
  cause) with two additive warehouse tables, `raw.shipment_events` (no `carrier_code` column) and
  `raw.shipment_ingest_log`. The Git, deployment and warehouse fixtures are each authored by
  hand and none is derived from another. The shipped dry run makes four calls (ingest-log
  summary, the table's columns via `information_schema`, production deployments, the
  `shipment-writer` commits) across three sources and concludes with six cited claims.
- **What the investigation does not claim.** Nothing in the evidence shows whether or why migration
  0042 was applied - there is no migration-execution record - and nothing records which service
  owns `raw.shipment_events`. The analysis states both under `limitations` and names no reason
  for the missing column.
- **Fixture coherence.** Because the fixtures are independent, `tests/integration/
  test_inc003_agent_investigation.py` checks that every deployed commit exists in the Git
  fixture and that the scenario timeline is coherent; the loaders themselves never import each
  other.
- **Guard.** `tests/unit/test_runner.py` derives the incident list from `fixtures/incidents/` and
  requires a dry-run script for every fixture (and no script without a fixture).

Phase 1 was closed by P1.7 (§14), which also settled whether the five near-identical artifact
loaders warrant a shared helper: they do not (ADR-0009, closure amendment).

## 13. P1.6 — INC-004: a silent transformation regression (Class C)

Delivered with no new source module, tool, permission, enum member, dependency or abstraction:
`INC-004` is fixtures, additive warehouse tables, one dry-run script and tests, through the
unmodified `Investigator`, `ToolExecutor`, `ToolRegistry`, `authz`, `EvidenceLedger` and citation
validation. The golden schemas did not change.

- **Scenario** (`fixtures/incidents/INC-004.json`, symptoms only): `analytics.invoice_summary_daily`
  reports a `total_billed_usd` above the raw invoice totals from business date 2026-09-03; the
  model's dbt runs succeed and upstream invoice volume is unchanged. The fixture names no
  service, commit, join or cause.
- **Independently authored facts.** Warehouse (`raw.invoices`, `raw.invoice_tax_lines`,
  `analytics.invoice_summary_daily` with a `loaded_at` column); dbt (a new model, one 03:00 run a
  day, all `success`); deployments (analytics-models on 09-01 and 09-03, billing-api on 09-03);
  Git (analytics-models and billing-api commits; no diffs). None is generated from another;
  `tests/integration/test_inc004_agent_investigation.py` checks that they agree.
- **Timeline (UTC).** The deployment finished 2026-09-03 10:46. The 09-03 03:00 dbt run is
  *before* it; the 09-04 03:00 run is the first *after* it. A run at 03:00 on day D+1 materializes
  business date D at 03:01, so the first incorrect partition is business date **09-03**, whose
  `loaded_at` is **09-04 03:01** - business date and materialization time are different facts, and
  the analysis never says the 09-03 03:00 run executed the new code.
- **Investigation.** Five calls over four sources: summary against raw by business date; the raw
  layer and its tax-line multiplicity; the model's dbt runs; production deployments; the
  `analytics-models` commits. The excess equals `amount x (tax lines - 1)` per invoice - the
  signature of a join fan-out.
- **Alternatives handled.** The earlier analytics-models deployment (a macro change) is followed
  by correct partitions; the same-morning billing-api deployment cannot be separated by timing but
  the raw layer is unchanged; the newest analytics-models commit (docs) was never deployed; and
  every dbt run succeeded, which rules out an execution failure without establishing correctness.
- **What the analysis does not claim.** Git carries no diff, so the exact SQL change is not
  available; the join fan-out is inferred from warehouse data and the commit's changed model path,
  the file-to-model link is a naming-convention inference, and dbt records do not state which
  commit a run executed. Confidence is `MEDIUM`.
- **Shared fixtures.** The fixtures were extended additively. `INC-001`/`INC-002` evidence is
  byte-identical (pinned by a test). `INC-003`'s `query_deployments("production")` evidence now
  also lists INC-004's three deployments, all earlier than its onset; its RCA, claims, confidence
  and limitations are unchanged (tested). The git fixture is at its 12-commit bound.
- **Local warehouse.** `fixtures/warehouse/seed.sql` gained three tables, so an existing
  `var/warehouse/inc001.duckdb` needs `uv run python scripts/seed_warehouse.py --force` before an
  `INC-004` CLI dry run.


## 14. P1.7 — Cross-incident regression and Phase 1 closure

A validation milestone: no source, test, fixture or behaviour changed. It re-ran the whole system
at commit `6dee004` and audited each incident independently of the existing tests.

### Regression acceptance (all four incidents, shipped dry-run scripts, real stack)

| Incident | Class | Evidence (sources) | Claims | Confidence | Limitations |
|---|---|---|---|---|---|
| `INC-001` | silent data change | 3 (warehouse) | 3 | high | none stated |
| `INC-002` | absence / freshness | 4 (Airflow, DQ, dbt, warehouse) | 4 | high | none stated |
| `INC-003` | hard failure after a deployment (B) | 4 (deployments, git, warehouse) | 6 | high | stated |
| `INC-004` | silent transformation regression (C) | 5 (dbt, deployments, git, warehouse) | 8 | medium | stated |

For every incident the audit confirmed: the run `COMPLETED`; every evidence record belongs to its
own run and verifies its digest; every claim cites evidence minted in that run, and every
collected record is cited; a fabricated citation (final turn replaced, tool calls kept) ends the
run `FAILED` with `analysis.rejected` and no `analysis.validated`; no incident's conclusion
contains another's markers; a warehouse-only identity has every artifact call denied with no
evidence recorded; each audit journal is contiguous, starts `run.started`, ends `run.ended`, and
balances `tool.authorized` / `evidence.recorded` against the evidence; two runs are byte-identical
(journal and result record); the result record round-trips; and the human and `--json` CLI both
exit 0 with the persisted record unchanged (`INC-999` and a keyless live run exit 2).
`INC-001`/`INC-002` evidence is pinned byte-identical to its pre-`INC-004` form; `INC-003`'s
conclusion is unchanged although its deployment evidence now lists `INC-004`'s deployments.

Gates, identical to the P1.6 baseline: 767 passed / 3 live tests skipped; 100% coverage (1,921
statements, and 100% on `domain`, `evidence`, `authz`, `tools`); ruff, ruff format and strict mypy
clean.

### ADR-0009: the shared-loader question

Decided: **keep the five loaders separate; extract nothing.** See the closure amendment in
`docs/adr/0009-artifact-evidence-sources.md` for the rationale and the conditions that would
reopen it.

### Phase 1 acceptance checklist

| Criterion | Status |
|---|---|
| **Exit (Engineering Contract §12):** the agent solves 3 distinct seeded incident classes with correct, cited root causes | **Met** - Class A `INC-002`, Class B `INC-003`, Class C `INC-004` (plus `INC-001` from Phase 0). *Under the Phase 0 definition: with the model scripted and the harness real - see "Carried forward".* |
| "Solves" = `COMPLETED`, root cause matches the seeded cause, every citation resolves (§2) | Met, asserted per incident |
| Fixtures plant facts only; no `root_cause` or conclusion encoded as data | Met - each incident fixture is tested to be symptoms-only; the root cause is derived from independently authored facts |
| Evidence sources: warehouse, Airflow, dbt, DQ, git, deployments | Delivered (six tools, one shared `ARTIFACTS_READ`) |
| Schema history | Decided at P1.4: no tool; `information_schema` via `query_warehouse` plus a commit's changed files |
| I1 no claim without evidence | Held - citation validation unchanged; fabricated citations rejected for all four incidents |
| I2 evidence immutable and attributable | Held - digests verified for every record |
| I3 the model never touches a system directly | Held - every source is a `Tool` behind `ToolRegistry`/`ToolExecutor`; no model string becomes a path |
| I4 read by default, write granted | Held - every Phase 1 tool is `mutating=False`; write attempts are rejected |
| I5 every run is bounded | Held - budgets unchanged and enforced |
| I6 reproducible offline | Held - fixtures plus an injected model; byte-identical runs; no network in dry runs |
| I7 auditable | Held - contiguous journals reconstruct each run |
| I8 failure is a first-class outcome | Held - `INCONCLUSIVE` and `FAILED` paths are exercised |
| `Investigator`, `ToolExecutor`, `ToolRegistry`, `authz`, `EvidenceLedger` unmodified by Phase 1 | Held; the only domain change was two `EvidenceSource` members (P1.4) |
| Quality gates | Met - see above |

### Carried forward (not defects; none blocks closing Phase 1)

- **Real-model performance is unmeasured.** The Phase 1 incident proofs script the model; they
  prove the harness (tools, authorization, ledger, citation checking, audit), not how often a real
  Claude reaches these root causes. That is the evaluation harness (P4); the live-API test remains
  opt-in.
- **No shared incident-timeline object.** The contract's "correlate on an incident timeline" is
  met by each source's own event timestamps inside its evidence and the model's reasoning over
  them (ADR-0009, "Cross-source correlation without changing `Evidence`"). Whether a dedicated
  timeline structure is warranted is a question for Phase 2's context management, not a Phase 1
  gap.
- **`INC-001` and `INC-002` state no limitations.** Their scripted analyses carry none, so the CLI
  shows no limitations section for them; `INC-003` and `INC-004` do. Left as is.
- **Fixture bounds.** The git fixture is at its 12-commit bound; adding a commit needs a
  deliberate change to that bound.
- **Local warehouse.** `var/warehouse/inc001.duckdb` must be rebuilt with
  `seed_warehouse.py --force` after the seed changes (P1.3, P1.4, P1.6).
- `docs/PHASE_0_PLAN.md` was not edited by Phase 1; its unchecked boxes remain out of scope by an
  earlier decision.
