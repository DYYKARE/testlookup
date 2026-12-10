"""Regression tests for the image-manifest drift guard (US-13.1).

Run:  python -m pytest scripts/release/test_image_drift.py -v

Two jobs:
  1. pin the *live* repository — every deployment surface agrees with
     deploy/images.manifest.txt right now;
  2. prove the guard actually fails when a surface drifts. A guard that can
     only pass is a guard that will silently rot, which is precisely how the
     compose/k8s/mirror-script image lists diverged in the first place.

Each drift test copies the handful of real files the checker reads into a
tmp_path, mutates one of them, and asserts the specific error surfaces.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_image_drift import (  # noqa: E402
    check,
    check_latest_tags,
    load_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

COPIED_FILES = (
    "deploy/images.manifest.txt",
    "docker-compose.yml",
    "docker-compose.release.yml",
    "docker-compose.dev-lite.yml",
    "docker-compose.airgap.yml",
    "openshiftsetup/mirror-images.sh",
    "openshiftsetup/deploy-openshift-artifactory.sh",
)
COPIED_TREES = ("k8s",)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A minimal copy of the real repo containing only what the checker reads."""
    for rel in COPIED_FILES:
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)
    for rel in COPIED_TREES:
        shutil.copytree(REPO_ROOT / rel, tmp_path / rel)
    return tmp_path


def _sub(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"fixture text not found in {path}: {old!r}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def _joined(errors: list[str]) -> str:
    return "\n".join(errors)


# ── 1. The live repo ────────────────────────────────────────────────────────


def test_live_repo_has_no_image_drift():
    assert check(REPO_ROOT) == []


def test_live_repo_has_no_floating_compose_tags():
    assert check_latest_tags(REPO_ROOT) == []


def test_manifest_shape():
    rows = load_manifest(REPO_ROOT / "deploy" / "images.manifest.txt")
    app = {r.name for r in rows if r.role == "app"}
    # worker/beat/seed-init reuse the backend image — exactly three app images.
    assert app == {"testlookup/backend", "testlookup/frontend", "testlookup/mcp"}
    core = {r.ref for r in rows if r.bundle == "core"}
    # Everything a default `make offline-bundle` must carry.
    assert "postgres:16-alpine" in core
    assert "busybox:1.36" in core
    # One object-storage server tag for every surface: versitygw (Apache-2.0)
    # replaced PGSTY Silo + mc (AGPL-3.0); buckets come from s3_setup.py.
    s3 = sorted(r.ref for r in rows if r.name == "ghcr.io/versity/versitygw")
    assert s3 == ["ghcr.io/versity/versitygw:v1.12.0"]
    assert "valkey/valkey:8.1-alpine" in core
    for gone in ("redis", "pgsty/silo", "pgsty/mc", "minio/minio", "minio/mc"):
        assert not [r.ref for r in rows if r.name == gone], f"{gone} may not come back"
    # MongoDB (SSPL-1.0) is a referenced prerequisite, never bundled.
    mongo = [r for r in rows if r.name == "mongo"]
    assert [(r.ref, r.bundle, r.surfaces) for r in mongo] == [("mongo:7", "external", ("compose", "k8s"))]
    # The optional LLM images are opt-in, never core.
    llm = {r.ref for r in rows if r.bundle == "llm"}
    assert llm == {"ollama/ollama:0.40.21", "chromadb/chroma:1.5.9"}


def test_unknown_bundle_class_is_refused(tmp_path: Path):
    manifest = tmp_path / "images.manifest.txt"
    manifest.write_text("postgres:16-alpine  infra  compose,k8s  sometimes\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="unknown bundle class"):
        load_manifest(manifest)


# ── 2. Drift is actually detected ───────────────────────────────────────────


def test_compose_tag_bump_without_manifest_update_fails(repo: Path):
    _sub(repo / "docker-compose.yml", "postgres:16-alpine", "postgres:17-alpine")
    errors = _joined(check(repo))
    assert "postgres:17-alpine" in errors
    assert "images.manifest.txt" in errors


def test_k8s_base_names_the_published_ghcr_images():
    """F-03 / R4 gap 3: the base pulls the images CI publishes, never the
    unclaimed Docker Hub name ``testlookup/<component>``."""
    base = REPO_ROOT / "k8s" / "base"
    refs = [
        line.split("image:", 1)[1].strip()
        for path in sorted(base.glob("*.yaml"))
        for line in path.read_text(encoding="utf-8").splitlines()
        if "/backend:" in line or "/frontend:" in line or "/mcp:" in line
    ]
    assert refs, "no app image lines found under k8s/base"
    for ref in refs:
        assert ref.startswith("ghcr.io/test-intelligence/testlookup/"), ref


def test_app_image_under_another_registry_in_k8s_fails(repo: Path):
    _sub(
        repo / "k8s" / "base" / "mcp-deployment.yaml",
        "ghcr.io/test-intelligence/testlookup/mcp:",
        "docker.io/testlookup/mcp:",
    )
    errors = _joined(check(repo))
    assert "docker.io/testlookup/mcp" in errors


def test_k8s_tag_bump_without_manifest_update_fails(repo: Path):
    _sub(
        repo / "k8s/overlays/openshift-artifactory/infra-postgres.yaml",
        "postgres:16-alpine",
        "postgres:17-alpine",
    )
    errors = _joined(check(repo))
    assert "postgres:17-alpine" in errors
    assert "surface 'k8s'" in errors


def test_manifest_entry_nothing_references_fails(repo: Path):
    manifest = repo / "deploy/images.manifest.txt"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + "\nnobody/uses-me:1.0   infra  compose,k8s   core\n",
        encoding="utf-8",
    )
    errors = _joined(check(repo))
    assert "nobody/uses-me:1.0" in errors
    assert "no compose file" in errors


def test_airgap_override_missing_a_service_fails(repo: Path):
    _sub(
        repo / "docker-compose.airgap.yml",
        "  redis:\n    image: ${TESTLOOKUP_REGISTRY:?TESTLOOKUP_REGISTRY must be set}/valkey/valkey:8.1-alpine\n",
        "",
    )
    errors = _joined(check(repo))
    assert "valkey/valkey:8.1-alpine" in errors
    assert "docker.io" in errors, "the operator must be told what actually breaks"


def test_airgap_override_must_still_repoint_the_external_mongo(repo: Path):
    """Mongo is not bundled, but the override must still send it to the local
    registry the operator mirrored it into — never to docker.io."""
    _sub(
        repo / "docker-compose.airgap.yml",
        "  mongo:\n    image: ${TESTLOOKUP_MONGO_IMAGE:?TESTLOOKUP_MONGO_IMAGE must be a private repository@sha256 ref (see user-guide/air-gapped-install.md)}\n",
        "",
    )
    errors = _joined(check(repo))
    assert "mongo:7" in errors and "docker.io" in errors


def test_openshift_mongo_must_keep_the_digest_rendering_placeholder(repo: Path):
    _sub(
        repo / "k8s/overlays/openshift-artifactory/infra-mongo.yaml",
        "image: MONGO_SOURCE_IMAGE_PLACEHOLDER",
        "image: mongo:7",
    )
    errors = _joined(check(repo))
    assert "MONGO_SOURCE_IMAGE_PLACEHOLDER" in errors


def test_openshift_overlay_missing_a_remap_fails(repo: Path):
    _sub(
        repo / "k8s/overlays/openshift-artifactory/kustomization.yaml",
        '  - name: busybox\n    newName: ARTIFACTORY_REGISTRY_PLACEHOLDER/busybox\n    newTag: "1.36"\n',
        "",
    )
    errors = _joined(check(repo))
    assert "busybox:1.36" in errors
    assert "does NOT remap" in errors


def test_openshift_overlay_real_app_tag_fails(repo: Path):
    _sub(
        repo / "k8s/overlays/openshift-artifactory/kustomization.yaml",
        "    newName: ARTIFACTORY_REGISTRY_PLACEHOLDER/testlookup/backend\n    newTag: APP_TAG_PLACEHOLDER",
        "    newName: ARTIFACTORY_REGISTRY_PLACEHOLDER/testlookup/backend\n    newTag: 0.1.0",
    )
    errors = _joined(check(repo))
    assert "APP_TAG_PLACEHOLDER" in errors


def test_hardcoded_infra_images_in_mirror_script_fails(repo: Path):
    script = repo / "openshiftsetup/mirror-images.sh"
    _sub(
        script,
        'INFRA_IMAGES="${INFRA_IMAGES:-$(printf \'%s\\n\' "$SIGNED_INFRA" | tr \'\\n\' \' \')}"',
        'INFRA_IMAGES="postgres:16-alpine valkey/valkey:8.1-alpine"',
    )
    errors = _joined(check(repo))
    assert "hardcoded INFRA_IMAGES" in errors


def test_script_not_sourcing_the_manifest_fails(repo: Path):
    script = repo / "openshiftsetup/mirror-images.sh"
    script.write_text(
        script.read_text(encoding="utf-8").replace("image-manifest.sh", "somewhere-else.sh"),
        encoding="utf-8",
    )
    errors = _joined(check(repo))
    assert "does not source" in errors


def test_mirror_without_signed_digest_inventory_fails(repo: Path):
    script = repo / "openshiftsetup/mirror-images.sh"
    _sub(script, "--kind infrastructure", "--kind application")
    _sub(script, "--kind infrastructure", "--kind application")

    errors = _joined(check(repo))

    assert "validated release manifest" in errors


def test_mirror_without_release_attestation_check_fails(repo: Path):
    script = repo / "openshiftsetup/mirror-images.sh"
    _sub(script, "gh attestation verify", "gh attestation inspect")

    errors = _joined(check(repo))

    assert "authenticate the release manifest" in errors


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("skopeo copy --all --preserve-digests", "skopeo copy"),
        ("skopeo inspect --raw", "skopeo inspect"),
    ],
)
def test_mirror_without_digest_preservation_or_destination_verification_fails(
    repo: Path, old: str, new: str
):
    script = repo / "openshiftsetup/mirror-images.sh"
    _sub(script, old, new)
    _sub(script, old, new)

    errors = _joined(check(repo))

    assert "preserve complete manifest indexes" in errors


def test_openshift_release_render_must_keep_destination_digests(repo: Path):
    script = repo / "openshiftsetup/deploy-openshift-artifactory.sh"
    _sub(
        script,
        'MIGRATION_IMAGE="${RELEASE_PULL_REFS[backend]}"',
        'MIGRATION_IMAGE="${ARTIFACTORY_PULL_REGISTRY}/testlookup/backend:${APP_TAG}"',
    )

    errors = _joined(check(repo))

    assert "overlay and migration" in errors


# ── 3. Floating tags ────────────────────────────────────────────────────────


def test_latest_tag_in_any_compose_file_fails(repo: Path):
    _sub(repo / "docker-compose.dev-lite.yml", "ghcr.io/versity/versitygw:v1.12.0", "ghcr.io/versity/versitygw:latest")
    errors = _joined(check_latest_tags(repo))
    assert "floating ':latest'" in errors


def test_untagged_image_in_compose_fails(repo: Path):
    _sub(repo / "docker-compose.dev-lite.yml", "image: mongo:7", "image: mongo")
    errors = _joined(check_latest_tags(repo))
    assert "unpinned image" in errors


def test_compose_image_reset_is_a_directive_not_a_reference(repo: Path):
    overlay = repo / "docker-compose.gcp-vm.yml"
    overlay.write_text(
        'services:\n'
        '  backend:\n    image: !reset null # cleared by the overlay\n'
        '  mcp:\n    image: "!reset null"\n',
        encoding="utf-8",
    )
    errors = check_latest_tags(repo)
    assert len(errors) == 1
    assert "docker-compose.gcp-vm.yml:5: unpinned image" in errors[0]


def test_interpolated_release_tag_is_not_flagged(repo: Path):
    # docker-compose.release.yml legitimately ends app image lines with
    # `:${TESTLOOKUP_VERSION:-latest}` — a deploy-time choice, not a pin bug.
    assert check_latest_tags(repo) == []
    assert "TESTLOOKUP_VERSION:-latest" in (repo / "docker-compose.release.yml").read_text(
        encoding="utf-8"
    )
