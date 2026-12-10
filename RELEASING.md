# Releasing TestLookup

How a maintainer cuts a release. Users upgrading an install want
[UPGRADING.md](UPGRADING.md) instead.

## Versioning

- Releases are tagged `vMAJOR.MINOR.PATCH` ([Semantic Versioning](https://semver.org/)).
  The repository-root `VERSION` file holds the same number without the `v`.
- Before 1.0, a **minor** release may contain breaking changes; each one is
  listed in UPGRADING.md and the CHANGELOG. A **patch** release is a drop-in
  replacement (bug and security fixes only, no migration that cannot be rolled
  back).
- Container images are published to `ghcr.io/test-intelligence/testlookup/{backend,frontend,mcp}`.
  Every push to `main` publishes `:<commit-sha>` and `:latest`; a release adds
  the immutable `:vX.Y.Z` alias to the exact digests CI verified — the release
  never rebuilds.
- The SDKs, CLI and MCP server are released from the same commit; they are not
  published to package registries yet (install from source, see their READMEs).
  The Go module is fetched straight from this repository, so it gets its own
  tag, `client/go/vX.Y.Z` (Go's convention for a module in a subdirectory).

## Cutting a release

1. **Prepare on `main`.** Every change for the release is merged and CI is
   green for the commit you will tag.
2. **Update the changelog.** Move the `[Unreleased]` entries of
   [CHANGELOG.md](CHANGELOG.md) under `## [X.Y.Z] - YYYY-MM-DD`, leave an empty
   `[Unreleased]` section above it, and add the upgrade notes for the version to
   UPGRADING.md.
3. **Refresh the third-party notices**: `python scripts/generate_third_party_notices.py`
   (it reads the lockfiles, `scripts/license-allowlist.json` and
   `deploy/images.manifest.txt`; `--check` reports a stale file).
   **Bump `VERSION`** to `X.Y.Z` in the same pull request, and set `version`
   and `date-released` in [CITATION.cff](CITATION.cff) to match. Merge it and wait
   for CI on `main` to finish: it builds and records the image digests for that
   commit.
4. **Tag the merge commit** (an annotated, signed-off tag on a commit reachable
   from `main`):

   ```bash
   git switch main && git pull
   git tag -a vX.Y.Z -m "TestLookup vX.Y.Z"
   git tag -a client/go/vX.Y.Z -m "TestLookup Go reporter vX.Y.Z"
   git push origin vX.Y.Z client/go/vX.Y.Z
   ```

5. **Watch "Promote verified release"** (`.github/workflows/release.yml`). It
   refuses a tag that is not strict semver, not on `main`, or that disagrees
   with `VERSION`; it reuses the CI run that verified that commit
   (`require-verified-sha.yml`), scans the exact image digests with Trivy,
   keeps SBOM evidence for 90 days, and tags the digests `:vX.Y.Z`. An existing
   tag pointing at different digests fails the run instead of being moved.
   The same run starts **Release functional verification**
   (`.github/workflows/release-e2e.yml`, regression tier): the release journeys
   and a previous-build upgrade and rollback rehearsal on a disposable Podman
   stack. Promotion waits for it and for the scan, and requires a `GO` decision
   for the same manifest bytes. The decision is in that job's summary and in
   the `release-functional-evidence` artifact
   ([release checks](e2e-runner/README.md)).
   The digests carry the signed build provenance CI attached when it built them;
   check each image (`backend`, `frontend`, `mcp`) with

   ```bash
   gh attestation verify oci://ghcr.io/test-intelligence/testlookup/backend:vX.Y.Z \
     --repo test-intelligence/testlookup \
     --signer-workflow test-intelligence/testlookup/.github/workflows/ci.yml \
     --source-ref refs/heads/main
   ```

   `--repo` alone accepts a signature from any workflow run in the repository,
   including one started from a branch. `--signer-workflow` and `--source-ref`
   also require that the CI workflow signed it, in a run on `main`.
6. **Build the offline bundle** for air-gapped users: run the "Offline bundle"
   workflow (`.github/workflows/offline-bundle.yml`) with the release version
   (without the `v`):

   ```bash
   gh workflow run offline-bundle.yml -f version=X.Y.Z
   ```

   Start it on `main`, which is what the command does when no `--ref` is given.
   The workflow signs the files only on a run dispatched from `main`; a run
   from another branch builds and checks the bundle but writes no
   `.intoto.jsonl`, so it cannot be used for a release.

   It checks out `vX.Y.Z`, pulls the image digests the release promoted
   (refusing if `:vX.Y.Z` is missing or is not CI's image of the tagged
   commit), bundles them without rebuilding, and checks the import with the
   network blocked. The run's `offline-bundle` artifact (kept 30 days) holds
   `testlookup-offline-X.Y.Z.tar.gz`, its `.sha256`, the versioned `install.sh`,
   `SHA256SUMS` for the installer and the files it downloads,
   `release-manifest.json` with the exact backend, frontend and MCP digests
   authenticated against CI, `docker-compose.demo-images.yml` with the resolved
   cloudflared digest, `testlookup-public-demo-v1` as the explicit demo
   capability, `docker-compose.gcp-vm.yml` and `testlookup-gcp-vm-v1` for the
   authenticated GCP single-VM installer, and
   `testlookup-offline-X.Y.Z.intoto.jsonl`, the signed SLSA build provenance
   of those nine files. Review the tunnel digest in the generated overlay,
   then attach all ten assets to the
   **draft** GitHub release: releases are immutable once published, so a file
   left off cannot be added later.
   OpenSSF Scorecard's Signed-Releases check reads the `.intoto.jsonl` asset,
   and anyone can check a download with

   ```bash
   gh attestation verify testlookup-offline-X.Y.Z.tar.gz \
     --repo test-intelligence/testlookup \
     --signer-workflow test-intelligence/testlookup/.github/workflows/offline-bundle.yml \
     --source-ref refs/heads/main
   ```

   (add `--bundle testlookup-offline-X.Y.Z.intoto.jsonl` to check against the
   attached file instead of asking GitHub). The same command checks the
   `.sha256` file, `install.sh`, `SHA256SUMS`, `release-manifest.json`, the demo
   image overlay, the demo capability marker, the GCP override, and the GCP
   capability marker. The documented bootstrap authenticates `install.sh`
   before execution. In GCP mode, it also verifies the signed checksums,
   manifest, GCP override, and capability marker before invoking the installer.
   The installer uses the attached provenance and verifies every manifest
   digest against CI before starting Compose.
   `make offline-bundle` builds the images from source, so use it for
   testing, not for a release. Under Podman it also names the app images
   `localhost/testlookup/...`, which a Docker host cannot import.
7. **Publish the GitHub release** for the tag: the CHANGELOG section as the
   notes, the upgrade notes linked, the bundle attached.
8. **Announce** breaking changes in the release notes' first paragraph.

## Hotfixes

Fix on `main`, then release the next patch version from `main` as above. There
are no long-lived release branches before 1.0.

## Optional: batching work on a release branch

To keep CI cost down during a busy release window, feature pull requests can
target a `release/<version>` branch, where the lightweight
`.github/workflows/release-integration.yml` gate runs (fast repository guards
and the frontend type-check). One promotion pull request from
`release/<version>` to `main` then runs the full CI matrix once for the
assembled release. Branch protection should require the lightweight check on
`release/*` and the full CI checks on `main`; only `main` publishes images.

## Release checklist

- [ ] CI green on the commit to tag
- [ ] CHANGELOG section dated, `[Unreleased]` reset
- [ ] UPGRADING.md has the version's notes (or says "no action needed")
- [ ] `VERSION` matches the tag
- [ ] `CITATION.cff` has the same `version` and the release's `date-released`
- [ ] `THIRD_PARTY_NOTICES.md` regenerated (`--check` passes)
- [ ] "Promote verified release" succeeded, including a `GO` from its functional verification; `:vX.Y.Z` exists for backend, frontend and mcp
- [ ] Offline bundle built, the cloudflared digest reviewed, and all ten assets attached to the draft (the bundle and its `.sha256`, `install.sh`, `SHA256SUMS`, `release-manifest.json`, the demo overlay and capability marker, the GCP override and capability marker, and the `.intoto.jsonl` provenance)
- [ ] GitHub release published
