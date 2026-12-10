#!/usr/bin/env bash
# Install from an immutable release without cloning the repository.
# After editing this file, update the Git blob ID in README.md,
# GETTING_STARTED.md, docs/operations/deploy-compose.md and
# docs/operations/public-demo.md and docs/operations/deploy-single-vm.md.
set -euo pipefail

export GH_HOST=github.com
TL_REPOSITORY="test-intelligence/testlookup"
TL_DEMO="${TL_DEMO:-0}"
TL_GCP_VM="${TL_GCP_VM:-0}"
case "$TL_DEMO" in
  0 | 1) ;;
  *)
    printf 'error: TL_DEMO must be 0 or 1.\n' >&2
    exit 1
    ;;
esac
case "$TL_GCP_VM" in
  0 | 1) ;;
  *)
    printf 'error: TL_GCP_VM must be 0 or 1.\n' >&2
    exit 1
    ;;
esac
[ "$TL_DEMO" != 1 ] || [ "$TL_GCP_VM" != 1 ] || {
  printf 'error: TL_DEMO and TL_GCP_VM are separate deployment modes.\n' >&2
  exit 1
}

require_gh_capabilities() {
  command -v gh >/dev/null 2>&1 || {
    printf 'error: GitHub CLI is required; install a current version from https://cli.github.com/.\n' >&2
    exit 1
  }
  gh release verify-asset --help >/dev/null 2>&1 \
    && gh attestation verify --help >/dev/null 2>&1 || {
      printf "error: the installed GitHub CLI lacks 'release verify-asset' or 'attestation verify'. Ubuntu 24.04's stock gh 2.45 is unsupported; install a current gh from https://cli.github.com/.\n" >&2
      exit 1
    }
}

TL_STANDARD_RELEASE_FILTER='
  .tag_name as $tag
  | ([.assets[].name]) as $assets
  | select(
      .draft == false
      and .prerelease == false
      and .immutable == true
      and ($tag | test("^v[0-9]+\\.[0-9]+\\.[0-9]+$"))
      and (($assets | index("install.sh")) != null)
      and (($assets | index("testlookup-offline-\($tag | ltrimstr("v")).intoto.jsonl")) != null)
    )
  | .tag_name
'
TL_DEMO_RELEASE_FILTER='
  .tag_name as $tag
  | ([.assets[].name]) as $assets
  | select(
      .draft == false
      and .prerelease == false
      and .immutable == true
      and ($tag | test("^v[0-9]+\\.[0-9]+\\.[0-9]+$"))
      and (($assets | index("install.sh")) != null)
      and (($assets | index("testlookup-offline-\($tag | ltrimstr("v")).intoto.jsonl")) != null)
      and (($assets | index("SHA256SUMS")) != null)
      and (($assets | index("release-manifest.json")) != null)
      and (($assets | index("docker-compose.demo-images.yml")) != null)
      and (($assets | index("testlookup-public-demo-v1")) != null)
    )
  | .tag_name
'
TL_GCP_RELEASE_FILTER='
  .tag_name as $tag
  | ([.assets[].name]) as $assets
  | select(
      .draft == false
      and .prerelease == false
      and .immutable == true
      and ($tag | test("^v[0-9]+\\.[0-9]+\\.[0-9]+$"))
      and (($assets | index("install.sh")) != null)
      and (($assets | index("testlookup-offline-\($tag | ltrimstr("v")).intoto.jsonl")) != null)
      and (($assets | index("SHA256SUMS")) != null)
      and (($assets | index("release-manifest.json")) != null)
      and (($assets | index("docker-compose.gcp-vm.yml")) != null)
      and (($assets | index("testlookup-gcp-vm-v1")) != null)
    )
  | .tag_name
'
TL_RELEASE_FILTER="$TL_STANDARD_RELEASE_FILTER"
[ "$TL_DEMO" = 0 ] || TL_RELEASE_FILTER="$TL_DEMO_RELEASE_FILTER"
[ "$TL_GCP_VM" = 0 ] || TL_RELEASE_FILTER="$TL_GCP_RELEASE_FILTER"

require_gh_capabilities
if [ -n "${TL_INSTALLER_VERSION:-}" ]; then
  [[ "$TL_INSTALLER_VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
    printf 'error: TL_INSTALLER_VERSION must be a vX.Y.Z release tag.\n' >&2
    exit 1
  }
  TL_SELECTED="$(gh api "repos/${TL_REPOSITORY}/releases/tags/${TL_INSTALLER_VERSION}" \
    --jq "$TL_RELEASE_FILTER")" || {
    printf 'error: could not inspect %s; run gh auth login or set GH_TOKEN.\n' "$TL_INSTALLER_VERSION" >&2
    exit 1
  }
  [ "$TL_SELECTED" = "$TL_INSTALLER_VERSION" ] || {
    if [ "$TL_DEMO" = 1 ]; then
      printf 'error: %s is not an eligible immutable release with authenticated public-demo-v1 assets and checksums.\n' "$TL_INSTALLER_VERSION" >&2
    elif [ "$TL_GCP_VM" = 1 ]; then
      printf 'error: %s is not an eligible immutable release with authenticated GCP single-VM assets and checksums.\n' "$TL_INSTALLER_VERSION" >&2
    else
      printf 'error: %s is not an eligible immutable installer release with install.sh and its version-matched provenance bundle.\n' "$TL_INSTALLER_VERSION" >&2
    fi
    exit 1
  }
else
  TL_CANDIDATES="$(gh api --paginate "repos/${TL_REPOSITORY}/releases?per_page=100" \
    --jq ".[] | ${TL_RELEASE_FILTER}")" || {
    printf 'error: could not inspect TestLookup releases; run gh auth login or set GH_TOKEN.\n' >&2
    exit 1
  }
  TL_INSTALLER_VERSION="${TL_CANDIDATES%%$'\n'*}"
  [ -n "$TL_INSTALLER_VERSION" ] || {
    if [ "$TL_DEMO" = 1 ]; then
      printf 'error: no eligible immutable TestLookup release carries authenticated public-demo-v1 assets and checksums.\n' >&2
    elif [ "$TL_GCP_VM" = 1 ]; then
      printf 'error: no eligible immutable TestLookup release carries authenticated GCP single-VM assets and checksums.\n' >&2
    else
      printf 'error: no eligible immutable TestLookup release includes install.sh and its version-matched provenance bundle; use a source clone until one is published.\n' >&2
    fi
    exit 1
  }
fi
TL_BUNDLE="testlookup-offline-${TL_INSTALLER_VERSION#v}.intoto.jsonl"
TL_BOOTSTRAP="$(mktemp -d)"
trap 'rm -rf "$TL_BOOTSTRAP"' EXIT
TL_DOWNLOAD_PATTERNS=(--pattern install.sh --pattern "$TL_BUNDLE")
if [ "$TL_DEMO" = 1 ]; then
  TL_DOWNLOAD_PATTERNS+=(
    --pattern SHA256SUMS
    --pattern docker-compose.demo-images.yml
    --pattern testlookup-public-demo-v1
  )
fi
if [ "$TL_GCP_VM" = 1 ]; then
  TL_DOWNLOAD_PATTERNS+=(
    --pattern SHA256SUMS
    --pattern release-manifest.json
    --pattern docker-compose.gcp-vm.yml
    --pattern testlookup-gcp-vm-v1
  )
fi
gh release download "$TL_INSTALLER_VERSION" --repo "$TL_REPOSITORY" \
  "${TL_DOWNLOAD_PATTERNS[@]}" --dir "$TL_BOOTSTRAP" || {
    printf 'error: failed to download the authenticated installer assets for %s.\n' "$TL_INSTALLER_VERSION" >&2
    exit 1
  }

verify_release_asset() {
  local asset="$1"
  gh release verify-asset "$TL_INSTALLER_VERSION" "$TL_BOOTSTRAP/$asset" \
    --repo "$TL_REPOSITORY" || {
      printf 'error: %s failed immutable release-asset verification for %s.\n' "$asset" "$TL_INSTALLER_VERSION" >&2
      exit 1
    }
}

verify_attestation() {
  local asset="$1"
  gh attestation verify "$TL_BOOTSTRAP/$asset" \
    --repo "$TL_REPOSITORY" \
    --signer-workflow "$TL_REPOSITORY/.github/workflows/offline-bundle.yml" \
    --source-ref refs/heads/main \
    --bundle "$TL_BOOTSTRAP/$TL_BUNDLE" >/dev/null || {
      printf 'error: %s failed trusted offline-bundle.yml/main provenance verification for %s.\n' "$asset" "$TL_INSTALLER_VERSION" >&2
      exit 1
    }
}

verify_release_asset install.sh
verify_attestation install.sh

if [ "$TL_DEMO" = 1 ]; then
  for asset in SHA256SUMS docker-compose.demo-images.yml testlookup-public-demo-v1; do
    verify_release_asset "$asset"
    verify_attestation "$asset"
  done
  [ "$(tr -d '\r\n' < "$TL_BOOTSTRAP/testlookup-public-demo-v1")" = testlookup-public-demo-v1 ] || {
    printf 'error: the release demo capability marker is invalid.\n' >&2
    exit 1
  }

  TL_DEMO_PATHS=(
    docker-compose.demo.yml
    docker-compose.demo-images.yml
    deploy/demo/nginx-demo-edge.conf
    deploy/demo/cloudflared-image.txt
    scripts/demo/demo.sh
    scripts/demo/harden-host.sh
    scripts/demo/watchdog.sh
    scripts/release/install-bootstrap.sh
    testlookup-public-demo-v1
  )
  for path in "${TL_DEMO_PATHS[@]}"; do
    TL_SUM="$(tr -d '\r' < "$TL_BOOTSTRAP/SHA256SUMS" | awk -v p="$path" '
      $2 == p || $2 == ("*" p) { count += 1; digest = $1 }
      END {
        if (count != 1 || length(digest) != 64 || digest ~ /[^0-9a-f]/) exit 1
        print digest
      }
    ')" || {
      printf 'error: the authenticated checksums do not uniquely cover required demo asset %s.\n' "$path" >&2
      exit 1
    }
    case "$path" in
      docker-compose.demo-images.yml | testlookup-public-demo-v1)
        TL_GOT="$(sha256sum "$TL_BOOTSTRAP/$path" | cut -d' ' -f1)"
        [ "$TL_GOT" = "$TL_SUM" ] || {
          printf 'error: authenticated checksum mismatch for demo asset %s.\n' "$path" >&2
          exit 1
        }
        ;;
    esac
  done
  TL_TUNNEL_REF="$(awk '
    /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
    $0 == "services:" { services += 1; next }
    $0 == "  cloudflared:" { cloudflared += 1; inside = 1; next }
    inside && $1 == "image:" && NF == 2 { images += 1; image = $2; next }
    { invalid = 1 }
    END {
      if (services != 1 || cloudflared != 1 || images != 1 || invalid) exit 1
      print image
    }
  ' "$TL_BOOTSTRAP/docker-compose.demo-images.yml")" || {
    printf 'error: the authenticated demo overlay has an invalid shape.\n' >&2
    exit 1
  }
  [[ "$TL_TUNNEL_REF" =~ ^cloudflare/cloudflared:[0-9]{4}\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64}$ ]] || {
    printf 'error: the authenticated demo overlay does not pin cloudflared by sha256 digest.\n' >&2
    exit 1
  }
fi

if [ "$TL_GCP_VM" = 1 ]; then
  for asset in SHA256SUMS release-manifest.json docker-compose.gcp-vm.yml testlookup-gcp-vm-v1; do
    verify_release_asset "$asset"
    verify_attestation "$asset"
  done
  [ "$(tr -d '\r\n' < "$TL_BOOTSTRAP/testlookup-gcp-vm-v1")" = testlookup-gcp-vm-v1 ] || {
    printf 'error: the release GCP single-VM capability marker is invalid.\n' >&2
    exit 1
  }
  awk '
    $1 == "\"schema_version\":" {
      count += 1
      value = $2
      sub(/,$/, "", value)
    }
    END {
      if (count != 1 || value != 2) exit 1
      print value
    }
  ' "$TL_BOOTSTRAP/release-manifest.json" >/dev/null || {
    printf 'error: the authenticated GCP release manifest is not schema version 2.\n' >&2
    exit 1
  }
  for path in docker-compose.gcp-vm.yml testlookup-gcp-vm-v1; do
    TL_SUM="$(tr -d '\r' < "$TL_BOOTSTRAP/SHA256SUMS" | awk -v p="$path" '
      $2 == p || $2 == ("*" p) { count += 1; digest = $1 }
      END {
        if (count != 1 || length(digest) != 64 || digest ~ /[^0-9a-f]/) exit 1
        print digest
      }
    ')" || {
      printf 'error: the authenticated checksums do not uniquely cover required GCP asset %s.\n' "$path" >&2
      exit 1
    }
    TL_GOT="$(sha256sum "$TL_BOOTSTRAP/$path" | cut -d' ' -f1)"
    [ "$TL_GOT" = "$TL_SUM" ] || {
      printf 'error: authenticated checksum mismatch for GCP asset %s.\n' "$path" >&2
      exit 1
    }
  done
fi

if [ "$TL_GCP_VM" = 1 ]; then
  # Even a capability-marked installer stages and validates the complete merge
  # before the operator starts it with the documented --no-build command.
  TL_REF="$TL_INSTALLER_VERSION" TESTLOOKUP_VERSION="$TL_INSTALLER_VERSION" \
    TL_GCP_VM=1 TL_NO_UP=1 bash "$TL_BOOTSTRAP/install.sh"
else
  TL_REF="$TL_INSTALLER_VERSION" TESTLOOKUP_VERSION="$TL_INSTALLER_VERSION" \
    bash "$TL_BOOTSTRAP/install.sh"
fi
