"""The disposable stack's data-store images fall back to a digest-pinned mirror.

Both 0.1.1 campaign attempts (run 46293775305, 2026-11-29) blocked every journey: ECR
Public refused the Postgres and MongoDB pulls with "toomanyrequests: Data limit
exceeded" from the shared runner IPs.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import ephemeral

PG = ephemeral.INFRASTRUCTURE["postgres"]
MONGO = ephemeral.INFRASTRUCTURE["mongo"]
VALKEY = ephemeral.INFRASTRUCTURE["redis"]
VERSITY = ephemeral.INFRASTRUCTURE["minio"]
BACKEND = "ghcr.io/test-intelligence/testlookup/backend@sha256:" + "a" * 64


def _compose(tmp_path, images):
    services = {name: {"image": ref} for name, ref in images.items()}
    services["backend"] = {"image": BACKEND}
    (tmp_path / "compose.json").write_text(json.dumps({"services": services}), encoding="utf-8")


def _runner(refused):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert command[1] == "pull" and kwargs.get("check") is False
        return SimpleNamespace(returncode=1 if command[2] in refused else 0)

    return run, calls


def _images(tmp_path):
    return {n: s["image"] for n, s in json.loads((tmp_path / "compose.json").read_text())["services"].items()}


@pytest.mark.parametrize("reference, mirror", [
    (PG, "mirror.gcr.io/library/postgres@sha256:" + PG.split("@sha256:")[1]),
    (MONGO, "mirror.gcr.io/library/mongo@sha256:" + MONGO.split("@sha256:")[1]),
    (VALKEY, "mirror.gcr.io/valkey/valkey@sha256:" + VALKEY.split("@sha256:")[1]),
    (VERSITY, None),  # ghcr.io has no mirror here
    ("public.ecr.aws/docker/library/postgres:16", None),  # a tag is not the same bytes everywhere
])
def test_only_digest_references_have_a_mirror_and_keep_their_digest(reference, mirror):
    assert ephemeral.mirror_of(reference) == mirror


def test_a_refused_registry_falls_back_to_the_same_digest_on_the_mirror(tmp_path):
    _compose(tmp_path, dict(ephemeral.INFRASTRUCTURE))
    run, calls = _runner(refused={PG, MONGO})

    used = ephemeral.pull_infrastructure(tmp_path, "podman", run=run)

    images = _images(tmp_path)
    assert images["postgres"] == ephemeral.mirror_of(PG)
    assert images["mongo"] == ephemeral.mirror_of(MONGO)
    assert images["redis"] == VALKEY and images["minio"] == VERSITY  # pulled from the primary
    assert images["backend"] == BACKEND  # candidate images are not touched
    assert used[PG].split("@")[1] == PG.split("@")[1]
    assert [c[2] for c in calls] == [PG, ephemeral.mirror_of(PG), MONGO, ephemeral.mirror_of(MONGO), VALKEY, VERSITY]


def test_a_working_registry_is_not_rewritten(tmp_path):
    _compose(tmp_path, dict(ephemeral.INFRASTRUCTURE))
    run, calls = _runner(refused=set())

    ephemeral.pull_infrastructure(tmp_path, "podman", run=run)

    assert _images(tmp_path) | {"backend": None} == dict(ephemeral.INFRASTRUCTURE) | {"backend": None}
    assert len(calls) == 4


def test_when_both_refuse_the_reference_is_left_for_compose_to_report(tmp_path):
    _compose(tmp_path, {"postgres": PG})
    run, _ = _runner(refused={PG, ephemeral.mirror_of(PG)})

    assert ephemeral.pull_infrastructure(tmp_path, "podman", run=run) == {}
    assert _images(tmp_path)["postgres"] == PG
