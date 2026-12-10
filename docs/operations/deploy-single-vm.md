# Deploy on a single VM

[Documentation home](../README.md) · [Deployment guide](deployment.md) · [Compose guide](deploy-compose.md)

This page runs the published release stack on one Linux VM with Docker Compose. The commands use Google Compute Engine, but any Linux VM with Docker works after the VM exists.

The production path does not clone or build a branch. It authenticates an immutable release with the repository's trusted bootstrap, validates the signed schema-v2 release manifest, and starts this exact merge order:

```text
docker-compose.release.yml
docker-compose.gcp-vm.yml
docker-compose.images.yml  # generated from the authenticated manifest; always last
```

The bootstrap selects only releases carrying the authenticated GCP capability, override, checksums and schema-v2 manifest. The installer then stops before replacing an existing install if provenance is missing, a deployment file fails its signed checksum, the incomplete merge is still runnable, a source build survives, or any service in any profile resolves to an image without `@sha256`.

## What the GCP override changes

| Area | Behavior |
|---|---|
| Images | Resets every inherited image and source-build definition, making the GCP merge invalid until the final `docker-compose.images.yml` supplies every application and infrastructure digest |
| Routing | Publishes the frontend's nginx listener on host port 80; backend, MCP, datastores and object storage remain loopback-only |
| Workers | Keeps `worker`, `worker-children` and `beat` together in the required `async` profile; the installer enables it automatically in GCP mode |
| Optional profiles | Supports release `demo` and `local-llm` profiles; the former GCP name `ai` remains an alias for `local-llm` |
| Persistence | Keeps the release stack's `postgres_data`, `mongo_data`, `redis_data`, `minio_data`, Chroma and Ollama volumes |
| Private application registry | `TESTLOOKUP_IMAGE` can point application images at a private mirror while retaining the authenticated digest; infrastructure images remain at their signed source identities |

Uploads are processed by the Celery workers. Do not remove the `async` profile from later Compose commands.

## Sizing

Use at least the small profile from the [sizing guide](../../user-guide/sizing.md): 4 vCPU, 8 GB RAM and a 100 GB SSD for a year of retention at up to 50k results a day. The local-model profile adds about 4 vCPU and 8 GB RAM; a GPU makes it practical. On Compute Engine, `e2-standard-4` (4 vCPU, 16 GB) covers both.

## Step 1: create the VM

From Cloud Shell or a workstation with `gcloud`:

```bash
gcloud services enable compute.googleapis.com
gcloud compute addresses create testlookup-ip --region=us-central1
gcloud compute instances create testlookup-vm \
  --zone=us-central1-a \
  --machine-type=e2-standard-4 \
  --image-family=debian-12 --image-project=debian-cloud \
  --boot-disk-type=pd-balanced --boot-disk-size=100GB \
  --address=testlookup-ip \
  --tags=testlookup-web
gcloud compute firewall-rules create testlookup-allow-web \
  --allow=tcp:22,tcp:80,tcp:443 \
  --target-tags=testlookup-web
```

The reserved address keeps the external IP stable. Open only 22, 80 and 443: the API (8000), MCP server (8002), object store (9000), PostgreSQL (5433), MongoDB and Valkey stay unreachable from outside. Restrict `--source-ranges` to your network if you can.

## Step 2: install an authenticated release

Connect to the VM:

```bash
gcloud compute ssh testlookup-vm --zone=us-central1-a
```

Install Docker Engine and the Compose plugin 2.24.4 or newer from [Docker's Debian instructions](https://docs.docker.com/engine/install/debian/). Install a current [GitHub CLI](https://cli.github.com/), then authenticate with `gh auth login` or set `GH_TOKEN` with Contents and Attestations read access to `test-intelligence/testlookup`.

Fetch the immutable bootstrap by its computed Git blob ID. In GCP mode it rejects older installers, selects only a release with the signed `testlookup-gcp-vm-v1` capability and GCP artifacts, verifies and stages those assets, then authenticates the installer from `offline-bundle.yml` on `main`. The bootstrap forces `TL_NO_UP=1`; no selected installer can start containers before the complete staged merge passes the installer checks and you configure the public URL.

```bash
(installer="$(gh api --hostname github.com -H 'Accept: application/vnd.github.raw+json' repos/test-intelligence/testlookup/git/blobs/d7bc661d3b22a6628cf1d8b008521cacede88261)" && TL_GCP_VM=1 TL_NO_UP=1 bash -c "$installer") &&
  cd testlookup
```

To install a particular release, export `TL_INSTALLER_VERSION=vX.Y.Z` first. GCP mode rejects `TL_REF=main`, branch names, commits and other untagged inputs even when explicitly selected.

### Private Artifact Registry mirror

If policy requires the application images in Artifact Registry, first copy each published application manifest without changing its bytes, authenticate Docker to the registry, and set the application namespace before invoking the bootstrap:

```bash
gcloud auth configure-docker us-central1-docker.pkg.dev
export TESTLOOKUP_IMAGE=us-central1-docker.pkg.dev/PROJECT/REPOSITORY/testlookup
```

The installer writes that namespace with the signed backend, frontend and MCP digests into `docker-compose.images.yml`. A missing or differently copied digest fails at pull time; the installer never falls back to a tag. Re-export the same namespace for every upgrade. The signed third-party images are not repointed by this option.

## Step 3: configure `.env`

The installer generated `.env` with random production secrets and mode `0600`. Keep those values in your secrets store; losing `APP_SECRET_KEY` makes stored integration credentials unreadable. Edit these deployment values:

```bash
CORS_ORIGINS=https://testlookup.example.com
PUBLIC_BASE_URL=https://testlookup.example.com
FRONTEND_PUBLISH_ADDR=0.0.0.0

# Keep the authenticated files and required workers in every command.
COMPOSE_FILE=docker-compose.release.yml:docker-compose.gcp-vm.yml:docker-compose.images.yml
COMPOSE_PROFILES=async
```

For initial HTTP-only setup, use `http://<VM external IP>` for `CORS_ORIGINS` and `PUBLIC_BASE_URL`, then switch both to the final HTTPS URL before real users or credentials reach the VM. `TRUSTED_PROXY_IPS` defaults to the pinned Compose bridge range; never set it to `*`.

### Choose how analysis runs

The release default uses configured rules and ML behavior without starting local model containers. For Ollama and ChromaDB on this VM, set:

```bash
LLM_PROVIDER=ollama
LLM_MODEL=qwen2.5:7b-instruct
EMBEDDING_PROVIDER=ollama
EMBEDDING_MODEL=nomic-embed-text:v1.5
AI_OFFLINE_MODE=true
COMPOSE_PROFILES=async,local-llm
```

After the stack starts, pull model data into the persistent Ollama volume:

```bash
docker compose exec ollama ollama pull qwen2.5:7b-instruct
docker compose exec ollama ollama pull nomic-embed-text:v1.5
```

To use a hosted provider, leave `local-llm` out, set `AI_OFFLINE_MODE=false`, choose `LLM_PROVIDER` and `LLM_MODEL`, and add the matching provider key. Test failure details are then sent to that provider.

For demo projects, add `demo` to the comma-separated `COMPOSE_PROFILES`. Multiple optional profiles may be combined, for example `async,demo,local-llm`. Every profile's image is already covered by the generated digest override even when that profile is not started.

## Step 4: start and verify the stack

The `.env` settings above make plain Compose commands include all three files and the workers. Keep this block as one shell session: `set -euo pipefail` prevents pull or startup after any artifact, build, or digest check fails.

```bash
set -euo pipefail
test -s docker-compose.gcp-vm.yml
test -s docker-compose.images.yml
rendered="$(docker compose --profile "*" config)"
if grep -q '^[[:space:]]*build:' <<< "$rendered"; then
  echo "A source build survived the authenticated GCP merge" >&2
  exit 1
fi
docker compose --profile "*" config --images | awk '
  NF {
    count += 1
    if (!match($0, /@sha256:[0-9a-f]+$/) || RLENGTH != 72) bad = 1
  }
  END { if (count == 0 || bad) exit 1 }
'
docker compose pull
docker compose up -d --no-build
docker compose ps
docker compose config --images
```

Every line from `docker compose config --images` must end in `@sha256:<64 lowercase hexadecimal characters>`. Omitting `docker-compose.images.yml` now makes the Compose model invalid rather than restoring release tags. If either GCP file is absent, rerun the authenticated bootstrap; do not copy one from a branch or an older source checkout.

Check readiness from the VM:

```bash
curl -s http://localhost:8000/health/ready
```

The first start applies migrations and creates the `admin` account on a new database. Its generated password is stored in `.env` as `INITIAL_ADMIN_PASSWORD`; the installer never prints the value. Sign in, change the password, then remove that line from `.env`.

For the API reference and MCP server, tunnel from your workstation instead of opening their ports:

```bash
gcloud compute ssh testlookup-vm --zone=us-central1-a -- -N -L 8000:127.0.0.1:8000 -L 8002:127.0.0.1:8002
```

Browse [localhost:8000/api-docs](http://localhost:8000/api-docs), and point MCP clients at `http://127.0.0.1:8002/sse` with their own `Authorization: Bearer <access token>` header. Client configuration: [`mcp/README.md`](../../mcp/README.md).

## Step 5: add TLS

Before real users or credentials reach the VM, terminate HTTPS in front of port 80 with a same-host reverse proxy or a Google Cloud load balancer. Set `CORS_ORIGINS` and `PUBLIC_BASE_URL` to the HTTPS address, then recreate the affected services with `docker compose up -d --no-build`. If the proxy connects from outside the Compose network, include only its address or CIDR in `TRUSTED_PROXY_IPS`.

## Upgrades

Back up PostgreSQL, MongoDB and object storage together before an upgrade. Then rerun the same authenticated bootstrap against the existing directory; the installer reuses `.env`, authenticates the new release files and manifest in a private staging directory, regenerates the complete digest override, and validates the merged Compose configuration before replacing containers.

For an existing source deployment, schedule a maintenance window and keep the install directory and its `.env`. After backing up and before staging the release, run `docker compose --profile "*" down` with the existing source configuration to remove the old containers, including Flower. Omitting `--volumes` preserves the data. Run the bootstrap from the parent with `TL_DIR` naming the existing directory, then update `COMPOSE_FILE` and `COMPOSE_PROFILES` as described in [Step 3](#step-3-configure-env). Both Compose roots declare project `testlookup` and use the same PostgreSQL, MongoDB, Valkey, object-store, Chroma and Ollama volume names.

```bash
set -euo pipefail
cd ..
export TL_INSTALLER_VERSION=vX.Y.Z
# Re-export TESTLOOKUP_IMAGE here when using an application-image mirror.
(installer="$(gh api --hostname github.com -H 'Accept: application/vnd.github.raw+json' repos/test-intelligence/testlookup/git/blobs/d7bc661d3b22a6628cf1d8b008521cacede88261)" && TL_GCP_VM=1 TL_DIR=testlookup TL_NO_UP=1 bash -c "$installer")
cd testlookup
```

After staging succeeds and `.env` selects the authenticated merge, use [Step 4](#step-4-start-and-verify-the-stack) to verify and start the release.

Do not use `git pull`, rebuild an existing checkout, set `IMAGE_TAG`, or edit generated image references during an upgrade. Keep the previous `docker-compose.images.yml` and backup until readiness and one ingest-to-report flow succeed.

## Operating the VM

| Task | Command |
|---|---|
| Logs | `docker compose logs -f backend worker worker-children beat` |
| Migration status | `docker compose exec backend alembic current` |
| Stop / start | `docker compose stop` / `docker compose up -d --no-build` |
| Release identity | `docker compose config --images` and `/health/version` |

Containers use `restart: unless-stopped`, so they return after a VM reboot. Data lives in named Docker volumes; `docker compose down -v` irreversibly deletes it. See the [Compose administration guidance](deploy-compose.md#backups-restore-and-upgrades) for coordinated backups and restores.

## Cloud Run templates

`infra/cloudrun/` contains starting points for running the API, UI and MCP server on Cloud Run with managed data services. They are reference templates and are not exercised in CI.

| File | Purpose |
|---|---|
| `cloudbuild.backend.yaml`, `cloudbuild.frontend.yaml` | Build the production images into Artifact Registry (`${_REGION}-docker.pkg.dev/${_PROJECT_ID}/${_REPO}/...:latest`); the frontend takes `_VITE_API_BASE_URL` |
| `cloudbuild.mcp.yaml` | Builds the MCP image tagged with `$COMMIT_SHA` and `latest` (Cloud Build fills `$COMMIT_SHA` for trigger-based builds) |
| `backend.env.example` | Backend settings: `DATABASE_URL` in Cloud SQL Unix-socket form (`?host=/cloudsql/PROJECT:REGION:INSTANCE`), `MONGO_URI`, broker URLs, S3-compatible endpoint and keys, model provider |
| `frontend.env.example` | Build-time `VITE_API_BASE_URL` and app name/version |
| `mcp.env.example` | `TESTLOOKUP_API_URL`, `TESTLOOKUP_MCP_ALLOWED_HOSTS` (the exact public host) and timeouts; no user credential is stored |

What you provide: Cloud SQL for PostgreSQL, a MongoDB service, a Valkey/Redis service that meets the [durability requirements](deploy-openshift.md#external-valkey-or-redis-requirements), and an S3-compatible object store. Things to know before you start:

- The templates cover the API, UI and MCP only. Celery workers and the beat scheduler are long-running consumers; run them where they stay up (this VM with only the `async` profile pointed at the same datastores, or a Kubernetes cluster). Without workers, uploads are accepted and never processed.
- The backend listens on 8000, the MCP server on 8002 and the frontend on 80; deploy each Cloud Run service with the matching `--port`.
- `backend.env.example` sets `APP_ENV=production` but has no `WEBHOOK_SECRET`; add one, or the backend refuses to start. The example's AI settings use hosted providers; set `AI_OFFLINE_MODE=true` and a private model endpoint if data must stay in your project.
- The frontend's nginx proxies to `BACKEND_UPSTREAM` (default `backend:8000`), which does not resolve on Cloud Run; set it to a resolvable `host:port`, and set `VITE_API_BASE_URL` to the backend's URL so browsers call the API directly (add the frontend URL to the backend's `CORS_ORIGINS`).
- MCP on Cloud Run: keep IAM enabled. Clients send the Cloud Run identity token in `X-Serverless-Authorization` and their own TestLookup access token in `Authorization`.
- Known issue: `cloudbuild.backend.yaml` and `cloudbuild.frontend.yaml` pass the repository root (`.`) as the build context, but the Dockerfiles expect `backend/` and `frontend/`. Change the final argument to `backend` or `frontend` before running them.
