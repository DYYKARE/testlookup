# Testing and release verification

[Documentation home](../README.md)

The repository combines behavior tests, architecture/contract guards, browser tests and deployment checks. A passing unit suite cannot establish deployed queue connectivity or model accuracy. What the documentation checks cover is in [verification](../maintainers/verification.md).

## Test map

| Layer | Location and purpose | Typical command |
|---|---|---|
| Backend unit/regression | `backend/tests`, mocked services and targeted local databases | From backend: `python -m pytest tests -m 'not integration and not live'` |
| Backend integration/live | `backend/tests/integration`, live-tagged tests | Run selected tests only with their explicitly configured disposable services |
| Frontend unit | Colocated Vitest tests under `frontend/src` | `npm test` from frontend |
| Frontend type/build | TypeScript and Vite | `npm run type-check`, `npm run build` |
| Browser E2E | `frontend/tests`, Playwright configs | `npm run test:e2e:ci` or explicitly configured live target |
| CLI | `cli/tests` | `python -m pytest cli/tests` with CLI installed |
| Client SDK | `client/tests` and language-specific packages | Python pytest plus each language's build/test instructions |
| MCP | `mcp/tests` | `python -m pytest mcp/tests` with MCP dependencies |
| Architecture ratchets | `scripts/quality_gate.py`, baseline files and self-tests | `python scripts/quality_gate.py` |
| Image/deployment | `scripts/release`, Compose/Kustomize contracts | `python scripts/release/check_image_drift.py` |
| Documentation | Generated references, links, schemas and Mermaid | [maintenance commands](../maintainers/maintenance.md) |
| AI quality | Agent/decision eval suites, manifests and golden fixtures | Select the exact offline/mock/live evaluator; preserve provenance |

Backend pytest sets `TESTING=true`, disables OTel and supplies a non-routable placeholder DB URL when unset. This allows imports; it does not create a real database or prove every test is service-free. Integration/live markers are assigned by config/hooks. Inspect fixtures before running large suites against any external infrastructure. Separate SDK/MCP/CLI test runs can avoid Python import-path collisions.

## High-value regression scenarios

Ingestion should test duplicate/concurrent delivery, malformed and empty reports, expanded archive limits, cross-project denial, source identity collision, partially rejected rows and parameter-boundary batch sizes. Live flows should test missing completion, multiple API processes, auth revocation, ordered fan-out, materialization recovery and producer retry.

Agent tests should cover frozen plan/authority changes, lease loss, checkpoint eligibility, budget/deadline handling, child queue starvation, cancellation, bounded retries and deterministic terminal report behavior. Report tests should cover rejected/superseded authority, pending draft exceptions, export/search/notification/MCP consumers and review changes before delayed delivery.

Release/test management tests should cover evidence floors, aggregation denominators, attribution windows, current-decision uniqueness, stale overrides, lifecycle concurrency and tenant boundaries. Test happy-path responses alongside negative credential/scope/stale-version cases; source-text guards alone are not a substitute for behavior.

## AI-native pilot verification

The pilot covers evidence-first failure triage, grounded Draft review, and
Jenkins intake with advisory release evidence. Use disposable projects and
deterministic provider fixtures in PR checks. Record the role, project,
provider mode, source SHA, applicable flags and outcome for each check.

| Workflow | Focused verification | Candidate evidence |
|---|---|---|
| Failure triage | `backend/tests/test_triage_evidence.py`, `TriageEvidencePanel.test.tsx`, `triage-evidence.spec.ts` and `TL-AI-002` | Read a failed test from its persisted run, verify scope and provenance, and exercise unavailable history without starting a model call. |
| Grounded Draft | RAG project-scope tests, lifecycle review integration, `TL-TCM-002`, `TL-TCM-003` and `reviewed-generation-draft.spec.ts` | Read the saved Draft and citations after reload. Use two authorized actors to exercise disposition and the separate case lifecycle. Hold one admitted generation across a pause and confirm a fresh request is refused. |
| Jenkins and releases | CLI upload and release commands, advisory read service tests and `TL-CLI-004`/`TL-CLI-005`/`TL-GATE-003` | Reconcile the exact receipt and commit, exercise conflicting replay, revoke the upload key while its receipt is pending, and compare stored release decisions across complete, missing, stale and mismatched evidence. |

For advisory run comparison, run the labelled backend cases
(`backend/tests/test_run_advisory.py`), the brief unit test
(`frontend/src/components/runs/runAdvisoryBrief.test.ts`), the browser copy brief
cases (`frontend/tests/ci-e2e/run-compare-advisory.spec.ts`) and `TL-FLAKY-002`
(`e2e-runner/live/test_run_compare_advisory.py`). For the signal review summary,
run `backend/tests/test_pilot_signal_review.py`. The
[advisory evidence guide](../architecture/advisory-run-evidence.md) records what each
signal and insufficient result means.

Run focused frontend specs under the CI Playwright configuration. That lane uses
mocked API data and verifies client behavior. Run the disposable release
campaign using verified upstream image digests after merge. Use the checked-in
fixture providers and the release runner's existing promotion result.

Record the same-candidate regression, upgrade and disable/recovery evidence
with its image and manifest digests. Confirm the sealed profile with prestaged
weights and permitted platform storage, then separately test the model-unavailable
state. Use frozen pilot data and owner-approved thresholds for model quality,
latency, cost and reviewer effort. Qualification and pilot enablement each
require their own evidence on the intended build and profile. Use the
[pilot evidence packet](../../e2e-runner/README.md#prepare-the-pilot-evidence-packet)
to check matching artifacts and recorded recovery outcomes. The checker requires
a first-attempt pass of `TL-AI-002`, `TL-CLI-004`, `TL-CLI-005`,
`TL-DEPLOY-001`, `TL-GATE-003`, `TL-TCM-001`, `TL-TCM-002` and `TL-TCM-003` in
the same results.

## CI and deployment evidence

[CI workflow](../../.github/workflows/ci.yml) runs multiple jobs including quality ratchets, image pin/drift checks, package tests/builds and docs validation. Release and deployment workflows have separate credentials, image/provenance and environment requirements. Some expensive queue/large-ingestion proofs are manually selectable workflow inputs; their existence does not imply they run on every commit.

For a release, identify the exact source SHA, images/digests, migration head, selected deployment topology, worker queue proof and full representative ingest → persist → analysis → review → report journey. Archive evidence with timestamps and environment, and state mock/offline vs live provider clearly. Evidence recorded for an earlier SHA is not proof for a new one.
