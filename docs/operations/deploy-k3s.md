# Deploy on K3s (single node or more)

This path runs the whole stack — the TestLookup API, workers, web UI and MCP
server plus PostgreSQL, MongoDB, Valkey, the S3-compatible object store,
ChromaDB and Ollama — inside one [K3s](https://k3s.io) cluster. One machine is
enough; more nodes join as K3s agents. It is the smallest Kubernetes install
and the closest one to production shape. For a laptop demo, Compose is simpler
([deploy-compose.md](deploy-compose.md)); for managed clusters see
[deployment.md](deployment.md).

Files involved:

| File | Purpose |
|---|---|
| [`k3ssetup/deploy-k3s.sh`](../../k3ssetup/deploy-k3s.sh) | Builds the three images, pushes them to an in-cluster registry, generates secrets, applies the overlay, migrates, creates the first admin |
| [`k3ssetup/bootstrap-k3s.sh`](../../k3ssetup/bootstrap-k3s.sh) | Optional: creates the K3s cluster over SSH (server + agents, MetalLB, cert-manager, registry mirrors) |
| [`k3ssetup/k3s.env.example`](../../k3ssetup/k3s.env.example) | Every site setting, documented |
| [`k8s/overlays/k3s/`](../../k8s/overlays/k3s/kustomization.yaml) | The overlay: in-cluster datastores on `local-path` storage, Traefik ingress on plain HTTP, single replicas |

## Requirements

- A Linux machine running K3s with its built-in Traefik and `local-path`
  StorageClass. A small team needs about 8 GB RAM and 100 GB of SSD for a
  year of results, plus about 8 GB RAM for the in-cluster 7B model; see
  [sizing](../../user-guide/sizing.md).
- A build machine (it can be the same one) with `kubectl` pointing at the
  cluster, `git`, `curl`, `openssl` and Docker or Podman. On Windows, run the
  scripts from Git Bash.

## 1. Site configuration

Nothing about your network is built into the scripts. Copy the template
outside the repository and edit it:

```bash
mkdir -p ~/.config/testlookup
cp k3ssetup/k3s.env.example ~/.config/testlookup/k3s.env
```

The scripts read `~/.config/testlookup/k3s.env` (or
`$XDG_CONFIG_HOME/testlookup/k3s.env`) when it exists, or the file named by
`TESTLOOKUP_K3S_ENV`. The file is parsed as `KEY=VALUE` lines, never
executed, and a variable already set in your environment wins over it. With no
file at all the defaults apply. (Installs from before the path was renamed
from `homelabsetup/` keep working: `TESTLOOKUP_HOMELAB_ENV`,
`~/.config/testlookup/homelab.env` and `homelabsetup/.homelab-credentials` are
still read when the new names are absent.)

| Variable | Default | Meaning |
|---|---|---|
| `K3S_HOST` | `testlookup.localhost` | Host name the ingress answers on. `*.localhost` resolves to the loopback address, so the default works in a browser on the node itself |
| `K3S_REGISTRY` | `registry.local:30500` | Registry the nodes pull TestLookup images from |
| `K3S_REGISTRY_FALLBACK` | (none) | Second address of the same registry, tried when the name does not resolve on the build machine |
| `K3S_PATCHES_DIR` | (none) | Directory of extra kustomize patches applied on every deploy |
| `K3S_CREDENTIALS_FILE` | `k3ssetup/.k3s-credentials` | Where a first install writes generated secrets and the admin login (mode 600, gitignored) |
| `K3S_LLM_MODEL` / `K3S_EMBEDDING_MODEL` | `qwen2.5:7b-instruct` / `nomic-embed-text:v1.5` | Models pulled into Ollama |
| `ADMIN_USERNAME` / `ADMIN_EMAIL` / `ADMIN_PASSWORD` | `admin` / `admin@example.com` / generated | First admin account, created on a fresh install only |

`bootstrap-k3s.sh` additionally needs `K3S_NODES` (`name=ip` pairs, the
first one runs the K3s server), `K3S_NODE_USER` and, unless you pass
`--skip-prereqs`, `K3S_LB_RANGE` for MetalLB. See the template for all keys.

## 2. The cluster

**One or more nodes over SSH.** Fill in `K3S_NODES`, `K3S_NODE_USER` and
`K3S_LB_RANGE`. Set `K3S_ARTIFACT_DIR` to an absolute local path with the
following files. Set the matching expected SHA-256 values in your site
configuration as 64 lowercase hexadecimal characters.

| Local file | Trusted digest setting |
|---|---|
| `install.sh` for the selected K3s release | `K3S_INSTALLER_SHA256` |
| `k3s-amd64`, `k3s-arm64`, `k3s-arm`, or `k3s-s390x` for each node architecture | `K3S_AMD64_SHA256`, `K3S_ARM64_SHA256`, `K3S_ARM_SHA256`, or `K3S_S390X_SHA256` |
| `metallb-native.yaml` for MetalLB v0.14.8 | `K3S_METALLB_SHA256` |
| `cert-manager.yaml` for cert-manager v1.16.1 | `K3S_CERT_MANAGER_SHA256` |

Use a separately authenticated publisher record or an approved internal
artifact catalog for the expected digests. For a reviewed artifact with no
publisher digest, record the hash after authenticating and approving the
artifact through your supply-chain process. Keep the expected digests under
operator control, separate from the artifact files. A checksum copied from
the same unverified download does not establish authenticity.

Use the K3s version configured in `K3S_VERSION` (default
`v1.34.6+k3s1`) for the installer and binaries. K3s executable downloads are
disabled during bootstrap. On SELinux nodes, install the authenticated
K3s SELinux package through your OS package process before bootstrap.
`--skip-prereqs` skips both manifest requirements and installation.
`--teardown` uses the existing node uninstall scripts and needs no bundle.

Run the bootstrap when the bundle is ready:

```bash
./k3ssetup/bootstrap-k3s.sh            # cluster only
./k3ssetup/bootstrap-k3s.sh --deploy   # cluster + TestLookup
```

The script checks the local bundle before SSH and checks the installer and
binary again on each node before use. It joins agents, applies the verified
MetalLB and cert-manager files, writes the registry mirror and saves a
kubeconfig (`K3S_KUBECONFIG_OUT`). Re-run it after adding a node. The build
machine must resolve `registry.local` and trust its port `30500` as an
insecure registry, or use `K3S_REGISTRY_FALLBACK=<node-ip>:30500`.

## 3. Deploy

```bash
./k3ssetup/deploy-k3s.sh                              # first install
./k3ssetup/deploy-k3s.sh --skip-registry --skip-models   # every update
```

| Step | What happens |
|---|---|
| 0 | Preflight: cluster reachable, `local-path` present, site config loaded. **On an existing install the deploy refuses to change the ingress host** (so a missing config file cannot move your install); `ALLOW_HOST_CHANGE=true` moves it on purpose |
| 1 | In-cluster registry (`registry:2` on NodePort 30500, data on one node). Skipped with `--skip-registry` |
| 2 | Build the backend, frontend and MCP images from a clean checkout (the script refuses untracked or modified build inputs), tag them `build-<UTC time>`, push. `--skip-build` reuses the newest tag present for all three |
| 3-4 | Namespace and secrets. On a first install every secret is random (`openssl rand`), printed once and saved to `K3S_CREDENTIALS_FILE`; an existing `testlookup-secrets` is never regenerated |
| 5 | Render a per-deploy overlay in `k3ssetup/.render/` (the tracked overlay plus your host, registry, image tag and `K3S_PATCHES_DIR` patches), run database migrations with the new image, apply, wait for every pod and check that each one runs the digest just pushed and that `/health/version` reports this commit |
| 6-7 | Wait for the datastores; create the object-store buckets from inside the backend pod (`python /app/scripts/s3_setup.py`) |
| 8 | Pull the models into Ollama. Skipped with `--skip-models` |
| 9 | Print the Traefik address and the hosts-file line, if your host name needs one |
| 10 | Create the first admin account **only if none exists**. The password is `ADMIN_PASSWORD` or a random one, shown once and saved to the credentials file. An existing admin is never modified |
| 11 | Report pod health; the script exits non-zero when any new pod is unhealthy |

Open `http://<K3S_HOST>` and sign in with the admin login from step 10. The
ingress is plain HTTP; terminate TLS in front of Traefik, or add a certificate
and the HTTPS redirect middleware in `k8s/overlays/k3s/` with a site patch,
if the cluster is reachable from an untrusted network.

## Site patches

`K3S_PATCHES_DIR` holds strategic-merge patches applied on top of the overlay
on every deploy, in file-name order. Each names the `kind`, `metadata.name` and
`metadata.namespace` of what it changes. Use them for anything site-specific
instead of `kubectl patch`, which the next deploy would silently revert. For
example, a hosted LLM provider instead of the in-cluster Ollama:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: testlookup-config
  namespace: testlookup
data:
  AI_OFFLINE_MODE: "false"
  LLM_PROVIDER: "openrouter"
  LLM_MODEL: "<provider/model>"
  AI_LLM_PROVIDER_ALLOWLIST: "ollama,openrouter"
  AI_LLM_ALLOWED_BASE_URLS: "http://testlookup-ollama:11434,https://openrouter.ai"
```

(the API key goes into the `testlookup-secrets` Secret, not into a patch), or
pinning a datastore image an existing install was created with — see
[UPGRADING.md](../../UPGRADING.md) for the Redis to Valkey and object-store
changes.

## Data-store passwords, digests and the ingress rule

- **Redis and MongoDB need a password.** Step 4c of the deploy generates both on the first run after this change, adds them to the `testlookup-secrets` Secret and to the credentials file, creates the MongoDB root user in the running database, and only then applies the manifests that turn authentication on. A later run keeps the values. `kubectl exec ... redis-cli` keeps working; `mongosh` in the MongoDB pod needs `-u testlookup_root -p --authenticationDatabase admin`. Applying `k8s/overlays/k3s` by hand to an existing install is not supported, and a site patch that replaces the Redis `command` must keep `--requirepass`.
- **Images are deployed by digest.** The overlay the script renders pins each TestLookup image as `@sha256:...`, so a later push under the same tag is not pulled. A site patch may not set a TestLookup image.
- **Only Traefik reaches the site's pods.** The NetworkPolicy admits `kube-system` pods labelled `app.kubernetes.io/name=traefik` to the frontend (8080) and the backend (8000). Step 0 stops if no such pod exists; `SKIP_TRAEFIK_LABEL_CHECK=true` skips the check for a differently labelled ingress controller, which then needs a site patch. MCP is reached with `kubectl port-forward` only.
- **Health paths.** The ingress publishes `/health/live`, `/health/ready`, `/health/version` and `/health/details` (the last needs a sign-in).
- **The image registry** the script deploys is still plain HTTP with no login on a NodePort; keep that port off untrusted networks.

## Troubleshooting

| Symptom | Fix |
|---|---|
| The deploy stops in Step 0 naming the Traefik label | No `kube-system` pod carries `app.kubernetes.io/name=traefik`. Check `kubectl -n kube-system get pods --show-labels`; with another ingress controller add a site patch for `allow-traefik-ingress` and set `SKIP_TRAEFIK_LABEL_CHECK=true` |
| "Could not create or verify the MongoDB root user" | MongoDB already enforces authentication with another password (the Secret was deleted and regenerated). Run `kubectl -n testlookup set env deployment/testlookup-mongo MONGO_INITDB_ROOT_USERNAME- MONGO_INITDB_ROOT_PASSWORD-`, then deploy again |
| "Redis answered a client that sent NO password" at the end of a deploy | The Redis pod did not restart with the new command; read `kubectl -n testlookup describe deploy testlookup-redis` |
| A pod logs `Read-only file system` | The container's root filesystem is read-only; the path needs a volume. Until fixed, a site patch can set `readOnlyRootFilesystem: false` for that Deployment |
| Every TestLookup pod is `ImagePullBackOff` | The node's `/etc/rancher/k3s/registries.yaml` has no mirror for `K3S_REGISTRY` (the deploy checks this before applying and prints the fix), or the name does not resolve on the node |
| `docker push` fails with "server gave HTTP response to HTTPS client" | The build machine's engine does not trust the registry as insecure, or it resolved a different name than the one it trusts |
| The deploy stops with "already serves TestLookup on host ..." | Your site config did not load, or names another host. Fix `TESTLOOKUP_K3S_ENV`, or set `ALLOW_HOST_CHANGE=true` |
| New backend pods crash with `InvalidPasswordError` | The deploy converges the Postgres role password to the Secret on every run; if the password contains characters that need SQL quoting, run `ALTER USER` by hand |
| "Deployment DEGRADED" and exit 1 | A new pod failed while the previous ReplicaSet kept serving; read the named pod's logs |
| The browser keeps redirecting to `https://` | Clear the site's HSTS entry; the ingress is HTTP-only |

Teardown: `--teardown` deletes the application and keeps the PersistentVolumeClaims;
`--teardown-all` deletes the namespace and all data after a typed confirmation.
`bootstrap-k3s.sh --teardown` uninstalls K3s from every configured node.
