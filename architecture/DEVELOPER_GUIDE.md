# TestLookup — Developer Guide

> How to change this codebase without tripping a ratchet or re-introducing a
> known bug. Pair this with [README.md](./README.md) (runtime architecture) and
> [DATABASE_SCHEMA.md](./DATABASE_SCHEMA.md) (data model). Generated 2026-06-25;
> all gate ids, guard names, and test files referenced here were verified
> against the tree at that date.

## 0. Orientation

| You want to… | Look in |
|---|---|
| Add/change an API endpoint | `backend/app/routers/` + `backend/app/services/` + `models/schemas.py` |
| Add a DB table/column | `backend/app/models/postgres.py` + `backend/migrations/versions/` |
| Change AI behaviour | `backend/app/agents/` (pipeline) + `backend/app/services/analysis_router.py` (routing) |
| Add a UI page | `frontend/src/pages/` + `frontend/src/hooks/` + `frontend/src/services/` + `App.tsx` |
| Understand a cross-cutting rule | `scripts/quality_gate.py` + `backend/tests/test_architectural_*.py` |

**Commands** (Makefile is the supported entry point):

```bash
make dev            # core stack (no LLM)        make dev-llm    # + Ollama + ChromaDB
make migrate        # apply Alembic migrations    make seed-data  # demo data
make lint           # ruff + eslint               make format     # ruff + prettier (run before commit)
make type-check     # mypy + tsc                  make quality-gate  # cross-cutting invariant guards
make test-backend / test-frontend / test-e2e
```

`make dev-llm` waits for Ollama and pulls the exact tested local pair:
`qwen2.5:7b-instruct` (Apache-2.0) for SLM work and
`qwen2.5:14b-instruct-q5_K_M` for LLM work, plus
`nomic-embed-text:v1.5`. Override `OLLAMA_SLM_MODEL` or `OLLAMA_LLM_MODEL` on
the make command only for deliberate local experiments; agent configuration
must name the same installed exact tags.

Section 3 lists, step by step, the files to touch for the common changes: an
API endpoint, a pipeline agent, a UI page and a migration.

---

## 1. Quality gates — the invariant ratchets

`make quality-gate` runs `scripts/quality_gate.py`, which enforces **70 guards**.
26 are *ratchets*: pre-existing violations are baselined in
`scripts/quality-gate-baselines/` and the count can only shrink. New violations
fail CI. The other 44 ship at zero with **no baseline file at all** — those are
absolute rules, not ratchets, and are marked **†** in the tables below. Know
these before you write code.

`python scripts/quality_gate.py --list` prints the registry's own one-line
description of each guard; the tables here are that list grouped by surface,
and `scripts/test_quality_gate.py` fails if the two drift apart.

### Backend

| Gate id | Forbids / requires | How to satisfy |
|---|---|---|
| `backend.no-print` | `print()` in `backend/app/` | Use the structlog `logger.*` |
| `backend.analysis-router` | direct `RulesEngine`/`MLClassifier`/`run_triage_agent` calls outside the router | Route classification through `services/analysis_router.classify_test()` |
| `backend.finalize-run` | committing `test_case` rows without `finalize_run()` | Always `await ingestion_pipeline.finalize_run(...)` after the commit |
| `backend.pii-log-redaction` | logging `email`/`password`/`api_key`/`raw_key` verbatim | Sanitize PII before logging |
| `backend.structlog-positional-args` | `logger.warning("x: %s", e)` (stdlib style) | `logger.warning("event_name", error=str(e))` — positional args raise `TypeError` mid-request |
| `backend.stdlib-logger-kwargs` † | the mirror image — a **stdlib** `logging.Logger` called with structlog-style kwargs | Use the module's structlog logger for keyword fields, or keep stdlib and format positionally (`logger.error("x failed: %s", exc)`). Inside an `except` block the `TypeError` destroys the diagnostic *and* skips the scrubbed re-raise |
| `backend.dedup-lock-allows-retry` † | a task that calls `self.retry()` passing `_is_duplicate(key)` **without** `owner=` | Celery keeps the task id stable across retries, so the retry meets the failed attempt's own `SET NX` lock, logs "skipping duplicate" and returns **success** having done nothing — the retry policy is inert and the work is dropped silently. Set `dedup_owner = str(self.request.id)`, pass `owner=dedup_owner`, and release the lock on the error path. Fixed once in `run_agent_pipeline` and pinned by a source-text assertion naming that one function; three siblings kept the bug, including `ingest_test_run`, which dropped a whole uploaded run on any transient MinIO failure. Mark a deliberate at-most-once call `at-most-once:` |
| `backend.activity-coverage` | a project-scoped mutation that records no activity-ledger event | Call `services.activity.service.record(...)` from the handler, or from the service it delegates to, with an event registered in `services/activity/events.py`. The failure mode is **silent**: the router looks normal and the `/activity` feed just never mentions what it changed — which is how the old audit dashboard decayed to 21 of 26 routers writing nothing. A ratchet: the existing 160 are baselined, so only NEW mutations fail. A genuine non-activity (a preview, a dry-run) opts out with an `activity: none` comment above the decorator, with a reason |
| `backend.activity-registry-emitted` | an event type registered in `services/activity/events.py` that nothing in `backend/app` records | Record it where the action happens (`services.activity.service.record(...)`; outcome events on the caller's session, attempt events with their own; a Celery task with no session uses `worker.tasks._record_worker_activity`), or remove the name from the registry with a `REMOVED` note. A registered name nothing emits is still offered as an `/activity` filter and matches nothing. Shrink-only: 44 names baselined after W21 ACT-01 slice (a) wired runs / analysis / investigation / release (61 before); never baseline a new name |
| `backend.audit-write-discipline` † | any UPDATE of an audit table, and any DELETE outside the retention purge | Append a **new** audit row instead of mutating one; if a purge is needed, extend `services/retention_service.py` |
| `backend.analytics-epoch-bump` † | a function that commits an analytics mutation — a registered base writer in `_ANALYTICS_MUTATION_BASES` (run/release/live/deletion/reset writers, plus the defect, active release-gate policy, quarantine-request, AI-analysis and failure-cluster writers the cached dashboard and hours-saved model read; the canonical case lifecycle the coverage map reads: suite move, bulk move, retirement, restore on re-sighting, suite rename; and the systemic cluster sweep `/analytics/systemic-clusters` reads), a source-discovered write (`update`/`delete`/`insert` of `TestRun`/`TestCase`, a new `TestRun`/`TestCase` row, an assignment to `status`/`primary_release_id`/`primary_suite_name`/`is_active` on such a row or `Project`, to `status`/`test_suite_id` on a `CanonicalTestCase`, or to `name` on a `TestSuite`), or a caller that reaches one without committing — and does not `await` `bump_analytics_epoch` / `bump_analytics_epochs` / `invalidate_analytics_cache` (resolved by import to `app.services.cache_service`) **after** the commit; or bumps before it, in `except`/`finally`, in a dead branch, or through `create_task`. A `get_db` route handler commits again when it returns, so it must commit explicitly before its bump. backend/scripts is not scanned | Analytics cache keys carry a per-project epoch (VIZ-212); a mutation that commits without bumping it leaves every cached report stale until TTL. After the commit: `await bump_analytics_epoch(project_id)`, or `bump_analytics_epochs(ids)` once per project for a sweep. A new primitive writer of what analytics read goes in the registry. A path that changes nothing analytics reads opts out with `# analytics-epoch: none — <reason>` |
| `backend.project-scope-guard-placement` † | an access check nested inside an `if not project_id` branch — the caller who *does* name a project skips it | Call `resolve_project_scope(db, user, project_id)` unconditionally; it 403s a non-admin naming a project they cannot reach |
| `backend.write-routes-state-a-role` † | a POST/PUT/PATCH/DELETE route in `backend/app/routers` with no role: no `require_role` / `require_project_role` / `require_instance_admin` in its decorator, signature or router, and no `holds_role_for_project_write` check in its body, so a VIEWER can write through it | Add `Depends(require_role(UserRole.X))`; only when no role applies (the caller's own data, a read-shaped POST, a machine credential, a sign-in step) list it in `_ROLE_FREE_WRITE_ROUTES` with the reason |
| `backend.single-role-rank-helper` † | outside `app/core/permissions.py` and `app/core/deps.py`: `_ROLE_ORDER.index(...)`, a literal list of three or more `UserRole` members, or a role compared with VIEWER — another copy of the ladder, where a job role (RELEASE_MANAGER, PROJECT_MANAGER, PRODUCT_MANAGER, DEVELOPER, AGENT) would rank differently or slip past a deny check | Rank with `app.core.permissions.rank_index(role)` (job roles count as VIEWER), use `permissions.LADDER` for the order, compare `rank_index(role) == 0` instead of `role == VIEWER` |
| `backend.model-imports-resolve` † | `from app.models.postgres import X` where `X` is not a real class | Fix the class name (`perf_baselines` is `PerfBaseline`, not `PerformanceBaseline`). A function-local import of a typo'd model is invisible until it runs, and a broad `except` turns it into a warning |
| `backend.managed-test-case-status-single-writer` † | writing `ManagedTestCase.status` outside `services/test_case_lifecycle_service.py`, including status-capable generic `setattr` helpers | Call the lifecycle `transition(...)` owner so role/reason checks, immutable versions, audit rows and metrics remain one atomic unit. Constructors may set only the initial state |
| `backend.status-enum-vocab` † | filtering an enum-backed string column — any column whose `Mapped[...]` or default names an enum (`status`, `role`, `channel`, `schedule`, ...) — with hand-written string literals | Build the filter from the enum (`FlakyQuarantineStatus.QUARANTINED.value`). A mismatched vocabulary matches nothing, silently and forever — FIX-002 had the Fixer selecting zero candidates on every run while reporting success |
| `backend.streaming-body-not-rebound` † | `async with response["Body"] as X` — the `as` rebinds `X` to the bare `aiohttp.ClientResponse`, dropping aiobotocore's `StreamingBody` proxy | Bind first: `body = response["Body"]`, then `async with body:` and use `body`. Entering the context is still required (it releases the connection); only the `as` is wrong. This made S3 `stream_object` raise `TypeError` on **every call it ever made** (#824), and no behavioural test can catch it — a no-argument `read()` works on `ClientResponse` too, so the sibling `get_object_content` used the same shape and returned correct bytes |
| `backend.cloud-providers-are-priced` † | a non-self-hosted LLM provider with no price-table entry | Add a `(provider, model-regex, ModelPrice)` row to `PRICE_TABLE` in `services/llm_pricing.py` |
| `backend.settings-are-consumed` † | a `Settings` field nothing reads — a dead config knob | Reference it in code (or a compose/k8s/env surface), or delete the field |
| `backend.metrics-are-emitted` † | a Prometheus metric declared in `core/metrics.py` that no production code increments | Emit it at the code path it describes (inside a `try/except` so telemetry cannot break the request), or delete the declaration. An unlabelled dead metric exports a confident `0.0` and a labelled one exports no series at all, so its Grafana panel and alert rule are permanently empty — twelve were found at once, three of them backing live panels. Tests do not count as emitters |

**`backend.audit-write-discipline` — why it exists.** `settings_audit_log`,
`access_audit_logs`, `test_case_audit_logs` and `identity_events` are
append-only **by convention only**: the entire migration set contains exactly
one trigger (the search-vector trigger in `0001`), no grants are restricted,
and no store is WORM. This guard *is* the enforcement, so the model docstrings
describe something real. It ships at zero — no baseline — and catches Core
`update()`/`delete()` constructs, `db.query(...).update(...)`, attribute
assignment / `setattr` / `session.delete` on a **fetched** audit row, and raw
SQL `UPDATE` / `DELETE FROM` / `TRUNCATE` of those tables. Building a row and
setting its fields before `flush` is an INSERT and stays legal.

`services/retention_service.py` is the single allowlisted deleter: US-11.4
purges `access_audit_logs` + `test_case_audit_logs` past the per-project
**audit clock** (`audit_days`, floor 365 d, default ≈7 y, validated
`>= runs_days`), opt-in and self-audited. Pinned by
`backend/tests/test_architectural_audit_write_discipline.py` — which also
fails if a *second* deleter appears.

### Frontend

| Gate id | Forbids / requires | How to satisfy |
|---|---|---|
| `frontend.swr-only-fetching` | raw `fetch()`/`axios()` in `pages/*.tsx` | Move the fetch into a `hooks/` SWR hook |
| `frontend.single-axios` | a second `axios.create()` | Import the shared base from `services/api.ts` (it owns the 401-refresh queue) |
| `frontend.all-projects-literal` | inlining the `'all'` project sentinel | Use the `ALL_PROJECTS_ID` constant; convert to `null` before API calls |
| `frontend.no-unbuilt-stubs` † | a "Phase 2" / "coming soon" / "next iteration" stub in `frontend/src` (case-insensitive, comments included; test files exempt) | Do not render what is not built: drop the control, or its CTA row, and its comment (UX redesign P2 removed 87) |
| `frontend.page-header-only` † | a page-made `<h1>` in `frontend/src/pages/**` (`pages/dev/` and tests exempt) | Render `<PageHeader compact title=… helpTopic={helpTopicParam(path)} />` (`components/ui/PageHeader`): one title, the page's help link, at most one primary and one secondary action, the rest in ⋯. UX redesign P3-P6 put every routed page on it; a hand-made `<h1>` is how a page drifts back to its own spacing and loses its help link |
| `frontend.nav-item-budget` † | more than 14 items in `navConfig.ts`'s `NAV_ITEMS` (the guard also fails when it cannot find or read the array) | Make the page a section tab, a ⋯ item or an Admin (settings) page. P1 took the sidebar from 31 items to 11 (13 for a QA lead or admin); a 15th is a design-spec decision, not a line |
| `frontend.tabs-primitive-only` † | a hand-rolled `role="tablist"` outside `components/ui/Tabs.tsx` (tests exempt) | Use `Tabs` from `@/components/ui/Tabs` — `useTabParam` for a page's own tabs (`?tab=`), local state for a component's. There were 19 hand-rolled bars when the redesign began |
| `frontend.type-scale` | a file's count of arbitrary `text-[Npx]` sizes plus numeric inline `fontSize` (outside `components/charts/**`) in `pages/` / `components/` rising above `frontend__type-scale.counts.json` (a per-file COUNT ratchet: editing a line never trips it, adding a size does) | Use the type scale (`text-2xs` 11 px, `text-xs` 12, `text-sm` 13, `text-base` 14, `text-md` 16 …); `python scripts/quality_gate.py --only frontend.type-scale --update-baseline` lowers the counts, reviewed in the PR |
| `frontend.status-text-on-tint` | a file gaining lines that paint `text-[var(--status-X)]` on `bg-[var(--status-X-bg…)]` (status text on its own tint misses 4.5:1 in 21 of 36 theme pairs; count ratchet) | Paint the text with `var(--status-<s>-ink)`, or render `StatusBadge` / `DecisionChip` |
| `frontend.status-hue-semantics` | a file gaining direct `var(--status-failed)` / `var(--status-broken)` reads in `frontend/src` (chart kit and `components/ui/statusVocabulary` / `severity` exempt; count ratchet) | A UI meaning reads `--ui-danger` / `--ui-warning` (+ `-bg` / `-bd` / `-ink`); a result or decision view reads `RESULT_STATUS_TOKEN` / `DECISION_TOKEN` from `components/ui/statusVocabulary` |
| `frontend.adhoc-spinners` | a file gaining `animate-spin` in `pages/` / `components/` outside `components/ui` (count ratchet) | Use `LoadingSpinner` (`components/ui/LoadingSpinner`) or a skeleton |
| `frontend.button-primitives` † | a `<button>` / `<a>` / `<Link>` painted with the primary fill, the accent fill + `text-white`, a status / ui tint + `text-white`, or such a `style` object (`role="switch"` / `data-toggle-track` tracks exempt) | `className="btn-primary"` (`btn-primary btn-sm` for a 12 px button, `btn-danger` for a destructive one); keep the layout classes, drop the hand-written padding, radius, colours, `hover:` and `disabled:` |
| `frontend.load-error-wording` † | "Failed to load" in `frontend/src` code (comments exempt); "Something went wrong" outside the crash screen, the chunk error, MFA's retry line and the chart-export failure | Say "Could not load {thing}." — the wording of `chartMessages` and `utils/loadError` |
| `frontend.table-headers` | a file gaining `<th>` tags that carry their own `className=` or `style=` in `pages/` / `components/` outside `components/ui` (the tag is read whole, so a multi-line tag counts once; a `<Th>` / `<ThSort>` never counts; count ratchet, `frontend__table-headers.counts.json`) | Use `Table` / `Th` / `ThSort` / `Td` / `Tr` from `components/ui/Table` (density `comfortable` / `dense` / `compact`; `numeric` on a number column's header and cells) |
| `frontend.adhoc-card-surfaces` | a file gaining hand-made card surfaces — `bg-[var(--color-bg-card)]` classes or `background(Color): 'var(--color-bg-card)'` style values — in `pages/` / `components/` outside `components/ui`, `components/layout` and `components/charts` (comments exempt; count ratchet, `frontend__adhoc-card-surfaces.counts.json`) | A panel is `Panel` / `PanelHeader` (`components/ui/PanelHeader`) or the `.card` class; a stat tile is `MetricCard` (`size="sm"` inside a panel) |
| `frontend.clipboard-util` | raw `navigator.clipboard` | Use `copyTextToClipboard` from `@/utils/clipboard` (plain-HTTP K3s installs lack the secure-context API) |
| `frontend.modal-dialog-role` † | a `fixed inset-0` modal overlay with no `role="dialog"` | Add `role="dialog" aria-modal="true"` and name it with `aria-labelledby` pointing at the modal heading's `id` — a static `aria-label` goes stale when the title is dynamic. A full-screen overlay that genuinely is not a dialog opts out with a `not-a-dialog` comment |
| `frontend.no-page-modals` | a page modal (`role="dialog"` / `aria-modal`), a `<SidePanel>`, a `fixed` full-height edge panel, or a native `confirm()` under `frontend/src/pages` / `components`, outside the OR-03 allow-list | Open it in the page: `MasterDetail` + `DetailPane`, `InlineFormSection` (in an `InlineRowSection` under a row), `InlineConfirm` (`components/ui/inPage/`). An overlay of an OR-03 class gets an allow-list entry with its reason |
| `frontend.refresh-intervals-from-config` † | a hand-picked SWR `refreshInterval` | `import { REFRESH_INTERVALS } from '@/config/refreshIntervals'` and take a tier — `REALTIME` / `ACTIVE` / `POLLING` / `BACKGROUND` (`0` = disabled is fine) |
| `frontend.ai-output-hedging` † | AI output rendered as a verdict — a bare `Root cause:`, `Root Cause Summary`, "the cause is …", "is caused by" | Hedge the copy ("Suggested root cause", "likely caused by") and render the conclusion through `components/ai/AISuggestion` so it carries the badge, basis and provenance (US-15.1). Pipeline **stage** names like "Root Cause Analysis" are already allowed |
| `frontend.ai-word-allowlisted` † | a hard-coded "AI" (the word, case-sensitive) in a string literal or JSX text of `frontend/src/**/*.tsx` (tests excluded) that is not on the reviewed allow-list. "AI" claims a language model answered; the default install has no model (D-13) | Say what produced the result: `producedByWord()` / `engineLabel()` from `components/ai/AISuggestion` for an engine-dependent label, or a neutral word ("Triage result", "Verdict"). A true use (shown only when a model answered, or a feature only a model can do) goes in `_AI_WORD_ALLOWED` as (relpath, the whole text) with a one-line reason; an entry that matches nothing fails. `.ts` copy models are not scanned |
| `frontend.ingest-formats-match-backend` † | the upload dropdown (`reportUploadService.ts::SUPPORTED_FORMATS`) advertising a format `/ingest/file` rejects, the backend accepting a parser the UI never offers, or either registry becoming unparseable by the guard | Add or remove the format on **both** sides of the language boundary — the `SUPPORTED_FORMATS` array (value + label) and the `ReportFormat` union in `reportUploadService.ts`, and `_SUPPORTED_FORMATS` in `routers/ingest.py` (a new backend parser also needs `_detect_format` wired). If a refactor changes a registry's source shape, update the guard parser in the same change; otherwise CI fails instead of silently disabling parity enforcement |
| `frontend.sdk-symbols-fresh` † | `frontend/src/components/live/sdkSymbols.json` differing from what `scripts/gen_sdk_symbols.py` reads out of `client/go` and `client/js` (the `/live` "Connect a test runner" snippet test checks every Go and JavaScript identifier against it) | Run `python scripts/gen_sdk_symbols.py` after an SDK change and commit the JSON, then `npx vitest run src/components/live/sdkSnippets.test.ts` in `frontend/` and fix any snippet that names a symbol the SDK no longer has |
| `frontend.single-role-order` † | outside `src/lib/roles.ts`, `src/types/permissions.ts` and `src/hooks/usePermissions.ts` (the shell's rank-only hook): `ROLE_ORDER.indexOf(...)` or a literal list of the five ranks — another copy of the ladder, where a job role ranks below VIEWER and the SPA offers or hides controls differently from the server | Rank with `roleRank` / `roleAtLeast` from `@/lib/roles` (job roles count as VIEWER); use `RANK_ROLES` from `@/types/permissions` for the order |

**Details and forms open in the page** (`frontend.no-page-modals`, W27). An
item's detail docks beside its list (`MasterDetail` + `DetailPane`); a form
opens where its action lives (`InlineFormSection`, under a table row inside an
`InlineRowSection` spanning every column); a confirmation is a strip where its
action lives (`InlineConfirm`, whose own button is the only sender) — all in
`components/ui/inPage/`: no backdrop, no trap, no portal. One form is open per
section (a table, a pane, the area under a page header: `useInlineSlot`), and
replacing a form someone typed into asks first, inline. Only a detail rides the
URL, through `useDetailParam`: one key per page, the id checked by `isUuid` /
`isDetailToken` before any request; opening pushes a history entry so Back
closes it, switching replaces, closing pops (`/test-management` replaces
throughout). A form or a confirmation never rides the URL. A one-time secret is
shown once in the section that created it, never in a toast, a URL or storage. A
typed confirmation is an `InlineFormSection` with its field, never an
`InlineConfirm`. A genuine overlay of an OR-03 class (a popover anchored to its
control, an app-wide drawer, a chart's full screen) is allow-listed with its
reason in `_NO_PAGE_MODALS_ALLOWED`.

### Database

| Gate id | Requires | How to satisfy |
|---|---|---|
| `database.single-alembic-head` | a linear migration chain (one head) | Set a new revision's `down_revision` to the current head; merge main on conflict, never rebase or edit historical migrations |
| `database.downgrade-implemented` | a real `downgrade()` (no empty stubs) | Implement the inverse, or a documented no-op with a reason |

### Agents

| Gate id | Requires | How to satisfy |
|---|---|---|
| `agents.base-agent-subclass` | every agent subclasses `BaseAgent` | Subclass it (support modules such as `state.py`, `workflow.py`, and the deterministic `workflow_compiler.py` are exempt) |
| `agents.log-decision-present` | every agent that **implements `run()`** calls `self.log_decision(...)` — resolved through the inheritance graph, so a subclass overriding `run()` owes its own trail | Log every non-trivial route/fallback/skip; a subclass that only extends behaviour may delegate with `await super().run(state)` |
| `agents.routing-metadata` | `classify_test()` populates `_routing` | Set `result['_routing'] = {...}` before returning |
| `agents.capability-has-executor` † | a capability in `agent_capability_registry` that no workflow plans, or one that contradicts the planner | Add the stage to the right `_*_STAGES` tuple in `services/agent_planner.py`, or declare how it really runs: `_capability("name", execution="on_demand"/"child_spawned"/"runtime", ...)`. `defect_commander` read as a mutating pipeline stage depending on `root_cause_analysis` while having no executor at all — zero `agent_stage_results` rows in the deployment's entire history |
| `agents.catalog-schema-complete` | a registered capability whose input schema names no model defined in `agent_catalog.CATALOG_SCHEMA_MODULES` | Define the Pydantic input model in one of those modules, or add its module to the tuple. Without it, `GET /api/v1/agents/catalog/{agent_id}` publishes no input schema and the generated invoke wrapper accepts only a `SubjectRef`. A ratchet: the capabilities whose inputs are only labels today (`TestRun`, `InvestigationPlanV1`, and others) are baselined, so a new capability must name a real model |
| `agents.agent-mode-single-writer` | an agent's `mode` written anywhere but `services/agent_config_service.py`: `<row>.mode =` on an `AgentConfig` row, a `mode=` constructor keyword, `.values(mode=...)`, or raw SQL updating the column | Change mode through `agent_config_service.put_config`. `mode` has one writable home, `agent_configs.mode` (architecture section 4.1). The retired Investigator/Fixer compatibility APIs project from that row and remain read-only. `agent_runs.mode` is a per-run record, not a policy, and is not watched |
| `agents.pipeline-status-writes-via-state-machine` † | assigning `AgentPipelineRun.status` anywhere but `services/workflow_run_state.py` | Call `apply_transition(pipeline, PipelineRunStatus.X, error=...)`, or `await guarded_transition(db, id, expected=..., to=...)` where two writers can race. Five modules used to assign the column directly and the vocabulary drifted into `partial`, `cancelled` and a read-time 30-minute `failed` rewrite (E7.1) |
| `agents.no-partial-pipeline-status` † | `AgentPipelineRun.status` compared with, filtered by, or assigned the retired literals `partial` / `cancelled` | Degraded runs are `completed` with `execution_metadata.stage_quality = 'degraded'` (use `workflow_run_state.is_resumable`); cancelled runs are `failed` with an error prefixed `cancelled:`. Migration 0173 backfilled the rows, so a comparison against a retired value matches nothing forever |

### Workflows

| Gate id | Requires | How to satisfy |
|---|---|---|
| `workflows.builtins-match-compiled` † | the collected compiler regression covers exactly `offline`, `deep`, and `live`, compiles each built-in with the real runtime executors, and compares full node/edge/branch topology with its live graph builder | Keep `test_builtin_definitions_compile_to_the_live_graph_topology` parameterized over all three built-ins and compare `_topology(compiled.graph)` with `_topology(legacy_builder())`. The quality guard pins the strength and collection of that dynamic test; the backend suite executes the actual LangGraph comparison. |

### Reviews

| Gate id | Requires | How to satisfy |
|---|---|---|
| `reviews.report-producers-create-review-request` † | every capability whose output is a report contract (`PreliminarySummary`, `AnalysisAgentOutput`, `DecisionReportV1`, `RefinedReport`) planned in a workflow stage order, and Finalize still calling `report_stages` and `stage_run_review_request` | Plan the stage in an `agent_planner` `_*_STAGES` tuple and keep its schema in `REPORT_OUTPUT_SCHEMAS`. A report that never reaches Finalize gets no `ReviewRequest`, so it is distributed without anyone looking at it |
| `reviews.report-consumers-carry-review-block` † | a route handler that reads AI report data (`get_run_intelligence`, `get_run_mode_summary`, decision-report versions, run summaries) without the review envelope, or an MCP tool that calls a report route without `review_notice.review_lines` | Merge `review_envelope_for_run(...).fields()` into the payload and call `apply_headers(response)`; in an MCP tool, end the result with `review_notice.review_lines(data)`. Found on arrival: the intelligence JSON export and the refresh endpoint handed out the report with no review state |

### Repo

| Gate id | Forbids / requires | How to satisfy |
|---|---|---|
| `repo.no-gitignored-source` | a source file matched by `.gitignore` | Narrow the offending pattern. Broad security globs (the old `*credentials*`, `*secrets*`, `*api_key*`) match at **every depth** and twice silently excluded real code from a commit; `.gitignore` now names secret files by name and shape |
| `repo.dockerignore-covers-pytest-scratch` † | a build context whose `.dockerignore` misses any pytest scratch-directory spelling | Widen the pattern to the whole class (`.pytest*/` and `**/.pytest*/`), never add a fourth exact spelling. pytest creates `--basetemp` roots owner-only on Windows, so one leftover fails the image build's context walk with `getting extended attributes ...: permission denied`. Three earlier patterns were each written after a build had already broken, and `.pytest_cache_t0` still slipped past all three (mcp image, 2026-09-18). The guard also folds in whatever spellings are on disk right now, so a new one trips the gate instead of the next build |
| `repo.no-local-only-paths` † | a tracked path matching `scripts/local-only-paths.txt` (run evidence, working notes, live probes against a private deployment, owner tooling), or a pattern there that `.gitignore` does not ignore | Keep the file on disk and out of git: `git rm --cached <path>` and add it to `.gitignore`. Making a listed path public again means removing its pattern from both files in the same change |
| `repo.no-private-markers` † | a tracked file naming the former private reference K3s install host (`testlookup` under the `.local` domain), a Windows user-profile path, a `192.168.x.y` address outside tests, or a real-looking `qai_` API key | Use `testlookup.localhost` / `localhost` / `testlookup.example.com`, repo-relative paths and `qai_your_api_key_here`; site addresses belong in local site configuration (`TESTLOOKUP_K3S_ENV`) |
| `repo.no-bare-name-package-install` † | a tracked line that tells a reader to install a `testlookup*` package from PyPI or npm by bare name (`pip`, `pip3`, `npm`, `pnpm` or `yarn` with `install` / `i` / `add`). The SDK, CLI and reporter names are not registered, so anyone could publish under them | Write the supported install: a path (`pip install ./cli`, or `pip install .` in the SDK directory), the wheel or tarball the deployment serves, or `name @ git+https://...`. A line that names the bare form only to warn against it goes in `_BARE_INSTALL_MENTIONS` in `scripts/quality_gate.py` |
| `licenses.shipped-allowlist` † | a shipped npm package (non-dev, in `frontend/` or `client/js/` lockfiles) or a declared Python dependency whose license is not on `scripts/license-allowlist.json`; GPL, AGPL, LGPL, SSPL, BUSL and non-commercial licenses are refused outright | Choose a permissively licensed dependency. A new Python dependency needs its SPDX license in the allowlist's `python` map; an npm package without a `license` field needs an `npm_overrides` entry after you have read its LICENSE file |
| `deps.no-python-jose` † | a manifest that declares `python-jose`, or a Python file that imports `jose`, plants a fake one in `sys.modules`, or skips on it (`find_spec("jose")`, `importorskip("jose")`) | Use PyJWT and import `JWTError` / `ExpiredSignatureError` from `app.core.security`. python-jose <= 3.5.0 has an unfixed algorithm-confusion bypass (GHSA-3qf3-8w2g-rqmx) and is unmaintained; the backend moved off it on 2026-10-12. The old test stubs planted a fake `jose` whenever the real one was missing, which is now always, so a stub or skip on it would quietly hollow out a suite |
| `repo.no-repo-relative-basetemp` † | a tracked command that passes `--basetemp` a path inside the repo | Delete the argument. pytest's own default lives under the system temp, is unique per run — so concurrent suites cannot clobber each other, which is all the unique suffixes on the old paths were doing — and is rotated down to the last three runs. An in-repo root is created owner-only on Windows, so it hides from `git status` entirely and breaks the image build's context walk; 186 of them had accumulated at the repo root by 2026-09-20 and `require_clean_build_inputs` refused to deploy from that tree. Prose that documents the history (`qa/`, `CHANGELOG.md`, this guide) is out of scope or exempt. If a run truly needs its scratch elsewhere, pass an **absolute** path outside the repository |

### CI

| Gate id | Requires | How to satisfy |
|---|---|---|
| `ci.every-test-suite-runs` † | every tracked test suite — a `tests/`/`test/` directory, or a test file outside one — is executed by a step in `.github/workflows/` | Add a step that runs it (`pytest <path>`, `npm test`, `go test ./...`, `mvn test`). The MCP server's 100+ tests, including the auth gate that became its security boundary, were collected by nothing (re-audit N2); the SDK, CLI, Java and Go suites each shipped the same gap before. A suite that genuinely cannot run in CI (live-deployment e2e, user-facing sample projects) goes in `_SUITES_NOT_RUN_IN_CI` in `scripts/quality_gate.py` with its reason |

| `ci.dependabot-covers-every-manifest` † | every tracked package manifest (`requirements*.txt`/`pyproject.toml`, `package.json`, `pom.xml`, `go.mod`, `Dockerfile`, `docker-compose*.yml`) and the workflows have a `.github/dependabot.yml` entry | Add `- package-ecosystem: <eco>` + `directory: /<dir>`. Only backend pip, frontend npm and the Actions were covered until re-audit M23: `mcp/`, `cli/`, every SDK and every base image got no update PRs, silently. The compose files' service images (Ollama 0.5.4, Grafana 11.3.0 behind known advisories) were outside it until the 2026-11-12 review. Sample projects are exempt in `_DEPENDABOT_EXEMPT`, with the reason |

### AI

| Gate id | Requires | How to satisfy |
|---|---|---|
| `ai.prompt-manifest-sync` † | every LLM prompt matches its pinned hash, and the prompt plus model-routing/reviewer watched sources carry a green eval-gate attestation | Bump the prompt version when applicable, run candidate inference, then re-attest. Changes to `llm_factory.py`, `model_router.py`, capability tier/escalation maps, or reviewer checks also require a fresh attestation (see `architecture/AI_EVALUATION.md`) |

### Single-node K3s overlay

| Gate id | Requires |
|---|---|
| `k3s.build-tag-placeholder` † | `k8s/overlays/k3s/kustomization.yaml` keeps `newTag: BUILD_TAG_PLACEHOLDER` at rest |

Beyond the gate script, **architectural tests** ratchet structure:
`test_architectural_transaction_boundaries.py`,
`test_architectural_authorization.py`, `test_architectural_agent_contracts.py`
(+ `..._agent_eval_harness.py`), and
`test_architectural_audit_write_discipline.py`.

Personal data has two guards of its own (W31, subject rights):
- `test_subject_data_inventory.py` fails when `services/subject_data_inventory.py` misses one of these: a column
  that references `users.id`; a column whose name marks a person's name or e-mail; a writer that copies a
  `.username`, `.email` or `.full_name` into a stored row; or a Mongo collection. Each location there says what
  a person's export carries and what an erasure does with it. The failure names the column: classify it before
  merging. Redis keys are not walked: a new key that holds a person's name is added to the inventory by hand.
- `tests/regression/test_no_person_in_log_lines.py` fails when a logger call in `backend/app` passes a
  `.username`, `.email` or `.full_name`. Log the user id instead.

---

## 2. Backend conventions

### Layering & transactions

**The router owns the transaction.** Services *stage* changes (`db.add()`,
mutate, `await db.flush()`) and return; the router handler calls
`await db.commit()` so one commit covers the whole unit of work (business
mutation + audit row + counter). This keeps atomic units explicit at the request
edge.

- **Never call `await db.rollback()` on an injected request session** inside a service — it aborts the caller's transaction and produces a downstream 500 with no traceback.
- **A `get_db` request is committed before its response starts.** `CommitBeforeResponseMiddleware` (`backend/app/middleware/commit_before_response.py`, registered first in `main.py` so it is the innermost middleware) commits every session `get_db` handed to the request when the first response message passes, before it is sent. A client that reads straight after a create therefore finds the row, and a commit that fails answers 500 where the client used to get a success for a write that was lost. A session that already needs a rollback is skipped. Writes made after the response has started (a streamed body, a background task) are committed by `get_db` at teardown, as before.
- A new service that commits on an injected session fails `test_architectural_transaction_boundaries.py`. Legitimate exceptions are **allowlisted with a reason** in that test (Celery-task-owned sessions, orchestration layers like `ingestion_pipeline`, and dedicated write-session services). The sum of allowlist caps is itself capped — raising it needs sign-off.

### Authorization & the IDOR rule

Every route with a scoped path param (`{project_id}`, `{run_id}`, `{session_id}`,
…) must depend on a guard from `backend/app/core/deps.py`, or be on the small,
shrinking `KNOWN_EXEMPT` list in `test_architectural_authorization.py`.

Available guards: `require_project_access`, `require_run_access`,
`require_release_access`, `require_knowledge_source_access`,
`require_generation_batch_access`, `require_live_session_access`,
`require_session_access`, `require_link_access`, `require_api_key_owner`, plus
the test-management guard `require_case_access` (canonical routes perform
their project lookup and membership check in the router), plus
the role gates `require_role` / `require_project_role`. New resource guards are
built from the `_make_project_scoped_guard()` factory.

> **IDOR rule:** verify the **provided** id, not just the `None` path. A route
> that accepts `{run_id}` must *load the run, read its `project_id`, and check
> membership against that project* — not merely 403 when `run_id` is missing.
> Past incidents hit metrics/value-metrics/test-management routes that gated only
> the `None` case.

### Query scoping (tenant isolation, defence-in-depth)

Tenant filtering happens at three layers (router guard → service scope → query
predicate). In the query layer:

- **Project scope.** Build `allowed_project_ids` via `get_accessible_project_ids(db, user)` (`None` ⇒ admin/unrestricted, empty set ⇒ no access). Analytics helpers (`analytics_service._tenant_filter()`) turn that into `project_id = :pid` / `IN (:ids)` / `AND FALSE` / no-filter. A `None` project must *never* silently drop the tenant filter.
- **Effective suite.** Use `_effective_suite_sql()` (`analytics_service.py`) for any suite filter/group: live-stream tests bucket by `tr.primary_suite_name` (the session label), file-upload tests by `tc.suite_name` (per-event). An OR over both over-returns and leaks tests across suites.
- **Fingerprints are per-project.** Any `test_fingerprint` query must be scoped by `project_id`; a cross-project fingerprint match is spurious.
- **ChromaDB collections are per-project** — never share a collection across tenants.

### Async-session gotchas

- `app/db/postgres.py` builds the engine at **import time** — `DATABASE_URL` must be set in any process that imports it. It is the only `Settings` field with no usable default, so an unset value kills a run at *collection*. `backend/tests/conftest.py` now `setdefault`s a non-resolving `db.invalid` placeholder, so the test suite needs no env prep; any other entry point (scripts, a REPL, a worker) still has to provide one.
- After flushing a row with a `func.now()` / `onupdate` server-side default, `await db.refresh(row)` before a Pydantic serializer reads it, or you get `MissingGreenlet`.
- `IN :ids` needs `bindparam("ids", expanding=True)` under asyncpg, or it binds the tuple as one scalar and 500s.

---

## 3. How to add code

### Add an API endpoint

1. Pydantic request/response schemas in `models/schemas.py` (`ConfigDict(from_attributes=True)`).
2. ORM model in `models/postgres.py` if a new table is needed (UUID pk, tz timestamps).
3. Service in `services/` — async, structlog logger, **stages** writes (no commit unless allowlisted).
4. Router in `routers/` — thin; `Depends(get_db)` + the right `require_*_access`/`require_role` guard; owns the commit.
5. Register the router in `backend/app/bootstrap.py` (`PROTECTED_ROUTERS`, unless genuinely public).
6. Alembic migration if you added a table (§4).
7. Pytest with mocked DB (`conftest.py` `FakeExecuteResult` / `FakeRedis`).
8. `ruff check` + `ruff format` the changed files.

### Add a pipeline agent

1. New class in `agents/` subclassing `BaseAgent`; set `stage_name`; implement `async def run(self, state)`; `mark_stage_running()` → work → `mark_stage_done(result_data=… | error=…)`. Call `self.log_decision(...)` for every routing/fallback/skip.
2. Add the stage to the `WorkflowState` TypedDict in `agents/state.py`.
3. Wire it into `agents/workflow.py` (singleton + node wrapper + graph edges; add a fast-path skip if it should be bypassed when there are no failures).
4. **Pure helpers go in `services/`, not `agents/`** — a ratchet keeps agents to orchestration only.
5. Tests mocking the LLM + DB; `ruff` the changed files.

### Add a UI page

1. Types in `frontend/src/types/`.
2. Service in `frontend/src/services/` using `getData`/`postData` from `services/http.ts`.
3. **SWR hook** in `frontend/src/hooks/` (`useSWR` / project-scoped variant). Pages must not fetch directly.
4. Page in `frontend/src/pages/` using `PageHeader`/`LoadingSpinner`/`EmptyState`/`Pagination`.
5. Lazy route in `App.tsx` (**verify the route mapping** — pages get renamed) + sidebar entry.
6. `npm run lint` + `npm run type-check`.

### Add a migration — §4

---

## 4. Migrations

Alembic root is `backend/migrations/`; versions in `backend/migrations/versions/`,
named `NNNN_description.py`.

```bash
make migrate-create MSG="add_x"   # generate    make migrate         # apply
make migrate-down                 # rollback 1   make migrate-status  # head + pending
```

Rules:

- **Pick a fresh `down_revision` = current head.** Multiple heads block
  `alembic upgrade head` and container startup (`database.single-alembic-head`).
  Find the head: `ls backend/migrations/versions/*.py | sort | tail -1`. On a
  conflict (someone landed a migration in parallel), re-base: set your
  `down_revision` to the *new* head.
- **Implement `downgrade()`** for real, or document a no-op with a reason
  (`database.downgrade-implemented`).
- **Enums are `String(N)`**, not native PG enums — widen the string in a
  migration if a new value won't fit.
- Migrations run automatically at backend container startup.

---

## 5. Frontend conventions

- **SWR for all data fetching.** Pages read through hooks; hooks wrap `useSWR`. This gives refetch-on-focus, dedup, and refetch-on-project-switch. Mutations patch the cache via `mutate` (often `{ revalidate: false }` for optimistic local edits).
- **One Axios base** (`services/api.ts`) owns the JWT attach + the 401-refresh queue. A second instance silently bypasses refresh.
- **Zustand is client state only** — `authStore`, `projectStore` (active project), `themeStore`, `timeWindowStore`. **Server data goes through SWR**, never Zustand.
- **`react-hooks/set-state-in-effect` is now `error`.** Don't reset/derive state in an effect. Reset on a dependency change via the *adjust-state-during-render* previous-value pattern; load data via SWR. (Two justified `eslint-disable`s remain for genuine network/DOM effects.)

### Silent-failure gotchas (check in this order on an "empty page, no toast")

1. **`activeProjectId` lock / `'all'` sentinel** — nothing renders until a project resolves; stale localStorage can wedge it.
2. **Time-window store** collapsed to an empty range.
3. **Backend 422 from a strict Pydantic enum over a `String(N)` column** — a drifted stored value fails the whole response. The client now toasts a 422 (`services/apiErrors.ts`), but a page that renders its own error state can still look empty; check the network tab before re-editing.

Also: when a change seems "missing" in the running app, inspect the built bundle
for a marker string before blaming deploy.

---

## 6. Testing

### Backend

Use the **CI-faithful Python 3.11 venv** (`.venv311` at repo root). The default
`.venv` (3.14) hard-crashes some tests. **No env vars are required** — `conftest.py`
defaults `DATABASE_URL` (and `TESTING` / `OTEL_ENABLED`), and every other setting
already ships a working default. From `backend/`:

```bash
../.venv311/Scripts/python -m pytest tests/ -q
```

Expect **0 failures** on a machine with no Docker stack running. If you see any,
they are real — that is the point of keeping this green. Set `DATABASE_URL`
explicitly to run against a live database; `setdefault` yields to it.

- **Run the whole suite to reproduce ordering bugs** — a failure that passes in isolation is usually test-ordering pollution (`importlib.reload` / `cache_clear` / `monkeypatch.setattr` on PEP-562-served names like `engine`, `AsyncSessionLocal`).
- `tests/integration/` needs real asyncpg + Postgres; skipping locally is expected.
- Routers that do `from app.core.deps import X` at module load need a per-file autouse fixture to patch — a conftest monkeypatch on `app.core.deps.X` won't reach them.

### Frontend

```bash
npm run test                          # vitest (unit + component)
npx vitest run src/hooks/useFoo.test.ts   # single file
npm run test:e2e                      # Playwright (needs the full stack)
```

### Docs — Mermaid diagrams

Every `` ```mermaid `` block in tracked markdown is validated in CI (the **Docs —
Mermaid diagrams** job) by parsing it with the Mermaid grammar — the same parse
GitHub runs before rendering. A diagram that doesn't parse renders as "Unable to
render rich display" on GitHub, so the check fails the build instead. Run it
locally before pushing diagram changes:

```bash
cd scripts/mermaid-check && npm ci && node validate.mjs
```

### The traceability convention

Every code change ships with: **a branch + a regression test + a `CHANGELOG.md`
entry** (the tracked `CHANGELOG.md` is the git-visible record; `docs/` is
gitignored). Add the regression test at the layer the bug lived at.

---

## 7. Recurring bug classes

A field guide — most production incidents here are one of these:

1. **Missing `finalize_run()`** → `/suites` empty while `/runs` populated. Always finalize after committing cases. (`backend.finalize-run`)
2. **Suite-count / effective-suite** → use `_effective_suite_sql()`; never OR `tc.suite_name` with `tr.primary_suite_name` (over-returns, leaks across suites).
3. **Fingerprint scoping** → `test_fingerprint` queries must include `project_id`.
4. **`AI_OFFLINE_MODE` not checked** → new outbound integration fires in offline/air-gapped mode. Check the flag (default `True`) in every outbound path.
5. **IDOR** → verify the provided id's ownership, not just the `None` path.
6. **Idempotency** → per-`(entity, run)` writes must be `INSERT … ON CONFLICT DO UPDATE`, or re-ingest duplicates/orphans rows.
7. **Enum vocab mismatch (producer ↔ consumer)** → a new `String(N)` enum value the consumer doesn't know 422s silently (Axios eats 422). Keep vocab in sync across backend/SDK/frontend.
8. **Transaction-boundary leakage** → a service committing an injected session; stage instead, or get allowlisted with a reason.
9. **Analysis-router bypass** → calling rules/ML/LLM engines directly skips mode-selection + the `_routing` trail. Go through `classify_test()`.
10. **structlog positional args** → `logger.warning("x: %s", e)` raises `TypeError` mid-request (often in an `except` on a request path → 500). Use kwargs.
11. **`MissingGreenlet` after flush** → `await db.refresh(row)` before serializing server-defaulted columns.
12. **`IN` binding under asyncpg** → `bindparam("ids", expanding=True)`.
13. **LiveSession.run_id is a slug, not a UUID** → convert via `canonical_test_run_uuid()` before queuing Celery tasks with UUID FKs, or the insert silently fails.

### Product invariants from exploratory testing (2026-11)

The 0.1.1 round fixed 22 defects found by an exploratory tester working through the UI as five roles (D-0001 to D-0023). Each line below is a rule one of those fixes enforces. The tests named keep it true. Break one, and its test fails.

**Paid AI**
- **Role.** A read never starts a paid model call. `GET /api/v1/runs/compare` and `/compare/latest` attach a saved or queued report and return `ai_report: null` on a cache miss, for every role, and nothing is queued. Generating one is the explicit command `POST /api/v1/runs/compare/report`: it needs `analysis.trigger` in the target project (QA engineer or above, release manager, developer), and a scoped API key also needs `project:write` or `project:admin`. `backend/tests/regression/test_run_compare_viewer_does_not_generate.py` (D-0003).
- **Skip AI.** A run uploaded with `run_ai=false` never starts the automatic Investigator, including through "newly failing" transitions. The flag travels in the `transition_notifications` outbox payload. `backend/tests/regression/test_skip_ai_does_not_auto_investigate.py`, `backend/tests/test_transition_payload_binds.py` (D-0006).
- **Prompt changes.** The chat model is told that the app links the builds and tests it names, so it never disclaims links or sends the reader to search. A prompt change ships with its manifest and eval attestation. `backend/tests/test_chat_agent_stream.py`, `backend/tests/test_prompt_registry.py` (D-0010).

**Time windows and "latest"**
- **"Ever" questions.** A question such as "has this project ever had a run" passes `days: 0` (`ALL_TIME_PROBE` in `frontend/src/hooks/runProbes.ts`). Leaving `days` out gets the server's 30-day default. `frontend/src/pages/OverviewPage.test.tsx`, `frontend/src/components/reports/catalogue/useEverHadRun.test.tsx` (D-0001, D-0002).
- **"Latest".** "Latest" means the time TestLookup received the run (`created_at`). `GET /runs?order=newest` lists runs in that order. `backend/tests/test_runs_list_filters.py`, `backend/tests/integration/test_run_list_natural_order_postgres.py` (D-0022).

**Counts, rates and labels**
- **Joins.** A list query never joins a many-to-many table it only reads a label from. One row per entity, and `total` matches the rows. `backend/tests/regression/test_defects_list_counts_match_rows.py`, `backend/tests/integration/test_defects_list_fields_postgres.py` (D-0011).
- **Audit categories.** Each audit row belongs to exactly one category, so All equals the sum of the categories. `total` is a real count, and later pages are complete. `backend/tests/regression/test_audit_unified_feed_counts_once.py`, `backend/tests/integration/test_audit_unified_feed_postgres.py` (D-0018).
- **No evidence, no rate.** If passed + failed + broken = 0, there is no pass rate: show "—" with the reason, and leave it out of averages. `frontend/src/pages/RunsPage.test.tsx` and the Releases, Run compare and Agents page tests (D-0005).
- **Count labels.** A count label names what it counts and the filter it is under: "per test execution" vs "per unique test", "{Tab} defects N", "rows searchable across 5 entity types". `backend/tests/test_summary_report_service.py`, `frontend/src/pages/DefectsPage.test.tsx`, `frontend/src/pages/SearchPage.test.tsx` (D-0012, D-0014, D-0015).
- **Search scope counts.** A count beside a search scope uses the same rule as that scope's results. If there is no such count, show none, never 0. `frontend/src/pages/SearchPage.test.tsx`, `frontend/src/components/search/SearchableDataCard.test.tsx` (D-0013).
- **History wording.** History wording states its basis. A first observed failure is "unknown — first run in this project", never "already failing". One failed execution is not a pattern. `backend/tests/regression/test_phase4_attribution_verdict.py`, `backend/tests/regression/test_flakiness_tool_single_observation.py` (D-0004, D-0008).

**Actions, selection and scope**
- **Prerequisites.** An action is offered only when its prerequisite exists. Example: no Override without a stored release decision. `frontend/src/pages/ReleaseGatePage.test.tsx` (D-0007).
- **Unreadable runs.** A run the reader cannot open (404) shows "Run not found", with no actions. Every run action waits until the run has loaded. `frontend/src/pages/RunDetailPage.tabs.test.tsx`, `frontend/src/pages/DeepInvestigationPage.run.test.tsx` (D-0023).
- **Selections.** A selection is keyed by the entity it was made for. Switching runs never shows the previous run's investigation. `frontend/src/components/investigator/InvestigatorCockpit.test.tsx` (D-0009).
- **Run-scoped reads.** A read about one run ignores the selected project; the server enforces membership. `frontend/src/hooks/useAgentRuns.test.ts`, `backend/tests/integration/test_pipelines_list_run_scope_postgres.py` (D-0020).
- **Settings links.** A settings link agrees with what its page lets that role do. A page that only refuses a non-admin is an `admin` item. `frontend/src/components/layout/settingsNav.test.ts` (ratchet), `frontend/src/pages/settings/MfaPolicyPage.test.tsx` (D-0017).
- **Activity rows.** A real change that people need to trace writes one Activity row, in the same transaction. No-op repeats write none. `backend/tests/regression/test_failure_reassign_writes_activity.py`, `backend/tests/integration/test_activity_failure_reassign_postgres.py` (D-0021).

**Session**
- **One account per browser profile.** The whole session lives in one `auth-storage` entry shared by every tab. A tab never writes over an entry that names another account. A tab whose account changed elsewhere reloads, with a note. A request that names its own bearer keeps it. `frontend/src/store/authStore.crossTab.test.ts`, `frontend/src/services/api.explicitBearer.test.ts`; release journey TL-AUTH-003 (D-0019).

---

## 8. Debugging workflow

1. **Reproduce against the running app**, not just unit tests: start it with `make dev` (or `make demo` for seeded data), check it with `python scripts/smoke.py`, then drive the page in a browser. Many bugs are env/scope/offline-gate issues invisible to unit tests.
2. **Empty UI?** Walk the silent-failure checklist (§5). Check the network tab for a suppressed 422.
3. **500 on a request?** Look for structlog positional args, a service `rollback()` on the request session, a missing `expanding=True`, or `MissingGreenlet`.
4. **Data present in one view, missing in another?** Suspect effective-suite or fingerprint/project scoping (§2).
5. **Live session shows N in the hero but 1 in the table (or vice-versa)?** Dedup by `run_id`, not `build_number`; check the suite-name NULL fallbacks.
6. **AI features inert?** Check `AI_OFFLINE_MODE` and whether the Ollama model is installed (the router falls back to ML→rules).
7. **Write the regression test first** at the layer the bug lived, then fix, then run the **whole** backend suite + `make quality-gate` before pushing.
