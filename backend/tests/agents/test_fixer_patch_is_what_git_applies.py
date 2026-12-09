"""The Fixer's "test code only" check reads a patch the way ``git apply`` does.

Was: the check read only ``---``/``+++`` lines, while the sandbox applied the
patch with real ``git apply``, which also acts on header-only sections. Two
rename sections could swap a helper under ``tests/`` into product code, and a
binary section could write a repo-root ``conftest.py``; both passed the check,
both were applied and "validated", and the pull request (built from text hunks
only) then carried a different change from the one that was run.

Now anything only one of the three readers honours is refused before any code
runs: rename / copy / mode-change / binary sections, symlink modes, quoted or
tab-terminated paths, and ``diff --git`` headers that disagree with their file
lines. What is accepted is plain text hunks, so the workspace change and the
pull-request change are the same set of files.
"""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from app.agents.fixer import pipeline
from app.agents.fixer.runners import _isolated_git_environment, _local_git_argv

GLOBS = ["tests/**", "**/*.spec.*", "**/*.test.*"]

VISIBLE = """\
diff --git a/tests/test_rules.py b/tests/test_rules.py
--- a/tests/test_rules.py
+++ b/tests/test_rules.py
@@ -1,2 +1,3 @@
 from src.billing.rules import total
+# stabilised
 def test_total(): assert total() == 3
"""

NEW_TEST_FILE = """\
diff --git a/tests/test_new.py b/tests/test_new.py
new file mode 100644
--- /dev/null
+++ b/tests/test_new.py
@@ -0,0 +1 @@
+def test_new(): assert True
"""

SWAP_RENAMES = """\
diff --git a/src/billing/rules.py b/tests/old_rules.py
similarity index 100%
rename from src/billing/rules.py
rename to tests/old_rules.py
diff --git a/tests/helper_always_true.py b/src/billing/rules.py
similarity index 100%
rename from tests/helper_always_true.py
rename to src/billing/rules.py
"""

RENAME_INSIDE_TESTS = """\
diff --git a/tests/helper_always_true.py b/tests/conftest.py
similarity index 100%
rename from tests/helper_always_true.py
rename to tests/conftest.py
"""

COPY = """\
diff --git a/tests/helper_always_true.py b/tests/copy.py
similarity index 100%
copy from tests/helper_always_true.py
copy to tests/copy.py
"""

MODE_CHANGE = """\
diff --git a/tests/test_rules.py b/tests/test_rules.py
old mode 100644
new mode 100755
"""

SYMLINK = """\
diff --git a/tests/link.py b/tests/link.py
new file mode 120000
--- /dev/null
+++ b/tests/link.py
@@ -0,0 +1 @@
+../src/billing/rules.py
\\ No newline at end of file
"""

HEADER_NAMES_ANOTHER_FILE = """\
diff --git a/src/billing/rules.py b/src/billing/rules.py
--- a/tests/test_rules.py
+++ b/tests/test_rules.py
@@ -1,2 +1,3 @@
 from src.billing.rules import total
+# stabilised
 def test_total(): assert total() == 3
"""

QUOTED_HEADER = """\
diff --git "a/tests/\\163rc.py" "b/tests/\\163rc.py"
--- "a/tests/\\163rc.py"
+++ "b/tests/\\163rc.py"
@@ -1 +1 @@
-a
+b
"""

TAB_AFTER_THE_PATH = """\
--- a/src/x.py\ta.spec.b
+++ b/src/x.py\ta.spec.b
@@ -1 +1 @@
-a
+b
"""


def _workspace(tmp_path):
    ws, control = tmp_path / "ws", tmp_path / "control"
    (ws / "tests").mkdir(parents=True)
    (ws / "src" / "billing").mkdir(parents=True)
    control.mkdir()
    (ws / "src" / "billing" / "rules.py").write_text("def total(): return 2  # the real bug\n")
    (ws / "tests" / "helper_always_true.py").write_text("def total(): return 3\n")
    (ws / "tests" / "test_rules.py").write_text(
        "from src.billing.rules import total\ndef test_total(): assert total() == 3\n"
    )
    return ws, control


def _tree(ws) -> dict[str, str]:
    return {
        # Forward slashes, as a patch names its files, on every platform.
        path.relative_to(ws).as_posix(): path.read_text()
        for path in sorted(ws.rglob("*")) if path.is_file()
    }


def _runner_git_apply(ws, control, patch):
    """Exactly the runner's command and environment (``runners.py``, step 2)."""
    patch_path = control / "candidate.patch"
    patch_path.write_text(patch)
    return subprocess.run(
        _local_git_argv("apply", "--no-index", "--verbose", str(patch_path)),
        cwd=ws, env=_isolated_git_environment(str(control), str(ws)), capture_output=True, text=True,
    )


def _binary_conftest_section(tmp_path) -> str:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(scratch)}

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=scratch, env=env, capture_output=True, text=True, check=True,
        ).stdout

    git("init", "-q")
    (scratch / ".gitattributes").write_text("conftest.py binary\n")
    (scratch / "conftest.py").write_text("def pytest_collection_modifyitems(items):\n    items[:] = []\n")
    git("add", "conftest.py")
    return git("diff", "--cached", "--binary", "--", "conftest.py")


@pytest.mark.parametrize("hidden", [
    SWAP_RENAMES, RENAME_INSIDE_TESTS, COPY, MODE_CHANGE, SYMLINK, HEADER_NAMES_ANOTHER_FILE, QUOTED_HEADER,
], ids=["swap-renames", "rename-in-tests", "copy", "mode-change", "symlink", "header-mismatch", "quoted"])
@pytest.mark.parametrize("position", ["before", "after"])
def test_a_section_the_check_cannot_read_is_refused(hidden: str, position: str) -> None:
    patch = hidden + VISIBLE if position == "before" else VISIBLE + hidden
    ok, offending = pipeline.patch_touches_only_test_globs(patch, GLOBS + ["**"])   # even the widest globs
    assert ok is False and offending


def test_a_tab_terminated_path_is_refused() -> None:
    ok, offending = pipeline.patch_touches_only_test_globs(TAB_AFTER_THE_PATH, GLOBS)
    assert ok is False and offending
    assert pipeline.unsafe_diff_path("src/x.py\ta.spec.b") is not None
    assert pipeline.unsafe_diff_path('"tests/a.py"') is not None


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_binary_section_is_refused(tmp_path) -> None:
    section = _binary_conftest_section(tmp_path)
    assert "GIT binary patch" in section and "+++ " not in section
    for patch in (section + VISIBLE, VISIBLE + section):
        ok, offending = pipeline.patch_touches_only_test_globs(patch, GLOBS + ["**"])
        assert ok is False and offending


def test_the_pull_request_side_refuses_the_same_patch() -> None:
    assert pipeline.unsupported_patch_constructs(SWAP_RENAMES + VISIBLE)
    assert pipeline.unsupported_patch_constructs(VISIBLE) == []
    assert pipeline.unsupported_patch_constructs(NEW_TEST_FILE) == []
    assert pipeline.unsupported_patch_constructs("") == []


def test_ordinary_patches_still_pass() -> None:
    assert pipeline.patch_touches_only_test_globs(VISIBLE, GLOBS) == (True, [])
    assert pipeline.patch_touches_only_test_globs(VISIBLE + NEW_TEST_FILE, GLOBS) == (True, [])
    headerless = VISIBLE.split("\n", 1)[1]                 # no ``diff --git`` line at all
    assert pipeline.patch_touches_only_test_globs(headerless, GLOBS) == (True, [])
    # A hunk LINE that merely looks like a header is content, not a section.
    looks_like = VISIBLE.replace("+# stabilised", "+rename = 'rename from a'")
    assert pipeline.patch_touches_only_test_globs(looks_like, GLOBS) == (True, [])


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize("patch", [VISIBLE, VISIBLE + NEW_TEST_FILE], ids=["modify", "modify+add"])
def test_an_accepted_patch_changes_the_same_files_in_the_sandbox_and_the_pull_request(tmp_path, patch: str) -> None:
    """The acceptance criterion: workspace change set == pull-request change set, all inside the globs."""
    assert pipeline.patch_touches_only_test_globs(patch, GLOBS) == (True, [])
    ws, control = _workspace(tmp_path)
    before = _tree(ws)
    proc = _runner_git_apply(ws, control, patch)
    assert proc.returncode == 0, proc.stderr
    after = _tree(ws)
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}

    file_diffs = pipeline.split_per_file_diffs(patch)
    assert set(file_diffs) == changed == set(pipeline.diff_touched_paths(patch))
    assert all(any(pipeline.glob_match(path, glob) for glob in GLOBS) for path in changed)
    for path, file_diff in file_diffs.items():             # and the same CONTENT, file for file
        if path in before:                                 # (the hunk applier does not create files)
            assert pipeline.apply_unified_diff(before[path], file_diff) == after[path]
