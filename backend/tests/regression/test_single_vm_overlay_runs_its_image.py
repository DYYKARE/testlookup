"""The single-VM topology inherits release images and never host source.

The supported merge is release configuration, GCP routing/profile behavior,
then install.sh's generated digest override. The GCP file deliberately owns no
image identity and resets every inherited application build, so it cannot
bypass authenticated release selection.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from compose_topology_contract import _load_document, _merge_mapping, load_compose_topology

pytestmark = pytest.mark.regression

ROOT = Path(__file__).resolve().parents[3]
FILES = (ROOT / "docker-compose.release.yml", ROOT / "docker-compose.gcp-vm.yml")
APP_SERVICES = {
    "db-budget-check", "minio-setup", "db-migrate", "backend", "worker",
    "worker-children", "beat", "seed-init", "frontend", "mcp",
}
RUNTIME_SERVICES = APP_SERVICES | {"postgres", "mongo", "redis", "minio", "ollama", "chromadb"}


def _bind_sources(service: dict) -> list[str]:
    sources = []
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            if volume.get("type") == "bind":
                sources.append(str(volume.get("source", "")))
            continue
        source = str(volume).split(":")[0]
        if source.startswith((".", "/", "~")):
            sources.append(source)
    return sources


def test_no_production_application_service_builds_or_mounts_host_source():
    services = load_compose_topology(FILES)["services"]
    assert APP_SERVICES <= set(services)
    assert all(service.get("build") is None for service in services.values())
    mounted = {
        name: _bind_sources(services[name])
        for name in APP_SERVICES
        if _bind_sources(services[name])
    }
    assert not mounted, f"the single-VM release still runs application services on host files: {mounted}"


def test_release_plus_gcp_merge_requires_the_generated_image_override():
    services = load_compose_topology(FILES)["services"]
    unresolved = {
        name for name in RUNTIME_SERVICES
        if not services[name].get("image") and not services[name].get("build")
    }
    assert unresolved == RUNTIME_SERVICES


def test_legacy_source_plus_gcp_merge_fails_without_release_images():
    services = load_compose_topology((ROOT / "docker-compose.yml", FILES[1]))["services"]
    assert all(services[name].get("build") is None for name in APP_SERVICES)
    unresolved = {
        name for name in APP_SERVICES
        if not services[name].get("image") and not services[name].get("build")
    }
    assert {"backend", "frontend", "db-migrate", "worker", "worker-children", "beat"} <= unresolved


def test_gcp_override_owns_only_routing_and_profiles():
    services = load_compose_topology((ROOT / "docker-compose.gcp-vm.yml",))["services"]
    assert set(services) == RUNTIME_SERVICES
    assert all(service.get("image") is None and service.get("build") is None for service in services.values())
    assert all("volumes" not in service for service in services.values())
    assert services["worker"]["profiles"] == ["async"]
    assert services["worker-children"]["profiles"] == ["async"]
    assert services["beat"]["profiles"] == ["async"]


def test_release_data_volumes_survive_the_gcp_merge():
    services = load_compose_topology(FILES)["services"]
    expected = {
        "postgres": "/var/lib/postgresql/data",
        "mongo": "/data/db",
        "redis": "/data",
        "minio": "/data",
    }
    for name, target in expected.items():
        assert any(str(volume).endswith(f":{target}") for volume in services[name]["volumes"])


def test_the_loader_merges_volumes_the_way_compose_does():
    base = _load_document("services: {app: {volumes: ['./src:/app', 'data:/data']}}")
    plain = _merge_mapping(base, _load_document("services: {app: {volumes: []}}"))
    assert plain["services"]["app"]["volumes"] == ["./src:/app", "data:/data"]
    replaced = _merge_mapping(base, _load_document("services: {app: {volumes: ['./other:/app']}}"))
    assert replaced["services"]["app"]["volumes"] == ["./other:/app", "data:/data"]
    reset = _merge_mapping(base, _load_document("services: {app: {volumes: !reset []}}"))
    assert reset["services"]["app"]["volumes"] == []
    override = _merge_mapping(base, _load_document("services: {app: {volumes: !override ['x:/x']}}"))
    assert override["services"]["app"]["volumes"] == ["x:/x"]
