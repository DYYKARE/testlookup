"""Exercise local bootstrap verification and mocked node transfers."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tests.regression.test_k3s_site_config import BOOTSTRAP, _bash, _function, _posix, needs_bash

pytestmark = needs_bash

VERSION = "v1.34.6+k3s1"
FIXTURES = {
    "install.sh": ("K3S_INSTALLER_SHA256", b"""\
#!/bin/sh
printf '%s\\n' "$INSTALL_K3S_SKIP_DOWNLOAD" "$INSTALL_K3S_SKIP_SELINUX_RPM" \
    "$INSTALL_K3S_VERSION" "$K3S_URL" "$K3S_TOKEN" "$@" > "$INSTALL_LOG"
"""),
    "k3s-amd64": (
        "K3S_AMD64_SHA256",
        f"#!/bin/sh\nprintf '%s\\n' 'k3s version {VERSION} (fixture)'\n".encode(),
    ),
    "metallb-native.yaml": ("K3S_METALLB_SHA256", b"kind: List\nitems: []\n"),
    "cert-manager.yaml": ("K3S_CERT_MANAGER_SHA256", b"kind: List\nitems: []\n# cert-manager\n"),
}


@pytest.fixture
def bundle(tmp_path):
    directory = tmp_path / "local artifacts"
    directory.mkdir()
    scratch = tmp_path / "staging"
    scratch.mkdir()
    env = {
        "K3S_ARTIFACT_DIR": _posix(directory),
        "K3S_NODES": "control=192.0.2.10",
        "K3S_NODE_USER": "operator",
        "K3S_LB_RANGE": "192.0.2.30-192.0.2.35",
        "BOOTSTRAP_SCRIPT": _posix(BOOTSTRAP),
        "TMPDIR": _posix(scratch),
        "CALLS": _posix(tmp_path / "calls"),
    }
    for name, (variable, content) in FIXTURES.items():
        (directory / name).write_bytes(content)
        env[variable] = hashlib.sha256(content).hexdigest()
    return directory, env


def _run_preflight(tmp_path, env, options=""):
    return _bash(tmp_path, """
ssh() { echo ssh >> "$CALLS"; exit 98; }
scp() { echo scp >> "$CALLS"; exit 98; }
kubectl() { echo kubectl >> "$CALLS"; exit 98; }
ssh-keygen() { echo ssh-keygen >> "$CALLS"; }
export -f ssh scp kubectl ssh-keygen
""" + f'bash "$BOOTSTRAP_SCRIPT" {options}\n', env)


@pytest.mark.parametrize("name", FIXTURES)
@pytest.mark.parametrize("fault", ["missing", "malformed-digest", "mismatched"])
def test_invalid_local_artifacts_stop_before_ssh_or_kubectl(tmp_path, bundle, name, fault):
    directory, env = bundle
    artifact = directory / name
    if fault == "missing":
        artifact.unlink()
    elif fault == "malformed-digest":
        env[FIXTURES[name][0]] = "invalid"
    else:
        artifact.write_bytes(b"a different local fixture")
    result = _run_preflight(tmp_path, env)
    assert result.returncode == 1
    expected = {
        "missing": f"Missing or invalid local artifact: {name}",
        "malformed-digest": f"{FIXTURES[name][0]} must be a trusted lowercase SHA-256 digest",
        "mismatched": f"SHA-256 mismatch for {name}",
    }[fault]
    assert expected in result.stdout + result.stderr
    assert not Path(env["CALLS"]).exists()
    assert not list(Path(env["TMPDIR"]).iterdir())


def test_skip_prereqs_does_not_require_manifests(tmp_path, bundle):
    directory, env = bundle
    for name in ("metallb-native.yaml", "cert-manager.yaml"):
        (directory / name).unlink()
        env.pop(FIXTURES[name][0])
    result = _run_preflight(tmp_path, env, "--skip-prereqs")
    assert result.returncode == 98
    assert "ssh" in Path(env["CALLS"]).read_text().splitlines()


def _verification_helpers():
    source = BOOTSTRAP.read_text(encoding="utf-8")
    return source[source.index('ARTIFACT_STAGE=""'):source.index("# ── Preflight")]


@pytest.mark.parametrize("include_arm64", [False, True])
def test_each_node_architecture_needs_a_verified_binary(tmp_path, bundle, include_arm64):
    directory, env = bundle
    if include_arm64:
        binary = b"authenticated ARM64 test fixture"
        (directory / "k3s-arm64").write_bytes(binary)
        env["K3S_ARM64_SHA256"] = hashlib.sha256(binary).hexdigest()
    body = """
error() { printf '%s\\n' "$*" >&2; exit 1; }
SKIP_PREREQS=false
NODES_IP=(192.0.2.10 192.0.2.11)
NODES_NAME=(control agent)
nssh() { if [[ "$1" = 0 ]]; then echo x86_64; else echo aarch64; fi; }
"""
    body += _verification_helpers()
    body += 'stage_bootstrap_artifacts\nselect_node_artifacts\nprintf "%s\\n" "${NODE_ARTIFACT_ARCH[@]}"\n'
    result = _bash(tmp_path, body, env)
    if include_arm64:
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["AMD64", "ARM64"]
    else:
        assert result.returncode == 1
        assert "Missing verified K3s binary for agent (ARM64)" in result.stderr


@pytest.mark.parametrize(
    ("function", "artifact"),
    [("install_metallb", "metallb-native.yaml"), ("install_cert_manager", "cert-manager.yaml")],
)
def test_cluster_apply_reads_the_verified_staged_manifest(tmp_path, bundle, function, artifact):
    _, env = bundle
    env["MANIFEST"] = artifact
    env["APPLY_LOG"] = _posix(tmp_path / "applied")
    body = """
error() { printf '%s\\n' "$*" >&2; exit 1; }
log() { :; }
header() { :; }
SKIP_PREREQS=false
METALLB_VERSION=fixture METALLB_RANGE=fixture CERT_MANAGER_VERSION=fixture
kubectl() {
  case "$*" in
    'get ns '*) return 1 ;;
    'apply -f -') cat > "$APPLY_LOG"; return 73 ;;
    *) return 99 ;;
  esac
}
"""
    body += _verification_helpers() + _function(BOOTSTRAP, function) + "\n"
    body += 'stage_bootstrap_artifacts\nprintf "%s\\n" changed > "$K3S_ARTIFACT_DIR/$MANIFEST"\n'
    result = _bash(tmp_path, body + function + "\n", env)
    assert result.returncode == 73, result.stderr
    assert Path(env["APPLY_LOG"]).read_bytes() == FIXTURES[artifact][1]


@pytest.mark.parametrize("upload", ["intact", "changed-installer", "changed-binary", "wrong-version"])
def test_node_checks_the_transferred_files_before_running_install(tmp_path, bundle, upload):
    _, env = bundle
    env["INSTALL_LOG"] = _posix(tmp_path / "installer output")
    env["COPY_LOG"] = _posix(tmp_path / "install copy")
    env["NODE_COMMANDS"] = _posix(tmp_path / "node commands")
    env["UPLOAD"] = upload
    env["EXPECTED_VERSION"] = "v1.34.7+k3s1" if upload == "wrong-version" else VERSION
    body = """
error() { printf '%s\\n' "$*" >&2; exit 1; }
SKIP_PREREQS=false
NODES_NAME=(node)
NODES_IP=(192.0.2.10)
sudo() {
  [ "$1" = -n ] || return 99
  shift
  if [ "$1" = sh ]; then shift; bash "$@"; else "$@"; fi
}
install() {
  [ "$*" = "-m 0755 ./k3s /usr/local/bin/k3s" ] || return 99
  cat ./k3s > "$COPY_LOG"
}
export -f sudo install
nssh() {
  local command="$2"
  printf '%s\\n' "$command" >> "$NODE_COMMANDS"
  case "$command" in
    'uname -m') echo x86_64 ;;
    *'cat > '*)
      if [[ "$UPLOAD" = changed-installer && "$command" = */install.sh\\' ]] ||
         [[ "$UPLOAD" = changed-binary && "$command" = */k3s\\' ]]; then
        { cat; printf '%s\\n' '# changed in the test transport'; } | bash -c "$command"
      else
        bash -c "$command"
      fi ;;
    *) bash -c "$command" ;;
  esac
}
"""
    body += _verification_helpers()
    body += """
stage_bootstrap_artifacts
select_node_artifacts
K3S_VERSION="$EXPECTED_VERSION"
install_verified_k3s 0 'fixture-join-token' https://192.0.2.10:6443 agent --node-name=node
"""
    result = _bash(tmp_path, body, env)
    assert "fixture-join-token" not in Path(env["NODE_COMMANDS"]).read_text()
    if upload != "intact":
        assert result.returncode == 1
        assert not Path(env["INSTALL_LOG"]).exists()
        assert not Path(env["COPY_LOG"]).exists()
        return
    assert result.returncode == 0, result.stderr
    assert Path(env["INSTALL_LOG"]).read_text().splitlines() == [
        "true", "true", VERSION, "https://192.0.2.10:6443",
        "fixture-join-token", "agent", "--node-name=node",
    ]
    assert Path(env["COPY_LOG"]).read_bytes() == FIXTURES["k3s-amd64"][1]
