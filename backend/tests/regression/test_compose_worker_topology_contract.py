"""Every supported Compose topology must consume every routed Celery queue."""
from __future__ import annotations

from pathlib import Path

import pytest

from compose_topology_contract import (
    celery_worker_queues,
    live_ingest_shard_count,
    load_compose_topology,
    required_queues,
)


ROOT = Path(__file__).parents[3]

TOPOLOGIES = (
    pytest.param(("docker-compose.yml",), id="source-dev"),
    pytest.param(("docker-compose.release.yml",), id="release"),
    pytest.param(("docker-compose.dev-lite.yml",), id="dev-lite"),
    pytest.param(
        ("docker-compose.release.yml", "docker-compose.gcp-vm.yml"),
        id="gcp-release-plus-override",
    ),
    pytest.param(
        ("docker-compose.release.yml", "docker-compose.airgap.yml"),
        id="release-plus-airgap",
    ),
    pytest.param(
        ("docker-compose.release.yml", "docker-compose.demo.yml"),
        id="release-plus-public-demo",
    ),
)


@pytest.mark.parametrize("compose_files", TOPOLOGIES)
def test_supported_compose_topology_consumes_every_required_queue(compose_files):
    topology = load_compose_topology(ROOT / name for name in compose_files)
    shard_count = live_ingest_shard_count(topology, environment={})
    subscriptions = celery_worker_queues(topology)
    consumed = set().union(*subscriptions.values()) if subscriptions else set()
    missing = required_queues(shard_count) - consumed

    assert subscriptions, f"{compose_files} has no Celery worker service"
    assert not missing, (
        f"{compose_files} leaves routed queues without a consumer: {sorted(missing)}; "
        f"workers={subscriptions}, LIVE_INGEST_SHARD_COUNT={shard_count}"
    )


@pytest.mark.parametrize("compose_files", TOPOLOGIES)
def test_supported_compose_topology_aligns_shards_with_effective_environment(
    compose_files,
):
    topology = load_compose_topology(ROOT / name for name in compose_files)
    shard_count = live_ingest_shard_count(topology, environment={})
    consumed = set().union(*celery_worker_queues(topology).values())
    expected_shards = {
        f"ingestion.shard.{index}" for index in range(shard_count)
    }
    actual_shards = {
        queue for queue in consumed if queue.startswith("ingestion.shard.")
    }

    assert actual_shards == expected_shards


@pytest.mark.parametrize(
    "compose_files",
    (
        pytest.param(("docker-compose.release.yml",), id="release"),
        pytest.param(
            ("docker-compose.release.yml", "docker-compose.gcp-vm.yml"),
            id="gcp-release-plus-override",
        ),
        pytest.param(
            ("docker-compose.release.yml", "docker-compose.airgap.yml"),
            id="release-plus-airgap",
        ),
        pytest.param(
            ("docker-compose.release.yml", "docker-compose.demo.yml"),
            id="release-plus-public-demo",
        ),
    ),
)
def test_production_topologies_isolate_agent_children(compose_files):
    topology = load_compose_topology(ROOT / name for name in compose_files)
    subscriptions = celery_worker_queues(topology)

    assert subscriptions.get("worker-children") == {"agent_children"}
    assert all(
        "agent_children" not in queues
        for service, queues in subscriptions.items()
        if service != "worker-children"
    )


def test_gcp_single_vm_override_cannot_replace_authenticated_images():
    # install.sh owns image selection through docker-compose.images.yml. The
    # routing/profile overlay must not reintroduce tags or local build inputs.
    override = load_compose_topology((ROOT / "docker-compose.gcp-vm.yml",))
    services = override["services"]
    expected = {
        "postgres", "mongo", "redis", "minio",
        "db-budget-check", "minio-setup", "db-migrate", "backend", "frontend",
        "worker", "worker-children", "beat", "seed-init", "mcp", "ollama", "chromadb",
    }
    assert expected == set(services)
    assert all(service.get("image") is None and service.get("build") is None for service in services.values())
    assert services["worker"]["profiles"] == ["async"]
    assert services["worker-children"]["profiles"] == ["async"]
    assert services["beat"]["profiles"] == ["async"]


def test_negative_shard_count_fails_closed(tmp_path):
    compose = tmp_path / "compose.yml"
    compose.write_text(
        "services:\n  backend:\n    environment:\n"
        "      LIVE_INGEST_SHARD_COUNT: '-1'\n",
        encoding="utf-8",
    )
    topology = load_compose_topology((compose,))

    with pytest.raises(AssertionError, match="non-negative"):
        live_ingest_shard_count(topology, environment={})


def test_runtime_probe_task_is_registered_by_production_worker():
    from app.worker.celery_app import celery_app
    from scripts.verify_compose_queues import PROBE_TASK

    assert PROBE_TASK in celery_app.tasks
