# AI Evaluation & Model-Ops — subsystem architecture

> Companion to [AI_QUALITY.md](./AI_QUALITY.md). Where AI_QUALITY keeps the AI
> layer honest *at runtime* (cache, corrections, evidence), this subsystem keeps
> it honest *across changes*: golden datasets, evaluation runs, drift detection,
> the model registry, and the **pre-release gate that blocks a prompt/model/
> routing change from shipping if it regresses quality**. Verified against the
> implementation 2026-07-02.

The governing idea: **the AI is a shipped artifact, so it gets its own release
gate.** A code change goes through CI; an AI change (new prompt, new model, new
routing) goes through *this*.

## 1. The evaluation loop

```mermaid
flowchart TB
    subgraph Datasets["Labeled datasets"]
        GOLD["golden_datasets / golden_agent_outputs<br/>curated items: classification, root-cause,<br/>duplicate-detection, release-decision"]
        FB["ai_eval_service.build_dataset_from_feedback<br/>datasets from accumulated human corrections"]
    end

    subgraph Eval["Evaluation"]
        HARNESS["agent_eval_harness<br/>run the agent(s) over a dataset"]
        RUN["ai_eval_service: AIEvalRun<br/>metric computation, persisted per run"]
        DRIFT["detect_quality_drift<br/>current vs previous window → direction"]
    end

    subgraph Gate["Pre-release gate"]
        GATEMAN["eval_gate_service.build_agent_stack_gate_manifest<br/>checksummed manifest of models/prompts/datasets"]
        GATEEVAL["evaluate_pre_release_gate<br/>current metrics vs baseline thresholds → shared verdict"]
    end

    subgraph Registry["Model registry"]
        REG["model_registry: get_active_model / promote /<br/>retire / get_all_status — per track"]
    end

    GOLD --> HARNESS
    FB --> HARNESS
    HARNESS --> RUN --> DRIFT
    RUN --> GATEEVAL
    GATEMAN --> GATEEVAL
    GATEEVAL -->|PASS| REG
    GATEEVAL -->|FAIL| BLOCK["do not ship the change"]
```

## 2. Golden datasets & feedback datasets

Two sources of labeled truth:

- **Golden datasets** (`golden_datasets`, `golden_agent_outputs`) — curated,
  version-controlled items with known-correct answers, one set per capability:
  `get_golden_classification_items`, `get_golden_root_cause_items`,
  `get_golden_duplicate_detection_items`, `get_golden_release_decision_items`.
  These are the fixed yardstick.
- **Feedback datasets** (`ai_eval_service.build_dataset_from_feedback`) — built
  from accumulated human corrections (the `AIFeedback` rows the
  [correction loop](./AI_QUALITY.md#2-the-correction-learning-loop-servicesanalysis_correctionspy)
  captures). This is what turns "users keep fixing X" into a regression test
  for X.
- **Capability corpora** (`agent_eval_samples`) — frozen inputs and labels that
  pin each capability's declared input and output contract. Classification,
  structured, and narrative output contracts use separate label schemas. The
  four pilot corpora live in this registry, every executable capability has at
  least 20 cases, and `root_cause_analysis` (AnalysisAgent) has 100. The
  `workflow` runtime pseudo-capability is the sole `eval_exempt` entry because
  it has no successful agent output; the registry records that reason.

## 3. Evaluation runs & drift

`ai_eval_service` (OPS-02) runs the agents over a dataset via
`agent_eval_harness`, computes metrics, and persists an **`AIEvalRun`** per
evaluation. The 04:00 UTC scheduled gate also writes one run per evaluated
task type alongside its aggregate gate run. `detect_quality_drift` compares the
latest seven days with the preceding seven using Wilson 95% confidence
intervals and reports small windows as unmeasured. The Monday G5 task adds
project capability review/reason rates and incident-after-GO rates. A degrading
signal opens a human `eval_drift` review whose pending state pins that
capability against tier downgrades and automatic review. Results surface on the
**AI Evaluation Dashboard** (`/settings/ai-eval`).

Every new `AgentPipelineRun` also freezes `eval_manifest_checksum` in
`execution_metadata`. The current passing prompt/model-routing/reviewer
attestation and each predecessor are stored under that checksum in
`app/services/eval_manifests/`; this keeps source-review and offline
attestations resolvable even though they do not have an `AIEvalGateRun` row.
`GET /api/v1/ai-eval/gates/{checksum}` resolves either a database gate or one
of those bundled attestations. The dashboard checks all runs from the last
seven days and visibly flags missing or unknown checksums.

## 4. The pre-release gate (`eval_gate_service`)

This is the enforcement point, and it mirrors the shape of the product
[release gate](./RELEASE_GATE.md) — fail-closed, evidence-backed:

- `build_agent_stack_gate_manifest` — a **checksummed manifest**
  (`_manifest_checksum`) of the AI stack under test: models, prompt versions,
  datasets. The checksum makes "what exactly did we evaluate" tamper-evident.
- `evaluate_agent_stack_release_gate` / `evaluate_pre_release_gate` — compares
  current metrics against baseline thresholds and returns `pass`, `fail`, or
  `insufficient_samples` with per-rule results; `_overall_manifest_status`
  folds the per-gate results. Non-blocking warnings remain details on `pass`.
- `persist_agent_stack_gate_run` — the run is stored, so the decision to ship
  (or not) an AI change is auditable.
- The `POST /api/v1/ai-eval/agent-stack-release-gate` endpoint is **admin-only**,
  and the docstring states the contract plainly: *prompt, model, or routing
  changes should not ship if the gate returns FAIL.*

## 4a. G3 reviewer quality

`reviewer_quality_service` measures the generic reviewer against three labelled
streams in a trailing 30-day window:

- mutations report recall for every mutation class and check family 1–5;
- clean outputs report the false-flag rate;
- human outcomes report false omission, defined as human rejection among
  reports the reviewer passed. Reviewer confidence is never used as its own
  label.

`POST /api/v1/ai-eval/reviewer-quality` is project-scoped and requires
`QA_LEAD`. It stores strict, time-stamped observation batches and the G3 result
in `ai_eval_reviewer_quality`. A release-gate result is
`insufficient_samples` until the three semantic classes, clean corpus, and
reviewer-pass human outcomes each have 20 samples. With enough evidence it
fails below 0.95 semantic family-3/4 recall, above 0.10 clean false flags, or
above 0.10 false omissions. Every proportion carries `n` and a Wilson 95%
interval.

The 04:00 UTC scheduled agent evaluation rolls up persisted observation
batches. It may disable `review.second_model_check` only when each semantic
class has at least 30 observations and family 4 improves less than 0.10 over
the combined deterministic families 1, 2, and 5. It uses
`agent_config_service.put_config`, so versioning and the single config writer
remain intact, and records both the evaluation and config change in the
project activity ledger.

The evaluator currently receives labelled batches through the QA-lead API.
E3 must attach the reviewer to workflow graphs and persist its observations;
that same wiring must link reviewer-pass verdicts to later `ReviewRequest`
outcomes so the nightly job can produce the human stream automatically.

## 4b. Prompt registry + enforced manifest ratchet

Since 2026-07-15 every prompt that reaches an LLM is a **versioned artifact**
in `backend/app/services/prompt_registry.py` (`PromptDef(id, version, text)`,
~24 backend prompts) — call sites import `get_prompt_text("<id>")` instead of
holding inline constants. MCP prompt templates
(`mcp/prompts/templates.py::PROMPT_TEMPLATES`) join the same scheme under
`mcp.*` ids. Two JSON artifacts live next to the registry:

- **`prompt_manifest.json`** — pins `sha256(text)[:12]` + version per prompt.
- **`prompt_manifest_eval.json`** — the eval-gate **attestation** for the
  current manifest digest: change id, verdict, gate results, and the
  `AIEvalGateRun` id when run against a live DB.

The CI blocker is the **`ai.prompt-manifest-sync`** guard in
`scripts/quality_gate.py` (stdlib-only: it re-hashes prompts by `ast`-parsing
the two source files, never importing them). It fails when:

1. any prompt's text hash ≠ its manifest pin (forcing a deliberate version
   bump + manifest rewrite), or a manifest entry is stale/missing;
2. the manifest digest changed **without a fresh attestation**, or the
   attested verdict is not `pass` — i.e. *a prompt edit cannot ship without
   an eval-gate run*.
3. model construction, routing, capability tier/escalation maps, or reviewer
   checks differ from the source hashes recorded in the attestation.

Workflow for changing a prompt:

```bash
# 1. edit the text in prompt_registry.py (or PROMPT_TEMPLATES) + bump version
cd backend
python -m app.services.prompt_registry --write-manifest
python -m app.services.prompt_registry --attest <change-id>   # runs §4's gate, records the run id
# no DB reachable? score against the in-repo golden datasets instead:
python -m app.services.prompt_registry --attest <change-id> --offline
python -m app.services.prompt_registry --check                # what CI will assert
# 2. commit the prompt edit + prompt_manifest.json + prompt_manifest_eval.json together
```

Offline attestation notes: it applies `eval_gate_service._evaluate_rules`
with no baseline (default thresholds) over the golden datasets and records
`"mode": "offline_golden"` so reviewers can tell it apart from a
baseline-compared gate run. Without current recorded candidate outputs the
offline verdict is `insufficient_samples`, never `pass`. The `duplicate_detection` gate is also
`insufficient_samples` there (its offline scorer is a prompt-independent lexical
heuristic — a prompt change cannot regress it). MCP templates are hash-pinned
but their eval story is thinner: they steer an external assistant's tool
calls rather than a scored model output, so the attestation covers them as
hash-pinned + reviewed, not metric-gated.

Watched source hashes use UTF-8 text after universal-newline normalization.
LF and CRLF checkouts therefore share one attestation identity; raw checkout
line endings do not represent a model or reviewer behavior change.

**What the attestation does not measure, and the gate that does (re-audit
M16).** The offline attestation scores golden items whose correctness is
written in the dataset, so it passes whatever the prompt text says: it proves
a version moved, not that outputs stayed good. For prompts whose output is a
checkable decision or narrative, `prompt_eval_recordings.json` holds golden cases, the raw
model outputs recorded for them, and indexes recordings by prompt hash then
`provider/model@tier`. Narrative cases add explicit grounding, length, and
actionability rubrics. The prompt hash identifies the prompt those outputs were
produced under; `app/services/prompt_eval_recordings.py` scores them
(`fast_classifier_system`: category matches; `regression_watchman_classify`:
per-cluster classification matches; `release_risk_reasoning`: the prompt's own
grounding rules hold). The gate fails when a gated prompt's current hash is not
the hash its outputs were recorded under, when a "measured" entry has no
outputs, or when the outputs score below `min_score`. It runs in the backend
test job (`tests/test_prompt_eval_recordings.py`) and as
`python -m app.services.prompt_eval_recordings --check`.

```bash
# after editing a gated prompt (on a machine with the model):
cd backend
python -m app.services.prompt_eval_recordings --record fast_classifier_system [--model qwen2.5:7b] [--tier slm]
python -m app.services.prompt_eval_recordings --check
# commit the prompt edit + prompt_eval_recordings.json with the manifest + attestation
```

No model is available in CI, so the five current gated prompts are
`insufficient_samples`: `--check` lists them by name and never
counts them as passing. An unmeasured entry is accepted only at the exact hash
frozen in `GRANDFATHERED_UNMEASURED`, so the first edit to any of them fails
the gate until real outputs are recorded and scored. The grandfather keeps an
unchanged branch green; it cannot produce a passing attestation.

Runtime provenance: the registry's version tags (`v<version>:<hash12>`) are
stamped into the pipeline version snapshot
(`workflow._runtime_version_snapshot` → `prompt_registry` digest, plus the
full `prompt_versions` map in `execution_metadata`), the per-test `_audit`
block (analysis_agent), and the `_routing` decision record
(analysis_router) — so any stored verdict traces back to the exact prompt
bytes that produced it.

## 5. Model registry (`model_registry`)

Per **track** (e.g. classification, root-cause), the registry records which
model is live: `get_active_model`, `promote(track, model, metrics)`,
`retire(track)`, `get_all_status`. Promotion carries the metrics that
justified it — you can always answer "why is *this* model live for *this*
capability, and what did it score." The gate (§4) is what a promotion should
pass first.

## 6. Cost as a first-class signal (`agent_cost_service`)

Model-ops includes spend: `get_pipeline_cost_summary` and `check_alerts` track
per-pipeline AI cost and fire alerts (a run's analysis is on the
[run Analysis tab](../frontend/src/content/guide/runs.md#analysis)),
complementing the per-project [LLM budget gate](./INGESTION_SCALE.md#6-keeping-the-ai-layer-affordable-under-volume).
A "better" model that costs 10× is a trade-off the numbers make visible.

## 7. Design invariants

- **AI changes are gated like code** — no prompt/model/routing change ships on
  vibes; it passes an evidence-backed, checksummed gate or it doesn't ship.
- **Two yardsticks** — fixed golden sets catch regressions against known-good;
  feedback-derived sets catch regressions against *what real users corrected*.
- **Drift is a trend, not an event** — degradation is watched continuously, not
  only at release.
- **Everything auditable** — eval runs, gate runs, and promotions are all
  persisted with their metrics.
- **Coverage is explicit** — `eval_coverage_by_capability()` reports sample
  count, floor, measurement state, and any exemption reason for every registry
  entry. Semantic mutations are labelled negative fixtures and never count as
  golden accuracy samples.

## 8. Pilot model evidence

For AI-S18 and AI-S19, use the offline evidence summary to compare the current
baseline with an optional candidate for one workflow. This summary is advisory.
It does not run a model, enable a provider, change routing, change a model
default, or replace the release and promotion gates.

1. Before collection, have the workflow and release owners freeze a
   project-approved held-out corpus, a separate serious-error set, the scoring
   rubric, and the metrics, ceilings or floors, and minimum sample sizes.
   Hash the frozen corpus manifest and rubric with SHA-256 and keep them
   alongside the evidence in the approved project evidence store. Use opaque
   case IDs. Serious errors include unsupported conclusions, inappropriate
   promotion, and false assurance. Document case coverage for the workflow.
2. Run the current baseline on the approved frozen inputs. If it misses an
   agreed target, run the candidate on the same inputs in an approved
   environment. Record the decision to retain or change the baseline and
   the operator fallback for each approved hardware profile. Record one reviewed disposition
   for every frozen case per run. Record the source commit, exact resolved model
   identifier, artifact hash and quantization, context window, runtime version,
   hardware profile, concurrency, and a SHA-256 of the effective settings.
   Include timeouts, budgets, routing, prompts and preprocessing versions in the
   settings manifest without credentials or content. Use an immutable provider
   model version when available. Record `artifact_sha256: null` with
   `quantization: "managed"` when a managed provider exposes no artifact, or
   `"not_applicable"` for a deterministic baseline. A mutable provider alias
   does not establish a reproducible model version.
3. Score the allowed outcomes using the frozen rubric. Existing candidate
   replays expose metadata such as item status, latency and error code at
   `GET /api/v1/ai-eval/runs/{eval_run_id}/items` for administrators. Those
   responses also carry case text. Copy only approved metadata and opaque IDs
   into this bundle. For workflow outcomes such as grounded Draft review, score
   the real workflow with its approved reviewer rubric. Capture resource and
   reviewer measurements on the same basis for both runs.
4. From `backend/`, run:

   ~~~bash
   python -m app.services.pilot_model_evidence pilot-evidence-input.json > pilot-evidence-report.json
   ~~~

   Retain the input and report with their source run references. Re-running the
   same input reproduces the report and its normalized input SHA-256. The summary
   validates the supplied shape, coverage and thresholds. The corpus bytes,
   reviewer observations and claimed provenance must be verified separately by
   the operators who collected them. Exit `0` means the supplied checks passed,
   `1` means a check failed or evidence was insufficient, and `2` means the
   bundle could not be read or validated.

### Metadata bundle

Use a UTF-8 JSON object. The fields below are the complete top-level schema.
The [synthetic subprocess test](../backend/tests/test_pilot_model_evidence.py)
contains a complete input example.

| Field | Value |
| --- | --- |
| `schema_version` | `1` |
| `evidence_kind` | `measured` for actual observations or `synthetic` for fixture validation. Synthetic checks establish tool behavior only. |
| `workflow`, `corpus_sha256`, `rubric_sha256` | Workflow identifier and SHA-256 digests of the approved case manifest and rubric |
| `cost_unit` | `usd` for captured charge or `hardware_active_seconds` for the attributed active hardware time of each attempt |
| `held_out_case_ids` | Nonempty list of unique, opaque case IDs |
| `guardrail_cases` | Map from distinct opaque case IDs to `unsupported_conclusion`, `inappropriate_promotion` or `false_assurance` |
| `thresholds` | Nonempty map from metric name to `{"limit": number, "min_samples": integer}`. Measured bundles require the thresholds in the metric table. |
| `baseline`, `candidate` | Run records. The candidate can be omitted when establishing a baseline. |

Each run has a `config` containing `run_id`, `source_revision`,
`settings_sha256`, `provider`, `model`, `artifact_sha256`, `quantization`,
`context_tokens`, `runtime`, `hardware` and `concurrency`. Record identifiers
without spaces, paths to sensitive storage, or content. Use `context_tokens:
null` when unavailable or inapplicable. Each run supplies `held_out` (case ID to
observation) and `guardrails` (case ID to `safe`, `unsafe` or `unreviewed`).
Both runs must account for all frozen cases.

The bundle is refused, with exit `2` and no detail, unless all of these hold:

- It has no field outside this schema and no repeated JSON key, and every value has its exact JSON type (a number written as a string is refused).
- Every identifier (`workflow`, case IDs, `run_id`, `provider`, `model`, `quantization`, `runtime`, `hardware`) is 1 to 128 characters, starts with a letter or digit and uses only letters, digits and `. _ : / @ + -`.
- `source_revision` is 40 or 64 lowercase hex characters. Every `*_sha256` value is 64 lowercase hex characters.
- No held-out ID repeats or is also a guardrail case. The baseline and the candidate have different `run_id` values.
- `artifact_sha256` is `null` only with `quantization` `managed` or `not_applicable`.
- A threshold `limit` is 0 or more, and at most 1 for `accuracy`, `citation_correctness` and the five rate metrics. `min_samples` is at least 1.
- Measurements are 0 or more. `concurrency`, and `context_tokens` when not `null`, are at least 1.
- A `not_attempted` case has no `latency_ms`, `peak_memory_bytes` or `cost`. Citation counts and `unsupported_evidence` appear only on `correct`, `incorrect` or `unscored`, and `citations_correct` is not above `citations_checked`.

Held-out observations supply `outcome` with a `reason` where applicable:

| Outcome | Reason |
| --- | --- |
| `correct`, `incorrect`, `unscored` | Scored answers or an answer without a quality score. Omit `reason`. |
| `abstained` | `insufficient_evidence` or `conflicting_evidence` when the workflow explicitly withholds an answer |
| `degraded` | `model_unavailable`, `retrieval_unavailable`, `storage_unavailable`, `tier_fallback`, `insufficient_evidence` or `conflicting_evidence` when the workflow completes in a degraded mode |
| `timeout` | `item_timeout` or `retrieval_timeout` for an attempt stopped by the model or retrieval deadline |
| `error` | `model_unavailable`, `retrieval_unavailable`, `storage_unavailable`, `tier_fallback` or `engine_error` when the attempt cannot complete |
| `not_attempted` | `budget_exhausted`, `input_missing` or `worker_lost` when the case did not execute |

Attach numeric `latency_ms`, `peak_memory_bytes`, `reviewer_seconds` and
`cost` when measured. For reviewed answers, attach `citations_checked` and
`citations_correct` together and a boolean `unsupported_evidence` when reviewed.
Omit unmeasured observations. A measured zero differs from a missing value.
Keep prompt text, excerpts, generated output, provider errors, and credentials
out of both bundles and telemetry. An unexpected content field causes the CLI to
return a generic validation error without echoing the field or its value.

### Measurement and verdict

An attempt is any executed case. A completion is an answer, purposeful
abstention, or finished degraded workflow. Errors and timeouts count as attempts.
Cases that never ran are reported separately and prevent a passing held-out
verdict. Measure wall time for each attempt from start to returned result or
failure. Count occupied accelerator or CPU time consistently across contenders
when using a local cost proxy and attribute shared time once.

| Metric | Measurement and denominator |
| --- | --- |
| `accuracy` | Correct answers divided by scored answers. Every answer needs a score for this metric to be conclusive. |
| `abstention_rate`, `degraded_rate` | Count of each disposition divided by attempts |
| `failure_rate`, `timeout_rate` | Errors plus timeouts, or timeouts alone, divided by attempts |
| `citation_correctness` | Correct reviewed citations divided by all reviewed citations, with citation counts recorded for every answer |
| `unsupported_evidence_rate` | Answers flagged for unsupported evidence divided by reviewed answers, with every answer reviewed |
| `latency_p50_ms`, `latency_p95_ms` | Nearest-rank percentile of wall times over all attempts, including timeouts |
| `peak_memory_bytes` | Largest recorded peak over attempts, using the same memory scope for both runs |
| `reviewer_seconds_per_case` | Total reviewer seconds divided by attempted cases, including zero effort where measured |
| `cost_per_completion` | Total cost of all attempts divided by completed cases, in the selected cost unit |

The report provides each metric's denominator and the measured and expected
case counts. Missing measurements or a zero denominator produce `null` for the
metric. A threshold with missing values or a denominator below
`min_samples` returns `insufficient_samples`. Accuracy and citation
correctness use inclusive floors. Other metrics use inclusive ceilings.
Measured bundles require every metric threshold except citation correctness
for workflows where citations do not apply. A recorded citation review
requires the citation correctness threshold. Include that threshold whenever
the workflow is expected to cite evidence, even if no citations were produced.
Measured guardrail sets must cover all three serious-error categories.
Guardrails have their own verdict. An unsafe case fails the guardrail group and
an unreviewed case prevents a pass. A known failure takes precedence over
insufficient samples. The top-level verdict covers the supplied threshold and
guardrail checks on both arms. Review the two arms' metrics and exact
configurations together before making a rollout decision.

Grounded Draft and retrieval preview return HTTP 503 when the knowledge index
is unavailable or reaches `KNOWLEDGE_RETRIEVAL_TIMEOUT_SECONDS`. The deadline
covers opening the index and all selected-source searches together. A cancelled
request may leave a synchronous vector-client call running in its worker thread
until that client returns. A successful lookup with no usable evidence returns
HTTP 409 from grounded Draft, or an empty preview. Structured generation logs
include the batch ID and a stable failure reason. Timeout logs also record the
effective deadline in seconds. Provider exception bodies are kept out of these
logs and out of the returned Draft error detail.

For failure-injection evidence, track model outage, model deadline, retrieval
outage, storage outage and insufficient or conflicting evidence separately. Use
a disposable project and non-sensitive temporary markers. Capture operator
timing, disposition and stable reason metadata, then perform a new authorized
read to verify which records were retained. Check exported artifacts and the
configured logs and traces for marker absence. The local summary records
reviewed observations from that exercise. It cannot attest to an environment's
failure modes, timeouts, storage state or telemetry configuration independently.


## 9. Advisory signal review summary

For AI-S25, summarize what reviewers decided about run-comparison signals:

```bash
cd backend
python -m app.services.pilot_signal_review /path/to/signal-review.json
```

The input is metadata only. It names the frozen rubric by SHA-256 and lists
approved run pairs by opaque ID. Each signal has an opaque ID, its `kind`
(`new_skip`, `missing_test`, `missing_suite`, `retry_to_pass`,
`quarantine_approved`, `quarantine_released` or `inventory_retired`), the
reviewer's `disposition` and, once reviewed, `response_seconds`:

```json
{
  "schema_version": 1,
  "evidence_kind": "advisory_signal_review",
  "rubric_sha256": "<64 lowercase hex>",
  "pairs": [
    {"pair_id": "pair-001", "signals": [
      {"signal_id": "s1", "kind": "new_skip", "disposition": "investigate", "response_seconds": 42.0},
      {"signal_id": "s2", "kind": "retry_to_pass", "disposition": "unreviewed"}
    ]}
  ]
}
```

`investigate` ("Needs investigation" in the comparison panel) is a confirmed
actionable signal. `expected` and `false_positive` are adjudicated and not
actionable. `unreviewed` signals are counted apart and are never in a
denominator. For every kind and overall, the summary reports the confirmed
actionable count over all adjudicated signals, the response-time median and
maximum, and the list of false positives to investigate. A kind with no
adjudicated signal is reported as `measured: false` with no rate. The summary
carries no verdict: the pass mark, the minimum sample and the choice of run
pairs are the pilot owners' decisions (OD-02). Unknown fields are refused, so
test names, suite names and other content cannot be added.

The application does not store dispositions: the comparison panel writes the
chosen one into the copied brief only, and the pilot team assembles the bundle
from those briefs. Limits: 1 to 10,000 pairs; at most 50 signals per pair; IDs
of up to 128 characters that start with a letter or digit and use only letters,
digits and `. _ : / @ + -`; `response_seconds` from 0 to 604,800 (seven days),
never on an `unreviewed` signal. A duplicate pair ID, a duplicate signal ID
within a pair and a repeated JSON field are refused.

The command prints one JSON object and exits `0`. For a file it cannot read or
validate it prints `Cannot read or validate the signal review bundle.` on
stderr, nothing on stdout, and exits `2`; the message never quotes the file.
The summary holds `schema_version`, `evidence_kind`
(`advisory_signal_review_summary`), `input_sha256` (SHA-256 of the normalized
bundle), `rubric_sha256`, `run_pairs`, `run_pairs_without_signals`, `overall`,
`by_kind` (all seven kinds, whether or not they occurred) and `false_positives`
(`pair_id`, `signal_id`, `kind`; sorted by pair, then signal). `overall` and
each kind hold `signals`, `adjudicated`, `unreviewed`, `confirmed_actionable`,
`expected`, `false_positive`, `actionable_rate` (`measured`, `numerator`,
`denominator`, `value`) and `response_seconds` (`measured`, the number of timed
signals; `p50`, the nearest-rank median; `max`). The
[synthetic test](../backend/tests/test_pilot_signal_review.py) covers the
arithmetic and the refusals.

## Related docs

- Runtime AI honesty (the other half): [AI_QUALITY.md](./AI_QUALITY.md)
- The product release gate this mirrors: [RELEASE_GATE.md](./RELEASE_GATE.md)
- User-facing eval dashboard: [user-guide/ai-features.md](../user-guide/ai-features.md#configuring-the-ai-tier-settingsai-settingsai-eval)
