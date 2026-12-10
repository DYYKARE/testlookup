# Air-gapped install

Installing TestLookup on a network that cannot reach Docker Hub, GHCR, PyPI or
npm — a classified enclave, a regulated production segment, or any site where
egress is blocked by policy.

The mechanism is an **offline install bundle**: one tarball containing every
container image TestLookup redistributes, the Kubernetes manifests, the Compose
files, licence texts, checksums, and an import script. Obtain or build it on a
connected host, authenticate it after the last untrusted transfer hop, and only
then extract and import it on the other side. Nothing in the air-gapped install
path touches the internet.

One dependency is deliberately **not** in the bundle: **MongoDB** (licensed
SSPL-1.0). It is an external prerequisite that you mirror into your registry
yourself — see [§2a](#2a-not-in-the-bundle-mongodb).

```mermaid
flowchart LR
    A["Connected staging host<br/>obtain or build bundle"] --> B["Bundle + publisher provenance"]
    M["release-approved MongoDB digest<br/>copied by you (SSPL-1.0)"] --> E
    B --> C["Physical or reviewed transfer"]
    C --> V["Authenticate provenance<br/>before extraction"]
    V --> D["Air-gapped host<br/>import-bundle.sh"]
    D --> E["Local registry"]
    E --> F["Compose"]
    E --> G["Kubernetes"]
    E --> H["OpenShift"]
```

---

## 1. What you need

**On the build host** (has internet + your container engine):

| Requirement | Notes |
|---|---|
| `docker` (or `podman`) | Podman works unchanged — the scripts only use flags both implement. `DOCKER=podman` if it isn't behind a `docker` shim. |
| `skopeo`, `jq` | Required to copy MongoDB's complete release-approved index by digest without redistributing it in the bundle. |
| `bash`, `tar`, `gzip` | Git Bash is fine on Windows. |
| `sha256sum` / `shasum` / `openssl` | Required. The build **fails** rather than producing an unverifiable bundle. |
| `kubectl` or `kustomize` | Optional — used to pre-render the Kubernetes manifests. Without it the bundle contains the raw Kustomize sources instead. |
| `syft` | Optional but **strongly recommended** — this is what puts real SBOMs in the bundle. See [§7](#7-sboms-what-you-actually-get). |
| Disk | ~8 GB free (~3 GB bundle, plus the images in the engine's store). |

**On the air-gapped side:**

| Requirement | Notes |
|---|---|
| Trusted `gh` and Sigstore trust material | Required to verify an official release on the import workstation. Provision them through your managed base image or another channel independent of the bundle. An approved boundary host can perform this gate instead ([§4](#4-transfer-and-verify)). |
| `sha256sum` / `shasum` / `openssl` | Checks transfer integrity after publisher authentication. A checksum carried beside the bundle is not an identity check. |
| `docker` (or `podman`) | To `docker load` the images. |
| `skopeo`, `jq` | To import MongoDB's separately transferred multi-platform archive and verify its private-registry digest. |
| A container registry the target can pull from | Harbor, Artifactory, Nexus, the OpenShift internal registry, a plain `registry:2` — anything. Compose can also run straight off the loaded local images. |
| MongoDB 7 image in that registry | Not in the bundle — mirror it yourself ([§2a](#2a-not-in-the-bundle-mongodb)). |
| `kubectl` / `oc` | Kubernetes and OpenShift targets only. |

---

## 2. What is in the bundle

```
testlookup-offline-<version>/
├── README.md                  # a condensed copy of this procedure
├── MANIFEST.json              # images, sha256, image ids, per-image SBOM status,
│                              #   exact external prerequisite identities
├── release-manifest.json       # authenticated schema-v2 identity (official release)
├── external-images.list        # release-locked external refs (official release)
├── images.manifest.txt        # the source-of-truth manifest it was built from
├── checksums.sha256           # every other file in the bundle
├── images.list                # "<tar>\t<image ref>" — what import-bundle.sh reads
├── images/*.tar               # one `docker save` archive per image
├── sbom/*.spdx.json           # only when the build host had syft
├── compose/                   # docker-compose.release.yml + .airgap.yml + .env.example
├── k8s/testlookup-airgap.yaml # rendered manifests, placeholders intact
├── k8s/base/, k8s/components/, k8s/overlay/  # complete raw Kustomize sources
├── LICENSE, NOTICE, THIRD_PARTY_NOTICES.md   # licence texts
└── import-bundle.sh           # verify → load → retag → push → next steps
```

**Images included** (default, `core`):

| Image | Role | Licence |
|---|---|---|
| `testlookup/backend` | API + Celery workers + beat + seed job + bucket setup (all one image) | Apache-2.0 (+ Debian base layers) |
| `testlookup/frontend` | nginx serving the SPA | Apache-2.0 (+ Alpine base layers) |
| `testlookup/mcp` | MCP server (SSE) | Apache-2.0 (+ Debian base layers) |
| `postgres:16-alpine` | relational store | PostgreSQL License |
| `valkey/valkey:8.1-alpine` | Celery broker, cache, live-event streams — the `redis` service ([§8b](#8b-broker-valkey)) | BSD-3-Clause |
| `ghcr.io/versity/versitygw:v1.12.0` | S3 object store — the `minio` service ([§8](#8-object-storage-versitygw)) | Apache-2.0 |
| `busybox:1.36` | worker init containers on Kubernetes | GPL-2.0 |

`ollama/ollama` and `chromadb/chroma` are **opt-in** — add `--with-llm`. They add
roughly 4 GB and are only useful if you also transfer the model blobs
separately ([§9](#9-local-llm-in-an-air-gap)).

Every one of these comes from **`deploy/images.manifest.txt`**, the single
source of truth. Compose, the Kubernetes manifests, the OpenShift overlay and
the mirror scripts are all checked against it in CI, so the bundle cannot
silently miss an image the deployment needs. Bucket creation needs no extra
image: it is `scripts/s3_setup.py` inside the backend image.

### 2a. Not in the bundle: MongoDB

TestLookup stores documents in **MongoDB 7** (`mongo:7`). MongoDB Community Server is
licensed under the **Server Side Public License (SSPL-1.0)**, which is not an
OSI-approved licence, so the bundle does not redistribute it. In the manifest
it is the bundle class `external`; the bundle's `README.md` and `MANIFEST.json`
list its exact release digest, and `import-bundle.sh` prints the digest-preserving
commands below.

Review the SSPL against your organisation's policy. For an official release,
authenticate `release-manifest.json` against the separately provisioned trust
root before it selects any bytes. Then verify and copy the complete MongoDB
index by the release digest; `--all --preserve-digests` retains all platforms:

```bash
# connected host
set -o pipefail
if ! gh attestation verify release-manifest.json \
    --repo test-intelligence/testlookup \
    --signer-workflow test-intelligence/testlookup/.github/workflows/offline-bundle.yml \
    --source-ref refs/heads/main \
    --bundle testlookup-offline-X.Y.Z.intoto.jsonl \
    --custom-trusted-root /path/to/trusted_root.jsonl; then
  echo "MongoDB release-manifest publisher attestation failed; refusing source copy." >&2
  exit 1
fi
if ! mongo_source_ref="$(jq -er '.images.mongo.source_ref | select(startswith("mongo:7@sha256:"))' release-manifest.json)"; then
  echo "Authenticated release manifest has no MongoDB 7 digest; refusing source copy." >&2
  exit 1
fi
mongo_upstream_ref="docker.io/library/${mongo_source_ref}"
mongo_digest="${mongo_source_ref##*@}"
if ! observed_source_digest="$(skopeo inspect --raw "docker://${mongo_upstream_ref}" | sha256sum | awk '{print $1}')"; then
  echo "Could not inspect and hash the MongoDB source descriptor; refusing source copy." >&2
  exit 1
fi
if [ "$observed_source_digest" != "${mongo_digest#sha256:}" ]; then
  echo "MongoDB source descriptor does not match the authenticated release digest; refusing source copy." >&2
  exit 1
fi
if ! skopeo copy --all --preserve-digests \
    "docker://${mongo_upstream_ref}" "oci-archive:mongo-7.oci.tar:mongo"; then
  echo "Digest-preserving MongoDB source copy failed; refusing transfer." >&2
  exit 1
fi
if ! sha256sum mongo-7.oci.tar > mongo-7.oci.tar.sha256; then
  echo "Could not checksum the MongoDB transfer archive; refusing transfer." >&2
  exit 1
fi

# air-gapped host, after transfer
if ! mongo_source_ref="$(jq -er '.images.mongo.source_ref | select(startswith("mongo:7@sha256:"))' release-manifest.json)"; then
  echo "Authenticated release manifest has no MongoDB 7 digest; refusing destination copy." >&2
  exit 1
fi
mongo_digest="${mongo_source_ref##*@}"
if ! sha256sum -c mongo-7.oci.tar.sha256; then
  echo "MongoDB transfer checksum failed; refusing destination copy." >&2
  exit 1
fi
if ! skopeo copy --all --preserve-digests \
    "oci-archive:mongo-7.oci.tar:mongo" "docker://registry.internal/mongo:7"; then
  echo "Digest-preserving MongoDB destination copy failed; refusing deployment." >&2
  exit 1
fi
if ! skopeo inspect --raw "docker://registry.internal/mongo@${mongo_digest}" >/dev/null; then
  echo "Private registry does not expose the authenticated MongoDB digest; refusing deployment." >&2
  exit 1
fi
echo "Verified MongoDB destination: registry.internal/mongo@${mongo_digest}"
```

The final inspect addresses the private repository by the signed digest and
fails if that descriptor was not preserved. If your registry can reach Docker
Hub from the connected side, `openshiftsetup/mirror-images.sh` (and
`make k8s-deploy-openshift-artifactory`) performs the same authenticated,
digest-preserving copy directly.

---

## 3. Obtain or build the bundle (connected host)

### Official release

For a production install, download these four assets for the same version from
the TestLookup GitHub release:

```
testlookup-offline-X.Y.Z.tar.gz
testlookup-offline-X.Y.Z.tar.gz.sha256
testlookup-offline-X.Y.Z.intoto.jsonl
release-manifest.json
```

The `.intoto.jsonl` file is signed build provenance emitted by
`.github/workflows/offline-bundle.yml`. It covers both the tarball and
`release-manifest.json`; carry it so every host that selects or imports bytes
can authenticate both assets without network access. Do not treat the adjacent
`.sha256` file as proof of who published either file.

### Custom build

```bash
git clone https://github.com/test-intelligence/testlookup && cd testlookup

# Optional but recommended — this is what produces real SBOMs:
#   https://github.com/anchore/syft   (install it before building)

make offline-bundle
```

Output:

```
dist/testlookup-offline-0.1.0.tar.gz
dist/testlookup-offline-0.1.0.tar.gz.sha256
```

A locally built tarball is not covered by TestLookup's release attestation.
Before using one in production, sign it with your organisation's approved
artifact identity and verify that signature after the final untrusted transfer
hop against a trust root provisioned separately from the tarball. The transfer
and import steps below stay the same after that authenticity gate succeeds.

Useful flags (`make offline-bundle ARGS="…"`):

| Flag | Why |
|---|---|
| `--version 1.2.3` | Override the tag baked into the app images (defaults to the `VERSION` file). |
| `--created-at 2026-08-03T00:00:00Z` | Pin the bundle timestamp. **Pass this from your release pipeline** — otherwise the wall clock goes in and two builds of the same commit differ. |
| `--with-llm` | Add Ollama + ChromaDB. |
| `--skip-build` | Reuse app images already in the local engine. |
| `--dry-run` | Print the plan (also `make offline-bundle-plan`). |

Preview what the bundle would contain without building anything:

```bash
make offline-bundle-plan
```

The plan lists the images that will be saved and, separately, the external
prerequisites that will **not** be (`mongo:7`).

### Reproducibility

With the same commit, the same images and the same `--created-at`, the bundle
is byte-for-byte identical file by file — the assembly step contributes no
timestamps or ordering of its own (GNU `tar --sort=name` + `gzip -n`). What is
*not* reproducible is the container build itself: `pip`/`apt` resolve fresh
layers. If you need a bit-identical artifact across two runs, build the images
once and re-run with `--skip-build`.

---

## 4. Transfer and verify

Carry the tarball, checksum, release manifest, and signed provenance across. On the far side,
authenticate the official release **before extracting it or executing any file
from it**. Use a trusted GitHub CLI installation and trust material provisioned
independently of this transfer:

```bash
gh attestation verify testlookup-offline-X.Y.Z.tar.gz \
  --repo test-intelligence/testlookup \
  --signer-workflow test-intelligence/testlookup/.github/workflows/offline-bundle.yml \
  --source-ref refs/heads/main \
  --bundle testlookup-offline-X.Y.Z.intoto.jsonl \
  --custom-trusted-root /path/to/trusted_root.jsonl &&
gh attestation verify release-manifest.json \
  --repo test-intelligence/testlookup \
  --signer-workflow test-intelligence/testlookup/.github/workflows/offline-bundle.yml \
  --source-ref refs/heads/main \
  --bundle testlookup-offline-X.Y.Z.intoto.jsonl \
  --custom-trusted-root /path/to/trusted_root.jsonl &&
sha256sum -c testlookup-offline-X.Y.Z.tar.gz.sha256 &&
tar xzf testlookup-offline-X.Y.Z.tar.gz &&
cd testlookup-offline-X.Y.Z &&
./import-bundle.sh --verify-only
```

Replace `/path/to/trusted_root.jsonl` with the path to your independently
provisioned Sigstore trust root. `--bundle` supplies the local provenance,
and `--custom-trusted-root` supplies the local trust root. The remaining flags
pin the repository, signing workflow, and `main` source ref. Each command
runs only if the previous one succeeds. If attestation verification fails,
quarantine the transferred files. Continue to import only after the full
block succeeds.

The outer `.sha256` and the in-bundle `checksums.sha256` then detect accidental
or partial corruption. `--verify-only` reads the latter and stops. It **fails
closed**: a mismatch, or the absence of any sha256 tool, aborts the install. Do
not use `--skip-verify` for a production install. These checks preserve
integrity after authentication; by themselves they do not establish publisher
identity.

If enclave policy does not allow `gh` or Sigstore trust material on the import
workstation, perform the same attestation command on an organisation-controlled
boundary host **after the artifact's final untrusted transfer hop**. Record the
verified tarball's SHA-256 in a signed transfer approval delivered independently
of the removable media, release only that artifact through the controlled
handoff, and compare the import workstation's SHA-256 with the approved value
before extraction. Verification performed only before an uncontrolled courier
or media hop is not sufficient.

For a custom build, replace the GitHub attestation command with your
organisation's artifact-signature verification. Do not continue unless it
authenticates the tarball itself against the separately provisioned trust root.

---

## 5. Import

```bash
./import-bundle.sh \
    --registry registry.internal \
    --username <user> --password <pass> \
    --push
```

What happens, in order:

1. checksums verified (again — the import is the gate, not just the unpack);
2. every `images/*.tar` is `docker load`ed. **This never contacts a registry**,
   which is what makes the step work with zero egress;
3. each image is retagged into your registry;
4. with `--push`, they are pushed there;
5. the Kubernetes manifests and complete raw Kustomize fallback are written to
   the sibling `testlookup-offline-X.Y.Z.generated/` tree with your options;
6. external prerequisites are listed by their release-approved source digest,
   copied with descriptor preservation, and rendered as private digest refs;
7. the exact next commands for each target are printed with those generated paths.

The importer never writes into the authenticated bundle directory. A second run
with a different `--storage-class` or `--apps-domain` verifies the same input
checksums again and replaces only files under the generated sibling tree. Use
`--output-dir <dir>` to choose another generated root, or `--output <file>` to
choose a rendered-manifest path; both must be outside the bundle directory.

### The naming contract

`--registry` is a **base**. Images land at `<base>/<ref>`:

```
--registry registry.internal
    → registry.internal/testlookup/backend:0.1.0
    → registry.internal/postgres:16-alpine
    → registry.internal/valkey/valkey:8.1-alpine
    → registry.internal/ghcr.io/versity/versitygw:v1.12.0
    → registry.internal/mongo@sha256:…   (mirrored by you, §2a)
```

An image that comes from a registry other than Docker Hub keeps its registry
host as the first path segment (`ghcr.io/…`), so names can never collide.

A repository path is fine (`artifactory.example.com/testlookup-docker`). Do
**not** append `/testlookup` yourself — the app refs already carry it. This is
the same layout `openshiftsetup/mirror-images.sh` uses, so one mirrored
registry serves Compose, Kubernetes and OpenShift identically.

Without `--push`, the images are only retagged locally — enough for the Compose
target on the same host, not enough for a cluster.

---

## 6. Deploy

### 6a. Docker Compose

```bash
cd compose
bash scripts/gen-dev-env.sh --release  # or copy .env.example and fill it in

cat >> .env <<'ENV'
TESTLOOKUP_REGISTRY=registry.internal
TESTLOOKUP_VERSION=0.1.0
TESTLOOKUP_MONGO_IMAGE=registry.internal/mongo@sha256:<release-approved-digest>
ENV

docker compose -f docker-compose.release.yml -f docker-compose.airgap.yml up -d
```

`docker-compose.airgap.yml` is the piece that makes Compose air-gap-capable.
An optional `--with-telemetry` bundle includes configuration and redistributable images for [durable Compose monitoring](../docs/operations/durable-telemetry.md#offline-compose). Its prerequisite list pins the Grafana and Loki images operators must transfer separately.
`docker-compose.release.yml` alone names Docker Hub (postgres, mongo, valkey)
and GHCR (versitygw) with no way to redirect them; the override re-points
**every** image — app and third-party, MongoDB included — at the private
registry. MongoDB is supplied separately as the complete
`$TESTLOOKUP_MONGO_IMAGE` digest ref from `import-bundle.sh` (§2a). All three
variables are mandatory: Compose refuses to start rather than resolving a
mutable private tag or silently falling back to `docker.io`.

The one-shot `minio-setup` service runs `scripts/s3_setup.py` from the backend
image: it waits for the object store and creates every bucket the backend
writes to. It is idempotent; re-run it with
`docker compose -f docker-compose.release.yml -f docker-compose.airgap.yml run --rm minio-setup`.

`make dev` and the authenticated online `install.sh` release path are
unaffected — they never load the override.

Then confirm:

```bash
docker compose -f docker-compose.release.yml -f docker-compose.airgap.yml ps
curl -f http://localhost:8000/health/ready
```

### 6b. Kubernetes

The commands below are for a fresh install. If `mongo-data` already contains
data from an unauthenticated release, read [Existing unauthenticated datastore
volumes](#existing-unauthenticated-datastore-volumes) before creating or
changing `testlookup-secrets` or applying the rendered manifest.

```bash
kubectl create namespace testlookup

kubectl -n testlookup create secret docker-registry local-registry \
    --docker-server=registry.internal \
    --docker-username=<user> --docker-password=<pass>
kubectl -n testlookup patch serviceaccount default \
    -p '{"imagePullSecrets":[{"name":"local-registry"}]}'

# Application and datastore secrets — generate once; nothing is baked in.
app_secret="$(openssl rand -hex 32)"
jwt_secret="$(openssl rand -hex 32)"
postgres_password="$(openssl rand -base64 18 | tr -d '=/+')"
mongo_username="testlookup_root"
mongo_password="$(openssl rand -base64 18 | tr -d '=/+')"
redis_password="$(openssl rand -base64 18 | tr -d '=/+')"
minio_secret="$(openssl rand -base64 18 | tr -d '=/+')"
webhook_secret="$(openssl rand -hex 32)"
kubectl -n testlookup create secret generic testlookup-secrets \
    --from-literal=APP_SECRET_KEY="$app_secret" \
    --from-literal=JWT_SECRET_KEY="$jwt_secret" \
    --from-literal=POSTGRES_PASSWORD="$postgres_password" \
    --from-literal=DATABASE_URL="postgresql+asyncpg://testlookup_user:${postgres_password}@testlookup-postgres:5432/testlookup" \
    --from-literal=MONGO_ROOT_USERNAME="$mongo_username" \
    --from-literal=MONGO_ROOT_PASSWORD="$mongo_password" \
    --from-literal=MONGO_URI="mongodb://${mongo_username}:${mongo_password}@testlookup-mongo:27017/?authSource=admin" \
    --from-literal=REDIS_PASSWORD="$redis_password" \
    --from-literal=REDIS_URL="redis://:${redis_password}@testlookup-redis:6379/0" \
    --from-literal=CELERY_BROKER_URL="redis://:${redis_password}@testlookup-redis:6379/0" \
    --from-literal=CELERY_RESULT_BACKEND="redis://:${redis_password}@testlookup-redis:6379/1" \
    --from-literal=MINIO_ACCESS_KEY="testlookup_minio" \
    --from-literal=MINIO_SECRET_KEY="$minio_secret" \
    --from-literal=WEBHOOK_SECRET="$webhook_secret"

backend_image="<registry>/testlookup/backend:<bundle-version>"
had_backend=0
if kubectl -n testlookup get deployment testlookup-backend >/dev/null 2>&1; then
    had_backend=1
    bash ./run-k8s-migrations.sh testlookup "$backend_image"
fi
kubectl apply -f ../testlookup-offline-X.Y.Z.generated/k8s/testlookup-airgap.rendered.yaml
if [ "$had_backend" -eq 0 ]; then
    bash ./run-k8s-migrations.sh testlookup "$backend_image"
fi
kubectl -n testlookup rollout status deploy/testlookup-backend --timeout=300s

# Create the S3 buckets (idempotent; uses the pod's own MINIO_* settings).
kubectl -n testlookup exec deploy/testlookup-backend -- python /app/scripts/s3_setup.py
```

The rendered MongoDB and Valkey pods require these Secret keys and refuse to
start when they are absent or empty. Their NetworkPolicy remains defense in
depth; it is not the datastore authentication boundary.

#### Existing unauthenticated datastore volumes

Do not add MongoDB credentials to an old Secret and then apply the new manifest:
the stock image cannot create its first user after the data directory is
populated. For an install managed by
`openshiftsetup/deploy-openshift-artifactory.sh`, take a backup, leave the old
MongoDB pod running, and run the updated script with `ENABLE_MONGO_AUTH=true`.
It creates and confirms the root user before changing the Secret, and aborts
without applying the authenticated manifests if that cannot be done.

For a manual bundle install, perform the same bounded cutover before applying
the new rendered manifest. Scale down every workload admitted to MongoDB and
suspend backups, create the user through the existing pod, and only then patch
the complete MongoDB and Valkey credential sets:

```bash
kubectl -n testlookup patch cronjob testlookup-backup --type=merge \
    -p '{"spec":{"suspend":true}}'
kubectl -n testlookup scale --replicas=0 \
    deployment/testlookup-backend \
    deployment/testlookup-worker-critical \
    deployment/testlookup-worker-ingestion \
    deployment/testlookup-worker-ai \
    deployment/testlookup-worker-default \
    deployment/testlookup-worker-children \
    deployment/testlookup-beat

mongo_username="testlookup_root"
mongo_password="$(openssl rand -base64 18 | tr -d '=/+')"
redis_password="$(openssl rand -base64 18 | tr -d '=/+')"
reply="$(printf '%s\n' \
    "try { const a = db.getSiblingDB(\"admin\"); if (a.getUser(\"${mongo_username}\") === null) { a.createUser({user: \"${mongo_username}\", pwd: \"${mongo_password}\", roles: [{role: \"root\", db: \"admin\"}]}); } else { a.updateUser(\"${mongo_username}\", {pwd: \"${mongo_password}\"}); } print(\"TESTLOOKUP_ROOT_USER_READY\"); } catch (e) { print(\"TESTLOOKUP_ROOT_USER_FAILED\"); }" \
    | kubectl -n testlookup exec -i deployment/testlookup-mongo -- mongosh --quiet)"
case "$reply" in
    *TESTLOOKUP_ROOT_USER_READY*) ;;
    *) echo "MongoDB did not confirm the root user; stop before changing the Secret." >&2; exit 1 ;;
esac

b64() { printf '%s' "$1" | base64 | tr -d '\r\n'; }
mongo_uri="mongodb://${mongo_username}:${mongo_password}@testlookup-mongo:27017/?authSource=admin"
redis_url="redis://:${redis_password}@testlookup-redis:6379/0"
credentials_patch="$(mktemp)"
chmod 600 "$credentials_patch"
trap 'rm -f "$credentials_patch"' EXIT
printf '{"data":{"MONGO_ROOT_USERNAME":"%s","MONGO_ROOT_PASSWORD":"%s","MONGO_URI":"%s","REDIS_PASSWORD":"%s","REDIS_URL":"%s","CELERY_BROKER_URL":"%s","CELERY_RESULT_BACKEND":"%s"}}\n' \
    "$(b64 "$mongo_username")" "$(b64 "$mongo_password")" "$(b64 "$mongo_uri")" \
    "$(b64 "$redis_password")" "$(b64 "$redis_url")" "$(b64 "$redis_url")" \
    "$(b64 "redis://:${redis_password}@testlookup-redis:6379/1")" \
    > "$credentials_patch"
kubectl -n testlookup patch secret testlookup-secrets --type=merge \
    --patch-file "$credentials_patch"
rm -f "$credentials_patch"
trap - EXIT
```

Apply the new rendered manifest immediately, wait for MongoDB and Valkey to be
ready, and then restore the application replicas and resume `testlookup-backup`.
Until the authenticated pods are ready, do not start any workload admitted by
the datastore NetworkPolicy.

The MongoDB pod pulls `registry.internal/mongo@sha256:<release digest>`: preserve
that descriptor while mirroring it (§2a) or it stays in `ImagePullBackOff`.

Re-run `import-bundle.sh` with `--storage-class <your class>` if the rendered
file still contains `STORAGE_CLASS_PLACEHOLDER`; the script warns and lists any
placeholder it could not resolve rather than letting you apply a broken
manifest.

To customize before applying, edit the generated copy and re-render it. Its
`../base` and `../components` references are included beside the overlay:

```bash
kubectl kustomize ../testlookup-offline-X.Y.Z.generated/k8s/overlay > my-manifests.yaml
```

### 6c. OpenShift

Everything from 6b, plus:

```bash
oc adm policy add-scc-to-user anyuid -z testlookup-anyuid -n testlookup
oc adm policy add-scc-to-user nonroot-v2 -z default -n testlookup
oc adm policy add-scc-to-user nonroot-v2 -z testlookup-sa -n testlookup
# Run the Kubernetes sequence above with KCLI=oc and oc in place of kubectl.
```

The stock data-store images (postgres, mongo, valkey, versitygw, chroma) and
Ollama run as fixed UIDs and need `anyuid`; they use the `testlookup-anyuid`
service account, so the grant goes to that account and not to `default`. The
application pods run under `nonroot-v2`. On an install made before this
change, run the first command BEFORE applying the new manifests, or the data
stores are refused at admission; afterwards remove the old grant with
`oc adm policy remove-scc-from-user anyuid -z default -n testlookup`. The rendered manifests already
contain the OpenShift **Routes** (edge TLS, HTTP→HTTPS redirect). Supply the
hostnames at import time:

```bash
./import-bundle.sh --registry registry.internal --push \
    --apps-domain apps.ocp.example.com \
    --storage-class ocs-storagecluster-ceph-rbd
```

If your build host *can* reach both the internet and the cluster's registry,
the registry-to-registry path is still available without a tarball. Download
the selected release's `release-manifest.json` and `.intoto.jsonl` provenance
bundle first. The scripts authenticate the complete schema-v2 image set, copy
exact multi-platform indexes by digest (including `mongo:7`), and deploy only
the resulting private `repository@sha256` references:

```bash
make k8s-mirror-images-openshift \
  ARGS="--manifest release-manifest.json --provenance testlookup-offline-X.Y.Z.intoto.jsonl"
RELEASE_MANIFEST=release-manifest.json \
RELEASE_PROVENANCE_BUNDLE=testlookup-offline-X.Y.Z.intoto.jsonl \
  make k8s-deploy-openshift-artifactory
```

The deploy command verifies every destination digest again, even when
`ARGS=--skip-mirror`; it never rebuilds application images in release mode.

The offline bundle exists for the case that host does **not** exist.

---

## 7. SBOMs: what you actually get

`MANIFEST.json` records an SBOM status **per image**, and the bundle never
implies an SBOM exists when it does not.

| `sbom_mode` | Meaning |
|---|---|
| `syft` | Real SPDX SBOMs under `sbom/`, one per image, generated on the build host. Each image entry points at its file. |
| `unavailable` | **No SBOMs in this bundle.** Every image entry carries an explicit `"status": "unavailable"` with the reason. |

The reason `unavailable` is even possible: the published GHCR images *do* carry
BuildKit SBOM and provenance attestations (`.github/workflows/release.yml`
builds with `sbom: true`, `provenance: mode=max`), but those attestations live
in the **registry manifest list** — `docker save` copies image layers and
config, not attestations. There is no way to carry them into a tarball as-is.

So, to get SBOMs into a bundle, do one of:

- **install [syft](https://github.com/anchore/syft) on the build host** before
  running `make offline-bundle` (the supported path); or
- while still connected, export the attestation separately and hand it over
  with the bundle:

  ```bash
  docker buildx imagetools inspect \
      ghcr.io/test-intelligence/testlookup/backend:<tag> --format '{{json .SBOM}}' \
      > backend.sbom.json
  ```

The `sha256` values in `MANIFEST.json` are checksums **of the tar files** —
they verify the transfer. `image_id` is the image config digest reported by the
container engine, and `repo_digest` is the registry digest when the image was
pulled rather than built locally.

---

## 8. Object storage: versitygw

The S3 object store is **[versitygw](https://github.com/versity/versitygw)**
(`ghcr.io/versity/versitygw:v1.12.0`, Apache-2.0), a single-binary S3 gateway
run with its **posix** backend: buckets are directories and objects are plain
files on the data volume. It replaced the AGPL-3.0 MinIO fork (PGSTY Silo) and
its `mc` client.

| What | Detail |
|---|---|
| Names | Unchanged: the Compose service is still `minio`, the Kubernetes objects `testlookup-minio` / PVC `minio-data`, and every `MINIO_*` setting means "the S3 endpoint". Existing configuration keeps working. |
| Port | `9000` (S3 API). There is **no web console** — port 9001 is gone. |
| Credentials | `ROOT_ACCESS_KEY` / `ROOT_SECRET_KEY`, fed from `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY`. |
| Data location | `/data/s3` on the volume mounted at `/data` (created at start). An old MinIO/Silo data directory in `/data` is never read or modified. |
| Health | `GET /health` → 200, unauthenticated. TestLookup's own storage health check accepts this route and the legacy `/minio/health/live`. |
| Filesystem | The data volume must support **user extended attributes** (ext4, xfs, btrfs and most CSI block volumes do). On a filesystem without them (some NFS setups), set `VGW_META_SIDECAR` to an existing directory on the volume. |
| Buckets | Created by `scripts/s3_setup.py` in the backend image (Compose: the `minio-setup` service; Kubernetes: `kubectl exec … python /app/scripts/s3_setup.py`). |
| Bucket notifications | Not wired, and not needed for supported bundled-store ingestion: TestLookup's authenticated API dispatches ingestion itself. Direct CI drop folders are disabled because bundled versitygw has only the backend's root account; `DROP_FOLDER_PRINCIPAL_ISOLATION` remains false and migration 0269 defaults the `drop_folder_watcher` flag off. The `/webhooks/minio` endpoint and polling watcher remain available for an external store with per-project principals. See [Drop folder (polling watcher)](../docs/operations/integrations.md#drop-folder-polling-watcher). |

**Upgrading an install that ran MinIO/Silo:** versitygw does not read MinIO's
on-disk format. Copy the objects over the S3 API with the setup script, from a
temporary instance of the old server — see `UPGRADING.md` for the full
procedure:

```bash
export S3_COPY_FROM_ACCESS_KEY=<old access key>
export S3_COPY_FROM_SECRET_KEY=<old secret key>
python /app/scripts/s3_setup.py --copy-from-endpoint http://<old-s3-host>:9000
```

It creates the buckets, streams every object across with its content type and
metadata, and skips objects already copied, so it is safe to re-run.

### 8b. Broker: Valkey

The Celery broker, cache and live-event store is **Valkey 8.1**
(`valkey/valkey:8.1-alpine`, BSD-3-Clause), the Linux Foundation fork of Redis
7.2. It speaks the same protocol, so the `redis` service, the
`testlookup-redis` objects and every `redis://` URL and `REDIS_*` setting are
unchanged. It replaced `redis:7-alpine`, whose 7.4 releases are licensed
RSALv2/SSPLv1. Valkey cannot load the data files of Redis 7.4 or later: an
existing install drains its queues and starts Valkey on an empty volume — see
`UPGRADING.md`.

## 9. Local LLM in an air-gap

`--with-llm` bundles the Ollama and ChromaDB **images**, not the models. Model
blobs (4–14 GB each) must be transferred separately — the full procedure,
including how to verify the result from TestLookup, is the
[offline model pack](offline-model-pack.md). In short:

```bash
# connected host — the exact tags TestLookup's defaults name (both Apache-2.0)
docker run -d --name ollama-pack -v ollama_models:/root/.ollama ollama/ollama:0.40.21
docker exec ollama-pack ollama pull qwen2.5:7b-instruct
docker exec ollama-pack ollama pull nomic-embed-text:v1.5
docker rm -f ollama-pack
docker run --rm -v ollama_models:/root/.ollama -v "$PWD":/out busybox:1.36 \
    tar czf /out/ollama-models.tar.gz -C /root/.ollama .
# air-gapped host: restore that tarball into the ollama_models volume / PVC
```

Without models, TestLookup degrades exactly as designed: `ANALYSIS_MODE=auto`
falls back to the ML classifier and then the rules engine. `AI_OFFLINE_MODE`
defaults to `true`, so no outbound integration is attempted regardless.

---

## 10. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `CHECKSUM MISMATCH` on import | The bundle was corrupted or altered in transit. Re-transfer; do not install it. |
| `No sha256 tool available` | Install `coreutils` or `openssl` on the target. `--skip-verify` exists but leaves you unverified. |
| `ImagePullBackOff` / pull error for `<registry>/mongo@sha256:…` | MongoDB is not in the bundle, or its release descriptor was not preserved. Mirror and verify it (§2a). |
| `ImagePullBackOff` referencing `docker.io/...` | Something bypassed the retag. On Compose, you forgot `-f docker-compose.airgap.yml`; on Kubernetes, you applied the raw overlay instead of the rendered file. |
| `..._PLACEHOLDER` in a manifest | Re-run `import-bundle.sh` with `--storage-class` / `--apps-domain`. The placeholders deliberately do not resolve so an un-rendered apply fails loudly instead of pulling from the wrong registry. |
| Compose exits with a required-variable message | Working as designed — set `TESTLOOKUP_REGISTRY`, `TESTLOOKUP_VERSION`, and the `TESTLOOKUP_MONGO_IMAGE` digest emitted by `import-bundle.sh`. |
| `testlookup-minio` restarts with `xattr check failed` | The data volume has no user extended attributes. Use a filesystem that does, or set `VGW_META_SIDECAR` (§8). |
| Uploads fail with `NoSuchBucket` | The buckets were never created. Run `scripts/s3_setup.py` (§6a / §6b). |
| `testlookup-redis` / `redis` exits right after an upgrade, log mentions the RDB format | An old Redis 7.4 AOF/RDB is on the volume. Follow `UPGRADING.md` (drain, then start Valkey on an empty volume). |
| Infra pods `CrashLoopBackOff` on OpenShift | `anyuid` was not granted (§6c). |
| Bundle build fails pulling images | The build host lost internet, or a TLS-intercepting proxy is in the way — see [DEPLOYMENT.md §5](../architecture/DEPLOYMENT.md). |

---

## 11. For maintainers

- **`deploy/images.manifest.txt`** is the single source of truth for images.
  Add or bump an image there **first**, then update the surfaces. Its fourth
  column decides what the bundle carries: `core`, `llm` (with `--with-llm`),
  `external` (a prerequisite the bundle does not redistribute — the operator
  mirrors it), `excluded` (tracked for drift only).
- `make images-check` (CI job **Images — Manifest drift**) asserts Compose, the
  Kubernetes manifests, the `openshift-artifactory` overlay and the OpenShift
  mirror scripts all agree with it, and that no compose file carries a floating
  `:latest`.
- `make images-check-test` runs the guard's own regression tests — they prove
  it fails on drift, not just that it passes today.
- The **Offline bundle** workflow builds a bundle with the network on, then
  verifies checksums, `docker load`, retag and an offline application-module
  import inside `--network none` containers, and that the bundle carries
  Valkey and versitygw but not MongoDB. It proves *bundle integrity and offline
  import*, not a full-stack end-to-end deployment.

## Related

- [architecture/DEPLOYMENT.md](../architecture/DEPLOYMENT.md) — every deployment topology
- [user-guide/offline-model-pack.md](./offline-model-pack.md) — local models in an air gap
- [user-guide/administration.md](./administration.md) — backup, restore, upgrades
- [user-guide/sizing.md](./sizing.md) — capacity planning
