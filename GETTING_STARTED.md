# Getting started with TestLookup

This walkthrough takes you from nothing to your own test results in TestLookup on one machine, with demo projects so the first dashboard is not empty. It uses the same two options as the README and the website's [quick start](https://testlookup.app/docs/next/quickstart/). To run TestLookup for a team afterwards, pick a mode in the [deployment guide](docs/operations/deployment.md).

## 1. Check the prerequisites

- Docker Engine or Docker Desktop with Compose v2 (`docker compose version`), and Bash. On Windows, run every command from Git Bash or WSL.
- About 8 GB of free memory for the core services; local models need more ([sizing](user-guide/sizing.md)).
- Free ports 3000, 8000, 8002, 5433, 6379, 9000 and 27017. The Compose services use fixed container names, so only one copy of TestLookup runs on a machine; see [local development](docs/operations/development.md) if another checkout already runs one.
- Option A also needs `curl` or `wget` and a current [GitHub CLI](https://cli.github.com/) with `gh release verify-asset` and `gh attestation verify` to authenticate the release manifest and images. Ubuntu 24.04's stock `gh` 2.45 is too old. Option B also needs Git and GNU Make, and its sample-upload step runs `curl` and `python3` on your machine.

## 2. Start TestLookup

Choose one option, not both.

**Option A: authenticated release install (recommended for evaluation).** It requires a [GitHub CLI](https://cli.github.com/) version that provides `gh api`, `gh release download`, `gh release verify-asset`, and `gh attestation verify`; authenticate with `gh auth login` or set `GH_TOKEN` (a fine-grained token needs Contents and Attestations read access). It verifies the versioned installer before running it, uses the published images, builds nothing, and adds the demo projects:

```bash
(installer="$(gh api --hostname github.com -H 'Accept: application/vnd.github.raw+json' repos/test-intelligence/testlookup/git/blobs/0eabaab2f9d837cfdbfe9e994a178df0e9bbab94)" && TL_PROFILE=demo bash -c "$installer")
```

The bootstrap skips mutable or asset-less releases, pins the installer and deployment files to the same eligible release, and fails rather than falling back when an explicit tag is ineligible. The installer downloads `docker-compose.release.yml` into `./testlookup`, authenticates the release's exact application-image digests, writes a production-mode `.env` with random secrets, and starts the images with `docker-compose.images.yml` layered on top. The images are about 1 GB to download (0.95 GB for linux/amd64, measured on 11 November 2026); on a 100 Mbit/s connection, expect about 5 minutes until the dashboard answers. The demo projects (three projects with history) load in the background after the database is ready: `docker compose -f docker-compose.release.yml -f docker-compose.images.yml logs -f seed-init`, run from `./testlookup`, shows progress. If no eligible release is available, use Option B. For a specific version or an install without demo data, see the [Compose guide](docs/operations/deploy-compose.md#release-images-without-a-clone).

**Option B: build from a clone (development).**

```bash
git clone https://github.com/test-intelligence/testlookup.git
cd testlookup
make quickstart
```

`make quickstart`:

1. creates `.env` from `.env.example` with random local secrets in development mode (an existing `.env` is kept);
2. builds and starts PostgreSQL, MongoDB, Valkey, the S3-compatible store, the backend, workers, scheduler, frontend and MCP server;
3. waits until `http://localhost:8000/health/ready` answers, while the seeder loads three demo projects with history;
4. uploads the sample JUnit reports from `samples/junit/`.

It builds every image from source, so allow 10 minutes or more the first time (CI's own build of the three app images takes about 9 minutes). To include local models (Ollama and ChromaDB) use `make dev-llm`, which also pulls the pinned models; to start without the demo uploads use `make dev`.

## 3. Sign in and look around

Open [localhost:3000](http://localhost:3000).

| You started with | Sign in |
|---|---|
| Option A | User `admin` and the password in `testlookup/.env` as `INITIAL_ADMIN_PASSWORD` (`grep '^INITIAL_ADMIN_PASSWORD=' testlookup/.env`; the installer does not print it). You choose a new password at the first sign-in. |
| Option B | The login page shows **Quick Login** buttons, because the clone runs in development mode. Choose **Admin**; no password is needed. Production builds never show these buttons. |

Pick a demo project in the project selector in the header.

Worth a look first:

- **Overview**: pass rate, new failures, flaky tests and the latest verdict for the selected project.
- **Runs**: every imported run; open one to see its results, AI verdict and risk score.
- **Failures**: failing tests grouped by error signature and classified by kind.
- **Release gate**: the GO / CONDITIONAL_GO / NO_GO recommendation and why.
- **Ask AI**: questions about a run or project, answered from its stored evidence (needs a model; see step 5).

The in-app guide at [localhost:3000/docs](http://localhost:3000/docs) explains every page. The API reference is at [localhost:3000/api-docs](http://localhost:3000/api-docs).

## 4. Import your own report

Any of these formats work: JUnit XML, TestNG, NUnit, xUnit.net, TRX, pytest, Robot Framework, Cucumber, Allure, Cypress and Playwright. `format=auto` detects the format from the content. Limits and format details: [ingestion guide](docs/pipelines/ingestion.md).

**From the UI.** On **Runs**, choose **Upload**, pick the project, the file and a build label. If there is no Upload button, an admin can turn on the `manual_upload` feature flag under **Settings → Feature flags**.

**From the CLI.** The CLI is not on PyPI. A deployment serves its wheel: the Overview's getting-started guide shows
the exact command, and `GET /api/v1/sdk/cli/info` returns the file name and its `download_url`. Or install it from a clone of this repository:

```bash
pip install "http://<your-deployment>/api/v1/sdk/cli/<filename from /api/v1/sdk/cli/info>"
# or, from a clone:
pip install -e cli/
export TESTLOOKUP_URL=http://localhost:8000
export TESTLOOKUP_API_KEY=qai_your_api_key_here   # Settings › Account › My API keys
testlookup projects list
testlookup upload file results.xml -p <project-id> -b <build>
```

**From CI with curl.** The file-ingest endpoint is `POST /api/v1/ingest/file`, a multipart form with `file`, `project_id`, `build_number` and `format`, authenticated with a project API key:

```bash
curl -sS --fail-with-body -X POST http://localhost:8000/api/v1/ingest/file \
  -H "X-API-Key: $TL_API_KEY" \
  -F file=@results.xml -F project_id=<project-id> -F build_number=<build> -F format=auto
```

The empty dashboard of a new project shows the same commands with its project ID filled in. HTTP 202 means the upload was accepted and queued, not finished: the response carries a `task_id`, and `GET /api/v1/ingest/uploads/{task_id}` reports parsing progress. The run appears under **Runs** when the workers have stored it. For JSON batches, live streaming from test SDKs and authentication options, see the [API guide](docs/api/README.md) and the [CLI, SDK and MCP guide](user-guide/cli-sdk-mcp.md).

## 5. Optional: local models

```bash
make dev-llm
```

This starts Ollama and ChromaDB and pulls the Makefile's pinned chat and embedding models. Analysis falls back to the ML and rules engines whenever no model is available, so everything in steps 3 and 4 works without it. `AI_OFFLINE_MODE=true` (the default) keeps hosted model providers blocked; [AI features](user-guide/ai-features.md) explains the options.

## 6. Check health and stop

```bash
make smoke                                    # PASS/FAIL for the API, frontend and demo data
docker compose ps
docker compose logs --tail=100 backend worker beat
make stop                                     # stops everything; data is kept
```

These commands are for Option B. With Option A, run `docker compose -f docker-compose.release.yml -f docker-compose.images.yml ps`, `... logs` and `... down` from `./testlookup` instead; the `make` targets need a clone.

A green smoke check proves the services answer, not that every queue and model works; an upload that reaches a finished run is the stronger check. `make clean CONFIRM=yes` deletes all data volumes and is not a routine shutdown.

## Next steps

- Run it for a team: [deployment guide](docs/operations/deployment.md) (Compose release images, Kubernetes, OpenShift, managed clouds, air-gapped).
- Operate it: [operator guide](user-guide/README.md), [administration](user-guide/administration.md), [troubleshooting](user-guide/troubleshooting.md).
- Set retention: nothing is purged until you turn on a [retention policy](user-guide/administration.md#data-retention--purge), and [Data and privacy](DATA_AND_PRIVACY.md) lists what TestLookup stores.
- Wire up CI: [getting results in](user-guide/getting-results-in.md).
- Understand the system: [ARCHITECTURE.md](ARCHITECTURE.md).
- Contribute: [CONTRIBUTING.md](CONTRIBUTING.md).
