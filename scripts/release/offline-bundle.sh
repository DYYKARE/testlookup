#!/usr/bin/env bash
# ============================================================================
# offline-bundle.sh — build the TestLookup air-gapped install bundle
# ----------------------------------------------------------------------------
# Produces ONE tarball that carries what an air-gapped site needs: every
# container image we redistribute (`docker save`), the rendered Kubernetes
# manifests, the Compose files, per-image SBOM status, licence texts, a
# checksum file, and the import script that loads it all on the far side with
# zero internet. Images of bundle class `external` in the manifest (MongoDB,
# SSPL-1.0) are NOT saved: they are listed as prerequisites the operator
# mirrors (README.md / MANIFEST.json `external_prerequisites`).
#
#   make offline-bundle
#   make offline-bundle ARGS="--with-llm --version 0.1.0"
#   ./scripts/release/offline-bundle.sh --help
#
# The image list comes from deploy/images.manifest.txt — the single source of
# truth. Nothing here hardcodes an image tag.
#
# CONTAINER CLI: everything goes through `$DOCKER` (default `docker`) using
# only flags that podman implements identically (build/pull/save/tag/inspect).
# Podman behind a `docker` shim works unchanged; `DOCKER=podman` also works.
#
# Flags:
#   --version <v>       bundle version (default: the VERSION file)
#   --output <dir>      where the tarball lands (default: dist/)
#   --created-at <iso>  ISO-8601 UTC timestamp recorded in MANIFEST.json.
#                       PASS THIS from your release pipeline — see "Determinism".
#   --release-manifest <path>
#                       validated schema-v2 release identity. Official bundles
#                       use it to retain exact external-prerequisite digests.
#   --with-llm          also bundle the optional Ollama + ChromaDB images
#   --with-telemetry    also bundle the optional durable Compose monitoring stack
#   --skip-build        don't build the app images (must already exist locally)
#   --skip-pull         don't pull infra images (must already exist locally)
#   --skip-k8s-render   don't render the k8s manifests (no kustomize on host)
#   --keep-staging      leave the uncompressed staging tree in place
#   --dry-run           print the plan and exit — builds/pulls/saves nothing
#   -h | --help         this help
#
# Determinism: the bundle contains a `created_at`. It is taken from
# --created-at, else $SOURCE_DATE_EPOCH, else the wall clock (with a warning).
# Two bundles built from the same commit with the same --created-at differ only
# by whatever the container builds themselves make non-reproducible — the
# bundle assembly adds no fresh nondeterminism of its own.
# ============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=scripts/release/image-manifest.sh
. "$REPO_ROOT/scripts/release/image-manifest.sh"

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; CYAN='\033[0;36m'; NC='\033[0m'
log()    { echo -e "${GREEN}[+]${NC} $1"; }
warn()   { echo -e "${YELLOW}[!]${NC} $1"; }
error()  { echo -e "${RED}[x]${NC} $1" >&2; exit 1; }
header() { echo -e "\n${CYAN}── $1 ─────────────────────────────────${NC}"; }
usage()  { sed -n '2,45p' "$0" | sed 's/^# \{0,1\}//'; exit 0; }

DOCKER="${DOCKER:-docker}"

# ── Flags ───────────────────────────────────────────────────────────────────
VERSION=""; OUTPUT_DIR="$REPO_ROOT/dist"; CREATED_AT=""; RELEASE_MANIFEST=""
WITH_LLM=false; WITH_TELEMETRY=false; SKIP_BUILD=false; SKIP_PULL=false; SKIP_K8S=false
KEEP_STAGING=false; DRY_RUN=false
while [ $# -gt 0 ]; do
  case "$1" in
    --version)         VERSION="${2:?--version needs a value}"; shift 2 ;;
    --output)          OUTPUT_DIR="${2:?--output needs a value}"; shift 2 ;;
    --created-at)      CREATED_AT="${2:?--created-at needs a value}"; shift 2 ;;
    --release-manifest) RELEASE_MANIFEST="${2:?--release-manifest needs a value}"; shift 2 ;;
    --with-llm)        WITH_LLM=true; shift ;;
    --with-telemetry)  WITH_TELEMETRY=true; shift ;;
    --skip-build)      SKIP_BUILD=true; shift ;;
    --skip-pull)       SKIP_PULL=true; shift ;;
    --skip-k8s-render) SKIP_K8S=true; shift ;;
    --keep-staging)    KEEP_STAGING=true; shift ;;
    --dry-run)         DRY_RUN=true; shift ;;
    -h|--help)         usage ;;
    *) error "Unknown flag: $1 (try --help)" ;;
  esac
done

# ── Version / timestamp ─────────────────────────────────────────────────────
if [ -z "$VERSION" ]; then
  VERSION="$(tr -d '[:space:]' < "$REPO_ROOT/VERSION" 2>/dev/null || true)"
  [ -n "$VERSION" ] || error "No --version given and VERSION file is missing/empty."
fi
APP_TAG="$VERSION"; export APP_TAG

if [ -z "$CREATED_AT" ]; then
  if [ -n "${SOURCE_DATE_EPOCH:-}" ]; then
    CREATED_AT="$(date -u -d "@$SOURCE_DATE_EPOCH" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null \
                  || date -u -r "$SOURCE_DATE_EPOCH" +%Y-%m-%dT%H:%M:%SZ)"
    log "created_at from SOURCE_DATE_EPOCH: $CREATED_AT"
  else
    CREATED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    warn "created_at taken from the wall clock ($CREATED_AT) — pass --created-at (or SOURCE_DATE_EPOCH) for a reproducible bundle."
  fi
fi

GIT_SHA="$( (cd "$REPO_ROOT" && git rev-parse HEAD) 2>/dev/null || echo unknown)"
BUNDLE_NAME="testlookup-offline-${VERSION}"
STAGING="$OUTPUT_DIR/$BUNDLE_NAME"
TARBALL="$OUTPUT_DIR/${BUNDLE_NAME}.tar.gz"

BUNDLE_FILTER="core"
[ "$WITH_LLM" = true ] && BUNDLE_FILTER="core,llm"
[ "$WITH_TELEMETRY" = true ] && BUNDLE_FILTER="$BUNDLE_FILTER,telemetry"

# ── sha256: hard requirement, never silently degraded ───────────────────────
# A bundle whose checksums are "unavailable" is a bundle nobody can verify on
# arrival, which defeats the entire point of shipping one.
if command -v sha256sum >/dev/null 2>&1;   then SHA_CMD() { sha256sum "$1" | cut -d' ' -f1; }
elif command -v shasum >/dev/null 2>&1;    then SHA_CMD() { shasum -a 256 "$1" | cut -d' ' -f1; }
elif command -v openssl >/dev/null 2>&1;   then SHA_CMD() { openssl dgst -sha256 "$1" | awk '{print $NF}'; }
else error "Need sha256sum, shasum or openssl to checksum the bundle. Install one and re-run."
fi

# ── Plan ────────────────────────────────────────────────────────────────────
APP_REFS="$(manifest_refs any app "$BUNDLE_FILTER")"
INFRA_REFS="$(manifest_refs any infra "$BUNDLE_FILTER")"
ALL_REFS="$(printf '%s\n%s\n' "$APP_REFS" "$INFRA_REFS" | grep -v '^$')"
# Prerequisites the deployment needs but this bundle does not redistribute
# (bundle class `external` in the manifest — today MongoDB, SSPL-1.0). They are
# listed in the plan, README.md and MANIFEST.json so the operator mirrors them.
EXTERNAL_REFS="$(manifest_refs any infra external)"
TELEMETRY_EXTERNAL_REFS=""
[ "$WITH_TELEMETRY" = true ] && TELEMETRY_EXTERNAL_REFS="$(manifest_refs telemetry infra telemetry-external)"

# An official release manifest is already bound to the CI source revision and
# contains the complete image set, including licence-excluded prerequisites.
# Keep those exact external identities in the authenticated bundle instead of
# reducing them back to mutable catalogue tags.
EXTERNAL_IMAGE_ROWS=""
RELEASE_MANIFEST_JSON='{"status":"unavailable","reason":"custom bundle was built without an official release manifest"}'
if [ -n "$RELEASE_MANIFEST" ]; then
  [ -f "$RELEASE_MANIFEST" ] || error "Release manifest not found: $RELEASE_MANIFEST"
  command -v python3 >/dev/null 2>&1 || error "python3 is required to validate --release-manifest."
  python3 "$REPO_ROOT/scripts/release/release_manifest.py" validate \
    --manifest "$RELEASE_MANIFEST" --expected-source-sha "$GIT_SHA" \
    --require-schema-version 2 >/dev/null \
    || error "Release manifest must be the complete schema-v2 identity for $GIT_SHA."
  manifest_version="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$RELEASE_MANIFEST")"
  [ "${manifest_version#v}" = "${VERSION#v}" ] \
    || error "Release manifest version $manifest_version does not match bundle version $VERSION."
  SIGNED_INFRA_ROWS="$(python3 "$REPO_ROOT/scripts/release/release_manifest.py" refs \
    --manifest "$RELEASE_MANIFEST" --kind infrastructure)" \
    || error "Could not read infrastructure digests from the release manifest."
  for tagged_ref in $EXTERNAL_REFS; do
    component="$(manifest_ref_component "$tagged_ref")"
    source_ref="$(printf '%s\n' "$SIGNED_INFRA_ROWS" | awk -F '\t' -v component="$component" '$1 == component { print $2 }')"
    [[ "$source_ref" =~ ^[^[:space:]@]+@sha256:[0-9a-f]{64}$ ]] \
      && [ "${source_ref%@sha256:*}" = "$tagged_ref" ] \
      || error "Release manifest does not lock external prerequisite $tagged_ref to one sha256 digest."
    registry_ref="$(manifest_registry_ref "$source_ref")"
    EXTERNAL_IMAGE_ROWS="${EXTERNAL_IMAGE_ROWS}${component}\t${tagged_ref}\t${source_ref}\t${registry_ref}
"
  done
  RELEASE_MANIFEST_JSON='{"status":"present","file":"release-manifest.json","external_images":"external-images.list"}'
fi

header "Plan"
echo "  version      : $VERSION"
echo "  created_at   : $CREATED_AT"
echo "  git sha      : $GIT_SHA"
echo "  container CLI: $DOCKER"
echo "  llm images   : $WITH_LLM"
echo "  telemetry    : $WITH_TELEMETRY"
echo "  output       : $TARBALL"
echo "  images       :"
printf '                 %s\n' $ALL_REFS
if [ -n "$EXTERNAL_REFS" ]; then
  echo "  NOT bundled  : (external prerequisites — the operator mirrors these)"
  if [ -n "$EXTERNAL_IMAGE_ROWS" ]; then
    printf '%b' "$EXTERNAL_IMAGE_ROWS" | awk -F '\t' '{ printf "                 %s\n", $3 }'
  else
    printf '                 %s\n' $EXTERNAL_REFS
  fi
fi
if [ -n "$TELEMETRY_EXTERNAL_REFS" ]; then
  echo "  operator-provided telemetry images:"
  printf '                 %s\n' $TELEMETRY_EXTERNAL_REFS
fi

if [ "$DRY_RUN" = true ]; then
  warn "--dry-run — nothing built, pulled, saved or written."
  exit 0
fi

command -v "$DOCKER" >/dev/null 2>&1 || error "'$DOCKER' not found on PATH. Set DOCKER=<cli> if you use podman/nerdctl under another name."
"$DOCKER" info >/dev/null 2>&1 || error "'$DOCKER info' failed — the container engine is not reachable."

rm -rf "$STAGING"
mkdir -p "$STAGING/images" "$STAGING/sbom" "$STAGING/compose" "$STAGING/compose/scripts" "$STAGING/k8s"

# ── Step 1 — Build the app images ───────────────────────────────────────────
# All three: the k8s manifests and docker-compose.release.yml both reference
# backend + frontend + mcp. A bundle missing mcp is an incomplete deployment.
if [ "$SKIP_BUILD" = false ]; then
  header "Step 1 — Build app images ($VERSION)"
  # Stage the client SDKs into the backend build context — backend/Dockerfile
  # does `COPY --from=builder /app/__client_sdks_staged ./client_sdks` and the
  # build fails without it (same contract as the reference K3s install/OpenShift deploys).
  STAGED_SDK="$REPO_ROOT/backend/__client_sdks_staged"
  rm -rf "$STAGED_SDK"; mkdir -p "$STAGED_SDK"
  trap 'rm -rf "$STAGED_SDK"' EXIT INT TERM
  SDK_EXCLUDES=( '.pytest_cache' '__pycache__' '*.pyc' '.venv' 'venv' 'node_modules'
                 '.tox' '.mypy_cache' '.ruff_cache' 'target' 'build' '*.egg-info'
                 '.coverage' 'htmlcov' '.DS_Store' )
  if command -v rsync >/dev/null 2>&1; then
    RSYNC_EXCLUDES=(); for e in "${SDK_EXCLUDES[@]}"; do RSYNC_EXCLUDES+=("--exclude=$e"); done
    rsync -a "${RSYNC_EXCLUDES[@]}" "$REPO_ROOT/client/" "$STAGED_SDK/"
  else
    TAR_EXCLUDES=(); for e in "${SDK_EXCLUDES[@]}"; do TAR_EXCLUDES+=("--exclude=$e"); done
    ( cd "$REPO_ROOT/client" && tar "${TAR_EXCLUDES[@]}" -cf - . ) | ( cd "$STAGED_SDK" && tar -xf - )
  fi

  log "backend  -> testlookup/backend:$VERSION"
  "$DOCKER" build -t "testlookup/backend:$VERSION"  --target production -f "$REPO_ROOT/backend/Dockerfile"  "$REPO_ROOT/backend"
  rm -rf "$STAGED_SDK"; trap - EXIT INT TERM

  log "frontend -> testlookup/frontend:$VERSION"
  "$DOCKER" build -t "testlookup/frontend:$VERSION" --target production -f "$REPO_ROOT/frontend/Dockerfile" "$REPO_ROOT/frontend"

  log "mcp      -> testlookup/mcp:$VERSION"
  "$DOCKER" build -t "testlookup/mcp:$VERSION" -f "$REPO_ROOT/mcp/Dockerfile" "$REPO_ROOT/mcp"
else
  header "Step 1 — Build app images (SKIPPED)"
  for ref in $APP_REFS; do
    "$DOCKER" image inspect "$ref" >/dev/null 2>&1 || error "--skip-build but '$ref' is not present locally."
  done
fi

# ── Step 2 — Pull the third-party images ────────────────────────────────────
if [ "$SKIP_PULL" = false ]; then
  header "Step 2 — Pull infra images"
  for ref in $INFRA_REFS; do
    log "pull $ref"
    "$DOCKER" pull "$ref" >/dev/null || error "Failed to pull $ref (the BUILD host needs internet)."
  done
else
  header "Step 2 — Pull infra images (SKIPPED)"
  for ref in $INFRA_REFS; do
    "$DOCKER" image inspect "$ref" >/dev/null 2>&1 || error "--skip-pull but '$ref' is not present locally."
  done
fi

# ── Step 3 — docker save + SBOM ─────────────────────────────────────────────
# One tar per image (rather than one combined archive): it lets the import
# script report progress per image, lets an operator load a single image, and
# lets the CI verifier load ONLY busybox first and then run the checksum
# verification inside a --network none container. The cost is duplicated base
# layers across tars; gzip on the outer tarball claws most of that back.
header "Step 3 — Save images + collect SBOMs"

HAVE_SYFT=false
command -v syft >/dev/null 2>&1 && HAVE_SYFT=true
[ "$HAVE_SYFT" = true ] || warn "syft not found on PATH — see the SBOM note in the bundle README."

: > "$STAGING/images.list"
IMAGE_JSON=""
for ref in $ALL_REFS; do
  archive_ref="$(manifest_archive_ref "$ref")"
  if [ "$archive_ref" != "$ref" ]; then
    source_id="$("$DOCKER" image inspect --format '{{.Id}}' "$ref")" || error "Pinned image $ref is missing"
    [ -n "$source_id" ] || error "Pinned image $ref has no local image ID"
    "$DOCKER" tag "$source_id" "$archive_ref" || error "Could not tag the pinned image $ref for offline use"
  fi
  slug="$(manifest_ref_slug "$ref")"
  tar_rel="images/${slug}.tar"
  log "save $ref -> $tar_rel"
  "$DOCKER" save -o "$STAGING/$tar_rel" "$archive_ref" || error "docker save failed for $ref"
  [ -s "$STAGING/$tar_rel" ] || error "docker save produced an empty tar for $ref"

  # images.list is what import-bundle.sh reads — plain "<tar>\t<ref>" so the
  # import side needs no JSON parser.
  printf '%s\t%s\n' "$tar_rel" "$archive_ref" >> "$STAGING/images.list"

  size="$(wc -c < "$STAGING/$tar_rel" | tr -d '[:space:]')"
  sha="$(SHA_CMD "$STAGING/$tar_rel")"
  image_id="$("$DOCKER" image inspect --format '{{.Id}}' "$ref" 2>/dev/null || echo unknown)"
  repo_digest="$("$DOCKER" image inspect --format '{{if .RepoDigests}}{{index .RepoDigests 0}}{{end}}' "$ref" 2>/dev/null || true)"
  [ -n "$repo_digest" ] || repo_digest="none (built locally or pulled without a digest)"

  role="app"; case "$ref" in testlookup/*) role="app" ;; *) role="infra" ;; esac

  # ── SBOM, honestly ────────────────────────────────────────────────────────
  # `docker save` carries image layers + config. It does NOT carry the
  # BuildKit SBOM/provenance attestations that .github/workflows/release.yml
  # produces (`sbom: true`) — those live in the REGISTRY manifest list, not in
  # the saved tar. So:
  #   1. syft on the build host -> a real SPDX SBOM per image (preferred)
  #   2. otherwise -> an explicit "unavailable" record with the reason.
  # We never imply an SBOM exists when it does not.
  if [ "$HAVE_SYFT" = true ]; then
    if syft "${DOCKER}:${archive_ref}" -o spdx-json > "$STAGING/sbom/${slug}.spdx.json" 2>/dev/null \
       || syft "$ref" -o spdx-json > "$STAGING/sbom/${slug}.spdx.json" 2>/dev/null; then
      sbom_json="{\"status\":\"present\",\"tool\":\"syft\",\"format\":\"spdx-json\",\"file\":\"sbom/${slug}.spdx.json\"}"
    else
      rm -f "$STAGING/sbom/${slug}.spdx.json"
      sbom_json="{\"status\":\"unavailable\",\"reason\":\"syft is installed but failed to scan this image\"}"
      warn "syft failed for $ref — recorded as unavailable"
    fi
  else
    sbom_json="{\"status\":\"unavailable\",\"reason\":\"syft was not installed on the build host; docker save does not carry BuildKit SBOM attestations (they live in the registry manifest, see .github/workflows/release.yml)\"}"
  fi

  entry="{\"ref\":\"$ref\",\"archive_ref\":\"$archive_ref\",\"role\":\"$role\",\"file\":\"$tar_rel\",\"bytes\":$size,\"sha256\":\"$sha\",\"image_id\":\"$image_id\",\"repo_digest\":\"$repo_digest\",\"sbom\":$sbom_json}"
  if [ -z "$IMAGE_JSON" ]; then IMAGE_JSON="    $entry"; else IMAGE_JSON="$IMAGE_JSON,
    $entry"; fi
done

# ── Step 4 — Compose files ──────────────────────────────────────────────────
header "Step 4 — Compose files"
cp "$REPO_ROOT/docker-compose.release.yml" "$STAGING/compose/"
cp "$REPO_ROOT/docker-compose.airgap.yml"  "$STAGING/compose/"
cp "$REPO_ROOT/.env.example"               "$STAGING/compose/" 2>/dev/null || warn ".env.example not found — operators must supply their own .env"
cp "$REPO_ROOT/scripts/gen-dev-env.sh"     "$STAGING/compose/scripts/" 2>/dev/null || true
cp "$REPO_ROOT/scripts/init-db.sql"        "$STAGING/compose/scripts/"
log "compose/: release + airgap override + .env.example + init-db.sql"
if [ "$WITH_TELEMETRY" = true ]; then
  mkdir -p "$STAGING/compose/infra" "$STAGING/compose/scripts/monitoring"
  # Only the committed configuration is eligible for an offline package.
  # Operator receiver credentials, local overrides and data directories may
  # live alongside it and must never be copied from the working tree.
  git -C "$REPO_ROOT" archive "$GIT_SHA" infra/monitoring docker-compose.objectives.yml | tar -xf - -C "$STAGING/compose"
  cp "$REPO_ROOT/scripts/monitoring/configure_alerting.py" "$STAGING/compose/scripts/monitoring/"
  cp "$REPO_ROOT/docker-compose.monitoring-auth.yml" "$STAGING/compose/"
  for overlay in monitoring telemetry alerting; do
    file="docker-compose.$overlay.yml"
    sed -E 's|^([[:space:]]*image:[[:space:]]+)([^[:space:]@]+)@sha256:[a-f0-9]{64}$|\1localhost/testlookup-telemetry/\2|' \
      "$REPO_ROOT/$file" > "$STAGING/compose/$file"
  done
  : > "$STAGING/compose/telemetry-prerequisites.list"
  for ref in $TELEMETRY_EXTERNAL_REFS; do
    printf '%s\t%s\n' "$ref" "$(manifest_archive_ref "$ref")" >> "$STAGING/compose/telemetry-prerequisites.list"
  done
  log "compose/: attached private telemetry overlays, image aliases, and monitoring configuration"
fi

# ── Step 5 — Kubernetes manifests ───────────────────────────────────────────
# The openshift-artifactory overlay is the air-gap-ready one: its images: block
# re-points EVERY image (app + infra) at a single registry placeholder. We
# render it with the placeholders INTACT — import-bundle.sh substitutes them,
# exactly like openshiftsetup/deploy-openshift-artifactory.sh does, so the
# air-gapped side needs no kustomize.
header "Step 5 — Render k8s manifests"
K8S_STATUS='{"status":"unavailable","reason":"not rendered"}'
if [ "$SKIP_K8S" = true ]; then
  K8S_STATUS='{"status":"unavailable","reason":"--skip-k8s-render was passed"}'
  warn "--skip-k8s-render — the bundle ships the raw overlay only."
else
  RENDER_CMD=""
  if command -v kustomize >/dev/null 2>&1; then RENDER_CMD="kustomize build"
  elif command -v kubectl >/dev/null 2>&1;   then RENDER_CMD="kubectl kustomize"
  fi
  if [ -n "$RENDER_CMD" ] && $RENDER_CMD "$REPO_ROOT/k8s/overlays/openshift-artifactory" > "$STAGING/k8s/testlookup-airgap.yaml" 2>/dev/null; then
    log "k8s/testlookup-airgap.yaml rendered with ${RENDER_CMD%% *} (placeholders intact)"
    K8S_STATUS="{\"status\":\"present\",\"file\":\"k8s/testlookup-airgap.yaml\",\"renderer\":\"${RENDER_CMD%% *}\",\"overlay\":\"k8s/overlays/openshift-artifactory\"}"
  else
    rm -f "$STAGING/k8s/testlookup-airgap.yaml"
    warn "No working kustomize/kubectl — shipping complete raw sources for import-bundle.sh to copy into its generated output tree."
    K8S_STATUS='{"status":"unavailable","reason":"neither kustomize nor kubectl was available on the build host"}'
  fi
fi
# Always ship the raw overlay plus every relative base/component resource it
# references, so import-bundle.sh can make a complete generated fallback tree.
mkdir -p "$STAGING/k8s/overlay"
cp -r "$REPO_ROOT/k8s/base"                             "$STAGING/k8s/base"
mkdir -p "$STAGING/k8s/components"
cp -r "$REPO_ROOT/k8s/components/backup"                "$STAGING/k8s/components/backup"
cp -r "$REPO_ROOT/k8s/components/colocated-data-stores" "$STAGING/k8s/components/colocated-data-stores"
cp -r "$REPO_ROOT/k8s/overlays/openshift-artifactory/." "$STAGING/k8s/overlay/"
# The overlay lives one level closer to these trees in the flattened bundle.
if [ -f "$STAGING/k8s/overlay/kustomization.yaml" ]; then
  sed -i.bak \
    -e 's|- \.\./\.\./base|- ../base|' \
    -e 's|- \.\./\.\./components/|- ../components/|' \
    "$STAGING/k8s/overlay/kustomization.yaml"
  rm -f "$STAGING/k8s/overlay/kustomization.yaml.bak"
fi
find "$STAGING/k8s" -name '*.deploy-bak' -delete 2>/dev/null || true

# ── Step 6 — Import script, manifest, README ────────────────────────────────
header "Step 6 — Import script + MANIFEST.json + README"
cp "$REPO_ROOT/scripts/release/import-bundle.sh" "$STAGING/import-bundle.sh"
chmod +x "$STAGING/import-bundle.sh" 2>/dev/null || true
cp "$REPO_ROOT/scripts/prepare-live-fanout-cutover.sh" "$STAGING/prepare-live-fanout-cutover.sh"
chmod +x "$STAGING/prepare-live-fanout-cutover.sh" 2>/dev/null || true
cp "$REPO_ROOT/scripts/run-k8s-migrations.sh" "$STAGING/run-k8s-migrations.sh"
chmod +x "$STAGING/run-k8s-migrations.sh" 2>/dev/null || true
cp "$REPO_ROOT/deploy/images.manifest.txt" "$STAGING/images.manifest.txt"
if [ -n "$RELEASE_MANIFEST" ]; then
  cp "$RELEASE_MANIFEST" "$STAGING/release-manifest.json"
  printf '%b' "$EXTERNAL_IMAGE_ROWS" > "$STAGING/external-images.list"
fi
# Licence texts travel with the redistributed software (Apache-2.0 §4).
for f in LICENSE NOTICE THIRD_PARTY_NOTICES.md; do
  if [ -f "$REPO_ROOT/$f" ]; then cp "$REPO_ROOT/$f" "$STAGING/$f"; else warn "$f not found in the repo — not shipped in the bundle"; fi
done

# External prerequisites as a JSON array of strings (refs carry no quotes).
EXTERNAL_JSON=""
for ref in $EXTERNAL_REFS; do
  if [ -z "$EXTERNAL_JSON" ]; then EXTERNAL_JSON="\"$ref\""; else EXTERNAL_JSON="$EXTERNAL_JSON, \"$ref\""; fi
done
EXTERNAL_MD=""
EXTERNAL_IMAGE_JSON=""
if [ -n "$EXTERNAL_IMAGE_ROWS" ]; then
  while IFS=$'\t' read -r component ref source_ref registry_ref; do
    [ -n "${component:-}" ] || continue
    entry="{\"component\":\"$component\",\"ref\":\"$ref\",\"source_ref\":\"$source_ref\"}"
    [ -z "$EXTERNAL_IMAGE_JSON" ] || EXTERNAL_IMAGE_JSON="$EXTERNAL_IMAGE_JSON, "
    EXTERNAL_IMAGE_JSON="$EXTERNAL_IMAGE_JSON$entry"
    EXTERNAL_MD="${EXTERNAL_MD}* \`$ref\`, locked by the release to \`$source_ref\`
"
  done < <(printf '%b' "$EXTERNAL_IMAGE_ROWS")
else
  for ref in $EXTERNAL_REFS; do EXTERNAL_MD="${EXTERNAL_MD}* \`$ref\` (custom bundle; supply and authenticate your own immutable identity)
"; done
fi
[ -n "$EXTERNAL_MD" ] || EXTERNAL_MD="* (none)
"
TELEMETRY_EXTERNAL_JSON=""
for ref in $TELEMETRY_EXTERNAL_REFS; do
  [ -z "$TELEMETRY_EXTERNAL_JSON" ] || TELEMETRY_EXTERNAL_JSON="$TELEMETRY_EXTERNAL_JSON, "
  TELEMETRY_EXTERNAL_JSON="$TELEMETRY_EXTERNAL_JSON\"$ref\""
done

SBOM_MODE="unavailable"; [ "$HAVE_SYFT" = true ] && SBOM_MODE="syft"
cat > "$STAGING/MANIFEST.json" <<JSON
{
  "schema_version": 1,
  "bundle": "$BUNDLE_NAME",
  "version": "$VERSION",
  "created_at": "$CREATED_AT",
  "git_sha": "$GIT_SHA",
  "includes_llm_images": $WITH_LLM,
  "includes_telemetry_images": $WITH_TELEMETRY,
  "app_image_tag": "$VERSION",
  "registry_layout": {
    "infra": "<registry>/<image>:<tag>",
    "app": "<registry>/testlookup/<name>:$VERSION"
  },
  "sbom_mode": "$SBOM_MODE",
  "k8s_manifests": $K8S_STATUS,
  "release_manifest": $RELEASE_MANIFEST_JSON,
  "external_prerequisites": [$EXTERNAL_JSON],
  "external_prerequisite_images": [$EXTERNAL_IMAGE_JSON],
  "telemetry_external_prerequisites": [$TELEMETRY_EXTERNAL_JSON],
  "images": [
$IMAGE_JSON
  ]
}
JSON
python3 -c "import json,sys;json.load(open(sys.argv[1]))" "$STAGING/MANIFEST.json" 2>/dev/null \
  || python -c "import json,sys;json.load(open(sys.argv[1]))" "$STAGING/MANIFEST.json" 2>/dev/null \
  || warn "Could not validate MANIFEST.json (no python on PATH) — check it by hand."

cat > "$STAGING/README.md" <<README
# TestLookup offline install bundle — $VERSION

Created: \`$CREATED_AT\` · source commit: \`$GIT_SHA\`

What TestLookup needs to run with **no internet access**: its container images
(except the external prerequisites listed below), the Kubernetes manifests, the
Compose files, and the import script.

## Contents

| Path | What |
|---|---|
| \`images/*.tar\` | one \`docker save\` archive per image |
| \`images.list\` | \`<tar>\\t<image ref>\` — what \`import-bundle.sh\` reads |
| \`images.manifest.txt\` | the source-of-truth image manifest this was built from |
| \`release-manifest.json\` | official release identity, including external prerequisite digests (official bundles) |
| \`external-images.list\` | exact external source refs used by the import instructions (official bundles) |
| \`MANIFEST.json\` | image list + sha256 + image ids + **per-image SBOM status** |
| \`checksums.sha256\` | checksum of every other file in the bundle |
| \`compose/\` | \`docker-compose.release.yml\` + \`docker-compose.airgap.yml\` + \`.env.example\` |
| \`k8s/testlookup-airgap.yaml\` | rendered manifests, registry/storage placeholders intact |
| \`k8s/base/\`, \`k8s/components/\`, \`k8s/overlay/\` | complete checksummed Kustomize inputs; the importer renders only an external generated copy |
| \`sbom/\` | SPDX SBOMs, **when the build host had \`syft\`** (see below) |
| \`import-bundle.sh\` | verify → load → retag → (optional) push → next steps |
| \`LICENSE\`, \`NOTICE\`, \`THIRD_PARTY_NOTICES.md\` | licence texts for TestLookup and the software it ships |

## Not in this bundle — mirror these yourself

The deployment also needs the image(s) below, which this bundle does **not**
redistribute (licence: MongoDB Community Server is SSPL-1.0). For an official
bundle, authenticate \`release-manifest.json\`, copy the exact digest below
with \`skopeo copy --all --preserve-digests\`, and verify that digest in your
registry before you start the stack:

${EXTERNAL_MD}
\`MANIFEST.json\` lists the catalogue tags under \`external_prerequisites\`
and the release-bound identities under \`external_prerequisite_images\`.

## Quick start (after publisher authentication)

This README is inside the tarball and cannot authenticate the tarball that
contained it. Before extraction, verify the outer archive against your
publisher's signature with a trust root provisioned independently of the
transfer. For official releases, follow \`user-guide/air-gapped-install.md\` and
verify the release's signed provenance. A checksum delivered beside an artifact
detects corruption; it does not establish who published the artifact.

\`\`\`bash
tar xzf ${BUNDLE_NAME}.tar.gz && cd $BUNDLE_NAME
./import-bundle.sh --verify-only                       # checksums only
./import-bundle.sh --registry registry.internal --push # load, retag, push
\`\`\`

Generated Kubernetes files are written beside the extracted bundle under
\`../${BUNDLE_NAME}.generated/k8s/\`; checksummed files in this directory stay
unchanged, so rerunning with different render options verifies the same inputs.

Then follow the printed next steps for your target (Compose / Kubernetes /
OpenShift). Full procedure: \`user-guide/air-gapped-install.md\` in the repo.

## SBOM status — read this

This bundle's SBOM mode is **\`$SBOM_MODE\`**.

* \`syft\` — every image has a real SPDX SBOM under \`sbom/\`, generated on the
  build host. \`MANIFEST.json\` points at the file for each image.
* \`unavailable\` — **there are no SBOMs in this bundle.** The published GHCR
  images carry BuildKit SBOM + provenance attestations, but those live in the
  *registry manifest list*, and \`docker save\` does not copy them into the tar.
  \`MANIFEST.json\` records \`"sbom": {"status":"unavailable", ...}\` per image
  rather than pretending otherwise. To get SBOMs, install
  [syft](https://github.com/anchore/syft) on the build host and rebuild the
  bundle, or pull the attestation from the registry while still connected:
  \`docker buildx imagetools inspect <ref> --format '{{json .SBOM}}'\`.

Image \`sha256\` values in \`MANIFEST.json\` are checksums **of the tar files**;
\`image_id\` is the image config digest reported by the container engine.
README

# ── Step 7 — Checksums ──────────────────────────────────────────────────────
header "Step 7 — checksums.sha256"
# The file list is written OUTSIDE the staging tree: a scratch file created
# inside it would be picked up by its own `find` and then checksummed into a
# manifest that references a file the bundle does not ship — which fails
# verification on the customer's machine, not here.
FILELIST="$(mktemp 2>/dev/null || echo "${TMPDIR:-/tmp}/testlookup-bundle-$$.list")"
( cd "$STAGING" && find . -type f ! -name 'checksums.sha256' | sed 's|^\./||' | LC_ALL=C sort ) > "$FILELIST"
: > "$STAGING/checksums.sha256"
while IFS= read -r f; do
  [ -n "$f" ] || continue
  printf '%s  %s\n' "$(SHA_CMD "$STAGING/$f")" "$f" >> "$STAGING/checksums.sha256"
done < "$FILELIST"
rm -f "$FILELIST"
log "checksummed $(wc -l < "$STAGING/checksums.sha256" | tr -d '[:space:]') files"

# ── Step 8 — Tarball ────────────────────────────────────────────────────────
header "Step 8 — Tarball"
mkdir -p "$OUTPUT_DIR"
rm -f "$TARBALL"
TAR_FLAGS=( -cf - -C "$OUTPUT_DIR" "$BUNDLE_NAME" )
# GNU tar: stable member order + fixed mtime/ownership. gzip -n drops the
# gzip-header timestamp. Both are no-ops for correctness, so they are
# feature-detected rather than required.
if tar --version 2>/dev/null | grep -qi 'gnu tar'; then
  TAR_FLAGS=( --sort=name --owner=0 --group=0 --numeric-owner --mtime="$CREATED_AT" "${TAR_FLAGS[@]}" )
fi
if command -v gzip >/dev/null 2>&1; then
  tar "${TAR_FLAGS[@]}" | gzip -n -9 > "$TARBALL"
else
  tar -czf "$TARBALL" -C "$OUTPUT_DIR" "$BUNDLE_NAME"
fi
BUNDLE_SHA="$(SHA_CMD "$TARBALL")"
printf '%s  %s\n' "$BUNDLE_SHA" "${BUNDLE_NAME}.tar.gz" > "${TARBALL}.sha256"

[ "$KEEP_STAGING" = true ] || rm -rf "$STAGING"

header "Done"
echo "  bundle : $TARBALL"
echo "  size   : $(du -h "$TARBALL" 2>/dev/null | cut -f1 || wc -c < "$TARBALL") "
echo "  sha256 : $BUNDLE_SHA  (also in ${TARBALL}.sha256)"
echo ""
echo "  SECURITY: the checksum is not publisher authentication."
echo "  Sign custom builds with your organisation's artifact identity before transfer."
echo "  On the receiving side, authenticate the tarball against a separately"
echo "  provisioned trust root before running checksum, tar, or import commands."
echo "  Procedure: user-guide/air-gapped-install.md"
