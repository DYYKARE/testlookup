"""The container that reads and rewrites the object-store volume is pinned and confined.

``backup.sh`` and ``restore.sh`` ran ``busybox`` with no tag and no digest,
pulled from Docker Hub at first use, with the whole object-store volume
mounted (read-write, with ``rm -rf``, on restore).
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OPS = ROOT / "scripts" / "ops"
LIB = (OPS / "lib.sh").read_text(encoding="utf-8")


def _volume_helper_run(script: str) -> str:
    text = (OPS / script).read_text(encoding="utf-8")
    match = re.search(r"^docker run --rm(?:.*\\\n)+.*\n", text, re.MULTILINE)
    assert match, script
    return match.group(0)


def test_the_default_helper_image_is_the_digest_in_the_image_manifest() -> None:
    default = re.search(r'VOLUME_HELPER_IMAGE="\$\{TL_VOLUME_HELPER_IMAGE:-([^}]+)\}"', LIB)
    assert default, "lib.sh no longer defines VOLUME_HELPER_IMAGE"
    image = default.group(1)
    assert re.fullmatch(r"busybox:[\d.]+@sha256:[0-9a-f]{64}", image), image
    manifest = (ROOT / "deploy" / "images.manifest.txt").read_text(encoding="utf-8")
    assert image in manifest, "the helper image is not one the release authenticates"


def test_neither_script_runs_an_image_by_bare_name() -> None:
    for script in ("backup.sh", "restore.sh"):
        run = _volume_helper_run(script)
        assert '"$VOLUME_HELPER_IMAGE"' in run, script
        assert not re.search(r"^\s*busybox\b", run, re.MULTILINE), script


def test_the_helper_has_no_network_and_only_the_capabilities_it_needs() -> None:
    backup, restore = _volume_helper_run("backup.sh"), _volume_helper_run("restore.sh")
    for run in (backup, restore):
        assert "--network none" in run and "--cap-drop ALL" in run
        assert "--security-opt no-new-privileges" in run
    assert re.findall(r"--cap-add (\w+)", backup) == ["DAC_READ_SEARCH"]
    assert sorted(re.findall(r"--cap-add (\w+)", restore)) == ["CHOWN", "DAC_OVERRIDE", "FOWNER"]
    assert ":/data:ro" in backup and ":/backup:ro" in restore
