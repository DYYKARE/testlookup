# TestLookup — Architecture

> These are the engineering deep dives behind the short overview in
> [`ARCHITECTURE.md`](../ARCHITECTURE.md). Counts, schedules and examples here are
> point-in-time; the generated reference in [`docs/reference/`](../docs/reference/api-index.md)
> and the code are authoritative where they differ.
>
> - **README.md** (this file) — system & runtime architecture, with diagrams.
> - **[DATABASE_SCHEMA.md](./DATABASE_SCHEMA.md)** — ER diagrams + schema reference for the PostgreSQL tables, plus the MongoDB / Valkey / object-store / ChromaDB layout ([generated table reference](../docs/reference/data-dictionary.md)).
> - **[DEVELOPER_GUIDE.md](./DEVELOPER_GUIDE.md)** — conventions, quality-gate ratchets, how to add/fix code, and the recurring bug classes.
> - **[FLAKY_INTELLIGENCE.md](./FLAKY_INTELLIGENCE.md)** — the flaky-detection subsystem (FLK P1–P6): evidence layers, verdict assembly, quarantine lifecycle, step-flip surfaces.
> - **[RELEASE_GATE.md](./RELEASE_GATE.md)** — how GO / CONDITIONAL_GO / NO_GO is decided: input signals, policy layer, band floor, council synthesis, overrides.
> - **[AI_QUALITY.md](./AI_QUALITY.md)** — the mechanisms that keep the AI layer honest: semantic cache, the human-correction learning loop, evidence grading, cluster integrity.
> - **[INGESTION_SCALE.md](./INGESTION_SCALE.md)** — ingestion under load: admission gates, shard queues, buffer caps + the drainer, DLQ/recovery, and AI cost controls.
> - **[SECURITY.md](./SECURITY.md)** — identity, the authz guard family + PostgreSQL-authoritative membership reads (Redis deletion is legacy cleanup), tenancy layers, secure-by-default deployment, offline-first, audit.
> - **[DEPLOYMENT.md](./DEPLOYMENT.md)** — the topologies: compose variants, the release-image path, k8s base + per-target overlays, CI/CD pipelines, environment gotchas. Step-by-step install guides per mode: [docs/operations/deployment.md](../docs/operations/deployment.md).
> - **[FRONTEND.md](./FRONTEND.md)** — the SPA: pages→hooks→services→one-Axios layering, Zustand client-state model, the six-theme token system, and the enforcing ratchets.
> - **[VISUALIZATION_ENGINES_ADR.md](./VISUALIZATION_ENGINES_ADR.md)** — why charts use Recharts + per-type ECharts + three.js: the CSP, bundle-budget and air-gap constraints, the measured spike, and the tooltip-XSS rule.
> - **[OBSERVABILITY.md](./OBSERVABILITY.md)** — metrics/traces/logs plus agent decision logs, the Grafana/alerting stack, and the health surfaces.
> - **[KNOWLEDGE_RAG.md](./KNOWLEDGE_RAG.md)** — the optional RAG layer: indexing sources → chunks, grounded generation with citations, and the redaction/faithfulness/staleness guards.
> - **[AI_EVALUATION.md](./AI_EVALUATION.md)** — model-ops: golden/feedback datasets, eval runs + drift, the model registry, and the pre-release gate that blocks regressing AI changes.
> - **[AGENTIC_RUNTIME.md](./AGENTIC_RUNTIME.md)** — the agent runtime adapter: parent/child investigations, the dispatch outbox, typed claims and action proposals, report evaluation, the provider privacy boundary and memory provenance.
> - **[AGENT_DECISION_REPORT.md](./AGENT_DECISION_REPORT.md)** — the signed decision report the deep pipeline publishes, and its critic.
> - **[WORKFLOWS.md](./WORKFLOWS.md)** — versioned, user-defined agent workflows.
>
> The root [`ARCHITECTURE.md`](../ARCHITECTURE.md) is the short overview; this
> folder is the detailed engineering reference.

TestLookup is **local-first test-failure intelligence for CI/QA**. It ingests
test results from **eleven report formats** — JUnit, pytest, TestNG, Allure,
Cypress, Playwright, Robot Framework, Cucumber, NUnit3, TRX and xUnit.net, with
content-based auto-detection — clusters failures, explains root causes (rules / ML /
local-LLM), and emits release-risk signals (GO / CONDITIONAL_GO / NO_GO).

On top of that base it runs an **agentic layer** (Investigator, Fixer) under
explicit budgets and policies, attributes failures to commits and owners, gates
releases, and reports engineer-hours saved. Everything is surfaced via a web UI,
a REST API, a [CLI](../cli/README.md) and an [MCP server](../mcp/README.md) — and the whole system
is able to run **fully offline**, including a fully air-gapped install.

---

## 1. System context

Who talks to TestLookup and what it depends on.

```mermaid
flowchart TB
    subgraph Clients
        BROWSER["Browser<br/>React SPA"]
        SDK["Test SDKs<br/>Python · Java · JS · Go"]
        CLI["CLI<br/>(Typer)"]
        AI["AI assistant / IDE / CI<br/>via MCP"]
        CIWH["CI / MinIO webhooks"]
    end

    subgraph TestLookup
        API["FastAPI backend<br/>:8000"]
        MCP["MCP server<br/>:8002 (SSE/stdio)"]
        WORK["Celery workers + beat"]
    end

    subgraph Stores
        PG[("PostgreSQL<br/>system of record")]
        MONGO[("MongoDB<br/>logs/blobs")]
        REDIS[("Redis<br/>broker · cache · streams")]
        MINIO[("MinIO / S3<br/>artifacts")]
        CHROMA[("ChromaDB<br/>embeddings (opt)")]
        OLLAMA[["Ollama<br/>local LLM (opt)"]]
    end

    BROWSER --> API
    SDK --> API
    CLI --> API
    AI --> MCP --> API
    CIWH --> API

    API --> PG & MONGO & REDIS & MINIO & CHROMA
    API -. enqueue .-> REDIS
    WORK --> PG & MONGO & MINIO & CHROMA
    WORK -. consume .-> REDIS
    WORK --> OLLAMA
    API --> OLLAMA
```

## 2. Containers & ports

| Component | Tech | Port (compose host) | Responsibility |
|-----------|------|---------------------|----------------|
| **Frontend** | React 19 + Vite + TS + Tailwind + Zustand + SWR | 3000 | Dashboard, analytics, admin |
| **Backend** | FastAPI + SQLAlchemy 2.0 (async) + Motor | 8000 | REST API, auth, ingestion orchestration, business logic |
| **MCP server** | Model Context Protocol (stdio + SSE) | 8002 | Tools/resources for AI clients; talks to the backend over HTTP |
| **CLI** | Typer + Rich | — | Terminal QA workflows over the REST API |
| **Workers** | Celery (+ beat) | — | Ingestion, AI pipeline, notifications, maintenance |
| **PostgreSQL** | 16 | 5433→5432 | Relational system of record ([tables](../docs/reference/data-dictionary.md), [migrations](../docs/reference/migrations.md)) |
| **MongoDB** | 7 | 27017 | Immutable logs, raw ingest blobs, run summaries |
| **Valkey** | 8 (Redis-compatible; settings keep the `REDIS_*` names) | 6379 | Celery broker/result, live-session state, event Streams, cache |
| **Object store** | S3-compatible (versitygw in the shipped stacks; `MINIO_*` settings) | 9000 (API) | Report files, PDFs, compliance packs, RAG docs |
| **ChromaDB** | optional | 8001→8000 | Per-project embeddings for semantic search |
| **Ollama** | optional | 11434 | Local LLM for triage/summary |

> Postgres is published on **5433** (container 5432) to avoid colliding with a
> local Postgres; ChromaDB on **127.0.0.1:8001** (loopback only, and on its own
> network with the backend and workers; the release stack publishes no Chroma
> port); the object store on **9000**.

### Request layering

Every request flows through the same layers — keep the responsibilities sharp
(see [DEVELOPER_GUIDE](./DEVELOPER_GUIDE.md#2-backend-conventions)):

```mermaid
flowchart LR
    R["Router<br/>backend/app/routers/*<br/>(auth + scope guard, thin)"]
    S["Service<br/>backend/app/services/*<br/>(business logic, stages writes)"]
    A["Agent pipeline<br/>backend/app/agents/*<br/>(LangGraph, AI stages)"]
    DB[("PostgreSQL / Mongo / Redis / MinIO / Chroma")]
    R --> S --> DB
    S -. enqueue Celery .-> A --> DB
    R -. commit owns txn .-> DB
```

- **Routers** authenticate, enforce the per-resource access guard, and delegate. They **own the transaction** (`await db.commit()`); services stage changes and return.
- **Services** hold business logic and are mostly stage-only. A small allowlist owns commits (Celery-task-owned, orchestration, or dedicated write-session services).
- **Agents** run the AI pipeline asynchronously under Celery, each writing its own stage result.

## 3. Ingestion → analysis flow

There are four ways test results enter, all converging on the ingestion pipeline
and (when AI is enabled) the agent pipeline.

```mermaid
flowchart TB
    subgraph Ingest paths
        L["Live SDK stream<br/>POST /stream/events"]
        B["Batch JSON<br/>POST /ingest"]
        F["File upload<br/>POST /ingest/file"]
        W["MinIO sentinel webhook"]
    end

    L --> RS["Redis Stream<br/>live_events"]
    RS --> LC["LiveEventStreamConsumer<br/>(FastAPI lifespan task)"]
    LC -->|run_complete| QING
    LC -->|FAILED test| QCRIT["Celery: critical<br/>run_live_test_analysis"]
    DRAIN["beat: drain_active_live_sessions (30s)"] --> PGCASE

    B --> QING["Celery: ingestion<br/>ingest_uploaded_results"]
    F --> QING
    W --> RIS["Redis Stream<br/>ingestion"] --> QING

    QING --> PIPE["ingestion_pipeline<br/>create_run_from_payload → ingest_test_results → finalize_run"]
    PIPE --> PGCASE[("test_runs / test_cases<br/>PostgreSQL")]
    PIPE --> POST["post-ingest (own sessions):<br/>suite sync · auto-tag · release link · notify"]
    POST -->|run_ai| OUTBOX[("run_downstream_outbox<br/>PostgreSQL")]
    OUTBOX --> RELAY["beat: relay_run_downstream_outbox (1m)"]
    RELAY --> QAI["Celery: ai_analysis<br/>run_agent_pipeline"]
    QAI --> AGENTS["Agent pipeline (LangGraph)"]
```

Key points:

- **Live path** is thin-producer / async-consumer: the SDK `POST` returns in ~1 ms after an `XADD` to the Redis Stream; a background consumer in the FastAPI lifespan drains it, updates per-session Redis state, and queues work. A 30 s beat task (`drain_active_live_sessions`) persists buffered events mid-session so the Redis buffer cap can't drop per-test rows.
- **`finalize_run()` is mandatory** after committing `test_case` rows — it triggers suite membership, auto-tagging, and AI dispatch. Skipping it leaves `/suites` empty while `/runs` is populated. The `backend.finalize-run` quality gate enforces this.
- **AI dispatch follows the upload's `run_ai` flag** (default on), not `AI_OFFLINE_MODE`. `finalize_run()` stages the `agent_pipeline` operation in `run_downstream_outbox`, and a beat task publishes it to the `ai_analysis` queue every minute. With `AI_OFFLINE_MODE=true` (the default) the pipeline still runs; its model calls are limited to local or private endpoints (section 9).

### Live-session sequence (happy path)

```mermaid
sequenceDiagram
    participant SDK
    participant API as FastAPI
    participant R as Redis Stream
    participant C as LiveConsumer
    participant Cel as Celery
    participant PG as PostgreSQL

    SDK->>API: POST /stream/sessions
    API->>R: session state (hash)
    loop per test
        SDK->>API: POST /stream/events (batch)
        API->>R: XADD live_events  (≈1ms, 202)
    end
    R-->>C: XREADGROUP (block 5s, batch 100)
    C->>R: update session counters / buffer
    C-->>Cel: run_live_test_analysis (on FAILED → critical queue)
    SDK->>API: close session (run_complete)
    API->>R: XADD run_complete
    R-->>C: deliver
    C-->>Cel: persist_live_session (ingestion shard)
    Cel->>PG: upsert test_runs / test_cases
    Cel->>PG: finalize_run → suite sync, AI dispatch
```

## 4. Celery topology

Four priority queues plus per-shard ingestion fan-out. Workers subscribe to all
queues; the broker is Redis (FIFO) with priority hints set for a RabbitMQ broker.

```mermaid
flowchart LR
    subgraph Queues ["priority: high → low"]
        CR["critical (9)<br/>run_live_test_analysis"]
        ING["ingestion (7)<br/>ingest_*, persist_live_session"]
        SH["ingestion.shard.0..7 (7)<br/>persist_live_session by hash(project_id)"]
        AIQ["ai_analysis (5)<br/>run_agent_pipeline, compare/generate"]
        DEF["default (1)<br/>notifications, snapshots, training, maintenance"]
    end
    BEAT["Celery beat (scheduler)"] --> ING & AIQ & DEF
```

**Worker config:** `worker_prefetch_multiplier=1` (fair dispatch), `task_acks_late=True`
(safe retry on crash), `worker_max_tasks_per_child=200` (GC), soft/hard time
limits 29 min / 31 min.

**Notable beat tasks** (UTC):

| Task | Cadence | Purpose |
|------|---------|---------|
| `drain_active_live_sessions` | 30 s | Persist live-session buffer mid-run |
| `relay_run_downstream_outbox` | 1 min | Publish staged post-ingest operations (suite comparison, AI pipeline) |
| `close_stale_live_sessions` | 2 min | Reap idle (>5 min) live runs |
| `reap_stuck_agent_pipelines` | 10 min | Fail crashed `running` pipelines |
| `backfill_unassigned_failures` | 15 min | Auto-assign failures to QA leads |
| `run_integration_health_probes` | 15 min | Probe Jira/Confluence/Splunk/etc. |
| `reindex_search` | hourly | Incremental ChromaDB reindex |
| `dispatch_scheduled_digests` | daily 07:00 | Email/Slack digests |
| `run_flaky_quarantine_maintenance` | nightly 04:00 | Flaky reclassification |
| `refresh_perf_baselines` | nightly 04:30 | Duration baselines |
| `reconcile_canonical_deletions` | nightly 05:30 | Mark stale canonical cases deleted |
| `run_duplicate_detection` | nightly 06:00 | Tiered duplicate detection |
| `take_coverage_snapshot` | daily 00:05 | Coverage baselines |
| `export_training_data` / `check_finetune_trigger` | weekly / daily | Continuous-learning pipeline |

> Exact schedules live in `backend/app/worker/celery_app.py` — treat this table
> as a map, not a contract.

## 5. AI analysis pipeline (LangGraph)

The agent pipeline is a LangGraph graph compiled into an **offline** (full) and a
**live** (summary-only) variant. Each agent subclasses `BaseAgent`, emits a
decision log + Prometheus metrics + an OTEL span, and checkpoints its result to
`agent_stage_results` so the pipeline can resume from the last good stage.

```mermaid
flowchart LR
    ING["IngestionAgent<br/>validate run, extract failures"]
    ANO["AnomalyDetectionAgent<br/>pass-rate / perf / flaky"]
    AN["AnalysisAgent<br/>route → rules / ML / LLM"]
    CL["ClusterAgent<br/>Jaccard fingerprint clustering"]
    SUM["SummaryAgent<br/>4-layer exec summary + go/no-go"]
    OPT["Optional stages<br/>triage · flaky sentinel · gap · health · release-risk"]

    ING --> ANO --> AN --> CL --> SUM
    AN -. all green .-> SUM
    CL --> OPT
    OPT --> SUM
```

- **Mode routing** is centralized in `services/analysis_router.py` (`classify_test()`); never call the rules/ML/LLM engines directly (the `backend.analysis-router` gate enforces this). The router records `_routing` metadata (mode requested/resolved/used, fallback reason) so the UI can explain *why* a test was classified a given way.
- **Fallback chain**: in `auto` mode, if the local LLM (Ollama) model isn't installed/reachable, the router falls back to ML, then to the rules engine — so analysis degrades gracefully and never hard-fails on a missing model.
- **All-green fast path**: runs with no failures skip anomaly/analysis and go straight to a summary.

## 6. Agentic layer (Investigator · Fixer)

Distinct from the §5 analysis pipeline: those agents run **per ingest** to classify and
summarise. The agentic layer runs **per investigation**, is governed by explicit per-project
policy and budgets, and can propose changes to your repository.

```mermaid
flowchart TB
    TRIG["Trigger<br/>manual · auto on gate NO_GO"]
    POL{"agent_policies<br/>enabled? mode? budget left?"}
    HYP["Investigator — parallel hypotheses<br/>infra · commit · environment<br/>known_flaky · regression"]
    SYN["investigator_synthesis<br/>rank + evidence"]
    PLAN["investigator_plan"]
    FIX["Fixer — generate patch"]
    VAL["Validate by re-run<br/>ephemeral Docker sandbox"]
    PR["Draft PR (never auto-merge)"]

    TRIG --> POL
    POL -- denied/over budget --> STOP["record + stop"]
    POL -- allowed --> HYP --> SYN --> PLAN
    PLAN -. Fixer enabled .-> FIX --> VAL
    VAL -- pass --> PR
    VAL -- fail --> STOP
```

**Governance is the point.** Every agent is gated by an `agent_policies` row per
`(project_id, agent_id)` carrying `enabled`, `mode`, and a `budgets` JSON
(`max_runs_per_day`, `max_llm_calls_per_run`, `max_tokens_per_run`).

- **`mode` is the safety dial** — `shadow` runs the agent and records what it *would* have
  done without acting; `active` lets it act. `shadow_runs_completed` + `promotion_note` exist
  so promotion from shadow to active is a deliberate, recorded decision.
- **Every run is ledgered** in `agent_runs`: `trigger`, `status`, `actions_proposed` vs
  `actions_taken`, `tokens`, `cost_usd`, `duration_ms`, and `prompt_registry_digest` — so a
  past decision can be reproduced against the exact prompt set that produced it.
- **The Fixer never merges.** It validates a candidate patch by re-running the failing test in
  an ephemeral Docker sandbox and, only on a genuine pass, opens a **draft** PR. Attempts are
  recorded in `fix_attempts` (`status`, `attempt_no`, `patch_summary`, `patch`) whether or not
  they succeed.
- **Ships disabled.** Both agents default off; `flaky_auto_quarantine`, `gitlab`,
  `github_checks` and the other action-taking surfaces are feature-flagged off by default too.

Surfaces: `/agents` (activity), `/settings/ai-agents` (policy + budgets),
`/settings/agent-activity`, `/deep-investigate/:runId` (cockpit). API under
`/api/v1/agents/*`, `/api/v1/projects/{id}/agent-policies`, `.../agent-runs`, and
`/api/v1/investigations/*`.

> **Environment note.** The agentic layer needs a local LLM. With no Ollama model installed the
> Investigator's hypothesis stages stay `pending` and the pipeline reports `failed` — an honest
> unavailable state, not a crash.

## 7. Data stores — who writes what

| Store | Primary writers | Notes |
|-------|-----------------|-------|
| **PostgreSQL** | `ingestion_pipeline`, agents (via `BaseAgent`), every router's service | System of record. See [DATABASE_SCHEMA](./DATABASE_SCHEMA.md). |
| **MongoDB** | ingestion (raw blobs), analysis agent (CoT), summary agent, live consumer | Immutable logs/blobs keyed by PG ids. |
| **Redis** | live producer/consumer, cache service, Celery | Broker + result backend + live state + streams. |
| **MinIO** | file-upload handler, report/compliance generators, knowledge sync, training export | Artifacts + presigned downloads. |
| **ChromaDB** | semantic-search service, `reindex_search` beat | Per-project collections. |
| **Ollama** | `llm_factory` via `analysis_router` | Optional; provider selectable. |

## 8. External surfaces

- **MCP server** (`mcp/`) — tools, resources and prompts ([list](../mcp/README.md)) over stdio (desktop AI clients) or SSE (:8002). In stdio mode it signs in with `TESTLOOKUP_USERNAME`/`PASSWORD` against `TESTLOOKUP_API_URL`, caches the JWT and refreshes on 401; over SSE every client sends its own bearer access token. Exposes projects, runs, run-intelligence, deep investigation, search, reports, metrics, and enterprise surfaces (decision trail, flaky quarantine, LLM budget, governance).
- **CLI** (`cli/`) — Typer app: `auth`, `projects`, `runs`, `tests`, `search`, `intelligence`, `deep`, `reports`, `keys`, `upload`. Talks to the REST API with auto-JWT refresh.
- **Client SDKs** (`client/`) — Python (pytest plugin + async live SDK), Java (TestNG listener + JUnit5 extension), JS/TS (Jest reporter), Go. Shared wire contract: create session → stream events → close (triggers `persist_live_session`), or batch `POST /ingest`. The Python/Java SDKs emit a heartbeat to keep idle runs off the 5-minute reaper.

## 9. Offline-first design (`AI_OFFLINE_MODE`)

`AI_OFFLINE_MODE` **defaults to `True`** (`backend/app/core/config.py`). It is a
hard egress ceiling, not an AI off-switch: model calls are allowed only to local
or private endpoints (Ollama, LM Studio, LocalAI, vLLM, validated by
`llm_policy_service`), hosted providers are refused, and outbound integrations
that would leave the network (GitHub Checks, outbound webhooks, knowledge sync)
are skipped. The Investigator's model re-weighing and the Fixer's patch
generation do not run at all in offline mode; both fall back to their
deterministic results. A database setting can
make the system *more* restrictive but never re-enable egress the environment
forbids (`ai_config_resolver`). Set `AI_OFFLINE_MODE=false` only when a hosted
provider or an off-network integration is intended.

> When adding any outbound integration, **check `AI_OFFLINE_MODE` first** — it is
> a recurring bug class. See
> [DEVELOPER_GUIDE §7](./DEVELOPER_GUIDE.md#7-recurring-bug-classes).
