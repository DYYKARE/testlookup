# Offline model pack

A sealed TestLookup deployment uses an Ollama daemon you host for model-assisted triage. Prepare the model files on a connected host and transfer them with the rest of the release bundle before starting the isolated environment.

This guide is the **model pack**: which models TestLookup needs, what each one costs in disk and latency, how to build a transferable archive on a connected machine, how to restore it into an air-gapped install, and how to verify it actually landed.

> **Model files are not in the code bundle.** The release artifacts contain code and container images, not model weights — the default pair alone is ~5 GB, and the licences are the model publishers', not ours. Side-loading is the supported path, and it is a deliberate one-time step per environment.

## What TestLookup needs

| Purpose | Setting | Default | Why it exists |
|---|---|---|---|
| Triage LLM | `LLM_MODEL` | `qwen2.5:7b-instruct` | The ReAct agent behind Deep Investigation, run narratives, and Ask AI |
| Embeddings (only when Ollama is the embedder in use) | `EMBEDDING_MODEL` | `nomic-embed-text:v1.5` | Semantic search, the semantic analysis cache, and knowledge-base RAG — once an administrator switches them to Ollama ([below](#embeddings-the-bundled-model-and-ollama)) |
| Fast classifier (optional) | `CLASSIFIER_MODEL` | unset — reuses `LLM_MODEL` | Single-call classification ahead of the full agent |

These are the defaults in `backend/app/core/config.py` and `.env.example`; the Kubernetes base ConfigMap sets the same `LLM_MODEL`. `make dev-llm` additionally pulls `qwen2.5:14b-instruct-q5_K_M` as the larger LLM tier. Both defaults are licensed **Apache-2.0**, so they are usable commercially.

### Embeddings: the bundled model and Ollama

This pack supplies the triage LLM for the sealed Ollama profile. The **embedder** is whichever one **Settings → AI → Embedding** says is **In use**, and on every install that starts as the **bundled MiniLM**: ChromaDB's own `all-MiniLM-L6-v2` ONNX model (~80 MB), run on the CPU inside the API and the workers, not by Ollama. The configured defaults above (`EMBEDDING_PROVIDER=ollama`, `EMBEDDING_MODEL=nomic-embed-text:v1.5`) take effect only when an administrator applies them with **Re-embed now** (or changes the provider or model and saves), which re-embeds every index into new collections first ([Changing the embedder](ai-features.md#changing-the-embedder)). Until then the card reads *Configured Ollama · nomic-embed-text:v1.5 is not in use yet.*

So an air-gapped install needs, for semantic search:

- **with the bundled MiniLM (the default):** its weights on disk, because offline mode forbids ChromaDB from downloading them on first use. Copy an `onnx/` directory holding `model.onnx` (from `~/.cache/chroma/onnx_models/all-MiniLM-L6-v2/` on a connected machine that has used it once) into the directory `CHROMA_ONNX_MODEL_DIR` names, for the API and every worker. The Kubernetes base mounts the `embedder-model-cache` volume there (`/var/cache/testlookup/chroma-onnx`). Without the weights, semantic search falls back to keyword search and says so; the Ollama pack does not help.
- **with Ollama:** `nomic-embed-text:v1.5` (or the model you chose) in the pack, like the LLM. If your pack contains the LLM but not the embedding model in use, triage works and semantic search falls back to keyword.

**Pull the exact tags.** Model presence is matched on the exact name (see [Verifying it worked](#verifying-it-worked-from-testlookup)). `qwen2.5:7b` and `qwen2.5:7b-instruct` are the same weights on the Ollama registry, but a pack that only contains `qwen2.5:7b` is reported **Missing** for `LLM_MODEL=qwen2.5:7b-instruct`; likewise `nomic-embed-text` (which is `:latest`) does not satisfy `nomic-embed-text:v1.5`.

## Size, quality and licence tradeoffs

Disk figures are the Ollama download size at the default quantisation (Q4 unless the tag says otherwise); RAM is the rough working-set while generating. Latency is relative, on CPU-only hardware — a GPU changes the absolute numbers, not the ordering. TestLookup does not distribute any of these weights; check each licence against your use before you pull it.

| Model | Disk | RAM | Quality / latency tradeoff | Licence | Status |
|---|---|---|---|---|---|
| `qwen2.5:7b-instruct` | ~4.7 GB | ~8 GB | The baseline everything is tuned and evaluated against. Follows the agent's tool-calling format reliably. | Apache-2.0 | **Supported default** |
| `nomic-embed-text:v1.5` | ~275 MB | ~1 GB | 768-dim embeddings, fast enough to embed every failure inline. | Apache-2.0 | **Supported default** |
| `qwen2.5:14b-instruct-q5_K_M` | ~11 GB | ~16 GB | Noticeably better multi-step reasoning on tangled failures; roughly 2× the latency of 7b. Worth it if triage runs asynchronously and you have the RAM. What `make dev-llm` pulls as the LLM tier. | Apache-2.0 | Known-workable alternate |
| `qwen2.5:32b-instruct` | ~20 GB | ~32 GB+ | Best reasoning on offer, but per-failure latency makes inline triage impractical on CPU. Only sensible with a GPU (`make pull-llm-large`). | Apache-2.0 | Known-workable alternate |
| `qwen2.5:1.5b-instruct` | ~1 GB | ~2 GB | Fits a very small VM, at a clear cost in root-cause specificity; more likely to break the ReAct format, which surfaces as a fallback to rules. Reasonable as `CLASSIFIER_MODEL` while `LLM_MODEL` stays at 7b. | Apache-2.0 | Known-workable alternate |
| `mxbai-embed-large` | ~670 MB | ~2 GB | 1024-dim embeddings, modestly better retrieval than nomic. **Changing the embedding model invalidates existing vectors** — see the warning below. | Apache-2.0 | Known-workable alternate |
| `llama3.1:8b` | ~4.7 GB | ~8 GB | Comparable cost and quality to the 7b default; sometimes more verbose summaries. Useful if your organisation has already vetted this family. | Llama 3.1 Community License (attribution and usage terms) | Optional — review the licence first |

*Supported default* means it is what the defaults, the prompt evaluation gate, and our testing use. *Known-workable alternate* means the integration works and the behaviour is reasonable, but the prompts are not tuned for it — validate on your own failures before rolling it out.

> **Not recommended: `qwen2.5:3b` / `qwen2.5:3b-instruct`.** Unlike the other Qwen2.5 sizes, the 3B model is released under the *Qwen Research License*, which does not permit commercial use. It was TestLookup's default before the open-source release; installs that still set `LLM_MODEL=qwen2.5:3b-instruct-q5_K_M` should move to `qwen2.5:7b-instruct` (or `qwen2.5:1.5b-instruct` for a small host).

> **Changing the embedding model is not a drop-in swap.** Vectors written with one embedding model are not comparable to vectors from another. TestLookup therefore never mixes them: saving a new embedding provider or model on **Settings → AI** (or pressing **Re-embed now**) builds new collections with the new model on the AI worker, while search keeps using the current ones, and switches only when the build is done; the old collections are dropped 10 minutes later. Pull (or side-load) the new model **before** you save — a build whose model is missing fails, says so on the card, and leaves the model in use as it was. Changing `LLM_MODEL` has no such effect.

Sizing the host as a whole (CPU, RAM, disk growth) is covered in [Sizing & capacity](sizing.md).

## Building the pack (on a connected host)

Ollama has **no `save`/`load` command**. What it does have is a flat, content-addressed store on disk — a `blobs/` directory of layers plus a `manifests/` tree naming them — and that store is portable between hosts of the same Ollama major version. So the pack is simply an archive of that directory.

Do this on any internet-connected machine with Ollama installed. It does not need to be a TestLookup host.

```bash
# 1. Pull exactly the models your target will use (the default tags, both Apache-2.0).
ollama pull qwen2.5:7b-instruct
ollama pull nomic-embed-text:v1.5

# 2. Confirm what you have (these names must match LLM_MODEL / EMBEDDING_MODEL).
ollama list

# 3. Archive the model store.
#    Linux (package install):  /usr/share/ollama/.ollama/models
#    Linux/macOS (user install): ~/.ollama/models
#    Docker container:          /root/.ollama/models
MODELS_DIR=~/.ollama/models
tar -C "$MODELS_DIR" -czf testlookup-model-pack.tar.gz blobs manifests

# 4. Checksum it — this is what makes the transfer auditable.
sha256sum testlookup-model-pack.tar.gz > testlookup-model-pack.tar.gz.sha256

# Optional but recommended: record per-model provenance alongside the pack.
ollama list > testlookup-model-pack.manifest.txt
sha256sum testlookup-model-pack.manifest.txt >> testlookup-model-pack.tar.gz.sha256
```

If the connected machine runs Ollama in Docker, pull inside the container and archive from there. `-T` matters — without it Docker allocates a TTY and corrupts the binary stream:

```bash
docker exec -i <container> ollama pull qwen2.5:7b-instruct
docker exec -i <container> ollama pull nomic-embed-text:v1.5
docker exec -i <container> tar -C /root/.ollama/models -czf - blobs manifests > testlookup-model-pack.tar.gz
sha256sum testlookup-model-pack.tar.gz > testlookup-model-pack.tar.gz.sha256
```

Carry **both** files (archive + `.sha256`) across the air gap on your approved transfer medium.

## Verifying the transfer

Before restoring anything, on the target host:

```bash
sha256sum -c testlookup-model-pack.tar.gz.sha256
# testlookup-model-pack.tar.gz: OK
```

On Windows: `certutil -hashfile testlookup-model-pack.tar.gz SHA256` and compare by eye.

A failed checksum means a truncated or altered transfer — do not restore it. A half-written blob does not produce a clean error at run time; it produces a model that loads and then fails mid-generation, which reads like an application bug.

## Restoring into the target

The archive expands into the Ollama data volume. The path depends on how Ollama is deployed.

### Docker Compose

The Compose stack mounts the named volume `ollama_models` at **`/root/.ollama`** in the `ollama` service. Stage and verify the Ollama image before closing egress, then start the staged image with `docker compose --profile local-llm up -d --pull never ollama`. Ollama reads its model store from `/root/.ollama/models`.

```bash
# Copy the pack in and expand it into the model store.
docker compose cp testlookup-model-pack.tar.gz ollama:/tmp/pack.tar.gz
docker compose exec -T ollama mkdir -p /root/.ollama/models
docker compose exec -T ollama tar -C /root/.ollama/models -xzf /tmp/pack.tar.gz
docker compose exec -T ollama rm /tmp/pack.tar.gz

# Ollama re-reads the store on start; restart to be certain it is picked up.
docker compose restart ollama
docker compose exec -T ollama ollama list
```

Because the data lives in the `ollama_models` volume, it survives `docker compose down` — but **not** `docker compose down -v`, which deletes the volume and the pack with it.

### Kubernetes (K3s / OpenShift)

The `testlookup-ollama` deployment mounts the PVC **`ollama-models-pvc`** at `/root/.ollama`, so the model store lives at **`/root/.ollama/models`** inside the pod.

```bash
NS=testlookup
POD=$(kubectl -n $NS get pod -l app=testlookup-ollama -o name | head -1)

kubectl -n $NS cp testlookup-model-pack.tar.gz ${POD#pod/}:/tmp/pack.tar.gz
kubectl -n $NS exec $POD -- tar -C /root/.ollama/models -xzf /tmp/pack.tar.gz
kubectl -n $NS exec $POD -- rm /tmp/pack.tar.gz
kubectl -n $NS exec $POD -- ollama list
```

Because the PVC survives pod restarts, this is a **one-time step per environment**, not per deploy. If the PVC is ever recreated, the pack must be restored again.

Notes that save time:

- Expand **into** `models/`, not over it. The archive contains `blobs/` and `manifests/`; extracting at the wrong level produces `models/models/blobs`, and Ollama then reports no models with no error.
- Ownership matters on package installs: if Ollama runs as the `ollama` user, `chown -R ollama:ollama /usr/share/ollama/.ollama/models` after extracting.
- Restoring is additive. Models already present are untouched; blobs are content-addressed, so re-restoring the same pack is a no-op.

## Verifying it worked, from TestLookup

`ollama list` proves the daemon has the files. It does not prove TestLookup agrees — the configured model name has to match, and the backend has to be able to reach the daemon. Check the application's own view:

**In the UI:** **Settings → AI Configuration → Model Availability & Fallback Chain**. It shows, live:

- whether Ollama is **reachable**, and at which URL;
- each required model — the LLM, the classifier when configured, and an Ollama embedding model while it is the one in use (**in use**) or a re-embed is building toward it (a configured model that is not applied yet is not required) — as **Installed** or **Missing**, with the exact remedy command for your runtime when one is missing;
- the **fallback chain** (ML → LLM → Rules) with each tier marked available or unavailable *and the reason*, plus which tier is currently **Active**.

**Via the API** (QA Lead or higher):

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  http://localhost:8000/api/v1/settings/ai/model-status | jq
```

Read the two failure states as distinct problems — the page keeps them apart on purpose:

| What you see | What it means | What to do |
|---|---|---|
| `ollama_reachable: false` | Connectivity. The backend cannot reach `OLLAMA_BASE_URL` at all. Says nothing about your models. | Check the Ollama service/pod is up and the URL is right. Pulling or restoring won't help yet. |
| `ollama_reachable: true`, a required model `present: false` | The daemon is fine; the pack didn't land, or the name doesn't match. | Compare `ollama list` against `LLM_MODEL` / `EMBEDDING_MODEL` — exact tag, including `:7b-instruct` / `:v1.5`. Re-extract if a blob is missing. |
| LLM tier unavailable, rules available | Triage still runs, on the rules engine. Results are shallower, not absent. | Fix the above; no data is lost in the meantime. |

Model presence is matched on the **exact** Ollama name, treating a missing tag as `:latest`. `qwen2.5:14b` does **not** satisfy `LLM_MODEL=qwen2.5:7b-instruct` — a same-family, different-size tag is reported as missing, because at run time the agent asks for the configured name and gets nothing. The same rule makes `nomic-embed-text` (that is, `nomic-embed-text:latest`) a miss for the default `EMBEDDING_MODEL=nomic-embed-text:v1.5`, even though the registry serves the same weights under both names: pull the tag your settings name.

## How this relates to `AI_OFFLINE_MODE`

Keep `AI_OFFLINE_MODE=true` on the API and workers, with `LLM_PROVIDER=ollama` and the approved in-network `OLLAMA_BASE_URL`. The switch disables hosted AI providers and outbound knowledge sync. The sealed network profile independently restricts which destinations services can reach. The application may still use approved platform dependencies, including its configured object store.

Use **Model Availability & Fallback Chain** to distinguish model readiness from core service readiness. `/health/ready` checks PostgreSQL, MongoDB, and Redis. `/health/details` can report a reachable Ollama while a required model is missing, and skips the Ollama check when offline mode is off. The model status endpoint evaluates the configured provider and exact model name.

## Verify a sealed pilot

Run these checks in an isolated disposable deployment. Record the candidate and previous release identities, image digests, Ollama runtime and exact model names, active embedder, verified pack and embedding checksums, and approval for the assets' licences. Include the destination policy and the expected API and worker dependencies.

| Boundary | Expected result | Evidence |
|---|---|---|
| Model-assisted analysis | When the required local model is available, only the approved inference endpoint receives the request. Restored model tags match the configured names exactly. | Model status plus an analysis through the API and one through the worker. Check permitted destinations and hosted provider fixture request counters. |
| Model or embedder unavailable | Ollama failure reports `unreachable`, and an absent required tag on a reachable daemon reports `model_missing`. Triage uses an available fallback tier. Semantic searches with keyword fallback still return keyword results. | Model status, the operation's result, and a fresh read of the saved outcome where the workflow persists one. Check no generated result was written when generation was unavailable. |
| Knowledge connector connection test | `POST /api/v1/knowledge-sources/connectors/test` requires at least QA Engineer and Knowledge RAG enabled for at least one project. Jira and Confluence return `offline_mode` before binding credentials. URL connector tests report that fetches are disabled in offline mode. | Response reason or detail, network observation and zero external fixture requests from the connection-test path. |
| Uploaded document connection test | Tests the configured platform storage. For S3-compatible storage the runtime needs access to list `KNOWLEDGE_DOCS_BUCKET`. The probe reads a single list page with at most one key. Local storage checks its configured directory, including a new install that creates the bucket on first upload. | A successful test and a metadata-only request in the S3 fixture. The response reports `storage_unavailable` for a failed probe or `storage_timeout` at the deadline. |
| Knowledge sync worker | Jira, Confluence and both URL types skip with `offline_mode` before fetching or changing the source state. An uploaded document can still sync from a key under its own project in platform storage. | Worker fixture counters, a fresh source read and its sync history. Run a successful upload and sync, then fail an uploaded-document read and verify a failed sync event with the stable message `Failed to download document from storage`. |
| Storage probe or read stalls | The probe and the uploaded-document read use `KNOWLEDGE_SYNC_TIMEOUT_SECONDS` per attempt, 60 seconds by default. A worker can retry a transient read failure. A timed-out read records `Knowledge document storage read timed out`. No raw content or new chunks are written by that failed attempt. | Measure each attempt. Compare the source and sync event before and after failure, and verify the known storage-error marker is absent from the response, stored error and application logs. Include the configured trace exporter and diagnostic export in the deployment check. |

Stage all required assets before starting the sealed test. Check that the clean start, the supported actions, and the upgrade run with downloads disabled and preserve the selected offline and review settings. A passing application fixture checks its designated boundary. Record network observations from the sealed deployment for the candidate decision.

For a pilot candidate, record these results in the operator's offline boundary record (`evidence_kind: "operator_offline_boundary"`). Its three outcomes, `allowed_storage_succeeded`, `denied_provider_contact_absent` and `sanitized_degraded_outcome_observed`, are each `true` only after that result was observed on this profile. The record format and the checker that reads it are in [Prepare the pilot evidence packet](../e2e-runner/README.md#prepare-the-pilot-evidence-packet).

## Automating it

Deployment scripts pull the default models (`qwen2.5:7b-instruct` and `nomic-embed-text:v1.5`) when the host has egress — `k3ssetup/deploy-k3s.sh` (skippable with `--skip-models`) and `openshiftsetup/deploy-openshift-artifactory.sh` when `PULL_OLLAMA_MODELS=true` (list in `OLLAMA_MODELS`), which warns `Could not pull <model> (air-gapped Ollama?)` and carries on. **That warning is the signal to run this procedure.** The deploy is not broken; it simply couldn't fetch weights, and the install will run on rules until a pack is restored.

If you image environments repeatedly, keep the pack and its `.sha256` in your artifact repository next to the release bundle, and make restoring it a step in the environment build — the same way you'd stage base container images.

## Related

- [AI features](ai-features.md) — what each analysis tier actually does
- [Administration & settings](administration.md) — the AI Configuration page in context
- [Sizing & capacity](sizing.md) — RAM/CPU/disk planning per profile
- [Troubleshooting & FAQ](troubleshooting.md) — symptom-first index
