#!/usr/bin/env bash
# Install from an immutable release without cloning the repository.
# After editing this file, update the Git blob ID in README.md,
# GETTING_STARTED.md and docs/operations/deploy-compose.md.
set -euo pipefail

export GH_HOST=github.com
TL_REPOSITORY="test-intelligence/testlookup"
TL_RELEASE_FILTER='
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
    printf 'error: %s is not an eligible immutable installer release with install.sh and its version-matched provenance bundle.\n' "$TL_INSTALLER_VERSION" >&2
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
    printf 'error: no eligible immutable TestLookup release includes install.sh and its version-matched provenance bundle; use a source clone until one is published.\n' >&2
    exit 1
  }
fi
TL_BUNDLE="testlookup-offline-${TL_INSTALLER_VERSION#v}.intoto.jsonl"
TL_BOOTSTRAP="$(mktemp -d)"
trap 'rm -rf "$TL_BOOTSTRAP"' EXIT
gh release download "$TL_INSTALLER_VERSION" --repo test-intelligence/testlookup \
  --pattern install.sh --pattern "$TL_BUNDLE" --dir "$TL_BOOTSTRAP" || {
    printf 'error: failed to download the authenticated installer assets for %s.\n' "$TL_INSTALLER_VERSION" >&2
    exit 1
  }
gh release verify-asset "$TL_INSTALLER_VERSION" "$TL_BOOTSTRAP/install.sh" \
  --repo test-intelligence/testlookup || {
    printf 'error: install.sh failed immutable release-asset verification for %s.\n' "$TL_INSTALLER_VERSION" >&2
    exit 1
  }
gh attestation verify "$TL_BOOTSTRAP/install.sh" \
  --repo test-intelligence/testlookup \
  --signer-workflow test-intelligence/testlookup/.github/workflows/offline-bundle.yml \
  --source-ref refs/heads/main \
  --bundle "$TL_BOOTSTRAP/$TL_BUNDLE" || {
    printf 'error: install.sh failed trusted offline-bundle.yml/main provenance verification for %s.\n' "$TL_INSTALLER_VERSION" >&2
    exit 1
  }
TL_REF="$TL_INSTALLER_VERSION" TESTLOOKUP_VERSION="$TL_INSTALLER_VERSION" \
  bash "$TL_BOOTSTRAP/install.sh"
