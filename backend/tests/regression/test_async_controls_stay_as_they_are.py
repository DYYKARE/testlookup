"""Two async controls that were sound and held by convention only.

* The worker accepts JSON task messages and nothing else. Anyone who can write
  to the broker can enqueue a task; with ``pickle`` accepted, that is code
  execution in the worker.
* Every Lua script sent to Redis is a constant, with its inputs passed as KEYS
  and ARGV. A script assembled from a value would let that value run as code
  inside Redis.
"""
from __future__ import annotations

import ast
from pathlib import Path

from app.worker.celery_app import celery_app

APP = Path(__file__).resolve().parents[2] / "app"


def test_the_worker_accepts_json_only() -> None:
    conf = celery_app.conf
    assert list(conf.accept_content) == ["json"]
    assert conf.task_serializer == "json" and conf.result_serializer == "json"
    assert list(conf.result_accept_content or ["json"]) == ["json"]


def test_no_module_configures_another_serializer() -> None:
    offenders = []
    for path in sorted(APP.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for needle in ('"pickle"', "'pickle'", '"yaml"', "'yaml'", '"msgpack"', "'msgpack'"):
            for number, line in enumerate(text.splitlines(), 1):
                if needle in line and ("serializer" in line or "accept_content" in line):
                    offenders.append(f"{path.relative_to(APP)}:{number}")
    assert not offenders, offenders


def _built_from_values(node: ast.AST) -> bool:
    """True for a script argument that is assembled at run time."""
    if isinstance(node, ast.JoinedStr):
        return any(isinstance(part, ast.FormattedValue) for part in node.values)
    if isinstance(node, ast.BinOp):
        return True  # "..." + x, "..." % x
    if isinstance(node, ast.Call):
        return True  # "...".format(x), build_script(x)
    return False


def test_every_redis_script_is_a_constant() -> None:
    calls = 0
    offenders = []
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in ("eval", "evalsha", "register_script") or not node.args:
                continue
            calls += 1
            if _built_from_values(node.args[0]):
                offenders.append(f"{path.relative_to(APP)}:{node.lineno}")
    assert calls >= 20, "the scan no longer finds the Redis script calls"
    assert not offenders, f"Redis scripts built from run-time values: {offenders}"


def test_the_scan_catches_a_script_built_from_a_value() -> None:
    for source in ('r.eval(f"return {x}", 0)', 'r.eval("return " + x, 0)', 'r.eval("return {}".format(x), 0)'):
        call = ast.parse(source).body[0].value  # type: ignore[attr-defined]
        assert _built_from_values(call.args[0]), source
    constant = ast.parse("r.eval(_SCRIPT, 1, key)").body[0].value  # type: ignore[attr-defined]
    assert not _built_from_values(constant.args[0])
