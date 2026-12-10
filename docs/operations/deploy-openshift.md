# Deploy on OpenShift

[Documentation home](../README.md) · [Deployment guide](deployment.md) · [Kubernetes guide](deploy-kubernetes.md)

Two overlays target OpenShift:

| Overlay | Datastores | Images | Use it when |
|---|---|---|---|
| `k8s/overlays/openshift` | Provided by you (PostgreSQL, MongoDB, Valkey/Redis, S3-compatible store) | Any registry the cluster can pull from | A connected OpenShift cluster with platform-managed data services |
| `k8s/overlays/openshift-artifactory` | Run in the cluster (PostgreSQL, MongoDB, Valkey, object store, ChromaDB) | Every image, application and third-party, from one Artifactory | An air-gapped cluster that can reach only one internal registry |

Both build on [`k8s/base`](deploy-kubernetes.md#what-the-base-deploys), so the Secret keys, ConfigMap keys, migration Job and monitoring bundle described on the Kubernetes page apply here too. Use `oc` or `kubectl`; the scripts accept `KCLI=oc`.

## What the OpenShift overlays change

- **Routes instead of Ingress.** The base Ingress objects are removed and Routes are added, all with edge TLS termination and an HSTS header: `testlookup` (frontend), `testlookup-mcp` (MCP, one-hour timeout for SSE, connection rate limits) and, on the API host, one Route per path the Ingress sends to the backend: `testlookup-api` (`/api/`), `testlookup-api-webhooks` (`/webhooks/`), `testlookup-api-docs` (`/api-docs`), `testlookup-api-ws` (`/ws/`) and `testlookup-api-health` (`/health/`, to the diagnostics Service). Nothing else on the API host reaches the backend, so `/metrics`, which has no authentication, is not published; Prometheus scrapes the pods directly. The MCP Route redirects HTTP to HTTPS in both overlays; the Artifactory overlay redirects on every Route. The standard overlay's example hosts are `testlookup.apps.example.com`, `testlookup-api.apps.example.com` and `testlookup-mcp.apps.example.com`.
- **The router through the network policies.** The base `allow-frontend`, `allow-backend` and `allow-mcp` admit OpenShift's router on each Route's port, both by the `openshift-ingress` namespace name and by the namespace label `policy-group.network.openshift.io/ingress: ""`. The label also matches a router on the host network (`endpointPublishingStrategy: HostNetwork`), which the namespace name alone does not.
- **Security context constraints.** The standard overlay removes the fixed `runAsUser` from the backend, worker and beat Deployments so the `restricted-v2` SCC can assign a UID from the project range, and annotates pods with `openshift.io/scc: restricted-v2` (remove that annotation if your service account is granted `anyuid`). The Artifactory overlay instead expects the `anyuid` SCC for the stock datastore images, which its deploy script grants by default (`GRANT_ANYUID`).
- **Trusted proxies.** `TRUSTED_PROXY_IPS` is `10.128.0.0/14`, the OpenShift SDN/OVN-Kubernetes default cluster network. Replace it with your cluster network: `oc get network.config/cluster -o jsonpath='{.spec.clusterNetwork[*].cidr}'`. Too narrow loses the real client IP; too wide lets a caller forge it.
- **Production defaults.** `APP_ENV=production`, `AI_OFFLINE_MODE=true` (only in-cluster or private model endpoints), and `CORS_ORIGINS` / `TESTLOOKUP_MCP_ALLOWED_HOSTS` set to the Route hosts (example hosts in the standard overlay; the Artifactory script substitutes yours).

## Standard OpenShift overlay

`k8s/overlays/openshift` deploys the application only. It does not deploy PostgreSQL, MongoDB, Valkey/Redis or object storage: provide each one and wire it as described under [datastores](deploy-kubernetes.md#datastores).

1. Edit `k8s/overlays/openshift/route.yaml` hosts, the `CORS_ORIGINS` and `TESTLOOKUP_MCP_ALLOWED_HOSTS` patches, the `TRUSTED_PROXY_IPS` patch and the image tags in `kustomization.yaml`.
2. Create the project and the Secret `testlookup-secrets` ([keys](deploy-kubernetes.md#secret-testlookup-secrets)).
3. Point `REDIS_URL`, `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND`, plus the database and object-store settings, at your services with a ConfigMap patch, or provide a `testlookup-redis` Service endpoint.
4. Deploy. `make k8s-deploy-openshift` renders the overlay, runs the migration Job (before the apply on an upgrade, after it on a fresh install) and applies it with `kubectl`. With `oc` only: `KCLI=oc scripts/run-k8s-migrations.sh testlookup <backend-image>` then `oc apply -k k8s/overlays/openshift`.
5. Check the Routes: `make k8s-status-openshift`.
6. Create the first admin: `make create-admin-k8s` prints a generated password once.

### External Valkey or Redis requirements

The broker holds more than a cache: Celery tasks, per-session live-event streams with their batch ledger, and keys that have no TTL until a live session closes. The standard OpenShift overlay intentionally ships no broker workload. The cluster operator must provide the `testlookup-redis` endpoint (or point `REDIS_URL`, `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND` elsewhere) for an authenticated, TLS-protected Valkey or Redis-compatible service, with:

- append-only persistence (or an equivalent managed multi-zone durability guarantee);
- backups and point-in-time recovery;
- a `maxmemory-policy` of `noeviction`, or another policy that cannot evict TTL-less evidence/broker keys (`volatile-lru`, which the shipped in-cluster configurations use, only evicts keys with a TTL);
- a non-clustered endpoint: the live-event admission script touches several keys in one Lua call, so Redis Cluster mode is not supported.

A disposable cache endpoint does not meet this contract: losing it loses queued work and in-flight live evidence. Record the provider's persistence, backup and eviction settings, or the output of `CONFIG GET appendonly appendfsync maxmemory-policy` where `CONFIG` is allowed, before the first production rollout.

## Air-gapped OpenShift with one Artifactory

`k8s/overlays/openshift-artifactory` deploys the complete stack, datastores included, and rewrites every image to a single Artifactory Docker repository, so the cluster never contacts a public registry. It also enables the [backup component](../../k8s/components/backup/README.md). It is driven by `openshiftsetup/deploy-openshift-artifactory.sh`, which runs on a build host that can reach both the internet (or a mirror) and the Artifactory.

The committed overlay contains `*_PLACEHOLDER` tokens (registry, tag, storage class, Route hosts). The script substitutes them in place, applies, and restores them afterwards. Applying the overlay directly fails at image pull on purpose.

### Prerequisites on the build host

- Verified release: `gh`, `python3`, `skopeo`, Kustomize 5.7.1 (the tested version), `oc` (or `kubectl`; Route certificate injection and the `anyuid` grant need `oc`) and `openssl`.
- Deliberate non-release local build: `docker`, `curl`, `oc` (or `kubectl`) and `openssl`.
- `oc login` to the target cluster.
- Push access to the Artifactory repository.

### Configure

```bash
cp openshiftsetup/artifactory.env.example openshiftsetup/artifactory.env
# edit openshiftsetup/artifactory.env, then:
make k8s-deploy-openshift-artifactory
```

Every value can also come from the environment (the environment wins). `ARTIFACTORY_ENV_FILE` points the scripts at another config file. Keep the filled-in file out of version control.

Setting either release input selects verified-release mode and requires both. Omitting both is retained only for deliberate local-image development: pre-seed the infrastructure repositories, pass `--skip-mirror`, and use the build/tag flags below. That mode does not claim release provenance.

| Variable | Required | Meaning |
|---|---|---|
| `ARTIFACTORY_REGISTRY` | yes | Docker repository base for every image, without scheme or trailing slash, e.g. `artifactory.example.com/testlookup-docker` |
| `ARTIFACTORY_PULL_REGISTRY` | no | Address the cluster pulls from when it differs from the push address (for example a virtual repository); defaults to `ARTIFACTORY_REGISTRY` |
| `ARTIFACTORY_USERNAME`, `ARTIFACTORY_PASSWORD` | no | Used for the registry-client login and for the in-cluster pull secret `artifactory-pull` (linked to the default service account and keyed to `ARTIFACTORY_PULL_REGISTRY`). Use an API key or identity token as the password. Without them the script assumes the client is already logged in and the cluster can pull anonymously |
| `ARTIFACTORY_EMAIL` | no | Email on the pull secret |
| `APPS_DOMAIN` | yes, unless all three hosts are set | The cluster's apps wildcard domain; hosts become `testlookup.`, `testlookup-api.` and `testlookup-mcp.` under it |
| `ROUTE_HOST_FRONTEND`, `ROUTE_HOST_API`, `ROUTE_HOST_MCP` | no | Explicit Route hosts; override `APPS_DOMAIN` |
| `ROUTE_TLS_CERT`, `ROUTE_TLS_KEY`, `ROUTE_TLS_CACERT` | no | PEM files injected into all three Routes. Empty uses the router's default wildcard certificate |
| `NAMESPACE` | no | Project name, default `testlookup` |
| `STORAGE_CLASS` | no | StorageClass for the PVCs; empty auto-detects the cluster default. Pick one whose volumes survive pod replacement |
| `GRANT_ANYUID` | no | `true` grants the `anyuid` SCC to the `testlookup-anyuid` service account, which only the bundled data stores and Ollama use, so the stock images run with their expected UIDs (the application pods get `nonroot-v2`; `GRANT_NONROOT`, default `true`). An install from before this change keeps the old grant on `default` until one run with `REVOKE_DEFAULT_ANYUID=true`. Set `false` (or pass `--no-anyuid`) on hardened clusters with UID-agnostic images |
| `ENABLE_MONGO_AUTH` | no | Compatibility setting that defaults to and must remain `true`. MongoDB and Valkey authentication are mandatory; `false` aborts before deployment. On an older volume, leave the legacy MongoDB pod running so the script can create its first root user before applying the authenticated manifest |
| `ADMIN_USERNAME`, `ADMIN_EMAIL`, `ADMIN_FULL_NAME` | no | The first admin account |
| `ADMIN_PASSWORD` | no | Leave empty: the script generates the password at first install and prints it once. Set it only to choose your own |
| `RELEASE_MANIFEST`, `RELEASE_PROVENANCE_BUNDLE` | yes for a release, including `--skip-mirror` | Paths to the selected release's `release-manifest.json` and `.intoto.jsonl` provenance bundle; the script authenticates the complete schema-v2 image set before registry or cluster release work |
| `PULL_OLLAMA_MODELS`, `OLLAMA_MODELS` | no | `true` pulls the listed models into the in-cluster Ollama after deploy. This needs a model mirror reachable from the cluster; otherwise load weights from an [offline model pack](../../user-guide/offline-model-pack.md) |
| `APP_TAG` | no | With `--skip-build`, the existing `build-YYYYMMDD-HHMMSS` tag to deploy; empty picks the newest tag present for all three images |

### What the script does

1. Authenticates and validates the selected release's complete schema-v2 image manifest before registry, cluster or rendering work.
2. Copies every signed application and infrastructure manifest index, including all platforms, into Artifactory with `skopeo --all --preserve-digests`; `--skip-mirror` instead proves every destination `repository@sha256` exists.
3. Materializes the push and private cluster-pull registry mappings separately, then renders every workload and the migration Job with the cluster's `repository@sha256` reference. No application image is rebuilt in release mode.
4. Creates the project and the `artifactory-pull` image-pull secret, and grants `anyuid` when enabled.
5. Creates `testlookup-secrets` with generated values on first install, including authenticated MongoDB and Valkey URLs, and writes the generated datastore credentials to `openshiftsetup/.openshift-credentials`, which Git ignores. For an existing Secret it fills a missing complete credential set; partial or inconsistent sets abort.
6. Resolves the StorageClass, substitutes the placeholders and runs the migration Job (before the apply on an upgrade, after it on a fresh install), then applies the overlay.
7. Injects your Route certificate when configured, waits for the datastores and backend, creates the storage buckets, creates the first admin, and optionally pulls Ollama models.

| Flag | Effect |
|---|---|
| `--skip-build` | Non-release mode only: reuse an existing tag instead of building |
| `--skip-push` | Non-release mode only: build but do not push (local smoke test) |
| `--skip-mirror` | Do not copy release images, but still authenticate the manifest and verify every signed destination digest before rendering |
| `--no-anyuid` | Do not grant the `anyuid` SCC |
| `--skip-admin` | Do not create the first admin |
| `--dry-run` | Render the manifests and exit |
| `--teardown` | Delete the application, keep PVCs |
| `--teardown-all` | Delete the whole namespace and its data (asks for `yes`) |

### Pre-seed the registry separately

`openshiftsetup/mirror-images.sh` (or `make k8s-mirror-images-openshift`) mirrors only the third-party images, for teams that seed Artifactory ahead of time. Pass the selected release's `release-manifest.json` and `.intoto.jsonl` bundle with `--manifest` and `--provenance` (or set `RELEASE_MANIFEST` and `RELEASE_PROVENANCE_BUNDLE`). The script requires `ARTIFACTORY_REGISTRY`, GitHub CLI and `skopeo`, authenticates schema v2, and copies exact multi-platform indexes to digest-addressed destination repositories. `--dry-run` prints that digest-only plan without invoking `skopeo`.

MongoDB (`mongo:7` in the reviewed catalogue) is mirrored by its authenticated release digest like the other datastores; it is licensed SSPL-1.0, so check that this fits your organization before mirroring it.

### When the build host cannot reach both sides

If no host can reach both the internet and the Artifactory, use the [offline bundle](../../user-guide/air-gapped-install.md#6c-openshift) instead: it carries the images across the gap on removable media and renders this same overlay on the far side.

## Related

- [Kubernetes guide](deploy-kubernetes.md): Secret and ConfigMap keys, migrations, network policies, monitoring
- [Backup component](../../k8s/components/backup/README.md)
- [Air-gapped install](../../user-guide/air-gapped-install.md)
- [Durable telemetry and site gateway credentials](durable-telemetry.md#kubernetes-and-managed-gateways)
