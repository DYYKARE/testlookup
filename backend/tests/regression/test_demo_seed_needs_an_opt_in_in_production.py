"""The demo seed scripts do not touch a production database unless asked to.

Both ship in the release image and create sign-in accounts with known
passwords. One mistaken command on a real install added those accounts.
"""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "backend" / "scripts"
GUARD = "_refuse_in_production_without_opt_in"


def _guard(script: str):
    """The guard function of a seed script, without importing the script."""
    tree = ast.parse((SCRIPTS / script).read_text(encoding="utf-8"))
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == GUARD)
    namespace: dict = {"os": os, "sys": sys}
    exec(compile(ast.Module(body=[function], type_ignores=[]), script, "exec"), namespace)  # noqa: S102
    return namespace[GUARD]


@pytest.mark.parametrize("script", ["seed_dev_data.py", "seed_data.py"])
@pytest.mark.parametrize("environment", ["production", "staging", "Production"])
def test_production_and_staging_are_refused(monkeypatch, capsys, script: str, environment: str) -> None:
    monkeypatch.setenv("APP_ENV", environment)
    monkeypatch.delenv("TL_ALLOW_DEMO_SEED", raising=False)
    with pytest.raises(SystemExit) as stopped:
        _guard(script)()
    assert stopped.value.code == 2
    assert "TL_ALLOW_DEMO_SEED" in capsys.readouterr().err


@pytest.mark.parametrize("script", ["seed_dev_data.py", "seed_data.py"])
def test_the_opt_in_and_development_are_allowed(monkeypatch, script: str) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("TL_ALLOW_DEMO_SEED", "true")
    _guard(script)()
    monkeypatch.delenv("TL_ALLOW_DEMO_SEED")
    monkeypatch.setenv("APP_ENV", "development")
    _guard(script)()
    monkeypatch.delenv("APP_ENV")
    _guard(script)()


@pytest.mark.parametrize("script", ["seed_dev_data.py", "seed_data.py"])
def test_the_guard_is_the_first_thing_the_script_runs(script: str) -> None:
    tree = ast.parse((SCRIPTS / script).read_text(encoding="utf-8"))
    main_block = next(
        n for n in tree.body
        if isinstance(n, ast.If) and isinstance(n.test, ast.Compare)
        and getattr(n.test.left, "id", "") == "__name__"
    )
    first = main_block.body[0]
    assert isinstance(first, ast.Expr) and getattr(first.value.func, "id", "") == GUARD


def test_the_demo_profile_of_the_release_stack_opts_in() -> None:
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.release.yml").read_text(encoding="utf-8"))
    seed = compose["services"]["seed-init"]
    assert seed["profiles"] == ["demo"]
    assert "TL_ALLOW_DEMO_SEED=true" in seed["environment"]
    for name, service in compose["services"].items():
        if name != "seed-init":
            assert "TL_ALLOW_DEMO_SEED" not in str(service.get("environment", "")), name


def test_the_mcp_image_leaves_its_tests_out() -> None:
    ignored = (ROOT / "mcp" / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "tests/" in ignored
