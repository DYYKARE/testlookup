# Knowledge & RAG — subsystem architecture

> Companion to [README.md](./README.md). The optional retrieval-augmented layer
> (RAG-* series): how documents become a searchable knowledge base and how that
> base grounds test-case generation — with faithfulness, redaction, and
> staleness guards so a generated artifact is *traceable and safe*, never a
> confident hallucination. Verified against the implementation 2026-12-10.

**Optional by construction.** The subsystem needs ChromaDB and a language model
(the opt-in AI stack) and the `knowledge_rag` feature flag, which is checked
with the request's project and user. Outbound fetches also obey
`AI_OFFLINE_MODE`. In a default install the flag is off: the generate and
knowledge-source routes answer 503 and retrieval returns nothing.

## 1. Two flows: index, then generate

```mermaid
flowchart TB
    subgraph Index["Indexing (knowledge base build)"]
        SRC["knowledge_source_service<br/>register source (Jira, Confluence,<br/>stored document, URL)<br/>_validate_url_domain allowlist"]
        CHUNK["knowledge_chunking_service<br/>chunk_and_index → knowledge_chunks<br/>Chroma collection, filtered by project_id"]
        SYNC["knowledge_sync_service<br/>keep sources current"]
    end

    subgraph Generate["Grounded generation (RAG-8/9)"]
        RET["rag_retrieval_service.retrieve_chunks<br/>ranked chunks from the collection"]
        GEN["rag_generation_service.grounded_generate<br/>_build_grounded_prompt → LLM → cases"]
        CITE["_cited_chunks_for_case / _build_citations<br/>only evidence ids the model returned<br/>that match a retrieved chunk"]
    end

    subgraph Guards["Integrity guards"]
        RED["rag_redaction_service<br/>redact_prompt / redact_chunk_text<br/>by classification"]
        FAITH["rag_faithfulness_service.evaluate<br/>Ollama or RAGAS backend"]
        STALE["rag_staleness_service<br/>mark_cases_stale_for_source"]
    end

    SRC --> CHUNK --> SYNC
    CHUNK --> RET --> GEN --> CITE
    RED -.guards.-> GEN
    FAITH -.scores.-> GEN
    SYNC -.source changed.-> STALE
```

## 2. Indexing — sources → chunks → vectors

- **Sources** (`knowledge_source_service`) — six types: `jira_issue`,
  `jira_epic`, `confluence_page`, `uploaded_document`, `internal_url`,
  `external_url`. They are created through `POST /api/v1/knowledge-sources`;
  the UI lists, selects and syncs them. An uploaded document is an object key
  under `<project id>/` in the knowledge bucket (there is no upload route).
  URL sources go through `_validate_url_domain` against an **allowlist**, and
  `rag_redaction_service.validate_url_scheme` gates the scheme. (Scope note,
  same as [SECURITY.md](./SECURITY.md): the allowlist constrains *which hosts*;
  pair it with network egress policy for a hardened SSRF posture.)
- **Chunking** (`knowledge_chunking_service.chunk_and_index`) — documents are
  split and embedded into one `knowledge_chunks` ChromaDB collection
  (`_get_or_create_knowledge_collection`); every query filters on `project_id`
  and `is_active`. PostgreSQL is authoritative: a returned vector is used only
  if an active `KnowledgeChunk` row of that project exists, so one project's
  documents never surface in another's retrieval.
- **Sync** (`knowledge_sync_service`) — keeps indexed sources current as their
  upstreams change.

## 3. Grounded generation (RAG-8 / RAG-9)

`rag_generation_service.grounded_generate` is the payoff: generate test cases
*from* the knowledge base rather than from thin air.

1. `require_rag_enabled_async` checks the flag for the project and user, once,
   when the request is admitted. A request admitted before the flag is turned
   off finishes and saves its Drafts.
2. `rag_retrieval_service.retrieve_chunks(project_id, …)` validates an explicit
   source selection in PostgreSQL (404 if any id is archived, missing or in
   another project), then queries within `KNOWLEDGE_RETRIEVAL_TIMEOUT_SECONDS`.
   A timeout or an unreachable index is 503, not an empty result. No usable
   evidence is 409.
3. `_build_grounded_prompt` passes the chunks as untrusted evidence with ids;
   `_call_llm_generate` runs it. An unavailable model or a timeout is 503 and
   nothing is saved. There is no stub fallback.
4. `_persist_cases` saves every candidate as a Draft (version 1). Citations are
   kept only for evidence ids the model returned that match a retrieved chunk
   (at most five per case); a candidate with none is saved without citations.
   `_map_coverage` counts a requirement as covered only through such a citation
   from a distinct candidate.

## 4. The integrity guards — why this is trustworthy

| Guard | Service | What it enforces |
|---|---|---|
| **Redaction** | `rag_redaction_service` | `redact_prompt` / `redact_chunk_text` strip sensitive content by **classification** before text reaches the model or a citation — PII redaction at the boundary, per the repo convention |
| **Faithfulness** | `rag_faithfulness_service.evaluate` | scores whether a generated case is actually supported by its cited chunks, via an Ollama judge or **RAGAS** backend (`_resolve_backend`); degrades gracefully when the backend is absent |
| **Staleness** | `rag_staleness_service` | when a source changes, `mark_cases_stale_for_source` flags the cases generated from it; `get_stale_cases` / `dismiss_stale` drive the review — generated artifacts don't silently rot when their evidence moves |
| **Review / eval** | `rag_review_service`, `rag_eval_service` | human review of generated cases and offline evaluation of the RAG pipeline's own quality |

## 5. Where it surfaces

- **Knowledge sources** are registered through the API. Test Management →
  **Knowledge** (and **AI Generate → From documents**) selects them, previews
  evidence and generates Drafts. Retrieval is used by these two routes only.
- **Faithfulness** (when `rag_faithfulness_gate` is on) and **staleness** lists
  are API routes (`/cases/needs-review`, `/cases/stale`). The UI shows a stale
  mark per citation under **Saved citations**.
- **Pausing** — listing projects on the `knowledge_rag` flag turns generation
  off for the projects left out; see
  [the operator guide](../user-guide/knowledge-base.md#pausing-generation-for-a-project).

## 6. Design invariants

- **Traceability over fluency** — a citation is stored only when the model
  names evidence that was retrieved for the request. A case without one is
  saved as a Draft, shown as "No verified citations", and does not count
  towards coverage.
- **Per-project everything** — retrieval and generated cases are
  project-scoped (tenancy, same as [SECURITY.md §3](./SECURITY.md#3-tenancy--project-scoping-as-defence-in-depth)).
- **Fail closed** — no model, no index or no evidence refuses the request (503
  or 409) and saves nothing. Logs record a stable reason, not the dependency's
  error text. The redaction and allowlist guards apply whenever the LLM tier
  *is* enabled.
- **Guarded, not assumed** — redaction, faithfulness, and staleness are
  separate services precisely so each can be tested and enforced independently.

## Related docs

- The non-RAG analysis quality mechanisms: [AI_QUALITY.md](./AI_QUALITY.md)
- Tenancy & the URL-allowlist scope note: [SECURITY.md](./SECURITY.md)
- Schema for knowledge/RAG tables: [DATABASE_SCHEMA.md](./DATABASE_SCHEMA.md) (Knowledge/RAG domain)
