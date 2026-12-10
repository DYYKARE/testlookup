# TestLookup release checks

The regression inventory covers thirteen journeys, J01 to J13. `catalogue.yaml` holds 38 case IDs across them: 24 P0 and 14 P1. With the role, format and framework expansions, a regression or full run on the disposable stack records 73 cases: 59 P0 and 14 P1. The disposable suite exercises onboarding, ingestion, triage, AI review, failure investigation, release decisions, quarantine, membership, test management, administration, search and streaming. A separate installation and rollback drill supplies the thirteenth journey. Each case has a stable ID in `catalogue.yaml`. An unexecuted required check remains visible in the release decision.

## Report ingestion coverage

| Path through TestLookup | Inputs exercised | What the check observes |
| --- | --- | --- |
| Browser upload form | JUnit XML, TestNG, NUnit 3, TRX, xUnit v2, pytest JSON, Robot XML, Playwright JSON, Cypress/Mochawesome, Allure and Cucumber JSON | Each native producer file goes through explicit format selection and automatic detection. The receipt, run, selected project, persisted names and status counts must agree. |
| Browser archive upload | ZIP of native Allure results and a multi-file selection of JUnit and Robot | The form and worker unpack the reports and materialize the expected tests. |
| CLI file upload | All 11 native formats listed above, one required result per format | The installed `testlookup upload file --wait` command returns a successful receipt. The stored build, project, leaf names and status counts must match the producer. |
| Python SDK | pytest plugin and Robot Framework listener | Real framework execution and completed build readback. |
| Java SDK | JUnit Jupiter 5, JUnit Jupiter 6 and TestNG | The release fixture loads the repository's reporter JAR in each framework. |
| JavaScript/TypeScript SDK | Jest, Mocha, Playwright, Vitest, Cypress and Cucumber.js | Each runner loads its own adapter from the locally built SDK and reports a deliberately passing and failing case. |
| Go SDK | Go testing package | A compiled test binary reports through the SDK's testing helper. |

The .NET producers generate native NUnit, TRX and xUnit files for the browser path. Producer versions, inputs and regeneration instructions are in [native report fixtures](fixtures/native/README.md). The SDK producer sources are in [reporters](reporters).

The container image prepares native dependencies during the build. To run the disposable checks from an external test host, use Node, npm, Go, JDK 17 and Maven with the Python and Playwright dependencies below, then run `python e2e-runner/reporters/prepare.py`. Keep the prepared fixtures and Cypress binary cache available to that runner. Each execution creates its own named project for readback.

## Run a disposable candidate with Podman

Use Python 3.12, PyYAML 6.0.3, Git, Podman with a working Linux engine, and a Compose provider. Use the release-manifest.json from the successful upstream main CI run for the intended full SHA. It contains source_sha, version, and digest-qualified backend, frontend and MCP references. The launcher validates it with the repository's release manifest validator. The isolated runner bundles Node 26.13.0, Python 3.12.3 and Playwright 1.64.1. The initial image build requires package registry access.

```sh
python -m pip install PyYAML==6.0.3
python e2e-runner/launch.py --env ephemeral --tier smoke --manifest /path/to/release-manifest.json --out /path/to/results/rc-smoke
python e2e-runner/launch.py --env ephemeral --tier regression --manifest /path/to/release-manifest.json --out /path/to/results/rc-regression
```

Use a new output directory each time. The launcher builds the runner, provisions a randomly named project, waits for migrations and services, completes the generated local admin's forced first sign-in, runs on the private network, and removes the project and volumes in a finally block. On Windows the engine's reported forwarded port can be unreachable for an internal network. Running the browser in the same network also tests the deployed nginx route. The checked-in Compose template is the source of the stack layout. Environment credentials are generated in a temporary directory and isolated from the user's existing deployment.

The equivalent Make command is `make e2e-release ENV=ephemeral TIER=regression TL_MANIFEST=/path/to/release-manifest.json E2E_OUT=/path/to/new-results`. Podman is the default. The deployment drill uses a second disposable stack with an independently verified previous main build. See the [upgrade drill instructions](upgrade_README.md) for baseline selection and snapshot verification.

## Run a shared target

Install the matching client and browser dependencies first. Use a virtual environment so the MCP SDK matches the server source.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r e2e-runner/requirements-lock.txt
python -m pip install --no-deps ./cli
(cd frontend && npm ci && npx playwright install chromium)
export TL_API=https://your-test-host.example
export TL_WEB=https://your-test-host.example
python e2e-runner/launch.py --env k3s --tier regression --manifest /path/to/release-manifest.json --out /path/to/results/k3s-rc
```

In PowerShell activate with `.\.venv\Scripts\Activate.ps1` and assign environment variables with `$env:TL_API` and `$env:TL_WEB`. For Compose use separate backend and frontend origins. For an external deployment use `--env external`. Supply TL_USER_VIEWER and TL_TOKEN_VIEWER, and corresponding pairs for TESTER, QA_ENGINEER, QA_LEAD and ADMIN via a credential manager. Values must identify dedicated test principals. The runner compares /auth/me to both the expected username and role. Missing values appear as BLOCKED. Shared runs use read-only requests and open the public login form.

## CI and K3s

Every new stable release tag (`vMAJOR.MINOR.PATCH`) starts the repository's `Promote verified release` workflow. After tag and CI manifest validation, the image scan and functional regression jobs run independently. Regression creates a disposable Podman deployment, exercises its five test roles, uploads HTML, Markdown, JSON and JUnit results, and removes the stack. Open the workflow run's summary for the decision. Promotion requires both jobs and checks the tested manifest hash. The trigger takes effect for tags pointing to commits that contain these workflows.

GitHub Actions and Jenkins use `e2e-runner/release_campaign.py` for every regression and full verification. Each run selects the nearest eligible distinct ancestor with a successful main CI build and an unexpired verified-images archive. The upgrade rehearsal uses its own disposable Podman stack. The ordinary journeys run on a fresh candidate stack even if baseline selection or the upgrade fails. Both outcomes feed the same JSON, JUnit, HTML and Markdown release decision.

An example declarative pipeline is [`Jenkinsfile.release-e2e`](Jenkinsfile.release-e2e): point a Pipeline job's Script Path at `e2e-runner/Jenkinsfile.release-e2e` (it runs from the repository root), and rename the agent label and credential id below to your own. The Jenkins agent labeled `podman` needs Python 3.11+, PyYAML, Git, the GitHub CLI, a working Podman Compose provider and registry pull access. Configure the checkout with full candidate ancestry, supply the upstream verified manifest and SHA, and install the Credentials Binding, HTML Publisher and JUnit plugins. Create the Jenkins Secret text credential `testlookup-release-actions-read` with read access to repository contents and GitHub Actions artifacts for `test-intelligence/testlookup`. The job binds it to `GH_TOKEN` for baseline discovery and verification. Private operator files remain in a temporary directory. Jenkins publishes the four public reports.

The GitHub workflow accepts a verified source SHA through dispatch or workflow_call. The nightly workflow runs the same verification. Promotion requires a passing functional decision for the candidate manifest hash.

For a shared target, set TL_DEPLOYMENT_IMAGES to a read-only JSON file containing one observation per component. Each entry includes component, candidate (the full manifest reference), running (the observed image ID), and children (verified platform digests from that candidate's registry index). Missing evidence or a digest mismatch blocks promotion.

For the in-cluster Job, build the image in this directory with repository root as context and publish it to your own registry. Supply its immutable digest, candidate ConfigMap, credential Secret and results PVC. Render the template below with the environment values set in the shell. Review the generated namespace, image and mount names before creating the Job.

```sh
envsubst < e2e-runner/job.yaml > /tmp/testlookup-release-job.yaml
kubectl --context "$K3S_KUBE_CONTEXT" -n "$K3S_NAMESPACE" create -f /tmp/testlookup-release-job.yaml
```

Template inputs are RUNNER_DIGEST_REF (repository@sha256:digest), TL_WEB, TL_API, MANIFEST_CONFIGMAP (contains release-manifest.json and the observed deployment-images.json), TEST_SECRET_NAME, RESULTS_PVC and a fresh RUN_ID. This template targets the persistent deployment's read-only lane.

For write journeys, give each concurrent release campaign its own disposable namespace and datastores. The AI test temporarily changes deployment-wide offline mode, and the private receiver exercises a one-shot Jira timeout. Configure the five test principals and allow `testlookup-mcp:8002` in the MCP service's host settings. Install fixtures once before starting the Job. Use the same namespace and UID that the deployment created. If a write Job is interrupted, recreate its disposable environment for the next run.

```sh
python e2e-runner/fakes_k8s.py --context "$K3S_KUBE_CONTEXT" --namespace "$K3S_NAMESPACE" \
  --namespace-uid "$K3S_NAMESPACE_UID" --manifest "$VERIFIED_MANIFEST"
test "$(kubectl --context "$K3S_KUBE_CONTEXT" get ns "$K3S_NAMESPACE" -o jsonpath='{.metadata.uid}')" = "$K3S_NAMESPACE_UID" || exit 1
export TL_WEB=http://testlookup-frontend TL_API=http://testlookup-backend:8000
envsubst < e2e-runner/job.yaml | kubectl set env --local -f - TL_TARGET=ephemeral \
  TL_MCP=http://testlookup-mcp:8002 TL_FAKE_URL=http://release-fixture:8080 -o yaml | \
  kubectl --context "$K3S_KUBE_CONTEXT" -n "$K3S_NAMESPACE" create -f -
```

The Job writes its results to the named PVC. Run the Kubernetes upgrade drill
in its own disposable namespace and use `merge_upgrade.py --platform kubernetes`
to combine both results for the same candidate. Pass the Job container's actual
exit code as `--suite-exit` and the operator's actual exit code as
`--operator-exit`. The merge records an ordinary exit of 1 separately when the
upgrade is the only pending obligation. Promotion still requires the verified
upgrade result and the combined release verdict.

The Job has no worker hold. Only `ephemeral.py` serves `TL_CONTROL_DIR`, by
freezing the `worker` container of its own Compose project. On Kubernetes
**TL-CLI-005** therefore reports BLOCKED and the regression verdict is NO_GO.
The pilot readiness checker needs a first-attempt pass of TL-CLI-005, which
this lane does not produce.

## Repeat independent campaigns

To check whether results hold across fresh stacks, set `repeat` to `2` or `3` when dispatching **Release functional verification**. Use `regression` or `full` for release evidence. The equivalent command on a runner with Podman and access to the verified images and Actions artifacts is

```bash
python e2e-runner/release_campaign.py --manifest /path/to/release-manifest.json \
  --tier regression --repeat 3 --out /path/to/new-results
```

Every iteration uses the same verified candidate manifest and starts a fresh campaign, including its previous-build upgrade and rollback rehearsal. An iteration failure leaves the remaining iterations running and keeps the overall result failed. The output directory must not exist yet. Its root holds `iterations.json` and `summary.md`, both rewritten after each campaign, and no `results.json`, `index.html` or `release-junit.xml`. Each campaign's reports are under `iterations/run-NN/`. `iterations.json` records `source_sha`, `manifest_hash`, `tier`, `requested_iterations`, an overall `verdict` (`IN_PROGRESS`, then `GO` only if every campaign passed, otherwise `NO_GO`) and one row per campaign with `exit_code`, `verdict`, `status` (`PASSED`, `FAILED` or `BLOCKED`) and `reason`. A campaign is `BLOCKED` when it left no readable report, or its report names a different tier, target, manifest, build or image set. The command exits 0 only for `GO`. The workflow gives a repeated run 360 minutes and adds `iterations.json` and the `iterations/run-NN/` reports to the `release-functional-evidence` artifact. Nightly and promotion runs use one campaign.

On the disposable stack the private network's name service can fail for a moment when a container joins or leaves it. Hosted repeat runs showed three effects: a runner request failing with "Temporary failure in name resolution" during a worker hold, a 503 from `auth/me` in the first seconds of a campaign, and a first-attempt failure of the public login case. The runner therefore waits, for up to a minute, until `/health/ready` has answered ready five times in a row before the first case (`settle` in `run.py`), and the live clients retry a connection that could not be opened (`connecting_transport` in `live/conftest.py`). A failed connect sent nothing, so the retry cannot repeat a request. Neither change retries a case or an answered request.

## Read the report

For stability measurements on one disposable stack, add `--repeat 10` to the ephemeral regression command. Use `python e2e-runner/history.py /path/to/repeated-results --out /path/to/stability.json` to summarize completed runs of the same manifest, target and tier. The reported times cover test execution and exclude provisioning.

Start with index.html or summary.md, then results.json. Compare observed_build.revision with the verified manifest and check manifest_hash. Review each priority's blocked and retry counts. A retry pass is FLAKY. Local Playwright HTML, JSON, JUnit, client JUnit and private logs retain diagnostic detail under the run directory. Keep raw outputs private. Publish only public summary artifacts; use release-junit.xml for a sanitized CI test display.

## Prepare the pilot evidence packet

Run the existing disposable regression or full release campaign against the
verified candidate and verified previous release. Use its final merged
`results.json`, including the `TL-DEPLOY-001` upgrade and rollback proof.
Check the workflow provenance and archive the result with the immutable image
manifest before creating the pilot receipts.

Save a sanitized profile JSON object with `name`, `migration_head`,
`fixture_version`, `dependency_mode`, `egress_mode` (`sealed` or `allowed`),
boolean `flags` and `model_mode` (`disabled`, `local` or
`hosted`). Match the profile to the measured deployment, including whether
egress was sealed or allowed under the selected policy. If a model is enabled,
also record `model_arm` (`baseline` or `candidate`), `model_workflow`,
`model_config_sha256`, `model_corpus_sha256` and `model_rubric_sha256`.
A local model also requires `model_artifact_sha256` for its weights. The
selected arm's settings hash and source revision must identify the tested
configuration and this candidate. Use the complete measured evaluator report.
The pilot verifies held-out case counts, measurements against the recorded
thresholds and reconciled serious-error counts for the selected arm. See the
[AI evaluation guide](../architecture/AI_EVALUATION.md).

Create a `receipts.json` object with integer `schema_version: 1` and a `checks`
object. Each check has `status: "PASSED"`, `source_sha`, `manifest_sha256`,
`profile_sha256` and `evidence_sha256`. Hash the original file bytes with
`sha256sum` or `Get-FileHash -Algorithm SHA256` and store lowercase hex.

| Check | Evidence |
| --- | --- |
| `release_profile` | The supplied merged `results.json` digest, recorded by the operator who checked the deployed profile. |
| `disable_recovery` | A JSON file beside the receipts, named by `evidence_file`. Use the recovery record described below. |
| `offline_boundary` | Required for sealed profiles. Set `evidence_file` to the operator's offline observation record beside the receipts. |
| `model_evaluation` | Required for an enabled model. Set `evidence_file` to the measured evaluator report beside the receipts. |

The recovery record is a JSON object with integer `schema_version: 1`,
`evidence_kind: "operator_disable_recovery"`, `status: "PASSED"`, and the same
`source_sha`, `manifest_sha256` and `profile_sha256` fields as its receipt.
Record the operator-observed outcomes in its `outcomes` object. Each required
boolean is true only after observing the corresponding result on this profile.

| Outcome | Required observation |
| --- | --- |
| `new_work_refused` | Pause the chosen project-scoped entry points. For Jenkins, revoke only the pilot upload key. Confirm a fresh submission is refused. |
| `authorized_readback_preserved` | Read the original receipt/run, any retained report and the saved Draft as an authorized project actor. |
| `pending_work_reconciled` | Reconcile accepted receipt IDs and open work to a recorded terminal outcome or a supported retry with the original identity. |
| `manual_and_legacy_readback_preserved` | Verify manual case creation and the applicable existing report and case readers on the paused profile. |

In a sealed profile, use the same operator record format for
`evidence_kind: "operator_offline_boundary"`. Record
`allowed_storage_succeeded`, `denied_provider_contact_absent` and
`sanitized_degraded_outcome_observed` after running the positive and negative
controls in the [offline model pack runbook](../user-guide/offline-model-pack.md).
Retain the applicable network observations for both API and worker.

The recovery record also needs a boolean `receipt_pending_at_revocation`. Set it
to `true` only if an authorized read showed the accepted receipt in state
`pending` both before and after the key was revoked. Set it to `false` if the
receipt had already settled. The checker refuses a record without it and
repeats the value in its output, so the owner can see which kind of recovery
was observed.

For the Jenkins pause control, **TL-CLI-005** creates its own scoped key, asks
the orchestrator to hold this run's ingestion worker and waits for the
acknowledgement, then submits an upload. While the worker is held, the API can
answer 503 "Upload queue confirmation is unavailable" instead of 202; the test
then repeats the same request with the same `Idempotency-Key`, which is the
supported recovery, and requires every such answer to name the task that is
finally accepted. An independent project session reads
the receipt as `pending` before the key is revoked and again after. The
revoked key is refused for a new upload and for the receipt. The test then
asks for the worker's release and follows the same task and run IDs to one
persisted run. The hold is a file handshake in the directory named by
`TL_CONTROL_DIR` (`e2e-runner/worker_barrier.py`): `ephemeral.py` freezes and
thaws only the `worker` container of its own Compose project, through the
container engine, and thaws it if the runner exits during a hold. The worker is
frozen, not stopped, because a container that leaves the private networks can
leave Podman's name service slow for many seconds, and the API then cannot
confirm a queue write inside its limit. Without that directory the case reports
BLOCKED. During the operator rehearsal on the pilot profile, record the same
observations with the profile's own controls.

For grounded generation, hold the synthetic model response until the pause is
effective for the pilot project. Confirm a fresh request is refused, then
release the original response. Read the resulting Draft and its saved citations
as an authorized project actor and check that the Draft still follows the
normal review lifecycle. Use a separate request for readback.

The release fixture has the two controls this needs, both off by default and
reachable only on the disposable stack's private network. `POST
/_release/generation-hold` holds the next grounded generation at the model,
`GET` reports `entered` once the request is waiting there, and `DELETE`
releases it (an abandoned hold releases itself after two minutes). A grounded
prompt is answered with one Draft per evidence item, citing only that item.
`POST /_release/semantic-index` turns the fixture's Chroma routes from 503
into a small in-memory index for ten minutes, and `DELETE` clears it. Only
the `knowledge_chunks` collections answer queries.

**TL-TCM-003** uses both controls on the disposable stack. It files one
synthetic requirement on the private Jira fixture, makes the fixture's model
route the embedder (the stack has no model file for the built-in one, and the
test leaves the fixture embedder in place), syncs the issue as a knowledge
source and checks it is retrievable. It then holds one admitted generation at
the model, pauses the project, sees a fresh request refused while the first is
still held, releases it, and reads the saved Draft, batch, coverage and review
lifecycle with a second actor. **TL-TCM-002** covers refusal and the manual
case.

Pilot triage and advisory release evidence read existing records and create
no report jobs. Verify those reads on the paused profile. If the profile
also uses legacy report generation, identify its separate admission control
and reconcile any unfinished report under its existing identity.

Capture initial state, pause control, final state and stable IDs in private
operator notes. Record the named project, accountable operator, enabled
workflow and stop criteria in the owner's decision record. The local regression
tests exercise these transitions with synthetic collaborators. Candidate receipts
require observations on the exact disposable build and deployment profile.

```bash
python e2e-runner/pilot_readiness.py \
  --manifest release-manifest.json --results results.json \
  --profile pilot-profile.json --receipts receipts.json
```

The command prints one JSON object. With exit code 0 it holds
`status: "READY_FOR_OWNER_REVIEW"`, the `candidate` (`source_sha`,
`manifest_sha256`, `profile_sha256`), `previous_source_sha`,
`previous_manifest_sha256`, `release_verdict`, `release_lane`
(`execution_backend`, `tier`, `case_counts`), `evidence_sha256` for each check
and `disable_recovery.receipt_pending_at_revocation`. With exit code 1 it holds
`status: "BLOCKED"` and one `reason`, which never repeats input data.

The checker answers `BLOCKED` when:

- the results are not from the `ephemeral` target at tier `regression` or `full` on `podman` or `kubernetes`, or their `manifest_hash`, `observed_build.revision` or `images` differ from the manifest;
- the results lack `verdict: "GO"`, an empty `errors` list or `suite_exit: 0`, or the recorded cases do not give `GO` under `policy.py`;
- `upgrade_proof` is not a `PASSED` **TL-DEPLOY-001** for this source SHA, manifest and backend with `cleanup_verified: true`, or names no different previous source SHA and manifest hash;
- any of **TL-AI-002**, **TL-CLI-004**, **TL-CLI-005**, **TL-DEPLOY-001**, **TL-GATE-003**, **TL-TCM-001**, **TL-TCM-002** or **TL-TCM-003** is not `PASSED`;
- the case IDs and priorities differ from the runner's inventory for that tier, an ID repeats, or a passing browser case has more than one attempt;
- the negative controls did not detect the wrong build (**TL-DEPLOY-002**) and each wrong identity (**TL-ROLE-002**, one per role);
- on Kubernetes, or when the results carry image evidence, `image_verification` is not `matched`;
- the profile lacks a field, has a flag that is not a boolean, or sets `egress_mode: "sealed"` with `model_mode: "hosted"`;
- a required receipt is missing, is not `PASSED`, names another source SHA, manifest or profile hash, or its evidence is not a `.json` file beside the receipts whose bytes match `evidence_sha256`;
- an operator record lacks a `true` outcome, or the recovery record has no boolean `receipt_pending_at_revocation`;
- the model report is not `evidence_kind: "measured"` for the profile's workflow, corpus and rubric; the selected arm's `source_revision`, `settings_sha256` or, for a local model, `artifact_sha256` differ; the arm, its held-out set or its guardrails did not pass; a held-out case is `not_attempted`; a required threshold is missing or unmet; or a serious-error kind has no `safe` result, or has an `unsafe` or `unreviewed` one;
- an input file is over 16 MiB, is not a JSON object, repeats a key or holds a non-finite number.

`READY_FOR_OWNER_REVIEW` means the criteria recorded in the supplied artifacts
match the build and profile. The verifier checks the full release inventory,
including role and format expansions, first-attempt browser results and
build and role negative controls. For Kubernetes, it also checks the
observed application image digests against the verified candidate. It
includes the outcome counts and test lane in the packet. The receipts record
operator observations, so
review their provenance and supporting evidence before signing off. The
existing release campaign determines release eligibility. The pilot owner records
the project scope, evidence dispositions and enablement decision in the
[pilot owner decision record](pilot-decision-template.md). Re-run affected
checks whenever the build, profile, fixtures, relevant flags or model settings
change.

## Add a test

Give the case a stable TL ID, priority, journey, area, role, tier and environment eligibility. Add the expected case to the run registry before execution. A new Playwright case uses frontend/tests/release. A Python client case goes in e2e-runner/live. Match its JUnit name in run.py. Register disposable-only Python cases under the ephemeral marker. Keep fixture production separate from the app parser and compare the positive data created in the run. Add a negative control on the disposable stack. Update the catalogue, README and changelog along with the case.

**TL-CLI-004** runs a failing producer with synthetic Jenkins context. It verifies the original producer status, same-key upload replay, conflicting replay refusal, and persisted CI metadata and test counts on the disposable stack. See [Jenkins upload and receipt handling](../cli/README.md#jenkins-pilot-upload).

**TL-GATE-003** checks advisory release evidence against a stored decision. **TL-AI-002** checks the scoped failure evidence read and confirms it does not create analysis.
**TL-TCM-002** checks the paused grounded-generation boundary with authorized
manual case readback and review. **TL-TCM-003** checks a successful grounded
generation admitted before the pause, against the release fixture's model and
index. Neither measures a real model: that needs an approved model lane.
**TL-FLAKY-002** checks that stored runs produce a sourced advisory skip and
that an incompatible comparison returns insufficient evidence.

The sample XML fixture comes from actual pytest output. Recreate it with `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest e2e-runner/fixtures/producer.py --junitxml=e2e-runner/fixtures/pytest-junit.xml`. The producer intentionally returns exit 1 with a failing leaf. That failure is input to TestLookup. It is separate from the release test's own pass or fail.
