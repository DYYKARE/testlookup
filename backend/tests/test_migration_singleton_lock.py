"""Deployment ratchets for singleton-safe Alembic execution."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
import yaml
from compose_topology_contract import load_compose_file

ROOT = Path(__file__).resolve().parents[2]
ENV = ROOT / "backend/migrations/env.py"
DOCKERFILE = ROOT / "backend/Dockerfile"
COMPOSE_PATHS = (
    ROOT / "docker-compose.yml",
    ROOT / "docker-compose.release.yml",
    ROOT / "docker-compose.dev-lite.yml",
)


LOCK_MODULE = ROOT / "backend/app/db/migration_lock.py"


def test_online_migrations_hold_a_session_lock_around_the_whole_upgrade():
    """N24: a transaction-scoped lock dies at the first autocommit_block().

    The behaviour is proven on real PostgreSQL by
    tests/integration/test_migration_singleton_lock_postgres.py; this pins
    the wiring so env.py cannot drift back to the xact lock.
    """
    source = ENV.read_text(encoding="utf-8")
    assert "pg_advisory_xact_lock" not in source
    assert source.count("async with migration_singleton_lock(") == 1

    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "run_async_migrations"
    )
    lock_block = next(
        node
        for node in ast.walk(function)
        if isinstance(node, ast.AsyncWith)
        and any(
            isinstance(item.context_expr, ast.Call)
            and getattr(item.context_expr.func, "id", None) == "migration_singleton_lock"
            for item in node.items
        )
    )
    body = "\n".join(ast.get_source_segment(source, stmt) or "" for stmt in lock_block.body)
    assert "_migrate()" in body

    lock = LOCK_MODULE.read_text(encoding="utf-8")
    # Polls: a waiter blocked in pg_advisory_lock holds a snapshot that the
    # holder's CONCURRENTLY build waits on -- an undetected deadlock.
    assert 'text("SELECT pg_try_advisory_lock(:lock_id)")' in lock
    assert 'text("SELECT pg_advisory_lock(' not in lock
    assert 'text("SELECT pg_advisory_xact_lock' not in lock
    assert 'isolation_level="AUTOCOMMIT"' in lock
    assert "ALEMBIC_ADVISORY_LOCK_ID = 6075990748104101441" in lock


def test_backend_container_entrypoints_do_not_run_schema_migrations():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    commands = [
        line
        for line in dockerfile.splitlines()
        if line.startswith("CMD ")
        and (
            "uvicorn app.main:app" in line
            or "gunicorn -c gunicorn_conf.py app.main:app" in line
        )
    ]
    assert len(commands) == 2
    assert all("alembic" not in command for command in commands)


def _environment(service: dict[str, object]) -> dict[str, str]:
    raw = service.get("environment", {})
    if isinstance(raw, dict):
        return {str(key): str(value) for key, value in raw.items()}
    return {
        item.split("=", 1)[0]: item.split("=", 1)[1]
        for item in raw
        if isinstance(item, str) and "=" in item
    }


@pytest.mark.parametrize("compose_path", COMPOSE_PATHS, ids=lambda path: path.name)
def test_compose_gates_api_on_one_bounded_migration(compose_path: Path):
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose["services"]
    migration = services["db-migrate"]
    backend = services["backend"]

    command = migration["command"]
    if compose_path.name == "docker-compose.release.yml":
        # The release stack also creates the first admin on a new database, in
        # the same bounded one-shot container and only after the migration
        # succeeded (``&&``): still exactly one ``alembic upgrade head``.
        assert command[:2] == ["sh", "-c"] and len(command) == 3, command
        steps = [step.strip() for step in command[2].split("&&")]
        assert steps == ["alembic upgrade head", "python /app/scripts/create_admin.py"]
    else:
        assert command == ["alembic", "upgrade", "head"]
    assert migration["restart"] == "no"
    assert backend["depends_on"]["db-migrate"] == {
        "condition": "service_completed_successfully"
    }
    assert "alembic" not in str(backend.get("command", ""))
    if compose_path.name == "docker-compose.release.yml":
        assert "gunicorn -c gunicorn_conf.py app.main:app" in backend["command"]

    environment = _environment(migration)
    assert environment["PG_PROCESS_ROLE"] == "operation"
    assert environment["PG_PROCESSES_PER_POD"] == "1"
    assert environment["PG_POOL_SIZE"] == "1"
    assert environment["PG_MAX_OVERFLOW"] == "0"
    assert environment["POSTGRES_HOST"] == "postgres"
    assert environment["DATABASE_URL"].startswith("postgresql+asyncpg://")
    assert migration.get("image") == backend.get("image")
    assert migration.get("build") == backend.get("build")

    assert migration["depends_on"]["postgres"] == {
        "condition": "service_healthy"
    }
    if "db-budget-check" in services:
        assert migration["depends_on"]["db-budget-check"] == {
            "condition": "service_completed_successfully"
        }


def test_restore_and_upgrade_use_the_one_shot_migration_service():
    for relative in ("scripts/ops/upgrade.sh", "scripts/ops/restore.sh"):
        script = (ROOT / relative).read_text(encoding="utf-8")
        canonical = "compose up --force-recreate --abort-on-container-exit --exit-code-from db-migrate db-migrate"
        assert script.count(canonical) == 1
        assert "compose run --rm -T db-migrate" not in script
        assert "backend alembic upgrade head" not in script


def test_kubernetes_backend_has_a_deployment_owned_runtime_command():
    deployment = yaml.safe_load((ROOT / "k8s/base/backend-deployment.yaml").read_text(encoding="utf-8"))
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    command = " ".join(container["command"] + container["args"])
    assert "gunicorn -c gunicorn_conf.py app.main:app" in command
    assert "alembic" not in command


def test_gcp_vm_migration_uses_the_same_release_image_as_backend():
    base = yaml.safe_load((ROOT / "docker-compose.release.yml").read_text(encoding="utf-8"))
    overlay = load_compose_file(ROOT / "docker-compose.gcp-vm.yml")
    assert overlay["services"]["backend"].get("build") is None
    assert overlay["services"]["db-migrate"].get("build") is None
    assert base["services"]["backend"]["image"] == base["services"]["db-migrate"]["image"]
    assert "build" not in base["services"]["backend"]
    assert "build" not in base["services"]["db-migrate"]


class _NeverLockedConnection:
    """A lock connection whose pg_try_advisory_lock always answers false."""

    def __init__(self) -> None:
        self.tries = 0
        self.closed = False
        self.statements: list[str] = []

    async def execution_options(self, **_options):
        return self

    async def scalar(self, statement, _params=None):
        self.statements.append(str(statement))
        self.tries += 1
        return False

    async def execute(self, statement, _params=None):
        self.statements.append(str(statement))

    async def close(self):
        self.closed = True


def test_a_migrator_that_never_gets_the_lock_times_out_in_seconds(monkeypatch):
    """QA M3. The only test of the timeout was an integration test: with the
    deadline check broken it polled for 1,500 s until the harness gave up. This
    one needs no database and fails in seconds if the deadline never fires."""
    import asyncio

    from app.db import migration_lock

    connection = _NeverLockedConnection()

    async def _connect():
        return connection

    async def _attempt():
        async with migration_lock.migration_singleton_lock(
            _connect, wait_seconds=0.2, poll_seconds=0.01
        ):
            pytest.fail("entered the body without the lock")

    async def _run():
        with pytest.raises(migration_lock.MigrationLockTimeout):
            await asyncio.wait_for(_attempt(), timeout=5)

    asyncio.run(_run())
    assert connection.tries >= 2, "it gave up without polling"
    assert connection.closed, "the lock connection was left open"
    assert not any("pg_advisory_unlock" in sql for sql in connection.statements), (
        "it unlocked a lock it never held"
    )


def test_the_wait_budget_comes_from_the_environment(monkeypatch):
    from app.db import migration_lock

    monkeypatch.setenv("MIGRATION_LOCK_WAIT_SECONDS", "3")
    assert migration_lock._wait_seconds_from_env() == 3.0
    monkeypatch.setenv("MIGRATION_LOCK_WAIT_SECONDS", "not-a-number")
    assert migration_lock._wait_seconds_from_env() == 1800.0
    monkeypatch.delenv("MIGRATION_LOCK_WAIT_SECONDS")
    assert migration_lock._wait_seconds_from_env() == 1800.0
