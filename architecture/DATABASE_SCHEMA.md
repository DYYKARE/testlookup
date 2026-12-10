> Current complete field/constraint reference: [generated data dictionary](../docs/reference/data-dictionary.md). The diagrams below are historical domain views; the generated dictionary is the complete current model inventory.

# TestLookup — Database & Schema Design

> Originally generated 2026-06-25 from the live implementation (`backend/app/models/postgres.py`,
> `backend/migrations/versions/`). Current table-inventory pointers were added through migration 0191; legacy field descriptions and domain diagrams were not fully regenerated.
> Regenerate the ER diagrams and the schema
> reference with the extractor in `architecture/` after model changes — see
> [Keeping these docs current](#keeping-these-docs-current).

PostgreSQL is the **relational system of record** (139 declared tables, Alembic head `0193`). Authority is distributed by data type: published decision-report bodies and evidence are also stored in MongoDB, and original uploads/artifacts in object storage. These stores are not all disposable caches. See the current [data architecture](../docs/architecture/data-model.md) and [backup guidance](../docs/operations/deployment.md); this historical document focuses on relational structure.

## Storage responsibilities at a glance

| Store | Holds | Source of truth? |
|-------|-------|------------------|
| **PostgreSQL** | Users, projects, runs, test cases, AI pipeline results, defects, releases, authored test cases, audit | **Yes** — relational system of record |
| **MongoDB** | Raw/sanitized evidence, API and AI payloads, pod events, run summaries, published decision reports/attempts and live timelines | Authoritative for stored document bodies/evidence; relational authority remains in PostgreSQL |
| **Redis** | Celery broker + result backend, live-session state (hashes/sorted-sets), live-event Streams, the AI-pipeline debounce queue, feature-flag + analysis-mode cache | No — ephemeral / in-flight |
| **MinIO (S3)** | Raw uploaded report files, generated report PDFs, compliance-pack ZIPs, RAG knowledge docs, training-data exports | Authoritative payload/artifact storage; some derived objects can be regenerated |
| **ChromaDB** | Per-project embeddings for semantic search (optional) | No — derived index |

See [`architecture/README.md`](./README.md) for which services write to each store.

## Relational schema conventions

These conventions are enforced in review and by the quality
gates; follow them for every new table or column (see the
[Developer Guide](./DEVELOPER_GUIDE.md#4-migrations)):

- **Primary keys are UUID** — `mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)`. A handful of singleton/config tables use a small surrogate. UUIDs avoid cross-tenant id guessing and let the SDK/ingest path mint ids client-side.
- **Enums are stored as `String(N)`, not native PostgreSQL enums** — the Python `enum.Enum` classes in `models/postgres.py` / `models/enums.py` define the vocabulary, but the column is a plain string to avoid migration lock-in when a value is added. *Keep producer and consumer vocab in sync* — a drifted enum value 422s through the strict Pydantic layer (see [recurring bug classes](./DEVELOPER_GUIDE.md#7-recurring-bug-classes)).
- **Timestamps are timezone-aware** — `mapped_column(DateTime(timezone=True), server_default=func.now())`; updated columns add `onupdate=func.now()`.
- **Foreign keys** carry an explicit `ondelete` where cascade/set-null semantics matter; most analytical/audit children are kept on `RESTRICT`/no-cascade so history survives.
- **JSON vs JSONB** — opaque payloads use `JSON`; anything you filter or index on uses `JSONB`.
- **Multi-tenancy** — almost every domain table carries a `project_id` (directly or one hop away through `test_runs`). Tenant isolation is defence-in-depth: router guard → service scope → query filter. Never write a cross-project query without a `project_id` (or `IN :allowed_project_ids`) predicate.
- **Soft-delete / lineage** — canonical and suite-membership rows are not hard-deleted; they carry `status` + `deleted_at_run_id` so test inventory has a full lineage across runs.

## The core hubs

Five tables anchor the whole schema. Reading the ER diagrams, trace everything back to these:

- **`users`** — every actor (auth, SSO, API keys) and every `*_by`/`owner`/`assignee` column.
- **`projects`** — the tenant boundary. Almost every table is project-scoped.
- **`test_runs`** — one test execution (a build/CI run or a live session). The ingestion root.
- **`test_cases`** — per-run test results (one row per test per run).
- **`canonical_test_cases`** / **`managed_test_cases`** — the *deduped, cross-run* identity of a test (observed) and the *authored* test case (curated), respectively.

## Domains

The curated domain map groups the documented core tables into nine functional domains:

| Domain | Tables | What it covers |
|--------|-------:|----------------|
| Identity, Tenancy & Access | 12 | Users, projects, membership, API keys, SSO/SCIM, refresh tokens, access audit |
| Test Execution & Ingestion | 16 | Runs, per-run cases, suites, steps, attachments, canonical inventory, live sessions, reviews, drop-folder builds |
| AI Analysis Pipeline | 15 | Agent pipeline runs + per-stage results, classifications, clusters, deep findings, provenance, agent memory |
| AI Evaluation & Models | 7 | Model versions, eval datasets/runs/baselines, candidate replay item outputs, pre-release and tier gates, shadow pairs |
| Defects, Releases & Gates | 11 | Defects + candidates, release decisions and outcomes, releases/phases, gate policies, compliance packs, coverage |
| Test Management (Authored Cases) | 11 | Managed cases, versions, reviews, comments, requirement links, duplicate review, plans, strategies, case audit |
| Knowledge, RAG & Generation | 6 | Knowledge sources, sync events, chunks, generation batches + sources, requirement coverage |
| Analytics, Comparison & Health | 12 | Run baselines/diffs/compare reports, perf baselines, tenant metrics, onboarding, usage, flaky coach/quarantine, health recs |
| Platform, Ops & Integrations | 25 | Settings + secrets, feature flags, notifications, integration health, webhooks, GitHub, saved views, digests, share links, report exports, ownership, LLM quota/usage, chat |

## Cross-domain hub map

Each domain connects to the rest of the schema through a handful of hub tables.
The edges below are labelled with the **number of foreign keys** pointing from
that domain into each hub — a quick read of how tightly each domain couples to
identity, tenancy, and the run/test core.

```mermaid
flowchart TB
    USERS[(users)]:::hub
    PROJECTS[(projects)]:::hub
    TEST_RUNS[(test_runs)]:::hub
    TEST_CASES[(test_cases)]:::hub
    CANON[(canonical_test_cases)]:::hub
    MANAGED[(managed_test_cases)]:::hub
    D0["Identity Tenancy  Access<br/>(11 tables)"]
    D1["Test Execution  Ingestion<br/>(14 tables)"]
    D1 -->|5 FK| USERS
    D1 -->|9 FK| PROJECTS
    D1 -->|2 FK| MANAGED
    D2["AI Analysis Pipeline<br/>(11 tables)"]
    D2 -->|1 FK| USERS
    D2 -->|1 FK| PROJECTS
    D2 -->|8 FK| TEST_RUNS
    D2 -->|4 FK| TEST_CASES
    D3["AI Evaluation  Models<br/>(7 tables)"]
    D3 -->|5 FK| USERS
    D4["Defects Releases  Gates<br/>(11 tables)"]
    D4 -->|7 FK| USERS
    D4 -->|7 FK| PROJECTS
    D4 -->|4 FK| TEST_RUNS
    D4 -->|1 FK| TEST_CASES
    D5["Test Management Authored Cas<br/>(10 tables)"]
    D5 -->|14 FK| USERS
    D5 -->|6 FK| PROJECTS
    D5 -->|1 FK| TEST_CASES
    D6["Knowledge RAG  Generation<br/>(6 tables)"]
    D6 -->|2 FK| USERS
    D6 -->|5 FK| PROJECTS
    D6 -->|1 FK| MANAGED
    D7["Analytics Comparison  Health<br/>(10 tables)"]
    D7 -->|5 FK| USERS
    D7 -->|7 FK| PROJECTS
    D7 -->|7 FK| TEST_RUNS
    D7 -->|1 FK| TEST_CASES
    D8["Platform Ops  Integrations<br/>(19 tables)"]
    D8 -->|14 FK| USERS
    D8 -->|11 FK| PROJECTS
    D8 -->|2 FK| TEST_RUNS
    classDef hub fill:#1f2937,stroke:#60a5fa,color:#fff;
```
## Per-domain entity-relationship diagrams

Each diagram shows the **intra-domain** foreign-key relationships. Columns are abbreviated to the primary key (`PK`), foreign keys (`FK`), and a few notable attributes; the full column list for every table is in [the schema reference below](#full-schema-reference). Cross-domain foreign keys (e.g. to `projects`, `users`, `test_runs`) are marked `FK` on the column but their relationship line is drawn only in the [cross-domain hub map](#cross-domain-hub-map) to keep each diagram legible.

### Identity, Tenancy & Access

```mermaid
erDiagram
    USERS ||--o{ PROJECTS : "manager_user_id"
    USERS ||--o{ PROJECTS : "default_qa_lead_user_id"
    USERS ||--o{ PROJECT_MEMBERS : "user_id"
    PROJECTS ||--o{ PROJECT_MEMBERS : "project_id"
    USERS ||--o{ API_KEYS : "user_id"
    PROJECTS ||--o{ API_KEYS : "project_id"
    USERS ||--o{ REFRESH_TOKEN_RECORDS : "user_id"
    USERS ||--o{ USER_INVITATIONS : "invited_by_id"
    USERS ||--o{ FEDERATED_IDENTITIES : "user_id"
    SSO_CONFIGURATIONS ||--o{ FEDERATED_IDENTITIES : "sso_config_id"
    SSO_CONFIGURATIONS ||--o{ SCIM_TOKENS : "sso_config_id"
    USERS ||--o{ SCIM_TOKENS : "created_by_id"
    USERS ||--o{ IDENTITY_EVENTS : "user_id"
    SSO_CONFIGURATIONS ||--o{ IDENTITY_EVENTS : "sso_config_id"
    USERS ||--o{ IDENTITY_EVENTS : "actor_id"
    USERS ||--o{ ACCESS_AUDIT_LOGS : "actor_user_id"
    USERS ||--o{ ACCESS_AUDIT_LOGS : "target_user_id"
    PROJECTS ||--o{ ACCESS_AUDIT_LOGS : "project_id"
    USERS {
        UUID id PK
        String email
        String role
        DateTime created_at
    }
    PROJECTS {
        UUID id PK
        UUID manager_user_id FK
        UUID default_qa_lead_user_id FK
        String name
        String slug
        DateTime created_at
    }
    PROJECT_MEMBERS {
        UUID id PK
        UUID user_id FK
        UUID project_id FK
        String role
        DateTime created_at
    }
    API_KEYS {
        UUID id PK
        UUID user_id FK
        UUID project_id FK
        String name
        DateTime created_at
    }
    REFRESH_TOKEN_RECORDS {
        UUID id PK
        UUID user_id FK
    }
    USER_INVITATIONS {
        UUID id PK
        UUID invited_by_id FK
        String email
        String role
        DateTime created_at
    }
    SSO_CONFIGURATIONS {
        UUID id PK
        DateTime created_at
    }
    FEDERATED_IDENTITIES {
        UUID id PK
        UUID user_id FK
        UUID sso_config_id FK
        DateTime created_at
    }
    SCIM_TOKENS {
        UUID id PK
        UUID sso_config_id FK
        UUID created_by_id FK
        String name
        DateTime created_at
    }
    IDENTITY_EVENTS {
        UUID id PK
        UUID user_id FK
        UUID sso_config_id FK
        UUID actor_id FK
        String event_type
        DateTime created_at
    }
    ACCESS_AUDIT_LOGS {
        UUID id PK
        UUID actor_user_id FK
        UUID target_user_id FK
        UUID project_id FK
        DateTime created_at
    }
```

### Test Execution & Ingestion

```mermaid
erDiagram
    TEST_RUNS ||--o{ TEST_CASES : "test_run_id"
    CANONICAL_TEST_CASES ||--o{ TEST_CASES : "canonical_test_case_id"
    TEST_CASES ||--o{ TEST_CASE_HISTORY : "test_case_id"
    TEST_RUNS ||--o{ TEST_CASE_HISTORY : "test_run_id"
    TEST_SUITES ||--o{ CANONICAL_TEST_CASES : "test_suite_id"
    TEST_RUNS ||--o{ CANONICAL_TEST_CASES : "first_seen_run_id"
    TEST_RUNS ||--o{ CANONICAL_TEST_CASES : "last_seen_run_id"
    TEST_RUNS ||--o{ CANONICAL_TEST_CASES : "deleted_at_run_id"
    CANONICAL_TEST_CASES ||--o{ TEST_STEPS : "canonical_test_case_id"
    TEST_RUNS ||--o{ TEST_STEPS : "source_test_run_id"
    TEST_STEPS ||--o{ TEST_STEPS : "parent_step_id (self)"
    CANONICAL_TEST_CASES ||--o{ TEST_STEP_RUNS : "canonical_test_case_id"
    TEST_RUNS ||--o{ TEST_STEP_RUNS : "source_test_run_id"
    CANONICAL_TEST_CASES ||--o{ TEST_ATTACHMENTS : "canonical_test_case_id"
    TEST_STEPS ||--o{ TEST_ATTACHMENTS : "test_step_id"
    TEST_RUNS ||--o{ TEST_ATTACHMENTS : "source_test_run_id"
    TEST_RUNS ||--o{ SUITE_RUN_REVIEWS : "test_run_id"
    TEST_CASES ||--o{ TEST_EXECUTION_REVIEWS : "test_case_id"
    TEST_RUNS ||--o{ SUITE_MEMBERSHIPS : "last_seen_run_id"
    TEST_RUNS ||--o{ SUITE_MEMBERSHIPS : "first_seen_run_id"
    TEST_RUNS ||--o{ SUITE_MEMBERSHIPS : "deleted_at_run_id"
    TEST_RUNS ||--o{ SUITE_MEMBERSHIP_EVENTS : "run_id"
    TEST_RUNS {
        UUID id PK
        UUID project_id FK
        String status
        DateTime created_at
    }
    TEST_CASES {
        UUID id PK
        UUID test_run_id FK
        UUID canonical_test_case_id FK
        UUID assigned_to_user_id FK
        UUID triage_updated_by_user_id FK
        String status
        DateTime created_at
    }
    TEST_SUITES {
        UUID id PK
        UUID project_id FK
        String name
        DateTime created_at
    }
    TEST_SUITE_OWNERS {
        UUID id PK
        UUID project_id FK
        UUID owner_user_id FK
        DateTime created_at
    }
    TEST_CASE_HISTORY {
        UUID id PK
        UUID test_case_id FK
        UUID test_run_id FK
        String status
        DateTime created_at
    }
    CANONICAL_TEST_CASES {
        UUID id PK
        UUID project_id FK
        UUID test_suite_id FK
        UUID first_seen_run_id FK
        UUID last_seen_run_id FK
        UUID deleted_at_run_id FK
        UUID managed_test_case_id FK
        String status
        DateTime created_at
    }
    TEST_STEPS {
        UUID id PK
        UUID canonical_test_case_id FK
        UUID source_test_run_id FK
        UUID parent_step_id FK
        String name
        String status
        DateTime created_at
    }
    TEST_STEP_RUNS {
        UUID id PK
        UUID canonical_test_case_id FK
        UUID source_test_run_id FK
        String name
        String status
        DateTime created_at
    }
    TEST_ATTACHMENTS {
        UUID id PK
        UUID canonical_test_case_id FK
        UUID test_step_id FK
        UUID source_test_run_id FK
        String name
        DateTime created_at
    }
    LIVE_SESSIONS {
        UUID id PK
        UUID project_id FK
        String status
        DateTime created_at
    }
    SUITE_RUN_REVIEWS {
        UUID id PK
        UUID project_id FK
        UUID test_run_id FK
        UUID reviewer_user_id FK
        String state
        DateTime created_at
    }
    TEST_EXECUTION_REVIEWS {
        UUID id PK
        UUID test_case_id FK
        UUID project_id FK
        UUID reviewed_by_user_id FK
        String state
        DateTime created_at
    }
    SUITE_MEMBERSHIPS {
        UUID id PK
        UUID project_id FK
        UUID managed_test_case_id FK
        UUID last_seen_run_id FK
        UUID first_seen_run_id FK
        UUID deleted_at_run_id FK
        String status
        DateTime created_at
    }
    SUITE_MEMBERSHIP_EVENTS {
        UUID id PK
        UUID project_id FK
        UUID run_id FK
        String event_type
        DateTime created_at
    }
```

### AI Analysis Pipeline

```mermaid
erDiagram
    AGENT_PIPELINE_RUNS ||--o{ AGENT_STAGE_RESULTS : "pipeline_run_id"
    AI_ANALYSIS ||--o{ AI_FEEDBACK : "analysis_id"
    AGENT_PIPELINE_RUNS ||--o{ FAILURE_CLUSTERS : "pipeline_run_id"
    AGENT_PIPELINE_RUNS ||--o{ AGENT_MEMORY_ENTRIES : "pipeline_run_id"
    AGENT_PIPELINE_RUNS {
        UUID id PK
        UUID test_run_id FK
        String status
        DateTime created_at
    }
    AGENT_STAGE_RESULTS {
        UUID id PK
        UUID pipeline_run_id FK
        String status
    }
    AI_ANALYSIS {
        UUID id PK
        UUID test_case_id FK
        DateTime created_at
    }
    AI_FEEDBACK {
        UUID id PK
        UUID analysis_id FK
        UUID test_case_id FK
        UUID user_id FK
        DateTime created_at
    }
    FAILURE_CLUSTERS {
        UUID id PK
        UUID test_run_id FK
        UUID pipeline_run_id FK
        DateTime created_at
    }
    DEEP_FINDINGS {
        UUID id PK
        UUID test_run_id FK
        DateTime created_at
    }
    CONTRACT_VIOLATIONS {
        UUID id PK
        UUID test_run_id FK
        UUID test_case_id FK
        DateTime created_at
    }
    AGENT_MEMORY_ENTRIES {
        UUID id PK
        UUID project_id FK
        UUID run_id FK
        UUID pipeline_run_id FK
        DateTime created_at
    }
    AI_PROVENANCE_RECORDS {
        UUID id PK
        UUID run_id FK
        DateTime created_at
    }
    RUN_INTELLIGENCE_SNAPSHOTS {
        UUID id PK
        UUID run_id FK
        DateTime created_at
    }
    EVIDENCE_ARTIFACTS {
        UUID id PK
        UUID run_id FK
        UUID test_case_id FK
        DateTime created_at
    }
```

### AI Evaluation & Models

```mermaid
erDiagram
    AI_EVAL_DATASETS ||--o{ AI_EVAL_RUNS : "dataset_id"
    MODEL_VERSIONS ||--o{ AI_EVAL_RUNS : "model_version_id"
    AI_EVAL_RUNS ||--o{ AI_EVAL_BASELINES : "eval_run_id"
    AI_EVAL_DATASETS ||--o{ AI_EVAL_BASELINES : "dataset_id"
    AI_EVAL_RUNS ||--o{ AI_EVAL_ITEM_OUTPUTS : "eval_run_id"
    PROJECTS ||--o{ AI_EVAL_RUNS : "project_id"
    PROJECTS ||--o{ AI_EVAL_GATE_RUNS : "project_id"
    PROJECTS ||--o{ AI_EVAL_SHADOW_PAIRS : "project_id"
    MODEL_VERSIONS {
        UUID id PK
        String status
        DateTime created_at
    }
    AI_EVAL_DATASETS {
        UUID id PK
        UUID created_by FK
        String name
        DateTime created_at
    }
    AI_EVAL_RUNS {
        UUID id PK
        UUID dataset_id FK
        UUID model_version_id FK
        UUID project_id FK
        UUID requested_by FK
        String metric_kind
        String status
    }
    AI_EVAL_ITEM_OUTPUTS {
        UUID id PK
        UUID eval_run_id FK
        Integer item_index
        String status
    }
    AI_EVAL_BASELINES {
        UUID id PK
        UUID eval_run_id FK
        UUID dataset_id FK
        UUID created_by FK
        DateTime created_at
    }
    AI_EVAL_GATE_RUNS {
        UUID id PK
        UUID project_id FK
        UUID evaluated_by FK
        String status
    }
    AI_EVAL_SHADOW_PAIRS {
        UUID id PK
        UUID project_id FK
        UUID labelled_by FK
        String agent_id
        String label_status
        DateTime created_at
    }
```

### Defects, Releases & Gates

```mermaid
erDiagram
    DEFECTS ||--o{ DEFECT_CANDIDATES : "promoted_defect_id"
    RELEASE_GATE_POLICIES ||--o{ RELEASE_DECISIONS : "policy_id"
    RELEASES ||--o{ RELEASE_PHASES : "release_id"
    RELEASES ||--o{ RELEASE_TEST_RUN_LINKS : "release_id"
    RELEASES ||--o{ RELEASE_OUTCOMES : "release_id"
    RELEASE_PHASES ||--o{ RELEASE_TEST_RUN_LINKS : "phase_id"
    RELEASES ||--o{ COMPLIANCE_PACKS : "release_id"
    DEFECTS {
        UUID id PK
        UUID test_case_id FK
        UUID project_id FK
        UUID approved_by FK
        DateTime created_at
        String title
    }
    DEFECT_CANDIDATES {
        UUID id PK
        UUID run_id FK
        UUID promoted_defect_id FK
        String title
        String status
        DateTime created_at
    }
    RELEASE_DECISIONS {
        UUID id PK
        UUID test_run_id FK
        UUID overridden_by FK
        UUID policy_id FK
        DateTime created_at
    }
    RELEASES {
        UUID id PK
        UUID project_id FK
        UUID created_by_id FK
        String name
        String status
        DateTime created_at
    }
    RELEASE_PHASES {
        UUID id PK
        UUID release_id FK
        String name
        String status
        DateTime created_at
    }
    RELEASE_TEST_RUN_LINKS {
        UUID id PK
        UUID release_id FK
        UUID test_run_id FK
        UUID phase_id FK
    }
    RELEASE_OUTCOMES {
        UUID id PK
        UUID release_id FK
        UUID project_id FK
        UUID marked_by_user_id FK
        String outcome_kind
        DateTime marked_at
    }
    RELEASE_GATE_POLICIES {
        UUID id PK
        UUID project_id FK
        UUID created_by FK
        UUID activated_by FK
        String name
        DateTime created_at
    }
    COMPLIANCE_PACKS {
        UUID id PK
        UUID release_id FK
        UUID project_id FK
        UUID test_run_id FK
        UUID generated_by_user_id FK
    }
    QUALITY_GATES {
        UUID id PK
        UUID project_id FK
        String name
        DateTime created_at
    }
    COVERAGE_SNAPSHOTS {
        UUID id PK
        UUID project_id FK
    }
```

### Test Management (Authored Cases)

```mermaid
erDiagram
    MANAGED_TEST_CASES ||--o{ TEST_CASE_VERSIONS : "test_case_id"
    MANAGED_TEST_CASES ||--o{ TEST_CASE_REVIEWS : "test_case_id"
    MANAGED_TEST_CASES ||--o{ TEST_CASE_COMMENTS : "test_case_id"
    TEST_CASE_COMMENTS ||--o{ TEST_CASE_COMMENTS : "parent_id (self)"
    MANAGED_TEST_CASES ||--o{ TEST_CASE_REQUIREMENT_LINKS : "test_case_id"
    MANAGED_TEST_CASES ||--o{ DUPLICATE_TEST_CASE_CANDIDATES : "case_a_id"
    MANAGED_TEST_CASES ||--o{ DUPLICATE_TEST_CASE_CANDIDATES : "case_b_id"
    MANAGED_TEST_CASES ||--o{ DISMISSED_DUPLICATE_PAIRS : "case_a_id"
    MANAGED_TEST_CASES ||--o{ DISMISSED_DUPLICATE_PAIRS : "case_b_id"
    TEST_PLANS ||--o{ TEST_PLAN_ITEMS : "plan_id"
    MANAGED_TEST_CASES ||--o{ TEST_PLAN_ITEMS : "test_case_id"
    MANAGED_TEST_CASES {
        UUID id PK
        UUID project_id FK
        UUID test_suite_id FK
        UUID author_id FK
        UUID assignee_id FK
        UUID reviewer_id FK
        UUID generation_batch_id FK
        String title
        String status
        DateTime created_at
    }
    TEST_CASE_VERSIONS {
        UUID id PK
        UUID test_case_id FK
        UUID changed_by_id FK
        UUID assignee_id FK
        String title
        String status
        DateTime created_at
    }
    TEST_CASE_REVIEWS {
        UUID id PK
        UUID test_case_id FK
        UUID reviewer_id FK
        UUID requested_by_id FK
        String status
        DateTime created_at
    }
    TEST_CASE_COMMENTS {
        UUID id PK
        UUID test_case_id FK
        UUID author_id FK
        UUID parent_id FK
        DateTime created_at
    }
    TEST_CASE_REQUIREMENT_LINKS {
        UUID id PK
        UUID project_id FK
        UUID test_case_id FK
        UUID created_by_id FK
        String requirement_key_norm
        String link_type
    }
    DUPLICATE_TEST_CASE_CANDIDATES {
        UUID id PK
        UUID project_id FK
        UUID case_a_id FK
        UUID case_b_id FK
        String status
    }
    DISMISSED_DUPLICATE_PAIRS {
        UUID id PK
        UUID project_id FK
        UUID case_a_id FK
        UUID case_b_id FK
        UUID dismissed_by_user_id FK
    }
    TEST_PLANS {
        UUID id PK
        UUID project_id FK
        UUID created_by_id FK
        UUID assigned_to_id FK
        String name
        String status
        DateTime created_at
    }
    TEST_PLAN_ITEMS {
        UUID id PK
        UUID plan_id FK
        UUID test_case_id FK
        UUID executed_by_id FK
        UUID test_case_result_id FK
        DateTime created_at
    }
    TEST_STRATEGIES {
        UUID id PK
        UUID project_id FK
        UUID created_by_id FK
        UUID approved_by_id FK
        String name
        String status
        DateTime created_at
    }
    TEST_CASE_AUDIT_LOGS {
        UUID id PK
        UUID project_id FK
        UUID actor_id FK
        DateTime created_at
    }
```

### Knowledge, RAG & Generation

```mermaid
erDiagram
    KNOWLEDGE_SOURCES ||--o{ KNOWLEDGE_SYNC_EVENTS : "source_id"
    KNOWLEDGE_SOURCES ||--o{ KNOWLEDGE_CHUNKS : "source_id"
    GENERATION_BATCHES ||--o{ GENERATION_CASE_SOURCES : "batch_id"
    KNOWLEDGE_SOURCES ||--o{ GENERATION_CASE_SOURCES : "source_id"
    GENERATION_BATCHES ||--o{ REQUIREMENT_COVERAGE : "batch_id"
    KNOWLEDGE_SOURCES {
        UUID id PK
        UUID project_id FK
        UUID owner_id FK
        String title
        DateTime created_at
    }
    KNOWLEDGE_SYNC_EVENTS {
        UUID id PK
        UUID source_id FK
        UUID project_id FK
        String status
        DateTime created_at
    }
    KNOWLEDGE_CHUNKS {
        UUID id PK
        UUID source_id FK
        UUID project_id FK
        DateTime created_at
    }
    GENERATION_BATCHES {
        UUID id PK
        UUID project_id FK
        UUID created_by_id FK
        String status
        DateTime created_at
    }
    GENERATION_CASE_SOURCES {
        UUID id PK
        UUID batch_id FK
        UUID case_id FK
        UUID source_id FK
        DateTime created_at
    }
    REQUIREMENT_COVERAGE {
        UUID id PK
        UUID batch_id FK
        UUID project_id FK
        DateTime created_at
    }
```

### Analytics, Comparison & Health

```mermaid
erDiagram
    RUN_BASELINES {
        UUID id PK
        UUID run_id FK
        UUID baseline_run_id FK
    }
    RUN_DIFFS {
        UUID id PK
        UUID run_id FK
        UUID baseline_run_id FK
    }
    RUN_COMPARISON_REPORTS {
        UUID id PK
        UUID project_id FK
        UUID left_run_id FK
        UUID right_run_id FK
        UUID created_by_user_id FK
        String status
        DateTime created_at
    }
    PERF_BASELINES {
        UUID id PK
        UUID project_id FK
        DateTime created_at
    }
    TENANT_METRIC_SNAPSHOTS {
        UUID id PK
        UUID project_id FK
    }
    TENANT_ONBOARDING_STATUS {
        UUID id PK
        UUID project_id FK
        UUID completed_by FK
        String status
        DateTime created_at
    }
    PRODUCT_USAGE_EVENTS {
        UUID id PK
        UUID user_id FK
        UUID project_id FK
        DateTime created_at
    }
    FLAKY_COACH_RESULTS {
        UUID id PK
        UUID project_id FK
        DateTime created_at
    }
    TEST_HEALTH_RECOMMENDATIONS {
        UUID id PK
        UUID test_run_id FK
        UUID test_case_id FK
        DateTime created_at
    }
    FLAKY_QUARANTINE_REQUESTS {
        UUID id PK
        UUID project_id FK
        UUID approved_by_user_id FK
        UUID rejected_by_user_id FK
        String status
        DateTime created_at
    }
```

### Platform, Ops & Integrations

```mermaid
erDiagram
    SECRET_REFS ||--o{ APP_SETTINGS : "secret_ref_id"
    WEBHOOK_SUBSCRIPTIONS ||--o{ WEBHOOK_DELIVERIES : "subscription_id"
    SAVED_VIEWS ||--o{ DIGEST_SUBSCRIPTIONS : "saved_view_id"
    CHAT_SESSIONS ||--o{ CHAT_MESSAGES : "session_id"
    APP_SETTINGS {
        String key PK
        UUID secret_ref_id FK
        UUID updated_by FK
    }
    SECRET_REFS {
        UUID id PK
        UUID updated_by FK
        DateTime created_at
    }
    SETTINGS_AUDIT_LOG {
        UUID id PK
        UUID actor_id FK
        DateTime created_at
    }
    FEATURE_FLAGS {
        UUID id PK
        UUID updated_by_user_id FK
        DateTime created_at
    }
    NOTIFICATION_PREFERENCES {
        UUID id PK
        UUID user_id FK
        UUID project_id FK
        DateTime created_at
    }
    NOTIFICATION_LOGS {
        UUID id PK
        UUID user_id FK
        UUID project_id FK
        UUID run_id FK
        String event_type
        String title
        String status
        DateTime created_at
    }
    INTEGRATION_HEALTH_CHECKS {
        String provider PK
        String scope_key PK
        String status
    }
    INTEGRATION_PROBE_RESULTS {
        UUID id PK
        String status
    }
    WEBHOOK_SUBSCRIPTIONS {
        UUID id PK
        UUID project_id FK
        UUID updated_by_user_id FK
        String name
        DateTime created_at
    }
    WEBHOOK_DELIVERIES {
        UUID id PK
        UUID subscription_id FK
        String event_type
        String status
        DateTime created_at
    }
    GITHUB_INTEGRATIONS {
        UUID id PK
        UUID project_id FK
        UUID updated_by_user_id FK
        DateTime created_at
    }
    SAVED_VIEWS {
        UUID id PK
        UUID user_id FK
        UUID project_id FK
        String name
        DateTime created_at
    }
    DIGEST_SUBSCRIPTIONS {
        UUID id PK
        UUID user_id FK
        UUID project_id FK
        UUID saved_view_id FK
        String name
        DateTime created_at
    }
    REPORT_SHARE_LINKS {
        UUID id PK
        UUID run_id FK
        UUID project_id FK
        UUID created_by_id FK
        DateTime created_at
    }
    SERVICE_OWNERSHIP_RULES {
        UUID id PK
        UUID project_id FK
        UUID created_by FK
        DateTime created_at
    }
    PROJECT_LLM_QUOTA {
        UUID id PK
        UUID project_id FK
        UUID updated_by_user_id FK
        DateTime created_at
    }
    PROJECT_LLM_USAGE {
        UUID id PK
        UUID project_id FK
    }
    CHAT_SESSIONS {
        UUID id PK
        UUID user_id FK
        UUID project_id FK
        String title
        DateTime created_at
    }
    CHAT_MESSAGES {
        UUID id PK
        UUID session_id FK
        String role
        DateTime created_at
    }
```

## Non-relational stores

These hold data that is keyed back to PostgreSQL ids but does not live in the
relational schema. (Collection/key names reflect the current implementation —
verify against `backend/app/db/mongo.py`, `redis_client.py`, `storage.py`,
`chroma.py` before relying on an exact name.)

### MongoDB collections (immutable logs / large blobs)

| Collection | Keyed by | Holds |
|------------|----------|-------|
| `raw_allure_json` | `test_case_id` | Raw Allure result JSON per test |
| `rest_api_payloads` | `test_run_id`, `test_case_id`, `seq` | Captured HTTP exchanges, redacted before storage (W23d AGT-14; see below) |
| `ai_analysis_payloads` | `test_case_id` | Full LLM chain-of-thought + token counts per classification |
| `run_summaries` | `test_run_id` (unique) | Generated executive run summary |
| `live_execution_events` | `session_id`, `seq` | Raw live-runner event timeline |

### Redis key spaces (broker, cache, live state)

| Key / Stream | Type | Purpose |
|--------------|------|---------|
| `testlookup:stream:live_events` | Stream | Live test events; consumed by the FastAPI `LiveEventStreamConsumer` (group `testlookup_live_group`) |
| `testlookup:stream:ingestion` | Stream | MinIO-sentinel ingestion jobs |
| `testlookup:stream:dlq` | Stream | Dead-letter for events that exhausted the retry budget |
| `session::{session_id}` | Hash | Per-live-session state (status, run_id, counters) |
| `session::{session_id}:tests` | Sorted Set | Buffered per-test events (capped, drained mid-session) |
| `ai_pipeline_queue:{project_id}` | Sorted Set | Debounced run ids awaiting the AI pipeline (Phase 3 debouncer) |
| `config:analysis_mode` | String | Cached analysis-mode override |
| Celery broker / result backend | — | `REDIS_URL` (db 0) broker, result backend (db 1) |

### MinIO / S3 buckets (artifacts)

| Bucket (default) | Holds |
|------------------|-------|
| `test-telemetry` | Raw uploaded report files + parsed JSON |
| `knowledge-docs` | Cached + chunked RAG knowledge docs |
| `training-data` | JSONL fine-tune exports |
| (presigned) | Report PDFs, compliance-pack ZIPs |

### ChromaDB (optional)

Per-project collection `{project_id}_embeddings` — embedded test cases / error
messages / stack traces for semantic search. Disabled when `AI_OFFLINE_MODE` or
the optional vector backend is not configured.

## Keeping these docs current

The [full schema reference](#full-schema-reference) is generated, not
hand-maintained. The extractor is **`scripts/gen_schema_docs.py`** — it walks
`backend/app/models/postgres.py` with Python's `ast` module, so it needs no
database connection and no app import, and is safe to run anywhere including an
air-gapped box.

```bash
python scripts/gen_schema_docs.py --check          # drift vs this file (exit 1 on drift)
python scripts/gen_schema_docs.py --emit <table>   # regenerate one entry
python scripts/gen_schema_docs.py --list           # table -> model
```

After changing `models/postgres.py`:

1. `--check` to see what drifted.
2. `--emit` the affected tables and paste the entries back into the matching
   domain section, updating the per-domain counts in [Domains](#domains).
3. Add the matching Alembic migration (`backend/migrations/versions/NNNN_*.py`)
   and confirm `database.single-alembic-head` stays green.

> **Why the script is now committed.** The previous version of this section said
> the extractor "lives in the PR that introduced these docs" — so it was not in
> the repo and this file could not actually be regenerated. It drifted **13
> tables** (96 documented against 109 declared) plus **31 columns across 8
> already-documented tables** before that was noticed. A generated document
> whose generator is missing is a hand-maintained document that nobody knows
> they are hand-maintaining.

---
## Full schema reference

Generated incrementally from `backend/app/models/postgres.py` — **152 of 157 declared tables** are currently documented. The extractor reports the remaining historical gaps. Types are the SQLAlchemy column types (PostgreSQL dialect). `PK`=primary key, `FK →`=foreign key target, `NN`=NOT NULL, `U`=unique, `IX`=indexed, `def`=has default/server_default.

### Identity, Tenancy & Access

#### `users`  <sub>(model `User`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `email` | `String(255)` |  | NN U IX |  |
| `username` | `String(100)` |  | NN U IX |  |
| `full_name` | `String(255)` |  |  |  |
| `hashed_password` | `String(255)` |  | NN |  |
| `role` | `String(20)` |  | NN def |  |
| `is_active` | `Boolean` |  | NN def |  |
| `must_change_password` | `Boolean` |  | NN def |  |
| `avatar_color` | `String(20)` |  |  |  |
| `mfa_enabled` | `Boolean` |  | NN def |  |
| `mfa_enrolled_at` | `DateTime` |  |  |  |
| `mfa_last_used_step` | `BigInteger` |  |  |  |
| `last_login_at` | `DateTime` |  |  |  |
| `failed_login_attempts` | `Integer` |  | NN def |  |
| `locked_until` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

#### `projects`  <sub>(model `Project`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `name` | `String(255)` |  | NN IX |  |
| `slug` | `String(100)` |  | NN U IX |  |
| `description` | `Text` |  |  |  |
| `jira_project_key` | `String(50)` |  |  |  |
| `splunk_index` | `String(255)` |  |  |  |
| `ocp_namespace` | `String(255)` |  |  |  |
| `jenkins_job_pattern` | `String(500)` |  |  |  |
| `component_owner_map` | `JSON` |  |  |  |
| `start_date` | `DateTime` |  |  |  |
| `end_date` | `DateTime` |  |  |  |
| `tags` | `JSON` |  |  |  |
| `is_active` | `Boolean` |  | NN def |  |
| `manager_user_id` | `UUID` | FK | IX | → `users.id` |
| `default_qa_lead_user_id` | `UUID` | FK | IX | → `users.id` |
| `require_case_review` | `Boolean` |  | NN def |  |
| `automation_target_pct` | `SmallInteger` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ CHECK `ck_projects_automation_target_pct` (`automation_target_pct BETWEEN 0 AND 100`, migration 0228 only; default 60 — the library health's automation target, W13 TCL-03)

#### `project_members`  <sub>(model `ProjectMember`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `UUID` | FK | NN | → `users.id` |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `role` | `String(20)` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`user_id`, `project_id`)

#### `api_keys`  <sub>(model `ApiKey`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `UUID` | FK | NN | → `users.id` |
| `project_id` | `UUID` | FK | IX | → `projects.id` |
| `name` | `String(100)` |  | NN |  |
| `key_hash` | `String(255)` |  | NN U |  |
| `key_hint` | `String(12)` |  | NN |  |
| `scopes` | `JSON` |  | NN def |  |
| `is_active` | `Boolean` |  | NN def |  |
| `expires_at` | `DateTime` |  |  |  |
| `last_used_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

#### `refresh_token_records`  <sub>(model `RefreshTokenRecord`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `UUID` | FK | NN | → `users.id` |
| `jti_hash` | `String(64)` |  | NN |  |
| `issued_at` | `DateTime` |  | NN def |  |
| `expires_at` | `DateTime` |  | NN |  |
| `revoked_at` | `DateTime` |  |  |  |
| `rotated_to_id` | `UUID` |  |  |  |
| `replay_detected` | `Boolean` |  | NN def |  |

_Constraints:_ Index(`ix_rtr_jti_hash`, `jti_hash`); Index(`ix_rtr_user_id`, `user_id`); Index(`ix_rtr_expires_at`, `expires_at`)

#### `user_invitations`  <sub>(model `UserInvitation`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `email` | `String(255)` |  | NN IX |  |
| `role` | `String(20)` |  | NN def |  |
| `token` | `String(64)` |  | NN U |  |
| `invited_by_id` | `UUID` | FK |  | → `users.id` |
| `is_used` | `Boolean` |  | NN def |  |
| `expires_at` | `DateTime` |  | NN |  |
| `created_at` | `DateTime` |  | NN def |  |

#### `sso_configurations`  <sub>(model `SSOConfiguration`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `display_name` | `String(255)` |  | NN |  |
| `provider_type` | `String(20)` |  | NN def |  |
| `idp_entity_id` | `String(1000)` |  | NN |  |
| `idp_sso_url` | `String(2000)` |  | NN |  |
| `idp_slo_url` | `String(2000)` |  |  |  |
| `idp_certificate` | `Text` |  | NN |  |
| `sp_entity_id` | `String(1000)` |  | NN |  |
| `sp_acs_url` | `String(2000)` |  | NN |  |
| `audience` | `String(1000)` |  |  |  |
| `role_mapping` | `JSON` |  | def |  |
| `default_role` | `String(20)` |  | NN def |  |
| `group_attribute` | `String(255)` |  |  |  |
| `enforcement_mode` | `String(20)` |  | NN def |  |
| `is_active` | `Boolean` |  | NN def |  |
| `last_test_at` | `DateTime` |  |  |  |
| `last_test_success` | `Boolean` |  |  |  |
| `last_test_error` | `Text` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_sso_config_active`, `is_active`)

#### `federated_identities`  <sub>(model `FederatedIdentity`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `UUID` | FK | NN | → `users.id` |
| `sso_config_id` | `UUID` | FK | NN | → `sso_configurations.id` |
| `external_id` | `String(1000)` |  | NN |  |
| `external_email` | `String(255)` |  |  |  |
| `external_display_name` | `String(500)` |  |  |  |
| `external_groups` | `JSON` |  | def |  |
| `last_login_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`sso_config_id`, `external_id`); Index(`ix_federated_user`, `user_id`)

#### `scim_tokens`  <sub>(model `SCIMToken`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `name` | `String(255)` |  | NN |  |
| `token_hash` | `String(64)` |  | NN U |  |
| `token_hint` | `String(12)` |  | NN |  |
| `sso_config_id` | `UUID` | FK |  | → `sso_configurations.id` |
| `created_by_id` | `UUID` | FK |  | → `users.id` |
| `is_active` | `Boolean` |  | NN def |  |
| `last_used_at` | `DateTime` |  |  |  |
| `expires_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_scim_token_hash`, `token_hash`)

#### `identity_events`  <sub>(model `IdentityEvent`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `event_type` | `String(40)` |  | NN |  |
| `user_id` | `UUID` | FK |  | → `users.id` |
| `sso_config_id` | `UUID` | FK |  | → `sso_configurations.id` |
| `actor_id` | `UUID` | FK |  | → `users.id` |
| `actor_name` | `String(200)` |  |  |  |
| `detail` | `JSON` |  |  |  |
| `ip_address` | `String(45)` |  |  |  |
| `success` | `Boolean` |  | NN def |  |
| `error_message` | `Text` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_identity_event_type`, `event_type`); Index(`ix_identity_event_user`, `user_id`); Index(`ix_identity_event_created`, `created_at`)

#### `access_audit_logs`  <sub>(model `AccessAuditLog`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `actor_user_id` | `UUID` | FK |  | → `users.id` |
| `actor_name` | `String(200)` |  |  |  |
| `target_user_id` | `UUID` | FK |  | → `users.id` |
| `project_id` | `UUID` | FK |  | → `projects.id` |
| `action` | `String(50)` |  | NN |  |
| `before_value` | `JSON` |  |  |  |
| `after_value` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_aal_actor`, `actor_user_id`); Index(`ix_aal_target`, `target_user_id`); Index(`ix_aal_created`, `created_at`)

#### `mfa_recovery_codes`  <sub>(model `MfaRecoveryCode`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `ForeignKey` | FK | NN | `users.id` |
| `code_hash` | `String(64)` |  | NN U |  |
| `used_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

### Test Execution & Ingestion

#### `test_runs`  <sub>(model `TestRun`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `build_number` | `String(100)` |  | NN |  |
| `jenkins_job` | `String(500)` |  |  |  |
| `trigger_source` | `String(50)` |  |  |  |
| `branch` | `String(255)` |  |  |  |
| `commit_hash` | `String(64)` |  |  |  |
| `status` | `String(20)` |  | NN def |  |
| `ingestion_source` | `String(20)` |  | NN def |  |
| `ci_provider` | `String(30)` |  |  |  |
| `ci_repo` | `String(300)` |  |  |  |
| `pr_number` | `Integer` |  |  |  |
| `ci_actor` | `String(120)` |  |  |  |
| `ci_run_url` | `String(1000)` |  |  |  |
| `total_tests` | `Integer` |  | NN def |  |
| `passed_tests` | `Integer` |  | NN def |  |
| `failed_tests` | `Integer` |  | NN def |  |
| `skipped_tests` | `Integer` |  | NN def |  |
| `broken_tests` | `Integer` |  | NN def |  |
| `pass_rate` | `Float` |  |  |  |
| `duration_ms` | `Integer` |  |  |  |
| `ocp_pod_name` | `String(255)` |  |  |  |
| `ocp_node` | `String(255)` |  |  |  |
| `ocp_namespace` | `String(255)` |  |  |  |
| `ocp_metadata` | `JSON` |  |  |  |
| `minio_prefix` | `String(1000)` |  |  |  |
| `tags` | `JSON` |  |  |  |
| `primary_suite_name` | `String(500)` |  | IX |  |
| `suite_names` | `JSON` |  |  |  |
| `event_archive` | `JSONB` |  |  |  |
| `event_archive_at` | `DateTime` |  |  |  |
| `run_context` | `JSONB` |  |  |  |
| `start_time` | `DateTime` |  |  |  |
| `end_time` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `build_number`, `jenkins_job`); Index(`ix_test_runs_project_status`, `project_id`, `status`); Index(`ix_test_runs_created_at`, `created_at`); Index(`ix_test_runs_project_status_created`, `project_id`, `status`, `created_at`); Index(`ix_test_runs_project_branch_created`, `project_id`, `coalesce(lower(branch), '')`, `created_at`)

#### `test_cases`  <sub>(model `TestCase`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `test_fingerprint` | `String(64)` |  | NN IX |  |
| `canonical_test_case_id` | `UUID` | FK |  | → `canonical_test_cases.id` |
| `test_name` | `String(1000)` |  | NN |  |
| `full_name` | `String(2000)` |  |  |  |
| `suite_name` | `String(500)` |  |  |  |
| `class_name` | `String(500)` |  |  |  |
| `package_name` | `String(500)` |  |  |  |
| `status` | `String(20)` |  | NN def |  |
| `duration_ms` | `Integer` |  |  |  |
| `severity` | `String(20)` |  |  |  |
| `feature` | `String(500)` |  |  |  |
| `story` | `String(500)` |  |  |  |
| `epic` | `String(500)` |  |  |  |
| `owner` | `String(255)` |  |  |  |
| `tags` | `JSON` |  |  |  |
| `failure_category` | `String(30)` |  |  |  |
| `error_message` | `Text` |  |  |  |
| `assigned_to_user_id` | `UUID` | FK | IX | → `users.id` |
| `triage_status` | `String(30)` |  | NN def |  |
| `triage_notes` | `String(2000)` |  |  |  |
| `triage_updated_at` | `DateTime` |  |  |  |
| `triage_updated_by_user_id` | `UUID` | FK |  | → `users.id` |
| `retry_count` | `Integer` |  |  |  |
| `is_flaky_run` | `Boolean` |  |  |  |
| `stack_trace` | `Text` |  |  |  |
| `step_count` | `Integer` |  |  |  |
| `minio_s3_prefix` | `String(1000)` |  |  |  |
| `has_attachments` | `Boolean` |  | NN def |  |
| `search_vector` | `TSVECTOR` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`test_run_id`, `test_fingerprint`); Index(`ix_test_cases_run_status`, `test_run_id`, `status`); Index(`ix_test_cases_run_suite`, `test_run_id`, `suite_name`); Index(`ix_test_cases_fingerprint`, `test_fingerprint`); Index(`ix_test_cases_search`, `search_vector`); Index(`ix_test_cases_canonical`, `canonical_test_case_id`); Index(`ix_test_cases_assignee_triage`, `assigned_to_user_id`, `triage_status`)

#### `test_suites`  <sub>(model `TestSuite`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `name` | `String(500)` |  | NN |  |
| `description` | `Text` |  |  |  |
| `is_default` | `Boolean` |  | NN def |  |
| `tags` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `name`); Index(`ix_test_suites_project_id`, `project_id`); Index(`ix_test_suites_project_default`, `project_id`)

#### `test_suite_owners`  <sub>(model `TestSuiteOwner`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `suite_name` | `String(500)` |  | NN |  |
| `owner_user_id` | `UUID` | FK |  | → `users.id` |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `suite_name`); Index(`ix_test_suite_owners_project_id`, `project_id`)

#### `test_case_history`  <sub>(model `TestCaseHistory`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_case_id` | `UUID` | FK | NN | → `test_cases.id` |
| `test_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `test_fingerprint` | `String(64)` |  | NN |  |
| `status` | `String(20)` |  | NN |  |
| `duration_ms` | `Integer` |  |  |  |
| `failure_category` | `String(30)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_history_fingerprint_date`, `test_fingerprint`, `created_at`); Index(`ix_history_test_case_id`, `test_case_id`); Index(`ix_history_test_run_id`, `test_run_id`)

#### `canonical_test_cases`  <sub>(model `CanonicalTestCase`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `test_suite_id` | `UUID` | FK | NN | → `test_suites.id` |
| `test_fingerprint` | `String(64)` |  | NN |  |
| `test_name` | `String(1000)` |  | NN |  |
| `class_name` | `String(500)` |  |  |  |
| `status` | `String(20)` |  | NN def |  |
| `source` | `String(20)` |  | NN def |  |
| `first_seen_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `last_seen_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `deleted_at_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `managed_test_case_id` | `UUID` | FK |  | → `managed_test_cases.id` |
| `review_tag` | `String(50)` |  |  |  |
| `tags` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `test_fingerprint`); Index(`ix_ctc_project_id`, `project_id`); Index(`ix_ctc_test_suite_id`, `test_suite_id`); Index(`ix_ctc_project_status`, `project_id`, `status`); Index(`ix_ctc_fingerprint`, `test_fingerprint`)

#### `test_steps`  <sub>(model `TestStep`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `canonical_test_case_id` | `UUID` | FK | NN | → `canonical_test_cases.id` |
| `source_test_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `parent_step_id` | `UUID` | FK |  | → `test_steps.id` |
| `ordinal` | `Integer` |  | NN |  |
| `depth` | `Integer` |  | NN def |  |
| `name` | `String(2000)` |  | NN |  |
| `keyword` | `String(50)` |  |  |  |
| `status` | `String(20)` |  | NN |  |
| `duration_ms` | `Integer` |  |  |  |
| `start_ms` | `BigInteger` |  |  |  |
| `assertion_message` | `Text` |  |  |  |
| `assertion_trace` | `Text` |  |  |  |
| `expected_value` | `Text` |  |  |  |
| `actual_value` | `Text` |  |  |  |
| `parameters` | `JSONB` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_test_steps_canonical_ordinal`, `canonical_test_case_id`, `ordinal`); Index(`ix_test_steps_parent`, `parent_step_id`); Index(`ix_test_steps_source_run`, `source_test_run_id`)

#### `test_step_runs`  <sub>(model `TestStepRun`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `canonical_test_case_id` | `UUID` | FK | NN | → `canonical_test_cases.id` |
| `source_test_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `ordinal` | `Integer` |  | NN |  |
| `depth` | `Integer` |  | NN def |  |
| `name` | `String(2000)` |  | NN |  |
| `keyword` | `String(50)` |  |  |  |
| `status` | `String(20)` |  | NN |  |
| `duration_ms` | `Integer` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`canonical_test_case_id`, `source_test_run_id`, `ordinal`); Index(`ix_test_step_runs_source_run`, `source_test_run_id`)

#### `test_attachments`  <sub>(model `TestAttachment`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `canonical_test_case_id` | `UUID` | FK | NN | → `canonical_test_cases.id` |
| `test_step_id` | `UUID` | FK |  | → `test_steps.id` |
| `source_test_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `name` | `String(500)` |  | NN |  |
| `source_ref` | `String(1000)` |  |  |  |
| `media_type` | `String(100)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_test_attachments_canonical`, `canonical_test_case_id`); Index(`ix_test_attachments_step`, `test_step_id`)

#### `live_sessions`  <sub>(model `LiveSession`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `run_id` | `String(100)` |  | NN IX |  |
| `client_name` | `String(255)` |  | NN |  |
| `machine_id` | `String(255)` |  |  |  |
| `build_number` | `String(100)` |  |  |  |
| `framework` | `String(50)` |  |  |  |
| `branch` | `String(255)` |  |  |  |
| `commit_hash` | `String(64)` |  |  |  |
| `session_token_hash` | `String(64)` |  | NN U IX |  |
| `status` | `String(20)` |  | NN IX def |  |
| `release_name` | `String(255)` |  |  |  |
| `launch_name` | `String(255)` |  |  |  |
| `suite_name` | `String(500)` |  |  |  |
| `total_tests` | `Integer` |  | NN def |  |
| `events_received` | `Integer` |  | NN def |  |
| `extra_metadata` | `JSON` |  |  |  |
| `started_at` | `DateTime` |  | NN |  |
| `last_event_at` | `DateTime` |  |  |  |
| `completed_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_live_sessions_project_status`, `project_id`, `status`); Index(`ix_live_sessions_token_hash`, `session_token_hash`); Index(`ix_live_sessions_started_at`, `started_at`); Index(`ux_live_sessions_active_project_run`, `project_id`, `run_id`)

#### `suite_run_reviews`  <sub>(model `SuiteRunReview`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `suite_name` | `String(500)` |  | NN |  |
| `test_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `reviewer_user_id` | `UUID` | FK |  | → `users.id` |
| `state` | `String(20)` |  | NN def |  |
| `note` | `Text` |  |  |  |
| `reviewed_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`test_run_id`, `suite_name`); Index(`ix_suite_run_reviews_project_suite`, `project_id`, `suite_name`); Index(`ix_suite_run_reviews_state`, `state`); Index(`ix_suite_run_reviews_test_run_id`, `test_run_id`)

#### `test_execution_reviews`  <sub>(model `TestExecutionReview`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_case_id` | `UUID` | FK | NN | → `test_cases.id` |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `state` | `String(30)` |  | NN def |  |
| `reviewed_by_user_id` | `UUID` | FK |  | → `users.id` |
| `defect_link` | `String(2000)` |  |  |  |
| `note` | `Text` |  |  |  |
| `transitioned_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`test_case_id`); CheckConstraint(`state IN ('pending_review', 'reviewed', 'defect_filed', 'false_positive', 'reproducible')`); CheckConstraint(`state <> 'defect_filed' OR NULLIF(BTRIM(defect_link), '') IS NOT NULL`); Index(`ix_ter_project_state`, `project_id`, `state`); Index(`ix_ter_reviewed_by`, `reviewed_by_user_id`)

#### `suite_memberships`  <sub>(model `SuiteMembership`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `suite_name` | `String(500)` |  | NN |  |
| `test_fingerprint` | `String(64)` |  | NN |  |
| `test_name` | `String(1000)` |  | NN |  |
| `class_name` | `String(500)` |  |  |  |
| `managed_test_case_id` | `UUID` | FK |  | → `managed_test_cases.id` |
| `source` | `String(20)` |  | NN def |  |
| `status` | `String(20)` |  | NN def |  |
| `last_seen_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `first_seen_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `deleted_at_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `review_tag` | `String(50)` |  |  |  |
| `tags` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `suite_name`, `test_fingerprint`); Index(`ix_sm_project_suite`, `project_id`, `suite_name`); Index(`ix_sm_fingerprint`, `test_fingerprint`); Index(`ix_sm_status`, `status`)

#### `suite_membership_events`  <sub>(model `SuiteMembershipEvent`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `suite_name` | `String(500)` |  | NN |  |
| `test_fingerprint` | `String(64)` |  | NN |  |
| `test_name` | `String(1000)` |  | NN def |  |
| `event_type` | `String(20)` |  | NN |  |
| `run_id` | `UUID` | FK |  | → `test_runs.id` |
| `old_values` | `JSON` |  |  |  |
| `new_values` | `JSON` |  |  |  |
| `details` | `Text` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_sme_project_suite`, `project_id`, `suite_name`, `created_at`); Index(`ix_sme_run`, `run_id`)

#### `run_commit_ranges`  <sub>(model `RunCommitRange`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `run_id` | `ForeignKey` | FK | NN | `test_runs.id` |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `base_commit` | `String(64)` |  |  |  |
| `head_commit` | `String(64)` |  |  |  |
| `base_run_id` | `UUID` |  |  |  |
| `source` | `String(20)` |  | NN def |  |
| `base_source` | `String(30)` |  | NN def |  |
| `commits` | `JSONB` |  | NN def |  |
| `resolved_at` | `DateTime` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |

#### `drop_folder_builds`  <sub>(model `DropFolderBuild`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `build_prefix` | `String(1024)` |  | NN |  |
| `project_segment` | `String(100)` |  | NN |  |
| `status` | `String(10)` |  | NN def |  |
| `sentinel_etag` | `String(255)` |  |  |  |
| `sentinel_last_modified` | `DateTime` |  |  |  |
| `first_seen_at` | `DateTime` |  | NN def |  |
| `last_checked_at` | `DateTime` |  | NN def |  |
| `queued_at` | `DateTime` |  |  |  |
| `task_id` | `String(64)` |  |  |  |

_Constraints:_ the build prefix is unique (`uq_dfb_build_prefix`); `status` is one of pending, queued, baseline, abandoned, refused; a queued row carries its task id and time; a partial index covers the pending rows. One row per `<project>/runs/<build>/` folder the drop-folder watcher (W34 STRAT-13) has examined; rows outlive runs, so a deleted run whose objects stay in the bucket is not ingested again.

### AI Analysis Pipeline

#### `agent_pipeline_runs`  <sub>(model `AgentPipelineRun`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `requested_by` | `UUID` | FK |  | → `users.id` |
| `workflow_type` | `String(20)` |  | NN def |  |
| `status` | `String(20)` |  | NN def |  |
| `started_at` | `DateTime` |  |  |  |
| `completed_at` | `DateTime` |  |  |  |
| `error` | `Text` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `execution_metadata` | `JSON` |  |  |  |
| `provenance_metadata` | `JSON` |  |  |  |

_Constraints:_ Index(`ix_pipeline_runs_test_run`, `test_run_id`); Index(`ix_pipeline_runs_status`, `status`)

#### `agent_stage_results`  <sub>(model `AgentStageResult`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `pipeline_run_id` | `UUID` | FK | NN | → `agent_pipeline_runs.id` |
| `stage_name` | `String(50)` |  | NN |  |
| `status` | `String(20)` |  | NN def |  |
| `started_at` | `DateTime` |  |  |  |
| `completed_at` | `DateTime` |  |  |  |
| `result_data` | `JSON` |  |  |  |
| `error` | `Text` |  |  |  |
| `skipped_reason` | `Text` |  |  |  |
| `execution_path` | `String(50)` |  |  |  |
| `fallback_used` | `Boolean` |  |  |  |
| `checkpoint_data` | `JSON` |  |  |  |
| `input_tokens` | `Integer` |  |  |  |
| `output_tokens` | `Integer` |  |  |  |
| `total_tokens` | `Integer` |  |  |  |
| `llm_calls_count` | `Integer` |  |  |  |
| `cost_usd` | `Float` |  |  |  |
| `error_category` | `String(30)` |  |  |  |
| `confidence_score` | `Integer` |  |  |  |
| `evidence_count` | `Integer` |  |  |  |
| `route_rationale` | `Text` |  |  |  |
| `decision_log` | `JSON` |  |  |  |
| `fallback_reason` | `String(200)` |  |  |  |
| `analysis_mode` | `String(20)` |  |  |  |

_Constraints:_ Index(`ix_stage_results_pipeline`, `pipeline_run_id`); Index(`ix_agent_stage_results_stage_status`, `stage_name`, `status`)

#### `ai_analysis`  <sub>(model `AIAnalysis`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_case_id` | `UUID` | FK | NN U | → `test_cases.id` |
| `root_cause_summary` | `Text` |  |  |  |
| `failure_category` | `String(30)` |  |  |  |
| `backend_error_found` | `Boolean` |  | NN def |  |
| `pod_issue_found` | `Boolean` |  | NN def |  |
| `is_flaky` | `Boolean` |  | NN def |  |
| `confidence_score` | `Integer` |  |  |  |
| `recommended_actions` | `JSON` |  |  |  |
| `evidence_references` | `JSON` |  |  |  |
| `tools_used` | `JSON` |  |  |  |
| `role_actions` | `JSON` |  |  |  |
| `llm_provider` | `String(50)` |  |  |  |
| `llm_model` | `String(100)` |  |  |  |
| `requires_human_review` | `Boolean` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `routing_metadata` | `JSONB` |  |  |  |

#### `ai_feedback`  <sub>(model `AIFeedback`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `analysis_id` | `UUID` | FK | NN | → `ai_analysis.id` |
| `test_case_id` | `UUID` | FK | NN IX | → `test_cases.id` |
| `user_id` | `UUID` | FK |  | → `users.id` |
| `rating` | `String(25)` |  | NN |  |
| `corrected_category` | `String(30)` |  |  |  |
| `corrected_root_cause` | `Text` |  |  |  |
| `comment` | `Text` |  |  |  |
| `source` | `String(50)` |  | NN def |  |
| `exported` | `Boolean` |  | NN IX def |  |
| `eval_manifest_checksum` | `String(64)` |  |  |  |
| `created_at` | `DateTime` |  | NN IX def |  |

_Constraints:_ `eval_manifest_checksum` is NULL for legacy/direct labels or a 64-character lowercase SHA-256; Index(`ix_ai_feedback_analysis`, `analysis_id`); Index(`ix_ai_feedback_created`, `created_at`); Index(`ix_ai_feedback_rating`, `rating`)

#### `failure_clusters`  <sub>(model `FailureCluster`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `pipeline_run_id` | `UUID` | FK |  | → `agent_pipeline_runs.id` |
| `cluster_id` | `String(20)` |  | NN |  |
| `label` | `String(500)` |  | NN |  |
| `representative_error` | `Text` |  |  |  |
| `member_test_ids` | `JSON` |  | NN def |  |
| `size` | `Integer` |  | NN def |  |
| `cohesion_score` | `Float` |  |  |  |
| `regression_classification` | `String(50)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_failure_clusters_run`, `test_run_id`)

#### `deep_findings`  <sub>(model `DeepFinding`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `cluster_id` | `String(20)` |  | NN |  |
| `root_cause` | `Text` |  |  |  |
| `failure_category` | `String(30)` |  |  |  |
| `confidence_score` | `Integer` |  |  |  |
| `causal_chain` | `JSON` |  |  |  |
| `evidence` | `JSON` |  |  |  |
| `affected_services` | `JSON` |  |  |  |
| `contract_violations` | `JSON` |  |  |  |
| `log_evidence` | `JSON` |  |  |  |
| `recommended_actions` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_deep_findings_run`, `test_run_id`)

#### `agent_memory_entries`  <sub>(model `AgentMemoryEntry`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `pipeline_run_id` | `UUID` | FK |  | → `agent_pipeline_runs.id` |
| `entity_type` | `String(50)` |  | NN |  |
| `entity_id` | `String(200)` |  | NN |  |
| `error_signature` | `Text` |  |  |  |
| `failure_category` | `String(50)` |  |  |  |
| `root_cause_summary` | `Text` |  |  |  |
| `payload` | `JSON` |  |  |  |
| `confidence` | `Integer` |  |  |  |
| `resolution` | `String(50)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_ame_project_id`, `project_id`); Index(`ix_ame_run_id`, `run_id`); Index(`ix_ame_entity`, `entity_type`, `entity_id`); Index(`ix_ame_project_entity`, `project_id`, `entity_type`); Index(`ix_ame_created`, `created_at`)

#### `run_intelligence_snapshots`  <sub>(model `RunIntelligenceSnapshot`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `run_id` | `UUID` | FK | NN U | → `test_runs.id` |
| `schema_version` | `Integer` |  | NN def |  |
| `payload` | `JSON` |  | NN |  |
| `generated_at` | `DateTime` |  | NN def |  |
| `fallback_used` | `Boolean` |  | NN def |  |
| `stale` | `Boolean` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_ris_run_id`, `run_id`); Index(`ix_ris_generated`, `generated_at`)

#### `evidence_artifacts`  <sub>(model `EvidenceArtifact`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `cluster_id` | `String(20)` |  |  |  |
| `test_case_id` | `UUID` | FK |  | → `test_cases.id` |
| `artifact_type` | `String(50)` |  | NN |  |
| `source_system` | `String(100)` |  | NN |  |
| `uri_or_ref` | `String(1000)` |  |  |  |
| `summary_excerpt` | `Text` |  |  |  |
| `relevance_score` | `Float` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_evidence_run_id`, `run_id`); Index(`ix_evidence_cluster`, `cluster_id`)

#### `agent_investigations`  <sub>(model `AgentInvestigation`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `run_id` | `ForeignKey` | FK | NN | `test_runs.id` |
| `status` | `String(20)` |  | NN def |  |
| `mode` | `String(10)` |  | NN def |  |
| `triggered_by` | `String(40)` |  | NN def |  |
| `budget` | `JSONB` |  | NN def |  |
| `spend` | `JSONB` |  | NN def |  |
| `hypotheses` | `JSONB` |  | NN def |  |
| `verdict` | `JSONB` |  |  |  |
| `prompt_versions` | `JSONB` |  |  |  |
| `model_info` | `JSONB` |  |  |  |
| `cancel_requested` | `Boolean` |  | NN def |  |
| `cancelled_by` | `String(255)` |  |  |  |
| `error` | `Text` |  |  |  |
| `started_at` | `DateTime` |  |  |  |
| `completed_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

#### `agent_configs`  <sub>(model `AgentConfig`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `agent_id` | `String(80)` |  | NN |  |
| `enabled` | `Boolean` |  | NN def |  |
| `mode` | `String(10)` |  | NN def |  |
| `config` | `JSONB` |  | NN def |  |
| `config_version` | `Integer` |  | NN def |  |
| `updated_by` | `ForeignKey` | FK |  | `users.id` |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

#### `agent_runs`  <sub>(model `AgentRun`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `agent_id` | `String(50)` |  | NN |  |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `run_id` | `ForeignKey` | FK |  | `test_runs.id` |
| `mode` | `String(10)` |  | NN def |  |
| `trigger` | `String(40)` |  | NN def |  |
| `status` | `String(20)` |  | NN |  |
| `summary` | `Text` |  | NN def |  |
| `actions_proposed` | `JSONB` |  | NN def |  |
| `actions_taken` | `JSONB` |  | NN def |  |
| `tokens` | `Integer` |  | NN def |  |
| `cost_usd` | `Float` |  | NN def |  |
| `duration_ms` | `Integer` |  | NN def |  |
| `prompt_registry_digest` | `String(64)` |  |  |  |
| `details_path` | `String(500)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

#### `fix_attempts`  <sub>(model `FixAttempt`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `fixer_run_id` | `UUID` |  | NN |  |
| `test_fingerprint` | `String(64)` |  | NN |  |
| `test_name` | `String(500)` |  |  |  |
| `status` | `String(30)` |  | NN def |  |
| `attempt_no` | `Integer` |  | NN def |  |
| `patch_summary` | `Text` |  |  |  |
| `patch` | `Text` |  |  |  |
| `validation_reruns` | `Integer` |  |  |  |
| `validation_passed` | `Integer` |  |  |  |
| `runner_type` | `String(30)` |  |  |  |
| `runner_log_digest` | `String(128)` |  |  |  |
| `egress_opened` | `Boolean` |  | NN def |  |
| `pr_url` | `String(1000)` |  |  |  |
| `pr_number` | `Integer` |  |  |  |
| `pr_state` | `String(20)` |  |  |  |
| `ledger_run_id` | `UUID` |  |  |  |
| `reason` | `Text` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `completed_at` | `DateTime` |  |  |  |

#### `review_requests`  <sub>(model `ReviewRequest`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `kind` | `String(20)` |  | NN def |  |
| `subject_type` | `String(30)` |  | NN |  |
| `subject_id` | `String(128)` |  | NN |  |
| `pipeline_run_id` | `ForeignKey` | FK |  | `agent_pipeline_runs.id` |
| `test_run_id` | `ForeignKey` | FK |  | `test_runs.id` |
| `workflow_type` | `String(20)` |  |  |  |
| `capability_id` | `String(160)` |  |  |  |
| `state` | `String(20)` |  | NN def |  |
| `requested_by` | `ForeignKey` | FK |  | `users.id` |
| `created_by` | `String(40)` |  | NN def |  |
| `reviewed_by` | `ForeignKey` | FK |  | `users.id` |
| `reviewed_at` | `DateTime` |  |  |  |
| `reason_code` | `String(40)` |  |  |  |
| `notes` | `Text` |  |  |  |
| `evidence_bundle_sha256` | `String(64)` |  |  |  |
| `eval_manifest_checksum` | `String(64)` |  |  |  |
| `ai_disclaimer_version` | `String(40)` |  | NN |  |
| `superseded_by` | `ForeignKey` | FK |  | `review_requests.id` |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

One live row per report-producing run (partial unique index on `kind, subject_type, subject_id WHERE state <> 'superseded'`); superseded rows are kept as history. `state` is `pending_review | accepted | rejected | superseded`; a rejection must carry `reason_code`. `eval_manifest_checksum` is NULL for legacy rows or the 64-character lowercase SHA-256 of the manifest that produced the reviewed subject. Added by migration 0175 (architecture E8.1); label provenance added by migration 0186 (E9.10).

#### `project_workflow_defaults`  <sub>(model `ProjectWorkflowDefault`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `project_id` | `UUID` | PK | NN | `projects.id` |
| `base` | `String(20)` | PK | NN |  |
| `workflow_id` | `String(80)` |  | NN |  |
| `workflow_version` | `Integer` |  |  |  |
| `updated_by` | `UUID` | FK |  | `users.id` |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ PRIMARY KEY `pk_project_workflow_defaults` (`project_id`, `base`); CHECK `ck_pwd_base` (`base IN ('offline','deep')`); CHECK `ck_pwd_workflow_is_fork` (`workflow_id LIKE 'wf.%'`); CHECK `ck_pwd_version_positive` (`workflow_version IS NULL OR workflow_version >= 1`); `project_id` ON DELETE CASCADE, `updated_by` ON DELETE SET NULL; no other index (the key is every read). Migration 0230 (W14 AGT-08): a project's default workflow per base — the published fork a trigger that names no workflow (the automatic post-ingest analysis, **Trigger pipeline**, bulk, the deep page) runs instead of the built-in `base`, resolved at task start by `services/workflow_default_service.resolve_run_workflow`. `workflow_version` NULL = the latest PUBLISHED version at each run's start. Deliberately NO foreign key to `workflow_definitions`: a NULL version has no single target row, and a default that no longer resolves is recorded on the pipeline (`execution_metadata.workflow_default_source = "default_unavailable"` + the reason) while the built-in runs instead. Set / cleared by a QA lead through `PUT` / `DELETE /api/v1/projects/{project_id}/workflows/defaults/{base}` (ledger `workflow.default_set` / `workflow.default_cleared`).

### AI Evaluation & Models

#### `model_versions`  <sub>(model `ModelVersion`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `track` | `String(30)` |  | NN |  |
| `model_name` | `String(200)` |  | NN |  |
| `provider` | `String(30)` |  | NN |  |
| `status` | `String(20)` |  | NN def |  |
| `training_examples` | `Integer` |  | NN def |  |
| `holdout_examples` | `Integer` |  | NN def |  |
| `eval_accuracy` | `Float` |  |  |  |
| `baseline_accuracy` | `Float` |  |  |  |
| `eval_details` | `JSON` |  |  |  |
| `provider_job_id` | `String(200)` |  |  |  |
| `training_file_path` | `String(1000)` |  |  |  |
| `promoted_at` | `DateTime` |  |  |  |
| `retired_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_model_versions_track_status`, `track`, `status`)

#### `ai_eval_datasets`  <sub>(model `AIEvalDataset`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `name` | `String(255)` |  | NN |  |
| `description` | `Text` |  |  |  |
| `task_type` | `String(50)` |  | NN |  |
| `items` | `JSON` |  | NN def |  |
| `item_count` | `Integer` |  | NN def |  |
| `created_by` | `UUID` | FK |  | → `users.id` |
| `is_active` | `Boolean` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_aed_task_type`, `task_type`)

#### `ai_eval_runs`  <sub>(model `AIEvalRun`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `dataset_id` | `UUID` | FK | NN | → `ai_eval_datasets.id` |
| `model_name` | `String(200)` |  | NN |  |
| `model_version_id` | `UUID` | FK |  | → `model_versions.id` |
| `task_type` | `String(50)` |  | NN |  |
| `precision` | `Float` |  |  |  |
| `recall` | `Float` |  |  |  |
| `f1_score` | `Float` |  |  |  |
| `accuracy` | `Float` |  |  |  |
| `agreement_rate` | `Float` |  |  |  |
| `item_results` | `JSONB` |  |  |  |
| `total_items` | `Integer` |  | NN def |  |
| `correct_items` | `Integer` |  | NN def |  |
| `fallback_used` | `Boolean` |  | NN def |  |
| `evaluated_at` | `DateTime` |  | NN def |  |
| `duration_ms` | `Integer` |  |  |  |
| `metric_kind` | `String(20)` |  | NN def |  |
| `status` | `String(20)` |  | NN def |  |
| `candidate` | `JSONB` |  |  |  |
| `project_id` | `UUID` | FK |  | → `projects.id` |
| `requested_by` | `UUID` | FK |  | → `users.id` |
| `started_at` | `DateTime` |  |  |  |
| `completed_at` | `DateTime` |  |  |  |
| `heartbeat_at` | `DateTime` |  |  |  |
| `scored_items` | `Integer` |  | NN def |  |
| `unscored_items` | `Integer` |  | NN def |  |
| `error_items` | `Integer` |  | NN def |  |
| `items_capped` | `Boolean` |  | NN def |  |
| `error_code` | `String(100)` |  |  |  |
| `metrics` | `JSONB` |  |  |  |

_Constraints:_ Index(`ix_aer_dataset`, `dataset_id`); Index(`ix_aer_time`, `evaluated_at`); CHECK `ck_aer_metric_kind` (`metric_kind IN ('label_agreement','replay')`); CHECK `ck_aer_status` (`status IN ('queued','running','completed','partial','failed')`); FK `fk_aer_project_id` / `fk_aer_requested_by` ON DELETE SET NULL. Migration 0231 (W16 AGT-09): a row is either the **legacy label-agreement metric** (`metric_kind = 'label_agreement'`, the nightly gate and the no-body `POST /api/v1/ai-eval/runs/evaluate/{dataset_id}`; every pre-W16 row reads `label_agreement` / `completed` and is never recomputed) or a **replay** of a candidate tier (`metric_kind = 'replay'`): `candidate` holds what was replayed (tier, model, provider, prompt version, offline mode), `project_id` the project whose LLM budget and release policy it used, the counters and `metrics` come from the stored `ai_eval_item_outputs` rows, `heartbeat_at` is bumped per item (a running run silent for 15 minutes is settled `partial` / `worker_lost` by the reconcile sweep). `item_results` stays unused.

#### `ai_eval_item_outputs`  <sub>(model `AIEvalItemOutput`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `eval_run_id` | `UUID` | FK | NN | → `ai_eval_runs.id` |
| `item_index` | `Integer` |  | NN |  |
| `item_key` | `String(160)` |  |  |  |
| `status` | `String(20)` |  | NN |  |
| `error_code` | `String(100)` |  |  |  |
| `expected` | `JSONB` |  | NN |  |
| `output` | `JSONB` |  |  |  |
| `score` | `JSONB` |  | NN def |  |
| `latency_ms` | `Integer` |  |  |  |
| `tokens` | `Integer` |  |  |  |
| `mode_used` | `String(20)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint `uq_aeio_run_item` (`eval_run_id`, `item_index`); Index(`ix_aeio_run_status`, `eval_run_id`, `status`); CHECK `ck_aeio_status` (`status IN ('correct','incorrect','unscored','error')`); CHECK `ck_aeio_item_index_nonnegative` (`item_index >= 0`); `eval_run_id` ON DELETE CASCADE (deleting a run, or its dataset, deletes its items). Migration 0231 (W16 AGT-09): one row per item of a candidate replay, written one at a time by the worker with `INSERT … ON CONFLICT (eval_run_id, item_index) DO NOTHING` (a redelivered item is a no-op). `expected` / `output` are stored sanitized and re-sanitized on read; `status` is `error` for an item that timed out, raised or was answered by a fallback engine (never scored as the candidate) and `unscored` when the expected label is missing. Read by the ADMIN-only `GET /api/v1/ai-eval/runs/{eval_run_id}/items`.

#### `ai_eval_baselines`  <sub>(model `AIEvalBaseline`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `task_type` | `String(50)` |  | NN |  |
| `agent_name` | `String(100)` |  | NN |  |
| `prompt_version` | `String(50)` |  | NN def |  |
| `model_name` | `String(200)` |  |  |  |
| `baseline_accuracy` | `Float` |  |  |  |
| `baseline_precision` | `Float` |  |  |  |
| `baseline_recall` | `Float` |  |  |  |
| `baseline_f1` | `Float` |  |  |  |
| `min_accuracy` | `Float` |  | NN def |  |
| `min_f1` | `Float` |  | NN def |  |
| `max_regression_pct` | `Float` |  | NN def |  |
| `eval_run_id` | `UUID` | FK |  | → `ai_eval_runs.id` |
| `dataset_id` | `UUID` | FK |  | → `ai_eval_datasets.id` |
| `is_active` | `Boolean` |  | NN def |  |
| `created_by` | `UUID` | FK |  | → `users.id` |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |
| `metric_kind` | `String(20)` |  | NN def |  |

_Constraints:_ Index(`ix_aeb_task_agent`, `task_type`, `agent_name`); UniqueConstraint(`task_type`, `agent_name`, `prompt_version`); CHECK `ck_aeb_metric_kind` (`metric_kind IN ('label_agreement','replay')`). Migration 0231 (W16): every pre-W16 baseline is a legacy label-agreement one; a baseline set from a replay run carries `metric_kind = 'replay'`, its `eval_run_id` and `prompt_version = 'replay-<tier>'` (one replay baseline per tier).

#### `ai_eval_gate_runs`  <sub>(model `AIEvalGateRun`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `change_id` | `String(200)` |  | NN |  |
| `status` | `String(20)` |  | NN |  |
| `manifest_checksum_sha256` | `String(64)` |  | NN |  |
| `manifest` | `JSONB` |  | NN |  |
| `gate_results` | `JSONB` |  | NN def |  |
| `blocking_gates` | `JSONB` |  | NN def |  |
| `version_changes` | `JSONB` |  | NN def |  |
| `gate_type` | `String(40)` |  |  |  |
| `project_id` | `UUID` | FK |  | → `projects.id` |
| `agent_id` | `String(80)` |  |  |  |
| `baseline_tier` | `String(20)` |  |  |  |
| `candidate_tier` | `String(20)` |  |  |  |
| `sample_count` | `Integer` |  |  |  |
| `evaluated_by` | `UUID` | FK |  | → `users.id` |
| `evaluated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_aeg_change_id`, `change_id`); Index(`ix_aeg_status`, `status`); Index(`ix_aeg_manifest_checksum`, `manifest_checksum_sha256`); Index(`ix_aeg_evaluated_at`, `evaluated_at`); partial Index(`ix_aeg_tier_comparison_lookup`, `project_id`, `agent_id`, `candidate_tier`, `evaluated_at`) for G2 rows

#### `ai_eval_shadow_pairs`  <sub>(model `AIEvalShadowPair`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `agent_id` | `String(80)` |  | NN |  |
| `sample_key` | `String(128)` |  | NN |  |
| `incumbent_tier` | `String(20)` |  | NN |  |
| `candidate_tier` | `String(20)` |  | NN |  |
| `incumbent_output` | `JSONB` |  | NN |  |
| `candidate_output` | `JSONB` |  | NN |  |
| `incumbent_tokens` | `Integer` |  | NN def |  |
| `candidate_tokens` | `Integer` |  | NN def |  |
| `total_tokens` | `Integer` |  | NN def |  |
| `label_status` | `String(20)` |  | NN def |  |
| `label` | `JSONB` |  |  |  |
| `labelled_by` | `UUID` | FK |  | → `users.id` |
| `labelled_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `agent_id`, `sample_key`); CheckConstraint label status is `pending | human_labelled | golden_match`; CheckConstraint(`total_tokens >= 0`); Index(`ix_aesp_project_agent_created`, `project_id`, `agent_id`, `created_at`)

### Defects, Releases & Gates

#### `defects`  <sub>(model `Defect`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_case_id` | `ForeignKey` | FK |  | `test_cases.id` |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `jira_ticket_id` | `String(50)` |  |  |  |
| `jira_ticket_url` | `String(1000)` |  |  |  |
| `jira_status` | `String(50)` |  |  |  |
| `ai_confidence_score` | `Integer` |  |  |  |
| `failure_category` | `String(30)` |  |  |  |
| `resolution_status` | `String(50)` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `resolved_at` | `DateTime` |  |  |  |
| `cluster_id` | `String(255)` |  |  |  |
| `title` | `String(255)` |  |  |  |
| `description` | `Text` |  |  |  |
| `severity` | `String(20)` |  |  |  |
| `component` | `String(255)` |  |  |  |
| `owner_team` | `String(255)` |  |  |  |
| `labels` | `JSON` |  |  |  |
| `criticality_scores` | `JSON` |  |  |  |
| `evidence_bundle` | `JSON` |  |  |  |
| `duplicate_of` | `UUID` |  |  |  |
| `is_duplicate` | `Boolean` |  | NN def |  |
| `promotion_source` | `String(50)` |  |  |  |
| `approval_status` | `String(20)` |  | NN def |  |
| `approved_by` | `ForeignKey` | FK |  | `users.id` |
| `approved_at` | `DateTime` |  |  |  |
| `policy_evaluation` | `JSON` |  |  |  |
| `signature_fingerprint` | `String(64)` |  |  |  |
| `recurrence_count` | `Integer` |  | NN def |  |
| `last_recurrence_at` | `DateTime` |  |  |  |
| `external_status_at` | `DateTime` |  |  |  |
| `external_status_conflict` | `Boolean` |  | NN def |  |

_Constraints:_ Index(`ix_defects_test_case_open_unique`, `test_case_id`); Index(`ix_defects_project_id`, `project_id`)

#### `defect_candidates`  <sub>(model `DefectCandidate`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `cluster_id` | `String(20)` |  | NN |  |
| `severity` | `String(20)` |  | NN def |  |
| `owner_team` | `String(255)` |  |  |  |
| `component` | `String(255)` |  |  |  |
| `title` | `String(500)` |  | NN |  |
| `description` | `Text` |  |  |  |
| `duplicate_of` | `UUID` |  |  |  |
| `is_duplicate` | `Boolean` |  | NN def |  |
| `evidence_bundle` | `JSON` |  |  |  |
| `criticality_scores` | `JSON` |  |  |  |
| `composite_score` | `Float` |  |  |  |
| `failure_category` | `String(30)` |  |  |  |
| `member_count` | `Integer` |  | NN def |  |
| `status` | `String(30)` |  | NN def |  |
| `promoted_defect_id` | `UUID` | FK |  | → `defects.id` |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_defect_cand_run`, `run_id`); Index(`ix_defect_cand_status`, `status`)

#### `release_decisions`  <sub>(model `ReleaseDecision`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_run_id` | `UUID` | FK | NN U | → `test_runs.id` |
| `recommendation` | `String(20)` |  | NN |  |
| `risk_score` | `Integer` |  | NN def |  |
| `blocking_issues` | `JSON` |  |  |  |
| `conditions_for_go` | `JSON` |  |  |  |
| `reasoning` | `Text` |  |  |  |
| `dimension_scores` | `JSON` |  |  |  |
| `composite_risk` | `Float` |  |  |  |
| `score_model_version` | `Integer` |  |  |  |
| `human_override` | `Text` |  |  |  |
| `overridden_by` | `UUID` | FK |  | → `users.id` |
| `input_snapshot` | `JSON` |  |  |  |
| `override_audit` | `JSON` |  |  |  |
| `original_recommendation` | `String(20)` |  |  |  |
| `original_risk_score` | `Integer` |  |  |  |
| `policy_id` | `UUID` | FK |  | → `release_gate_policies.id` |
| `policy_evaluation` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

#### `releases`  <sub>(model `Release`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `name` | `String(255)` |  | NN |  |
| `version` | `String(100)` |  |  |  |
| `description` | `Text` |  |  |  |
| `status` | `String(30)` |  | NN def |  |
| `is_default` | `Boolean` |  | NN def |  |
| `planned_date` | `DateTime` |  |  |  |
| `released_at` | `DateTime` |  |  |  |
| `created_by_id` | `UUID` | FK |  | → `users.id` |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_releases_project_status`, `project_id`, `status`); Index(`ix_releases_project_default`, `project_id`)

#### `release_outcomes`  <sub>(model `ReleaseOutcome`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `release_id` | `ForeignKey` | FK | NN | `releases.id` |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `outcome_kind` | `String(20)` |  | NN |  |
| `reason` | `Text` |  | NN |  |
| `marked_by_user_id` | `ForeignKey` | FK |  | `users.id` |
| `marked_at` | `DateTime` |  | NN def |  |

_Constraints:_ CheckConstraint outcome is `incident | rollback`; CheckConstraint reason has at least 3 non-whitespace characters; Index(`ix_release_outcomes_release_marked`, `release_id`, `marked_at`); Index(`ix_release_outcomes_project_marked`, `project_id`, `marked_at`)

#### `release_phases`  <sub>(model `ReleasePhase`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `release_id` | `UUID` | FK | NN | → `releases.id` |
| `name` | `String(255)` |  | NN |  |
| `phase_type` | `String(50)` |  | NN def |  |
| `status` | `String(30)` |  | NN def |  |
| `description` | `Text` |  |  |  |
| `order_index` | `Integer` |  | NN def |  |
| `planned_start` | `DateTime` |  |  |  |
| `planned_end` | `DateTime` |  |  |  |
| `actual_start` | `DateTime` |  |  |  |
| `actual_end` | `DateTime` |  |  |  |
| `exit_criteria` | `JSON` |  |  |  |
| `notes` | `Text` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_release_phases_release`, `release_id`)

#### `release_test_run_links`  <sub>(model `ReleaseTestRunLink`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `release_id` | `UUID` | FK | NN | → `releases.id` |
| `test_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `phase_id` | `UUID` | FK |  | → `release_phases.id` |
| `linked_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`release_id`, `test_run_id`); Index(`ix_rtr_links_release`, `release_id`)

#### `release_gate_policies`  <sub>(model `ReleaseGatePolicy`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK |  | → `projects.id` |
| `version` | `Integer` |  | NN |  |
| `name` | `String(255)` |  | NN |  |
| `description` | `Text` |  |  |  |
| `rules` | `JSON` |  | NN |  |
| `is_active` | `Boolean` |  | NN def |  |
| `is_draft` | `Boolean` |  | NN def |  |
| `created_by` | `UUID` | FK | NN | → `users.id` |
| `activated_by` | `UUID` | FK |  | → `users.id` |
| `activated_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_rgp_project_active`, `project_id`, `is_active`); UniqueConstraint(`project_id`, `version`)

#### `compliance_packs`  <sub>(model `CompliancePack`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `release_id` | `UUID` | FK |  | → `releases.id` |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `test_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `minio_key` | `String(500)` |  | NN |  |
| `manifest_sha256` | `String(64)` |  | NN |  |
| `signature` | `Text` |  |  |  |
| `signing_key_id` | `String(64)` |  |  |  |
| `file_count` | `Integer` |  | NN def |  |
| `bytes` | `Integer` |  | NN def |  |
| `retention_expires_at` | `DateTime` |  | NN |  |
| `generated_at` | `DateTime` |  | NN def |  |
| `generated_by_user_id` | `UUID` | FK |  | → `users.id` |
| `metadata_snapshot` | `JSONB` |  |  |  |
| `notes` | `Text` |  |  |  |

_Constraints:_ Index(`ix_compliance_packs_release`, `release_id`); Index(`ix_compliance_packs_project`, `project_id`, `generated_at`)

#### `compliance_signing_keys`  <sub>(model `ComplianceSigningKey`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `key_id` | `String(64)` | PK | NN |  |
| `algorithm` | `String(20)` |  | NN def |  |
| `public_key_pem` | `Text` |  | NN |  |
| `created_at` | `DateTime` |  | NN def |  |
| `created_by_user_id` | `ForeignKey` | FK |  | `users.id` |
| `retired_at` | `DateTime` |  |  |  |
| `retired_by_user_id` | `ForeignKey` | FK |  | `users.id` |
| `retired_reason` | `String(500)` |  |  |  |

_Constraints:_ Index(`uq_compliance_signing_keys_active`, `algorithm`, unique, WHERE `retired_at IS NULL`)

#### `coverage_snapshots`  <sub>(model `CoverageSnapshot`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `snapshot_date` | `DateTime` |  | NN def |  |
| `total_suites` | `Integer` |  | NN def |  |
| `total_tests` | `Integer` |  | NN def |  |
| `automated_count` | `Integer` |  | NN def |  |
| `suite_coverage` | `JSON` |  |  |  |

_Constraints:_ UniqueConstraint(`project_id`, `snapshot_date`)

### Test Management (Authored Cases)

#### `managed_test_cases`  <sub>(model `ManagedTestCase`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `title` | `String(500)` |  | NN |  |
| `description` | `Text` |  |  |  |
| `objective` | `Text` |  |  |  |
| `preconditions` | `Text` |  |  |  |
| `steps` | `JSON` |  |  |  |
| `expected_result` | `Text` |  |  |  |
| `test_data` | `Text` |  |  |  |
| `test_type` | `String(50)` |  | NN def |  |
| `priority` | `String(20)` |  | NN def |  |
| `severity` | `String(20)` |  | NN def |  |
| `feature_area` | `String(500)` |  |  |  |
| `suite_name` | `String(500)` |  |  |  |
| `test_suite_id` | `UUID` | FK |  | → `test_suites.id` |
| `tags` | `JSON` |  |  |  |
| `status` | `String(30)` |  | NN IX def |  |
| `version` | `Integer` |  | NN def |  |
| `edited_since_approval_version` | `Integer` |  |  |  |
| `author_id` | `UUID` | FK |  | → `users.id` |
| `assignee_id` | `UUID` | FK |  | → `users.id` |
| `reviewer_id` | `UUID` | FK |  | → `users.id` |
| `is_automated` | `Boolean` |  | NN def |  |
| `automation_status` | `String(30)` |  | NN def |  |
| `test_fingerprint` | `String(64)` |  |  |  |
| `dup_fingerprint` | `String(64)` |  |  |  |
| `ai_generated` | `Boolean` |  | NN def |  |
| `ai_generation_prompt` | `Text` |  |  |  |
| `ai_quality_score` | `Integer` |  |  |  |
| `ai_review_notes` | `JSON` |  |  |  |
| `estimated_duration_minutes` | `Integer` |  |  |  |
| `last_executed_at` | `DateTime` |  |  |  |
| `last_execution_status` | `String(20)` |  |  |  |
| `generation_batch_id` | `UUID` | FK |  | → `generation_batches.id` |
| `is_stale` | `Boolean` |  | NN def |  |
| `stale_reason` | `Text` |  |  |  |
| `faithfulness_score` | `Float` |  |  |  |
| `faithfulness_evaluator` | `String(30)` |  |  |  |
| `faithfulness_evaluated_at` | `DateTime` |  |  |  |
| `needs_review_reason` | `String(500)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_mtc_project_status`, `project_id`, `status`); Index(`ix_mtc_author`, `author_id`); Index(`ix_mtc_fingerprint`, `test_fingerprint`); Index(`ix_mtc_dup_fingerprint`, `dup_fingerprint`)

#### `test_case_versions`  <sub>(model `TestCaseVersion`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_case_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `version` | `Integer` |  | NN |  |
| `title` | `String(500)` |  | NN |  |
| `description` | `Text` |  |  |  |
| `steps` | `JSON` |  |  |  |
| `expected_result` | `Text` |  |  |  |
| `status` | `String(30)` |  | NN |  |
| `changed_by_id` | `UUID` | FK |  | → `users.id` |
| `change_summary` | `String(500)` |  |  |  |
| `change_type` | `String(30)` |  | NN def |  |
| `source` | `String(16)` |  |  |  |
| `assignee_id` | `UUID` | FK |  | → `users.id` |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_tcv_test_case`, `test_case_id`)

#### `test_case_reviews`  <sub>(model `TestCaseReview`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_case_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `reviewer_id` | `UUID` | FK |  | → `users.id` |
| `requested_by_id` | `UUID` | FK |  | → `users.id` |
| `status` | `String(30)` |  | NN def |  |
| `ai_review_completed` | `Boolean` |  | NN def |  |
| `ai_quality_score` | `Integer` |  |  |  |
| `ai_review_notes` | `JSON` |  |  |  |
| `ai_reviewed_at` | `DateTime` |  |  |  |
| `human_notes` | `Text` |  |  |  |
| `reviewed_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_tcr_test_case`, `test_case_id`); Index(`ix_tcr_reviewer`, `reviewer_id`)

#### `test_case_comments`  <sub>(model `TestCaseComment`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_case_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `author_id` | `UUID` | FK |  | → `users.id` |
| `content` | `Text` |  | NN |  |
| `comment_type` | `String(30)` |  | NN def |  |
| `parent_id` | `UUID` | FK |  | → `test_case_comments.id` |
| `step_number` | `Integer` |  |  |  |
| `is_resolved` | `Boolean` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_tcc_test_case`, `test_case_id`)

#### `test_case_requirement_links`  <sub>(model `TestCaseRequirementLink`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `test_case_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `requirement_key` | `String(200)` |  | NN |  |
| `requirement_key_norm` | `String(200)` |  | NN |  |
| `requirement_title` | `String(500)` |  |  |  |
| `link_type` | `String(20)` |  | NN def |  |
| `created_by_id` | `UUID` | FK |  | → `users.id` |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ CHECK `ck_tcrl_link_type` (`link_type IN ('verifies', 'partially_verifies', 'related')`); CHECK `ck_tcrl_key_norm_nonempty` (`requirement_key_norm <> ''`); UNIQUE `uq_tcrl_case_key` (`test_case_id`, `requirement_key_norm`); Index(`ix_tcrl_project_key`, `project_id`, `requirement_key_norm`); `project_id` / `test_case_id` ON DELETE CASCADE, `created_by_id` ON DELETE SET NULL. Migration 0229 (W13 TCL-06 "lite"): a requirement key a PERSON typed on an authored case (manual only: no source column, no backfill); `requirement_key_norm` is `normalize_requirement_key` of it (one pair of surrounding `[]` / `()` dropped, whitespace collapsed, upper-cased), the form every comparison uses; `project_id` is the case's, denormalised. Read only with the `test_case_requirement_traceability` flag on.

#### `duplicate_test_case_candidates`  <sub>(model `DuplicateTestCaseCandidate`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `case_a_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `case_b_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `band` | `String(20)` |  | NN |  |
| `score` | `Float` |  | NN |  |
| `reason` | `Text` |  |  |  |
| `method` | `String(20)` |  | NN |  |
| `component_scores` | `JSONB` |  |  |  |
| `detected_at` | `DateTime` |  | NN def |  |
| `status` | `String(20)` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `case_a_id`, `case_b_id`); CheckConstraint(`case_a_id < case_b_id`); Index(`ix_dup_candidate_project_status`, `project_id`, `status`)

#### `dismissed_duplicate_pairs`  <sub>(model `DismissedDuplicatePair`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `case_a_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `case_b_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `dismissed_by_user_id` | `UUID` | FK |  | → `users.id` |
| `dismissed_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `case_a_id`, `case_b_id`); CheckConstraint(`case_a_id < case_b_id`); Index(`ix_dismissed_dup_project`, `project_id`)

#### `test_plans`  <sub>(model `TestPlan`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `name` | `String(500)` |  | NN |  |
| `description` | `Text` |  |  |  |
| `objective` | `Text` |  |  |  |
| `status` | `String(30)` |  | NN def |  |
| `planned_start_date` | `DateTime` |  |  |  |
| `planned_end_date` | `DateTime` |  |  |  |
| `actual_start_date` | `DateTime` |  |  |  |
| `actual_end_date` | `DateTime` |  |  |  |
| `created_by_id` | `UUID` | FK |  | → `users.id` |
| `assigned_to_id` | `UUID` | FK |  | → `users.id` |
| `ai_generated` | `Boolean` |  | NN def |  |
| `ai_generation_context` | `Text` |  |  |  |
| `total_cases` | `Integer` |  | NN def |  |
| `executed_cases` | `Integer` |  | NN def |  |
| `passed_cases` | `Integer` |  | NN def |  |
| `failed_cases` | `Integer` |  | NN def |  |
| `blocked_cases` | `Integer` |  | NN def |  |
| `tags` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_tp_project`, `project_id`); Index(`ix_tp_status`, `status`)

#### `test_plan_items`  <sub>(model `TestPlanItem`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `plan_id` | `UUID` | FK | NN | → `test_plans.id` |
| `test_case_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `order_index` | `Integer` |  | NN def |  |
| `priority_override` | `String(20)` |  |  |  |
| `execution_status` | `String(30)` |  | NN def |  |
| `executed_by_id` | `UUID` | FK |  | → `users.id` |
| `executed_at` | `DateTime` |  |  |  |
| `execution_notes` | `Text` |  |  |  |
| `actual_duration_minutes` | `Integer` |  |  |  |
| `executed_case_version` | `Integer` |  |  |  |
| `test_case_result_id` | `UUID` | FK |  | → `test_cases.id` |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_tpi_plan`, `plan_id`); UniqueConstraint(`plan_id`, `test_case_id`)

#### `test_strategies`  <sub>(model `TestStrategy`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `name` | `String(500)` |  | NN |  |
| `version_label` | `String(50)` |  | NN def |  |
| `status` | `String(30)` |  | NN def |  |
| `objective` | `Text` |  |  |  |
| `scope` | `Text` |  |  |  |
| `out_of_scope` | `Text` |  |  |  |
| `test_approach` | `Text` |  |  |  |
| `risk_assessment` | `JSON` |  |  |  |
| `test_types` | `JSON` |  |  |  |
| `entry_criteria` | `JSON` |  |  |  |
| `exit_criteria` | `JSON` |  |  |  |
| `environments` | `JSON` |  |  |  |
| `automation_approach` | `Text` |  |  |  |
| `defect_management` | `Text` |  |  |  |
| `ai_generated` | `Boolean` |  | NN def |  |
| `generation_context` | `Text` |  |  |  |
| `ai_model_used` | `String(100)` |  |  |  |
| `created_by_id` | `UUID` | FK |  | → `users.id` |
| `approved_by_id` | `UUID` | FK |  | → `users.id` |
| `approved_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_ts_project`, `project_id`)

#### `test_case_audit_logs`  <sub>(model `TestCaseAuditLog`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `entity_type` | `String(30)` |  | NN |  |
| `entity_id` | `UUID` |  | NN |  |
| `project_id` | `UUID` | FK |  | → `projects.id` |
| `action` | `String(50)` |  | NN |  |
| `actor_id` | `UUID` | FK |  | → `users.id` |
| `actor_name` | `String(200)` |  |  |  |
| `old_values` | `JSON` |  |  |  |
| `new_values` | `JSON` |  |  |  |
| `details` | `Text` |  |  |  |
| `created_at` | `DateTime` |  | NN IX def |  |

_Constraints:_ Index(`ix_tcal_entity`, `entity_type`, `entity_id`); Index(`ix_tcal_project_created`, `project_id`, `created_at`); Index(`ix_tcal_actor`, `actor_id`)

### Knowledge, RAG & Generation

#### `knowledge_sources`  <sub>(model `KnowledgeSource`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `source_type` | `String(30)` |  | NN |  |
| `title` | `String(500)` |  | NN |  |
| `canonical_url` | `String(2000)` |  | NN |  |
| `external_id` | `String(500)` |  |  |  |
| `owner_id` | `UUID` | FK |  | → `users.id` |
| `sync_status` | `String(20)` |  | NN def |  |
| `last_synced_at` | `DateTime` |  |  |  |
| `sync_error` | `Text` |  |  |  |
| `content_hash` | `String(64)` |  |  |  |
| `classification` | `String(20)` |  | NN def |  |
| `is_archived` | `Boolean` |  | NN def |  |
| `storage_path` | `String(1000)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `canonical_url`); Index(`ix_ks_project_type`, `project_id`, `source_type`); Index(`ix_ks_project_status`, `project_id`, `sync_status`); Index(`ix_ks_owner`, `owner_id`)

#### `knowledge_sync_events`  <sub>(model `KnowledgeSyncEvent`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `source_id` | `UUID` | FK | NN | → `knowledge_sources.id` |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `trigger` | `String(20)` |  | NN def |  |
| `status` | `String(20)` |  | NN |  |
| `content_hash` | `String(64)` |  |  |  |
| `previous_hash` | `String(64)` |  |  |  |
| `content_changed` | `Boolean` |  | NN def |  |
| `chunk_count` | `Integer` |  |  |  |
| `duration_ms` | `Integer` |  |  |  |
| `error_message` | `Text` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_kse_source_created`, `source_id`, `created_at`); Index(`ix_kse_project_created`, `project_id`, `created_at`)

#### `knowledge_chunks`  <sub>(model `KnowledgeChunk`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `source_id` | `UUID` | FK | NN | → `knowledge_sources.id` |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `vector_id` | `String(64)` |  | NN U |  |
| `section_heading` | `String(500)` |  |  |  |
| `requirement_id` | `String(200)` |  |  |  |
| `chunk_index` | `Integer` |  | NN |  |
| `chunk_text_preview` | `String(500)` |  |  |  |
| `token_count` | `Integer` |  |  |  |
| `sync_version` | `Integer` |  | NN def |  |
| `is_active` | `Boolean` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_kc_source_active`, `source_id`, `is_active`); Index(`ix_kc_project_active`, `project_id`, `is_active`); Index(`ix_kc_sync_version`, `source_id`, `sync_version`)

#### `generation_batches`  <sub>(model `GenerationBatch`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `created_by_id` | `UUID` | FK |  | → `users.id` |
| `prompt_text` | `Text` |  |  |  |
| `source_ids` | `JSON` |  |  |  |
| `generation_mode` | `String(20)` |  | NN def |  |
| `generation_config` | `JSON` |  |  |  |
| `cases_generated` | `Integer` |  | NN def |  |
| `cases_accepted` | `Integer` |  | NN def |  |
| `cases_rejected` | `Integer` |  | NN def |  |
| `coverage_score` | `Integer` |  |  |  |
| `status` | `String(20)` |  | NN def |  |
| `error_message` | `Text` |  |  |  |
| `prompt_redacted` | `Boolean` |  | NN def |  |
| `llm_model_used` | `String(200)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `completed_at` | `DateTime` |  |  |  |

_Constraints:_ Index(`ix_gb_project_created`, `project_id`, `created_at`); Index(`ix_gb_author`, `created_by_id`)

#### `generation_case_sources`  <sub>(model `GenerationCaseSource`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `batch_id` | `UUID` | FK | NN | → `generation_batches.id` |
| `case_id` | `UUID` | FK | NN | → `managed_test_cases.id` |
| `source_id` | `UUID` | FK | NN | → `knowledge_sources.id` |
| `chunk_vector_id` | `String(64)` |  | NN |  |
| `relevance_score` | `float` |  |  |  |
| `section_heading` | `String(500)` |  |  |  |
| `chunk_text_preview` | `String(500)` |  |  |  |
| `source_content_hash_at_generation` | `String(64)` |  |  |  |
| `is_stale` | `Boolean` |  | NN def |  |
| `stale_detected_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`case_id`, `chunk_vector_id`); Index(`ix_gcs_case_id`, `case_id`); Index(`ix_gcs_batch_id`, `batch_id`); Index(`ix_gcs_source_id`, `source_id`); Index(`ix_gcs_stale`, `is_stale`)

#### `requirement_coverage`  <sub>(model `RequirementCoverage`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `batch_id` | `UUID` | FK | NN | → `generation_batches.id` |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `requirement_id` | `String(200)` |  | NN |  |
| `requirement_text` | `Text` |  |  |  |
| `coverage_status` | `String(20)` |  | NN def |  |
| `covered_by_case_ids` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`batch_id`, `requirement_id`); Index(`ix_rc_batch_id`, `batch_id`); Index(`ix_rc_project_req`, `project_id`, `requirement_id`)

### Analytics, Comparison & Health

#### `run_baselines`  <sub>(model `RunBaseline`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `run_id` | `UUID` | FK | NN U | → `test_runs.id` |
| `baseline_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `selection_reason` | `String(100)` |  | NN |  |
| `classification` | `String(50)` |  | NN |  |
| `baseline_build_number` | `String(100)` |  |  |  |
| `pass_rate_delta` | `Float` |  |  |  |
| `commit_range` | `JSON` |  |  |  |
| `config_drift` | `JSON` |  |  |  |
| `computed_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_run_baselines_run_id`, `run_id`); Index(`ix_run_baselines_baseline`, `baseline_run_id`)

#### `run_diffs`  <sub>(model `RunDiff`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `run_id` | `UUID` | FK | NN U | → `test_runs.id` |
| `baseline_run_id` | `UUID` | FK |  | → `test_runs.id` |
| `diff_payload` | `JSON` |  | NN |  |
| `computed_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_run_diffs_run_id`, `run_id`); Index(`ix_run_diffs_baseline_run_id`, `baseline_run_id`)

#### `run_comparison_reports`  <sub>(model `RunComparisonReport`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `left_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `right_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `suite_name` | `String(500)` |  |  |  |
| `suite_name_normalized` | `String(500)` |  | NN def |  |
| `compare_payload` | `JSON` |  | NN |  |
| `ai_report` | `JSON` |  |  |  |
| `status` | `String(20)` |  | NN def |  |
| `fallback_used` | `Boolean` |  | NN def |  |
| `prompt_version` | `String(50)` |  | NN def |  |
| `model_name` | `String(200)` |  |  |  |
| `created_by_user_id` | `UUID` | FK |  | → `users.id` |
| `error_message` | `Text` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `left_run_id`, `right_run_id`, `suite_name_normalized`, `prompt_version`); Index(`ix_run_comparison_reports_project`, `project_id`, `created_at`); Index(`ix_run_comparison_reports_runs`, `left_run_id`, `right_run_id`)

#### `perf_baselines`  <sub>(model `PerfBaseline`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `test_fingerprint` | `String(64)` |  | NN |  |
| `test_name` | `String(500)` |  |  |  |
| `suite_name` | `String(500)` |  |  |  |
| `sample_count` | `Integer` |  | NN def |  |
| `mean_ms` | `Float` |  | NN def |  |
| `m2` | `Float` |  | NN def |  |
| `stddev_ms` | `Float` |  | NN def |  |
| `p95_ms` | `Float` |  |  |  |
| `last_observed_ms` | `Integer` |  |  |  |
| `last_observed_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_perf_baseline_project`, `project_id`); UniqueConstraint(`project_id`, `test_fingerprint`)

#### `tenant_onboarding_status`  <sub>(model `TenantOnboardingStatus`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `step_key` | `String(50)` |  | NN |  |
| `status` | `String(20)` |  | NN def |  |
| `completed_at` | `DateTime` |  |  |  |
| `completed_by` | `UUID` | FK |  | → `users.id` |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_tos_project_step`, `project_id`, `step_key`)

#### `product_usage_events`  <sub>(model `ProductUsageEvent`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `UUID` | FK |  | → `users.id` |
| `project_id` | `UUID` | FK |  | → `projects.id` |
| `event_name` | `String(100)` |  | NN |  |
| `event_payload` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_pue_user`, `user_id`); Index(`ix_pue_event`, `event_name`); Index(`ix_pue_created`, `created_at`)

#### `flaky_coach_results`  <sub>(model `FlakyCoachResult`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `test_fingerprint` | `String(64)` |  | NN |  |
| `test_name` | `String(1000)` |  | NN |  |
| `suite_name` | `String(500)` |  |  |  |
| `failure_rate` | `Float` |  | NN |  |
| `total_runs` | `Integer` |  | NN def |  |
| `failed_runs` | `Integer` |  | NN def |  |
| `flaky_since` | `DateTime` |  |  |  |
| `last_failure_at` | `DateTime` |  |  |  |
| `quarantine_recommendation` | `String(30)` |  | NN def |  |
| `stabilization_actions` | `JSON` |  | def |  |
| `impact_score` | `Float` |  | NN def |  |
| `status_history` | `JSON` |  | def |  |
| `flaky_confidence_low` | `Float` |  |  |  |
| `flaky_confidence_high` | `Float` |  |  |  |
| `is_flaky_confidence` | `Float` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_fcr_project`, `project_id`); Index(`ix_fcr_fingerprint`, `test_fingerprint`); Index(`ix_fcr_quarantine`, `quarantine_recommendation`)

#### `test_health_recommendations`  <sub>(model `TestHealthRecommendation`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `test_run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `test_case_id` | `UUID` | FK | NN | → `test_cases.id` |
| `test_name` | `String(1000)` |  | NN |  |
| `health_score` | `Integer` |  | NN |  |
| `violations` | `JSON` |  | def |  |
| `critical_count` | `Integer` |  | NN def |  |
| `warning_count` | `Integer` |  | NN def |  |
| `recommendation` | `Text` |  |  |  |
| `anti_patterns` | `JSON` |  | def |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_thr_run`, `test_run_id`); Index(`ix_thr_test_case`, `test_case_id`)

#### `flaky_quarantine_requests`  <sub>(model `FlakyQuarantineRequest`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `test_fingerprint` | `String(64)` |  | NN |  |
| `test_name` | `String(500)` |  |  |  |
| `suite_name` | `String(500)` |  |  |  |
| `status` | `String(32)` |  | NN def |  |
| `detection_method` | `String(50)` |  | NN def |  |
| `flip_rate` | `Float` |  |  |  |
| `flip_window_size` | `Integer` |  |  |  |
| `pass_count` | `Integer` |  |  |  |
| `fail_count` | `Integer` |  |  |  |
| `detected_at` | `DateTime` |  | NN def |  |
| `last_failure_at` | `DateTime` |  |  |  |
| `proposed_at` | `DateTime` |  |  |  |
| `approved_at` | `DateTime` |  |  |  |
| `approved_by_user_id` | `ForeignKey` | FK |  | `users.id` |
| `rejected_at` | `DateTime` |  |  |  |
| `rejected_by_user_id` | `ForeignKey` | FK |  | `users.id` |
| `quarantine_start` | `DateTime` |  |  |  |
| `quarantine_expires_at` | `DateTime` |  |  |  |
| `quarantine_duration_days` | `Integer` |  | NN def |  |
| `recheck_at` | `DateTime` |  |  |  |
| `rationale` | `JSONB` |  |  |  |
| `reviewer_notes` | `Text` |  |  |  |
| `owner_user_id` | `ForeignKey` | FK |  | `users.id` |
| `defect_id` | `ForeignKey` | FK |  | `defects.id` |
| `sla_days` | `Integer` |  |  |  |
| `stale_at` | `DateTime` |  |  |  |
| `stale_notified_at` | `DateTime` |  |  |  |
| `consecutive_passes` | `Integer` |  | NN def |  |
| `last_stability_run_id` | `ForeignKey` | FK |  | `test_runs.id` |
| `ready_to_promote` | `Boolean` |  | NN def |  |
| `ready_notified_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_fqr_project_status`, `project_id`, `status`); Index(`ix_fqr_fingerprint`, `project_id`, `test_fingerprint`)

#### `quarantine_lifecycle_policies`  <sub>(model `QuarantineLifecyclePolicy`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN U | `projects.id` |
| `sla_days` | `Integer` |  | NN def |  |
| `auto_create_defect` | `Boolean` |  | NN def |  |
| `auto_promote` | `Boolean` |  | NN def |  |
| `promote_after_passes` | `Integer` |  | NN def |  |
| `detection_flip_rate_threshold` | `Float` |  | NN def |  |
| `detection_min_runs` | `Integer` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

#### `value_metric_assumptions`  <sub>(model `ValueMetricAssumptions`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN U | `projects.id` |
| `triage_minutes_per_failure` | `Float` |  | NN def |  |
| `blocked_run_wait_minutes` | `Float` |  | NN def |  |
| `defect_filing_minutes` | `Float` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |
| `updated_by_user_id` | `ForeignKey` | FK |  | `users.id` |

### Platform, Ops & Integrations

#### `app_settings`  <sub>(model `AppSetting`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `key` | `String(100)` | PK | NN |  |
| `value` | `JSON` |  |  |  |
| `secret_ref_id` | `UUID` | FK |  | → `secret_refs.id` |
| `is_secret_backed` | `Boolean` |  | NN def |  |
| `updated_by` | `UUID` | FK |  | → `users.id` |
| `updated_at` | `DateTime` |  | NN def |  |

#### `secret_refs`  <sub>(model `SecretRef`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `scope` | `String(100)` |  | NN |  |
| `provider` | `String(50)` |  | NN def |  |
| `key_name` | `String(255)` |  | NN |  |
| `encrypted_value` | `Text` |  |  |  |
| `masked_value` | `String(50)` |  |  |  |
| `rotation_status` | `String(30)` |  | NN def |  |
| `updated_by` | `UUID` | FK |  | → `users.id` |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_secret_refs_scope_key`, `scope`, `key_name`)

#### `settings_audit_log`  <sub>(model `SettingsAuditLog`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `setting_key` | `String(100)` |  | NN |  |
| `action` | `String(30)` |  | NN |  |
| `actor_id` | `UUID` | FK |  | → `users.id` |
| `actor_name` | `String(200)` |  |  |  |
| `changed_fields` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_settings_audit_key`, `setting_key`); Index(`ix_settings_audit_actor`, `actor_id`)

#### `feature_flags`  <sub>(model `FeatureFlag`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `key` | `String(80)` |  | NN U IX |  |
| `description` | `Text` |  |  |  |
| `enabled_global` | `Boolean` |  | NN def |  |
| `enabled_projects` | `JSONB` |  |  |  |
| `enabled_roles` | `JSONB` |  |  |  |
| `rollout_percent` | `Integer` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |
| `updated_by_user_id` | `UUID` | FK |  | → `users.id` |

#### `notification_preferences`  <sub>(model `NotificationPreference`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `UUID` | FK | NN | → `users.id` |
| `project_id` | `UUID` | FK |  | → `projects.id` |
| `channel` | `String(20)` |  | NN |  |
| `enabled` | `Boolean` |  | NN def |  |
| `events` | `JSONB` |  | NN def |  |
| `failure_rate_threshold` | `Float` |  | def |  |
| `email_override` | `String(255)` |  |  |  |
| `slack_webhook_url` | `String(2000)` |  |  |  |
| `teams_webhook_url` | `String(2000)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`user_id`, `project_id`, `channel`)

#### `notification_logs`  <sub>(model `NotificationLog`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `ForeignKey` | FK |  | `users.id` |
| `project_id` | `ForeignKey` | FK |  | `projects.id` |
| `run_id` | `ForeignKey` | FK |  | `test_runs.id` |
| `channel` | `String(20)` |  | NN |  |
| `event_type` | `String(50)` |  | NN |  |
| `title` | `String(500)` |  | NN |  |
| `body` | `Text` |  | NN |  |
| `status` | `String(20)` |  | NN def |  |
| `error_detail` | `Text` |  |  |  |
| `routed_team` | `String(255)` |  |  |  |
| `routing_fallback` | `String(50)` |  |  |  |
| `is_read` | `Boolean` |  | NN def |  |
| `sent_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_notif_log_user_created`, `user_id`, `created_at`); Index(`ix_notif_log_project`, `project_id`)

#### `integration_health_checks`  <sub>(model `IntegrationHealthCheck`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `provider` | `String(50)` | PK | NN |  |
| `scope_key` | `String(64)` | PK | NN def |  |
| `status` | `String(20)` |  | NN def |  |
| `last_checked_at` | `DateTime` |  |  |  |
| `message` | `Text` |  |  |  |
| `response_ms` | `Integer` |  |  |  |
| `consecutive_failures` | `Integer` |  | NN def |  |
| `last_success_at` | `DateTime` |  |  |  |

_Constraints:_ the primary key is (`provider`, `scope_key`) since migration 0223 (built `CONCURRENTLY` as `uq_integration_health_checks_provider_scope`, attached as `integration_health_checks_pkey`). `scope_key` is `''` for a deployment-wide row (every row written before 0223) and the project id for a per-project GitHub or GitLab row (INT-04). No foreign key: the key is a string shared by kinds; the beat prunes the rows of an integration that was removed or turned off.

#### `integration_probe_results`  <sub>(model `IntegrationProbeResult`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `provider` | `String(50)` |  | NN |  |
| `scope_key` | `String(64)` |  | NN def |  |
| `status` | `String(20)` |  | NN |  |
| `response_ms` | `Integer` |  |  |  |
| `message` | `Text` |  |  |  |
| `auth_valid` | `Boolean` |  |  |  |
| `payload_valid` | `Boolean` |  |  |  |
| `checked_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_ipr_provider_time`, `provider`, `checked_at`); Index(`ix_ipr_provider_scope_time`, `provider`, `scope_key`, `checked_at`). `scope_key` as in `integration_health_checks` (`''` = deployment-wide; the trends read only those).

#### `webhook_subscriptions`  <sub>(model `WebhookSubscription`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `name` | `String(255)` |  | NN |  |
| `target_url` | `String(1000)` |  | NN |  |
| `events` | `JSONB` |  | NN def |  |
| `enabled` | `Boolean` |  | NN def |  |
| `has_secret` | `Boolean` |  | NN def |  |
| `max_retries` | `Integer` |  | NN def |  |
| `last_delivered_at` | `DateTime` |  |  |  |
| `last_failure_at` | `DateTime` |  |  |  |
| `last_error` | `Text` |  |  |  |
| `failure_count` | `Integer` |  | NN def |  |
| `total_delivered` | `Integer` |  | NN def |  |
| `consecutive_failures` | `Integer` |  | NN def |  |
| `breaker_threshold` | `Integer` |  | NN def |  |
| `disabled_at` | `DateTime` |  |  |  |
| `disabled_reason` | `String(40)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |
| `updated_by_user_id` | `UUID` | FK |  | → `users.id` |

_Constraints:_ Index(`ix_webhook_sub_project`, `project_id`); Index(`ix_webhook_sub_enabled`, `enabled`, `project_id`)

The circuit breaker's columns (migration 0224, INT-07): `consecutive_failures` (default 0) counts deliveries in a row that ended `FAILED` or `DLQ` with the subscription's bookkeeping (a retried attempt counts once, at its terminal status) and is reset to 0 by a `SUCCESS` and by a re-enable; `failure_count` keeps counting every failed attempt. `breaker_threshold` (default 10, 1-100 through the API) is the count at which one guarded `UPDATE … RETURNING` in the delivery's transaction sets `enabled = false`, `disabled_reason = 'circuit_open'` and `disabled_at`. `disabled_reason` is `circuit_open` or `manual` (a person turned it off), `NULL` on an enabled row and on a row disabled before 0224.

#### `webhook_deliveries`  <sub>(model `WebhookDelivery`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `subscription_id` | `UUID` | FK | NN | → `webhook_subscriptions.id` |
| `event_type` | `String(64)` |  | NN |  |
| `event_payload` | `JSONB` |  |  |  |
| `status` | `String(20)` |  | NN def |  |
| `attempt_count` | `Integer` |  | NN def |  |
| `http_status` | `Integer` |  |  |  |
| `response_preview` | `String(2000)` |  |  |  |
| `error` | `Text` |  |  |  |
| `delivered_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_webhook_delivery_sub_created`, `subscription_id`, `created_at`); Index(`ix_webhook_delivery_status`, `status`, `created_at`)

#### `github_integrations`  <sub>(model `GitHubIntegration`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN U | `projects.id` |
| `enabled` | `Boolean` |  | NN def |  |
| `repo_owner` | `String(255)` |  | NN |  |
| `repo_name` | `String(255)` |  | NN |  |
| `api_base_url` | `String(500)` |  | NN def |  |
| `has_pat` | `Boolean` |  | NN def |  |
| `pr_comment_mode` | `String(20)` |  | NN def |  |
| `last_posted_at` | `DateTime` |  |  |  |
| `last_error` | `Text` |  |  |  |
| `last_error_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |
| `updated_by_user_id` | `ForeignKey` | FK |  | `users.id` |

_Constraints:_ Index(`ix_github_integrations_project`, `project_id`)

#### `saved_views`  <sub>(model `SavedView`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `UUID` | FK | NN | → `users.id` |
| `project_id` | `UUID` | FK |  | → `projects.id` |
| `name` | `String(255)` |  | NN |  |
| `description` | `Text` |  |  |  |
| `page` | `String(50)` |  |  |  |
| `filters` | `JSON` |  | NN |  |
| `is_shared` | `Boolean` |  | NN def |  |
| `is_default` | `Boolean` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_sv_user`, `user_id`); Index(`ix_sv_project`, `project_id`)

#### `search_query_events`  <sub>(model `SearchQueryEvent`)</sub>

One row per search the /search page ran with words (`record=true`, written after the response; W12 SRCH-05, migration 0227). **No query text and no user id**: `q_hash` is an HMAC-SHA256 keyed from `APP_SECRET_KEY` over the normalised query (`search_usage_service.query_hash`). Kept 30 days (a fixed window): deleted nightly by `purge_search_usage_events` and, per project, by the retention purge (`search_usage_rows`).

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK |  | `projects.id` |
| `q_hash` | `String(64)` |  | NN |  |
| `q_length` | `SmallInteger` |  | NN |  |
| `word_count` | `SmallInteger` |  | NN def |  |
| `filter_count` | `SmallInteger` |  | NN def |  |
| `entity_scope` | `String(20)` |  | NN |  |
| `mode_requested` | `String(10)` |  | NN |  |
| `mode_used` | `String(10)` |  | NN |  |
| `fallback_reason` | `String(30)` |  |  |  |
| `result_count` | `Integer` |  | NN |  |
| `counts_exact` | `Boolean` |  | NN def |  |
| `latency_ms` | `Integer` |  | NN |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_search_query_events_project_created`, `project_id`, `created_at DESC`); Index(`ix_search_query_events_created`, `created_at`); CHECK `ck_search_query_events_nonnegative` (`q_length`, `word_count`, `filter_count`, `result_count`, `latency_ms` all `>= 0`); `project_id` ON DELETE CASCADE

#### `digest_subscriptions`  <sub>(model `DigestSubscription`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `ForeignKey` | FK | NN | `users.id` |
| `project_id` | `ForeignKey` | FK |  | `projects.id` |
| `saved_view_id` | `ForeignKey` | FK |  | `saved_views.id` |
| `name` | `String(255)` |  | NN |  |
| `schedule` | `String(20)` |  | NN def |  |
| `channel` | `String(20)` |  | NN def |  |
| `is_active` | `Boolean` |  | NN def |  |
| `is_paused` | `Boolean` |  | NN def |  |
| `scope_type` | `String(20)` |  | def |  |
| `scope_value` | `String(255)` |  |  |  |
| `trigger_filter` | `String(20)` |  | def |  |
| `send_when_unchanged` | `Boolean` |  | NN def |  |
| `report_attachment` | `Boolean` |  | NN def |  |
| `last_delivered_at` | `DateTime` |  |  |  |
| `next_delivery_at` | `DateTime` |  |  |  |
| `delivery_count` | `Integer` |  | NN def |  |
| `pending_delivery_since_at` | `DateTime` |  |  |  |
| `delivery_observation_token` | `UUID` |  |  |  |
| `last_delivery_attempt_at` | `DateTime` |  |  |  |
| `last_content_generated_at` | `DateTime` |  |  |  |
| `last_delivery_outcome` | `String(20)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_ds_user`, `user_id`); Index(`ix_ds_next`, `next_delivery_at`); Index(`ix_ds_schedule_active`, `schedule`, `is_active`, `is_paused`)

#### `nightly_job_observations`  <sub>(model `NightlyJobObservation`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `schedule_key` | `String(64)` | PK | NN |  |
| `monitoring_since` | `DateTime` |  | NN def |  |
| `enabled_since` | `DateTime` |  |  |  |
| `last_attempt_slot_at` | `DateTime` |  |  |  |
| `last_attempt_started_at` | `DateTime` |  |  |  |
| `last_success_slot_at` | `DateTime` |  |  |  |
| `last_success_finished_at` | `DateTime` |  |  |  |

#### `report_share_links`  <sub>(model `ReportShareLink`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `run_id` | `UUID` | FK | NN | → `test_runs.id` |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `token_hash` | `String(64)` |  | NN U |  |
| `report_layout` | `String(20)` |  | NN def |  |
| `created_by_id` | `UUID` | FK |  | → `users.id` |
| `created_by_name` | `String(200)` |  |  |  |
| `expires_at` | `DateTime` |  | NN |  |
| `is_revoked` | `Boolean` |  | NN def |  |
| `access_count` | `Integer` |  | NN def |  |
| `last_accessed_at` | `DateTime` |  |  |  |
| `storage_key_pdf` | `String(500)` |  |  |  |
| `storage_key_html` | `String(500)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_rsl_token_hash`, `token_hash`); Index(`ix_rsl_run`, `run_id`); Index(`ix_rsl_expires`, `expires_at`)

#### `report_exports`  <sub>(model `ReportExport`)</sub>

One background export of a report (migration 0194), rendered by `generate_report_export`. The file lives in object storage at `storage_key` until `expires_at` (requested + 7 days), when the nightly sweep deletes the file and the row.

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` (CASCADE) |
| `requested_by_id` | `UUID` | FK |  | → `users.id` (SET NULL) |
| `report` | `String(40)` |  | NN |  |
| `format` | `String(10)` |  | NN |  |
| `params` | `JSONB` |  | NN |  |
| `status` | `String(20)` |  | NN def |  |
| `attempts` | `Integer` |  | NN def |  |
| `storage_key` | `Text` |  |  |  |
| `filename` | `String(255)` |  |  |  |
| `size_bytes` | `BigInteger` |  |  |  |
| `error` | `Text` |  |  |  |
| `requested_at` | `DateTime` |  | NN def |  |
| `started_at` | `DateTime` |  |  |  |
| `finished_at` | `DateTime` |  |  |  |
| `expires_at` | `DateTime` |  | NN |  |

_Constraints:_ Index(`ix_report_exports_project_user_requested`, `project_id`, `requested_by_id`, `requested_at`); Index(`ix_report_exports_expires_at`, `expires_at`); CheckConstraint(`ck_report_exports_status`: `queued`, `running`, `completed`, `failed`); CheckConstraint(`ck_report_exports_format`: `pdf`, `xlsx`)

#### `service_ownership_rules`  <sub>(model `ServiceOwnershipRule`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `match_type` | `String(30)` |  | NN |  |
| `match_pattern` | `String(500)` |  | NN |  |
| `service_name` | `String(255)` |  | NN |  |
| `team_name` | `String(255)` |  | NN |  |
| `team_contact` | `String(500)` |  |  |  |
| `priority` | `Integer` |  | NN def |  |
| `is_active` | `Boolean` |  | NN def |  |
| `created_by` | `UUID` | FK |  | → `users.id` |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_sor_project`, `project_id`); Index(`ix_sor_active`, `project_id`, `is_active`)

#### `project_llm_quota`  <sub>(model `ProjectLlmQuota`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN U | → `projects.id` |
| `enabled` | `Boolean` |  | NN def |  |
| `period_type` | `String(20)` |  | NN def |  |
| `included_usd` | `Float` |  | NN def |  |
| `overage_rate_usd` | `Float` |  | NN def |  |
| `hard_cap_usd` | `Float` |  | NN def |  |
| `soft_warn_threshold_pct` | `Integer` |  | NN def |  |
| `at_cap_action` | `String(32)` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |
| `updated_by_user_id` | `UUID` | FK |  | → `users.id` |

#### `project_llm_usage`  <sub>(model `ProjectLlmUsage`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `UUID` | FK | NN | → `projects.id` |
| `period_start` | `DateTime` |  | NN |  |
| `period_end` | `DateTime` |  | NN |  |
| `total_cost_usd` | `Float` |  | NN def |  |
| `total_input_tokens` | `Integer` |  | NN def |  |
| `total_output_tokens` | `Integer` |  | NN def |  |
| `total_llm_calls` | `Integer` |  | NN def |  |
| `cap_hits` | `Integer` |  | NN def |  |
| `last_updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ UniqueConstraint(`project_id`, `period_start`); Index(`ix_llm_usage_period`, `period_start`)

#### `chat_sessions`  <sub>(model `ChatSession`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `user_id` | `UUID` | FK | NN | → `users.id` |
| `project_id` | `UUID` | FK |  | → `projects.id` |
| `title` | `String(500)` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_chat_sessions_user`, `user_id`)

#### `chat_messages`  <sub>(model `ChatMessage`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `session_id` | `UUID` | FK | NN | → `chat_sessions.id` |
| `role` | `String(20)` |  | NN |  |
| `content` | `Text` |  | NN |  |
| `sources` | `JSON` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |

_Constraints:_ Index(`ix_chat_messages_session`, `session_id`, `created_at`)

#### `gitlab_integrations`  <sub>(model `GitLabIntegration`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN U | `projects.id` |
| `enabled` | `Boolean` |  | NN def |  |
| `base_url` | `String(500)` |  | NN def |  |
| `project_path` | `String(500)` |  | NN def |  |
| `mr_comment_mode` | `String(20)` |  | NN def |  |
| `commit_status_enabled` | `Boolean` |  | NN def |  |
| `has_pat` | `Boolean` |  | NN def |  |
| `last_posted_at` | `DateTime` |  |  |  |
| `last_error` | `Text` |  |  |  |
| `last_error_at` | `DateTime` |  |  |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |
| `updated_by_user_id` | `ForeignKey` | FK |  | `users.id` |

#### `notification_test_states`  <sub>(model `NotificationTestState`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `test_fingerprint` | `String(64)` |  | NN |  |
| `state` | `String(20)` |  | NN def |  |
| `consecutive_failures` | `Integer` |  | NN def |  |
| `last_notified_state` | `String(20)` |  |  |  |
| `is_known_flaky` | `Boolean` |  | NN def |  |
| `last_run_id` | `ForeignKey` | FK |  | `test_runs.id` |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

#### `notification_transition_policies`  <sub>(model `NotificationTransitionPolicy`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN U | `projects.id` |
| `transitions_enabled` | `Boolean` |  | NN def |  |
| `per_run_events_enabled` | `Boolean` |  | NN def |  |
| `enabled_events` | `JSONB` |  | NN def |  |
| `consecutive_failure_threshold` | `Integer` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

#### `project_retention_policies`  <sub>(model `ProjectRetentionPolicy`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN U | `projects.id` |
| `enabled` | `Boolean` |  | NN def |  |
| `raw_events_days` | `Integer` |  | NN def |  |
| `runs_days` | `Integer` |  | NN def |  |
| `artifacts_days` | `Integer` |  | NN def |  |
| `audit_days` | `Integer` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |
| `updated_by_user_id` | `ForeignKey` | FK |  | `users.id` |

#### `team_notification_channels`  <sub>(model `TeamNotificationChannel`)</sub>

| Column | Type | Key | Flags | References |
|---|---|---|---|---|
| `id` | `UUID` | PK | NN def |  |
| `project_id` | `ForeignKey` | FK | NN | `projects.id` |
| `team_name` | `String(255)` |  | NN |  |
| `channel_type` | `String(20)` |  | NN |  |
| `target` | `String(2000)` |  | NN |  |
| `is_active` | `Boolean` |  | NN def |  |
| `created_at` | `DateTime` |  | NN def |  |
| `updated_at` | `DateTime` |  | NN def |  |

## Current-schema additions (2026-09-18)

The older per-domain sections omitted these tables. Their full field definitions, relationships and constraints are generated in the linked dictionary.

| Table | Model | Complete definition |
|---|---|---|
| `live_ingestion_attempts` | `LiveIngestionAttempt` | [Fields and constraints](../docs/reference/data-dictionary.md#live_ingestion_attempts) |
| `live_event_receipts` | `LiveEventReceipt` | [Fields and constraints](../docs/reference/data-dictionary.md#live_event_receipts) |
| `live_projection_checkpoints` | `LiveProjectionCheckpoint` | [Fields and constraints](../docs/reference/data-dictionary.md#live_projection_checkpoints) |
| `run_downstream_outbox` | `RunDownstreamOutbox` | [Fields and constraints](../docs/reference/data-dictionary.md#run_downstream_outbox) |
| `pipeline_event_outbox` | `PipelineEventOutbox` | [Fields and constraints](../docs/reference/data-dictionary.md#pipeline_event_outbox) |
| `semantic_reindex_jobs` | `SemanticReindexJob` | [Fields and constraints](../docs/reference/data-dictionary.md#semantic_reindex_jobs) |
| `agent_child_dispatch_outbox` | `AgentChildDispatchOutbox` | [Fields and constraints](../docs/reference/data-dictionary.md#agent_child_dispatch_outbox) |
| `decision_report_feedback` | `DecisionReportFeedback` | [Fields and constraints](../docs/reference/data-dictionary.md#decision_report_feedback) |
| `release_attribution_rules` | `ReleaseAttributionRule` | [Fields and constraints](../docs/reference/data-dictionary.md#release_attribution_rules) |
| `release_gate_decisions` | `ReleaseGateDecision` | [Fields and constraints](../docs/reference/data-dictionary.md#release_gate_decisions) |
| `user_ui_dismissals` | `UserUIDismissal` | [Fields and constraints](../docs/reference/data-dictionary.md#user_ui_dismissals) |
| `ai_eval_reviewer_quality` | `AIEvalReviewerQuality` | [Fields and constraints](../docs/reference/data-dictionary.md#ai_eval_reviewer_quality) |
| `decision_report_eval_cycles` | `DecisionReportEvalCycle` | [Fields and constraints](../docs/reference/data-dictionary.md#decision_report_eval_cycles) |
| `decision_report_supersession_requests` | `DecisionReportSupersessionRequest` | [Fields and constraints](../docs/reference/data-dictionary.md#decision_report_supersession_requests) |
| `agent_action_ledger` | `AgentActionLedger` | [Fields and constraints](../docs/reference/data-dictionary.md#agent_action_ledger) |
| `agent_invocations` | `AgentInvocation` | [Fields and constraints](../docs/reference/data-dictionary.md#agent_invocations) |
| `workflow_definitions` | `WorkflowDefinition` | [Fields and constraints](../docs/reference/data-dictionary.md#workflow_definitions) |
| `workflow_replay_corpus` | `WorkflowReplayCorpus` | [Fields and constraints](../docs/reference/data-dictionary.md#workflow_replay_corpus) |
| `agent_action_dispatch_outbox` | `AgentActionDispatchOutbox` | [Fields and constraints](../docs/reference/data-dictionary.md#agent_action_dispatch_outbox) |
| `failure_attribution` | `FailureAttribution` | [Fields and constraints](../docs/reference/data-dictionary.md#failure_attribution) |
| `systemic_flake_cluster` | `SystemicFlakeCluster` | [Fields and constraints](../docs/reference/data-dictionary.md#systemic_flake_cluster) |
| `systemic_flake_cluster_member` | `SystemicFlakeClusterMember` | [Fields and constraints](../docs/reference/data-dictionary.md#systemic_flake_cluster_member) |
| `flaky_score` | `FlakyScore` | [Fields and constraints](../docs/reference/data-dictionary.md#flaky_score) |
| `flaky_classifier_calibration` | `FlakyClassifierCalibration` | [Fields and constraints](../docs/reference/data-dictionary.md#flaky_classifier_calibration) |
| `flaky_detection_state` | `FlakyDetectionState` | [Fields and constraints](../docs/reference/data-dictionary.md#flaky_detection_state) |
| `run_tombstones` | `RunTombstone` | [Fields and constraints](../docs/reference/data-dictionary.md#run_tombstones) |
| `deletion_jobs` | `DeletionJob` | [Fields and constraints](../docs/reference/data-dictionary.md#deletion_jobs) |
| `retention_holds` | `RetentionHold` | [Fields and constraints](../docs/reference/data-dictionary.md#retention_holds) |
| `instance_retention_policy` | `InstanceRetentionPolicy` | [Fields and constraints](../docs/reference/data-dictionary.md#instance_retention_policy) |
| `project_activity_events` | `ProjectActivityEvent` | [Fields and constraints](../docs/reference/data-dictionary.md#project_activity_events) |
| `suite_executions` | `SuiteExecution` | [Fields and constraints](../docs/reference/data-dictionary.md#suite_executions) |
| `ai_analysis_versions` | `AIAnalysisVersion` | [Fields and constraints](../docs/reference/data-dictionary.md#ai_analysis_versions) |
| `timeline_notes` | `TimelineNote` | [Fields and constraints](../docs/reference/data-dictionary.md#timeline_notes) |
| `project_insights` | `ProjectInsight` | [Fields and constraints](../docs/reference/data-dictionary.md#project_insights) |
| `insight_detector_states` | `InsightDetectorState` | [Fields and constraints](../docs/reference/data-dictionary.md#insight_detector_states) |
| `run_cadences` | `RunCadence` | [Fields and constraints](../docs/reference/data-dictionary.md#run_cadences) |
| `run_cadence_windows` | `RunCadenceWindow` | [Fields and constraints](../docs/reference/data-dictionary.md#run_cadence_windows) |
| `classification_hints` | `ClassificationHint` | [Fields and constraints](../docs/reference/data-dictionary.md#classification_hints) |
| `project_data_jobs` | `ProjectDataJob` | [Fields and constraints](../docs/reference/data-dictionary.md#project_data_jobs) |
| `subject_rights_jobs` | `SubjectRightsJob` | [Fields and constraints](../docs/reference/data-dictionary.md#subject_rights_jobs) |
| `upload_dispatch_receipts` | `UploadDispatchReceipt` | [Fields and constraints](../docs/reference/data-dictionary.md#upload_dispatch_receipts) |

## Cross-run insights and expected run cadences (migrations 0243 / 0244, W23a)

**`project_insights`** (0243, FAIL-11): one EPISODE of one insight check firing on one subject.

- **Identity.** `kind` is one of `perf_drift`, `flake_rising`, `coverage_drop`, `cost_budget`. `subject_key` is `suite:<key>`, `test:<fingerprint>`, `project` or `budget`. `window_key` is `7d`, or `month:YYYY-MM` for the budget.
- **One open row per identity.** The partial unique index `uq_project_insights_open (project_id, kind, subject_key, window_key) WHERE resolved_at IS NULL` allows one OPEN row per identity. The hourly beat upserts on it: `detection_count` + 1, and `last_seen_at`, `severity`, `evidence` and `subject_label` refreshed. The upsert never touches the `dismissed_*` columns.
- **Resolution.** A row resolves once, `resolved_reason` `cleared` (a measured check found the subject quiet) or `stale` (not confirmed for 72 h). A resolved row is never reopened; the next firing is a new row.
- **Dismissal.** `dismissed_at`, `dismissed_by_id` (`ON DELETE SET NULL`) and `dismissed_by_name` record who dismissed the row. The name outlives the user.
- **Evidence.** `evidence` (JSONB) holds numbers, ids and names only. It carries run ids as VALUES, so no foreign key targets `test_runs` and the retention purge's reference lists are unchanged.
- **Index.** `ix_project_insights_project_last_seen (project_id, last_seen_at)` serves the list's range filter.

**`insight_detector_states`** (0243): the last evaluation of each check per project, primary key `(project_id, kind)`.

- `measured`, `reason_code` (a fixed "not measured" key, e.g. `coverage_no_snapshot`, `detector_failed`), `subjects_measured`, `firing` and `evaluated_at`.
- It is the honest "no insights": a check that could not measure writes only this row, and it closes nothing.

**`run_cadences`** (0244, TRND-03): one expectation, "a run of `suite_name` (or any run when NULL) arrives by …", owned by TestLookup. Nothing reads or writes CI.

- **Mode.** `mode` `weekly` uses `weekdays`, a bitmask with Mon = bit 0, 1..127, plus `expected_by`, a local wall time. `mode` `cron` uses `cron`, normalised `m h * * dow`. CHECKs keep the two shapes exclusive.
- **Time zone and grace.** `timezone` is IANA. `grace_minutes` is 0..720.
- **Cursor.** `effective_from` and `checked_through` are both reset on create and on any definition change, so a new definition never judges the past.
- **Pause.** The fields `paused_at`, `paused_until`, `paused_reason` and `paused_by_id` are all set or all NULL.
- **Uniqueness.** Two partial unique indexes allow one "any run" cadence and one per `suite_key` (lower + trim) in a project.

**`run_cadence_windows`** (0244): every expected window the quarter-hourly beat decided.

- **Window.** `window_start` is exclusive, `window_end` = deadline + grace is inclusive, and `deadline` is in UTC.
- **Outcome.** `outcome` is `met`, `missed` or `paused`. "Pending" is never stored. `run_count` and `first_run_at` record the matching runs.
- **Unique.** The constraint `uq_run_cadence_windows_cadence_start (cadence_id, window_start)` is unique: the insert is `ON CONFLICT DO NOTHING … RETURNING`, so a redelivered tick decides nothing twice and alerts once.
- **History.** A later resume or edit never rewrites a row.
- **Index.** `ix_run_cadence_windows_project_deadline` serves the status read.

**All four tables:**

- Deleting a project cascades every row.
- Every index is a plain build on a table its migration creates.
- `downgrade()` drops exactly what the upgrade built. 0243 also removes the `cross_run_insights` flag row while it still equals its seed.

## Run context and the branch-series index (migration 0245, W23b)

**`test_runs.run_context`** (0245, FAIL-13): `JSONB NULL`, no default (a catalogue change, no rewrite).

- **Shape.** `{v, runtime{}, dependency_fingerprints{}, image_digests{}, env{}}` exactly as `schemas.RunContext` accepts it: runtime keys / versions, lockfile basenames → sha256 of the raw bytes, image names → `sha256:` digests, and env values from a FIXED 12-key allowlist (`services/run_context_vocab.py`). Empty sections are absent.
- **Never a secret.** Env values are redacted (`redaction_service.redact_text` plus the `TOKEN_SHAPES` rule) BEFORE the object reaches object storage, a Celery kwarg, `live_sessions.extra_metadata` or this column; every stored copy is re-validated (`run_context_service.validated_or_none`).
- **Written once.** Fill-if-null on every ingest path (`run_context_service.stamp_run_context`): the JSON batch and the file upload (`create_run_from_payload`), the live session stub and the live close (`stream_service`). No backfill.
- **NULL means "not recorded by this reporter"**, never "no drift". Read only by the configuration-drift diff (`run_diff_service.config_drift`, in the regression-diff answer). Never a prompt input.
- **No CHECK.** The schema and the stamping path own the shape.

**`ix_test_runs_project_branch_created`** (0245, FAIL-12): `(project_id, (coalesce(lower(branch), '')), created_at)`.

- One series of a project's runs (a branch, case-insensitive, or the runs with no branch), newest first: the bisect narrowing's walk (`bisect_service.narrow_range_for_test`, ≤ 200 runs, plus the `main` / `master` fallback's two equality ranges). It probes `uq_test_cases_run_fingerprint` once per run.
- Built `CONCURRENTLY` inside `autocommit_block` on the existing table; an INVALID leftover of a failed build is dropped first (the 0214 pattern). The ORM `Index` carries the same expression (valid in SQLite too).
- `downgrade()` drops the index (`CONCURRENTLY`) and the column.

## Inline agent input and the review-gate date (migration 0246, W23c)

**`agent_invocations.input_payload`** (0246, AGT-11): `JSONB NULL`, no default (a catalogue change, no rewrite).

- **What it holds.** The inline input of an invocation of `agent.summary.v1` (`models/inline_agent_input.InlineSummaryInputV1`: 1–10 failures with name, suite, category, confidence, root cause and a log excerpt), as canonical JSON.
- **Never a secret.** Every string is scrubbed (`untrusted_input.scrub`: `sanitize_for_llm` → `redact_text` → the `TOKEN_SHAPES` whole-token rule) BEFORE the object is stored or hashed. The raw request body is never stored, logged or put on the Celery broker.
- **NULL means a stored-subject invocation** (the server assembled the input from the run). No backfill: every invocation before W23c is one.
- **Frozen.** A retry or resume re-seeds the graph from this column, read by `pipeline_run_id` through the existing unique `ux_agent_invocations_pipeline_run`. It is read only by `services/inline_invocation.py` and the invocation detail.
- **The anchor stays.** `test_run_id` stays `NOT NULL` (D18): an inline invocation names a stored run of the project, which anchors tenancy, review and retention (`ON DELETE CASCADE` with the run).

**`agent_invocations.input_sha256`** (0246): `VARCHAR(64) NULL`, no default. The sha256 of the canonical compact JSON of `input_payload` (the redacted bytes). It is the inline review's `evidence_bundle_sha256` and enters the invocation's workflow plan hash.

**CHECKs** (0246), the ORM `CheckConstraint` twins:

- `ck_agent_invocations_input_pair`: `(input_payload IS NULL) = (input_sha256 IS NULL)`.
- `ck_agent_invocations_input_sha256`: `input_sha256 IS NULL OR input_sha256 ~ '^[0-9a-f]{64}$'`. The regex operator is PostgreSQL-only, so the ORM renders it on PostgreSQL alone (`ddl_if(dialect="postgresql")`); a SQLite test table keeps the pair CHECK.
- Both are added `NOT VALID` and then `VALIDATE`d (the 0146 pattern), so the scan takes `SHARE UPDATE EXCLUSIVE`. Every existing row is NULL in both columns, so they hold trivially.
- No index: nothing filters by the new columns.
- `downgrade()` drops the two CHECKs and the two columns, in reverse order.

**`app_settings` key `review_gate`** (AGT-10, no migration): `value = {"enforced_from": "<ISO-8601 UTC>" | null}`.

- **No row = unset = audit only** (D17). No migration writes the key, so an upgrade changes nothing.
- Written only by `PUT /api/v1/settings/review-gate` (an interactive ADMIN), audited in `settings_audit_log`. Read by `services/review_gate_setting.py` into a 30-second process snapshot behind the synchronous `report_distribution_policy.gate_enforced()`. The Redis mirror `config:review_gate:v1` (60 s) is deleted on every PUT.
- `REVIEW_GATE_ENFORCED=true` still enforces the gate whatever the date.

## Captured HTTP exchanges and the Prometheus block (no migration, W23d)

W23d adds no Postgres column, table or index (head stays `0246`): one Mongo collection gains a writer and two indexes, and one `app_settings` row gains keys.

**Mongo `rest_api_payloads`** (AGT-14): one document per captured exchange, written ONLY by `services/http_exchange_store.write_exchanges` (the JSON ingest's worker after its commit, source `json_batch`; `POST /api/v1/stream/http-exchanges`, source `live`). No writer existed before W23d, so there is no legacy shape.

```text
v: 1
project_id, test_run_id, test_case_id: str      # server-written, never taken from the client
build_number: str, run_created_at: datetime     # the run's created_at orders "previous runs" for drift
seq: int                                        # 0..19, the order within the test
source: "json_batch" | "live"
method, endpoint: str; host: str | None; url: str   # url already redacted (query values, userinfo)
status, status_class (status // 100): int | None
duration_ms: int | None; started_at: datetime | None; error: str | None
request / response: {headers: {...}, body: str | None, body_truncated: bool, body_bytes: int}
response_schema: {top-level key: string|number|boolean|object|array|null} | None
response_schema_state: parsed | not_json | empty | too_large
redaction_counts: {headers: int, query: int, body: int}
dropped_for_test: int                           # seq 0 only: exchanges of this test the server did not store
captured_at: datetime                           # server time of the write
```

- **Redacted before it is stored.** `schemas.HttpExchangeIn` cuts and redacts every exchange inside the model (`services/http_exchange_redaction.py`: the header denylist + secret-suffix rule, query-string values, userinfo, JSON keys named like secrets, `redact_text` and the `TOKEN_SHAPES` on every string), so the queued object-storage copy of a JSON batch is already redacted; the store re-validates (idempotent). The same rules are the cross-language specification `sdk-vectors/http_exchange.json`, which the Python SDK applies first.
- **Bounded.** ≤ 20 exchanges per test, ≤ 1 000 per run, bodies parsed up to 64 KiB and stored up to 16 KiB (`…[truncated: N bytes not stored]`), ≤ 50 headers per side (`services/http_exchange_vocab.py`).
- **Indexes** (built by the idempotent background `ensure_indexes` at API start): the existing `(test_case_id)`; `rest_payloads_run_case` `(test_run_id, test_case_id, seq)` — the GET, both tools, the retention purge; `rest_payloads_drift` `(project_id, method, endpoint, run_created_at desc)` — the cross-run drift baseline.
- **Retention.** Purged by `test_run_id` on the raw-events clock (`retention_service._MONGO_PLANS`); a held run's documents are never purged; deleting one run removes them; the `full` export tier archives them as `raw/<run>/rest_api_payloads.jsonl`; the storage page counts the collection.

**`app_settings` key `integrations_config`** (AGT-15) gains `prometheus_enabled` (bool), `prometheus_base_url` (text) and `prometheus_metric_templates` (a JSON list of `{id, label, promql, unit}`, ≤ 12; absent = the four defaults). **`secret_refs`** scope `integrations_config` gains `prometheus_bearer_token` (a Vault reference allowed). The block is SAVED-ONLY: no environment fallback (the `PROMETHEUS_URL` setting is TestLookup's own self-monitoring Prometheus), and no migration writes any of these keys, so an upgrade changes nothing.

## Project export / import jobs (migration 0247, W24)

**`project_data_jobs`** (0247, ADM-05 phase 1: settings + catalog): one row per project export or import. A NEW table rather than a `deletion_jobs` kind: an import has no project until its transaction commits, and a job must outlive the project it exported or created.

```text
id UUID PK
kind VARCHAR(10) NOT NULL              -- ck_project_data_jobs_kind: export | import
status VARCHAR(12) NOT NULL 'queued'   -- ck_project_data_jobs_status: queued | running | succeeded | failed | expired
project_id UUID NULL → projects.id ON DELETE SET NULL      -- export: the source; import: the new project (set IN the import transaction)
project_name VARCHAR(255) NULL         -- export: the source name at request time; import: the manifest's source name
requested_by_id UUID NULL → users.id ON DELETE SET NULL
client_token UUID NULL                 -- import only: the idempotency key
storage_key TEXT NULL                  -- export: the archive; import: the upload (NULL once removed); never returned, never logged
bytes BIGINT NULL; file_count INTEGER NULL
manifest_sha256 VARCHAR(64) NULL; archive_sha256 VARCHAR(64) NULL
signature VARCHAR(16) NULL; signing_key_id VARCHAR(64) NULL
counts JSONB NOT NULL '{}'             -- rows per entity (export: written; import: inserted)
report JSONB NULL                      -- import: ProjectDataImportReport
progress JSONB NULL                    -- {done, total} tables
error_code VARCHAR(40) NULL; error TEXT NULL   -- project_export_vocab.ERROR_SENTENCES key + sentence
attempts INTEGER NOT NULL 0
requested_at TIMESTAMPTZ NOT NULL now(); started_at / finished_at / expires_at TIMESTAMPTZ NULL
```

- **Vocabularies.** `kind` / `status` are plain strings CHECKed with the literals of `services/project_export_vocab.py` (`JOB_KINDS` / `JOB_STATUSES`, pinned by `tests/test_migration_0247.py`). `expired` = the janitor removed an export's object (`expires_at = finished_at + 72 h`).
- **Indexes.** `ix_pdj_project_requested (project_id, requested_at DESC)` — a project's exports; `uq_pdj_one_live_export UNIQUE (project_id) WHERE kind = 'export' AND status IN ('queued', 'running')` — one live export per project (409 `export_running`); `uq_pdj_import_token UNIQUE (requested_by_id, client_token) WHERE kind = 'import' AND status <> 'failed'` — the same upload twice is one job (a failed job's token may be reused); `ix_pdj_status_requested (status, requested_at)` — the janitor; `ix_pdj_requester_kind (requested_by_id, kind, requested_at DESC)` — "your imports". Plain builds: the migration creates the table.
- **Never exported.** The table is classified `EXCLUDED` (`job_or_outbox`) in `services/project_export_entities.py`, the classification every table of the metadata must appear in (`tests/test_project_export_classification.py`: 30 exported / 107 excluded / 23 not project-scoped).
- **Rollback.** `downgrade()` drops the five indexes and the table. No change to any existing table, no backfill, no seed.

**W30 (migration 0252, ADM-05 phase 2: run history).**

```text
options JSONB NOT NULL '{}'   -- an export's ProjectDataOptions {include_history, history_days, max_runs} ('{}' = catalog only);
                              -- a parted import's {parted: true, parts, bytes, sha256, schema_version?}
upload JSONB NULL             -- a parted import's progress while status = 'uploading' {parts, bytes, received, received_bytes,
                              -- part_sha256 {n: hex}, part_bytes {n: int}}; SQL NULL otherwise (none_as_null in the ORM)
cleanup JSONB NULL            -- an import's ledger of what it wrote OUTSIDE Postgres {project_id, run_ids, pipeline_ids}:
                              -- committed before the first document / object, SQL NULL after a success or a finished cleanup;
                              -- ORM-deferred, never returned
```

- **Status.** `status` gains `uploading` (`ck_project_data_jobs_status`); `ck_project_data_jobs_uploading_is_import` (`status <> 'uploading' OR kind = 'import'`). `uq_pdj_import_token` already covers an `uploading` job (a re-sent start with the same token answers it); no index added.
- **Classification.** The run history this column set serves moved 27 tables from EXCLUDED to EXPORTED (`tests/test_project_export_classification.py`: 56 exported / 77 excluded / 24 not project-scoped = 157); `project_data_jobs` itself stays EXCLUDED (`job_or_outbox`).
- **Rollback.** `downgrade()` refuses while a job is `uploading` (its parts would be orphaned), then drops the three columns and restores phase 1's status CHECK.

## Systemic cluster membership key (migration 0193, VIZ-207)

`systemic_flake_cluster` gains `membership_key VARCHAR(32) NULL` and the non-unique index
`ix_systemic_cluster_project_membership (project_id, membership_key)`.

- **Value**: the first 32 hex characters of sha256 over the cluster's member fingerprints, sorted by code
  point and joined by a newline (`systemic_cluster_service.membership_key`); written by `store_clusters` on
  every nightly sweep and backfilled by the migration in SQL (`string_agg(... ORDER BY test_fingerprint
  COLLATE "C")`, held to the Python function by `tests/integration/test_systemic_membership_key_postgres.py`).
- **What it promises**: identity across nightly sweeps for an UNCHANGED member set. `cluster_key` is a rank
  (`sfc_001` = tonight's largest) and the sweep deletes and re-inserts every row, so neither it nor `id`
  survives a night. One test joining or leaving a cluster produces a NEW key; nothing tracks a cluster
  through membership churn (a best-overlap `lineage_key` was priced as OD-4 and not taken).
- **Why non-unique**: a duplicate written by a bug must not abort the nightly `store_clusters`, which is
  unique only on `(project_id, cluster_key)`.
- **NULL**: only for a row written by pre-0193 code or a cluster with no member row;
  `/api/v1/analytics/systemic-clusters` then returns the key computed from the full member set.
- **Rollback**: `downgrade()` drops the index and the column; code before 0193 ignores the column.
- Field-level entry: the generated [data dictionary](../docs/reference/data-dictionary.md#systemic_flake_cluster).

## Search: embedding generations and usage rows (migrations 0226 / 0227, W12)

`semantic_reindex_jobs` gains two nullable columns (migration 0226, SRCH-02):

- **`collection` `VARCHAR(63)`**: the physical ChromaDB collection the job writes (63 = Chroma's name limit).
- **`embedder_key` `VARCHAR(200)`**: the embedder key of the generation the job builds — `default` (Chroma's
  bundled MiniLM), `ollama:<model>` or `openai:<model>`.
- **Backfill**: every row older than 0226 is a legacy-generation rebuild of `test_case_search` (scope `global` /
  `project:<id>`), so it reads `embedder_key = 'default'`, `collection = 'test_case_search'`. A build of a NEW
  generation reuses the same keyset job under `scope_key = 'generation:<tag>'` and sets both when it claims the
  row. No index (one row per scope) and no constraint change (`state_version = 1` holds).
- **Rollback**: `downgrade()` drops both columns; a `generation:<tag>` row stays valid for older code, which
  never selects that scope.

`search_query_events` (migration 0227, SRCH-05) is described above, beside `saved_views`: no query text, no user
id, a keyed hash, a fixed 30-day window. Its two indexes are plain builds on the table the migration creates.
- Field-level entries: the generated [data dictionary](../docs/reference/data-dictionary.md#semantic_reindex_jobs).

## Dead storage dropped and the suite-membership cutover switch (migrations 0250 / 0251, W25d)

- **Dropped (migration 0250, HYG-02):** `quality_gates`, `contract_violations`, `tenant_metric_snapshots` and
  `ai_provenance_records` — tables nothing ever wrote. The upgrade counts each table first and refuses, naming every table
  that holds a row with its count, so nothing is dropped from a database where any of them was used. `downgrade()`
  recreates them empty with their exact 0249 shapes (the DDL of migrations 0001 / 0006 / 0026 + 0113 / 0037 / 0082, not
  the ORM). The `contract_violations` JSONB column on `deep_findings` is unrelated and stays.
- **MongoDB:** `execution_logs`, `ocp_pod_events` and `raw_testng_xml` had no writer and existed only because start-up
  index creation re-created them. Their index specs are gone; the empty collections are dropped by
  `backend/scripts/drop_dead_mongo_collections.py` (dry run by default; `--apply` drops only when all three are empty).
- **W24 export / import:** `quality_gates` leaves the export (29 exported tables). An older archive that lists it still
  imports: a retired table with rows is skipped with a report line (`retired_table`), never refused.
- **`feature_flags` row `suite_membership_legacy_writes` (migration 0251, HYG-04 phase 2):** seeded ON on every install.
  ON = the legacy `suite_memberships` / `suite_membership_events` tables are still written (ingestion, finalize, the W24
  import's mirror) and read (the suite routes, the coverage map's needs-review count). OFF (the cutover, a guarded admin
  action on Settings › Storage after 7 clean parity days) = they stop being written and the reads come from
  `canonical_test_cases`. The legacy tables are dropped one release after the cutover (F-W25-2).
- **Rollback:** `downgrade()` of 0251 deletes the flag row only while untouched; of 0250 recreates the four tables empty.

## Subject-rights jobs and the erased marker (migration 0253, W31)

**`subject_rights_jobs`** (0253, STRAT-12: a person's data export, Art. 15 / 20, and an ADMIN's pseudonymising erasure,
Art. 17): one row per export or erasure of ONE person. A NEW table rather than a third `project_data_jobs` kind: W24's
janitor and re-dispatcher read that table without a kind filter, and an erasure carries its own resumable state.

```text
id UUID PK
kind VARCHAR(10) NOT NULL              -- ck_srj_kind: export | erasure
status VARCHAR(12) NOT NULL 'queued'   -- ck_srj_status: queued | running | succeeded | failed | expired
source VARCHAR(8) NOT NULL 'admin'     -- ck_srj_source: self | admin; ck_srj_erasure_is_admin: an erasure is always admin
phase VARCHAR(10) NULL                 -- ck_srj_phase: erasure only, the LAST phase committed: lockout | postgres | objects | redis | done
subject_user_id UUID NOT NULL → users.id ON DELETE RESTRICT   -- the user row is never deleted (an erasure pseudonymises it)
requested_by_id UUID NULL → users.id ON DELETE SET NULL
storage_key TEXT NULL                  -- export: the archive (NULL once removed); never returned, never logged
bytes BIGINT NULL; file_count INTEGER NULL
manifest_sha256 VARCHAR(64) NULL; archive_sha256 VARCHAR(64) NULL
signature VARCHAR(16) NULL; signing_key_id VARCHAR(64) NULL
counts JSONB NOT NULL '{}'             -- export: rows per archive member; erasure: rows changed per inventory location key
error_code VARCHAR(40) NULL; error TEXT NULL   -- subject_rights_vocab.ERROR_SENTENCES key + sentence
attempts INTEGER NOT NULL 0
requested_at TIMESTAMPTZ NOT NULL now(); started_at / finished_at / expires_at TIMESTAMPTZ NULL
```

- **Vocabularies.** `kind` / `status` / `source` / `phase` are plain strings CHECKed with the literals of
  `services/subject_rights_vocab.py` (`JOB_KINDS` / `JOB_STATUSES` / `REQUEST_SOURCES` / `ERASURE_PHASES`, pinned by
  `tests/test_migration_0253.py`). `expired` = an export's object was removed (the janitor after 72 h, or an erasure).
  An erasure that stops mid-way stays `running` with `error_code = erasure_incomplete` (never `failed`) and resumes.
- **Indexes.** `ix_srj_subject_kind (subject_user_id, kind, requested_at DESC)` — a person's jobs and the refusals;
  `uq_srj_one_live_export UNIQUE (subject_user_id) WHERE kind = 'export' AND status IN ('queued', 'running')` and
  `uq_srj_one_live_erasure` (the same for `erasure`) — one live job per person and kind (409 `export_running` /
  `erasure_running`); `ix_srj_status_requested (status, requested_at)` — the janitor; `ix_srj_requester
  (requested_by_id, requested_at DESC)` — "my exports". Plain builds: the migration creates the table.
- **Classification.** `NOT_PROJECT_SCOPED` in `services/project_export_entities.py` ("a person's export / erasure job —
  instance-wide, never part of a project archive"; `tests/test_project_export_classification.py`: 56 exported / 77
  excluded / 25 not project-scoped = 158). Its two user FKs are classified in the personal-data inventory
  (`services/subject_data_inventory.py`: `subject_user_id` keep_record, `requested_by_id` reference).

**`users.erased_at`** (0253) `TIMESTAMPTZ NULL` — set by the erasure's Postgres phase, never cleared; "Erased" on any
surface means it is set. The row itself stays (it is the pseudonymous key every kept row points at): `username` /
`email` / `full_name` are rewritten to `erased-<hex8>` / `<pseudonym>@erased.invalid` / "Erased user". Index
`ix_users_erased_at (erased_at) WHERE erased_at IS NOT NULL` serves the read-side "Erased user" projection; `users`
already exists, so it is built `CONCURRENTLY` inside `autocommit_block()` (the 0166+ rule).

- **Personal-data inventory.** Every column that names a user (123 FK columns to `users.id` in 92 tables, the name-like
  columns, the non-ORM `auth_token_revocations`) and every other store is classified for the export and the erasure in
  `services/subject_data_inventory.py`; `tests/test_subject_data_inventory.py` fails on a NEW user FK or name-like
  column until it is classified there.
- **Rollback.** `downgrade()` drops `ix_users_erased_at` (CONCURRENTLY), `users.erased_at`, the five indexes and the table.
  An erasure is irreversible: a downgrade leaves pseudonymised `users` rows pseudonymised.
