#!/usr/bin/env bash
# ============================================================================
# import-bundle.sh — load a TestLookup offline bundle on an air-gapped host
# ----------------------------------------------------------------------------
# Ships INSIDE the bundle (scripts/release/import-bundle.sh is the source of
# record). Runs with ZERO internet access: everything it needs is in the
# bundle directory next to it. The only network traffic it can make is the
# optional `--push` to YOUR OWN registry.
#
#   ./import-bundle.sh --verify-only
#   ./import-bundle.sh --registry registry.internal --push
#   ./import-bundle.sh --registry artifactory.example.com/testlookup-docker --push \
#       --storage-class ocs-storagecluster-ceph-rbd \
#       --apps-domain apps.ocp.example.com
#
# --registry is the registry BASE. Images land at <base>/<ref>, so
#   --registry registry.internal  ->  registry.internal/testlookup/backend:<v>
#                                     registry.internal/postgres:16-alpine
# A repository path is allowed (artifactory.example.com/testlookup-docker);
# do NOT append `/testlookup` yourself — the app refs already carry it.
#
# What it does, in order:
#   1. verify checksums.sha256 (refuses to continue on a mismatch)
#   2. `docker load` every images/*.tar listed in images.list
#   3. retag each image into <registry>/… using the bundle's naming contract:
#        infra -> <registry>/<image>:<tag>
#        app   -> <registry>/testlookup/<name>:<version>
#      (identical to openshiftsetup/mirror-images.sh, so the OpenShift overlay
#       and this bundle agree on where images live)
#   4. optionally push them to that registry
#   5. bind external prerequisites to the release-approved destination digest
#   6. substitute the *_PLACEHOLDER tokens in the rendered k8s manifest — the
#      same mechanism deploy-openshift-artifactory.sh uses — and write a
#      ready-to-apply file
#   7. print the exact next steps for Compose / Kubernetes / OpenShift
#
# Flags:
#   --registry <reg>        target registry base (required to retag/push)
#   --push                  push the retagged images
#   --username/--password   optional registry login before pushing
#   --verify-only           checksums only; load nothing
#   --load-only             load images, skip retag/push
#   --skip-verify           skip checksum verification (NOT recommended)
#   --storage-class <sc>    substitute STORAGE_CLASS_PLACEHOLDER
#   --apps-domain <d>       derive the three route hosts from one domain
#   --route-host-frontend|--route-host-api|--route-host-mcp <host>
#   --output-dir <dir>      generated files (default: sibling <bundle>.generated/)
#   --output <file>         rendered manifest (default: <output-dir>/k8s/testlookup-airgap.rendered.yaml)
#   -h | --help
#
# Container CLI: set DOCKER=podman (or any docker-compatible CLI) if needed.
# ============================================================================
set -euo pipefail

CALLER_DIR="$(pwd -P)"
BUNDLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER="${DOCKER:-docker}"

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; CYAN='\033[0;36m'; NC='\033[0m'
log()    { echo -e "${GREEN}[+]${NC} $1"; }
warn()   { echo -e "${YELLOW}[!]${NC} $1"; }
error()  { echo -e "${RED}[x]${NC} $1" >&2; exit 1; }
header() { echo -e "\n${CYAN}── $1 ─────────────────────────────────${NC}"; }
usage()  { sed -n '2,51p' "$0" | sed 's/^# \{0,1\}//'; exit 0; }

REGISTRY=""; PUSH=false; VERIFY_ONLY=false; LOAD_ONLY=false; SKIP_VERIFY=false
REG_USER=""; REG_PASS=""; STORAGE_CLASS=""; APPS_DOMAIN=""
RH_FRONTEND=""; RH_API=""; RH_MCP=""
OUTPUT_ROOT="${BUNDLE_DIR}.generated"; OUT_FILE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --registry)             REGISTRY="${2:?--registry needs a value}"; shift 2 ;;
    --push)                 PUSH=true; shift ;;
    --username)             REG_USER="${2:?}"; shift 2 ;;
    --password)             REG_PASS="${2:?}"; shift 2 ;;
    --verify-only)          VERIFY_ONLY=true; shift ;;
    --load-only)            LOAD_ONLY=true; shift ;;
    --skip-verify)          SKIP_VERIFY=true; shift ;;
    --storage-class)        STORAGE_CLASS="${2:?}"; shift 2 ;;
    --apps-domain)          APPS_DOMAIN="${2:?}"; shift 2 ;;
    --route-host-frontend)  RH_FRONTEND="${2:?}"; shift 2 ;;
    --route-host-api)       RH_API="${2:?}"; shift 2 ;;
    --route-host-mcp)       RH_MCP="${2:?}"; shift 2 ;;
    --output-dir)           OUTPUT_ROOT="${2:?--output-dir needs a value}"; shift 2 ;;
    --output)               OUT_FILE="${2:?}"; shift 2 ;;
    -h|--help)              usage ;;
    *) error "Unknown flag: $1 (try --help)" ;;
  esac
done

absolute_from_caller() {
  case "$1" in
    /*) printf '%s\n' "$1" ;;
    *)  printf '%s/%s\n' "$CALLER_DIR" "$1" ;;
  esac
}

OUTPUT_ROOT="$(absolute_from_caller "$OUTPUT_ROOT")"
if [ -n "$OUT_FILE" ]; then
  OUT_FILE="$(absolute_from_caller "$OUT_FILE")"
fi

reject_bundle_output() {
  case "$1" in
    "$BUNDLE_DIR"|"$BUNDLE_DIR"/*)
      error "Generated output must be outside the checksummed bundle tree: $1"
      ;;
  esac
}

# Reject the common in-tree forms before creating any directory. Canonical
# checks after mkdir also catch `..` and symlink aliases of the bundle.
reject_bundle_output "$OUTPUT_ROOT"
[ -z "$OUT_FILE" ] || reject_bundle_output "$OUT_FILE"

[ -f "$BUNDLE_DIR/images.list" ]       || error "images.list not found — run this from inside the unpacked bundle."
[ -f "$BUNDLE_DIR/checksums.sha256" ]  || error "checksums.sha256 not found — this does not look like a TestLookup bundle."

VERSION="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$BUNDLE_DIR/MANIFEST.json" 2>/dev/null | head -n1)"
[ -n "$VERSION" ] || VERSION="unknown"
log "Bundle version: $VERSION"

# ── Step 1 — Verify checksums ───────────────────────────────────────────────
header "Step 1 — Verify checksums"
if [ "$SKIP_VERIFY" = true ]; then
  warn "--skip-verify: bundle integrity was NOT checked. Do not do this for a production install."
else
  cd "$BUNDLE_DIR"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c checksums.sha256 --quiet || error "CHECKSUM MISMATCH — the bundle is corrupt or was modified in transit. Do not install it."
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 -c checksums.sha256 >/dev/null || error "CHECKSUM MISMATCH — the bundle is corrupt or was modified in transit. Do not install it."
  elif command -v openssl >/dev/null 2>&1; then
    # Manual loop — no `-c` mode in openssl. Same fail-closed semantics.
    bad=0
    while read -r want file; do
      got="$(openssl dgst -sha256 "$file" | awk '{print $NF}')"
      [ "$got" = "$want" ] || { echo "FAILED: $file"; bad=1; }
    done < checksums.sha256
    [ "$bad" -eq 0 ] || error "CHECKSUM MISMATCH — the bundle is corrupt or was modified in transit. Do not install it."
  else
    error "No sha256 tool (sha256sum / shasum / openssl) available. Install one, or re-run with --skip-verify if you accept an unverified bundle."
  fi
  log "All checksums match."
fi

if [ "$VERIFY_ONLY" = true ]; then
  log "--verify-only — nothing loaded."
  exit 0
fi

command -v "$DOCKER" >/dev/null 2>&1 || error "'$DOCKER' not found on PATH. Set DOCKER=<cli> for podman/nerdctl."
"$DOCKER" info >/dev/null 2>&1 || error "'$DOCKER info' failed — the container engine is not reachable."

# ── Step 2 — Load images ────────────────────────────────────────────────────
header "Step 2 — Load images"
LOADED=0
while IFS=$'\t' read -r tar_rel ref; do
  [ -n "${tar_rel:-}" ] || continue
  [ -f "$BUNDLE_DIR/$tar_rel" ] || error "Missing image archive: $tar_rel"
  log "load $ref"
  "$DOCKER" load -i "$BUNDLE_DIR/$tar_rel" >/dev/null || error "docker load failed for $tar_rel"
  LOADED=$((LOADED + 1))
done < "$BUNDLE_DIR/images.list"
log "Loaded $LOADED images. (docker load never contacts a registry — this step is fully offline.)"

if [ "$LOAD_ONLY" = true ]; then
  log "--load-only — images are in the local engine under their original names."
  exit 0
fi

# ── Step 3 — Retag into the local registry namespace ────────────────────────
if [ -z "$REGISTRY" ]; then
  warn "No --registry given: images stay under their original names."
  warn "For Kubernetes/OpenShift you need them in a registry the cluster can reach — re-run with --registry <host>[/<path>] --push."
  exit 0
fi
REGISTRY="${REGISTRY%/}"
[[ "$REGISTRY" =~ ^[A-Za-z0-9][A-Za-z0-9._:/-]*$ ]] \
  && [[ "$REGISTRY" != *"//"* ]] \
  || error "--registry must be a registry/path without a scheme, digest, whitespace, or shell metacharacters."

# All generated files live outside BUNDLE_DIR. This keeps every member named in
# checksums.sha256 byte-identical, so the same authenticated bundle can be run
# again with different storage classes or route hosts.
mkdir -p "$OUTPUT_ROOT" || error "Could not create output directory: $OUTPUT_ROOT"
if ! OUTPUT_ROOT="$(cd "$OUTPUT_ROOT" && pwd -P)"; then
  error "Could not resolve output directory: $OUTPUT_ROOT"
fi
reject_bundle_output "$OUTPUT_ROOT"
if [ -z "$OUT_FILE" ]; then
  OUT_FILE="$OUTPUT_ROOT/k8s/testlookup-airgap.rendered.yaml"
else
  OUT_PARENT="$(dirname "$OUT_FILE")"
  mkdir -p "$OUT_PARENT" || error "Could not create rendered-manifest directory: $OUT_PARENT"
  if ! OUT_PARENT="$(cd "$OUT_PARENT" && pwd -P)"; then
    error "Could not resolve rendered-manifest directory: $OUT_PARENT"
  fi
  reject_bundle_output "$OUT_PARENT"
  OUT_FILE="$OUT_PARENT/$(basename "$OUT_FILE")"
  [ ! -L "$OUT_FILE" ] || error "Refusing a symlink as --output: $OUT_FILE"
fi

# An existing hard link outside the tree could still alias a checksummed input.
# Refuse that edge case before the render redirect can truncate it.
if [ -e "$OUT_FILE" ]; then
  while read -r _ checksummed_file; do
    [ -n "${checksummed_file:-}" ] || continue
    [ ! "$OUT_FILE" -ef "$BUNDLE_DIR/$checksummed_file" ] \
      || error "Refusing to overwrite checksummed bundle input: $checksummed_file"
  done < "$BUNDLE_DIR/checksums.sha256"
fi

# Official bundles retain the external prerequisite identities from the
# schema-v2 release manifest. The outer bundle provenance authenticates these
# checksummed rows; every command below copies and deploys the same digest.
# Custom organisation-signed bundles made without a release manifest retain
# the legacy tag path for compatibility, but are clearly identified as such.
EXTERNAL_STEPS="  (none)"
MONGO_IMAGE=""
MONGO_CATALOGUE_REF=""
if [ -f "$BUNDLE_DIR/release-manifest.json" ] && [ ! -s "$BUNDLE_DIR/external-images.list" ]; then
  error "Official bundle contains release-manifest.json but no external-images.list; refusing a mutable prerequisite fallback."
fi
if [ -s "$BUNDLE_DIR/external-images.list" ]; then
  EXTERNAL_STEPS=""
  while IFS=$'\t' read -r component catalogue_ref source_ref upstream_ref extra; do
    [ -n "${component:-}" ] || continue
    [ -z "${extra:-}" ] \
      && [[ "$component" =~ ^[a-z0-9._-]+$ ]] \
      && [[ "$catalogue_ref" =~ ^[A-Za-z0-9][A-Za-z0-9._/:+-]*:[A-Za-z0-9._-]+$ ]] \
      && [[ "$source_ref" =~ ^[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[0-9a-f]{64}$ ]] \
      && [ "${source_ref%@sha256:*}" = "$catalogue_ref" ] \
      && [[ "$upstream_ref" =~ ^[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[0-9a-f]{64}$ ]] \
      && [ "${upstream_ref##*@}" = "${source_ref##*@}" ] \
      || error "Invalid external image identity in external-images.list."
    digest="${source_ref##*@}"
    catalogue_name="${catalogue_ref%:*}"
    destination_tag="${REGISTRY}/${catalogue_ref}"
    destination_ref="${REGISTRY}/${catalogue_name}@${digest}"
    if [ "$component" = mongo ]; then
      [ -z "$MONGO_IMAGE" ] || error "external-images.list contains MongoDB more than once."
      MONGO_CATALOGUE_REF="$catalogue_ref"
      MONGO_IMAGE="$destination_ref"
    fi
    warn "Not in this bundle: $catalogue_ref — copy authenticated $source_ref to $destination_ref (see next steps)."
    EXTERNAL_STEPS="${EXTERNAL_STEPS}  # ${catalogue_ref} — connected host
      set -o pipefail
      if ! gh attestation verify release-manifest.json \\
          --repo test-intelligence/testlookup \\
          --signer-workflow test-intelligence/testlookup/.github/workflows/offline-bundle.yml \\
          --source-ref refs/heads/main \\
          --bundle testlookup-offline-${VERSION}.intoto.jsonl \\
          --custom-trusted-root /path/to/trusted_root.jsonl; then
        echo \"MongoDB release-manifest publisher attestation failed; refusing source copy.\" >&2
        exit 1
      fi
      if ! release_source_ref=\"\$(jq -er --arg component \"${component}\" '.images[\$component].source_ref' release-manifest.json)\"; then
        echo \"Could not read ${component} from the authenticated release manifest; refusing source copy.\" >&2
        exit 1
      fi
      if [ \"\$release_source_ref\" != \"${source_ref}\" ]; then
        echo \"The authenticated release manifest does not match the bundled ${component} digest; refusing source copy.\" >&2
        exit 1
      fi
      if ! observed_source_digest=\"\$(skopeo inspect --raw docker://${upstream_ref} | sha256sum | awk '{print \$1}')\"; then
        echo \"Could not inspect and hash ${upstream_ref}; refusing source copy.\" >&2
        exit 1
      fi
      if [ \"\$observed_source_digest\" != \"${digest#sha256:}\" ]; then
        echo \"${upstream_ref} did not match the authenticated release digest; refusing source copy.\" >&2
        exit 1
      fi
      if ! skopeo copy --all --preserve-digests docker://${upstream_ref} oci-archive:external-${component}.oci.tar:${component}; then
        echo \"Digest-preserving ${component} source copy failed; refusing transfer.\" >&2
        exit 1
      fi
      if ! sha256sum external-${component}.oci.tar > external-${component}.oci.tar.sha256; then
        echo \"Could not checksum the ${component} transfer archive; refusing transfer.\" >&2
        exit 1
      fi
      # air-gapped host, after transfer
      if ! sha256sum -c external-${component}.oci.tar.sha256; then
        echo \"${component} transfer checksum failed; refusing destination copy.\" >&2
        exit 1
      fi
      if ! skopeo copy --all --preserve-digests oci-archive:external-${component}.oci.tar:${component} docker://${destination_tag}; then
        echo \"Digest-preserving ${component} destination copy failed; refusing deployment.\" >&2
        exit 1
      fi
      if ! skopeo inspect --raw docker://${destination_ref} >/dev/null; then
        echo \"Destination does not expose authenticated digest ${destination_ref}; refusing deployment.\" >&2
        exit 1
      fi
      echo \"Verified ${component} destination: ${destination_ref}\"
"
  done < "$BUNDLE_DIR/external-images.list"
else
  EXTERNAL_REFS=""
  if [ -f "$BUNDLE_DIR/images.manifest.txt" ]; then
    EXTERNAL_REFS="$(awk '/^[[:space:]]*#/ {next} NF == 4 && $4 == "external" {print $1}' "$BUNDLE_DIR/images.manifest.txt")"
  fi
  if [ -n "$EXTERNAL_REFS" ]; then
    EXTERNAL_STEPS=""
    for ref in $EXTERNAL_REFS; do
      warn "Custom bundle has no release digest for $ref — authenticate an immutable image under your organisation's policy."
      if [ "${ref%:*}" = mongo ]; then
        MONGO_CATALOGUE_REF="$ref"
        MONGO_IMAGE="${REGISTRY}/${ref}"
      fi
      EXTERNAL_STEPS="${EXTERNAL_STEPS}  ${ref} (custom bundle only; authenticate this prerequisite under your organisation's policy):
      docker pull ${ref} && docker save -o external.tar ${ref}
    then here:
      docker load -i external.tar && docker tag ${ref} ${REGISTRY}/${ref} && docker push ${REGISTRY}/${ref}
"
    done
  fi
fi
[ -n "$MONGO_IMAGE" ] || error "Bundle did not provide one MongoDB deployment identity."
[ -n "$MONGO_CATALOGUE_REF" ] || error "Bundle did not provide the MongoDB catalogue identity."

header "Step 3 — Retag for $REGISTRY"
RETAGGED=""
while IFS=$'\t' read -r tar_rel ref; do
  [ -n "${ref:-}" ] || continue
  # One rule for both roles — the manifest already names app images
  # `testlookup/<n>:<version>`, so prefixing the registry yields
  #   infra: <reg>/postgres:16-alpine
  #   app:   <reg>/testlookup/backend:<version>
  # which is exactly what mirror-images.sh and the OpenShift overlay expect.
  dest="${REGISTRY}/${ref}"
  "$DOCKER" tag "$ref" "$dest" || error "docker tag failed: $ref -> $dest"
  echo "    $ref  ->  $dest"
  RETAGGED="$RETAGGED $dest"
done < "$BUNDLE_DIR/images.list"

# ── Step 4 — Push ───────────────────────────────────────────────────────────
if [ "$PUSH" = true ]; then
  header "Step 4 — Push to $REGISTRY"
  REG_HOST="${REGISTRY%%/*}"
  if [ -n "$REG_USER" ] && [ -n "$REG_PASS" ]; then
    echo "$REG_PASS" | "$DOCKER" login "$REG_HOST" -u "$REG_USER" --password-stdin \
      || error "login to $REG_HOST failed."
  fi
  for dest in $RETAGGED; do
    log "push $dest"
    "$DOCKER" push "$dest" || error "push failed: $dest (check the registry is reachable and you are logged in)"
  done
else
  warn "Skipping push (--push not given). The images are retagged locally only."
fi

# ── Step 5 — Render the k8s manifests ───────────────────────────────────────
# Same placeholder-substitution contract as
# openshiftsetup/deploy-openshift-artifactory.sh: the committed manifests carry
# tokens that deliberately do not resolve, so an un-rendered apply fails at
# ImagePull instead of silently pulling from the wrong registry.
header "Step 5 — Render k8s manifests"
SRC_YAML="$BUNDLE_DIR/k8s/testlookup-airgap.yaml"

# Preserve a complete, independently renderable Kustomize source tree in the
# generated location. The bundle's own base, components, and overlay remain
# untouched and continue to match checksums.sha256 on every rerun.
GENERATED_K8S_DIR="$OUTPUT_ROOT/k8s"
GENERATED_OVERLAY_DIR="$GENERATED_K8S_DIR/overlay"
[ ! -L "$GENERATED_K8S_DIR" ] || error "Refusing a symlink as generated Kubernetes output: $GENERATED_K8S_DIR"
for source_tree in base components overlay; do
  [ -d "$BUNDLE_DIR/k8s/$source_tree" ] \
    || error "Bundle is missing required raw Kubernetes tree: k8s/$source_tree"
  target_tree="$GENERATED_K8S_DIR/$source_tree"
  [ ! -L "$target_tree" ] || error "Refusing a symlink in generated Kubernetes output: $target_tree"
  if [ -d "$target_tree" ]; then
    if ! existing_symlink="$(find "$target_tree" -type l -print -quit)"; then
      error "Could not inspect generated Kubernetes output: $target_tree"
    fi
    if [ -n "$existing_symlink" ]; then
      error "Refusing nested symlinks in generated Kubernetes output: $target_tree"
    fi
    while read -r _ checksummed_file; do
      [ -n "${checksummed_file:-}" ] || continue
      while IFS= read -r existing_output; do
        [ ! "$existing_output" -ef "$BUNDLE_DIR/$checksummed_file" ] \
          || error "Generated Kubernetes output aliases checksummed input: $checksummed_file"
      done < <(find "$target_tree" -type f)
    done < "$BUNDLE_DIR/checksums.sha256"
  fi
  mkdir -p "$target_tree"
  cp -R "$BUNDLE_DIR/k8s/$source_tree/." "$target_tree/" \
    || error "Could not copy k8s/$source_tree to generated output."
done

if [ -n "$APPS_DOMAIN" ]; then
  RH_FRONTEND="${RH_FRONTEND:-testlookup.${APPS_DOMAIN}}"
  RH_API="${RH_API:-testlookup-api.${APPS_DOMAIN}}"
  RH_MCP="${RH_MCP:-testlookup-mcp.${APPS_DOMAIN}}"
fi

if [ ! -f "$SRC_YAML" ]; then
  warn "k8s/testlookup-airgap.yaml is not in this bundle (MANIFEST.json records why)."
  warn "Render the generated sources: kubectl kustomize $GENERATED_OVERLAY_DIR > out.yaml"
  K8S_APPLY_COMMAND="kubectl apply -k ${GENERATED_OVERLAY_DIR}"
else
  mkdir -p "$(dirname "$OUT_FILE")"
  sed -e "s|ARTIFACTORY_REGISTRY_PLACEHOLDER|${REGISTRY}|g" \
      -e "s|APP_TAG_PLACEHOLDER|${VERSION}|g" \
      -e "s|MONGO_SOURCE_IMAGE_PLACEHOLDER|${MONGO_IMAGE}|g" \
      -e "s|STORAGE_CLASS_PLACEHOLDER|${STORAGE_CLASS}|g" \
      -e "s|ROUTE_HOST_FRONTEND_PLACEHOLDER|${RH_FRONTEND}|g" \
      -e "s|ROUTE_HOST_API_PLACEHOLDER|${RH_API}|g" \
      -e "s|ROUTE_HOST_MCP_PLACEHOLDER|${RH_MCP}|g" \
      "$SRC_YAML" > "$OUT_FILE"

  REMAINING="$(grep -c '_PLACEHOLDER' "$OUT_FILE" || true)"
  if [ "${REMAINING:-0}" -gt 0 ]; then
    warn "$REMAINING placeholder(s) still unresolved in $OUT_FILE"
    grep -n '_PLACEHOLDER' "$OUT_FILE" | head -10
    warn "Pass --storage-class / --apps-domain (or the --route-host-* flags) and re-run, or edit the file before applying."
  else
    log "Rendered: $OUT_FILE (no placeholders left)"
  fi
  K8S_APPLY_COMMAND="kubectl apply -f ${OUT_FILE}"
fi

# Render the generated raw fallback with the same operator choices. MongoDB's
# source name stays the catalogue identity long enough for Kustomize's images
# transformer to replace it with the authenticated destination digest below.
while IFS= read -r -d '' yaml; do
  sed -e "s|ARTIFACTORY_REGISTRY_PLACEHOLDER|${REGISTRY}|g" \
      -e "s|APP_TAG_PLACEHOLDER|${VERSION}|g" \
      -e "s|MONGO_SOURCE_IMAGE_PLACEHOLDER|${MONGO_CATALOGUE_REF}|g" \
      -e "s|STORAGE_CLASS_PLACEHOLDER|${STORAGE_CLASS}|g" \
      -e "s|ROUTE_HOST_FRONTEND_PLACEHOLDER|${RH_FRONTEND}|g" \
      -e "s|ROUTE_HOST_API_PLACEHOLDER|${RH_API}|g" \
      -e "s|ROUTE_HOST_MCP_PLACEHOLDER|${RH_MCP}|g" \
      "$yaml" > "$yaml.generated.tmp" \
    || error "Could not render generated Kubernetes source: $yaml"
  mv "$yaml.generated.tmp" "$yaml"
done < <(find "$GENERATED_K8S_DIR" -type f \( -name '*.yaml' -o -name '*.yml' \) -print0)

mongo_kustomization="$GENERATED_OVERLAY_DIR/kustomization.yaml"
[ -f "$mongo_kustomization" ] || error "Generated raw Kubernetes overlay has no kustomization.yaml."
if grep -Rq 'MONGO_SOURCE_IMAGE_PLACEHOLDER' "$GENERATED_K8S_DIR"; then
  error "Generated raw Kubernetes sources retain an unresolved MongoDB image placeholder."
fi
if [[ "$MONGO_IMAGE" == *@sha256:* ]]; then
  mongo_destination_name="${MONGO_IMAGE%@sha256:*}"
  mongo_destination_digest="${MONGO_IMAGE##*@}"
  sed "/^[[:space:]]*- name: mongo$/,/^[[:space:]]*- name:/ {
    s|newName: ${REGISTRY}/mongo|newName: ${mongo_destination_name}|
    s|newTag: \"7\"|digest: ${mongo_destination_digest}|
  }" "$mongo_kustomization" > "$mongo_kustomization.mongo.tmp"
  mv "$mongo_kustomization.mongo.tmp" "$mongo_kustomization"
  grep -Fq "digest: ${mongo_destination_digest}" "$mongo_kustomization" \
    || error "Could not bind the raw Kubernetes overlay to the MongoDB release digest."
fi
log "Generated raw Kustomize fallback: $GENERATED_OVERLAY_DIR"

# ── Step 6 — Next steps ─────────────────────────────────────────────────────
header "Next steps"
cat <<NEXT

The bundled images now live under ${REGISTRY}.

── External prerequisites (NOT in this bundle — mirror them first) ───────
${EXTERNAL_STEPS}
Pick your target:

── Docker Compose ─────────────────────────────────────────────────────────
  cd compose
  bash scripts/gen-dev-env.sh --release # or copy .env.example and fill it in
  cat >> .env <<'ENV'
  TESTLOOKUP_REGISTRY=${REGISTRY}
  TESTLOOKUP_VERSION=${VERSION}
  TESTLOOKUP_MONGO_IMAGE=${MONGO_IMAGE}
ENV
  docker compose -f docker-compose.release.yml -f docker-compose.airgap.yml up -d

  The airgap override re-points EVERY image (app + third-party) at
  \$TESTLOOKUP_REGISTRY. Without it, compose would try docker.io and fail.

── Kubernetes ─────────────────────────────────────────────────────────────
  kubectl create namespace testlookup
  kubectl -n testlookup create secret docker-registry local-registry \
      --docker-server=${REGISTRY%%/*} --docker-username=<user> --docker-password=<pass>
  kubectl -n testlookup patch serviceaccount default \
      -p '{"imagePullSecrets":[{"name":"local-registry"}]}'
  # create the testlookup-secrets Secret (see user-guide/air-gapped-install.md)
  KCLI=kubectl bash ./prepare-live-fanout-cutover.sh testlookup
  backend_image=${REGISTRY}/testlookup/backend:${VERSION}
  had_backend=0
  if kubectl -n testlookup get deployment testlookup-backend >/dev/null 2>&1; then
    had_backend=1
    bash ./run-k8s-migrations.sh testlookup "\$backend_image"
  fi
  ${K8S_APPLY_COMMAND}
  if [ "\$had_backend" -eq 0 ]; then
    bash ./run-k8s-migrations.sh testlookup "\$backend_image"
  fi

── OpenShift ──────────────────────────────────────────────────────────────
  Same ordered sequence as Kubernetes, plus:
  oc adm policy add-scc-to-user anyuid -z testlookup-anyuid -n testlookup
  oc adm policy add-scc-to-user nonroot-v2 -z default -n testlookup
  oc adm policy add-scc-to-user nonroot-v2 -z testlookup-sa -n testlookup
  Use KCLI=oc and oc in place of kubectl when running the migration helper.
  The rendered manifests already include the Routes (edge TLS + redirect).
  Re-run this script with --apps-domain <your apps domain> if the route hosts
  above still show a placeholder.

── Raw Kustomize fallback ─────────────────────────────────────────────────
  kubectl kustomize ${GENERATED_OVERLAY_DIR} > my-manifests.yaml
  # base and component resources are beside that generated overlay; the
  # checksummed sources under ${BUNDLE_DIR}/k8s remain unchanged.

Verify afterwards:  kubectl -n testlookup get pods
Full procedure:     user-guide/air-gapped-install.md
NEXT
