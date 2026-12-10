"""Installing a release authenticates its files and immutable application images.

``install.sh`` downloads the Compose and public-demo files and runs some of
them, so every release publishes ``SHA256SUMS`` for exactly those files (the
"Installer checksums" step of
``.github/workflows/offline-bundle.yml``, attached to the GitHub release).

The rule: when the ref being installed is a release tag (``vX.Y.Z`` in
``TL_REF`` or ``TESTLOOKUP_VERSION``), the installer authenticates that
release's ``SHA256SUMS`` and immutable image manifest, compares every file it
fetched, verifies the complete application-and-infrastructure digest set, and
generates a Compose override BEFORE it writes into the install directory or runs anything it
downloaded. A mismatch or missing release asset stops the install. For an untagged ref
(``TL_REF=main``, the unreleased tip, only when asked for) there is nothing to
compare with, and it says so. With no ref and no version given, the installer
looks up the latest published release and installs that one, checked the same
way; when the lookup fails it stops.

No network: the fake release is a directory read through ``file://`` URLs
(``TL_RAW_BASE`` / ``TL_RELEASE_BASE``), and ``docker`` is a stub on ``PATH``.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.shell_utils import bash_environment

pytestmark = pytest.mark.regression

ROOT = Path(__file__).resolve().parents[3]
INSTALLER = ROOT / "install.sh"
TAG = "v9.9.9"
FILES = (
    "docker-compose.release.yml",
    "docker-compose.demo.yml",
    "deploy/demo/nginx-demo-edge.conf",
    "deploy/demo/cloudflared-image.txt",
    ".env.example",
    "scripts/gen-dev-env.sh",
    "scripts/init-db.sql",
    "scripts/demo/demo.sh",
    "scripts/demo/harden-host.sh",
    "scripts/demo/watchdog.sh",
    "scripts/release/install-bootstrap.sh",
)
RELEASE_FILES = ("docker-compose.demo-images.yml",)
ALL_FILES = FILES + RELEASE_FILES
GCP_FILES = ("docker-compose.gcp-vm.yml",)
SOURCE_SHA = "a" * 40
APP_COMPONENTS = ("backend", "frontend", "mcp")
INFRA_NAMES = {
    "postgres": "postgres:16-alpine",
    "valkey": "valkey/valkey:8.1-alpine",
    "mongo": "mongo:7",
    "versitygw": "ghcr.io/versity/versitygw:v1.12.0",
    "busybox": "busybox:1.36",
    "ollama": "ollama/ollama:0.40.21",
    "chroma": "chromadb/chroma:1.5.9",
}
COMPONENTS = APP_COMPONENTS + tuple(INFRA_NAMES)
DIGESTS = {component: format(index, "x") * 64 for index, component in enumerate(COMPONENTS, start=1)}
CLOUDFLARED_DIGEST = "b" * 64


def _image(component: str) -> str:
    name = (
        f"ghcr.io/test-intelligence/testlookup/{component}"
        if component in APP_COMPONENTS
        else INFRA_NAMES[component]
    )
    return f"{name}@sha256:{DIGESTS[component]}"


#: Stands in for the real generator: proves whether a downloaded script ran.
FAKE_GENERATOR = '#!/usr/bin/env bash\ncd "$(dirname "$0")/.."\necho "MARKER=the-downloaded-script-ran" > .env\n'
_TIMEOUT_S = 300  # a hang guard, not a speed bound: process start-up is slow on Windows


def _bash() -> str | None:
    candidates = [r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"] if os.name == "nt" else []
    candidates.append(shutil.which("bash") or "")
    for candidate in candidates:
        if not candidate or not Path(candidate).exists():
            continue
        try:
            probe = subprocess.run([candidate, "-c", "command -v curl >/dev/null 2>&1"], capture_output=True,
                                   timeout=60, env=bash_environment(candidate))
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            return candidate
    return None


_BASH = _bash()


def _release(
    tmp_path: Path,
    ref: str,
    *,
    sums: bool = True,
    tamper: str | None = None,
    gcp: bool = False,
    gcp_checksum: bool = True,
) -> dict[str, str]:
    """A fake repository + release under tmp_path; returns the installer's environment."""
    raw = tmp_path / "served" / "raw" / ref
    lines = []
    selected_files = FILES + (GCP_FILES if gcp else ())
    for index, relative in enumerate(selected_files):
        target = raw / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if relative.endswith("gen-dev-env.sh"):
            body = FAKE_GENERATOR
        elif relative in GCP_FILES:
            body = (ROOT / relative).read_text(encoding="utf-8")
        elif relative == "deploy/demo/cloudflared-image.txt":
            body = "cloudflare/cloudflared:2026.10.7\n"
        else:
            body = f"# released file {index}: {relative}\n"
        target.write_bytes(body.encode())
        if relative not in GCP_FILES or gcp_checksum:
            lines.append(f"{hashlib.sha256(body.encode()).hexdigest()}  {relative}\n")
        if tamper == relative:
            target.write_bytes(body.encode() + b"# changed after the release\n")
    published = tmp_path / "served" / "releases" / ref
    published.mkdir(parents=True)
    demo_overlay = (
        "services:\n"
        "  cloudflared:\n"
        f"    image: cloudflare/cloudflared:2026.10.7@sha256:{CLOUDFLARED_DIGEST}\n"
    )
    (published / "docker-compose.demo-images.yml").write_text(demo_overlay, encoding="utf-8")
    if sums:
        lines.append(
            f"{hashlib.sha256(demo_overlay.encode()).hexdigest()}  docker-compose.demo-images.yml\n"
        )
        (published / "SHA256SUMS").write_bytes("".join(lines).encode())
        manifest = {
            "schema_version": 2,
            "source_sha": SOURCE_SHA,
            "version": ref,
            "images": {
                component: {"source_ref": _image(component)}
                for component in COMPONENTS
            },
        }
        (published / "release-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        (published / f"testlookup-offline-{ref.removeprefix('v')}.intoto.jsonl").write_text(
            '{"fake":"signed provenance bundle"}\n', encoding="utf-8"
        )
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "docker").write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$FAKE_DOCKER_LOG\"\n"
        "has_gcp=0; has_override=0; is_config=0; list_images=0\n"
        "for arg in \"$@\"; do\n"
        "  case \"$arg\" in\n"
        "    *docker-compose.gcp-vm.yml) has_gcp=1 ;;\n"
        "    *docker-compose.images.yml) has_override=1 ;;\n"
        "    config) is_config=1 ;;\n"
        "    --images) list_images=1 ;;\n"
        "  esac\n"
        "done\n"
        "if [ \"$is_config\" = 1 ]; then\n"
        "  if [ \"$has_gcp\" = 1 ] && [ \"$has_override\" = 0 ]; then exit 1; fi\n"
        "  if [ \"$has_gcp\" = 1 ] && [ \"${FAKE_GCP_MERGE_FAIL:-0}\" = 1 ]; then exit 1; fi\n"
        "  if [ \"$list_images\" = 1 ]; then\n"
        f"    printf '%s\\n' 'postgres:16-alpine@sha256:{DIGESTS['postgres']}'\n"
        "  else\n"
        "    printf '%s\\n' 'services: {}'\n"
        "  fi\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (stubs / "docker").chmod(0o755)
    (stubs / "gh").write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$FAKE_GH_LOG\"\n"
        "if [ -n \"${FAKE_GH_FAIL_ON:-}\" ] && [[ \"$*\" == *\"$FAKE_GH_FAIL_ON\"* ]]; then exit 1; fi\n",
        encoding="utf-8",
    )
    (stubs / "gh").chmod(0o755)
    env = bash_environment(_BASH)
    env["PATH"] = str(stubs) + os.pathsep + env.get("PATH", "")
    env.update(
        TL_RAW_BASE=(tmp_path / "served" / "raw").as_uri(),
        TL_RELEASE_BASE=(tmp_path / "served" / "releases").as_uri(),
        TL_DIR="install",
        TL_NO_UP="1",
        FAKE_GH_LOG=str(tmp_path / "gh.log"),
        FAKE_DOCKER_LOG=str(tmp_path / "docker.log"),
    )
    for name in (
        "TL_REF", "TESTLOOKUP_VERSION", "TESTLOOKUP_IMAGE", "TL_PROFILE",
        "TL_GCP_VM", "FAKE_GCP_MERGE_FAIL",
    ):
        env.pop(name, None)
    return env


def _install(tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    if _BASH is None:
        pytest.skip("no bash with curl on this machine")
    script = INSTALLER.read_text(encoding="utf-8")
    assert "TL_RAW_BASE" in script and "TL_RELEASE_BASE" in script, (
        "install.sh cannot be pointed at a local copy, so this test will not run it "
        "(it would download from the network)"
    )
    shutil.copy(INSTALLER, tmp_path / "install.sh")
    return subprocess.run([_BASH, "install.sh"], cwd=tmp_path, env=env, capture_output=True,
                          text=True, timeout=_TIMEOUT_S)


def test_a_release_install_checks_every_file_then_runs(tmp_path):
    """Positive case, through TESTLOOKUP_VERSION alone: files and images follow the tag."""
    env = _release(tmp_path, TAG)
    env.update(TESTLOOKUP_VERSION=TAG, TL_NO_UP="0")
    result = _install(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert f"Checked {len(ALL_FILES)} downloaded files against the {TAG} SHA256SUMS" in result.stdout
    installed = tmp_path / "install"
    for relative in FILES:
        assert (installed / relative).is_file(), relative
    for relative in RELEASE_FILES:
        assert (installed / relative).is_file(), relative
    assert not (installed / GCP_FILES[0]).exists(), "ordinary releases must not require the GCP artifact"
    assert "the-downloaded-script-ran" in (installed / ".env").read_text(encoding="utf-8")
    docker_calls = (tmp_path / "docker.log").read_text(encoding="utf-8").splitlines()
    assert "compose -f docker-compose.release.yml -f docker-compose.images.yml up -d" in docker_calls


def test_an_ordinary_signed_release_keeps_legacy_manifest_and_checksum_compatibility(tmp_path):
    env = _release(tmp_path, TAG)
    env["TL_REF"] = TAG
    manifest_path = tmp_path / "served" / "releases" / TAG / "release-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schema_version"] = 1
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    result = _install(tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert f"Checked {len(ALL_FILES)} downloaded files" in result.stdout
    assert not (tmp_path / "install" / GCP_FILES[0]).exists()


def test_gcp_release_requires_and_stages_the_complete_digest_merge(tmp_path):
    env = _release(tmp_path, TAG, gcp=True)
    env.update(TL_REF=TAG, TL_GCP_VM="1")

    result = _install(tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert f"Checked {len(ALL_FILES + GCP_FILES)} downloaded files" in result.stdout
    assert "Checked the staged GCP merge and every profile" in result.stdout
    assert (tmp_path / "install" / GCP_FILES[0]).is_file()
    assert "up -d --no-build" in result.stdout
    docker_calls = (tmp_path / "docker.log").read_text(encoding="utf-8").splitlines()
    missing = [line for line in docker_calls if GCP_FILES[0] in line and "docker-compose.images.yml" not in line]
    complete = [line for line in docker_calls if GCP_FILES[0] in line and "docker-compose.images.yml" in line]
    assert missing and len(complete) == 2


def test_gcp_release_refuses_a_pre_gcp_checksum_set(tmp_path):
    env = _release(tmp_path, TAG, gcp=True, gcp_checksum=False)
    env.update(TL_REF=TAG, TL_GCP_VM="1")

    result = _install(tmp_path, env)

    assert result.returncode != 0
    assert f"do not uniquely list a lowercase SHA-256 for {GCP_FILES[0]}" in result.stderr
    assert not (tmp_path / "install" / GCP_FILES[0]).exists()


def test_gcp_merge_failure_preserves_an_existing_install(tmp_path):
    env = _release(tmp_path, TAG, gcp=True)
    env.update(TL_REF=TAG, TL_GCP_VM="1", FAKE_GCP_MERGE_FAIL="1")
    installed = tmp_path / "install"
    installed.mkdir()
    existing = installed / GCP_FILES[0]
    existing.write_text("# existing authenticated deployment\n", encoding="utf-8")

    result = _install(tmp_path, env)

    assert result.returncode != 0
    assert "do not render together" in result.stderr
    assert existing.read_text(encoding="utf-8") == "# existing authenticated deployment\n"
    assert not (installed / "scripts").exists()


def test_gcp_release_rejects_a_pre_schema_two_manifest(tmp_path):
    env = _release(tmp_path, TAG, gcp=True)
    env.update(TL_REF=TAG, TL_GCP_VM="1")
    manifest_path = tmp_path / "served" / "releases" / TAG / "release-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schema_version"] = 1
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    result = _install(tmp_path, env)

    assert result.returncode != 0
    assert "not schema version 2" in result.stderr
    assert not (tmp_path / "install" / GCP_FILES[0]).exists()


def test_a_release_uses_only_authenticated_digest_refs_for_every_release_service(tmp_path):
    env = _release(tmp_path, TAG)
    env["TL_REF"] = TAG
    result = _install(tmp_path, env)
    assert result.returncode == 0, result.stderr

    override = yaml.safe_load((tmp_path / "install" / "docker-compose.images.yml").read_text(encoding="utf-8"))
    release = yaml.safe_load((ROOT / "docker-compose.release.yml").read_text(encoding="utf-8"))
    expected_components = {}
    for service, definition in release["services"].items():
        image_ref = definition.get("image", "")
        for component in APP_COMPONENTS:
            if f"/{component}:${{TESTLOOKUP_VERSION:-latest}}" in image_ref:
                expected_components[service] = component
    expected_components.update({
        "postgres": "postgres",
        "mongo": "mongo",
        "redis": "valkey",
        "minio": "versitygw",
        "ollama": "ollama",
        "chromadb": "chroma",
    })
    assert set(override["services"]) == set(expected_components), (
        "every tag-addressed release service in the Compose file needs a digest override"
    )
    for service, component in expected_components.items():
        assert override["services"][service]["image"] == _image(component)
    assert all("@sha256:" in service["image"] for service in override["services"].values())

    demo_override = yaml.safe_load(
        (tmp_path / "install" / "docker-compose.demo-images.yml").read_text(encoding="utf-8")
    )
    assert demo_override == {
        "services": {
            "cloudflared": {
                "image": f"cloudflare/cloudflared:2026.10.7@sha256:{CLOUDFLARED_DIGEST}"
            }
        }
    }

    checks = (tmp_path / "gh.log").read_text(encoding="utf-8")
    assert "attestation verify" in checks
    assert "SHA256SUMS" in checks and "release-manifest.json" in checks
    for component in APP_COMPONENTS:
        assert f"oci://ghcr.io/test-intelligence/testlookup/{component}@sha256:{DIGESTS[component]}" in checks
    assert f"--source-digest {SOURCE_SHA}" in checks


def test_a_manifest_without_trusted_provenance_stops_before_installing_or_running(tmp_path):
    env = _release(tmp_path, TAG)
    env["TL_REF"] = TAG
    env["FAKE_GH_FAIL_ON"] = "release-manifest.json"
    result = _install(tmp_path, env)
    assert result.returncode != 0
    assert "image manifest does not have trusted TestLookup release provenance" in result.stderr
    assert not (tmp_path / "install" / ".env").exists()
    assert not (tmp_path / "install" / "scripts").exists()
    assert not (tmp_path / "install" / "docker-compose.images.yml").exists()


def test_a_signed_tag_only_tunnel_overlay_stops_before_installing(tmp_path):
    env = _release(tmp_path, TAG)
    env["TL_REF"] = TAG
    published = tmp_path / "served" / "releases" / TAG
    overlay = published / "docker-compose.demo-images.yml"
    tag_only = "services:\n  cloudflared:\n    image: cloudflare/cloudflared:2026.10.7\n"
    overlay.write_text(tag_only, encoding="utf-8")
    sums = published / "SHA256SUMS"
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256(tag_only.encode()).hexdigest()}  docker-compose.demo-images.yml"
            if line.endswith("  docker-compose.demo-images.yml") else line
            for line in sums.read_text(encoding="utf-8").splitlines()
        ) + "\n",
        encoding="utf-8",
    )

    result = _install(tmp_path, env)

    assert result.returncode != 0
    assert "does not pin the reviewed cloudflared source by sha256 digest" in result.stderr
    assert not (tmp_path / "install" / "docker-compose.demo-images.yml").exists()
    assert not (tmp_path / "install" / ".env").exists()


def test_an_incomplete_signed_image_set_stops_before_installing_or_running(tmp_path):
    env = _release(tmp_path, TAG)
    env["TL_REF"] = TAG
    manifest_path = tmp_path / "served" / "releases" / TAG / "release-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["images"].pop("postgres")
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    result = _install(tmp_path, env)

    assert result.returncode != 0
    assert "exactly ten application and infrastructure image references" in result.stderr
    assert not (tmp_path / "install" / ".env").exists()
    assert not (tmp_path / "install" / "docker-compose.images.yml").exists()


def test_a_custom_registry_keeps_the_authenticated_digests(tmp_path):
    env = _release(tmp_path, TAG)
    env["TL_REF"] = TAG
    env["TESTLOOKUP_IMAGE"] = "registry.example:5000/team/testlookup"
    result = _install(tmp_path, env)
    assert result.returncode == 0, result.stderr

    services = yaml.safe_load(
        (tmp_path / "install" / "docker-compose.images.yml").read_text(encoding="utf-8")
    )["services"]
    assert services["backend"]["image"] == (
        f"registry.example:5000/team/testlookup/backend@sha256:{DIGESTS['backend']}"
    )
    assert services["frontend"]["image"].endswith(f"/frontend@sha256:{DIGESTS['frontend']}")
    assert services["mcp"]["image"].endswith(f"/mcp@sha256:{DIGESTS['mcp']}")
    for service, component in (("postgres", "postgres"), ("mongo", "mongo"), ("redis", "valkey"),
                               ("minio", "versitygw"), ("ollama", "ollama"), ("chromadb", "chroma")):
        assert services[service]["image"] == _image(component)


def test_release_files_and_requested_image_release_must_match(tmp_path):
    env = _release(tmp_path, TAG)
    env["TL_REF"] = TAG
    env["TESTLOOKUP_VERSION"] = "v9.9.8"
    result = _install(tmp_path, env)
    assert result.returncode != 0
    assert "must match the release files" in result.stderr
    assert not (tmp_path / "install").exists()


def test_an_unsupported_gh_stops_before_installing(tmp_path):
    env = _release(tmp_path, TAG)
    env["TL_REF"] = TAG
    env["FAKE_GH_FAIL_ON"] = "release verify-asset --help"

    result = _install(tmp_path, env)

    assert result.returncode != 0
    assert "stock gh 2.45 is unsupported" in result.stderr
    assert not (tmp_path / "install").exists()
    assert "attestation verify" not in (tmp_path / "gh.log").read_text(encoding="utf-8")


def test_a_changed_file_stops_the_install_before_anything_runs(tmp_path):
    env = _release(tmp_path, TAG, tamper="scripts/gen-dev-env.sh")
    env["TL_REF"] = TAG
    earlier = tmp_path / "install" / "docker-compose.release.yml"
    earlier.parent.mkdir()
    earlier.write_text("# an earlier install\n", encoding="utf-8")
    result = _install(tmp_path, env)
    assert result.returncode != 0
    assert "checksum mismatch for scripts/gen-dev-env.sh" in result.stderr
    assert not (tmp_path / "install" / ".env").exists(), "the downloaded script ran before the check"
    assert not (tmp_path / "install" / "scripts").exists(), "an unverified file was installed"
    assert earlier.read_text(encoding="utf-8") == "# an earlier install\n", "the earlier install was overwritten"


def test_a_release_without_published_checksums_is_refused(tmp_path):
    env = _release(tmp_path, TAG, sums=False)
    env["TL_REF"] = TAG
    result = _install(tmp_path, env)
    assert result.returncode != 0
    assert "could not download the checksums" in result.stderr
    assert not (tmp_path / "install" / ".env").exists()
    assert not (tmp_path / "install" / "scripts").exists()


def test_the_unreleased_tip_installs_only_when_named_and_says_it_is_not_verified(tmp_path):
    env = _release(tmp_path, "main", sums=False)
    env["TL_REF"] = "main"
    result = _install(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert "no checksum is available for an untagged ref (main)" in result.stderr
    assert (tmp_path / "install" / ".env").exists()
    assert "TESTLOOKUP_VERSION=latest " in result.stdout


# Security review 2026-11-20, TL-06: with nothing set, the installer took its
# files from the tip of main, unchecked, and ran the `latest` images. The
# default is now the latest published release, files and images together.


def _latest(tmp_path: Path, env: dict[str, str], answer: str | None) -> None:
    """Point the latest-release lookup at a local file (or at nothing)."""
    api = tmp_path / "served" / "latest.json"
    if answer is not None:
        api.write_text(answer, encoding="utf-8")
    env["TL_LATEST_RELEASE_URL"] = api.as_uri()


def test_the_default_install_is_the_latest_release_checked_and_pinned(tmp_path):
    env = _release(tmp_path, TAG)
    _latest(tmp_path, env, '{\n  "url": "x",\n  "tag_name": "%s",\n  "name": "TestLookup"\n}\n' % TAG)
    result = _install(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert f"Latest release: {TAG}" in result.stdout
    assert f"Checked {len(ALL_FILES)} downloaded files against the {TAG} SHA256SUMS" in result.stdout
    assert "docker compose -f docker-compose.release.yml -f docker-compose.images.yml" in result.stdout
    assert f"TESTLOOKUP_VERSION={TAG} " not in result.stdout, "release startup must use digests, not the tag"
    assert "untagged ref" not in result.stderr


@pytest.mark.parametrize("answer", [
    None,                                         # the lookup fails (offline, rate limited)
    '{"message": "API rate limit exceeded"}',     # an answer without a release
    '{"tag_name": "main"}',                       # an answer that is not a release tag
    '{"tag_name": "v1.2.3; rm -rf ~"}',
], ids=["lookup-fails", "no-tag", "branch-name", "not-a-version"])
def test_without_a_known_latest_release_nothing_is_installed(tmp_path, answer):
    """It stops; it does not fall back to main by itself."""
    env = _release(tmp_path, "main", sums=False)
    _latest(tmp_path, env, answer)
    result = _install(tmp_path, env)
    assert result.returncode != 0
    assert "could not find the latest TestLookup release" in result.stderr
    assert "TL_REF=main" in result.stderr, "the message must say how to install the tip on purpose"
    assert not (tmp_path / "install" / ".env").exists()
    assert not (tmp_path / "install" / "scripts").exists()


def test_an_image_tag_that_is_not_a_release_keeps_the_unverified_files_of_main(tmp_path):
    env = _release(tmp_path, "main", sums=False)
    env["TESTLOOKUP_VERSION"] = "0123abc"
    _latest(tmp_path, env, None)  # must not be asked: a failing lookup would stop the install
    result = _install(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert "no checksum is available for an untagged ref (main)" in result.stderr
    assert "TESTLOOKUP_VERSION=0123abc " in result.stdout


def test_the_installer_checks_the_files_the_release_publishes_checksums_for():
    """The names in install.sh and in the workflow's SHA256SUMS step are the same list."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/offline-bundle.yml").read_text(encoding="utf-8"))
    steps = [step for job in workflow["jobs"].values() for step in job.get("steps", [])]
    sums_step = next(step["run"] for step in steps if "> dist/SHA256SUMS" in step.get("run", ""))
    for relative in FILES:
        assert relative in sums_step, f"the release does not publish a checksum for {relative}"
    for relative in RELEASE_FILES:
        assert relative in sums_step, f"the release does not publish a checksum for {relative}"
    for relative in GCP_FILES:
        assert relative in sums_step, f"the GCP release does not publish a checksum for {relative}"
    script = INSTALLER.read_text(encoding="utf-8")
    for relative in FILES:
        assert f'"{relative}"' in script, f"install.sh does not authenticate {relative}"
    for relative in RELEASE_FILES:
        assert f'"{relative}"' in script, f"install.sh does not authenticate {relative}"
    for relative in GCP_FILES:
        assert f'GCP_COMPOSE_FILE="{relative}"' in script
    assert 'FILES+=("$GCP_COMPOSE_FILE")' in script
    assert 'REF="${TL_REF:-}"' in script and 'REF="$(latest_release_tag)"' in script, (
        "the default ref is the latest published release, never a branch"
    )
