# Knowledge base & test generation

TestLookup can generate test cases **from your own documents** — a requirements spec, an API doc, a runbook — instead of from a blank prompt. You register the documents as **knowledge sources**, and the AI drafts test cases grounded in them. Each draft lists the passages the model named as its evidence, so you can check a case against its source before you rely on it.

> This is part of the **optional AI stack** (ChromaDB and a language model). Turn it on with **Enable Knowledge RAG** under **Settings → AI → AI configuration** (administrators); that switch is the global switch of the `knowledge_rag` feature flag (to turn generation off for one project, see [Pausing generation for a project](#pausing-generation-for-a-project)). Generation needs a reachable language model: without one the request is refused ("test case generation provider is unavailable") and nothing is saved. On Compose, start the local-LLM profile ([GETTING_STARTED](../GETTING_STARTED.md), `make dev-llm`). `AI_OFFLINE_MODE` keeps the model and URL fetches on your own network. Internals: [architecture/KNOWLEDGE_RAG.md](../architecture/KNOWLEDGE_RAG.md).

## Registering knowledge sources

A knowledge source is a document the generator may draw on: a Jira issue or epic, a Confluence page, a document in the knowledge bucket, or an internal or external URL (`jira_issue`, `jira_epic`, `confluence_page`, `uploaded_document`, `internal_url`, `external_url`). Sources are registered through the API (`POST /api/v1/knowledge-sources?project_id=<id>`, `QA_ENGINEER` or higher). The app lists a project's sources, lets you select them and sync one again, but has no screen to add one. There is no upload route: an `uploaded_document` source names, in `canonical_url`, an object that is already in the `KNOWLEDGE_DOCS_BUCKET` bucket under `<project id>/`. Each source is **chunked and indexed** for its own project (one project's documents never surface in another's generation).

Sources track their own health:

- **Sync status** — shown beside each source in the picker (`pending`, `syncing`, `synced`, `failed`). The sync button beside it indexes the source again.
- **Sync history** — when the source was last (re)indexed (`GET /api/v1/knowledge-sources/{source_id}/sync-history`).
- **Freshness** — whether the indexed copy is current with its upstream (`GET /api/v1/knowledge-sources/{source_id}/freshness`).

URL sources of both kinds are validated against an allowlist and scheme check when they are created, on every sync and for each redirect, and are not fetched in offline mode — you can't point the indexer at arbitrary internal hosts.

## Generating test cases

In **Test cases → More → Knowledge** (or **AI Generate → From documents**). You need a specific project selected and the `QA_ENGINEER` role or higher.

1. Select sources under **Knowledge Sources** and, if you want, describe what to generate under **Generation Prompt**.
2. **Preview Evidence** shows the excerpts retrieval would use, without calling the model.
3. **Generate Test Cases** retrieves the excerpts, asks the model for cases and saves every returned case as a **Draft** with you as its author.
4. Each draft has **Citations**: the excerpts the model named as its evidence, at most five, and only excerpts that were retrieved for this request. They are shown under that case when you click its **Citations** (another case's **Citations** replaces them). A draft with none is still saved and is marked "No verified citations"; check it by hand.

**Coverage** counts a requirement as covered only when a draft carries a verified citation to it. The others are listed under **Uncovered Requirements**. A prompt with no source selected generates from the prompt alone, with no citations.

## When a request is refused

The message appears beside the form. Nothing is saved in any of these cases.

| What happened | Answer | Message |
|---|---|---|
| You are not a member of the project, or below `QA_ENGINEER` | `403` | A permission message |
| A selected source was archived, deleted or belongs to another project | `404` | "One or more selected knowledge sources are not available in this project". Select the sources again |
| The selected sources returned no usable evidence | `409` (generate) | "No usable evidence was retrieved from the selected sources". **Preview Evidence** says "No usable evidence was retrieved" instead |
| The knowledge index is unreachable or slow | `503` | "Knowledge retrieval is temporarily unavailable" or "Knowledge retrieval timed out" (`KNOWLEDGE_RETRIEVAL_TIMEOUT_SECONDS`, 30 seconds) |
| The model is unreachable or slow | `503` | "test case generation provider is unavailable" or "test case generation timed out" (**Timeout (seconds)** in the AI configuration) |
| Generation is paused for the project | `503` | "Knowledge RAG feature is not enabled. Enable it from Settings > AI Configuration." |

## Reviewing generated drafts

**Generate Test Cases** saves the drafts straight away. The panel under the form records what you decide about each one:

- **Accept draft** records that you accept the generation result. The case stays in **Draft**; follow **Open draft** to continue.
- **Reject draft** moves the case to the `rejected` status.

Neither makes a case Active. A draft becomes Active through the [authored test-case lifecycle](test-management.md#authored-test-case-lifecycle): when **Require review before Active** is on for the project, the author uses **Request review** and a different person (`QA_ENGINEER` or higher) approves; an author cannot approve their own case, except a QA lead or administrator who gives a reason. When it is off, **Make active** is enough.

In the case's details, **Saved citations** reloads the excerpts stored at generation time and marks those whose source has changed since ("Source evidence is stale. Recheck before review.").

One more signal helps you review:

- **Faithfulness** — an automatic score of whether each case is actually supported by its cited chunks (an LLM judge or the RAGAS metric, chosen under **Faithfulness evaluator** in the AI configuration). Both judge with the LLM provider configured there, and every call they make counts against the project's LLM cost cap; RAGAS makes several calls per case. RAGAS needs offline mode off and the `ragas` package, which the standard image leaves out: build the backend image with `--build-arg INSTALL_RAGAS=1` (it installs `backend/requirements-ragas.txt`) to add it. Low-faithfulness drafts are the ones to scrutinize or reject. Scoring, and the gate that holds back unfaithful drafts, run only when the `rag_faithfulness_gate` feature flag is on; it is **off** by default, in which case every draft passes unscored.

Read the cited passages as well: if they don't back the assertion, reject the draft or correct the case before you request review.

## Keeping generated cases honest over time

When a sync finds that a knowledge source's content has changed, the citations saved from it are **marked stale**, because the case might now contradict the updated document. The app shows this per citation under **Saved citations**. A project-wide list of stale cases and the action that dismisses the mark exist in the API only (`GET /api/v1/test-management/cases/stale?project_id=<id>` for project members, `POST /api/v1/test-management/cases/{case_id}/dismiss-stale` for `QA_ENGINEER` or higher).

## Pausing generation for a project

There is no separate pause switch. Generation is paused by turning the `knowledge_rag` feature flag off for the project. Only an administrator can do it, under **Settings → Feature flags** (**Edit** on `knowledge_rag`) or with `PATCH /api/v1/feature-flags/knowledge_rag`.

- **One project.** Under **Enabled projects (JSON array of UUIDs — empty = all)**, list the projects that keep generation and leave the paused project out. An empty list means every project, so removing the last id turns generation on everywhere.
- **Every project.** Turn the flag's **Global** switch off, or clear **Enable Knowledge RAG** in the AI configuration.

The change applies to new requests at once (at most about 30 seconds later). While a project is paused:

- **Generate Test Cases** and the knowledge-source list, create, sync and delete calls are refused (`503`, "Knowledge RAG feature is not enabled…"). **Preview Evidence** returns no excerpts. The **Knowledge** tab shows "Knowledge RAG is not enabled"; a tab that was already open catches up within a minute.
- A generation the server had already accepted runs to the end and saves its Drafts, citations and coverage.
- Drafts that were saved stay in the catalogue. **Saved citations** and the review lifecycle keep working, and so does **AI Generate → From a description**.

Each change is written to the settings audit log, with the reason if one was given.

## When this is worth it

- **New feature with a written spec** — generate a first pass of cases from the spec, review, and you have coverage before writing a line of test code.
- **Onboarding a suite you inherited** — point it at the existing docs to bootstrap cases.
- **Not** for areas with no authoritative document — without a good source to ground on, you're back to ungrounded generation, which this feature deliberately avoids.

## Tips

- **Review faithfulness first, then citations.** The score tells you where to look; the citations tell you whether to trust it.
- **Keep sources fresh.** A stale source generates stale cases. Sync a source again after its document changes, and watch its sync status in the picker.
- **One project's knowledge stays in that project.** If generation can't find relevant chunks, you're likely in the wrong project or the source isn't indexed yet.
