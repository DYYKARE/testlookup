#!/usr/bin/env python3
"""Run what CI runs, before the push — so a green local tree means a green PR.

Why this exists
---------------
Four pushes in two days went red on checks that were available locally the whole
time. Not one was a real test failure the author hadn't seen; each was a step
nobody thought to run:

* ``npm run build`` — CI builds the production bundle. Nothing local did.
* ``check:bundle`` / ``check:theme`` — two frontend guards, never run locally.
* ``vitest --coverage`` — the coverage ratchet, not just the tests.
* ``prompt_eval_recordings --check`` / ``agent_api_docs --check`` — backend
  guards outside the test suite.
* the FULL backend suite — running only ``tests/regression`` passed while
  ``tests/test_summary_report_router.py`` was broken, which is how a required
  Pydantic field shipped that would have 500'd ``GET /reports/summary``.

The fix is not discipline, it is a list. This is the list.

Honesty about parity
--------------------
This cannot promise "green here means green there" in every case, and it does
not pretend to. Three known divergences are handled explicitly rather than
hidden, because a gate that cries wolf gets bypassed and then protects nothing:

1. **Generated references.** ``generate_reference.py --check`` can NEVER
   pass locally: the local FastAPI/Pydantic emits ``contentMediaType``,
   ``^password$``, ``format: password``, a de-duplicated ``JWT`` security entry
   and ``ctx``/``input`` on ``ValidationError`` where CI's does not. So this
   gate applies the equivalent test that *is* reliable — the committed
   references must differ from ``origin/main`` by **additions only**. Every
   known skew shows up as a deletion, so zero deletions means "CI's file plus
   your changes".

2. **mypy ratchet.** Local mypy disagrees with CI's across a dozen files it
   reports in both directions. The gate runs it and shows the result, but only
   fails on files this change actually touched.

3. **Environment-dependent tests.** A few suites need services this machine does
   not run. They are listed in ``KNOWN_LOCAL_FAILURES`` with a reason; the gate
   reports them and does not fail on them. Anything NOT on that list fails the
   push. Add to it only with evidence that CI passes the same test.

Usage
-----
    python scripts/push_check.py            # everything (what the hook runs)
    python scripts/push_check.py --quick    # skip the slow suites; weaker
    python scripts/push_check.py --list     # show the checks and exit
    python scripts/push_check.py --only backend
    python scripts/push_check.py --only frontend
    python scripts/push_check.py --full     # run even for a docs-only change

A change whose every file is ignored by CI's ``paths-ignore`` (root ``*.md``,
``CHANGELOG.md``, ``qa/**``) skips the checks, because CI skips them too.

Install the hook so it runs on every push:

    make install-hooks

To push anyway (deliberately, with a reason):

    SKIP_PUSH_CHECK=1 git push
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

# A Windows console defaults to cp1252 and raises UnicodeEncodeError on any
# non-ASCII byte. That crash lands while PRINTING A FAILURE REPORT, replacing
# the reason with a traceback. Prefer UTF-8, and fall back to replacement
# characters rather than dying.
try:  # pragma: no cover - depends on the host console
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
FRONTEND = REPO / "frontend"

# The script self-tests CI runs (.github/workflows/ci.yml, "Self-test the
# quality-gate script"), in its order. test_push_check.py holds this to ci.yml.
GATE_SELF_TESTS = (
    "test_quality_gate.py",
    "test_mypy_ratchet.py",
    "test_ci_security.py",
    "test_clean_scratch.py",
    "test_push_check.py",
)

_NO_LOCAL_CHROMADB = (
    "the hook's Python has no chromadb (CI installs requirements.txt's 1.5.9); the "
    "worker task under test imports app.db.chroma at run time"
)

# Tests known to fail on a developer machine and pass in CI, with the reason.
# NOT a place to park flaky tests — each entry needs evidence CI is green.
# Prefer a test id (``path::name``) over a file: a file entry tolerates every
# test in it, including ones that should be catching regressions.
KNOWN_LOCAL_FAILURES: dict[str, str] = {
    "tests/regression/test_chroma_storage_settings_runtime.py": (
        "needs a ChromaDB build CI installs; verified failing on a tree with no "
        "local changes"
    ),
    "tests/regression/test_offline_embedder_guard.py": (
        "same ChromaDB dependency as above"
    ),
    # W12 (2026-10-24): individual tests, green under the py3.11 venv (CI's pins); local-only for the
    # reasons given (each file's other tests run locally).
    **{
        f"tests/test_embedding_generation_task.py::{name}": _NO_LOCAL_CHROMADB
        for name in (
            "test_a_build_with_another_embedder_re_embeds_the_documents",
            "test_a_build_with_the_same_embedder_copies_vectors_and_switches",
            "test_a_chroma_fault_keeps_the_generation_listed_and_retries",
            "test_a_failure_leaves_the_active_generation_and_records_a_sentence",
            "test_a_generation_asked_for_again_during_the_retirement_keeps_its_collections",
            "test_a_handed_back_lease_never_blocks_the_next_slice_whatever_the_clocks",
            "test_a_live_lease_of_another_owner_answers_busy",
            "test_a_retiring_generation_wanted_again_is_never_dropped",
            "test_a_stale_fence_is_superseded_and_touches_nothing",
            "test_each_postgres_slice_is_bounded_by_the_slice_budget",
            "test_retire_catches_up_an_old_active_but_never_a_replaced_target",
            "test_retire_waits_for_the_grace_period_and_re_enqueues_itself",
            "test_the_deadline_hands_the_lease_back_and_re_enqueues_under_its_fence",
        )
    },
    # The entries below are individual TESTS, not files -- each file also holds
    # tests that pass locally and must stay covered.
    # W43 (langchain 1.x) removed the "local langchain is newer than CI's pin"
    # entries: the ReAct tests (root-cause routing, eval runner, confidence
    # threshold, triage x5, server-side lookups x8) import langchain_classic
    # now, and all 19 pass under the hook's Python 3.12.
    # W41 (Python 3.14) removed the tier-comparison byte-for-byte entry: the test
    # now pins the >=3.12 float-sum answer next to 3.11's and passes under the
    # hook's 3.12.
    "tests/test_rag_services.py::TestDocumentConnectorInternals::"
    "test_extract_docx_preserves_mixed_block_order_and_formatting": (
        "docx extraction differs under the local python-docx build"
    ),
    # A p95 WALL-CLOCK budget, measured while this machine runs ~11,000 other
    # tests. It failed on a different parametrised case each full run
    # ([flaky_coach], then [run_list]) and passed 7/7 three times running in
    # isolation; CI runs it on its own resources and it is green there. Under
    # the gate's own load it measures the gate, not the code. Entered as the
    # test FUNCTION, so its cases are covered via the "[" boundary while the
    # rest of the file still counts.
    "tests/test_performance_budgets_live.py::test_scenario_meets_p95_budget": (
        "p95 latency budget fails only under the full suite's load; passes in "
        "isolation and in CI"
    ),
    # 2026-12-06: twelve tests that fail on a Windows checkout whatever the
    # branch (PR #569 touched none of these files). Each fails the same way when
    # its file runs alone on a quiet machine, and CI's Linux backend job passes
    # all of them (run 47603502859). Entered as tests, not files: the four
    # files hold 65 other tests that pass locally and still count.
    **{
        f"tests/regression/test_installer_checks_release_checksums.py::{name}": (
            "install.sh under Git Bash reports a checksum mismatch for the "
            "fixture's docker-compose.demo-images.yml; passes on Linux CI"
        )
        for name in (
            "test_a_custom_registry_keeps_the_authenticated_digests",
            "test_a_manifest_without_trusted_provenance_stops_before_installing_or_running",
            "test_a_release_install_checks_every_file_then_runs",
            "test_a_release_uses_only_authenticated_digest_refs_for_every_release_service",
            "test_a_signed_tag_only_tunnel_overlay_stops_before_installing",
            "test_an_incomplete_signed_image_set_stops_before_installing_or_running",
            "test_the_default_install_is_the_latest_release_checked_and_pinned",
            # 2026-12-07: four more in the same file, added on main with the
            # signed GCP release (1b37017c7). Same failure alone on Windows;
            # main CI passed them on Linux (run 47903949042).
            "test_an_ordinary_signed_release_keeps_legacy_manifest_and_checksum_compatibility",
            "test_gcp_merge_failure_preserves_an_existing_install",
            "test_gcp_release_rejects_a_pre_schema_two_manifest",
            "test_gcp_release_requires_and_stages_the_complete_digest_merge",
        )
    },
    "tests/regression/test_fixer_repository_acquisition.py::"
    "test_archive_preserves_symlink_that_stays_inside_final_root": (
        "the symlink archive case raises tarfile.StreamError on Windows; "
        "passes on Linux CI"
    ),
    "tests/regression/test_fixer_repository_acquisition.py::"
    "test_patch_staging_and_git_configuration_are_isolated": (
        "asserts POSIX mode 0o600; Windows reports 0o666"
    ),
    "tests/regression/test_db_pool_metrics.py::"
    "test_real_multiprocess_totals_keep_worst_process_pressure_and_reap_dead_children": (
        "the dead child's gauge is not reaped on Windows (checked_out stays 2)"
    ),
    "tests/regression/test_fleet_metrics_topology.py::"
    "test_worker_parent_clears_only_stale_metric_files": (
        "the stale metric file is not removed on Windows"
    ),
}

# Reference files whose local regeneration always differs from CI's. (A route
# on plain `get_current_user` gets two `{"JWT": []}` security entries from CI's
# FastAPI and one locally: authentication.md has several. A new "any signed-in
# user" route takes `get_current_active_user`, which renders the same in both.)
REFERENCE_GENERATOR = "scripts/generate_reference.py"


def _generator_in(checkout: Path) -> str:
    """The reference generator as named in ``checkout``. A base commit from
    before the rename still carries the old script name."""
    if (checkout / REFERENCE_GENERATOR).is_file():
        return REFERENCE_GENERATOR
    return "scripts/generate_handoff_reference.py"


SKEWED_REFERENCES = (
    "docs/reference/openapi.json",
    "docs/reference/schemas.md",
    "docs/reference/api/authentication.md",
)


class Colour:
    OK = "\033[32m"
    BAD = "\033[31m"
    WARN = "\033[33m"
    DIM = "\033[2m"
    OFF = "\033[0m"

    @classmethod
    def off(cls) -> None:
        cls.OK = cls.BAD = cls.WARN = cls.DIM = cls.OFF = ""


@dataclass
class Check:
    name: str
    cmd: list[str]
    cwd: Path
    group: str
    slow: bool = False
    # Run even in --quick. Cheap guards that have actually caught pushes.
    always: bool = True
    env: dict[str, str] = field(default_factory=dict)
    # A check that needs logic rather than one subprocess. Returns
    # (ok, report). When set, ``cmd`` is ignored.
    fn: "Callable[[], tuple[bool, str]] | None" = None


def _npm() -> str:
    """npm is a .cmd shim on Windows; subprocess needs the resolved path."""
    return shutil.which("npm") or "npm"


def build_checks() -> list[Check]:
    npm = _npm()
    py = sys.executable
    return [
        # ── cheapest first: a lint error should not wait behind a 30-minute suite
        Check("backend: ruff", [py, "-m", "ruff", "check", "app/", "tests/"], BACKEND, "backend"),
        Check("frontend: eslint", [npm, "run", "lint"], FRONTEND, "frontend"),
        Check("frontend: tsc", [npm, "run", "type-check"], FRONTEND, "frontend"),
        Check("repo: quality gate", [py, "scripts/quality_gate.py"], REPO, "repo"),
        Check("repo: secret scan (gitleaks)", [], REPO, "repo", fn=check_gitleaks),
        # CI's "Self-test the quality-gate script" step, which this gate did not
        # run: UX redesign P2's DEVELOPER_GUIDE guard count passed here and failed
        # CI (test_quality_gate.py pins the guide to the registry). The same five
        # files CI runs, from scripts/ as CI does (test_push_check.py holds the
        # list to ci.yml's).
        Check(
            "repo: gate self-tests",
            [py, "-m", "pytest", *GATE_SELF_TESTS, "-q", "-p", "no:testlookup"],
            REPO / "scripts", "repo",
        ),
        Check(
            "backend: prompt eval recordings",
            [py, "-m", "app.services.prompt_eval_recordings", "--check"],
            BACKEND, "backend",
        ),
        Check(
            "backend: agent API docs match OpenAPI",
            [py, "-m", "app.services.agent_api_docs", "--check"],
            BACKEND, "backend",
        ),
        Check(
            "docs: reference link/consistency check",
            [py, "scripts/check_reference_docs.py"], REPO, "docs",
        ),
        Check(
            "docs: reference doc tests",
            [py, "-m", "pytest", str(REPO / "scripts" / "test_reference_docs.py"),
             "-q", "-p", "no:testlookup"],
            BACKEND, "docs",
        ),
        # Before the slow suites, so a baseline slip costs ~1 minute, not 16.
        Check("backend: mypy ratchet (touched modules)", [], BACKEND, "backend",
              fn=check_mypy_touched),
        Check("docs: references current", [], REPO, "docs",
              fn=check_stale_references),
        # ── the expensive ones
        Check("frontend: vitest + coverage ratchet",
              [npm, "run", "test", "--", "--coverage"], FRONTEND, "frontend", slow=True),
        Check("frontend: production build",
              [npm, "run", "build"], FRONTEND, "frontend", slow=True,
              env={"VITE_API_BASE_URL": "http://localhost:8000"}),
        Check("frontend: bundle budget",
              [npm, "run", "check:bundle"], FRONTEND, "frontend", slow=True),
        Check("frontend: theme tokens",
              [npm, "run", "check:theme"], FRONTEND, "frontend"),
        # Mutation harnesses (tests that patch REAL source files and restore
        # them only on a clean exit) are not part of the repository; a
        # maintainer's checkout may still hold local, untracked copies. A
        # harness that timed out left its file mutated and every later test
        # started from a sabotaged baseline, so the gate never collects them.
        # The leak restore in main() remains as a backstop.
        Check("backend: full test suite",
              [py, "-m", "pytest", "tests/", "--ignore=tests/integration",
               "--ignore-glob=*mutation_harness*",
               "-q", "-p", "no:testlookup"],
              BACKEND, "backend", slow=True),
    ]


_LINE_WIDTH = 78


def _tty() -> bool:
    """Carriage-return overwriting only works on a terminal. Piped into a file
    or a log, the CR is just a byte and the progress line stays, doubling every
    result — so outside a TTY we simply do not draw it."""
    return sys.stdout.isatty()


def _progress(label: str) -> None:
    """ASCII only: a Windows console renders "…" as a replacement char."""
    if _tty():
        print(f"  .. {label}", end="", flush=True)


def _clear() -> str:
    """Return to column 0 over a blanked line, so the result replaces the
    progress text instead of appending to it."""
    if not _tty():
        return ""
    return chr(13) + " " * _LINE_WIDTH + chr(13)


# Variables git exports to the hooks it runs, pinning every `git` inside the
# hook to THIS repository. The list is `git rev-parse --local-env-vars`.
# A check that builds its own scratch repository (test_reference_docs.py does,
# with `git init` + `git check-ignore`) must not inherit them: from a linked
# worktree the pre-push hook sets GIT_DIR, the scratch `git` resolved to the
# caller's repository, and the test failed with "this operation must be run
# in a work tree" -- only under the hook, never when the gate was run by hand.
# Checks find the repository from their working directory instead.
HOOK_GIT_ENV = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT", "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE", "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX",
    "GIT_SHALLOW_FILE", "GIT_COMMON_DIR",
)


def check_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """The environment a check runs in: ours, minus git's hook variables."""
    env = {k: v for k, v in os.environ.items() if k not in HOOK_GIT_ENV}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra_env:
        env.update(extra_env)
    return env


def run(cmd: list[str], cwd: Path, extra_env: dict[str, str] | None = None
        ) -> tuple[int, str]:
    env = check_env(extra_env)
    proc = subprocess.run(
        cmd, cwd=str(cwd), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace",
    )
    return proc.returncode, proc.stdout or ""


def parse_pytest_failures(output: str) -> list[str]:
    """Node ids of the failed tests (``path::name``), forward-slashed.

    Node ids, not files. Allowlisting a whole FILE tolerates every test in it:
    ``test_rag_services.py`` has one locally-broken test among many, and a file
    entry would have hidden a real regression in any of the others.
    """
    ids = []
    for line in output.splitlines():
        if line.startswith("FAILED "):
            node = line[len("FAILED "):].split(" - ")[0].strip()
            ids.append(node.replace("\\", "/"))
    return ids


# A summary ERROR line names a test file or a test id. Captured log lines also
# begin with "ERROR" but pad the level name ("ERROR    app.x:x.py:12 ..."), so the
# node must follow a SINGLE space and look like a path to a .py file.
_ERROR_NODE = re.compile(r"^[^\s:][^:]*\.py(?:::.+)?$")


def parse_pytest_errors(output: str) -> list[str]:
    """Node ids of the tests that ERRORED (setup / teardown / collection), forward-slashed.

    An error is a failure CI also reports. Read alone, ``FAILED`` lines let any
    number of errors ride along whenever a known failure made the run red (13
    setup errors went unreported that way on 2026-10-24).
    """
    ids = []
    for line in output.splitlines():
        if line.startswith("ERROR ") and not line.startswith("ERROR  "):
            node = line[len("ERROR "):].split(" - ")[0].strip().replace("\\", "/")
            if _ERROR_NODE.match(node):
                ids.append(node)
    return ids


def _allowlist_key_for(node: str) -> str | None:
    """The allowlist entry covering this failed test, if any.

    Every match needs a BOUNDARY. A bare ``startswith`` let a node-id key
    ``x::test_a`` also cover ``x::test_ab`` -- a different test that happens to
    share a prefix, and exactly the kind of regression nobody would look for.
    """
    for key in KNOWN_LOCAL_FAILURES:
        if node == key:
            return key
        # A file entry covers every test in that file.
        if key.endswith(".py") and node.startswith(key + "::"):
            return key
        # A test entry covers its own parametrised cases: x::t covers x::t[1].
        if "::" in key and node.startswith(key + "["):
            return key
    return None


def backend_failures_are_all_known(output: str) -> tuple[bool, list[str], list[str]]:
    """Are all of the run's failures AND errors local-only ones (``KNOWN_LOCAL_FAILURES``)?"""
    failed = parse_pytest_failures(output) + parse_pytest_errors(output)
    if not failed:
        return False, [], []
    known, unknown = [], []
    for node in failed:
        (known if _allowlist_key_for(node) else unknown).append(node)
    return not unknown, sorted(set(known)), sorted(set(unknown))


_RATCHET_LINE = re.compile(r"^\s+(app/\S+\.py): (\d+) errors \(baseline (\d+)\)")

# Touched files whose local mypy count is known to differ from CI's: CI's
# count minus the local count, with the evidence. The baseline holds CI's
# number, so the local count is shifted by this before it is compared.
# Add an entry only with a CI log that shows the difference; the ratchet then
# still fails on any change beyond it, in either direction.
KNOWN_MYPY_SKEW: dict[str, tuple[int, str]] = {
    "app/bootstrap.py": (1, (
        "CI (py3.11, its starlette/uvicorn stubs) reports bootstrap.py:~303 "
        "'add_middleware ... type[ProxyHeadersMiddleware]' [arg-type]; the local "
        "install does not. Seen on PR #153 run 35683876813: CI 2, local 1."
    )),
    # Main @ 419e072e passed CI's ratchet (run 38155525673) with sso.py 1,
    # sso_service.py 3, rag_faithfulness_service.py 5; the local ratchet on
    # those unchanged files reads 0, 2 and 7 (local ragas/redis/lxml typing).
    # Found when the auth/SAML branch touched them (2026-10-11).
    "app/routers/sso.py": (1, (
        "CI 1, local 0 on main's unchanged file (run 38155525673 vs local ratchet)."
    )),
    "app/services/sso_service.py": (1, (
        "CI 3, local 2 on main's unchanged file (run 38155525673 vs local ratchet)."
    )),
    "app/services/rag_faithfulness_service.py": (-2, (
        "CI 5, local 7 on main's unchanged file: the local ragas types add two "
        "union-attr errors on EvaluationResult | Executor (run 38155525673)."
    )),
    # Found when the CodeQL triage touched it (2026-10-12): main @ 76a44286,
    # unchanged, reads 2 locally -- two no-any-return on the User lookups --
    # against the baseline's 1, which CI's ratchet passed.
    "app/services/scim_service.py": (-1, (
        "CI 1, local 2 on main's unchanged file (local mypy 2.3.1: an extra "
        "no-any-return on the User lookups)."
    )),
    # Found when the intelligence pool fix touched it (2026-10-13): main @
    # 3f844244, unchanged, reads 0 locally against the baseline's 2, which
    # CI's ratchet passed (run 38467961639).
    "app/services/intelligence_snapshot_service.py": (2, (
        "CI 2, local 0 on main's unchanged file (run 38467961639 vs local ratchet)."
    )),
    # Found when W12 (SRCH-02) touched it (2026-10-24): CI's ratchet passed with
    # the baseline's 1 on PR #278 (run 40074018078, the file unchanged since), and
    # the py3.11 venv's --check-stale on the W12 branch also counts 1; the hook's
    # Python 3.12 install (older SQLAlchemy / pydantic) reads 0.
    "app/services/knowledge_chunking_service.py": (1, (
        "CI 1, local 0 (run 40074018078; .venv311 --check-stale on the W12 branch "
        "agrees with CI)."
    )),
    # Found when W31 (STRAT-12) changed two of its log lines (2026-11-04): CI's ratchet
    # passed with the baseline's 2 on #325 (run 41792110112, merged as c4469646), and the
    # py3.11 venv's --check-stale on the W31 branch also counts 2 (Result.rowcount
    # [attr-defined] at :292 and :331); the hook's Python 3.12 install (older SQLAlchemy)
    # reads 0.
    "app/services/action_policy.py": (2, (
        "CI 2, local 0 (run 41792110112; .venv311 --check-stale on the W31 branch "
        "agrees with CI)."
    )),
}


def _touched_backend_modules() -> set[str]:
    """Backend modules this branch changed, as the ratchet names them (app/...)."""
    paths: set[str] = set()
    for args in (("diff", "--name-only", "-z", "origin/main...HEAD"),
                 ("diff", "--name-only", "-z", "HEAD")):
        code, out = _git_stdout(*args)
        if code == 0:
            paths.update(p for p in out.split("\0") if p)
    return {
        p[len("backend/"):] for p in paths
        if p.startswith("backend/app/") and p.endswith(".py")
    }


def check_mypy_touched() -> tuple[bool, str]:
    """The mypy ratchet, judged only on the files this change touched.

    This gate's own docstring promised a mypy check from the first version, and
    ``build_checks()`` never contained one. PR #147 then went red on exactly it:
    deleting a dead Celery task removed a type error from ``tasks.py``, and the
    ratchet fails when a count DROPS as well as when it rises ("tighten it").

    Scoped because local mypy disagrees with CI's wholesale -- 391 errors here
    against CI's 365, across files nobody touched -- and a gate that fails on
    those would fail every push and be bypassed. On a file you DID touch, the
    local count is the best evidence available, and it matched CI's.
    """
    touched = _touched_backend_modules()
    if not touched:
        return True, "no backend module touched"
    code, out = run(
        [sys.executable, str(REPO / "scripts" / "mypy_ratchet.py"), "--check-stale"],
        BACKEND,
    )
    if code == 0:
        return True, f"ratchet clean ({len(touched)} module(s) touched)"
    violations = []
    for line in out.splitlines():
        m = _RATCHET_LINE.match(line)
        if m:
            violations.append((m.group(1), int(m.group(2)), int(m.group(3))))
    mine = [
        (path, now + KNOWN_MYPY_SKEW.get(path, (0, ""))[0], base)
        for path, now, base in violations
        if path in touched
    ]
    # A documented local/CI difference that accounts exactly for the gap is
    # not a violation; anything else still is.
    mine = [v for v in mine if v[1] != v[2]]
    if not mine:
        return True, (
            f"{len(violations)} untouched module(s) differ locally (known "
            f"local/CI mypy divergence); none you changed"
        )
    lines = []
    for path, now, base in mine:
        verb = "rose" if now > base else "DROPPED -- tighten the baseline"
        lines.append(f"  {path}: {now} errors, baseline {base} ({verb})")
    return False, (
        "mypy ratchet fails on files this change touched:\n" + "\n".join(lines)
        + "\n\nEdit only these lines in backend/mypy-baseline.txt (format "
        "'<count> <path>'). Do NOT run --update: it rewrites every entry from "
        "the local mypy, which disagrees with CI's across a dozen files."
    )


def check_stale_references() -> tuple[bool, str]:
    """Are the NON-skewed references current? This is what CI's --check fails on.

    The references change whenever the API, a setting, a migration, a model or
    a worker task changes, so a change that touches those and is not followed
    by a regeneration goes red in CI. ``--check`` is usable locally once its
    drift list is filtered: it always names the skewed files here, and anything
    beyond them is genuine staleness.
    """
    code, out = run([sys.executable, REFERENCE_GENERATOR, "--check"], REPO)
    if code == 0:
        return True, "references current"
    _, _, tail = out.partition("Generated reference drift:")
    drifted = {
        ln.strip().replace("\\", "/")
        for ln in tail.splitlines()
        if ln.strip().startswith("docs")
    }
    stale = sorted(drifted - set(SKEWED_REFERENCES))
    if not stale:
        return True, "only the known local-toolchain skew differs"
    return False, (
        "references are stale -- a tracked file changed after they were "
        "regenerated:\n    " + "\n    ".join(stale)
        + "\n  Stage your changes, then:\n"
        f"    python {REFERENCE_GENERATOR}\n"
        "    git checkout -- " + " ".join(SKEWED_REFERENCES) + "\n"
        "  (the second line drops the local skew; commit what remains)"
    )


#: The release .github/workflows/secret-scan.yml installs (checksum-verified there).
GITLEAKS_INSTALL = "go install github.com/zricethezav/gitleaks/v8@v8.30.1"


def gitleaks_locations(report_path: Path) -> list[str]:
    """``rule  path:line  (commit abc1234567)`` for each finding in a gitleaks
    JSON report, and nothing else.

    A finding also carries Secret, Match, Line, Fingerprint, Author, Email and
    Message. Even redacted, those are derived from the matched value or
    identify a person, so none of them is read here: the trufflehog lesson
    (its SecretParts field leaked whole values) applies to every scanner.
    """
    try:
        findings = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    located = []
    for finding in findings if isinstance(findings, list) else []:
        rule = str(finding.get("RuleID", "?"))
        path = str(finding.get("File", "?"))
        line = finding.get("StartLine")
        commit = str(finding.get("Commit", ""))[:10]
        located.append(f"{rule}  {path}:{line if isinstance(line, int) else '?'}  (commit {commit or '?'})")
    return located


def check_gitleaks() -> tuple[bool, str]:
    """gitleaks over the commits this push adds, with the repo's .gitleaks.toml.

    The same scan as the Secret scan workflow (2026-11-12 review M-9), run
    before the commits leave the machine: once a token is pushed it is in the
    public history, and only rotation helps. Only added lines are read, so
    the fake tokens in existing redaction tests do not fire.

    The summary names rule ids, paths, line numbers and commits only. gitleaks'
    own output is discarded, and its JSON report (in a temporary directory that
    is deleted afterwards) is read through :func:`gitleaks_locations`.
    """
    gitleaks = shutil.which("gitleaks")
    if not gitleaks:
        return True, (
            "gitleaks is not installed, so these commits were NOT scanned here "
            f"(CI's Secret scan workflow still runs). Install: {GITLEAKS_INSTALL}"
        )
    code, base = _git_stdout("merge-base", "HEAD", "origin/main")
    base = base.strip()
    if code != 0 or not base:
        return True, "no merge base with origin/main, so nothing was scanned here (CI scans the PR)"
    with tempfile.TemporaryDirectory(prefix="push-check-gitleaks-") as tmp:
        report_path = Path(tmp) / "gitleaks.json"
        code, _discarded = run(
            [gitleaks, "git", "--config", str(REPO / ".gitleaks.toml"), "--redact", "--no-banner",
             "--exit-code", "1", "--report-format", "json", "--report-path", str(report_path),
             f"--log-opts={base}..HEAD", str(REPO)],
            REPO,
        )
        located = gitleaks_locations(report_path)
    if code == 0 and not located:
        return True, f"no findings in the commits since {base[:10]}"
    if not located:
        return False, (
            f"gitleaks exited {code} without a report. Run it by hand to see why:\n"
            f"  gitleaks git --config .gitleaks.toml --redact --log-opts={base}..HEAD ."
        )
    return False, (
        f"gitleaks found {len(located)} possible leak(s) in the commits since {base[:10]}:\n  "
        + "\n  ".join(located)
        + "\n\nA real one: remove it from these commits (amend or rebase) AND rotate it."
        "\nA deliberate fake value: make it obviously fake, or end the line with a"
        " `gitleaks:allow` comment and say why in the PR."
    )


def check_reference_drift() -> tuple[bool, str]:
    """Committed references must differ from origin/main by ADDITIONS ONLY.

    Every known local-vs-CI skew manifests as a deletion (your toolchain emits
    something CI's does not), so an empty deletion set means the committed file
    is CI's file plus this change's additions. That is the property CI's
    ``--check`` is really asserting, and unlike ``--check`` it can pass locally.
    """
    code, _ = run(["git", "fetch", "-q", "origin", "main"], REPO)
    base = "origin/main"
    if code != 0:
        base = "main"  # offline: fall back to the local ref

    offenders = []
    for path in SKEWED_REFERENCES:
        code, out = run(["git", "diff", base, "--", path], REPO)
        if code != 0:
            return True, f"could not diff {path} against {base}; skipped"
        deletions = [
            ln for ln in out.splitlines()
            if ln.startswith("-") and not ln.startswith("---")
        ]
        if deletions:
            offenders.append(f"{path}: {len(deletions)} deleted line(s)")
    if not offenders:
        return True, f"additions only vs {base}"
    # Deletions are ALSO what a real API change looks like: a parameter that
    # becomes repeatable or moves into a sub-dependency rewrites existing
    # schema lines. Decide exactly instead of guessing: skew is a property of
    # the toolchain, so it cancels between two LOCAL generations.
    real, why = reference_delta_is_real(base)
    if real:
        return True, f"deletions are a real API change ({why})"
    return False, (
        "reference files differ from "
        f"{base} by DELETIONS that are not this change's own API delta, which "
        "means local toolchain skew was committed:\n    "
        + "\n    ".join(offenders)
        + f"\n  ({why})\n"
        "  The committed file must be CI's file plus this change's delta:\n"
        f"    python {REFERENCE_GENERATOR}   # after staging\n"
        "  then, per skewed file, git merge-file -p <origin/main copy> "
        "<local generation of origin/main> <local generation of HEAD>."
    )


def _normalise(text: str) -> str:
    return text.replace("\r\n", "\n")


# Spellings this hook's FastAPI renders differently from CI's pinned one INSIDE a change's own delta, where
# the base/head cancellation cannot remove them, as (local, CI) pairs compared as equal only; the committed
# file is still checked against CI's own generator by CI's ``--check``. Empty since W33: the requirements pin
# (FastAPI 0.136.3) renders an ``UploadFile`` field as ``"contentMediaType"`` like a developer's newer
# FastAPI does (0.115.x wrote ``"format": "binary"``, the one pair this list used to hold).
_KNOWN_RENDER_SKEW: tuple[tuple[str, str], ...] = ()


def _canonical(text: str) -> str:
    text = _normalise(text)
    for local, ci in _KNOWN_RENDER_SKEW:
        text = text.replace(local, ci)
    return text


def merged_reference(ci_base: str, local_base: str, local_head: str) -> str | None:
    """CI's committed ``base`` file plus this change's real delta.

    ``local_head - local_base`` is the change as the LOCAL toolchain renders
    it; both sides carry the same skew, so it cancels. Applied onto CI's own
    file with ``git merge-file``, the result is what CI's generator would have
    committed. ``None`` when the hunks conflict (the delta touches skewed lines,
    so no exact answer exists).
    """
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for name, body in (("ci", ci_base), ("base", local_base), ("head", local_head)):
            p = Path(tmp) / name
            p.write_bytes(_normalise(body).encode("utf-8"))
            paths.append(str(p))
        proc = subprocess.run(
            ["git", "merge-file", "-p", *paths], capture_output=True,
            env=check_env(), check=False,
        )
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8")


def _generate_references_at(ref: str, workdir: Path, *, with_working_tree: bool = False
                            ) -> dict[str, str]:
    """The skewed reference files as THIS toolchain generates them at ``ref``.

    Builds a throwaway detached worktree, so neither the working tree nor the
    index is touched. ``with_working_tree`` overlays ``git diff HEAD`` (staged
    and unstaged tracked changes) so the result describes what this checkout
    holds now -- the same state the deletion scan above reads. Raises
    ``RuntimeError`` with the reason on any failure.
    """
    code, out = run(["git", "worktree", "add", "--detach", "--quiet", str(workdir), ref], REPO)
    if code != 0:
        raise RuntimeError(f"git worktree add {ref} failed: {out.strip()[:300]}")
    # A shared config with core.bare=true (seen on this machine) leaves a new
    # worktree without a working tree; the override is per worktree and inert
    # everywhere else.
    code, _ = run(["git", "rev-parse", "--is-inside-work-tree"], workdir)
    if code != 0:
        run(["git", "config", "--worktree", "core.bare", "false"], workdir)
    if with_working_tree:
        diff = subprocess.run(
            ["git", "diff", "HEAD", "--binary"], cwd=REPO, capture_output=True,
            env=check_env(), check=False,
        )
        if diff.returncode != 0:
            raise RuntimeError("git diff HEAD failed")
        if diff.stdout:
            patch = workdir.parent / f"{workdir.name}.patch"
            patch.write_bytes(diff.stdout)
            code, out = run(["git", "apply", "--whitespace=nowarn", str(patch)], workdir)
            if code != 0:
                raise RuntimeError(f"could not overlay the working tree: {out.strip()[:300]}")
    code, out = run([sys.executable, _generator_in(workdir)], workdir)
    if code != 0:
        raise RuntimeError(f"generating references at {ref} failed: {out.strip()[-300:]}")
    return {
        path: (workdir / path).read_text(encoding="utf-8")
        for path in SKEWED_REFERENCES
    }


def reference_delta_is_real(base: str) -> tuple[bool, str]:
    """True when every skewed file in this checkout equals ``merged_reference``
    of it: CI's ``base`` copy plus the local ``base -> this checkout`` delta.
    "This checkout" is HEAD plus staged and unstaged tracked changes, which is
    what the deletion scan in :func:`check_reference_drift` reads, and what
    HEAD is by the time the pre-push hook runs."""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="push-check-refs-"))
    trees = [tmp / "base", tmp / "head"]
    try:
        try:
            local_base = _generate_references_at(base, trees[0])
            local_head = _generate_references_at("HEAD", trees[1], with_working_tree=True)
        except RuntimeError as exc:
            return False, f"could not derive the real delta: {exc}"
        for path in SKEWED_REFERENCES:
            code, ci = _git_stdout("show", f"{base}:{path}")
            if code != 0:
                return False, f"could not read {base}:{path}"
            try:
                current = (REPO / path).read_text(encoding="utf-8")
            except OSError as exc:
                return False, f"could not read {path}: {exc}"
            expected = merged_reference(ci, local_base[path], local_head[path])
            if expected is None:
                return False, f"{path}: the change's delta conflicts with skewed lines"
            if _canonical(current) != _canonical(expected):
                return False, f"{path} is not CI's file plus this change's delta"
        return True, f"each skewed file == {base} + the local {base}->checkout delta"
    finally:
        for tree in trees:
            if tree.exists():
                run(["git", "worktree", "remove", "--force", str(tree)], REPO)
        shutil.rmtree(tmp, ignore_errors=True)


def _git_stdout(*args: str) -> tuple[int, str]:
    """Run git keeping stdout and stderr APART.

    ``run()`` merges them, which is right for a check's report and wrong for
    parsing: git writes "warning: in the working copy of 'x.py', LF will be
    replaced by CRLF" to stderr, and merged into a ``--name-only`` listing it
    became a "filename" that could never be restored. On a Windows checkout
    that warning is routine, so every leak would have been reported as
    unrecoverable. Caught by this module's own self-test.
    """
    proc = subprocess.run(
        ["git", *args], cwd=str(REPO),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace",
    )
    return proc.returncode, proc.stdout or ""


CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"


def _ci_paths_ignore() -> list[list[str]]:
    """Every ``paths-ignore`` list in ci.yml, read from the file itself.

    Read, not restated: a copy here would drift from CI's, and the gate would
    then skip a change CI tests (or test one CI skips). Parsed by hand so the
    hook needs nothing beyond the standard library.
    """
    try:
        lines = CI_WORKFLOW.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    lists: list[list[str]] = []
    i = 0
    while i < len(lines):
        if lines[i].strip() == "paths-ignore:":
            items: list[str] = []
            i += 1
            while i < len(lines):
                m = re.match(r"^\s+-\s+['\"]?([^'\"#]+?)['\"]?\s*(#.*)?$", lines[i])
                if not m:
                    break
                items.append(m.group(1).strip())
                i += 1
            if items:
                lists.append(items)
            continue
        i += 1
    return lists


def _github_glob(pattern: str) -> re.Pattern[str]:
    """GitHub Actions path-filter semantics, NOT fnmatch's.

    In a workflow filter ``*`` stops at ``/`` and only ``**`` crosses it, so
    CI's ``'*.md'`` ignores README.md at the root but still runs for
    architecture/DATABASE_SCHEMA.md. ``fnmatch`` lets ``*`` cross ``/``, which
    would have skipped the gate for changes CI goes on to test.
    """
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def docs_only_change() -> tuple[bool, list[str]]:
    """Does this branch change only files CI's test workflow ignores?

    Compared against ``origin/main``, because CI's tests run on the pull
    request and a PR's change set is its diff from the base. A file must be
    ignored by EVERY ``paths-ignore`` list (push and pull_request), since CI
    skipping one event but not the other still runs the tests.

    Fails safe in both directions that matter: if the rules cannot be read, or
    nothing differs from main, this says "not docs-only" and the full gate runs.
    """
    rule_sets = _ci_paths_ignore()
    if not rule_sets:
        return False, []
    _git_stdout("fetch", "-q", "origin", "main")
    code, out = _git_stdout("diff", "--name-only", "-z", "origin/main...HEAD")
    if code != 0:
        return False, []
    changed = sorted(p for p in out.split("\0") if p)
    if not changed:
        return False, []
    compiled = [[_github_glob(p) for p in rules] for rules in rule_sets]
    for path in changed:
        for rules in compiled:
            if not any(r.match(path) for r in rules):
                return False, changed
    return True, changed


def _dirty_tracked_files() -> set[str]:
    """Tracked files that currently differ from HEAD."""
    # -z: NUL-separated, so a path containing a newline cannot split in two.
    code, out = _git_stdout("diff", "--name-only", "-z", "HEAD")
    if code != 0:
        return set()
    return {p for p in out.split("\0") if p}


def _restore_harness_leaks(before: set[str]) -> list[str]:
    """Put back any tracked file a check modified, and report it.

    A test that patches a REAL source file and restores it only on a clean
    exit (a local mutation harness, for example) leaves the file mutated when
    it crashes -- and every later test in the run then starts from a sabotaged
    baseline. Measured once: 23 source files left mutated, including
    ``llm_circuit_breaker`` reporting an open breaker as closed.

    That is the most dangerous thing this script can do, because the obvious
    next step after a gate run is ``git commit -a``.

    Only files that were CLEAN when the gate started are restored. A file the
    developer was already editing is left exactly as it is and reported
    instead: restoring it would silently discard their uncommitted work, which
    is worse than the leak.
    """
    after = _dirty_tracked_files()
    leaked = sorted(after - before)
    if leaked:
        _git_stdout("checkout", "--", *leaked)
    still = sorted(_dirty_tracked_files() - before)
    touched_own = sorted(before & after)
    if leaked:
        print(f"\n  {Colour.WARN}restored {len(leaked)} source file(s) a check "
              f"left modified{Colour.OFF} -- a mutation harness exited without "
              f"cleaning up:")
        for f in leaked:
            print(f"    {f}")
    if still:
        print(f"  {Colour.BAD}could NOT restore:{Colour.OFF} {', '.join(still)}")
    if touched_own:
        print(f"  {Colour.DIM}(left alone -- you were already editing these: "
              f"{', '.join(touched_own)}){Colour.OFF}")
    return leaked


def main() -> int:
    """Run the gate, and never hand back a tree it has altered."""
    before = _dirty_tracked_files()
    try:
        return _main()
    finally:
        _restore_harness_leaks(before)


def _main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--quick", action="store_true",
                    help="skip the slow suites (weaker; CI may still fail)")
    ap.add_argument("--only", choices=["backend", "frontend", "repo", "docs"],
                    help="run one group only")
    ap.add_argument("--list", action="store_true", help="list checks and exit")
    ap.add_argument("--all", action="store_true",
                    help="keep going after the first failure (default: stop, so a "
                         "one-second lint error does not wait behind a 30-minute suite)")
    ap.add_argument("--no-colour", action="store_true")
    ap.add_argument("--full", action="store_true",
                    help="run every check even when only docs changed")
    args = ap.parse_args()

    if args.no_colour or os.environ.get("NO_COLOR"):
        Colour.off()

    checks = build_checks()
    if args.only:
        checks = [c for c in checks if c.group == args.only]
    if args.quick:
        checks = [c for c in checks if not c.slow]

    if args.list:
        for c in checks:
            tag = " (slow)" if c.slow else ""
            print(f"  [{c.group}] {c.name}{tag}")
        return 0

    # Documentation merges without running tests (standing rule), and CI's
    # paths-ignore already skips its test workflow for exactly these files.
    # Without this the hook ran the full ~18-minute gate on a one-line tracker
    # edit, and the only way through was SKIP_PUSH_CHECK -- a bypass that, used
    # routinely, stops meaning anything.
    if not args.full:
        docs_only, changed = docs_only_change()
        if docs_only:
            print(f"{Colour.OK}Docs-only change{Colour.OFF} "
                  f"({len(changed)} file(s), all ignored by CI's paths-ignore) "
                  f"-- skipping the checks, as CI will.")
            for p in changed[:10]:
                print(f"  {Colour.DIM}{p}{Colour.OFF}")
            print(f"{Colour.DIM}Run them anyway with --full.{Colour.OFF}")
            # Except the secret scan: the Secret scan workflow runs on every
            # path, and a token pasted into a README is what it is for.
            ok, summary = check_gitleaks()
            if not ok:
                print(f"\n{Colour.BAD}repo: secret scan (gitleaks) failed{Colour.OFF}\n{summary}")
                return 1
            print(f"{Colour.DIM}repo: secret scan (gitleaks): {summary}{Colour.OFF}")
            return 0

    print(f"{Colour.DIM}Running {len(checks)} checks that mirror CI. "
          f"Ctrl-C is safe.{Colour.OFF}\n")

    failures: list[tuple[str, str]] = []
    warnings: list[str] = []
    started = time.time()

    for c in checks:
        t0 = time.time()
        _progress(c.name)
        if c.fn is not None:
            ok, out = c.fn()
            code = 0 if ok else 1
        else:
            code, out = run(c.cmd, c.cwd, c.env)
        secs = time.time() - t0

        if code != 0 and c.name == "backend: full test suite":
            all_known, known, unknown = backend_failures_are_all_known(out)
            if all_known:
                print(f"{_clear()}  {Colour.WARN}~{Colour.OFF} {c.name} "
                      f"{Colour.DIM}({secs:.0f}s){Colour.OFF}")
                for k in known:
                    # ``k`` is a node id; the reason lives on whichever entry
                    # covered it, which may be its file.
                    reason = KNOWN_LOCAL_FAILURES.get(_allowlist_key_for(k) or "", "")
                    warnings.append(f"{k} failed or errored locally - known: {reason}")
                continue
            out += "\n\nUnexpected failures or errors (not in KNOWN_LOCAL_FAILURES):\n  " + \
                   "\n  ".join(unknown)

        if code == 0:
            print(f"{_clear()}  {Colour.OK}OK{Colour.OFF} {c.name} "
                  f"{Colour.DIM}({secs:.0f}s){Colour.OFF}")
        else:
            print(f"{_clear()}  {Colour.BAD}FAIL{Colour.OFF} {c.name} "
                  f"{Colour.DIM}({secs:.0f}s){Colour.OFF}")
            failures.append((c.name, out[-4000:]))
            if not args.all:
                # The list is ordered cheapest-first precisely so this can stop
                # early. Without it, a ruff error found in ONE SECOND still cost
                # the full ~40 minutes before the hook said so -- measured on
                # this gate's own first end-to-end test.
                remaining = len(checks) - checks.index(c) - 1
                if remaining:
                    print(f"  {Colour.DIM}stopping here; {remaining} check(s) not "
                          f"run (--all runs them anyway){Colour.OFF}")
                break

    # Reference drift is not a subprocess check; it compares against origin/main.
    # Skipped when something already failed, for the same reason as above.
    if (not args.only or args.only == "docs") and not (failures and not args.all):
        _progress("docs: reference drift vs origin/main")
        ok, detail = check_reference_drift()
        if ok:
            print(f"{_clear()}  {Colour.OK}OK{Colour.OFF} docs: reference drift "
                  f"{Colour.DIM}({detail}){Colour.OFF}")
        else:
            print(f"{_clear()}  {Colour.BAD}FAIL{Colour.OFF} docs: reference drift")
            failures.append(("docs: reference drift", detail))

    total = time.time() - started
    print()

    for w in warnings:
        print(f"  {Colour.WARN}known local failure{Colour.OFF}: {w}")
    if warnings:
        print()

    if failures:
        print(f"{Colour.BAD}{len(failures)} check(s) failed{Colour.OFF} "
              f"in {total:.0f}s — CI would fail too.\n")
        for name, out in failures:
            rule = "-" * max(0, 60 - len(name))
            print(f"{Colour.BAD}-- {name} {rule}{Colour.OFF}")
            print(out.rstrip()[-2000:])
            print()
        print("Fix these, or push deliberately with SKIP_PUSH_CHECK=1 git push")
        return 1

    if args.quick:
        print(f"{Colour.WARN}Quick mode: the slow suites did not run, so this "
              f"does NOT predict CI.{Colour.OFF}")
    print(f"{Colour.OK}All {len(checks)} checks passed{Colour.OFF} in {total:.0f}s.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
