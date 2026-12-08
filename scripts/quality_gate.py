#!/usr/bin/env python3
"""TestLookup quality gates — single entry point.

Each guard codifies one cross-cutting invariant of the codebase (the full
list is in architecture/DEVELOPER_GUIDE.md §1) so future changes cannot
silently degrade code quality. Run locally with::

    make quality-gate

or directly::

    python scripts/quality_gate.py             # run every guard
    python scripts/quality_gate.py --list      # show guard names
    python scripts/quality_gate.py --only backend.no-print frontend.clipboard-util

Guards are grouped by surface (``backend``, ``frontend``, ``database``,
``agents``). Each guard:

* Walks the relevant files.
* Reports violations as ``file:line: message``.
* Subtracts the baseline at ``scripts/quality-gate-baselines/<name>.txt``
  (one **content fingerprint** per line, ``#`` comments allowed) so
  existing, intentional exceptions stay tolerated. **New** violations
  fail the guard (exit code 1). This is the "ratchet" the team agreed
  on — gates only get stricter from here.

Baseline entries are keyed by *what* is tolerated, not by *where* it sits:
``sha256(relpath | enclosing function | normalized source line | nth-dup)``.
Line numbers are not part of the key, so inserting lines above a tolerated
violation is a no-op. Editing that line, or moving/renaming the function
around it, does re-report it — the exemption was granted for specific code.
See the "Baseline fingerprints" block below for the full rationale.

To accept a new baseline entry (rare — usually you fix the code instead):

    python scripts/quality_gate.py --only <guard> --update-baseline

Hand-editing a baseline file is not a workflow: the keys are hashes, so the
only way to add one is to regenerate it and explain the entry in review.

The CI workflow runs this script as a required job. ``--update-baseline``
is *not* run in CI, so a baseline change must be reviewed in a PR.
"""
from __future__ import annotations

import argparse
import ast
import bisect
import fnmatch
import hashlib
import io
import json
import re
import subprocess
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
BASELINE_DIR = REPO_ROOT / "scripts" / "quality-gate-baselines"

# Colour helpers — disabled when the terminal isn't a TTY (CI logs).
_USE_COLOR = sys.stdout.isatty() if hasattr(sys.stdout, "isatty") else False
RED = "\033[31m" if _USE_COLOR else ""
GREEN = "\033[32m" if _USE_COLOR else ""
YELLOW = "\033[33m" if _USE_COLOR else ""
BLUE = "\033[34m" if _USE_COLOR else ""
DIM = "\033[2m" if _USE_COLOR else ""
RESET = "\033[0m" if _USE_COLOR else ""


# ── Baseline fingerprints ────────────────────────────────────────────────────
#
# A baseline entry used to be ``<relpath>:<lineno>``. That made every guard
# hostage to line drift: inserting a line ANYWHERE above a tolerated match
# re-reported it as a brand-new violation. On 2026-08-21 that fired twice in a
# single session against the same untouched ``run_triage_agent(`` call in
# ``analysis_agent.py`` (631 -> 642 -> 684), each time because unrelated code
# was added above it. The cost is not the two-second edit; it is that bumping a
# baseline number becomes reflex, and a reflex is exactly how a genuinely new
# violation gets waved through.
#
# So an entry now fingerprints WHAT is tolerated, not WHERE it sits:
#
#     sha256(relpath | enclosing function | normalized matched line | nth-dup)
#
# * Line numbers are absent from the key, so code moving up or down is a no-op.
# * The matched line's own text IS in the key, so editing the tolerated line
#   re-reports it. Deliberate: the exemption was granted for specific code.
# * The enclosing function (Python only, via AST) is in the key, so moving the
#   call into another function — or renaming that function — re-reports it too.
#   Same reasoning: the reviewer approved a call in a named place.
# * ``nth-dup`` separates two byte-identical matches inside one function, so
#   baselining one does not silently tolerate its twin.
#
# File-level violations (``line=0``, e.g. "this module never calls X") key on
# the path alone, which was already drift-proof. Files with no AST we can parse
# (``.ts``, ``.tsx``, ``.yaml``, unparseable Python) contribute an empty scope
# component; path plus line text still keys them stably.
#
# Known, accepted blind spots: two identical lines in one function that swap
# places keep each other's keys (they are interchangeable by definition), and a
# function moved verbatim to another module re-reports, because the path
# changed — which is worth a second look anyway.

_WHITESPACE_RE = re.compile(r"\s+")
_FILE_LEVEL_TEXT = "<file>"

# The AST parse is the only expensive step, and its cache is keyed on a digest
# of the source it parsed — NOT on (path, mtime, size). A size-preserving
# rewrite inside one mtime tick collides under that stamp, and this cache
# feeds baseline keys: a stale hit would silently fingerprint the wrong line.
# Content addressing cannot go stale by construction. Lines themselves are
# always read fresh; it is a read plus splitlines.
_SCOPE_CACHE: dict[tuple[str, str], list[tuple[int, int, str]]] = {}


def _source_lines(path: Path) -> list[str]:
    """Lines of ``path``, or ``[]`` when it cannot be read. Guards do report
    violations against files that do not exist ("expected owner missing"), so
    this must never raise."""
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (UnicodeDecodeError, OSError):
        return []


def _python_scopes(path: Path) -> list[tuple[int, int, str]]:
    """``(start_line, end_line, dotted_qualname)`` for every class/def in a
    Python file. Best-effort: a file that will not parse yields no scopes
    rather than blowing up the gate (ruff and pytest own syntax errors)."""
    if path.suffix != ".py":
        return []
    source = "\n".join(_source_lines(path))
    stamp = (path.as_posix(), hashlib.sha256(source.encode("utf-8")).hexdigest())
    cached = _SCOPE_CACHE.get(stamp)
    if cached is not None:
        return cached

    spans: list[tuple[int, int, str]] = []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        _SCOPE_CACHE[stamp] = spans
        return spans

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qual = f"{prefix}.{child.name}" if prefix else child.name
                # Decorators sit above the ``def``, and a match on one belongs
                # to the function it decorates.
                start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                end = getattr(child, "end_lineno", None) or child.lineno
                spans.append((start, end, qual))
                walk(child, qual)
            else:
                walk(child, prefix)

    walk(tree, "")
    _SCOPE_CACHE[stamp] = spans
    return spans


def _enclosing_scope(path: Path, line: int) -> str:
    """Dotted name of the innermost class/def containing ``line``, else ""."""
    if line <= 0:
        return ""
    best = ""
    best_span: Optional[int] = None
    for start, end, qual in _python_scopes(path):
        if start <= line <= end:
            span = end - start
            if best_span is None or span < best_span:
                best_span, best = span, qual
    return best


def _normalize_line(text: str) -> str:
    """Collapse runs of whitespace so re-indenting a tolerated line (a wrapping
    ``if``, a reformat) does not invalidate its baseline entry."""
    return _WHITESPACE_RE.sub(" ", text.strip())


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class Violation:
    """One occurrence of a forbidden pattern.

    ``key`` is what we match against the baseline file: a content fingerprint
    that survives line drift (see "Baseline fingerprints" above).
    ``occurrence`` is filled in by :func:`assign_occurrences` for the rare case
    of two identical matches in one scope; leave it 0 when hand-constructing."""

    file: Path
    line: int
    message: str
    occurrence: int = 0

    @property
    def relpath(self) -> str:
        return self.file.relative_to(REPO_ROOT).as_posix()

    @property
    def source_line(self) -> str:
        """The matched line, normalized. ``<file>`` for file-level violations."""
        if self.line <= 0:
            return _FILE_LEVEL_TEXT
        lines = _source_lines(self.file)
        if 1 <= self.line <= len(lines):
            return _normalize_line(lines[self.line - 1])
        return ""

    @property
    def scope(self) -> str:
        return _enclosing_scope(self.file, self.line)

    def identity_parts(self) -> tuple[str, str, str]:
        """Everything but the duplicate counter — the grouping key used to
        assign ``occurrence``."""
        return (self.relpath, self.scope, self.source_line)

    @property
    def key(self) -> str:
        rel, scope, text = self.identity_parts()
        raw = chr(0).join([rel, scope, text, str(self.occurrence)])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    @property
    def annotation(self) -> str:
        """Human-readable pointer written beside the key in the baseline file.
        Regenerated on every ``--update-baseline`` and never matched against —
        it exists so a reviewer can tell what a hash is tolerating."""
        rel, scope, text = self.identity_parts()
        bits = [f"{rel}:{self.line}" if self.line > 0 else rel]
        if scope:
            bits.append(f"in {scope}")
        if text and text != _FILE_LEVEL_TEXT:
            bits.append(_truncate(text, 80))
        if self.occurrence:
            bits.append(f"(match #{self.occurrence + 1})")
        return "  ".join(bits)

    def format(self) -> str:
        return f"{self.relpath}:{self.line}: {self.message}"


def assign_occurrences(violations: list[Violation]) -> list[Violation]:
    """Number violations that fingerprint identically (same file, same
    enclosing function, byte-identical line) so each keeps its own baseline
    entry. Guards emit in file order, so the numbering is stable unless the
    identical siblings are themselves reordered."""
    counts: dict[tuple[str, str, str], int] = {}
    for v in violations:
        parts = v.identity_parts()
        v.occurrence = counts.get(parts, 0)
        counts[parts] = v.occurrence + 1
    return violations


# A fingerprint: 16 lowercase hex chars. Anything else in a baseline file is a
# leftover from the old <relpath>:<lineno> scheme.
_BASELINE_KEY_RE = re.compile(r"^[0-9a-f]{16}$")

_BASELINE_NOTES_MARKER = (
    "# ---- notes below this line are preserved across --update-baseline ----"
)

_BASELINE_HEADER = (
    "# Auto-generated by scripts/quality_gate.py --update-baseline. Do not hand-edit.\n"
    "#\n"
    "# Each entry is a content fingerprint of one tolerated violation:\n"
    "#   sha256(relpath | enclosing function | normalized matched line | nth-dup)\n"
    "# Line numbers are NOT part of the key, so inserting lines above a tolerated\n"
    "# violation does not re-report it. Editing that line, or moving/renaming the\n"
    "# function around it, DOES — on purpose: the exemption was granted for\n"
    "# specific code, so changed code deserves a fresh look.\n"
    "#\n"
    "# The text after `#` on an entry line is a pointer for humans. It is\n"
    "# regenerated on every run and is never matched against.\n"
    "#\n"
    "# Reviewed in PR; remove entries as the code is cleaned up.\n"
)

# Header lines written by the pre-fingerprint format. Dropped on rewrite so the
# migration does not stack two headers; every other comment is a human note and
# survives.
_LEGACY_HEADER_LINES = {
    "# Auto-generated by scripts/quality_gate.py --update-baseline.",
    "# Each line is a tolerated <relpath>:<lineno> match for this guard.",
    "# Reviewed in PR; remove entries as the code is cleaned up.",
}


@dataclass
class Guard:
    name: str
    description: str
    check: Callable[[], list[Violation]]
    fix_hint: str = ""
    # A COUNT ratchet (W29a): ``check`` already subtracts its per-file
    # baseline, and ``update`` rewrites that baseline (<name>.counts.json).
    update: Callable[[], None] | None = None

    @property
    def baseline_path(self) -> Path:
        if self.update is not None:
            return BASELINE_DIR / f"{self.name.replace('.', '__')}.counts.json"
        return BASELINE_DIR / f"{self.name.replace('.', '__')}.txt"

    def load_baseline(self) -> dict[str, str]:
        """Map every baseline entry to its human-readable annotation.

        A dict rather than a set so the stale-entry warning can say *what* a
        hash was tolerating. Membership tests (``key in baseline``) read the
        same as they did against the old set."""
        if not self.baseline_path.exists():
            return {}
        entries: dict[str, str] = {}
        for raw in self.baseline_path.read_text(encoding="utf-8").splitlines():
            entry, _, note = raw.partition("#")
            entry = entry.strip()
            if entry:
                entries[entry] = note.strip()
        return entries

    def load_notes(self) -> list[str]:
        """Hand-written commentary in the baseline file, which explains *why*
        entries are tolerated and must outlive a regeneration.

        Two baselines carry paragraphs of it — ``repo.no-gitignored-source``
        documents GIT-001, ``backend.structlog-positional-args`` documents why
        it is empty on purpose — and losing that to an ``--update-baseline``
        would be a real loss."""
        if not self.baseline_path.exists():
            return []
        lines = self.baseline_path.read_text(encoding="utf-8").splitlines()
        if _BASELINE_NOTES_MARKER in lines:
            lines = lines[lines.index(_BASELINE_NOTES_MARKER) + 1:]
            return [ln for ln in lines if ln.lstrip().startswith("#")]
        # Pre-fingerprint file: every comment that is not old boilerplate.
        return [
            ln for ln in lines
            if ln.lstrip().startswith("#") and ln.strip() not in _LEGACY_HEADER_LINES
        ]

    def save_baseline(self, entries: Iterable["Violation | str"]) -> None:
        """Rewrite the baseline file. Accepts Violations (which carry their own
        annotation) or bare key strings. Entries sort by the location they came
        from, not by hash, so the file stays readable and diffs stay small."""
        rows: dict[str, tuple[tuple[str, int, str], str]] = {}
        for entry in entries:
            if isinstance(entry, Violation):
                rows.setdefault(
                    entry.key,
                    ((entry.relpath, entry.line, entry.key), entry.annotation),
                )
            else:
                key = str(entry)
                rows.setdefault(key, (("", 0, key), ""))

        if not rows and not self.baseline_path.exists():
            # Guards that ship at zero with no baseline file are absolute
            # rules, not ratchets. A repo-wide --update-baseline must not
            # hand them an empty file and turn them into ratchets.
            return

        notes = self.load_notes()
        BASELINE_DIR.mkdir(parents=True, exist_ok=True)
        out = [_BASELINE_HEADER.rstrip("\n"), _BASELINE_NOTES_MARKER]
        out.extend(notes)
        for key, (_sort, annotation) in sorted(rows.items(), key=lambda kv: kv[1][0]):
            out.append(f"{key}  # {annotation}" if annotation else key)
        # newline="" suppresses the platform translation write_text would
        # do: the file must come out byte-identical whether it was
        # regenerated on a developer's Windows box or by CI on Linux
        # (.gitattributes pins these to eol=lf).
        with self.baseline_path.open("w", encoding="utf-8", newline="") as fh:
            fh.write(chr(10).join(out) + chr(10))


# ── File walking helpers ─────────────────────────────────────────────────────

_EXCLUDE_DIR_NAMES = {
    "node_modules", ".venv", "venv", "__pycache__", "dist", "build",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "htmlcov",
    "playwright-report", "test-results", "target", ".git",
}


def iter_files(root: Path, suffixes: tuple[str, ...]) -> Iterable[Path]:
    """Yield files under ``root`` matching any of ``suffixes``,
    skipping vendored / generated directories."""
    if not root.exists():
        return
    for path in root.rglob("*"):
        if path.is_dir():
            continue
        if any(part in _EXCLUDE_DIR_NAMES for part in path.parts):
            continue
        if path.suffix in suffixes:
            yield path


def grep_lines(path: Path, pattern: re.Pattern[str]) -> list[tuple[int, str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []
    out: list[tuple[int, str]] = []
    for i, line in enumerate(text.splitlines(), start=1):
        if pattern.search(line):
            out.append((i, line))
    return out


def python_string_lines(path: Path) -> set[int]:
    """Return the set of 1-indexed line numbers that fall entirely
    inside a string literal (including docstrings + triple-quoted
    blocks). Used to skip pattern matches that occur in prose."""
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return set()
    in_string: set[int] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.STRING:
                (start_line, _), (end_line, _) = tok.start, tok.end
                for ln in range(start_line, end_line + 1):
                    in_string.add(ln)
    except (tokenize.TokenizeError, IndentationError, SyntaxError):
        # Tokenizer is best-effort — broken files surface in pytest/ruff,
        # not here. Falling back to "no string lines" means we may
        # double-count one or two false positives in pathological files.
        return set()
    return in_string


# ── Backend guards ───────────────────────────────────────────────────────────

_PRINT_RE = re.compile(r"^\s*print\s*\(")


def _backend_no_print() -> list[Violation]:
    """``print()`` in app code leaks to stdout instead of structlog;
    structlog is the only allowed log path so trace correlation +
    PII redaction stay intact."""
    root = REPO_ROOT / "backend" / "app"
    violations: list[Violation] = []
    for path in iter_files(root, (".py",)):
        for ln, _ in grep_lines(path, _PRINT_RE):
            violations.append(Violation(
                path, ln,
                "print() in backend/app/ — use structlog (logger.info / .warning / .error)",
            ))
    return violations


#: The two modules that own the role ladder (enterprise roles E00).
_RANK_HELPER_HOMES = {"backend/app/core/permissions.py", "backend/app/core/deps.py"}


def _is_user_role_member(node: ast.AST) -> bool:
    """``UserRole.X`` or ``UserRole.X.value``."""
    if isinstance(node, ast.Attribute) and node.attr == "value":
        node = node.value
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "UserRole"
    )


def _is_viewer(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and node.value == "VIEWER":
        return True
    if isinstance(node, ast.Attribute) and node.attr == "value":
        node = node.value
    return _is_user_role_member(node) and isinstance(node, ast.Attribute) and node.attr == "VIEWER"


#: The SPA modules that own the role order (enterprise roles E00): the role-aware helpers, the vocabulary, and
#: the shell's rank-only hook (kept as small as it was: the eager bundle has a few bytes of headroom).
_FRONTEND_ROLE_ORDER_HOMES = {
    "frontend/src/lib/roles.ts",
    "frontend/src/types/permissions.ts",
    "frontend/src/hooks/usePermissions.ts",
}
_FRONTEND_ROLE_ORDER_INDEX = re.compile(r"\bROLE_ORDER\.indexOf\(")
_FRONTEND_RANK_LIST = re.compile(
    r"\[\s*['\"]VIEWER['\"]\s*,\s*['\"]TESTER['\"]\s*,\s*['\"]QA_ENGINEER['\"]\s*,\s*['\"]QA_LEAD['\"]\s*,\s*['\"]ADMIN['\"]"
)


def _frontend_single_role_order(root: Optional[Path] = None) -> list[Violation]:
    """The SPA ranks roles only through ``src/lib/roles.ts`` (``roleRank`` / ``roleAtLeast``).

    The frontend twin of ``backend.single-role-rank-helper``: a page that kept its
    own ``ROLE_ORDER`` ranked a job role (RELEASE_MANAGER, ...) at -1 -- below
    VIEWER -- and offered or hid controls differently from the server. Fails,
    outside ``lib/roles.ts``, ``types/permissions.ts`` (where ``RANK_ROLES``
    lives) and ``hooks/usePermissions.ts`` (the shell's rank-only hook), on
    ``ROLE_ORDER.indexOf(`` and on an array literal of the five ranks in order. Test files are skipped (they may spell the ladder out on purpose);
    comment lines are skipped.
    """
    root = root or (REPO_ROOT / "frontend" / "src")
    violations: list[Violation] = []
    for path in iter_files(root, (".ts", ".tsx")):
        try:
            rel = path.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            rel = path.as_posix()
        if rel in _FRONTEND_ROLE_ORDER_HOMES or ".test." in path.name:
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(lines, 1):
            stripped = line.lstrip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            if _FRONTEND_ROLE_ORDER_INDEX.search(line):
                violations.append(Violation(
                    path, number, "ROLE_ORDER.indexOf(...) — rank a role with roleRank / roleAtLeast from @/lib/roles",
                ))
            elif _FRONTEND_RANK_LIST.search(line):
                violations.append(Violation(
                    path, number, "a literal list of the five ranks — use RANK_ROLES from @/types/permissions",
                ))
    return violations


def _backend_single_role_rank_helper(root: Optional[Path] = None) -> list[Violation]:
    """Every rank lookup goes through ``app.core.permissions.rank_index``.

    The ladder (VIEWER < TESTER < QA_ENGINEER < QA_LEAD < ADMIN) used to be copied
    into five modules, each indexing it its own way. A role that is not a rung --
    RELEASE_MANAGER, PROJECT_MANAGER, PRODUCT_MANAGER, DEVELOPER, AGENT -- then
    ranked below VIEWER in one copy, at -1 in another (where a QA lead could
    GRANT it), and skipped the provisioning ceiling in a third. Now
    ``rank_index`` places every role (job roles count as VIEWER) and only
    ``core/permissions.py`` and ``core/deps.py`` hold the ladder.

    Fails, outside those two modules, on: ``_ROLE_ORDER.index(...)``; a list
    literal of three or more ``UserRole`` members (another copy of the order);
    and a comparison of a role with VIEWER (``== UserRole.VIEWER`` /
    ``== "VIEWER"``), a deny check a job role would slip past because it is not
    literally VIEWER. AST-based: comments, docstrings and multi-line lists are
    handled.
    """
    root = root or (REPO_ROOT / "backend" / "app")
    violations: list[Violation] = []
    for path in iter_files(root, (".py",)):
        try:
            rel = path.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            rel = path.as_posix()
        if rel in _RANK_HELPER_HOMES:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "index"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "_ROLE_ORDER"
            ):
                violations.append(Violation(
                    path, node.lineno,
                    "_ROLE_ORDER.index(...) — rank a role with app.core.permissions.rank_index",
                ))
            elif isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) >= 3 and all(
                _is_user_role_member(e) for e in node.elts
            ):
                violations.append(Violation(
                    path, node.lineno,
                    "a literal list of UserRole members — use app.core.permissions.LADDER (or a set of the roles you mean)",
                ))
            elif isinstance(node, ast.Compare) and any(
                isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops
            ) and any(_is_viewer(side) for side in (node.left, *node.comparators)):
                violations.append(Violation(
                    path, node.lineno,
                    "a role compared with VIEWER — a job role is not literally VIEWER; compare rank_index(role)",
                ))
    return violations


_DIRECT_TRIAGE_RE = re.compile(
    r"\brun_triage_agent\s*\(|"
    r"\bRulesEngine\s*\(\s*\)\s*\.classify_test\s*\(|"
    r"\bMLClassifier\s*\(\s*\)\s*\.classify\s*\("
)
# These two files own the dispatch and are allowed to call engines directly.
_ANALYSIS_ROUTER_ALLOWLIST = {
    "backend/app/services/analysis_router.py",
    "backend/app/services/agent.py",   # defines run_triage_agent itself
}


def _backend_analysis_router_bypass() -> list[Violation]:
    """``analysis_router.classify_test()`` is the single dispatcher for
    the four analysis modes. Direct calls to ``run_triage_agent()`` or
    the engines bypass mode resolution, fallback, and routing metadata,
    so reports lose decision traceability."""
    violations: list[Violation] = []
    for path in iter_files(REPO_ROOT / "backend" / "app", (".py",)):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in _ANALYSIS_ROUTER_ALLOWLIST:
            continue
        string_lines = python_string_lines(path)
        for ln, line in grep_lines(path, _DIRECT_TRIAGE_RE):
            if ln in string_lines:
                continue
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            violations.append(Violation(
                path, ln,
                "direct analysis-engine call — route through "
                "services.analysis_router.classify_test()",
            ))
    return violations


_FINALIZE_PATTERN = re.compile(r"\bfinalize_run\s*\(")
# Files that legitimately commit TestCase rows AND must call finalize_run
# afterwards. Adding a new such file requires adding it here (forcing review).
_INGESTION_OWNERS = (
    "backend/app/services/ingestion_pipeline.py",
    "backend/app/worker/tasks.py",
)


def _backend_finalize_run_wired() -> list[Violation]:
    """Any code path that commits TestCase rows must call
    ``ingestion_pipeline.finalize_run`` to drive suite membership +
    auto-tag + AI-pipeline. Otherwise ``/suites`` ends up empty while
    ``/runs`` is populated (the bug we hit on 2026-05-16)."""
    violations: list[Violation] = []
    for rel in _INGESTION_OWNERS:
        path = REPO_ROOT / rel
        if not path.exists():
            violations.append(Violation(
                path, 0,
                f"expected ingestion owner missing: {rel}",
            ))
            continue
        text = path.read_text(encoding="utf-8")
        if not _FINALIZE_PATTERN.search(text):
            violations.append(Violation(
                path, 0,
                "ingestion owner does not call finalize_run() — "
                "/suites will be empty for runs persisted here",
            ))
    return violations


_PII_RAW_LOG_RE = re.compile(
    # Looks for logger.* calls whose first kwarg references a likely
    # PII column without going through privacy_service. Coarse — we
    # baseline existing matches and refuse new ones.
    r"logger\.\w+\([^)]*\b(email|password|user_email|api_key|raw_key)\b\s*=",
)


def _backend_pii_log_redaction() -> list[Violation]:
    """Structlog calls that pass an obvious PII column verbatim. The
    rule is: route through ``privacy_service.sanitize_for_logging``
    so PII never reaches logs unredacted."""
    violations: list[Violation] = []
    for path in iter_files(REPO_ROOT / "backend" / "app", (".py",)):
        if "privacy_service.py" in path.as_posix():
            continue
        for ln, _ in grep_lines(path, _PII_RAW_LOG_RE):
            violations.append(Violation(
                path, ln,
                "logger call references PII verbatim — sanitize via "
                "services.privacy_service.sanitize_for_logging()",
            ))
    return violations


# Modules using structlog (``logger = structlog.get_logger(...)``).
# structlog's BoundLogger.warning/info/error has signature
# ``(event, **kwargs)`` — it does NOT accept stdlib-style positional
# args after the event string. Calls like
# ``logger.warning("foo: %s", exc)`` blow up with ``TypeError:
# BoundLoggerBase._proxy_to_logger() takes from 2 to 3 positional
# arguments but 4 were given`` the moment they fire — and when they
# fire from inside an ``except`` block on a request path, the
# TypeError escapes the handler and 500s the endpoint.
# Reference incident: 2026-05-18 ``/runs/compare/latest`` was 500-ing
# every call because ``run_compare_agent.py:82`` had this pattern and
# Ollama was unreachable (so the except handler fired). See
# ``memory/feedback_structlog_positional_args.md``.
# Cheap pre-filter: does this module bind a structlog logger under ANY name?
# Previously this required the name to be literally ``logger``, which skipped
# every module binding e.g. ``_slog = structlog.get_logger(...)`` — including
# worker/tasks.py, so those call sites were never checked at all. The AST pass
# below resolves the actual binding names; this is only here to skip files
# cheaply.
_STRUCTLOG_LOGGER_RE = re.compile(
    r"structlog(?:\.stdlib)?\.get_logger",
)
# Format specifiers that mean "this string expects positional interpolation".
_STRUCTLOG_FORMAT_SPEC_RE = re.compile(r"%[-#0-9.]*[sdrfi!]")

_STRUCTLOG_POSITIONAL_RE = re.compile(
    # ``logger.<level>("…%X…", arg)`` — format-string + positional arg.
    # Allows ``%s``, ``%d``, ``%r``, ``%f``, ``%!s``.
    r'logger\.(warning|info|error|debug|exception|critical)\(\s*'
    r'["\'][^"\']*%[sdrf!][^"\']*["\']\s*,\s*[^)=]',
)


def _backend_structlog_positional_args() -> list[Violation]:
    """structlog BoundLogger doesn't accept stdlib-style positional args.

    ``BoundLogger.<level>`` is ``(event, **kw)``, so a stdlib-style
    ``logger.info("x %s", val)`` raises ``TypeError`` at call time. Inside a
    ``try``/``except`` that silently disables the feature around it — this is
    exactly how checkpoint restore died (PR #573): the log call raised, the
    blanket except swallowed it, and every restore returned None.

    **AST-based, not line-based.** The previous regex only matched calls
    written on a single line, so a call split across lines was invisible to it.
    That blind spot hid the checkpoint bug. Walking the AST catches a call
    however it is formatted, and also catches the
    ``logger.error("x: %s", exc, exc_info=True)`` shape, where positional args
    sit alongside a legitimate keyword.

    **Binding-aware, not file-aware.** A module may bind BOTH loggers —
    ``worker/tasks.py`` has ``logger = logging.getLogger(__name__)`` next to
    ``_slog = structlog.get_logger(...)``. Treating every ``logger.*`` call in
    any file that merely mentions structlog would flag ~140 stdlib calls that
    are perfectly correct, and "fixing" those to kwargs breaks them with the
    mirror-image ``TypeError`` (stdlib ``Logger._log()`` rejects arbitrary
    keywords). So resolve, per module, which NAMES are bound to
    ``structlog.get_logger`` and only judge calls on those.

    Fix at the call site: replace ``logger.warning("X failed: %s", exc)`` with
    ``logger.warning("x_failed", error=str(exc))`` — but only if that name is a
    structlog logger. On a stdlib logger, positional args are correct.
    """
    violations: list[Violation] = []
    levels = {"warning", "info", "error", "debug", "exception", "critical"}
    for path in iter_files(REPO_ROOT / "backend" / "app", (".py",)):
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if not _STRUCTLOG_LOGGER_RE.search(text):
            # Module uses stdlib logging (or no logger at all) — the
            # positional-arg pattern is fine there. Skip.
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue

        # Names assigned from structlog.get_logger(...) anywhere in the module.
        structlog_names: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            func = call.func
            dotted = ""
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                dotted = f"{func.value.id}.{func.attr}"
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
                inner = func.value
                if isinstance(inner.value, ast.Name):
                    dotted = f"{inner.value.id}.{inner.attr}.{func.attr}"
            if dotted not in {"structlog.get_logger", "structlog.stdlib.get_logger"}:
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    structlog_names.add(target.id)
        if not structlog_names:
            continue

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute) or func.attr not in levels:
                continue
            # Only names actually bound to a structlog logger in this module.
            if not (isinstance(func.value, ast.Name) and func.value.id in structlog_names):
                continue
            # A single string argument is the correct kwargs-style call.
            if len(node.args) < 2:
                continue
            first = node.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                continue
            if not _STRUCTLOG_FORMAT_SPEC_RE.search(first.value):
                continue
            violations.append(Violation(
                path, node.lineno,
                "structlog logger called with positional %s args — use "
                "kwargs (logger.warning(\"event_name\", error=str(exc)))",
            ))
    return violations


# ── Audit-table write discipline ─────────────────────────────────────────────
#
# The four models below document themselves as *append-only*. Nothing in the
# database enforces that: the entire migration set contains exactly one
# trigger (the search-vector trigger in ``0001``), no grants are restricted,
# and no store is WORM. **This guard is the enforcement** — it is what makes
# those docstrings true rather than aspirational, in the house style (a guard,
# not a promise).
#
# Rule: application code under ``backend/app/`` may INSERT audit rows and read
# them. It may never UPDATE one, and may never DELETE one outside the single
# allowlisted deleter below.
_AUDIT_MODELS = frozenset({
    "AccessAuditLog",         # access_audit_logs
    "IdentityEvent",          # identity_events
    "SettingsAuditLog",       # settings_audit_log
    "TestCaseAuditLog",       # test_case_audit_logs
    "ProjectActivityEvent",   # project_activity_events (epic ACT)
})
_AUDIT_TABLES = (
    "access_audit_logs",
    "identity_events",
    "settings_audit_log",
    "test_case_audit_logs",
    "project_activity_events",
)

# ``services/retention_service.py`` is the ONE legitimate deleter. US-11.4
# gives every project an ``audit_days`` clock (floor 365 d, default 2555 ≈ 7 y,
# validated >= ``runs_days``) and the purge deletes ``access_audit_logs`` +
# ``test_case_audit_logs`` past it. That is deliberate, opt-in (policy
# ``enabled``), preview-able, and self-audited — every execute-mode purge
# writes its own ``settings_audit_log`` row. It is precisely why the models say
# "append-only", not "immutable". The allowlist covers DELETE only: even the
# retention service may not UPDATE an audit row.
_AUDIT_DELETE_ALLOWLIST = {
    "backend/app/services/retention_service.py",
}

_AUDIT_TABLE_ALT = "|".join(_AUDIT_TABLES)
_AUDIT_RAW_SQL_UPDATE_RE = re.compile(
    rf"\bupdate\s+(?:only\s+)?(?:public\.)?[\"`]?(?:{_AUDIT_TABLE_ALT})\b",
    re.IGNORECASE,
)
_AUDIT_RAW_SQL_DELETE_RE = re.compile(
    rf"\b(?:delete\s+from|truncate(?:\s+table)?)\s+(?:only\s+)?(?:public\.)?"
    rf"[\"`]?(?:{_AUDIT_TABLE_ALT})\b",
    re.IGNORECASE,
)



# Keywords ``logging.Logger.<level>`` actually accepts. Everything else lands in
# ``Logger._log()`` as an unexpected keyword and raises TypeError.
_STDLIB_LOG_KWARGS = {"exc_info", "stack_info", "stacklevel", "extra"}


def _stdlib_logger_names(tree: ast.Module) -> set[str]:
    """Module-level names bound to ``logging.getLogger(...)``.

    The mirror of the structlog resolution in
    ``_backend_structlog_positional_args``: a module may bind BOTH (
    ``worker/tasks.py`` has ``logger`` stdlib next to ``_slog`` structlog), so
    the judgement has to be per NAME, never per file.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        func = node.value.func
        dotted = ""
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            dotted = f"{func.value.id}.{func.attr}"
        elif isinstance(func, ast.Name):
            dotted = func.id
        if dotted not in {"logging.getLogger", "getLogger"}:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                names.add(target.id)
    return names


def _backend_stdlib_logger_kwargs() -> list[Violation]:
    """stdlib ``logging.Logger`` called with structlog-style keyword fields.

    The mirror image of ``backend.structlog-positional-args``, and the half
    that was left unguarded. ``Logger.error(msg, *args, exc_info=...,
    stack_info=..., stacklevel=..., extra=...)`` accepts no other keyword, so
    ``logger.error("x_failed", error_type=...)`` raises ``TypeError`` inside
    ``Logger._log`` — **at the moment of logging, not at import**.

    Why that is worse than it sounds: every instance found in the wild sat in
    an ``except`` block. The handler meant to record the real failure and
    re-raise a scrubbed ``RuntimeError(...) from None``; instead the log call
    threw, so the diagnostic was never written, the scrubbed re-raise never
    ran, and the original exception's full chained traceback escaped — which
    is precisely what ``from None`` was there to prevent. Four such handlers
    in ``worker/tasks.py`` were failing on a live reference K3s install.

    A previous fix had already hit this trap, left a comment naming it, and
    still missed four sibling call sites in the same file. That is what this
    guard is for.
    """
    violations: list[Violation] = []
    levels = {
        "debug", "info", "warning", "warn",
        "error", "exception", "critical", "fatal", "log",
    }
    for path in iter_files(REPO_ROOT / "backend" / "app", (".py",)):
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if "getLogger" not in text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue

        stdlib_names = _stdlib_logger_names(tree)
        if not stdlib_names:
            continue

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr in levels):
                continue
            if not (isinstance(func.value, ast.Name) and func.value.id in stdlib_names):
                continue
            bad = sorted(
                k.arg for k in node.keywords
                if k.arg is not None and k.arg not in _STDLIB_LOG_KWARGS
            )
            if not bad:
                continue
            fields = ", ".join(f"{name}=" for name in bad)
            violations.append(Violation(
                path,
                node.lineno,
                f"{func.value.id}.{func.attr}(...) is a stdlib logger but is "
                f"passed {fields} — Logger._log() rejects it with TypeError "
                "when the line runs",
            ))
    return violations


_AT_MOST_ONCE_MARKER = "at-most-once:"


def _backend_dedup_lock_allows_retry() -> list[Violation]:
    """A dedup lock must not silence the task's own Celery retry.

    The trap: a task takes a Redis ``SET NX`` lock to suppress *concurrent*
    duplicates, then fails and calls ``self.retry()``. Celery keeps the task
    id stable across retries, but the lock outlives the failed attempt — so
    the retry meets its own lock, concludes it is a duplicate, logs "skipping
    duplicate" and returns **success** having done nothing. The retry policy
    is inert and the work is dropped silently, which is the worst available
    shape: every counter says the task succeeded.

    ``_is_duplicate(key, ttl, owner=...)`` exists precisely so the same task
    id can reacquire. This guard requires it wherever a dedup call shares a
    task with ``self.retry(``.

    Why a guard and not a test: this was fixed once, in ``run_agent_pipeline``
    (Phase J), and pinned by a source-text assertion naming that one function.
    Three sibling call sites in the same file kept the bug for months while
    that assertion stayed green — ``ingest_test_run`` silently dropped an
    entire uploaded run on any transient MinIO or DB failure. Guard the class,
    not the instance.

    Escape hatch: a call marked ``at-most-once:`` in a comment on or just
    above it is exempt. Suppressing a retry is correct when the work is an
    irreversible external side effect (an email already delivered), and that
    intent should be stated rather than inferred.
    """
    violations: list[Violation] = []
    for path in iter_files(REPO_ROOT / "backend" / "app", (".py",)):
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if "_is_duplicate" not in text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        lines = text.splitlines()

        for scope in ast.walk(tree):
            if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = list(ast.walk(scope))
            retries = any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "retry"
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "self"
                for n in body
            )
            if not retries:
                continue
            for node in body:
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "_is_duplicate"
                ):
                    continue
                if any(k.arg == "owner" for k in node.keywords):
                    continue
                window = lines[max(0, node.lineno - 6):node.lineno]
                if any(_AT_MOST_ONCE_MARKER in ln for ln in window):
                    continue
                violations.append(Violation(
                    path,
                    node.lineno,
                    f"_is_duplicate(...) without owner= inside {scope.name}(), "
                    "which calls self.retry() — the retry will meet this "
                    "lock, report success and do nothing",
                ))
    return violations


def _audit_call_name(func: ast.AST) -> str:
    """Terminal callable name — ``update`` for both ``update(X)`` and
    ``sa.update(X)`` / ``db.query(X).update(...)``."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _audit_referenced_names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _audit_scope_nodes(scope: ast.AST) -> list[ast.AST]:
    """Every node belonging to one lexical scope.

    Nested ``def`` / ``class`` / ``lambda`` bodies are excluded — they are
    analysed as scopes of their own, so a local called ``row`` in one function
    can never be confused with a ``row`` in another (the bug that made a
    module-wide pass flag ``retention_service.upsert_policy``).
    """
    out: list[ast.AST] = []
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        out.append(node)
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda),
        ):
            continue
        stack.extend(ast.iter_child_nodes(node))
    return out


def _audit_scopes(tree: ast.AST) -> list[list[ast.AST]]:
    scopes = [_audit_scope_nodes(tree)]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            scopes.append(_audit_scope_nodes(node))
    return scopes


def _audit_row_names(nodes: list[ast.AST]) -> set[str]:
    """Names in one scope bound to a **fetched** audit row (or a container).

    A freshly constructed row (``row = SettingsAuditLog(...)``) is excluded on
    purpose: mutating its attributes before ``flush`` is still one INSERT, and
    that is the normal write path. Anything else that mentions an audit model
    (a ``select(...)`` result, a ``scalars().all()`` list, a loop variable over
    either) is treated as an already-persisted row, so attribute stores on it
    are UPDATEs.
    """
    names: set[str] = set()
    # Re-run until stable so ``rows = select(...)`` → ``for row in rows:``
    # propagates through intermediate bindings.
    for _ in range(4):
        before = len(names)
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                if value is None:
                    continue
                referenced = _audit_referenced_names(value)
                if not (referenced & _AUDIT_MODELS or referenced & names):
                    continue
                if (
                    isinstance(value, ast.Call)
                    and _audit_call_name(value.func) in _AUDIT_MODELS
                ):
                    continue  # construction — an INSERT being staged
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                referenced = _audit_referenced_names(node.iter)
                if (referenced & _AUDIT_MODELS or referenced & names) and isinstance(
                    node.target, ast.Name
                ):
                    names.add(node.target.id)
        if len(names) == before:
            break
    return names



# ── backend.activity-coverage (epic ACT) ─────────────────────────────────────

#: Routers that are not project-scoped, so the project activity ledger has
#: nowhere to file their events. Instance-wide settings, auth, SSO/SCIM and the
#: health surface are audited by ``settings_audit_log`` / ``identity_events``
#: instead, which is where they belong: those tables have no project column
#: because the events genuinely have no project.
_ACTIVITY_UNSCOPED_ROUTERS = frozenset({
    "auth.py", "sso.py", "scim.py", "mfa.py", "users.py", "health.py",
    "app_settings.py", "feature_flags.py", "seed.py", "debug.py",
    "identity_events.py", "audit_dashboard.py", "observability.py",
    "performance.py", "metrics.py", "sdk.py",
    "admin_storage.py", "admin_maintenance.py", "onboarding.py",
    "shared_reports.py", "webhooks.py", "stream.py", "live.py",
    "activity.py",
})

#: An explicit, reviewed opt-out, written on or just above the decorator:
#:     # activity: none - <reason>
#: For endpoints that mutate nothing a reader would call an "activity":
#: previews, dry-runs, re-tries of an existing record.
_ACTIVITY_OPT_OUT = re.compile(r"#\s*activity:\s*none", re.IGNORECASE)

_ACTIVITY_MUTATION = re.compile(r"@router\.(post|put|patch|delete)\(")

#: What counts as recording. Both spellings are in use: routers import it as
#: ``record_activity`` to avoid colliding with local ``record`` names.
_ACTIVITY_RECORDS = re.compile(
    r"\brecord_activity\s*\(|\bactivity\.record\s*\(|"
    r"\b_record_\w*activity\s*\(|from app\.services\.activity"
)


def _activity_service_records(module: str, cache: dict) -> bool:
    """Does ``app/services/<module>`` record activity itself?"""
    key = "service:" + module
    if key in cache:
        return cache[key]
    services_dir = REPO_ROOT / "backend" / "app" / "services"
    rel = module.replace(".", "/")
    found = False
    for candidate in (services_dir / (rel + ".py"), services_dir / rel / "__init__.py"):
        if not candidate.exists():
            continue
        body = candidate.read_text(encoding="utf-8", errors="ignore")
        if _ACTIVITY_RECORDS.search(body):
            found = True
            break
    cache[key] = found
    return found


def _activity_import_names(raw: str) -> list[tuple[str, str]]:
    """``a, b as c`` (optionally parenthesised) -> [(a, a), (b, c)]."""
    raw = raw.replace("(", "").replace(")", "")
    out: list[tuple[str, str]] = []
    for part in raw.split(","):
        part = part.split("#")[0].strip()
        if not part:
            continue
        original, _, alias = part.partition(" as ")
        original, alias = original.strip(), alias.strip()
        if original.isidentifier():
            out.append((original, alias if alias.isidentifier() else original))
    return out


def _activity_recording_bindings(text: str, cache: dict) -> set[str]:
    """Local names bound, by an import in ``text``, to a recording service.

    Follows ONE level of service import, which is the shape the real call sites
    take: a router delegates to ``services/foo_service.py`` and the service
    does the recording. Deeper chains are a deliberate blind spot, stated here
    rather than discovered later: resolving them properly needs a call graph,
    and the behavioural tests in ``tests/test_activity_producers.py`` are what
    actually prove a row lands.

    A binding is a module alias (``svc`` in ``from app.services import
    foo_service as svc``) or a name imported from one (``do_it`` in ``from
    app.services.foo_service import do_it``). Calling ANY function through a
    recording service counts; which of its functions records is the service's
    business and, again, the behavioural tests'.
    """
    bound: set[str] = set()

    # ``from app.services.foo_service import bar, baz as qux``
    for match in re.finditer(r"from app\.services\.([\w.]+) import ([^\n(]+|\([^)]*\))", text):
        if _activity_service_records(match.group(1), cache):
            bound.update(alias for _, alias in _activity_import_names(match.group(2)))

    # ``from app.services import foo_service as svc, bar_service``
    # Missing this second form reported flaky_quarantine.py as uncovered while
    # its service records on its behalf. A false entry in the baseline is worse
    # than no guard at all: it teaches the reader to ignore the list.
    for match in re.finditer(r"from app\.services import ([^\n(]+|\([^)]*\))", text):
        for original, alias in _activity_import_names(match.group(1)):
            if _activity_service_records(original, cache):
                bound.add(alias)

    # ``import app.services.foo_service [as svc]``
    for match in re.finditer(r"import (app\.services\.([\w.]+))(?: as (\w+))?", text):
        if _activity_service_records(match.group(2), cache):
            bound.add(match.group(3) or match.group(1))
    return bound


def _activity_called_names(node: ast.AST) -> set[str]:
    """Every callee in ``node`` as dotted text: ``do_it``, ``svc.approve``."""
    called: set[str] = set()
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        parts: list[str] = []
        func = sub.func
        while isinstance(func, ast.Attribute):
            parts.append(func.attr)
            func = func.value
        if isinstance(func, ast.Name):
            parts.append(func.id)
            called.add(".".join(reversed(parts)))
    return called


def _activity_calls_binding(called: set[str], bound: set[str]) -> bool:
    return any(name == b or name.startswith(b + ".") for name in called for b in bound)


def _backend_activity_coverage() -> list[Violation]:
    """Every project-scoped mutation should land a row in the activity ledger.

    The ledger is only as good as its producers, and the failure mode is
    SILENT: a router that records nothing looks completely normal, and the gap
    surfaces only as a feed that mysteriously omits the thing a user just did.
    That is exactly how the old audit dashboard decayed - 21 of 26 surveyed
    routers wrote no audit call at all, and nothing ever failed to say so.

    PER ENDPOINT, not per module. This guard used to treat a router that
    recorded anywhere as covered, so the first instrumented handler in a router
    silently retired every other gap in it: adding retry/cancel events to
    ``routers/agents.py`` (E7.4) turned four tracked, unrecorded mutations into
    stale baseline entries that nothing tracked any more. A handler now counts
    as covered only when ITS OWN body records, calls through a service that
    records, or calls a module-level helper that does (one level each).

    A RATCHET, not a wall. The existing gap is baselined, so only NEW
    uncovered mutations break CI; clearing the baseline is the remaining
    producer work (epic ACT, stories ACT-5/6/11/12/13).
    """
    routers = REPO_ROOT / "backend" / "app" / "routers"
    violations: list[Violation] = []
    cache: dict = {}

    for path in sorted(iter_files(routers, (".py",))):
        if path.name.startswith("__") or path.name in _ACTIVITY_UNSCOPED_ROUTERS:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = text.splitlines()
        try:
            tree: Optional[ast.Module] = ast.parse(text)
        except (SyntaxError, ValueError):
            tree = None

        module_bound = _activity_recording_bindings(text, cache)
        handlers: dict[int, ast.AST] = {}
        recorders: set[str] = set()
        for node in tree.body if tree is not None else []:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                handlers[dec.lineno] = node
            # The function's own text, so an import made inside the body
            # (``from app.services.x import y`` in the handler) is seen too.
            body = "\n".join(lines[node.lineno - 1:node.end_lineno])
            bound = module_bound | _activity_recording_bindings(body, cache)
            if _ACTIVITY_RECORDS.search(body) or _activity_calls_binding(
                _activity_called_names(node), bound
            ):
                recorders.add(node.name)

        for idx, line in enumerate(lines):
            if not _ACTIVITY_MUTATION.search(line):
                continue
            window = lines[max(0, idx - 3):idx + 1]
            if any(_ACTIVITY_OPT_OUT.search(w) for w in window):
                continue
            handler = handlers.get(idx + 1)
            if handler is None:
                # Unparseable module, or a decorator we cannot tie to a def:
                # fall back to the coarse module-wide question.
                if _ACTIVITY_RECORDS.search(text) or module_bound:
                    continue
            elif handler.name in recorders or _activity_called_names(handler) & recorders:
                continue
            violations.append(Violation(
                path, idx + 1,
                "project-scoped mutation records no activity ledger event - "
                "the feed will silently omit whatever this endpoint changes",
            ))
    return violations


# ── backend.activity-registry-emitted (W21 ACT-01) ───────────────────────────

_ACTIVITY_SPEC_NAME = re.compile(r'^\s*_spec\(\s*"([a-z_][a-z0-9_.]*)"')


def _backend_activity_registry_emitted() -> list[Violation]:
    """Every registered activity event type has at least one producer.

    "Declaration is not emission": a name in ``services/activity/events.py``
    that nothing records is still offered by ``GET /activity/event-types`` as a
    filter, and picking it matches nothing -- the feed looks broken, or worse,
    looks like the thing never happens. 72 of 122 names were in that state when
    ACT-01 was filed.

    A producer is any quoted occurrence of the name in ``backend/app`` outside
    the registry itself. There are no dynamically built event names (the
    ACT-01 re-count checked), so the literal search is complete; a mapping
    table of names counts, which is how the computed producers are written.

    A shrink-only ratchet: the remaining gap is baselined, so a NEW unemitted
    name fails, and wiring a producer leaves a stale entry to delete. A name
    nothing will ever emit is removed from the registry, not baselined.
    """
    app_dir = REPO_ROOT / "backend" / "app"
    registry = app_dir / "services" / "activity" / "events.py"
    try:
        lines = registry.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    names: dict[str, int] = {}
    for idx, line in enumerate(lines):
        match = _ACTIVITY_SPEC_NAME.match(line)
        if match:
            names.setdefault(match.group(1), idx + 1)
    if not names:
        return []

    corpus: list[str] = []
    for path in iter_files(app_dir, (".py",)):
        if path.resolve() == registry.resolve():
            continue
        try:
            corpus.append(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
    text = "\n".join(corpus)
    return [
        Violation(
            registry, line_no,
            f"activity event '{name}' is registered but nothing in backend/app "
            "records it - the /activity filter offers a type that matches nothing",
        )
        for name, line_no in names.items()
        if f'"{name}"' not in text and f"'{name}'" not in text
    ]


def _backend_audit_write_discipline(root: Optional[Path] = None) -> list[Violation]:
    """Audit tables are append-only — enforce it, don't just document it.

    ``settings_audit_log``, ``access_audit_logs``, ``test_case_audit_logs`` and
    ``identity_events`` have no triggers, no restricted grants and no WORM
    storage behind them. This guard fails CI when application code:

    * builds an UPDATE against an audit model (``update(AccessAuditLog)``,
      ``sa.update(...)``, ``db.query(...).update(...)``),
    * assigns to an attribute of a **fetched** audit row (or calls
      ``setattr`` / ``db.delete`` on one),
    * builds a DELETE against an audit model outside
      ``services/retention_service.py``,
    * embeds raw SQL that UPDATEs / DELETEs FROM / TRUNCATEs an audit table.

    Deliberate blind spots (written down so nobody trusts the guard past its
    edge): raw SQL whose table name is assembled at runtime (f-strings,
    concatenation); a mutation performed inside a generic helper that receives
    an audit row as a *parameter*, or inside a nested closure over an outer
    row — name binding within one scope is what we track; Alembic migrations,
    which are reviewed schema evolution and out of scope; and anything done
    outside the application (psql, a DBA, a restore, a backup rollback).
    """
    root = root or (REPO_ROOT / "backend" / "app")
    violations: list[Violation] = []
    for path in iter_files(root, (".py",)):
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if not any(model in text for model in _AUDIT_MODELS) and not any(
            table in text for table in _AUDIT_TABLES
        ):
            continue
        try:
            rel = path.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            rel = path.as_posix()
        delete_allowed = rel in _AUDIT_DELETE_ALLOWLIST

        seen: set[tuple[int, str]] = set()

        def _flag(line: int, kind: str, message: str) -> None:
            if (line, kind) in seen:
                return
            seen.add((line, kind))
            violations.append(Violation(path, line, message))

        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            tree = None

        for scope_nodes in _audit_scopes(tree) if tree is not None else []:
            fetched = _audit_row_names(scope_nodes)
            for node in scope_nodes:
                # (a) Core / ORM bulk constructs against an audit model.
                if isinstance(node, ast.Call):
                    name = _audit_call_name(node.func)
                    arg_hits = (
                        _audit_referenced_names(node.args[0]) & _AUDIT_MODELS
                        if node.args
                        else set()
                    )
                    chain_hits: set[str] = set()
                    if isinstance(node.func, ast.Attribute):
                        chain_hits = (
                            _audit_referenced_names(node.func.value) & _AUDIT_MODELS
                        )
                    if name == "update" and (arg_hits or chain_hits):
                        _flag(
                            node.lineno, "update",
                            "UPDATE against an audit table "
                            f"({', '.join(sorted(arg_hits or chain_hits))}) — audit "
                            "rows are append-only; write a new row instead",
                        )
                    elif name == "delete" and (arg_hits or chain_hits):
                        if not delete_allowed:
                            _flag(
                                node.lineno, "delete",
                                "DELETE against an audit table "
                                f"({', '.join(sorted(arg_hits or chain_hits))}) — the "
                                "retention purge (services/retention_service.py) is "
                                "the only allowed deleter",
                            )
                    elif (
                        name == "setattr"
                        and node.args
                        and isinstance(node.args[0], ast.Name)
                        and node.args[0].id in fetched
                    ):
                        _flag(
                            node.lineno, "update",
                            f"setattr on fetched audit row {node.args[0].id!r} — "
                            "audit rows are append-only",
                        )
                    elif (
                        name == "delete"
                        and len(node.args) == 1
                        and isinstance(node.args[0], ast.Name)
                        and node.args[0].id in fetched
                        and not delete_allowed
                    ):
                        _flag(
                            node.lineno, "delete",
                            f"session delete of fetched audit row "
                            f"{node.args[0].id!r} — only the retention purge may "
                            "delete audit rows",
                        )
                # (b) Attribute store on a fetched audit row.
                targets: list[ast.AST] = []
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                    targets = [node.target]
                for target in targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id in fetched
                    ):
                        _flag(
                            node.lineno, "update",
                            f"attribute assignment on fetched audit row "
                            f"{target.value.id}.{target.attr} — audit rows are "
                            "append-only; write a new row instead",
                        )

        # (c) Raw SQL embedded as a literal.
        for ln, line in grep_lines(path, _AUDIT_RAW_SQL_UPDATE_RE):
            if line.strip().startswith("#"):
                continue
            _flag(ln, "update", "raw SQL UPDATE of an audit table — append-only")
        for ln, line in grep_lines(path, _AUDIT_RAW_SQL_DELETE_RE):
            if line.strip().startswith("#") or delete_allowed:
                continue
            _flag(
                ln, "delete",
                "raw SQL DELETE/TRUNCATE of an audit table — only the retention "
                "purge (services/retention_service.py) may delete audit rows",
            )
    return violations


# ── backend.analytics-epoch-bump (VIZ-212) ──────────────────────────────────
#
# Analytics cache keys carry a per-project epoch; a mutation that commits
# without bumping it leaves every cached report answering from the old data
# until TTL. The class of paths, not one module, is guarded.
#
# WHAT IS A MUTATION
# * The REGISTRY (``_ANALYTICS_MUTATION_BASES``) names base functions that
#   change what the cached analytics read — primary release, live close/drain,
#   run deletion, retention purge, reset, deactivation, suite repair,
#   placeholder rows, ingestion finalize, and (for the cached dashboard and
#   hours-saved model) defects, the active release-gate policy, quarantine
#   requests, AI analyses and failure clusters; for the coverage map, the
#   canonical case lifecycle (suite moves, retirement, restore, suite rename);
#   for /analytics/systemic-clusters, the systemic cluster sweep. Keys are
#   ``module:qualname``.
# * SOURCE DISCOVERY finds writers the registry does not name. In any
#   function: ``update(M)`` / ``delete(M)`` / ``insert(M)`` (any import alias,
#   e.g. ``pg_insert``) of ``TestRun`` or ``TestCase``, and ``update(Project)``
#   whose ``.values()`` sets ``is_active``; ``TestRun(...)`` / ``TestCase(...)``
#   constructed in a function that ``.add()``s / ``.add_all()``s; ``db.delete(x)``
#   of such a row; an assignment to ``status`` / ``primary_release_id`` /
#   ``primary_suite_name`` / ``is_active`` on a variable bound to one of those
#   models, to ``status`` / ``test_suite_id`` on a ``CanonicalTestCase`` and to
#   ``name`` on a ``TestSuite`` (``x = TestRun(...)``, ``x = await db.get(TestRun, …)``,
#   ``x = …select(TestRun)…`` and names derived from it, ``for x in <that>``,
#   ``x: TestRun``). Model names are resolved through imports (``_Project``).
#
# WHAT IS A COMMIT
# * A ``.commit()`` call, or a call to a function in backend/app that itself
#   calls ``.commit()``.
# * A FastAPI route handler (a ``@<router>.get/post/put/patch/delete/api_route``
#   decorator) or any function with a ``Depends(get_db)`` parameter commits
#   AGAIN at its exit: ``get_db`` commits in its teardown, after the handler
#   has returned. A mutation left for that commit cannot be bumped from inside
#   the handler — every bump in the handler runs before it. Such a handler
#   must ``await db.commit()`` explicitly, then bump.
#
# THE RULE
# * A function that reaches a mutation (directly, or through a function that
#   does and does not commit after it) and does not commit after it passes the
#   obligation to ITS callers. A function that commits after the mutation must
#   ``await`` a bump — ``bump_analytics_epoch[s]`` / ``invalidate_analytics_cache``
#   RESOLVED BY IMPORT to ``app.services.cache_service`` (a local function of
#   the same name is not a bump) — AFTER that commit.
# * A bump before the commit is a violation: a reader between the bump and the
#   commit re-caches the old data under the new epoch.
# * Not a bump: one in an ``except`` handler or a ``finally:`` block (it runs
#   on the rollback path too), one in a statically dead branch (``if False``,
#   ``if 0``, ``while False``, the ``else`` of ``if True``), or one that is not
#   directly awaited (``asyncio.create_task(bump(...))``, an un-awaited
#   coroutine): its ordering against the commit is not guaranteed. Dead
#   branches are ignored for mutations and commits too.
# * Calls resolve through imports, module-level and local aliases
#   (``fn = release_linker.sync_primary_release``), and dotted module paths
#   (``app.services.release_linker.sync_primary_release(...)``).
# * Opt-out, with a reason, anywhere in the function or on the line above it:
#   ``# analytics-epoch: none — <reason>``.
#
# SCOPE: backend/app only. backend/scripts (dev seed data, one-off tools) is
# deliberately not scanned — it runs against dev databases, outside the
# serving processes whose caches it would invalidate.
#
# Deliberate blind spots: ``getattr``, a callable passed as an argument, and
# rows reached through a relationship (``run.project.is_active = …``) are not
# resolved; line order stands in for control flow; a function that only
# commits BEFORE its mutation is treated as not committing it (the obligation
# moves to its callers); a mutation reached only from a Celery
# ``.delay``/``apply_async`` dispatch is checked where it commits, not where
# it is dispatched.
#
# Registered writers NOT listed, because nothing cached reads what they write:
# release-gate policy create/update (drafts only — the readiness band reads
# the ACTIVE policy), Defect ``approval_status`` / Jira-field updates
# (``action_policy``, ``defect_jira_service.sync_external_statuses``,
# ``defect_jira_service.file_issue_for_defect``: the approval path's ticket
# link, whose committing caller bumps anyway), quarantine
# ``stale_notified_at`` (``mark_stale_quarantines``), and AI-analysis
# ``failure_category`` corrections (counts read rows, not categories).

_ANALYTICS_MUTATION_BASES: dict[str, str] = {
    # Every writer of test_runs.primary_release_id goes through this one:
    # link_run_to_release / auto_link_release / link_run_or_default,
    # release_service.link_test_run / unlink_test_run / delete_release, the
    # Run Detail control and the reconcile_primary_releases sweep.
    "app.services.release_linker:sync_primary_release": "primary release",
    "app.services.stream_service:close_session": "live session close",
    "app.services.live_session_drainer:drain_run_buffer": "live buffer drain",
    "app.services.run_deletion_service:perform_run_deletion": "run deletion",
    "app.services.retention_service:run_purge": "retention purge",
    "app.services.project_reset_service:reset_project": "project reset",
    "app.routers.projects:delete_project": "project deactivation",
    "app.services.live_run_recovery_service:repair_clobbered_primary_suite_names": (
        "primary suite repair"
    ),
    "app.services.placeholder_backfill_service:backfill_placeholders_for_project": (
        "placeholder test cases"
    ),
    "app.services.ingestion_pipeline:finalize_run": "batch ingestion finalize",
    "app.services.ingestion:process_sentinel": "sentinel ingestion",
    # Cached dashboard summary: open / open-critical defect counts.
    "app.agents.triage_agent:DefectTriageAgent._triage_one": "defect (triage agent)",
    "app.agents.defect_commander:DefectCommander._persist_defect": (
        "defect (defect commander)"
    ),
    "app.services.defect_promotion_service:promote_cluster": "defect (cluster promotion)",
    "app.routers.integrations:_stage_pending_jira_defect": "defect (Jira integration)",
    "app.services.analytics_service:create_manual_defect": "defect (manual)",
    "app.services.defect_jira_service:create_or_link_issue": "defect (Jira one-click)",
    "app.services.defect_triage_service:update_defect": (
        "defect (triage: status, assignee, team, Jira link)"
    ),
    "app.services.defect_triage_service:reject_pending_defect": "defect (review rejection)",
    "app.services.feedback_service:jira_resolution_webhook": "defect resolution",
    "app.services.flaky_quarantine_service:_stage_internal_defect": (
        "defect (quarantine approval)"
    ),
    # Cached dashboard summary: the readiness band reads the ACTIVE policy.
    "app.routers.release_gate_policies:publish_policy": "release-gate policy activation",
    "app.routers.release_gate_policies:deactivate_policy": (
        "release-gate policy deactivation"
    ),
    # Cached hours-saved model: quarantine requests, AI analyses, clusters.
    "app.services.flaky_quarantine_service:propose_quarantine": "quarantine proposal",
    "app.services.flaky_quarantine_service:approve": "quarantine approval",
    "app.services.flaky_quarantine_service:reject": "quarantine rejection",
    "app.services.flaky_quarantine_service:release": "quarantine release",
    "app.services.flaky_quarantine_service:expire_stale_proposals": "quarantine expiry",
    "app.services.flaky_quarantine_service:schedule_pending_rechecks": (
        "quarantine recheck scheduling"
    ),
    "app.services.flaky_quarantine_service:run_recheck_cycle": "quarantine recheck",
    "app.services.flaky_quarantine_service:update_quarantine_stability": (
        "quarantine stability release"
    ),
    "app.agents.analysis_agent:AnalysisAgent._batch_upsert_analyses": "AI analyses",
    "app.routers.analyze:analyze_test_case": "AI analysis (single test)",
    "app.agents.deep_persistence:persist_failure_cluster_snapshot": "failure clusters",
    # Coverage map (VIZ-206): idle tests sit under their CANONICAL suite and
    # leave the map when retired, so the canonical lifecycle is an analytics
    # mutation. The services are stage-only, so the obligation lands on their
    # committing callers: the suite routes (move, bulk move, rename) and the
    # nightly retirement sweep; finalize_run's terminal invalidation covers
    # the restore on re-sighting and finalize's own retirement step.
    "app.services.test_suite_service:link_canonical_to_suite": "canonical case suite move",
    "app.services.test_suite_service:bulk_link_canonicals_to_suite": (
        "canonical case suite move (bulk)"
    ),
    "app.services.test_suite_service:reconcile_canonical_deletions": (
        "canonical case retirement"
    ),
    "app.services.test_suite_service:sync_canonical_test_cases": (
        "canonical case restore on re-sighting"
    ),
    "app.services.test_suite_service:update_test_suite": "suite rename",
    # /analytics/systemic-clusters reads the clusters the nightly sweep
    # rewrites (a full delete + re-insert) and its payload carries their
    # computed_at; its committing caller bumps. (Failure groups, VIZ-207, read
    # only test_cases / test_runs, not these rows.)
    "app.services.systemic_cluster_service:store_clusters": "systemic cluster sweep",
}
_ANALYTICS_BUMP_TARGETS = frozenset({
    "app.services.cache_service:bump_analytics_epoch",
    "app.services.cache_service:bump_analytics_epochs",
    "app.services.cache_service:invalidate_analytics_cache",
})
_ANALYTICS_OPT_OUT_RE = re.compile(r"#\s*analytics-epoch:\s*none\s*(?:—|--|-)\s*\S")
# Discovery: which models, and which ORM attributes of them, analytics read.
_ANALYTICS_ROW_MODELS = frozenset({"TestRun", "TestCase"})
_ANALYTICS_TAGGED_MODELS = frozenset({
    "TestRun", "TestCase", "Project", "CanonicalTestCase", "TestSuite",
})
_ANALYTICS_FIELDS: dict[str, frozenset[str]] = {
    "TestRun": frozenset({"status", "primary_release_id", "primary_suite_name", "is_active"}),
    "TestCase": frozenset({"status", "primary_release_id", "primary_suite_name", "is_active"}),
    "Project": frozenset({"is_active"}),
    # The coverage map (VIZ-206) places idle tests by canonical suite (its id
    # and its name) and drops retired ones: an assignment to one of these on a
    # canonical row or a suite is a mutation wherever it is written.
    "CanonicalTestCase": frozenset({"status", "test_suite_id"}),
    "TestSuite": frozenset({"name"}),
}
_ROUTE_DECORATOR_ATTRS = frozenset({
    "get", "post", "put", "patch", "delete", "api_route", "websocket",
})


@dataclass
class _EpochUnit:
    key: str
    module: str
    cls: Optional[str]
    path: Path
    node: ast.AST
    start: int
    end: int
    imports: dict[str, str]


def _epoch_import_map(
    nodes: Iterable[ast.AST], module: str, is_package: bool
) -> dict[str, str]:
    """Local name -> dotted target for every import among ``nodes``."""
    out: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                pkg = module.split(".") if is_package else module.split(".")[:-1]
                pkg = pkg[: max(len(pkg) - (node.level - 1), 0)]
                base = ".".join([*pkg, base] if base else pkg)
            for alias in node.names:
                out[alias.asname or alias.name] = f"{base}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    out[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    out[head] = head
    return out


def _epoch_module_level_nodes(tree: ast.Module) -> list[ast.AST]:
    """Every node outside a function body (imports under if/try included)."""
    found: list[ast.AST] = []

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            found.append(child)
            walk(child)

    walk(tree)
    return found


def _epoch_units(root: Path, module_root: Path) -> tuple[
    dict[str, _EpochUnit], dict[str, dict[str, str]], dict[str, set[str]],
    dict[str, list[ast.AST]],
]:
    units: dict[str, _EpochUnit] = {}
    module_imports: dict[str, dict[str, str]] = {}
    module_defs: dict[str, set[str]] = {}
    module_nodes: dict[str, list[ast.AST]] = {}
    for path in iter_files(root, (".py",)):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, ValueError, UnicodeDecodeError, OSError):
            continue
        parts = list(path.relative_to(module_root).with_suffix("").parts)
        is_package = parts[-1] == "__init__"
        if is_package:
            parts = parts[:-1]
        module = ".".join(parts)
        top = _epoch_module_level_nodes(tree)
        module_nodes[module] = top
        module_imports[module] = _epoch_import_map(top, module, is_package)
        defs: set[str] = set()
        module_defs[module] = defs

        def add(fn: ast.AST, qual: str, cls: Optional[str]) -> None:
            assert isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
            start = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
            key = f"{module}:{qual}"
            units[key] = _EpochUnit(
                key=key, module=module, cls=cls, path=path, node=fn,
                start=start, end=getattr(fn, "end_lineno", None) or fn.lineno,
                imports=_epoch_import_map(ast.walk(fn), module, is_package),
            )

        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.add(stmt.name)
                add(stmt, stmt.name, None)
            elif isinstance(stmt, ast.ClassDef):
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        add(item, f"{stmt.name}.{item.name}", stmt.name)
    return units, module_imports, module_defs, module_nodes


def _epoch_split(dotted: str) -> str:
    head, _, tail = dotted.rpartition(".")
    return f"{head}:{tail}" if head else dotted


def _epoch_dotted(node: ast.AST) -> Optional[list[str]]:
    """``a.b.c`` -> ["a", "b", "c"]; None when the chain is not all names."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return parts[::-1]


def _epoch_static_truth(test: ast.AST) -> Optional[bool]:
    """The truth of a constant condition (``False``, ``0``, ``not 1``), else None."""
    if isinstance(test, ast.Constant):
        return bool(test.value)
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _epoch_static_truth(test.operand)
        return None if inner is None else not inner
    return None


@dataclass
class _EpochCtx:
    parent: Optional[ast.AST]
    handler: bool  # inside an ``except`` handler or a ``finally:`` block


def _epoch_live_nodes(fn: ast.AST) -> list[tuple[ast.AST, _EpochCtx]]:
    """Every node of ``fn`` that can run, with its parent and whether it sits
    on the failure path. Statically dead branches are pruned."""
    out: list[tuple[ast.AST, _EpochCtx]] = []

    def visit(node: ast.AST, parent: Optional[ast.AST], handler: bool) -> None:
        out.append((node, _EpochCtx(parent, handler)))
        if isinstance(node, (ast.If, ast.While)):
            truth = _epoch_static_truth(node.test)
            visit(node.test, node, handler)
            if truth is not False:
                for child in node.body:
                    visit(child, node, handler)
            if truth is not True or isinstance(node, ast.While):
                for child in node.orelse:
                    visit(child, node, handler)
            return
        if isinstance(node, ast.IfExp):
            truth = _epoch_static_truth(node.test)
            visit(node.test, node, handler)
            if truth is not False:
                visit(node.body, node, handler)
            if truth is not True:
                visit(node.orelse, node, handler)
            return
        if isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            for child in [*node.body, *node.orelse]:
                visit(child, node, handler)
            for h in node.handlers:
                visit(h, node, True)
            for child in node.finalbody:
                visit(child, node, True)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, node, handler)

    visit(fn, None, False)
    return out


def _backend_analytics_epoch_bump(root: Optional[Path] = None) -> list[Violation]:
    """Every committed analytics mutation bumps the analytics epoch after it."""
    root = root or (REPO_ROOT / "backend" / "app")
    module_root = root.parent
    units, module_imports, module_defs, module_nodes = _epoch_units(root, module_root)
    violations: list[Violation] = []

    for key in sorted(_ANALYTICS_MUTATION_BASES):
        if key not in units:
            module, _, qual = key.partition(":")
            path = module_root.joinpath(*module.split(".")).with_suffix(".py")
            violations.append(Violation(
                path if path.exists() else REPO_ROOT / "scripts" / "quality_gate.py", 0,
                f"analytics-epoch registry entry {key!r} names no function — "
                "a renamed mutation is an unguarded one; update "
                "_ANALYTICS_MUTATION_BASES",
            ))

    def aliases_in(nodes: Iterable[ast.AST]) -> dict[str, ast.AST]:
        """``name = <dotted name>`` assignments (a callable alias)."""
        found: dict[str, ast.AST] = {}
        for node in nodes:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and _epoch_dotted(node.value) is not None
            ):
                found[node.targets[0].id] = node.value
        return found

    module_aliases = {m: aliases_in(nodes) for m, nodes in module_nodes.items()}

    def resolve(
        func: ast.AST, unit: _EpochUnit, local_aliases: dict[str, ast.AST], depth: int = 0
    ) -> Optional[str]:
        """``module:qualname`` a call target names, through imports and aliases."""
        chain = _epoch_dotted(func)
        if chain is None or depth > 4:
            return None
        head, rest = chain[0], chain[1:]
        mod_imports = module_imports.get(unit.module, {})
        if not rest:
            alias = local_aliases.get(head)
            if alias is None and head not in unit.imports:
                alias = module_aliases.get(unit.module, {}).get(head)
            if alias is not None:
                return resolve(alias, unit, local_aliases, depth + 1)
            if head in unit.imports:
                return _epoch_split(unit.imports[head])
            if head in module_defs.get(unit.module, set()):
                return f"{unit.module}:{head}"
            if head in mod_imports:
                return _epoch_split(mod_imports[head])
            return None
        if head in ("self", "cls") and unit.cls and len(rest) == 1:
            return f"{unit.module}:{unit.cls}.{rest[0]}"
        target = unit.imports.get(head) or mod_imports.get(head)
        if target is None:
            alias = local_aliases.get(head) or module_aliases.get(unit.module, {}).get(head)
            alias_chain = _epoch_dotted(alias) if alias is not None else None
            if alias_chain is None:
                return None
            resolved = resolve(alias, unit, local_aliases, depth + 1)
            if resolved is None:
                return None
            target = resolved.replace(":", ".")
        dotted = ".".join([target, *rest])
        return _epoch_split(dotted)

    def model_of(node: ast.AST, unit: _EpochUnit) -> Optional[str]:
        """The analytics model a name/attribute refers to (through imports)."""
        chain = _epoch_dotted(node)
        if chain is None:
            return None
        if len(chain) == 1:
            target = unit.imports.get(chain[0]) or module_imports.get(unit.module, {}).get(
                chain[0]
            )
            name = target.rsplit(".", 1)[-1] if target else chain[0]
        else:
            name = chain[-1]
        return name if name in _ANALYTICS_TAGGED_MODELS else None

    def stmt_kind(func: ast.AST, unit: _EpochUnit, aliases: dict[str, ast.AST]) -> str:
        """'update' / 'delete' / 'insert' for a SQLAlchemy statement builder."""
        chain = _epoch_dotted(func)
        if chain is None:
            return ""
        if len(chain) == 1:
            target = resolve(func, unit, aliases)
            name = target.rsplit(":", 1)[-1] if target else chain[0]
        else:
            name = chain[-1]  # sa.update(...); db.delete(obj) has no model arg
        return name if name in ("update", "delete", "insert") else ""

    # Per unit: resolved calls with their lines, commits, bumps, direct writes.
    calls: dict[str, list[tuple[int, str]]] = {}
    commits: dict[str, list[int]] = {}
    bumps: dict[str, list[int]] = {}
    writes: dict[str, list[tuple[int, str]]] = {}
    teardown: set[str] = set()
    opted_out: set[str] = set()
    for key, unit in units.items():
        fn = unit.node
        assert isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
        live = _epoch_live_nodes(fn)
        local_aliases = aliases_in(n for n, _ in live)
        resolved: list[tuple[int, str]] = []
        direct_commits: list[int] = []
        bump_lines: list[int] = []
        found_writes: list[tuple[int, str]] = []
        adds = any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr in ("add", "add_all")
            for n, _ in live
        )

        # Variables bound to TestRun / TestCase / Project rows, in line order.
        tagged: dict[str, str] = {}
        for arg in [*fn.args.args, *fn.args.kwonlyargs]:
            if arg.annotation is not None:
                model = model_of(arg.annotation, unit)
                if model:
                    tagged[arg.arg] = model

        def rhs_model(value: ast.AST) -> Optional[str]:
            """The model of the row(s) an expression yields, if it is one:
            ``TestRun(...)``, ``db.get(TestRun, …)``, anything around
            ``select(TestRun)``, or a result/row derived from a tagged name
            (``result.scalar_one_or_none()``, ``rows[0]``). An attribute OF a
            tagged row (``run.project_id``) is a column, not a row."""
            stripped = value
            while True:
                if isinstance(stripped, ast.Await):
                    stripped = stripped.value
                elif isinstance(stripped, ast.Call) and isinstance(
                    stripped.func, ast.Attribute
                ):
                    stripped = stripped.func.value
                elif isinstance(stripped, ast.Subscript):
                    stripped = stripped.value
                else:
                    break
            if isinstance(stripped, ast.Name) and stripped.id in tagged:
                return tagged[stripped.id]
            if isinstance(stripped, ast.Call) and model_of(stripped.func, unit) in (
                _ANALYTICS_ROW_MODELS
            ):
                return model_of(stripped.func, unit)  # TestRun(...)
            for sub in ast.walk(value):
                if isinstance(sub, ast.Call):
                    callee = (_epoch_dotted(sub.func) or [""])[-1]
                    if callee in ("select", "get", "query") and sub.args:
                        model = model_of(sub.args[0], unit)
                        if model:
                            return model
            return None

        for node, ctx in sorted(
            live, key=lambda item: (getattr(item[0], "lineno", 0), getattr(item[0], "col_offset", 0))
        ):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                model = None
                if isinstance(node, ast.AnnAssign):
                    model = model_of(node.annotation, unit)
                if model is None and node.value is not None:
                    model = rhs_model(node.value)
                for target in targets:
                    names = [
                        t.id for t in ast.walk(target)
                        if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)
                    ]
                    for name in names:
                        if model:
                            tagged[name] = model
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                model = rhs_model(node.iter)
                if model and isinstance(node.target, ast.Name):
                    tagged[node.target.id] = model
            # Attribute writes on a tagged row.
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id in tagged
                        and target.attr in _ANALYTICS_FIELDS[tagged[target.value.id]]
                    ):
                        found_writes.append((
                            node.lineno,
                            f"{tagged[target.value.id]}.{target.attr} assignment",
                        ))
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            chain = _epoch_dotted(func) or []
            if isinstance(func, ast.Attribute) and func.attr == "commit":
                direct_commits.append(node.lineno)
            target = resolve(func, unit, local_aliases)
            if target in _ANALYTICS_BUMP_TARGETS:
                if isinstance(ctx.parent, ast.Await) and not ctx.handler:
                    bump_lines.append(node.lineno)
                continue
            if target and target != key:
                resolved.append((node.lineno, target))
            # Direct writes.
            kind = stmt_kind(func, unit, local_aliases)
            if kind and node.args:
                model = model_of(node.args[0], unit)
                if model in _ANALYTICS_ROW_MODELS:
                    found_writes.append((node.lineno, f"{kind}({model})"))
            if chain and chain[-1] == "values" and isinstance(func, ast.Attribute):
                root_call = func.value
                while isinstance(root_call, ast.Call) and isinstance(
                    root_call.func, ast.Attribute
                ) and not stmt_kind(root_call.func, unit, local_aliases):
                    root_call = root_call.func.value
                if (
                    isinstance(root_call, ast.Call)
                    and stmt_kind(root_call.func, unit, local_aliases) == "update"
                    and root_call.args
                    and model_of(root_call.args[0], unit) == "Project"
                    and any(kw.arg in _ANALYTICS_FIELDS["Project"] for kw in node.keywords)
                ):
                    found_writes.append((node.lineno, "update(Project).values(is_active)"))
            model = model_of(func, unit)
            if model in _ANALYTICS_ROW_MODELS and adds:
                found_writes.append((node.lineno, f"new {model} row"))
            if (
                len(chain) == 2
                and chain[-1] == "delete"
                and node.args
                and isinstance(node.args[0], ast.Name)
                and tagged.get(node.args[0].id) in _ANALYTICS_ROW_MODELS
            ):
                found_writes.append((node.lineno, f"delete of a {tagged[node.args[0].id]} row"))

        is_route = any(
            isinstance(d, ast.Call)
            and isinstance(d.func, ast.Attribute)
            and d.func.attr in _ROUTE_DECORATOR_ATTRS
            for d in fn.decorator_list
        )
        takes_get_db = any(
            isinstance(default, ast.Call)
            and (_epoch_dotted(default.func) or [""])[-1] == "Depends"
            and default.args
            and (_epoch_dotted(default.args[0]) or [""])[-1] == "get_db"
            for default in [*fn.args.defaults, *fn.args.kw_defaults]
            if default is not None
        )
        if is_route or takes_get_db:
            teardown.add(key)
        calls[key] = resolved
        commits[key] = direct_commits
        bumps[key] = bump_lines
        writes[key] = sorted(found_writes)
        lines = _source_lines(unit.path)[max(unit.start - 2, 0):unit.end]
        if any(_ANALYTICS_OPT_OUT_RE.search(line) for line in lines):
            opted_out.add(key)

    committing_units = {key for key, lines in commits.items() if lines}

    def commit_points(key: str) -> list[int]:
        via_calls = [line for line, target in calls[key] if target in committing_units]
        points = commits[key] + via_calls
        if key in teardown:
            # get_db commits once more after the handler returns.
            points.append(units[key].end + 1)
        return sorted(points)

    def mutation_lines(key: str, mutations: set[str]) -> list[tuple[int, str]]:
        found = [(line, target) for line, target in calls[key] if target in mutations]
        found.extend(writes[key])
        if key in _ANALYTICS_MUTATION_BASES:
            found.append((units[key].start, key))
        return sorted(found)

    # Fixpoint over "mutates and leaves the commit to its caller". A base that
    # commits its own mutation (reset_project, drain_run_buffer, finalize_run)
    # is a committer: it owes the bump itself and its callers owe nothing.
    # ``>=``: a call that is both the last mutation and the last commit point
    # is a function that committed BEFORE mutating, so its caller commits.
    mutations: set[str] = set()
    changed = True
    while changed:
        changed = False
        for key in units:
            if key in mutations or key in opted_out:
                continue
            found = mutation_lines(key, mutations)
            if not found:
                continue
            points = commit_points(key)
            if not points or found[-1][0] >= points[-1]:
                mutations.add(key)
                changed = True

    for key, unit in sorted(units.items()):
        if key in opted_out or key in mutations:
            continue
        found = mutation_lines(key, mutations)
        if not found:
            continue
        points = commit_points(key)
        for line, target in found:
            later = [p for p in points if p > line]
            if not later:
                continue
            commit_line = later[0]
            if any(b > commit_line for b in bumps[key]):
                continue
            node = unit.node
            assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            at = node.lineno if target == key else line
            what = _ANALYTICS_MUTATION_BASES.get(target, target)
            if any(line < b <= commit_line for b in bumps[key]):
                message = (
                    f"{unit.key} bumps the analytics epoch BEFORE the commit of "
                    f"its analytics mutation ({what}) — a reader in between "
                    "re-caches the old data under the new epoch"
                )
            else:
                message = (
                    f"{unit.key} commits an analytics mutation ({what}) without "
                    "bumping the analytics epoch after the commit — cached "
                    "reports stay stale until TTL"
                )
            if key in teardown and commit_line == unit.end + 1:
                message += (
                    " (get_db commits after the handler returns: commit "
                    "explicitly with `await db.commit()`, then bump)"
                )
            violations.append(Violation(unit.path, at, message))
            break
    return violations


# ── Frontend guards ──────────────────────────────────────────────────────────

_CLIPBOARD_RE = re.compile(r"navigator\.clipboard\.writeText\b")
_CLIPBOARD_OWNER = "frontend/src/utils/clipboard.ts"


def _frontend_clipboard_util() -> list[Violation]:
    """``navigator.clipboard.writeText`` is gated to secure contexts and
    silently throws on HTTP origins like a plain-HTTP K3s install. Every copy must
    route through ``utils/clipboard.copyTextToClipboard`` which has a
    ``document.execCommand`` fallback."""
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src"
    for path in iter_files(root, (".ts", ".tsx")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == _CLIPBOARD_OWNER:
            continue
        for ln, _ in grep_lines(path, _CLIPBOARD_RE):
            violations.append(Violation(
                path, ln,
                "navigator.clipboard.writeText — use "
                "copyTextToClipboard from @/utils/clipboard "
                "(fails silently on HTTP origins)",
            ))
    return violations


_MODAL_OVERLAY_MARK = "fixed inset-0"
_MODAL_OPT_OUT = "not-a-dialog"
_MODAL_OWNER_TAGS = ("<div", "<form", "<aside", "<section")
_MODAL_LABELLEDBY_RE = re.compile(r'aria-labelledby="([^"]+)"')


def _frontend_modal_dialog_role() -> list[Violation]:
    """A full-screen ``fixed inset-0`` overlay is a modal. Without
    ``role="dialog"`` it is invisible to ``getByRole('dialog')`` and to a
    screen reader's dialog navigation, so tests fall back to anchoring on
    heading text — which is exactly how 14 modals drifted without one. The
    backdrop may instead carry ``role="presentation"`` when the dialog role
    sits on the panel inside it; both shapes are in use here."""
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src"
    for path in iter_files(root, (".tsx",)):
        if path.name.endswith(".test.tsx"):
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for idx, line in enumerate(lines):
            if _MODAL_OVERLAY_MARK not in line:
                continue
            # The owning tag may sit several lines up when its attributes
            # are formatted one per line.
            start = idx if any(t in line for t in _MODAL_OWNER_TAGS) else None
            if start is None:
                for back in range(idx - 1, max(idx - 10, -1), -1):
                    if any(t in lines[back] for t in _MODAL_OWNER_TAGS):
                        start = back
                        break
            if start is None:
                continue
            window = chr(10).join(lines[start:idx + 7])
            if _MODAL_OPT_OUT in window:
                continue
            if 'role="dialog"' in window or 'role="presentation"' in window:
                continue
            violations.append(Violation(
                path, idx + 1,
                'fixed inset-0 overlay without role="dialog" — '
                "getByRole('dialog') cannot see it",
            ))

        # A dangling aria-labelledby is worse than none: the dialog role is
        # present, the gate above is satisfied, and the dialog still has NO
        # accessible name because the id it points at does not exist.
        text = path.read_text(encoding="utf-8")
        for ref in _MODAL_LABELLEDBY_RE.findall(text):
            if ('id="' + ref + '"') in text:
                continue
            line_no = text[:text.index('aria-labelledby="' + ref + '"')].count(chr(10)) + 1
            violations.append(Violation(
                path, line_no,
                'aria-labelledby="' + ref + '" matches no id in this file — '
                "the dialog ends up with no accessible name",
            ))
    return violations


# ── frontend.no-page-modals (W27 PAN-01; OR-03) ─────────────────────────────
#
# Details and forms open in the page (owner, 2026-10-16): an item's detail
# beside its list (MasterDetail + DetailPane), a form where its action lives
# (InlineFormSection, inside an InlineRowSection under a table row), a
# confirmation strip where its action lives (InlineConfirm) — all in
# frontend/src/components/ui/inPage/. Counted per site: an element whose role
# is dialog (a literal or an expression naming 'dialog') OR that carries
# aria-modal (any value), ONCE per element; every <SidePanel> element, modal
# or not; every `fixed` full-height edge panel (W27b, below); every confirm(
# call, bare or window.-qualified. A ratchet: the sites of the A0 tree are
# baselined and only go down.
_NO_PAGE_MODALS_ROOTS = ("frontend/src/pages", "frontend/src/components")
# Comments are blanked (newlines kept) by THREE tempered patterns, in this
# order. A body may not contain "*/", so a match can never run past the
# comment's own end — _strip_ts_comments' `.*?` from a `{` before a JSDoc ran
# to the NEXT `*/ }` in the file and blanked real code between them.
_NPM_JSX_COMMENT_RE = re.compile(r"\{\s*/\*(?:(?!\*/).)*\*/\s*\}", re.DOTALL)
_NPM_BLOCK_COMMENT_RE = re.compile(r"^[ \t]*/\*(?:(?!\*/).)*\*/", re.DOTALL | re.MULTILINE)
_NPM_LINE_COMMENT_RE = re.compile(r"^[ \t]*//.*$", re.MULTILINE)
# (A trailing `// …` after code, or a `/*` inside a string such as
# placeholder="release/*", is NOT a comment start here: it is left alone, so it
# can never swallow a real site. Known blind spot, accepted: a token written
# inside a trailing comment is counted — reword the comment.)
_NPM_DIALOG_ATTR_RE = re.compile(
    r"(?<=\s)(?:role=(?:\"dialog\"|'dialog'|\{[^}]*['\"]dialog['\"][^}]*\})"
    r"|aria-modal=(?:\"true\"|'true'|\{[^}]*\}))"
)  # (?<=\s): a JSX attribute, never the selector '[aria-modal="true"]'
_NPM_SIDE_PANEL_RE = re.compile(r"<SidePanel\b")
_NPM_CONFIRM_RE = re.compile(r"\bwindow\.confirm\(|(?<![\w.$])confirm\(")  # not onConfirm(, x.confirm(, $confirm(
_NPM_TAG_START_RE = re.compile(r"<[A-Za-z]")
# kind 'edge-panel' (W27b PAN-07): a fixed, full-height panel that is not a dialog. The three of §0.2 had no role,
# no aria-modal and no SidePanel, so the three existing kinds could not see them. Counted per STRING LITERAL of the
# comment-blanked code ("…", '…', `…`: a className, a clsx() argument, a const) whose whitespace-separated tokens hold
#   a `fixed` token, optionally variant-prefixed (`fixed`, `lg:fixed`, `max-lg:fixed`), AND
#   a full-height token, optionally variant-prefixed: `inset-y-0`, `h-screen`, `h-dvh`, `h-[100vh]`, `h-[100dvh]`,
#   or one starting `h-[calc(100vh` / `h-[calc(100dvh`.
# NOT counted: `fixed inset-0` (a modal backdrop: frontend.modal-dialog-role already requires role="dialog" on it,
# so it is the 'dialog' kind), `max-h-[…vh]`, `min-h-screen`, `sticky`, `absolute`, an inline `style` object.
# Once per element: a literal whose nearest preceding tag start is an element already counted as 'dialog' is not
# counted again (the same bisect over _NPM_TAG_START_RE). Known blind spot, accepted: a fixed panel whose height
# comes from an inline `style` object is not seen.
_NPM_STRING_RE = re.compile(r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'|`(?:[^`\\]|\\.)*`')
_NPM_FIXED_TOKEN_RE = re.compile(r"(?:^|\s)(?:[a-z0-9-]+:)*fixed(?=\s|$)")
_NPM_FULL_HEIGHT_TOKEN_RE = re.compile(
    r"(?:^|\s)(?:[a-z0-9-]+:)*(?:inset-y-0|h-screen|h-dvh|h-\[100d?vh\]|h-\[calc\(100d?vh)(?=[\s\]-]|$)"
)
_NO_PAGE_MODALS_ALLOWED: dict[str, tuple[frozenset[str], str]] = {  # relpath -> (kinds, reason)
    "frontend/src/components/ui/SidePanel.tsx": (frozenset({"dialog", "edge-panel"}), "the SidePanel primitive itself; every <SidePanel> use is counted where it is written"),
    "frontend/src/components/ui/MultiSelect.tsx": (frozenset({"dialog"}), "OR-03: a listbox popover anchored to its control"),
    "frontend/src/components/reports/SavedViewsMenu.tsx": (frozenset({"dialog"}), "OR-03: a menu anchored to its button (its confirm() IS counted: W27b)"),
    "frontend/src/components/runs/RunPicker.tsx": (frozenset({"dialog"}), "OR-03: a run picker anchored to its control"),
    "frontend/src/components/failures/AttributionVerdictBadge.tsx": (frozenset({"dialog"}), "OR-03: a popover anchored to its badge"),
    "frontend/src/components/failures/KindEvidence.tsx": (frozenset({"dialog"}), "OR-03: a popover anchored to its badge"),
    "frontend/src/components/charts/TimelineNotesChip.tsx": (frozenset({"dialog"}), "OR-03: the timeline-notes chip's popover"),
    "frontend/src/components/layout/TopBar.tsx": (frozenset({"dialog"}), "OR-03: the top bar's notifications popover (app-wide)"),
    "frontend/src/components/layout/Sidebar.tsx": (frozenset({"dialog", "edge-panel"}), "OR-03: the mobile sidebar drawer (app-wide)"),
    "frontend/src/components/help/HelpDrawer.tsx": (frozenset({"side-panel"}), "OR-03: the Help drawer (app-wide)"),
    "frontend/src/components/charts/ChartFrame.tsx": (frozenset({"dialog"}), "OR-03: a chart's full-screen view, which the reader asked for"),
    "frontend/src/pages/dev/PrimitivesPage.tsx": (frozenset({"side-panel"}), "OR-03: the dev-only primitives page"),
}
_NPM_MESSAGES = {
    "dialog": 'page modal (role="dialog" / aria-modal) — open it in the page: components/ui/inPage',
    "side-panel": "<SidePanel> — a detail opens beside its list (MasterDetail) or under its row (InlineRowSection)",
    "edge-panel": (
        "fixed edge panel — open it in the page: a detail beside its list (MasterDetail) or "
        "under its row (InlineRowSection), a form where its action lives (InlineFormSection)"
    ),
    "confirm": "native confirm() — use InlineConfirm (components/ui/inPage/InlineConfirm)",
}


def _npm_blank_comments(text: str) -> str:
    """Comments → spaces, newlines and every other offset kept, so a reported
    line (and column) is the source's own."""
    def _blank(match: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    text = _NPM_JSX_COMMENT_RE.sub(_blank, text)
    text = _NPM_BLOCK_COMMENT_RE.sub(_blank, text)
    return _NPM_LINE_COMMENT_RE.sub(_blank, text)


def _npm_sites(text: str) -> list[tuple[int, str]]:
    """``(offset, kind)`` of every counted site in a file's text, in source
    order. ``text`` is the raw source; comments are blanked here."""
    code = _npm_blank_comments(text)
    sites: list[tuple[int, str]] = []

    # A dialog is one ELEMENT, however many of its attributes match
    # (`<div role="dialog" aria-modal="true">` is one site): key each match by
    # the nearest preceding "<" that opens a tag, and report the element at its
    # first matching attribute.
    tag_starts = [m.start() for m in _NPM_TAG_START_RE.finditer(code)]

    def _element(offset: int) -> int:
        i = bisect.bisect_left(tag_starts, offset) - 1
        return tag_starts[i] if i >= 0 else -1

    seen_elements: set[int] = set()
    for m in _NPM_DIALOG_ATTR_RE.finditer(code):
        element = _element(m.start())
        if element in seen_elements:
            continue
        seen_elements.add(element)
        sites.append((m.start(), "dialog"))
    sites.extend((m.start(), "side-panel") for m in _NPM_SIDE_PANEL_RE.finditer(code))
    # A fixed full-height edge panel: per string literal holding both tokens,
    # unless the element it sits on is already counted as a dialog.
    for m in _NPM_STRING_RE.finditer(code):
        body = m.group(0)[1:-1]
        if not (_NPM_FIXED_TOKEN_RE.search(body) and _NPM_FULL_HEIGHT_TOKEN_RE.search(body)):
            continue
        if _element(m.start()) in seen_elements:
            continue
        sites.append((m.start(), "edge-panel"))
    sites.extend((m.start(), "confirm") for m in _NPM_CONFIRM_RE.finditer(code))
    sites.sort()
    return sites


def _frontend_no_page_modals() -> list[Violation]:
    """Details and forms open in the page (OR-03): no page modal, no SidePanel,
    no `fixed` full-height edge panel, no native confirm() under
    frontend/src/pages and frontend/src/components outside the reviewed
    allow-list. A RATCHET: the 81 sites of the A0 tree were baselined (W27a
    converted 30); W27b's fourth kind, `edge-panel`, added the 3 edge panels
    the other kinds could not see (51 → 54), and W27b converts them all.

    An allow-list entry names the KINDS it tolerates in one file, with the
    OR-03 reason (a popover anchored to its control, an app-wide drawer, a
    chart's full screen, the primitive itself). An entry whose file is gone is
    itself a violation, so a rename never leaves a silent hole."""
    violations: list[Violation] = []
    allowed = _NO_PAGE_MODALS_ALLOWED
    for rel in sorted(allowed):
        if not (REPO_ROOT / rel).is_file():
            violations.append(Violation(
                REPO_ROOT / rel, 0,
                "allow-list entry for a missing file — a rename must move its entry",
            ))
    files: list[Path] = []
    for root in _NO_PAGE_MODALS_ROOTS:
        files.extend(iter_files(REPO_ROOT / root, (".ts", ".tsx")))
    for path in sorted(set(files)):
        if path.name.endswith((".test.ts", ".test.tsx")):
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        tolerated = allowed.get(rel, (frozenset(), ""))[0]
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for offset, kind in _npm_sites(text):
            if kind in tolerated:
                continue
            violations.append(Violation(path, text.count("\n", 0, offset) + 1, _NPM_MESSAGES[kind]))
    return violations


_HEDGING_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_HEDGING_LINE_COMMENT_RE = re.compile(r"//.*$", re.MULTILINE)
# Never across a `*/`: with `.*?` a `{` before a `/**` doc comment ran on to a much later `*/ }`
# and blanked everything between (batch 6 review: 300 lines of AISuggestion.tsx went unseen).
_HEDGING_JSX_COMMENT_RE = re.compile(r"\{\s*/\*(?:(?!\*/).)*\*/\s*\}", re.DOTALL)

# Verdict phrasings. Each entry is (pattern, why). They are deliberately
# narrow: they fire on copy that asserts the cause is KNOWN, and stay silent
# on hedged forms ("likely caused by", "suggested root cause", "suspects, not
# culprits") and on pipeline STAGE names ("Root Cause Analysis"), which name a
# stage rather than a conclusion.
_AI_HEDGING_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\broot cause\s*:", re.IGNORECASE),
        "a bare \"Root cause:\" label presents an AI suggestion as a verdict "
        "— use \"Suggested root cause\"",
    ),
    (
        re.compile(r"\broot cause summary\b", re.IGNORECASE),
        "\"Root Cause Summary\" asserts the cause is known — say "
        "\"Suggested root cause\"",
    ),
    (
        re.compile(r"\bthe (?:root )?cause (?:is|was)\b", re.IGNORECASE),
        "\"the cause is …\" states an AI inference as fact — hedge it "
        "(\"the suggested cause\", \"likely\")",
    ),
    (
        re.compile(r"\b(?:is|was|are|were)\s+caused by\b", re.IGNORECASE),
        "\"is caused by\" asserts causation the pipeline cannot establish — "
        "use \"likely caused by\" or \"consistent with\"",
    ),
)


def _strip_ts_comments(text: str) -> str:
    """Blank out comments while preserving line numbering.

    Copy lives in JSX text and string literals; comments legitimately quote
    the very phrasings this guard bans (this file's own docstring does).
    Newlines are preserved so reported line numbers stay accurate.
    """
    def _blank(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    text = _HEDGING_JSX_COMMENT_RE.sub(_blank, text)
    text = _HEDGING_BLOCK_COMMENT_RE.sub(_blank, text)
    return _HEDGING_LINE_COMMENT_RE.sub("", text)


def _frontend_ai_output_hedging() -> list[Violation]:
    """AI output is a suggestion for a human to confirm — never a verdict.

    US-15.1 put every AI-produced conclusion behind the shared
    ``components/ai/AISuggestion`` trust chrome ("AI-suggested" badge,
    confidence + calibration basis, routing provenance, evidence,
    confirm/correct). Chrome is worthless if the copy inside it still reads
    as fact, so this guard fails CI on the verdict phrasings that keep
    creeping back into rendered strings: a bare ``Root cause:`` label,
    ``Root Cause Summary``, ``the cause is …``, and ``is caused by``.

    Hedged phrasings pass on purpose — "Suggested root cause", "likely caused
    by", "Suspects, not culprits" — as do pipeline STAGE names such as "Root
    Cause Analysis", which name a stage of the pipeline rather than a
    conclusion about a failure.

    Deliberate blind spots (written down so nobody trusts the guard past its
    edge):

    * **Runtime-assembled copy.** Template literals interpolating variables,
      strings built by concatenation, and anything looked up from a map at
      render time are matched only if the banned words survive verbatim on
      one source line.
    * **Backend- and model-authored text.** The single largest source of
      un-hedged assertions is the LLM's own ``root_cause_summary`` prose,
      which is data, not source. API field names (``root_cause``,
      ``root_cause_summary``) are out of scope by design — renaming the wire
      contract is not a copy fix.
    * **Naive comment stripping.** ``//`` inside a string literal (a URL, a
      regex) truncates the rest of that line, so a banned phrase after it on
      the same line goes unseen.
    * **Semantics, not spelling.** A sentence that asserts causation without
      these exact words — "the culprit is", "blame:", "this broke because" —
      sails straight through. The guard catches the four phrasings we have
      actually shipped, not the concept.
    * **Tests and e2e specs** are exempt: they assert on copy, including copy
      they are proving is absent.
    """
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src"
    for path in iter_files(root, (".ts", ".tsx")):
        name = path.name
        if ".test." in name or ".spec." in name:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        stripped = _strip_ts_comments(text)
        for lineno, line in enumerate(stripped.splitlines(), start=1):
            for pattern, why in _AI_HEDGING_PATTERNS:
                if pattern.search(line):
                    violations.append(Violation(path, lineno, why))
    return violations


# ── frontend.ai-word-allowlisted (product findings 2026-11-21, D-13) ─────────
#
# "AI" on a screen is a claim that a language model answered. The default install has no model, and
# the rules engine's answers read "AI Triage Result", "AI-suggested", "AI-classified" until D-13. The
# guard: a hard-coded "AI" (the word, case-sensitive) in a string literal or in JSX text of a
# frontend/src/**/*.tsx file (tests, specs and fixtures excluded) must match an entry below. An entry
# is (relpath, text): it tolerates every literal / JSX text of that file that EQUALS the text (spaces
# collapsed), so moving a line is a no-op, while a new or reworded sentence with "AI" fails. An entry
# that matches nothing is itself a violation, so a fixed string never leaves a silent hole.
#
# Every entry below is a reviewed true use: a model-only feature, text shown only when a model answered,
# or the name of a settings page. The D-13 follow-ups (the analysis called "AI" whatever engine
# answered) were reworded to plain words; a new entry needs the same kind of reason.
#
# Blind spots, accepted: .ts files (copy models such as runsList/aiVerdict.ts) are not scanned; text
# assembled at run time, or read from a map or the API, is not seen; the naive comment strip
# (_strip_ts_comments) truncates a line at a `//` inside a string.
_AI_WORD_RE = re.compile(r"\bAI\b")
_AI_WORD_JSX_TEXT_RE = re.compile(r"[>}]([^<>{}`]*)[<{]")
_AI_WORD_ROOT = "frontend/src"
# Key: (relpath, the whole literal / JSX text, whitespace-collapsed). Value: why it may say "AI".
_AI_WORD_ALLOWED: dict[tuple[str, str], str] = {
    ('frontend/src/components/ai/AISuggestion.tsx', 'AI-suggested'):
        "producedByWord's label for a language model's answer (or no engine recorded, model-only features)",
    ('frontend/src/components/ai/AISuggestion.tsx', 'AI-suggested output'):
        "producedByWord's aria-label for a language model's answer",
    ('frontend/src/components/ai/AISuggestion.tsx', 'is not used, because the AI settings fix the engine'):
        'names the settings page ("AI settings"), not a result',
    ('frontend/src/components/ai/AIAnalysisPanel.tsx', 'AI summary generated'):
        'shown only when confidence_why.is_llm_inference (a model answered)',
    ('frontend/src/components/ai/AIAnalysisPanel.tsx', 'Uses the AI provider configured for this deployment — the failure details are sent to it'):
        'shown only when the deployment sends failures to a configured provider (ai_offline_mode false)',
    ('frontend/src/components/chat/AssistantMessageExtras.tsx', 'Written by the AI copilot from the data it could read — a suggestion to verify, not a verdict.'):
        'the chat copilot is a language model',
    ('frontend/src/components/fixer/FixAttemptsSection.tsx', 'Settings → AI Agents'):
        'names the AI Agents settings page',
    ('frontend/src/components/investigator/InvestigatorCockpit.tsx', 'This narrative was generated by the Investigator AI agent. Verify against the linked evidence.'):
        "the Investigator is a model-only agent; Settings → AI Agents is the page's name",
    ('frontend/src/components/investigator/InvestigatorCockpit.tsx', 'AI-generated'):
        "the Investigator is a model-only agent; Settings → AI Agents is the page's name",
    ('frontend/src/components/investigator/InvestigatorCockpit.tsx', 'The Investigator agent is disabled for this project — enable it in Settings → AI Agents'):
        "the Investigator is a model-only agent; Settings → AI Agents is the page's name",
    ('frontend/src/components/investigator/InvestigatorCockpit.tsx', 'Settings → AI Agents'):
        "the Investigator is a model-only agent; Settings → AI Agents is the page's name",
    ('frontend/src/components/releases/SyncReleasesDialog.tsx', 'Offline mode is on, so releases cannot be synced from GitHub, GitLab or Jira. An administrator can turn offline mode off in Settings › AI.'):
        'names the AI settings page (Settings › AI), where offline mode lives',
    ('frontend/src/pages/ChatPage.tsx', 'Choose a project before using AI chat so every answer and model call stays in that project scope.'):
        'Ask AI chat answers only with a language model',
    ('frontend/src/pages/ChatPage.tsx', 'Ask AI conversation'):
        'Ask AI chat answers only with a language model',
    ('frontend/src/pages/ChatPage.tsx', 'Chat is unavailable in ML mode. Switch to LLM or Auto mode in Settings > AI Configuration.'):
        'Ask AI chat answers only with a language model',
    ('frontend/src/pages/ChatPage.tsx', 'Chat is unavailable in Rules mode. Switch to LLM or Auto mode in Settings > AI Configuration.'):
        'Ask AI chat answers only with a language model',
    ('frontend/src/pages/dev/UxPrimitivesPage.tsx', 'AI verdicts'):
        'dev-only primitives page',
    ('frontend/src/pages/inbox/ApprovalsTab.tsx', 'Open AI agents settings'):
        'names the AI Agents settings page',
    ('frontend/src/pages/inbox/CaseApprovals.tsx', 'for the case editor and its AI quality review.'):
        'the test-case quality review runs only on a language model',
    ('frontend/src/pages/ReleaseGatePage.tsx', 'AI Reasoning'):
        'shown only in LLM mode (isLLMAvailable)',
    ('frontend/src/pages/RunDetailPage.tsx', 'Ask AI about this run'):
        'opens Ask AI, the model-only chat',
    ('frontend/src/pages/settings/AgentActivityPage.tsx', 'Every run by a governed AI agent — like the Investigator — lands here with its trigger, mode, token/cost spend, and the actions it proposed or took. Trigger an investigation from the Deep Investigation page, or enable auto-triggers under Settings → AI Agents.'):
        'governed agents such as the Investigator are model-only',
    ('frontend/src/pages/settings/AIAgentsPage.tsx', 'AI Agents'):
        "the AI Agents settings page's own name",
    ('frontend/src/pages/settings/AIAgentsPage.tsx', 'AI agents'):
        "the same page's tab bar label (enterprise roles E01): it names the page",
    ('frontend/src/pages/settings/AIConfigPage.tsx', 'LLM (AI Agent)'):
        'the LLM mode option, which is a model',
    ('frontend/src/pages/settings/AIConfigPage.tsx',
     'Machine Learning and Rules-Based change how failures are analysed and turn off Ask AI. '
     'Buttons that write with a model, such as AI Create Plan and AI Generate Test Cases, still use '
     'the configured model. To keep those on a local model, turn on offline mode.'):
        'D-58: names Ask AI, AI Create Plan and AI Generate Test Cases by their labels; each runs only on a model',
    ('frontend/src/pages/settings/AIConfigPage.tsx', 'Could not load AI configuration'):
        "the AI settings page's own name",
    ('frontend/src/pages/settings/AIConfigPage.tsx', 'AI configuration saved'):
        "the AI settings page's own name",
    ('frontend/src/pages/settings/AIConfigPage.tsx', 'Failed to save AI configuration: ${detail}'):
        "the AI settings page's own name",
    ('frontend/src/pages/settings/AIConfigPage.tsx', 'Failed to save AI configuration'):
        "the AI settings page's own name",
    ('frontend/src/pages/settings/AIConfigPage.tsx', 'AI Configuration'):
        "the AI settings page's own name",
    ('frontend/src/pages/settings/AIConfigPage.tsx', 'LLM provider, model selection, and AI pipeline settings'):
        "the AI settings page's own subtitle",
    ('frontend/src/pages/settings/AIConfigPage.tsx', 'Choose how test failures are classified and summarized. Non-LLM modes work without any external AI service.'):
        'sets the model modes apart from the model-free ones',
    ('frontend/src/pages/settings/AIConfigPage.tsx', 'human labels needed). Until your team confirms or corrects more verdicts, ML mode largely reproduces the LLM&apos;s behavior rather than learning from your corrections. Label composition is tracked per model on the AI Evaluation dashboard.'):
        "names the AI Evaluation dashboard, a settings page; the verdicts themselves are no longer called AI",
    ('frontend/src/pages/settings/AIEvalDashboardPage.tsx', 'AI Evaluation Dashboard'):
        "the AI evaluation settings page's own name",
    ('frontend/src/pages/settings/AIEvalDashboardPage.tsx', 'Measure AI output quality: precision, recall, agreement, and drift over time.'):
        "the AI evaluation page's own subtitle; the page exists to grade the model's verdicts",
    ('frontend/src/pages/settings/AIEvalDashboardPage.tsx', 'AI evaluation'):
        "the AI evaluation settings page's own name",
    ('frontend/src/pages/settings/AIEvalDashboardPage.tsx', 'Human-AI Agreement (30d)'):
        "a panel of the AI evaluation page, which exists to grade the model's verdicts",
    ('frontend/src/pages/settings/ProjectDataPage.tsx', 'Runs the test-runs delete and then also wipes the project’s catalog, RAG-authored data, releases, policies, and baselines. The project, its members, API keys, and AI/SSO config survive — everything else is reset.'):
        'names the AI and SSO settings, which the reset keeps',
    ('frontend/src/pages/settings/ProjectDataPage.tsx', 'AI configuration, SSO configuration'):
        'names the stored AI settings',
    ('frontend/src/pages/settings/SeedDataPage.tsx', 'These controls are only available in the dev environment. Seed data includes demo users, projects, test runs, AI analysis, defects, and coverage snapshots.'):
        'dev-only page',
    ('frontend/src/pages/SettingsPage.tsx', 'Your account, the project, its integrations and the AI'):
        'names the AI settings area',
    ('frontend/src/pages/test-management/AIGenerateModal.tsx', 'Failed to start AI generation'):
        'test-case generation runs only on a language model',
    ('frontend/src/pages/test-management/AIGenerateModal.tsx', 'AI Generate Test Cases'):
        'test-case generation runs only on a language model',
    ('frontend/src/pages/test-management/AIGenerateModal.tsx', 'Describe a requirement to cover, a module or code path to exercise, or a defect to write regression cases for. The AI will generate test cases and save them as drafts in your review queue.'):
        'test-case generation runs only on a language model',
    ('frontend/src/pages/test-management/ApprovalsTab.tsx', 'AI review failed'):
        'the test-case quality review runs only on a language model',
    ('frontend/src/pages/test-management/ApprovalsTab.tsx', 'AI review complete'):
        'the test-case quality review runs only on a language model',
    ('frontend/src/pages/test-management/ApprovalsTab.tsx', 'The AI review completed, but the review queue could not be refreshed. The completed control remains disabled locally.'):
        'the test-case quality review runs only on a language model',
    ('frontend/src/pages/test-management/ApprovalsTab.tsx', 'AI Score:'):
        'the test-case quality review runs only on a language model',
    ('frontend/src/pages/test-management/ApprovalsTab.tsx', 'AI reviewed'):
        'the test-case quality review runs only on a language model',
    ('frontend/src/pages/test-management/ApprovalsTab.tsx', 'AI Review'):
        'the test-case quality review runs only on a language model',
    ('frontend/src/pages/test-management/CaseHistoryPanel.tsx', 'AI'):
        'source chip of a case a language model generated',
    ('frontend/src/pages/test-management/KnowledgeGenerationTab.tsx', 'Settings &gt; AI Configuration'):
        'names the AI settings page',
    ('frontend/src/pages/test-management/StrategyTab.tsx', 'Generate Test Strategy with AI'):
        'strategy generation runs only on a language model',
    ('frontend/src/pages/test-management/StrategyTab.tsx', 'Generate a comprehensive AI-powered test strategy for your project'):
        'strategy generation runs only on a language model',
    ('frontend/src/pages/test-management/StrategyTab.tsx', 'AI Generated'):
        'strategy generation runs only on a language model',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI Review'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI review complete'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI review failed'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI Score:'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'Run AI analysis to score this test case and get improvement suggestions.'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'Run AI Review'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'Choose a project to run an AI review.'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI review needs the Tester role or above.'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI Generate'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI generated'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI is building the test plan…'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI built the test plan.'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
    ('frontend/src/pages/TestManagementPage.tsx', 'AI Create Plan'):
        'generation, review and plan creation run only on a language model (row 17 keeps "AI Create Plan")',
}


def _ai_word_texts(code: str) -> list[tuple[int, str]]:
    """``(offset, text)`` of every string literal and JSX text in comment-stripped code that holds
    the word "AI". The text is whitespace-collapsed so an entry need not copy line breaks."""
    hits: list[tuple[int, str]] = []
    spans: list[tuple[int, int]] = []
    for m in _NPM_STRING_RE.finditer(code):
        spans.append((m.start(), m.end()))
        body = m.group(0)[1:-1]
        word = _AI_WORD_RE.search(body)
        if word:
            hits.append((m.start() + 1 + word.start(), " ".join(body.split())))
    starts = [s for s, _ in spans]

    def _in_literal(offset: int) -> bool:
        i = bisect.bisect_right(starts, offset) - 1
        return i >= 0 and spans[i][0] < offset < spans[i][1]

    # JSX text: between `>` / `}` and `<` / `{`. A stretch of CODE between two braces can match too;
    # it counts only when an "AI" in it is outside every string literal (else the literal reported it).
    for m in _AI_WORD_JSX_TEXT_RE.finditer(code):
        body = m.group(1)
        outside = [w for w in _AI_WORD_RE.finditer(body) if not _in_literal(m.start(1) + w.start())]
        if outside:
            hits.append((m.start(1) + outside[0].start(), " ".join(body.split())))
    hits.sort()
    return hits


def _frontend_ai_word_allowlisted(
    root: Optional[Path] = None,
    allowed: Optional[dict[tuple[str, str], str]] = None,
) -> list[Violation]:
    """A hard-coded "AI" in user-visible frontend copy is on the reviewed allow-list (D-13)."""
    root = REPO_ROOT if root is None else root
    allowed = _AI_WORD_ALLOWED if allowed is None else allowed
    violations: list[Violation] = []
    used: set[tuple[str, str]] = set()
    by_file: dict[str, set[str]] = {}
    for rel, phrase in allowed:
        by_file.setdefault(rel, set()).add(phrase)
    for path in sorted(iter_files(root / _AI_WORD_ROOT, (".tsx",))):
        name = path.name
        rel = path.relative_to(root).as_posix()
        if ".test." in name or ".spec." in name or "__fixtures__" in rel or "/src/test/" in rel:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        code = _strip_ts_comments(text)
        phrases = by_file.get(rel, set())
        for offset, literal in _ai_word_texts(code):
            if literal in phrases:
                used.add((rel, literal))
                continue
            violations.append(Violation(
                path, code.count("\n", 0, offset) + 1,
                f'"AI" in UI copy: "{_truncate(literal, 80)}"',
            ))
    for rel, phrase in sorted(set(allowed) - used):
        violations.append(Violation(
            root / rel, 0,
            f'allow-list entry ({rel!r}, {phrase!r}) no longer matches any copy: delete it',
        ))
    return violations


_ALL_PROJECTS_LITERAL_RE = re.compile(
    # Look for "'all'" / '"all"' being assigned to a project_id-shaped
    # variable / param. Coarse but matches the failure mode: the
    # frontend-only 'all' project sentinel sent to the API as a UUID.
    r"project_?[Ii]d\s*[:=]\s*['\"]all['\"]"
)


def _frontend_all_projects_literal() -> list[Violation]:
    """``ALL_PROJECTS_ID = 'all'`` is a frontend-only sentinel. Sending
    the literal string ``'all'`` to the backend as a UUID returns 422
    (no project filter is applied). Convert to ``null`` before the
    API call."""
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src"
    for path in iter_files(root, (".ts", ".tsx")):
        for ln, _ in grep_lines(path, _ALL_PROJECTS_LITERAL_RE):
            violations.append(Violation(
                path, ln,
                "literal 'all' assigned to project_id — backend wants null",
            ))
    return violations


_UNBUILT_STUB_RE = re.compile(r"phase[ _-]?2|coming soon|next iteration", re.IGNORECASE)


def _frontend_no_unbuilt_stubs() -> list[Violation]:
    """UX redesign P2: anything not built is not rendered. 87 lines of the
    frontend once promised a "Phase 2" / "coming soon" / "next iteration"
    feature: toast-only buttons, stub menu items, and the comments that kept
    them company. They were all removed; this keeps the count at zero, in
    comments too (a stub's comment is how the next one gets copied in).
    Test files are exempt: a test may assert the phrase is absent."""
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src"
    for path in iter_files(root, (".ts", ".tsx")):
        if ".test." in path.name:
            continue
        for ln, text in grep_lines(path, _UNBUILT_STUB_RE):
            violations.append(Violation(path, ln, f"unbuilt-feature stub: {text.strip()[:80]}"))
    return violations


_PAGE_H1_RE = re.compile(r"<h1[\s>]")


def _frontend_page_header_only() -> list[Violation]:
    """UX redesign P6 (plan ratchet b): every routed page renders the template
    header (`PageHeader`: one compact title, the page's help topic, at most one
    primary and one secondary action, the rest in ⋯), never an `<h1>` of its
    own. P3-P5 moved 30-odd pages onto it; a hand-made `<h1>` is how a page
    drifts back to its own spacing, its own action row and no help link. The
    dev galleries under `pages/dev/` are exempt (not product pages), and so
    are tests (a test may render an `<h1>` fixture)."""
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src" / "pages"
    for path in iter_files(root, (".tsx",)):
        if ".test." in path.name or "dev" in path.relative_to(root).parts[:-1]:
            continue
        for ln, text in grep_lines(path, _PAGE_H1_RE):
            violations.append(Violation(path, ln, f"a page-made <h1>: {text.strip()[:80]}"))
    return violations


_NAV_ITEM_BUDGET = 14
_NAV_ITEMS_BLOCK_RE = re.compile(r"export const NAV_ITEMS[^=]*=\s*\[(.*?)\n\]", re.S)
_NAV_ITEM_ID_RE = re.compile(r"^\s*(?:\{\s*)?id:\s*'([^']+)'", re.M)


def _frontend_nav_item_budget() -> list[Violation]:
    """UX redesign P6 (plan ratchet c): the sidebar holds at most 14 items.
    P1 took it from 31 to 11 (13 for a QA lead or admin); every page that left
    it is a tab, a ⋯ item or under Admin. A 15th item is a decision the design
    spec has to make first, not a line someone adds."""
    path = REPO_ROOT / "frontend" / "src" / "components" / "layout" / "navConfig.ts"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return [Violation(path, 0, "navConfig.ts is missing: the guard cannot have looked")]
    block = _NAV_ITEMS_BLOCK_RE.search(text)
    if not block:
        return [Violation(path, 0, "no `export const NAV_ITEMS = [ … ]` block: the guard cannot have looked")]
    ids = _NAV_ITEM_ID_RE.findall(block.group(1))
    if not ids:
        return [Violation(path, 0, "NAV_ITEMS has no `id:` entries the guard can read: it cannot have looked")]
    if len(ids) > _NAV_ITEM_BUDGET:
        return [Violation(path, 0, f"{len(ids)} sidebar items (budget {_NAV_ITEM_BUDGET}): {', '.join(ids)}")]
    return []


_TABLIST_RE = re.compile(r"""role=\{?["']tablist["']""")
_TABS_PRIMITIVE = "frontend/src/components/ui/Tabs.tsx"


def _frontend_tabs_primitive_only() -> list[Violation]:
    """UX redesign P6 (plan ratchet d): a tab bar is the `Tabs` primitive
    (`components/ui/Tabs.tsx`: one look, keyboard behaviour, `?tab=` through
    `useTabParam`), never a hand-rolled `role="tablist"`. There were 19 when
    the redesign began. Tests are exempt."""
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src"
    for path in iter_files(root, (".tsx",)):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if ".test." in path.name or rel == _TABS_PRIMITIVE:
            continue
        for ln, text in grep_lines(path, _TABLIST_RE):
            violations.append(Violation(path, ln, f"a hand-rolled tablist: {text.strip()[:80]}"))
    return violations


# ── W29a UI standard (UIX-03, UIX-04a, UIX-07, UIX-08, UIX-11) ───────────────
#
# Four COUNT ratchets and two absolute rules over the frontend's non-test
# .ts / .tsx sources.
#
# A count ratchet counts its matches per FILE and fails a file whose count rose
# above its baseline (a file absent from the baseline has 0); counts that fell
# are printed as one note line and never fail. Its baseline is
# scripts/quality-gate-baselines/<name, "." -> "__">.counts.json =
# {"_comment": ..., "counts": {"frontend/src/...": n}} (sorted keys, LF, only
# files with n > 0), rewritten by `--update-baseline --only <guard>`. Not a
# fingerprint file on purpose: the gate keys a fingerprint on the matched LINE,
# so every edit of a line that keeps an old size or hue would re-report it as
# new (contract W29a §0.22). Editing a line never trips a count; adding a match
# does.

_UI_PAGES_COMPONENTS = ("frontend/src/pages", "frontend/src/components")
_UI_ALL_SRC = ("frontend/src",)
_UI_CHART_KIT = "frontend/src/components/charts/"
_COUNTS_SUFFIX = ".counts.json"


def _ui_is_test_source(rel: str) -> bool:
    """Tests, specs, mocks and the vitest support folder are not product code."""
    name = rel.rsplit("/", 1)[-1]
    return (
        ".test." in name or ".spec." in name
        or rel.startswith("frontend/src/test/")
        or "/__tests__/" in rel or "/__mocks__/" in rel
    )


def _ui_sources(roots: tuple[str, ...]) -> list[tuple[str, Path]]:
    """``(relpath, path)`` of every non-test .ts / .tsx under ``roots``, sorted."""
    found: dict[str, Path] = {}
    for root in roots:
        for path in iter_files(REPO_ROOT / root, (".ts", ".tsx")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if not _ui_is_test_source(rel):
                found[rel] = path
    return sorted(found.items())


def _ui_read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return ""


def _counts_baseline_path(name: str) -> Path:
    return BASELINE_DIR / f"{name.replace('.', '__')}{_COUNTS_SUFFIX}"


def _load_counts(name: str) -> dict[str, int]:
    path = _counts_baseline_path(name)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    counts = data.get("counts", {}) if isinstance(data, dict) else {}
    return {str(rel): int(n) for rel, n in counts.items()}


def _save_counts(name: str, counts: dict[str, int], comment: str) -> None:
    body = {"_comment": comment, "counts": {rel: n for rel, n in sorted(counts.items()) if n > 0}}
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    # newline="": byte-identical on Windows and Linux (.gitattributes pins LF).
    with _counts_baseline_path(name).open("w", encoding="utf-8", newline="") as fh:
        fh.write(json.dumps(body, indent=2, sort_keys=True) + chr(10))


@dataclass(frozen=True)
class _CountRatchet:
    name: str
    what: str      # "<n> <what> (baseline <b>)"
    fix: str
    comment: str   # the JSON file's _comment
    count: Callable[[], dict[str, int]]


def _count_ratchet_check(spec: _CountRatchet) -> list[Violation]:
    counts = spec.count()
    baseline = _load_counts(spec.name)
    violations = [
        Violation(REPO_ROOT / rel, 0, f"{n} {spec.what} (baseline {baseline.get(rel, 0)}) — {spec.fix}")
        for rel, n in sorted(counts.items())
        if n > baseline.get(rel, 0)
    ]
    fell = {rel: b - counts.get(rel, 0) for rel, b in baseline.items() if counts.get(rel, 0) < b}
    if fell:
        print(f"    {DIM}note: {spec.name}: {sum(fell.values())} fewer in {len(fell)} "
              f"file{'s' if len(fell) != 1 else ''} than the baseline — lower it with "
              f"`python scripts/quality_gate.py --only {spec.name} --update-baseline`{RESET}")
    return violations


def _count_ratchet_update(spec: _CountRatchet) -> None:
    _save_counts(spec.name, spec.count(), spec.comment)


# frontend.type-scale (UIX-04a): an arbitrary Tailwind size, and a numeric
# inline fontSize outside the chart kit (whose fonts are W29b's UIX-05).
_TYPE_SCALE_CLASS_RE = re.compile(r"(?<![\w-])text-\[\d+(?:\.\d+)?(?:px|rem|em)\]")
# The inline form counts ONE per `fontSize` whose value holds a numeric literal
# outside a `var(...)` read: a style property up to the first `,` `}` or newline
# (`fontSize: 12`, `'9px'`, `'1.4em'`, and since W40 an expression such as
# `compact ? 9.5 : 10` or `base * 1.2`) or a JSX / SVG attribute (`fontSize="9.5"`,
# `fontSize={12}`, `fontSize={dense ? 10 : 11}`) — the two forms W29d's T3 found
# blind (W29d F-5 = W29e F-10). A literal glued to a word, `.`, `$` or `-` is not a
# size (`CHART_FONT.h2`, `var(--text-2xs)`; a bare `'.875rem'` is); the types
# `fontSize?: number` / `fontSize: number`, `fontSize: CHART_FONT.tick` and
# `fontSize: 'var(--text-…)'` stay uncounted.
# Two linear passes, never one regex with a `(var(…)|char)*` alternation (CodeQL
# flagged that as exponential backtracking on repeated `var()`): every `var(…)`
# read is blanked to `var()` first, then the plain regex counts.
_TYPE_SCALE_VAR_READ_RE = re.compile(r"var\([^)\n]*\)")
_TYPE_SCALE_INLINE_RE = re.compile(
    r"""fontSize\s*(?:"""
    r""":[^,}\n]*?"""                                       # a style property
    r"""|=\s*(?:"[^"\n]*?|'[^'\n]*?|\{[^}\n]*?)"""          # a JSX / SVG attribute "…" '…' {…}
    r""")(?<![\w.$-])\.?\d"""
)


def _type_scale_inline_count(text: str) -> int:
    """The numeric inline font sizes of ``text`` (one per `fontSize`), `var(…)` reads skipped whole."""
    return len(_TYPE_SCALE_INLINE_RE.findall(_TYPE_SCALE_VAR_READ_RE.sub("var()", text)))


def _type_scale_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for rel, path in _ui_sources(_UI_PAGES_COMPONENTS):
        text = _ui_read(path)
        n = len(_TYPE_SCALE_CLASS_RE.findall(text))
        if not rel.startswith(_UI_CHART_KIT):
            n += _type_scale_inline_count(text)
        if n:
            counts[rel] = n
    return counts


# frontend.status-text-on-tint (UIX-03): one LINE that paints a status hue as
# text on that same status's tint (21 of the 36 theme x status pairs miss 4.5:1);
# the text belongs on --status-<s>-ink.
_STATUS_TEXT_RE = re.compile(r"text-\[var\(--status-([a-z]+)\)\]")
_STATUS_TINT_RE = re.compile(r"bg-\[var\(--status-([a-z]+)-bg")


def _status_text_on_tint_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for rel, path in _ui_sources(_UI_PAGES_COMPONENTS):
        n = 0
        for line in _ui_read(path).splitlines():
            hues = set(_STATUS_TEXT_RE.findall(line))
            if hues and hues & set(_STATUS_TINT_RE.findall(line)):
                n += 1
        if n:
            counts[rel] = n
    return counts


# frontend.status-hue-semantics (UIX-07): a direct read of the failed / broken
# RESULT hues. A UI meaning (danger, warning) goes through --ui-*, a result view
# through RESULT_STATUS_TOKEN / DECISION_TOKEN (the vocabulary files).
_STATUS_HUE_RE = re.compile(r"var\(--status-(?:failed|broken)\)")
_STATUS_HUE_OWNERS = frozenset({
    "frontend/src/components/ui/statusVocabulary.ts",
    "frontend/src/components/ui/severity.ts",
})


def _status_hue_semantics_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for rel, path in _ui_sources(_UI_ALL_SRC):
        if rel.startswith(_UI_CHART_KIT) or rel in _STATUS_HUE_OWNERS:
            continue
        n = len(_STATUS_HUE_RE.findall(_ui_read(path)))
        if n:
            counts[rel] = n
    return counts


# frontend.adhoc-spinners (UIX-11): a hand-made `animate-spin` outside the
# primitives in components/ui (LoadingSpinner and friends).
_ADHOC_SPIN_RE = re.compile(r"(?<![\w-])animate-spin(?![\w-])")
_UI_PRIMITIVES = "frontend/src/components/ui/"


def _adhoc_spinner_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for rel, path in _ui_sources(_UI_PAGES_COMPONENTS):
        if rel.startswith(_UI_PRIMITIVES):
            continue
        n = len(_ADHOC_SPIN_RE.findall(_ui_read(path)))
        if n:
            counts[rel] = n
    return counts


_COUNTS_COMMENT = (
    "Per-file count ratchet ({guard}, W29a {story}): a file's count may not rise; a file "
    "absent here has 0. Generated on main's tree before the W29a sweeps; lower it with "
    "`python scripts/quality_gate.py --only {guard} --update-baseline` (reviewed in the PR)."
)

_TYPE_SCALE = _CountRatchet(
    name="frontend.type-scale",
    what="arbitrary font sizes (text-[Npx] / numeric inline fontSize)",
    fix="use the type scale: text-2xs (11) / text-xs (12) / text-sm (13) / text-base (14) / text-md (16) …",
    comment=_COUNTS_COMMENT.format(guard="frontend.type-scale", story="UIX-04a"),
    count=_type_scale_counts,
)
_STATUS_TEXT_ON_TINT = _CountRatchet(
    name="frontend.status-text-on-tint",
    what="lines with status text on its own tint",
    fix="paint the text with var(--status-<s>-ink) (>= 4.68:1 on its tint in every theme), or use StatusBadge",
    comment=_COUNTS_COMMENT.format(guard="frontend.status-text-on-tint", story="UIX-03"),
    count=_status_text_on_tint_counts,
)
_STATUS_HUE_SEMANTICS = _CountRatchet(
    name="frontend.status-hue-semantics",
    what="direct var(--status-failed|broken) reads",
    fix="a UI meaning reads --ui-danger / --ui-warning; a result view reads RESULT_STATUS_TOKEN / DECISION_TOKEN "
        "(components/ui/statusVocabulary)",
    comment=_COUNTS_COMMENT.format(guard="frontend.status-hue-semantics", story="UIX-07"),
    count=_status_hue_semantics_counts,
)
_ADHOC_SPINNERS = _CountRatchet(
    name="frontend.adhoc-spinners",
    what="ad-hoc animate-spin spinners",
    fix="use LoadingSpinner (components/ui/LoadingSpinner) or a skeleton",
    comment=_COUNTS_COMMENT.format(guard="frontend.adhoc-spinners", story="UIX-11"),
    count=_adhoc_spinner_counts,
)


# ── JSX opening-tag reader (frontend.button-primitives) ──────────────────────
#
# A tag's attributes may span lines and hold expressions with `>` (arrows),
# braces, strings and template literals; the reader skips every one of them, so
# the tag ends at the `>` that really closes it. Comments are blanked first
# (_npm_blank_comments: tempered, newlines kept).

def _js_skip_string(code: str, i: int) -> int:
    """``code[i]`` is ' or ": the index past its closing quote (a newline ends
    an unterminated one, so damage stays on its line)."""
    quote, i, n = code[i], i + 1, len(code)
    while i < n:
        c = code[i]
        if c == "\\":
            i += 2
            continue
        if c == quote or c == "\n":
            return i + 1
        i += 1
    return n


def _js_skip_template(code: str, i: int) -> int:
    """``code[i]`` is a backtick: the index past the closing one (``${…}`` read
    as expressions)."""
    i, n = i + 1, len(code)
    while i < n:
        c = code[i]
        if c == "\\":
            i += 2
            continue
        if c == "`":
            return i + 1
        if c == "$" and code.startswith("${", i):
            i = _js_skip_expression(code, i + 2)
            continue
        i += 1
    return n


def _js_skip_expression(code: str, i: int) -> int:
    """From just inside a ``{``: the index past its matching ``}``."""
    depth, n = 0, len(code)
    while i < n:
        c = code[i]
        if c in "\"'":
            i = _js_skip_string(code, i)
            continue
        if c == "`":
            i = _js_skip_template(code, i)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            if depth == 0:
                return i + 1
            depth -= 1
        i += 1
    return n


def _jsx_open_tag(code: str, start: int) -> str:
    """The opening tag that starts at ``code[start] == '<'``, up to and
    including its closing ``>``."""
    i, n = start + 1, len(code)
    while i < n:
        c = code[i]
        if c in "\"'":
            close = code.find(c, i + 1)
            i = n if close < 0 else close + 1
            continue
        if c == "{":
            i = _js_skip_expression(code, i + 1)
            continue
        if c == ">":
            return code[start:i + 1]
        i += 1
    return code[start:]


# frontend.button-primitives (UIX-08): every primary-coloured button is
# .btn-primary (a destructive one .btn-danger). ABSOLUTE: no baseline file.
_BUTTON_TAG_RE = re.compile(r"<(?:button|a|Link)(?=[\s>/])")
_BUTTON_FILL_RULES: tuple[tuple[re.Pattern[str], Optional[re.Pattern[str]], str], ...] = (
    (re.compile(r"(?<![\w-])bg-\[var\(--color-btn-primary-bg\)\]"), None,
     "an ad-hoc primary fill (bg-[var(--color-btn-primary-bg)])"),
    (re.compile(r"(?<![\w-])bg-\[var\(--color-accent\)\](?!/)"),
     re.compile(r"(?<![\w-])text-white(?![\w/-])"),
     "an accent fill with text-white"),
    (re.compile(r"(?<![\w-])bg-\[var\(--(?:status|ui)-[a-z]+-bg\)\]"),
     re.compile(r"(?<![\w-])text-white(?![\w/-])"),
     "white text on a status / ui tint"),
    (re.compile(r"""\bbackground(?:Color)?\s*:\s*['"`]var\(--color-(?:btn-primary-bg|accent)\)['"`]"""),
     re.compile(r"""(?<![\w-])color\s*:\s*['"`](?:white|#fff(?:fff)?)['"`]""", re.IGNORECASE),
     "a primary fill in a style object with white text"),
)
_BUTTON_EXEMPT_RE = re.compile(r"""\srole=(?:"switch"|'switch'|\{\s*['"]switch['"]\s*\})|\sdata-toggle-track(?=[\s=/>])""")


def _button_primitive_sites(text: str) -> list[tuple[int, str]]:
    """``(offset, reason)`` of every non-primitive primary-coloured button tag."""
    code = _npm_blank_comments(text)
    sites: list[tuple[int, str]] = []
    for m in _BUTTON_TAG_RE.finditer(code):
        tag = _jsx_open_tag(code, m.start())
        if _BUTTON_EXEMPT_RE.search(tag):
            continue
        for fill, partner, reason in _BUTTON_FILL_RULES:
            if fill.search(tag) and (partner is None or partner.search(tag)):
                sites.append((m.start(), reason))
                break
    return sites


def _frontend_button_primitives() -> list[Violation]:
    """UIX-08: one button shape and one primary blue. A <button>, <a> or <Link>
    painted with the primary fill, the accent fill + text-white, a status / ui
    tint + text-white, or a style object of either fill with white text is the
    .btn-primary / .btn-danger primitive's job. Toggle tracks (role="switch",
    data-toggle-track) are not buttons for this rule; a <span> / <div>
    decoration (a count bubble, a checkbox, an avatar) is not read."""
    violations: list[Violation] = []
    for rel, path in _ui_sources(_UI_PAGES_COMPONENTS):
        if not rel.endswith(".tsx"):
            continue
        text = _ui_read(path)
        for offset, reason in _button_primitive_sites(text):
            violations.append(Violation(
                path, text.count("\n", 0, offset) + 1,
                f"{reason} on a button — use .btn-primary (.btn-sm for a 12 px button) or .btn-danger",
            ))
    return violations


# frontend.load-error-wording (UIX-11): one phrasing for a failed read,
# "Could not load {thing}." ABSOLUTE: no baseline file. Comments are blanked by
# a string-aware scanner (a `//` inside a string is not a comment; a `{/*` is
# never matched lazily across real code, the W27 finding at _NPM_JSX_COMMENT_RE).
_LOAD_ERROR_RE = re.compile(r"Failed to load")
_WENT_WRONG_RE = re.compile(r"Something went wrong")
_WENT_WRONG_OWNERS = frozenset({
    "frontend/src/components/ErrorBoundary.tsx",          # the crash screen
    "frontend/src/App.tsx",                                # the app's chunk error
    "frontend/src/utils/mfaErrors.ts",                     # MFA's retry line
    "frontend/src/components/charts/ChartExportMenu.tsx",  # an export failure
})


def _ts_blank_comments(text: str) -> str:
    """Every // and /* */ comment outside a string → spaces (newlines kept)."""
    out = list(text)
    i, n = 0, len(text)

    def _blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if c == "/" and text.startswith("//", i):
            end = text.find("\n", i)
            end = n if end < 0 else end
            _blank(i, end)
            i = end
            continue
        if c == "/" and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            _blank(i, end)
            i = end
            continue
        if c in "\"'":
            i = _js_skip_string(text, i)
            continue
        if c == "`":
            i = _js_skip_template(text, i)
            continue
        i += 1
    return "".join(out)


def _frontend_load_error_wording() -> list[Violation]:
    """UIX-11: a failed read says "Could not load {thing}." (the shared
    describers' wording: chartMessages, loadError). "Failed to load" is never
    rendered; "Something went wrong" is the crash screen's, the chunk error's,
    MFA's retry line's and the export failure's only. Comments are exempt."""
    violations: list[Violation] = []
    for rel, path in _ui_sources(_UI_ALL_SRC):
        code = _ts_blank_comments(_ui_read(path))
        for lineno, line in enumerate(code.splitlines(), start=1):
            if _LOAD_ERROR_RE.search(line):
                violations.append(Violation(
                    path, lineno, '"Failed to load …" — say "Could not load {thing}."'))
            if rel not in _WENT_WRONG_OWNERS and _WENT_WRONG_RE.search(line):
                violations.append(Violation(
                    path, lineno,
                    '"Something went wrong" is the crash screen\'s — a failed read says "Could not load {thing}."'))
    return violations


# ── W29b UI standard (UIX-06, UIX-09): two more COUNT ratchets ───────────────
#
# Same helper, same JSON shape as W29a's four (_CountRatchet above); comments
# are blanked first (_ts_blank_comments: a commented-out tag or class is not a
# surface). Baselines generated on the A0 tree, before the W29b page sweeps.

# frontend.table-headers (UIX-06): a <th> that styles itself. The table look is
# the .th class applied by Th / ThSort (components/ui/Table); a <Th> / <ThSort>
# never counts (the match is case-sensitive and `<thead` is not `<th`). The tag
# is read whole (_jsx_open_tag), so a multi-line tag counts once.
_TABLE_TH_TAG_RE = re.compile(r"<th(?=[\s>/])")
_TABLE_TH_STYLED_RE = re.compile(r"\s(?:className|style)\s*=")


def _table_header_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for rel, path in _ui_sources(_UI_PAGES_COMPONENTS):
        if rel.startswith(_UI_PRIMITIVES):
            continue
        code = _ts_blank_comments(_ui_read(path))
        n = sum(
            1 for m in _TABLE_TH_TAG_RE.finditer(code)
            if _TABLE_TH_STYLED_RE.search(_jsx_open_tag(code, m.start()))
        )
        if n:
            counts[rel] = n
    return counts


# frontend.adhoc-card-surfaces (UIX-09): a hand-made panel or tile surface —
# the card colour written as a class or a style value. A Panel, the .card class
# and MetricCard never count (they own the surface). The shared primitives, the
# shell and the chart kit (popovers, the layout, the chart frame) are surfaces
# by design and are not read.
_CARD_SURFACE_CLASS_RE = re.compile(r"(?<![\w-])bg-\[var\(--color-bg-card\)\]")
_CARD_SURFACE_STYLE_RE = re.compile(r"""\bbackground(?:Color)?\s*:\s*['"`]var\(--color-bg-card\)['"`]""")
_CARD_SURFACE_SKIP = (_UI_PRIMITIVES, "frontend/src/components/layout/", _UI_CHART_KIT)


def _adhoc_card_surface_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for rel, path in _ui_sources(_UI_PAGES_COMPONENTS):
        if rel.startswith(_CARD_SURFACE_SKIP):
            continue
        code = _ts_blank_comments(_ui_read(path))
        n = len(_CARD_SURFACE_CLASS_RE.findall(code)) + len(_CARD_SURFACE_STYLE_RE.findall(code))
        if n:
            counts[rel] = n
    return counts


_COUNTS_COMMENT_W29B = (
    "Per-file count ratchet ({guard}, W29b {story}): a file's count may not rise; a file "
    "absent here has 0. Generated on the A0 tree before the W29b sweeps; lower it with "
    "`python scripts/quality_gate.py --only {guard} --update-baseline` (reviewed in the PR)."
)

_TABLE_HEADERS = _CountRatchet(
    name="frontend.table-headers",
    what="hand-styled table headers (<th className= / style=)",
    fix="use Th / ThSort (+ Table, Td, Tr) from components/ui/Table: the .th look, `numeric` for a number column",
    comment=_COUNTS_COMMENT_W29B.format(guard="frontend.table-headers", story="UIX-06"),
    count=_table_header_counts,
)
_ADHOC_CARD_SURFACES = _CountRatchet(
    name="frontend.adhoc-card-surfaces",
    what="hand-made card surfaces (bg-[var(--color-bg-card)] / background: 'var(--color-bg-card)')",
    fix="use Panel / PanelHeader (components/ui/PanelHeader), the .card class, or MetricCard for a stat tile",
    comment=_COUNTS_COMMENT_W29B.format(guard="frontend.adhoc-card-surfaces", story="UIX-09"),
    count=_adhoc_card_surface_counts,
)


_AXIOS_CREATE_RE = re.compile(r"\baxios\.create\s*\(")
_AXIOS_OWNER = "frontend/src/services/api.ts"


_REFRESH_LITERAL_RE = re.compile(r"refreshInterval:\s*([0-9_]+)")


def _frontend_refresh_intervals_from_config() -> list[Violation]:
    """SWR poll cadences must come from config/refreshIntervals.ts.

    That file states "All hooks should import from here — never hardcode
    intervals" and defines four tiers. Nothing enforced it, and the drift ran
    2:1 against the rule: 10 hooks hardcoded 30 literals while 5 imported the
    tiers. Two hooks polled at 2s and 3s — faster than REALTIME (5s), which the
    config assigns to "live execution dashboards, agent pipelines", i.e. exactly
    those hooks.

    A scattered literal is not just style: poll cadence is server load, and
    nobody can see the total request rate when it is spread across ten files.

    ``refreshInterval: 0`` is allowed — that is SWR's "polling disabled", not a
    cadence. The SWR 2 function form is allowed too (see useFixer), since a
    dynamic interval cannot be a constant.
    """
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src" / "hooks"
    if not root.exists():
        return violations
    for path in iter_files(root, (".ts", ".tsx")):
        if path.name.endswith((".test.ts", ".test.tsx")):
            continue
        for ln, line in grep_lines(path, _REFRESH_LITERAL_RE):
            m = _REFRESH_LITERAL_RE.search(line)
            if not m:
                continue
            if int(m.group(1).replace("_", "")) == 0:
                continue
            violations.append(Violation(
                path, ln,
                f"hardcoded refreshInterval {m.group(1)} — import a tier from "
                f"@/config/refreshIntervals so the app's total poll rate is "
                f"visible in one place",
            ))
    return violations


_SDK_SYMBOLS_GENERATOR = Path(__file__).resolve().parent / "gen_sdk_symbols.py"


def _frontend_sdk_symbols_fresh() -> list[Violation]:
    """The /live SDK snippets' symbol list matches client/go and client/js.

    ``frontend/src/components/live/sdkSnippets.test.ts`` checks every Go and
    JavaScript identifier the "Connect a test runner" panel shows against
    ``sdkSymbols.json``. That file is generated (the frontend image builds from
    ``frontend/`` alone, so the test cannot read ``client/``). If an SDK renames
    or drops a function and nobody regenerates the JSON, the test keeps passing
    against the old names and the panel goes back to showing calls that do not
    compile, which is how ``RunWithReporter`` and ``createSession`` shipped.
    The comparison is on parsed JSON, so a formatter rewrapping the file is not
    a violation."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("gen_sdk_symbols", _SDK_SYMBOLS_GENERATOR)
    if spec is None or spec.loader is None:
        return [Violation(_SDK_SYMBOLS_GENERATOR, 0, "cannot load scripts/gen_sdk_symbols.py")]
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    target = REPO_ROOT / gen.SYMBOLS_REL
    return [Violation(target, 0, problem) for problem in gen.stale_problems(REPO_ROOT)]


# Settings consumed by a property/validator *inside* config.py itself, so they
# legitimately have no reference elsewhere.
_SETTINGS_INTERNAL_ONLY = {"CORS_ORIGINS_RAW"}
_SETTINGS_FIELD_RE = re.compile(r"(?m)^\s{4}([A-Z][A-Z0-9_]{2,}):\s")


def _backend_project_scope_guard_placement() -> list[Violation]:
    """An access check must not sit inside an ``if not project_id`` branch.

    This exact shape has now leaked tenant data three times — digests (F-033),
    chat (F-040), and six more handlers found by the sweep after it (F-042)::

        if not project_id:
            accessible = await get_accessible_project_ids(db, current_user)
            if accessible is not None:
                return []
        return await service(db, project_id, ...)     # <- unguarded

    The guard fires only when there is nothing to guard. Supplying a
    ``project_id`` skips it entirely.

    Grepping for the guard cannot catch this, which is why it kept recurring:
    ``get_accessible_project_ids`` **is** imported and **is** called. The
    architectural authorization ratchet cannot catch it either — that one
    matches routers whose *path* declares ``{project_id}``, and here the id
    arrives as a query parameter. So the placement needs its own guard.

    Fix: call ``resolve_project_scope`` unconditionally. It 403s a non-admin
    naming a project they do not belong to and leaves ADMIN unrestricted.
    """
    violations: list[Violation] = []
    routers = REPO_ROOT / "backend" / "app" / "routers"
    if not routers.is_dir():
        return violations

    guards = ("get_accessible_project_ids", "resolve_project_scope")
    for path in sorted(routers.glob("*.py")):
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        for i, line in enumerate(lines):
            stripped = line.strip()
            if not re.match(r"if (not project_id|project_id is None)\s*:", stripped):
                continue
            indent = len(line) - len(line.lstrip())
            # Body of the branch: lines indented deeper, until it closes.
            body: list[str] = []
            for nxt in lines[i + 1 :]:
                if not nxt.strip():
                    body.append(nxt)
                    continue
                if (len(nxt) - len(nxt.lstrip())) <= indent:
                    break
                body.append(nxt)
            blob = chr(10).join(body)
            if not any(g in blob for g in guards):
                continue

            # A compensating check on the other path is fine: runs.py guards
            # the `if` branch by membership set and the `else` branch with
            # _require_accessible_project, so the leaking case *is* covered.
            # Look at the rest of the enclosing handler, excluding this branch.
            rest: list[str] = []
            for nxt in lines[i + 1 + len(body) :]:
                if nxt.startswith("@router.") or re.match(r"^(async )?def ", nxt):
                    break
                rest.append(nxt)
            if any(g in chr(10).join(rest) for g in (*guards, "_require_accessible_project")):
                continue

            violations.append(
                    Violation(
                        file=path,
                        line=i + 1,
                        message=(
                            "access check sits inside an `if not project_id` branch — "
                            "it cannot fire for the case that leaks. Call "
                            "resolve_project_scope unconditionally instead"
                        ),
                    )
                )
    return violations


#: Write routes in ``backend/app/routers`` that state no role, each with the
#: reason a role does not apply. ``(file, "*")`` covers every write route of a
#: file that is one of these kinds throughout. The list is reviewed like a
#: baseline: a new entry is a decision, and the guard reports an entry that no
#: longer matches a route, so it only shrinks when a route gains a role.
_ROLE_FREE_WRITE_ROUTES: dict[tuple[str, str], str] = {
    # Whole files: public sign-in, the caller's own account, machine credentials.
    ("auth.py", "*"): "sign-in, invitation, password and the caller's own account: no role applies",
    ("mfa.py", "*"): "the caller's own second factor",
    ("scim.py", "*"): "SCIM provisioning, authenticated by a SCIM bearer token, not a user role",
    ("stream.py", "*"): "streaming ingest, authenticated by a project API key",
    ("ingest.py", "*"): "report ingest, authenticated by a project API key",
    ("webhooks.py", "*"): "storage event webhook, authenticated by its shared secret",
    ("chat.py", "*"): "the caller's own chat sessions",
    ("digests.py", "*"): "the caller's own digest subscriptions",
    ("saved_views.py", "*"): "the caller's own saved views",
    # The caller's own things.
    ("notifications.py", "upsert_preference"): "the caller's own notification preferences",
    ("notifications.py", "update_preference"): "the caller's own notification preferences",
    ("notifications.py", "delete_preference"): "the caller's own notification preferences",
    ("notifications.py", "mark_read"): "the caller's own notification history",
    ("notifications.py", "mark_all_read"): "the caller's own notification history",
    ("notifications.py", "send_test"): "a test message to the caller's own channel",
    ("search.py", "clear_recent_searches"): "the caller's own recent searches",
    ("subject_erasure_requests.py", "file_my_erasure_request"): "the caller's own data-subject request",
    ("subject_erasure_requests.py", "withdraw_my_erasure_request"): "the caller's own data-subject request",
    ("subject_rights.py", "start_my_data_export"): "the caller's own data export",
    ("onboarding.py", "track_usage_event"): "a usage event about the caller",
    # Read-shaped POSTs: nothing is written but a ticket, a preview or an export of what the caller can read.
    ("agent_invoke.py", "issue_invocation_stream_ticket"): "a short-lived ticket to read an invocation's events",
    ("project_data_download.py", "issue_project_export_download_ticket"): "a download ticket for a job the caller can read",
    ("compliance_packs.py", "verify_compliance_pack"): "verifies a pack's signature; writes nothing",
    ("ownership.py", "preview_source_roots"): "a preview; writes nothing",
    ("release_attribution_rules.py", "preview_attribution_rule"): "a preview; writes nothing",
    ("workflows.py", "validate_workflow"): "validates a workflow; writes nothing",
    ("summary_report.py", "request_summary_report_export"): "an export of a report the caller can read",
    ("summary_report.py", "retry_summary_report_export"): "an export of a report the caller can read",
    ("run_intelligence.py", "refresh_intelligence"): "recomputes a run's cached analysis for a reader of the run",
    ("onboarding.py", "detect_progress"): "recomputes the checklist from stored data; sets nothing a reader chooses",
    # A role checked in the handler or its service, where it depends on the request.
    ("feedback.py", "submit_feedback"): "feedback_service applies the correction-role rule to what the body plants",
    ("feedback.py", "update_feedback"): "feedback_service applies the correction-role rule to what the body plants",
    ("my_failures.py", "reassign_assigned_failure"): "the my-failures service requires QA lead in the failure's project",
    ("my_failures.py", "update_failure_triage_status"): "the my-failures service checks the assignee or a QA lead",
    ("search.py", "trigger_reindex"): "the handler checks QA lead for a project and admin for the instance",
    ("reports.py", "revoke_share_link_endpoint"): "require_link_access: the link's creator, a project member or an admin",
    # Callbacks and machine endpoints that carry their own credential.
    ("feedback.py", "jira_resolution_webhook"): "Jira webhook, authenticated by its shared secret",
    ("github_app.py", "github_app_setup_callback"): "GitHub App setup redirect, checked by its state token",
    ("live.py", "ingest_live_event"): "live runner events, authenticated by an API key or webhook secret",
    ("observability.py", "receive_frontend_telemetry"): "browser telemetry; stores no user choice",
    ("sso.py", "saml_single_logout_post_binding"): "SAML single logout from the identity provider",
    ("sso.py", "saml_acs"): "SAML assertion consumer: sign-in, before any role exists",
    ("sso.py", "exchange_sso_code"): "SSO code exchange: sign-in, before any role exists",
}

#: ``require_permission(`` (enterprise roles E00) is a ``require_role`` guard whose floor comes from the
#: permission catalogue.
_ROLE_MARKERS = ("require_role(", "require_project_role(", "require_instance_admin(", "require_permission(")
#: A handler whose role depends on the body checks it with this helper.
_ROLE_BODY_MARKERS = ("holds_role_for_project_write(",)
_MUTATING_DECORATORS = {"post", "put", "patch", "delete"}


def _role_free_write_routes(routers: Path) -> list[tuple[Path, int, str, str, str]]:
    """``(path, line, file, function, method path)`` of every write route that states no role."""
    found: list[tuple[Path, int, str, str, str]] = []
    for path in sorted(routers.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        # Module-level names bound to a role dependency (``_lead = require_role(...)``),
        # and routers created with a role in their own ``dependencies=[...]``.
        role_aliases: set[str] = set()
        role_routers: set[str] = set()
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            seg = ast.get_source_segment(text, node.value) or ""
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if any(marker in seg for marker in _ROLE_MARKERS):
                if "APIRouter(" in seg:
                    role_routers |= names
                else:
                    role_aliases |= names
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr in _MUTATING_DECORATORS
                ):
                    continue
                owner = dec.func.value.id if isinstance(dec.func.value, ast.Name) else ""
                dec_src = ast.get_source_segment(text, dec) or ""
                defaults = [d for d in (*node.args.defaults, *node.args.kw_defaults) if d is not None]
                args_src = chr(10).join(ast.get_source_segment(text, d) or "" for d in defaults)
                body_src = chr(10).join(ast.get_source_segment(text, s) or "" for s in node.body)
                signature = dec_src + chr(10) + args_src
                if (
                    owner in role_routers
                    or any(marker in signature for marker in _ROLE_MARKERS)
                    or any(f"Depends({alias})" in signature for alias in role_aliases)
                    or any(marker in body_src for marker in _ROLE_BODY_MARKERS)
                ):
                    continue
                route = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else ""
                found.append((path, node.lineno, path.name, node.name, f"{dec.func.attr.upper()} {route}".strip()))
    return found


def _backend_write_routes_state_a_role(
    root: Optional[Path] = None,
    allowed: Optional[dict[tuple[str, str], str]] = None,
) -> list[Violation]:
    """Every write route states a role, or is on a reviewed list with its reason.

    The product-findings review of 2026-11-21 swept every ``@router.post``,
    ``put``, ``patch`` and ``delete`` in ``backend/app/routers`` and found
    write routes guarded by project membership alone: a VIEWER skipped the
    team's setup steps for everyone (``POST /onboarding/{project}/skip``) and
    planted training labels (``POST /projects/{project}/fix-outcomes``). Each
    was a route added without ``require_role``, and nothing made that fail.

    A route passes when its decorator or signature carries ``require_role(``,
    ``require_project_role(`` or ``require_instance_admin(`` (directly, through
    a module-level alias, or through its router's ``dependencies=[...]``), or
    when its body checks a request-dependent role with
    ``holds_role_for_project_write(``. Any other write route must be listed in
    ``_ROLE_FREE_WRITE_ROUTES`` with the reason no role applies (the caller's
    own data, a read-shaped POST, a machine credential, a sign-in step).

    The runtime twin is ``backend/tests/regression/test_write_routes_state_a_role.py``
    (user-session routes, from the real dependency trees). This one is static,
    covers every route including API-key and public ones, and keeps a reason
    next to each exemption.
    """
    base = root or REPO_ROOT
    allowed = _ROLE_FREE_WRITE_ROUTES if allowed is None else allowed
    routers = base / "backend" / "app" / "routers"
    if not routers.is_dir():
        return []
    violations: list[Violation] = []
    used: set[tuple[str, str]] = set()
    for path, line, file_name, func, method_path in _role_free_write_routes(routers):
        for key in ((file_name, func), (file_name, "*")):
            if key in allowed:
                used.add(key)
                break
        else:
            violations.append(
                Violation(
                    file=path,
                    line=line,
                    message=(
                        f"write route {method_path} ({func}) states no role: add "
                        "Depends(require_role(UserRole.X)), or list it in "
                        "_ROLE_FREE_WRITE_ROUTES with the reason no role applies"
                    ),
                )
            )
    guard_file = Path(__file__).resolve()
    for file_name, func in sorted(set(allowed) - used):
        violations.append(
            Violation(
                file=guard_file,
                line=0,
                message=(
                    f"_ROLE_FREE_WRITE_ROUTES lists {file_name}:{func}, which no longer "
                    "matches a role-free write route: delete the entry (the list only shrinks)"
                ),
            )
        )
    return violations


def _backend_cloud_providers_are_priced() -> list[Violation]:
    """Every cloud LLM provider must have entries in the price table.

    A provider with no price meters $0.00 per call. That is not a missing
    number in a report — it is an invisible understatement of the bill, and it
    is exactly the state the whole backend was in before ``llm_pricing.py``
    existed: ``llm_cost_budget`` had a per-project USD cap that could never
    trip because every call cost nothing.

    Self-hosted providers are exempt: $0.00 is the correct answer for them.
    """
    violations: list[Violation] = []
    config_path = REPO_ROOT / "backend" / "app" / "core" / "config.py"
    pricing_path = REPO_ROOT / "backend" / "app" / "services" / "llm_pricing.py"
    if not config_path.exists() or not pricing_path.exists():
        return violations

    config_src = config_path.read_text(encoding="utf-8", errors="ignore")
    pricing_src = pricing_path.read_text(encoding="utf-8", errors="ignore")

    match = re.search(r"LLM_PROVIDER:\s*Literal\[([^\]]+)\]", config_src)
    if not match:
        return violations
    declared = set(re.findall(r'"([^"]+)"', match.group(1)))

    self_hosted: set[str] = set()
    sh_match = re.search(
        r"SELF_HOSTED_PROVIDERS\s*=\s*frozenset\(\{([^}]*)\}\)", pricing_src
    )
    if sh_match:
        self_hosted = set(re.findall(r'"([^"]+)"', sh_match.group(1)))

    priced = set(re.findall(r'^\s*\("([a-z_]+)",\s*r"', pricing_src, flags=re.MULTILINE))

    line_no = config_src[: match.start()].count(chr(10)) + 1
    for provider in sorted(declared - self_hosted - priced):
        violations.append(
            Violation(
                file=config_path,
                line=line_no,
                message=(
                    f"LLM provider '{provider}' has no entry in llm_pricing.PRICE_TABLE — "
                    f"every call through it meters $0.00 and under-states the bill silently"
                ),
            )
        )
    return violations


_INGEST_ROUTER_PATH = Path("backend") / "app" / "routers" / "ingest.py"
_UPLOAD_SERVICE_PATH = Path("frontend") / "src" / "services" / "reportUploadService.ts"
_BACKEND_INGEST_FORMATS_RE = re.compile(
    r"_SUPPORTED_FORMATS\s*=\s*\{(?P<body>[^}]*)\}", re.DOTALL
)
_FRONTEND_INGEST_FORMATS_RE = re.compile(
    r"SUPPORTED_FORMATS\s*:[^=]*=\s*\[(?P<body>.*?)\]", re.DOTALL
)


def _backend_ingest_formats() -> set[str] | None:
    path = REPO_ROOT / _INGEST_ROUTER_PATH
    if not path.exists():
        return None
    m = _BACKEND_INGEST_FORMATS_RE.search(path.read_text(encoding="utf-8", errors="ignore"))
    if not m:
        return None
    formats = set(re.findall(r'"([a-z0-9_]+)"', m.group("body")))
    return formats or None


def _frontend_ingest_formats() -> set[str] | None:
    path = REPO_ROOT / _UPLOAD_SERVICE_PATH
    if not path.exists():
        return None
    m = _FRONTEND_INGEST_FORMATS_RE.search(path.read_text(encoding="utf-8", errors="ignore"))
    if not m:
        return None
    formats = set(re.findall(r"value:\s*'([a-z0-9_]+)'", m.group("body")))
    return formats or None


def _ingest_formats_match_ui() -> list[Violation]:
    """The formats the upload UI advertises must equal what ``/ingest/file``
    accepts.

    ``routers/ingest.py::_SUPPORTED_FORMATS`` is the authority on what the
    endpoint will 202 rather than 400; ``reportUploadService.ts::SUPPORTED_FORMATS``
    is the dropdown a self-hoster picks from (and what the first-run guide
    derives its advertised-format list from). The two are hand-maintained on
    opposite sides of a language boundary, so nothing but this check couples
    them.

    A drift is a silent adoption defect in either direction:

    * a value the UI offers but the backend rejects → the user picks it, uploads,
      and gets a 400 for a format we told them we support;
    * a parser the backend gains but the UI never lists → a real capability that
      is invisible in the product and under-advertised in onboarding.

    Both files must parse to a non-empty set. If a structural refactor moves or
    rewrites either registry, the guard reports that registry as unparseable so
    parity enforcement cannot disappear silently; the guard parser and its
    paired tests must be updated in the same change.
    """
    violations: list[Violation] = []
    ui_path = REPO_ROOT / _UPLOAD_SERVICE_PATH
    router_path = REPO_ROOT / _INGEST_ROUTER_PATH
    backend = _backend_ingest_formats()
    frontend = _frontend_ingest_formats()
    if backend is None:
        violations.append(Violation(
            router_path, 1,
            "cannot parse a non-empty routers/ingest.py::_SUPPORTED_FORMATS "
            "registry — update the parity guard parser with the registry refactor",
        ))
    if frontend is None:
        violations.append(Violation(
            ui_path, 1,
            "cannot parse a non-empty reportUploadService.ts::SUPPORTED_FORMATS "
            "registry — update the parity guard parser with the registry refactor",
        ))
    if violations:
        return violations

    ui_line = next(
        (ln for ln, _ in grep_lines(ui_path, re.compile(r"SUPPORTED_FORMATS\s*:"))),
        1,
    )
    router_line = next(
        (ln for ln, _ in grep_lines(router_path, re.compile(r"_SUPPORTED_FORMATS\s*="))),
        1,
    )

    for fmt in sorted(frontend - backend):
        violations.append(Violation(
            ui_path, ui_line,
            f"upload UI advertises format '{fmt}', but /ingest/file rejects it "
            f"(not in routers/ingest.py::_SUPPORTED_FORMATS) — the user gets a 400 "
            f"for a format we told them we support",
        ))
    for fmt in sorted(backend - frontend):
        violations.append(Violation(
            router_path, router_line,
            f"/ingest/file accepts format '{fmt}', but the upload UI never offers "
            f"it (not in reportUploadService.ts::SUPPORTED_FORMATS) — a real "
            f"capability invisible in the product and under-advertised in onboarding",
        ))
    return violations


def _backend_settings_are_consumed() -> list[Violation]:
    """Every Settings field must be read somewhere.

    A config field nobody reads is a knob that silently does nothing. An
    operator sets it, restarts, and the behaviour is unchanged — the worst kind
    of configuration bug, because it looks like it worked.

    Found three: DEEP_CLUSTER_THRESHOLD and DEEP_MAX_CLUSTERS_PER_RUN described a
    similarity-clustering design that was never built, and
    KNOWLEDGE_SYNC_TIMEOUT_SECONDS sat unread while the connectors hardcoded
    10s/15s/20s.

    Searches Python plus the deployment surfaces (compose/k8s/env/shell), since
    a setting may legitimately be consumed only as an env var.
    """
    violations: list[Violation] = []
    cfg_path = REPO_ROOT / "backend" / "app" / "core" / "config.py"
    if not cfg_path.exists():
        return violations
    raw = cfg_path.read_text(encoding="utf-8", errors="ignore")
    body = re.sub(r'""".*?"""', "", raw, flags=re.S)
    body = re.sub(r"(?m)^\s*#.*$", "", body)
    names = sorted(set(_SETTINGS_FIELD_RE.findall(body)))

    blobs: list[str] = []
    for path in iter_files(REPO_ROOT / "backend", (".py",)):
        sp = path.as_posix()
        if "/tests/" in sp or sp.endswith("app/core/config.py") or "migrations/versions" in sp:
            continue
        blobs.append(path.read_text(encoding="utf-8", errors="ignore"))
    for sub in ("k8s", "docker", "scripts", "cli", "mcp"):
        d = REPO_ROOT / sub
        if d.exists():
            for path in iter_files(d, (".yaml", ".yml", ".py", ".sh", ".env")):
                blobs.append(path.read_text(encoding="utf-8", errors="ignore"))
    for name in ("docker-compose.yml", "docker-compose.airgap.yml", ".env.example", "Makefile"):
        f = REPO_ROOT / name
        if f.exists():
            blobs.append(f.read_text(encoding="utf-8", errors="ignore"))
    hay = chr(10).join(blobs)

    for ln, line in grep_lines(cfg_path, _SETTINGS_FIELD_RE):
        m = _SETTINGS_FIELD_RE.search(line)
        if not m:
            continue
        name = m.group(1)
        if name not in names or name in _SETTINGS_INTERNAL_ONLY or name in hay:
            continue
        violations.append(Violation(
            cfg_path, ln,
            f"{name} is never read — a knob that does nothing. Wire it up, or "
            f"delete it so operators are not misled into tuning it.",
        ))
    return violations


_METRIC_DECL_RE = re.compile(
    r"^(\w+)\s*=\s*(?:Counter|Gauge|Histogram|Summary)\(", re.M
)


def _backend_metrics_are_emitted() -> list[Violation]:
    """Every declared Prometheus metric must be emitted from production code.

    A declared-but-never-incremented metric is worse than a missing one. An
    unlabelled counter is exported as a confident ``0.0``, which reads as a
    measured zero: "no ingestion failures", "no release blocked". A labelled
    one exports no series at all, so every dashboard panel and alert rule
    written against it is silently, permanently empty -- and an empty panel
    looks like a quiet system, not a broken instrument.

    Found twelve at once, three of them backing live panels on the Grafana
    overview dashboard (test cases ingested by framework, release decisions by
    recommendation, and LLM request latency p50/p95). The same class had
    already been fixed twice by hand, for ``celery_queue_length`` and
    ``celery_tasks_total``, each time after an alert was found unable to fire.
    This guard is what stops the third time.

    Tests do not count as emitters: a metric exercised only by its own unit
    test is still zero in production, which is exactly the state this catches.
    """
    violations: list[Violation] = []
    metrics_path = REPO_ROOT / "backend" / "app" / "core" / "metrics.py"
    if not metrics_path.exists():
        return violations

    raw = metrics_path.read_text(encoding="utf-8", errors="ignore")
    body = re.sub(r"(?m)^\s*#.*$", "", raw)
    names = sorted(set(_METRIC_DECL_RE.findall(body)))
    if not names:
        return violations

    blobs: list[str] = []
    for sub in ("backend/app", "cli", "mcp"):
        d = REPO_ROOT / sub
        if not d.exists():
            continue
        for path in iter_files(d, (".py",)):
            sp = path.as_posix()
            if "/tests/" in sp or sp.endswith("app/core/metrics.py"):
                continue
            blobs.append(path.read_text(encoding="utf-8", errors="ignore"))
    hay = chr(10).join(blobs)

    for ln, line in grep_lines(metrics_path, _METRIC_DECL_RE):
        m = _METRIC_DECL_RE.search(line)
        if not m:
            continue
        name = m.group(1)
        if name not in names:
            continue
        # The leading \b matters: `_` is a word character, so without it
        # ``uploads_total`` would count ``report_uploads_total.labels(...)`` as
        # its own emitter and the dead metric would pass.
        if re.search(
            r"\b" + re.escape(name) + r"\s*\.\s*(inc|observe|set|labels|dec|time|set_to_current_time)\b",
            hay,
        ):
            continue
        violations.append(Violation(
            metrics_path, ln,
            f"{name} is declared but never emitted from production code. An "
            f"unlabelled metric then exports a confident 0.0 and a labelled "
            f"one exports nothing at all, so any panel or alert reading it is "
            f"permanently empty. Wire an emitter, or delete the declaration.",
        ))
    return violations


def _frontend_single_axios() -> list[Violation]:
    """One Axios instance owns auth refresh + 401 queue. A second
    instance silently bypasses the refresh interceptor, so 401s
    surface to the UI instead of getting transparently retried."""
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src"
    for path in iter_files(root, (".ts", ".tsx")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == _AXIOS_OWNER:
            continue
        for ln, _ in grep_lines(path, _AXIOS_CREATE_RE):
            violations.append(Violation(
                path, ln,
                "second axios.create() — import the shared instance "
                "from @/services/api (or use getData/postData helpers)",
            ))
    return violations


_FETCH_IN_PAGE_RE = re.compile(r"\b(fetch|axios)\s*\(")
_PAGE_FILE_RE = re.compile(r"frontend[\\/]src[\\/]pages[\\/]")


def _frontend_swr_only_fetching() -> list[Violation]:
    """Pages must read through an SWR hook so refresh / dedupe /
    refetch-on-project-switch all work consistently. Raw ``fetch`` or
    ``axios`` inside a page is a regression — the page won't refresh
    when the user changes project."""
    violations: list[Violation] = []
    root = REPO_ROOT / "frontend" / "src" / "pages"
    for path in iter_files(root, (".tsx",)):
        if path.name.endswith(".test.tsx"):
            continue
        for ln, line in grep_lines(path, _FETCH_IN_PAGE_RE):
            # Skip obvious benign cases (createObjectURL fetcher refs, etc.).
            if "URL.createObjectURL" in line or "window.fetch" in line:
                continue
            violations.append(Violation(
                path, ln,
                "raw fetch/axios in a page — use a hook in src/hooks/ "
                "wrapping SWR or useProjectScopedSWR",
            ))
    return violations


# ── Database guards ──────────────────────────────────────────────────────────

_DOWN_REV_RE = re.compile(r"^down_revision\s*=\s*['\"]([^'\"]+)['\"]", re.MULTILINE)
_REV_RE = re.compile(r"^revision\s*=\s*['\"]([^'\"]+)['\"]", re.MULTILINE)


def _database_single_alembic_head() -> list[Violation]:
    """Multiple Alembic heads block ``alembic upgrade head`` and break
    container startup. The fix is to pick a fresh ``down_revision``
    when generating a migration — see the ``feedback_alembic_head_conflicts``
    memory."""
    versions = REPO_ROOT / "backend" / "migrations" / "versions"
    if not versions.exists():
        return []
    revisions: dict[str, Path] = {}
    children: dict[str, list[str]] = {}
    for path in iter_files(versions, (".py",)):
        text = path.read_text(encoding="utf-8")
        rev_m = _REV_RE.search(text)
        down_m = _DOWN_REV_RE.search(text)
        if not rev_m:
            continue
        rev = rev_m.group(1)
        revisions[rev] = path
        if down_m:
            children.setdefault(down_m.group(1), []).append(rev)
    # A head is a revision with no children.
    heads = [r for r in revisions if r not in children]
    if len(heads) <= 1:
        return []
    return [
        Violation(
            revisions[h], 0,
            f"multiple Alembic heads detected: {sorted(heads)} — "
            "re-base your migration's down_revision onto the current head",
        )
        for h in heads
    ]


_MIGRATION_DOWN_RE = re.compile(r"^def\s+downgrade\s*\(", re.MULTILINE)


_MODEL_MODULE = "app.models.postgres"


def _model_module_exported_names() -> set[str]:
    """Top-level names ``app.models.postgres`` provides, parsed not imported.

    Importing it would build the SQLAlchemy engine (``app/db/postgres.py`` does
    that at import time), which needs ``DATABASE_URL`` — absent when the gate
    runs. An import-based check therefore **fails open**, reporting OK because
    it could not look rather than because nothing was wrong. That is worse than
    no guard, so this reads the file instead.
    """
    import ast

    path = REPO_ROOT / "backend" / "app" / "models" / "postgres.py"
    if not path.exists():
        return set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            # Re-exports are legitimately importable from this module.
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
    return names


def _backend_model_imports_resolve() -> list[Violation]:
    """Every ``from app.models.postgres import X`` names something real.

    This exists because of a defect that reached a live deployment and stayed
    invisible there. ``flaky_score_service.score_project`` imported
    ``PerformanceBaseline``; the class is called ``PerfBaseline``. Three things
    conspired to hide it:

    1. The import sat **inside the function**, so nothing raised at module
       import and no linter or type-check pass flagged the module.
    2. Its only caller wrapped each project in ``except Exception`` — by design,
       so one bad project cannot stop a nightly sweep — which turned a hard
       ``ImportError`` into a single warning line.
    3. The unit tests exercised the pure scoring functions, not the query path,
       so the import statement never executed in CI.

    The result was a headline feature computing nothing, on every project, for
    as long as it had been deployed, while reporting success.
    """
    import ast

    exported = _model_module_exported_names()
    if not exported:
        # Could not read the model module at all. Say nothing rather than
        # accuse every import in the tree of being wrong.
        return []

    violations: list[Violation] = []
    root = REPO_ROOT / "backend" / "app"
    for path in iter_files(root, (".py",)):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            # Absolute (``app.models.postgres``) or relative
            # (``from ..models.postgres import``). The codebase uses absolute
            # today; matching both means a later style change cannot silently
            # open a hole in this guard.
            module = node.module or ""
            if not (module == _MODEL_MODULE
                    or (node.level and module.endswith("models.postgres"))):
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                if alias.name not in exported:
                    violations.append(Violation(
                        path,
                        node.lineno,
                        f"imports {alias.name!r} from {_MODEL_MODULE}, "
                        "which does not define it",
                    ))
    return violations


# ── Managed-test lifecycle single writer (TCL-S0) ───────────────────────────
#
# ``ManagedTestCase.status`` is a state machine, not a CRUD field. Before the
# lifecycle-governance work it had five independent writers (review CRUD, RAG
# accept/reject, duplicate merge, seed code, and a generic ``setattr`` helper).
# That made every new invariant advisory: a sibling writer could skip the
# reason/role checks, audit row, immutable version and transition metric.
#
# The service below is the one production owner. Constructors may set the
# initial state, but an existing row may not be transitioned anywhere else.
_MANAGED_LIFECYCLE_OWNER = "backend/app/services/test_case_lifecycle_service.py"
_MANAGED_CASE_NAME_HINTS = frozenset({
    "case", "managed", "managed_case", "test_case", "loser",
})
_MANAGED_CASE_GETTERS = frozenset({
    "get_test_case_or_404", "get_managed_test_case_or_404",
    "require_case_access",
})


def _unwrap_call(node: ast.AST) -> Optional[ast.Call]:
    while isinstance(node, (ast.Await, ast.Expr)):
        node = node.value
    return node if isinstance(node, ast.Call) else None


def _assigned_names(target: ast.AST) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        out: set[str] = set()
        for item in target.elts:
            out |= _assigned_names(item)
        return out
    return set()


def _annotation_mentions_managed(annotation: Optional[ast.AST]) -> bool:
    return bool(
        annotation
        and any(
            isinstance(node, ast.Name) and node.id == "ManagedTestCase"
            for node in ast.walk(annotation)
        )
    )


def _scope_blocks_dynamic_status(scope: ast.AST, field_name: str) -> bool:
    """Whether a generic setter explicitly excludes ``status``.

    Both ``if field == 'status': continue`` and
    ``if field not in (..., 'status')`` count. The guard is deliberately not a
    control-flow prover; it only accepts a visible deny-list in the same scope.
    """
    for node in ast.walk(scope):
        if not isinstance(node, ast.Compare):
            continue
        names = {
            item.id for item in ast.walk(node)
            if isinstance(item, ast.Name)
        }
        strings = {
            item.value for item in ast.walk(node)
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        }
        if field_name in names and "status" in strings:
            return True
    return False


def _managed_case_names(scope: ast.AST) -> set[str]:
    """Conservative local data-flow for variables holding ManagedTestCase."""
    names: set[str] = set()
    args = getattr(scope, "args", None)
    if args is not None:
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if _annotation_mentions_managed(arg.annotation):
                names.add(arg.arg)

    selected_managed = any(
        isinstance(node, ast.Call)
        and _audit_call_name(node.func) == "select"
        and "ManagedTestCase" in _audit_referenced_names(node)
        for node in ast.walk(scope)
    )

    # A small fixed-point handles ``managed = await getter(); case = managed``.
    for _ in range(3):
        before = len(names)
        for node in ast.walk(scope):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            assigned = set().union(*(_assigned_names(target) for target in targets))
            value = node.value
            if value is None:
                continue
            if isinstance(value, ast.Name) and value.id in names:
                names |= assigned
                continue
            call = _unwrap_call(value)
            if call is None:
                continue
            terminal = _audit_call_name(call.func)
            referenced = _audit_referenced_names(call)
            is_db_get = terminal == "get" and "ManagedTestCase" in referenced
            is_getter = terminal in _MANAGED_CASE_GETTERS
            is_selected_scalar = (
                selected_managed
                and terminal in {"scalar_one_or_none", "scalar_one", "first"}
                and bool(assigned & _MANAGED_CASE_NAME_HINTS)
            )
            if is_db_get or is_getter or is_selected_scalar:
                names |= assigned
        if len(names) == before:
            break
    return names


def _backend_managed_test_case_status_single_writer() -> list[Violation]:
    """Only the lifecycle service may transition ``ManagedTestCase.status``."""
    violations: list[Violation] = []
    seen: set[tuple[str, int]] = set()
    root = REPO_ROOT / "backend" / "app"
    for path in iter_files(root, (".py",)):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == _MANAGED_LIFECYCLE_OWNER:
            continue
        try:
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text)
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        if "ManagedTestCase" not in text:
            continue

        scopes = [
            node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        for scope in scopes:
            managed_names = _managed_case_names(scope)
            for node in ast.walk(scope):
                targets: list[ast.AST] = []
                if isinstance(node, ast.Assign):
                    targets = node.targets
                elif isinstance(node, ast.AnnAssign):
                    targets = [node.target]
                elif isinstance(node, ast.AugAssign):
                    targets = [node.target]
                for target in targets:
                    if not (
                        isinstance(target, ast.Attribute)
                        and target.attr == "status"
                        and isinstance(target.value, ast.Name)
                        and (
                            target.value.id in managed_names
                            or target.value.id in _MANAGED_CASE_NAME_HINTS
                        )
                    ):
                        continue
                    key = (rel, target.lineno)
                    if key not in seen:
                        seen.add(key)
                        violations.append(Violation(
                            path,
                            target.lineno,
                            "writes ManagedTestCase.status outside the lifecycle "
                            "service — call transition() so role/reason checks, "
                            "audit, versioning and metrics stay atomic",
                        ))

                if not isinstance(node, ast.Call):
                    continue
                terminal = _audit_call_name(node.func)

                # ``setattr(case, 'status', ...)`` and status-capable generic
                # setters are the path a grep-only guard misses.
                if terminal == "setattr" and len(node.args) >= 2:
                    target, field = node.args[0], node.args[1]
                    if not isinstance(target, ast.Name):
                        continue
                    target_is_managed = (
                        target.id in managed_names
                        or target.id in _MANAGED_CASE_NAME_HINTS
                        or scope.name == "apply_model_updates"
                    )
                    if not target_is_managed:
                        continue
                    constant_status = (
                        isinstance(field, ast.Constant) and field.value == "status"
                    )
                    dynamic_field = isinstance(field, ast.Name)
                    explicitly_blocked = (
                        dynamic_field
                        and _scope_blocks_dynamic_status(scope, field.id)
                    )
                    if constant_status or (dynamic_field and not explicitly_blocked):
                        key = (rel, node.lineno)
                        if key not in seen:
                            seen.add(key)
                            violations.append(Violation(
                                path,
                                node.lineno,
                                "status-capable setattr() can bypass the managed "
                                "test-case lifecycle owner — explicitly deny the "
                                "'status' field or call transition()",
                            ))

                # SQLAlchemy Core/bulk writes can bypass ORM attribute checks.
                if terminal in {"values", "update"}:
                    has_status_kw = any(k.arg == "status" for k in node.keywords)
                    has_status_dict = any(
                        isinstance(arg, ast.Dict)
                        and any(
                            isinstance(key, ast.Constant) and key.value == "status"
                            for key in arg.keys if key is not None
                        )
                        for arg in node.args
                    )
                    if (has_status_kw or has_status_dict) and (
                        "ManagedTestCase" in _audit_referenced_names(node)
                    ):
                        key = (rel, node.lineno)
                        if key not in seen:
                            seen.add(key)
                            violations.append(Violation(
                                path,
                                node.lineno,
                                "bulk-updates ManagedTestCase.status outside the "
                                "lifecycle service",
                            ))
    return violations


# ── Status-literal vocabulary (FIX-002) ──────────────────────────────────────
#
# ``FlakyQuarantineRequest.status`` stores UPPERCASE ``FlakyQuarantineStatus``
# values; the Fixer's candidate selector filtered it with lowercase literals.
# ``status.in_(("quarantined", ...))`` matched nothing, ever — so the whole
# feature was inert while every run logged ``status=completed error=0``. Two
# of the three literals were not stored values in ANY casing, so the drift was
# a vocabulary error, not only a casing one.
#
# The guard only inspects models that TIE their status column to an enum
# (``default=SomeStatus.X.value``). Models whose status is a free string (most
# of them) have no declared vocabulary to check against, and inventing one for
# them would be guesswork that fails noisily on correct code.


def _enum_column_vocabularies() -> tuple[dict[tuple[str, str], str], dict[str, set[str]]]:
    """``((model, column) -> enum name, enum name -> its string values)``.

    A column is enum-backed when its ``Mapped[...]`` annotation names an
    enum, or its value references one (``default=SomeEnum.X.value``,
    ``Enum(SomeEnum)``). Re-audit L3: this recognised only columns named
    ``status``, so ``role``, ``sync_status``, ``classification``,
    ``provider_type``, ``schedule`` and ``channel`` could be compared with
    any hand-written string and nothing checked it.

    Parsed, never imported — importing ``app.models.postgres`` builds the
    SQLAlchemy engine and needs ``DATABASE_URL``, so an import-based check
    would fail open (see ``_model_module_exported_names``).
    """
    path = REPO_ROOT / "backend" / "app" / "models" / "postgres.py"
    if not path.exists():
        return {}, {}
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return {}, {}

    enums: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = {getattr(b, "id", getattr(b, "attr", "")) for b in node.bases}
        if not ({"Enum", "PyEnum"} & bases):
            continue
        values = {
            stmt.value.value
            for stmt in node.body
            if isinstance(stmt, ast.Assign)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        }
        if values:
            enums[node.name] = values

    columns: dict[tuple[str, str], str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            if not (isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and stmt.value is not None):
                continue
            enum_name = _enum_named_in(stmt.annotation, enums) or _enum_named_in(
                stmt.value, enums
            )
            if enum_name:
                columns[(node.name, stmt.target.id)] = enum_name
    return columns, enums


def _enum_named_in(expr: ast.AST, enums: dict[str, set[str]]) -> str | None:
    """The first parsed enum that ``expr`` names: ``Mapped[SomeEnum]``,
    ``Enum(SomeEnum)``, or the root of ``SomeEnum.X.value``."""
    for sub in ast.walk(expr):
        root = sub
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name) and root.id in enums:
            return root.id
    return None


def _module_level_string_sequences(tree: ast.Module) -> dict[str, list[tuple[str, int]]]:
    """Module-level ``NAME = ("a", "b")`` constants, as ``(value, lineno)``.

    Needed because the FIX-002 literals lived in a module constant, not inline
    in the ``.in_()`` call — a guard that only read call arguments would have
    walked straight past the defect it exists to catch.
    """
    consts: dict[str, list[tuple[str, int]]] = {}
    for stmt in tree.body:
        target = value = None
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)):
            target, value = stmt.targets[0].id, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target, value = stmt.target.id, stmt.value
        if target is None or not isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            continue
        strings = [
            (elt.value, elt.lineno)
            for elt in value.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        ]
        if strings:
            consts[target] = strings
    return consts


def _backend_status_enum_vocab() -> list[Violation]:
    """Literals compared against an enum-backed string column (``status``,
    ``role``, ``channel``, ...) must be values of that enum.

    Catches the producer/consumer vocabulary drift that made the Fixer inert:
    a filter whose terms the column can never hold returns nothing forever,
    and an empty result set is indistinguishable from "no matching rows".
    Nothing errors, so nothing surfaces.
    """
    models_path = REPO_ROOT / "backend" / "app" / "models" / "postgres.py"
    columns, enums = _enum_column_vocabularies()
    if not columns:
        # Fail LOUD rather than open. A guard that reports OK because it could
        # not read its own reference data is the same shape as the defect it
        # exists to catch: silence that reads as success.
        if not models_path.exists():
            return []
        return [Violation(
            models_path,
            1,
            "no model column could be tied to an enum — this guard "
            "checked nothing. Either the model module moved, or a status "
            "column stopped declaring its enum default.",
        )]

    violations: list[Violation] = []
    root = REPO_ROOT / "backend" / "app"
    for path in iter_files(root, (".py",)):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        consts = _module_level_string_sequences(tree)

        for node in ast.walk(tree):
            owner: Optional[ast.AST] = None
            literals: list[tuple[str, int]] = []

            column: str | None = None
            # ``Model.<column>.in_([...])`` / ``.notin_(...)`` / ``.in_(_CONST)``
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("in_", "notin_", "not_in")
                    and isinstance(node.func.value, ast.Attribute)):
                owner = node.func.value.value
                column = node.func.value.attr
                for arg in node.args:
                    if isinstance(arg, (ast.List, ast.Tuple, ast.Set)):
                        literals += [
                            (e.value, e.lineno) for e in arg.elts
                            if isinstance(e, ast.Constant) and isinstance(e.value, str)
                        ]
                    elif isinstance(arg, ast.Name) and arg.id in consts:
                        literals += consts[arg.id]

            # ``Model.<column> == "..."`` / ``!=``
            elif (isinstance(node, ast.Compare)
                    and isinstance(node.left, ast.Attribute)
                    and len(node.ops) == 1
                    and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
                    and isinstance(node.comparators[0], ast.Constant)
                    and isinstance(node.comparators[0].value, str)):
                owner = node.left.value
                column = node.left.attr
                literals = [(node.comparators[0].value, node.lineno)]

            model = getattr(owner, "id", None)
            if (model, column) not in columns or not literals:
                continue
            enum_name = columns[(model, column)]
            vocabulary = enums[enum_name]
            for value, lineno in literals:
                if value in vocabulary:
                    continue
                hint = ""
                for known in vocabulary:
                    if known.lower() == value.lower():
                        hint = f" (did you mean {known!r}?)"
                        break
                violations.append(Violation(
                    path,
                    lineno,
                    f"{model}.{column} compared to {value!r}, which is not a "
                    f"{enum_name} value{hint} — this filter matches nothing",
                ))
    return violations


def _backend_streaming_body_not_rebound() -> list[Violation]:
    """``async with response["Body"] as x`` throws the usable object away.

    ``response["Body"]`` is aiobotocore's ``StreamingBody``, a wrapt proxy
    that supports ``read(amt)`` and ``iter_chunks(n)``. But::

        StreamingBody.__aenter__  -> return await self.__wrapped__.__aenter__()
        ClientResponse.__aenter__ -> return self

    so the ``as`` rebinds the target to the bare ``aiohttp.ClientResponse``,
    which has neither method -- its signature is ``read(self)``.

    ``S3StorageProvider.stream_object`` shipped in that shape and raised
    ``TypeError: ClientResponse.read() takes 1 positional argument but 2 were
    given`` on every call it ever made, from the day it was written (#824).

    Nothing else can catch this. The sibling ``get_object_content`` used the
    same shape and worked, because a *no-argument* ``read()`` is valid on
    ClientResponse -- verified byte-identical against live MinIO. So the
    hazard is invisible to any behavioural test until someone passes a size,
    at which point it fails 100% of the time. A static guard is the only
    thing that can hold it.

    Entering the context is still required (it releases the connection);
    only the ``as`` is forbidden. Bind first::

        body = response["Body"]
        async with body:
            ...
    """
    import ast

    violations: list[Violation] = []
    root = REPO_ROOT / "backend" / "app"
    for path in iter_files(root, (".py",)):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            # Sync ``with`` too: the same trap exists for botocore's
            # StreamingBody, and a later port must not get a free pass.
            if not isinstance(node, (ast.AsyncWith, ast.With)):
                continue
            for item in node.items:
                if item.optional_vars is None:
                    continue  # `async with body:` -- the correct shape
                expr = item.context_expr
                if not isinstance(expr, ast.Subscript):
                    continue
                key = expr.slice
                if not (isinstance(key, ast.Constant) and key.value == "Body"):
                    continue
                violations.append(Violation(
                    path,
                    node.lineno,
                    "`with ...[\"Body\"] as X` rebinds X to the bare "
                    "ClientResponse, dropping the StreamingBody proxy "
                    "(no read(size), no iter_chunks)",
                ))
    return violations


def _database_downgrade_implemented() -> list[Violation]:
    """Every migration must implement ``downgrade()``. Empty stubs
    block rollback in incident response."""
    versions = REPO_ROOT / "backend" / "migrations" / "versions"
    if not versions.exists():
        return []
    violations: list[Violation] = []
    for path in iter_files(versions, (".py",)):
        text = path.read_text(encoding="utf-8")
        if not _MIGRATION_DOWN_RE.search(text):
            violations.append(Violation(
                path, 0, "missing downgrade() function",
            ))
            continue
        # Detect ``def downgrade(): pass`` / ``def downgrade(): ...``
        # bodies — same effect as missing. Cheap heuristic that skips
        # docstrings + comments so a downgrade that only contains a
        # ``"""no-op: index drop is implicit"""`` docstring still counts
        # as deliberate (the author has explained it).
        after = text.split("def downgrade", 1)[1].split("\ndef ", 1)[0]
        body_lines = after.splitlines()[1:]
        in_docstring = False
        has_explanation = False  # docstring OR inline comment
        meaningful: list[str] = []
        for raw in body_lines:
            s = raw.strip()
            if not s:
                continue
            if in_docstring:
                has_explanation = True
                if s.endswith('"""') or s.endswith("'''"):
                    in_docstring = False
                continue
            if s.startswith('"""') or s.startswith("'''"):
                has_explanation = True
                # Single-line docstring closes on the same line; multi-
                # line stays open until we hit a closing triple-quote.
                if not (len(s) >= 6 and (s.endswith('"""') or s.endswith("'''"))):
                    in_docstring = True
                continue
            if s.startswith("#"):
                # Accept comments as no-op explanations too — many
                # migrations explain "intentional no-op" inline rather
                # than via docstring (e.g. 0045_clean_user_role_strings).
                has_explanation = True
                continue
            meaningful.append(s)
        # Empty body = no docstring, no comments, no statements (or
        # only ``pass`` / ``...``). A docstring or inline comment is
        # treated as a deliberate no-op explanation and passes.
        is_empty = not meaningful or all(s in {"pass", "..."} for s in meaningful)
        if is_empty and not has_explanation:
            violations.append(Violation(
                path, 0,
                "downgrade() is empty — implement reverse of upgrade() "
                "or add a docstring explaining why rollback is unsupported",
            ))
    return violations


# ── Agentic AI guards ────────────────────────────────────────────────────────

_BASE_AGENT_RE = re.compile(r"class\s+\w+\s*\(\s*BaseAgent\s*[,)]")
_SUPPORT_AGENT_FILES = {
    # Support modules in app/agents/ that are NOT agent implementations.
    "__init__.py", "state.py", "workflow.py", "conversation.py", "base.py",
    # consistency.py holds the AIQ-P2 self-critique Pydantic models + pure-local
    # checker functions; it has no agent class and no observability contract.
    "consistency.py",
    # evidence.py holds the AIQ-P3 EvidenceRef model + aggregate_confidence
    # helper; it is a pure-local scoring utility with no agent class and no
    # observability contract.
    "evidence.py",
    # workflow_compiler.py contains immutable validation result types and the
    # deterministic graph compiler. It does not execute a pipeline stage.
    "workflow_compiler.py",
    # Fixer (AI-2) support modules — NOT LangGraph pipeline agents. runners.py
    # holds the sandbox ValidationRunner executors (subprocess/HTTP), pipeline.py
    # holds pure stage helpers (candidate selection, glob rejection, PR opener,
    # outcome poller). Their audit surface is the fix_attempts rows + the
    # agent_runs ledger, not the BaseAgent stage/decision contract.
    "runners.py", "pipeline.py", "persistence.py",
    # RunCompareAgent is not a pipeline stage. It is driven from
    # run_compare_ai_service.generate_and_save_report on a REST path -- there is
    # no AgentPipelineRun and no AgentStageResult row for it to write, so
    # BaseAgent's lifecycle would find nothing to update and no-op while
    # *looking* compliant, which is worse than the honest plain class. Its audit
    # surface is the run_compare_reports row (status / ai_report /
    # fallback_used), same reasoning as the Fixer modules above.
    "run_compare_agent.py",
}


def _agents_base_agent_subclass() -> list[Violation]:
    """Every agent implementation in ``backend/app/agents/`` must
    subclass ``BaseAgent`` so its stages, decision log, and OTEL
    spans land in the standard tables. Standalone classes silently
    skip the observability contract."""
    root = REPO_ROOT / "backend" / "app" / "agents"
    violations: list[Violation] = []
    for path in iter_files(root, (".py",)):
        if path.name in _SUPPORT_AGENT_FILES:
            continue
        text = path.read_text(encoding="utf-8")
        if "class " not in text:
            continue
        if not _BASE_AGENT_RE.search(text):
            violations.append(Violation(
                path, 0,
                "agent class does not subclass BaseAgent — "
                "stage tracking + decision_log + OTEL spans will be missed",
            ))
    return violations


def _agent_class_graph() -> list[tuple[Path, ast.ClassDef]]:
    """Every class under ``app/agents/`` that reaches ``BaseAgent`` by any path.

    Resolved across files by class name, because the inheritance that matters
    here spans modules (``InfraHypothesisAgent`` -> ``HypothesisAgent`` ->
    ``BaseAgent``). Name-based resolution cannot tell two same-named classes in
    different modules apart; that is acceptable in this tree and fails toward
    *including* a class rather than skipping it.
    """
    bases: dict[str, list[str]] = {}
    located: list[tuple[Path, ast.ClassDef]] = []
    for path in iter_files(REPO_ROOT / "backend" / "app" / "agents", (".py",)):
        if path.name in _SUPPORT_AGENT_FILES:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # a broken file fails louder elsewhere
            continue
        for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            bases[cls.name] = [
                getattr(b, "id", getattr(b, "attr", "")) for b in cls.bases
            ]
            located.append((path, cls))

    def derives(name: str, seen: frozenset = frozenset()) -> bool:
        if name in seen:  # defensive; a cycle cannot occur in valid Python
            return False
        for base in bases.get(name, []):
            if base == "BaseAgent" or derives(base, seen | {name}):
                return True
        return False

    return [(path, cls) for path, cls in located if derives(cls.name)]


def _defines_run(cls: ast.ClassDef) -> bool:
    return any(
        isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name == "run"
        for m in cls.body
    )


def _delegates_to_super_run(cls: ast.ClassDef) -> bool:
    """``super().run(...)`` — the parent's decisions still fire, so this is fine."""
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Call)
        and getattr(node.func.value.func, "id", "") == "super"
        for node in ast.walk(cls)
    )


def _class_calls(cls: ast.ClassDef, attr: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == attr
        for node in ast.walk(cls)
    )


def _agents_log_decision_present() -> list[Violation]:
    """Every agent that implements ``run`` records at least one decision.

    ``AgentStageResult.decision_log`` is the "why did the agent do that"
    surface; an agent that never calls ``log_decision`` leaves it empty.

    Two widenings, each from a real miss:

    * **By AST, not substring.** ``"log_decision" in text`` was satisfied by a
      docstring, a comment, or a ``# TODO``, so a module could describe the
      trail it never wrote and pass.
    * **Following inheritance, not just direct bases.** The check matched
      ``class X(BaseAgent)`` only. Probing the deployment with ``issubclass``
      surfaced seven agents the guard could not see — the five hypothesis
      agents plus the two ``_Standalone*`` variants — all of which were fine,
      because they inherit ``run``. A subclass that *overrode* ``run`` without
      logging would have been missed entirely.

    The rule is therefore anchored on ``run``: the class that implements the
    stage owes the decision. A class that inherits ``run``, or delegates with
    ``super().run(...)``, is covered wherever that ``run`` is defined.
    """
    violations: list[Violation] = []
    for path, cls in _agent_class_graph():
        if not _defines_run(cls):
            continue  # inherits a run(), checked where that run() is defined
        if _class_calls(cls, "log_decision") or _delegates_to_super_run(cls):
            continue
        violations.append(Violation(
            path, cls.lineno,
            f"{cls.name} implements run() but never calls self.log_decision(...) — "
            "every non-trivial routing/fallback/skip branch should be logged",
        ))
    return violations


# ── OSS release guards (2026-10) ────────────────────────────────────────────
#
# The public repository is a squashed snapshot of a private working repo. Three
# classes of content must never come back: the maintainers' local-only files
# (run evidence, working notes, live probes against a private deployment),
# private markers (a private host name, a Windows profile path, a home-network
# address, a real-looking API key), and dependencies under licenses the project
# cannot ship. Each guard below reads only `git ls-files` and small text files,
# so the whole set runs in a few seconds.

_LOCAL_ONLY_LIST_REL = "scripts/local-only-paths.txt"


def _local_only_patterns() -> list[str]:
    path = REPO_ROOT / _LOCAL_ONLY_LIST_REL
    if not path.exists():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _matches_local_only(path: str, patterns: Iterable[str]) -> bool:
    for pattern in patterns:
        if pattern.endswith("/"):
            if path.startswith(pattern):
                return True
        elif fnmatch.fnmatchcase(path, pattern):
            return True
    return False


def _git_ls_files() -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True,
    )
    if proc.returncode != 0:
        return []
    return [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]


def _repo_no_local_only_paths() -> list[Violation]:
    patterns = _local_only_patterns()
    if len(patterns) < 10:
        return [Violation(
            REPO_ROOT / _LOCAL_ONLY_LIST_REL, 0,
            f"the local-only list has {len(patterns)} patterns; the guard cannot "
            "have read it, so a pass here would be meaningless",
        )]
    tracked = _git_ls_files()
    if len(tracked) < 100:
        return [Violation(REPO_ROOT / ".gitignore", 0,
                          "git ls-files returned too little to check")]
    violations = [
        Violation(REPO_ROOT / path, 0,
                  "tracked path matches the local-only list "
                  f"({_LOCAL_ONLY_LIST_REL}); it must stay on maintainers' disks")
        for path in tracked if _matches_local_only(path, patterns)
    ]
    ignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    ignored = {line.strip() for line in ignore}
    for pattern in patterns:
        if "/" + pattern not in ignored:
            violations.append(Violation(
                REPO_ROOT / ".gitignore", 0,
                f".gitignore does not ignore local-only pattern '/{pattern}' "
                f"(keep it in step with {_LOCAL_ONLY_LIST_REL})",
            ))
    return violations


# The private markers. The host is matched exactly (``*.localhost`` and the
# synthetic ``qa-lead.testlookup.local`` account domain are different names).
_PRIVATE_HOST_RE = re.compile(r"(?<![\w.-])testlookup\.local(?![\w.-])")
_WINDOWS_PROFILE_RE = re.compile(r"\b[A-Za-z]:[\\/]{1,2}[Uu]sers[\\/]{1,2}[A-Za-z0-9]")
# A CIDR (192.168.0.0/16) is a range in a config default, not a site address.
_HOME_LAN_RE = re.compile(r"(?<![\d.])192\.168\.\d{1,3}\.\d{1,3}(?!\d|/\d)")
_API_KEY_RE = re.compile(r"qai_[A-Za-z0-9_-]{40,}")
_PLACEHOLDER_WORDS = ("your", "replace", "example", "placeholder", "dummy",
                      "fake", "test", "secret", "wrong", "invalid", "not_a")
# Files that NAME the markers to detect them.
_PRIVATE_MARKER_EXEMPT = {
    "scripts/quality_gate.py",
    "scripts/test_quality_gate.py",
    # ReDoc's bundle, vendored unmodified and pinned by SHA-256 in
    # backend/app/static/api_docs/MANIFEST.json. Its example-value generator
    # contains the literal ipv4 sample "192.168.0.1"; that is the library's own
    # text, not a site address, and the file cannot be edited without breaking
    # the digest the API reference route checks before serving it.
    "backend/app/static/api_docs/redoc.standalone.js",
}
_TEXT_SUFFIX_SKIP = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".jar",
    ".woff", ".woff2", ".ttf", ".eot", ".webp", ".svgz", ".bin",
}


def _is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (
        "/tests/" in f"/{path}" or name.startswith("test_") or ".test." in name
        or ".spec." in name or name == "conftest.py"
    )


def _looks_like_real_key(token: str) -> bool:
    body = token[4:]
    lowered = body.lower()
    if any(word in lowered for word in _PLACEHOLDER_WORDS):
        return False
    return (any(c.isupper() for c in body) and any(c.islower() for c in body)
            and any(c.isdigit() for c in body))


def _repo_no_private_markers() -> list[Violation]:
    violations: list[Violation] = []
    files = _git_ls_files()
    if len(files) < 100:
        return [Violation(REPO_ROOT / ".gitignore", 0,
                          "git ls-files returned too little to check")]
    for rel in files:
        if rel in _PRIVATE_MARKER_EXEMPT or Path(rel).suffix.lower() in _TEXT_SUFFIX_SKIP:
            continue
        path = REPO_ROOT / rel
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not any(marker in text for marker in ("testlookup.local", "sers", "192.168.", "qai_")):
            continue
        test_file = _is_test_path(rel)
        for lineno, line in enumerate(text.splitlines(), 1):
            if _PRIVATE_HOST_RE.search(line):
                violations.append(Violation(
                    path, lineno, "names the private host testlookup.local — use "
                    "testlookup.localhost, localhost or testlookup.example.com"))
            if _WINDOWS_PROFILE_RE.search(line):
                violations.append(Violation(
                    path, lineno, "contains a Windows user-profile path"))
            if not test_file and _HOME_LAN_RE.search(line):
                violations.append(Violation(
                    path, lineno, "contains a private 192.168.x.y address — "
                    "site addresses belong in local site configuration"))
            for token in _API_KEY_RE.findall(line):
                if _looks_like_real_key(token):
                    violations.append(Violation(
                        path, lineno, "contains a real-looking qai_ API key — "
                        "use qai_your_api_key_here"))
    return violations


# ── repo.no-bare-name-package-install ────────────────────────────────────────
#
# The SDK, the CLI and the JavaScript reporter are not published to PyPI or npm
# (RELEASING.md), and their names are free for anyone to register. A shipped
# line that says `pip install testlookup-reporter` therefore installs whatever
# a stranger publishes under that name, usually inside a CI job that holds an
# API key. Only installs from a path, a wheel, a tarball or a git URL may be
# written down.
_BARE_INSTALL_RE = re.compile(
    r"\b(?:pip3?|npm|pnpm|yarn)\s+(?:install|i|add)\b"
    r"(?:\s+-{1,2}[A-Za-z][\w-]*(?:=\S+)?)*"            # flags such as -U, --save-dev
    r"\s+['\"`]?(@?testlookup[\w.\-/]*)(.*)",
    re.IGNORECASE,
)
_ARCHIVE_SUFFIXES = (".whl", ".tgz", ".tar.gz", ".zip")
# `name @ git+https://...` / `name @ https://...` / `name @ file:...` (PEP 508 direct reference).
_DIRECT_REFERENCE_RE = re.compile(r"^(?:\[[^\]]*\])?\s*@\s*(?:git\+|https?://|file:)")
# Files that NAME the bare form to detect it.
_BARE_INSTALL_EXEMPT = {
    "scripts/quality_gate.py",
    "scripts/test_quality_gate.py",
}
# Lines that name the bare form to say it must NOT be used: (path, text on the line).
_BARE_INSTALL_MENTIONS: tuple[tuple[str, str], ...] = (
    ("frontend/src/components/onboarding/firstRunSteps.ts",
     "rather than `pip install testlookup-cli`"),
    ("frontend/src/components/live/sdkSnippets.test.ts",
     "not.toMatch(/npm install testlookup-reporter"),
)


def _is_bare_name_install(line: str) -> bool:
    match = _BARE_INSTALL_RE.search(line)
    if not match:
        return False
    target, rest = match.group(1), match.group(2)
    if target.startswith("@"):
        return True                       # a scoped npm name, never a path
    target = target.rstrip(".,;:")
    if "/" in target or target.lower().endswith(_ARCHIVE_SUFFIXES):
        return False                      # a path, a wheel or a tarball
    return not _DIRECT_REFERENCE_RE.match(rest)


def _repo_no_bare_name_package_install() -> list[Violation]:
    files = _git_ls_files()
    if len(files) < 100:
        return [Violation(REPO_ROOT / ".gitignore", 0,
                          "git ls-files returned too little to check")]
    violations: list[Violation] = []
    for rel in files:
        if rel in _BARE_INSTALL_EXEMPT or Path(rel).suffix.lower() in _TEXT_SUFFIX_SKIP:
            continue
        path = REPO_ROOT / rel
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "testlookup" not in text.lower():
            continue
        mentions = [needle for mention_rel, needle in _BARE_INSTALL_MENTIONS if mention_rel == rel]
        for lineno, line in enumerate(text.splitlines(), 1):
            if not _is_bare_name_install(line):
                continue
            if any(needle in line for needle in mentions):
                continue
            violations.append(Violation(
                path, lineno,
                "installs a testlookup package by bare name; the name is not "
                "registered on PyPI or npm, so anyone could publish under it"))
    return violations


# ── licenses.shipped-allowlist ─────────────────────────────────────────────

_LICENSE_ALLOWLIST_REL = "scripts/license-allowlist.json"
# Refused whatever the allowlist says: copyleft, source-available, non-commercial.
_FORBIDDEN_LICENSE_RE = re.compile(
    r"\b(?:A?GPL|LGPL|SSPL|BUSL|BSL-1\.1|Commons[- ]Clause|Elastic|"
    r"non[- ]?commercial|CC-BY-NC|Research[- ]License|RSAL|PolyForm)",
    re.IGNORECASE,
)


def _license_allowed(expression: str, allowed: set[str]) -> bool:
    expression = expression.strip()
    if not expression or _FORBIDDEN_LICENSE_RE.search(expression):
        return False
    expression = expression.replace("(", " ").replace(")", " ")
    alternatives = [part.strip() for part in re.split(r"\s+OR\s+", expression)]
    for alternative in alternatives:
        terms = [term.strip() for term in re.split(r"\s+AND\s+", alternative)]
        if terms and all(term in allowed for term in terms):
            return True
    return False


def _canonical_dist(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _python_manifest_names(rel: str) -> list[tuple[str, int]]:
    path = REPO_ROOT / rel
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    out: list[tuple[str, int]] = []
    if rel.endswith(".toml"):
        import tomllib  # noqa: PLC0415 - stdlib, only needed here

        data = tomllib.loads(text)
        project = data.get("project", {})
        deps = list(project.get("dependencies", []))
        for extra in project.get("optional-dependencies", {}).values():
            deps.extend(extra)
        for dep in deps:
            match = re.match(r"[A-Za-z0-9_.\-]+", dep)
            if match:
                out.append((_canonical_dist(match.group(0)), 0))
        return out
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        match = re.match(r"[A-Za-z0-9_.\-]+", line)
        if match:
            out.append((_canonical_dist(match.group(0)), lineno))
    return out


def _licenses_shipped_allowlist() -> list[Violation]:
    config_path = REPO_ROOT / _LICENSE_ALLOWLIST_REL
    if not config_path.exists():
        return [Violation(config_path, 0, "license allowlist is missing")]
    config = json.loads(config_path.read_text(encoding="utf-8"))
    allowed = set(config.get("allowed", []))
    violations: list[Violation] = []
    checked = 0

    overrides = config.get("npm_overrides", {})
    for rel in config.get("npm_lockfiles", []):
        lock_path = REPO_ROOT / rel
        if not lock_path.exists():
            violations.append(Violation(lock_path, 0, "listed lockfile is missing"))
            continue
        packages = json.loads(lock_path.read_text(encoding="utf-8")).get("packages", {})
        for key, meta in packages.items():
            if not key or meta.get("dev") or meta.get("link"):
                continue  # the root project, dev-only tools, workspace links
            name = key.rsplit("node_modules/", 1)[-1]
            license_expr = meta.get("license") or overrides.get(name, "")
            if isinstance(license_expr, dict):
                license_expr = license_expr.get("type", "")
            checked += 1
            if not _license_allowed(str(license_expr), allowed):
                violations.append(Violation(
                    lock_path, 0,
                    f"shipped npm package {name}@{meta.get('version')} has license "
                    f"{license_expr or 'UNKNOWN'!r}, which is not on the allowlist",
                ))

    python = {_canonical_dist(k): v for k, v in config.get("python", {}).items()}
    for rel in config.get("python_manifests", []):
        for name, lineno in _python_manifest_names(rel):
            checked += 1
            license_expr = python.get(name)
            if license_expr is None:
                violations.append(Violation(
                    REPO_ROOT / rel, lineno,
                    f"Python dependency {name!r} has no license entry in "
                    f"{_LICENSE_ALLOWLIST_REL} — add its SPDX license there",
                ))
            elif not _license_allowed(license_expr, allowed):
                violations.append(Violation(
                    REPO_ROOT / rel, lineno,
                    f"Python dependency {name!r} is {license_expr!r}, which is not "
                    "on the allowlist",
                ))
    if checked < 50:
        violations.append(Violation(
            config_path, 0,
            f"only {checked} shipped dependencies were checked; the guard cannot "
            "have read the lockfiles, so a pass here would be meaningless",
        ))
    return violations


# ── deps.no-python-jose ────────────────────────────────────────────────────
#
# python-jose <= 3.5.0 has an unfixed algorithm-confusion bypass
# (GHSA-3qf3-8w2g-rqmx, critical) and the project is unmaintained. The backend
# moved to PyJWT (2026-10-12), with the JWT error names re-exported from
# app.core.security. Three ways jose could come back, all refused:
#   * a manifest declares it (any file the license guard reads);
#   * code imports it;
#   * a test plants a fake one or skips on its absence -- the shape the old
#     stubs had (``find_spec("jose")`` / ``sys.modules, "jose"`` /
#     ``importorskip("jose")``), which would quietly stub or skip a suite now
#     that jose is never installed.
_JOSE_DISTS = {"python-jose", "python-jose-cryptodome"}
_JOSE_SOURCE_RE = re.compile(
    r"^\s*(?:from\s+jose(?:\.\w+)*\s+import\b|import\s+jose\b)"
    r"|(?:find_spec|importorskip|import_module)\(\s*[\"']jose[\"'.]"
    r"|sys\.modules(?:\s*\[\s*|\s*,\s*)[\"']jose[\"'.]",
    re.M,
)


def _deps_no_python_jose() -> list[Violation]:
    violations: list[Violation] = []
    config = json.loads((REPO_ROOT / _LICENSE_ALLOWLIST_REL).read_text(encoding="utf-8"))
    manifests = config.get("python_manifests", [])
    for rel in manifests:
        for name, lineno in _python_manifest_names(rel):
            if name in _JOSE_DISTS:
                violations.append(Violation(
                    REPO_ROOT / rel, lineno,
                    f"declares {name}; use PyJWT (GHSA-3qf3-8w2g-rqmx has no fix)",
                ))
    scanned = 0
    for rel in _git_ls_files():
        if not rel.endswith(".py") or rel == "scripts/quality_gate.py":
            continue
        path = REPO_ROOT / rel
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        scanned += 1
        for match in _JOSE_SOURCE_RE.finditer(text):
            violations.append(Violation(
                path, text.count("\n", 0, match.start()) + 1,
                "imports, stubs or skips on python-jose; import JWTError / "
                "ExpiredSignatureError from app.core.security (PyJWT)",
            ))
    if scanned < 100 or not manifests:
        violations.append(Violation(
            REPO_ROOT / _LICENSE_ALLOWLIST_REL, 0,
            f"only {scanned} Python files and {len(manifests)} manifests were read; "
            "a pass here would be meaningless",
        ))
    return violations


# ── K3s overlay guards ───────────────────────────────────────────────────────────

_K3S_OVERLAY_REL = "k8s/overlays/k3s/kustomization.yaml"
# Images whose ``newTag:`` must remain the placeholder at rest. Mirrors
# the ``images:`` block at the bottom of the K3s overlay; if a new
# locally-built image is added there, append it here too.
_K3S_PINNED_IMAGES = (
    "ghcr.io/test-intelligence/testlookup/backend",
    "ghcr.io/test-intelligence/testlookup/frontend",
    "ghcr.io/test-intelligence/testlookup/mcp",
)
_K3S_PLACEHOLDER = "BUILD_TAG_PLACEHOLDER"

# Match a kustomize ``images:`` entry block:
#   - name: ghcr.io/test-intelligence/testlookup/backend
#     newName: registry.local:30500/testlookup/backend
#     newTag: BUILD_TAG_PLACEHOLDER
# Captures the image name and the newTag value on the line that follows
# (one or more lines down). Tolerant of intervening ``newName:`` /
# blank / comment lines so the layout in the overlay can evolve without
# breaking the guard. The non-greedy ``.*?`` + DOTALL is bounded by the
# next ``- name:`` or end-of-string via a positive lookahead — we want
# only the ``newTag:`` belonging to *this* image, not the one for the
# next image in the list.
_K3S_IMAGE_BLOCK_RE = re.compile(
    r"-\s*name:\s*(?P<name>\S+)"
    r"(?P<body>.*?)"
    r"(?=^\s*-\s*name:|\Z)",
    re.DOTALL | re.MULTILINE,
)
_K3S_NEW_TAG_RE = re.compile(
    r"^\s*newTag:\s*(?P<tag>\S+)\s*$",
    re.MULTILINE,
)


def _k3s_build_tag_placeholder() -> list[Violation]:
    """The K3s overlay's ``newTag:`` for every locally-built image
    must equal ``BUILD_TAG_PLACEHOLDER`` at rest. ``deploy-k3s.sh``
    maps the images onto a real tag in its own per-deploy render
    (k3ssetup/.render), and older versions substituted the tag
    in-place, so a hand edit or an interrupted old deploy could still
    leave a real timestamp committed by mistake.

    The existing ``k8s-image-pin-check`` CI guard already rejects the
    word ``latest``; this guard closes the matching hole for any other
    accidentally-committed substituted tag (e.g. ``build-20260518-013421``).
    """
    path = REPO_ROOT / _K3S_OVERLAY_REL
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")

    # Build a name → (newTag value, line number) map by walking the
    # ``images:`` block entries. Line numbers are best-effort: we record
    # the line of the ``newTag:`` match so the failure points at the
    # exact offender, not the top of the file.
    line_offsets: list[int] = [0]
    running = 0
    for ch in text:
        if ch == "\n":
            line_offsets.append(running + 1)
        running += 1

    def char_to_line(offset: int) -> int:
        """1-indexed line number for a character offset."""
        # Linear scan is fine — overlay file is < 500 lines.
        for i, start in enumerate(line_offsets):
            if start > offset:
                return i
        return len(line_offsets)

    violations: list[Violation] = []
    seen: dict[str, tuple[str, int]] = {}
    for block in _K3S_IMAGE_BLOCK_RE.finditer(text):
        name = block.group("name").strip()
        if name not in _K3S_PINNED_IMAGES:
            continue
        tag_match = _K3S_NEW_TAG_RE.search(block.group("body"))
        if not tag_match:
            # Missing newTag is a bug in the overlay shape — flag it so
            # nobody silently regresses to a floating tag.
            seen[name] = ("", char_to_line(block.start()))
            continue
        # Translate the match's offset back to the absolute file offset
        # so the line number points at the real ``newTag:`` line.
        abs_offset = block.start("body") + tag_match.start("tag")
        seen[name] = (tag_match.group("tag").strip(), char_to_line(abs_offset))

    for name in _K3S_PINNED_IMAGES:
        entry = seen.get(name)
        if entry is None:
            violations.append(Violation(
                path, 0,
                f"K3s overlay missing 'images:' entry for {name!r} — "
                "every locally-built image must be pinned to "
                f"{_K3S_PLACEHOLDER}",
            ))
            continue
        tag, line = entry
        if not tag:
            violations.append(Violation(
                path, line,
                f"{name!r} has no newTag — pin it to {_K3S_PLACEHOLDER} "
                "so deploy-k3s.sh substitutes it per-deploy",
            ))
            continue
        if tag != _K3S_PLACEHOLDER:
            violations.append(Violation(
                path, line,
                f"{name!r} newTag is {tag!r} — must be "
                f"{_K3S_PLACEHOLDER}. A previous deploy-k3s.sh "
                "run was likely killed mid-deploy before its trap "
                "could restore the placeholder. Reset with: "
                f"git checkout -- {_K3S_OVERLAY_REL}",
            ))
    return violations


_CAPABILITY_REGISTRY_REL = "backend/app/services/agent_capability_registry.py"
_AGENT_PLANNER_REL = "backend/app/services/agent_planner.py"
# Stage-order tuples in agent_planner.py. A workflow type added without being
# listed here would make the guard read fewer planned stages than exist, so the
# companion check below asserts this set still covers every _*_STAGES tuple.
_PLANNER_STAGE_TUPLES = (
    "_OFFLINE_STAGES", "_LIVE_STAGES", "_INVESTIGATION_STAGES", "_DEEP_STAGES",
)
_NON_PLANNED_EXECUTIONS = {"child_spawned", "on_demand", "runtime"}


def _string_tuple_assignments(tree: ast.Module) -> dict[str, set[str]]:
    """Every ``NAME = ("a", "b", ...)`` in a module, as {NAME: {values}}."""
    found: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        if not isinstance(node.value, (ast.Tuple, ast.List, ast.Set)):
            continue
        values = {
            elt.value for elt in node.value.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        }
        if values:
            found[target.id] = values
    return found


def _declared_capabilities(tree: ast.Module) -> dict[str, str]:
    """{stage_name: execution} for every ``_capability("name", ...)`` call."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name != "_capability" or not node.args:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        execution = "planned"
        for kw in node.keywords:
            if kw.arg == "execution" and isinstance(kw.value, ast.Constant):
                execution = str(kw.value.value)
        found[first.value] = execution
    return found


# -- Human review gate (architecture E8.6, section 8.3) ------------------------
_WORKFLOW_REL = "backend/app/agents/workflow.py"
_REVIEW_REQUEST_SERVICE_REL = "backend/app/services/review_request_service.py"
#: The report contracts section 8.1 names. REPORT_OUTPUT_SCHEMAS may grow; it
#: may not lose one of these, or runs producing it would pass unreviewed.
_REQUIRED_REPORT_CONTRACTS = frozenset({
    "PreliminarySummary", "AnalysisAgentOutput", "DecisionReportV1", "RefinedReport",
})
#: Calls that read AI report data in a route handler.
_REPORT_SOURCE_CALLS = frozenset({
    "get_run_intelligence", "get_run_mode_summary", "list_decision_report_versions",
    "normalize_summary_doc",
})
#: Calls that attach the review envelope (E8.3) or the release gate (E8.4).
_REVIEW_ENVELOPE_CALLS = frozenset({
    "review_envelope_for_run", "envelope_from_review", "_with_review",
    "_with_review_envelope", "apply_release_review_gate",
})
#: Backend report routes an MCP tool can call. `/intelligence/refresh` is not one.
_MCP_REPORT_PATH = re.compile(
    r"/api/v1/(?:runs/\{[^}]+\}/(?:intelligence|summary|decision-reports)"
    r"|release-readiness/\{[^}]+\}|agents/runs/\{[^}]+\}/summary)[\"']"
)
_ROUTE_DECORATORS = frozenset({"get", "post", "put", "patch", "delete", "api_route"})


def _capability_outputs(tree: ast.Module) -> dict[str, tuple[str, str]]:
    """{stage_name: (output, execution)} for every ``_capability("name", ...)`` call."""
    found: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name != "_capability" or not node.args:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        output, execution = "", "planned"
        for kw in node.keywords:
            if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                if kw.arg == "output":
                    output = kw.value.value
                elif kw.arg == "execution":
                    execution = kw.value.value
        found[first.value] = (output, execution)
    return found


def _frozenset_strings(tree: ast.Module, name: str) -> set[str] | None:
    """String members of ``NAME = frozenset({...})`` (annotated or not), or None."""
    for node in ast.walk(tree):
        target: ast.AST | None = None
        value: ast.AST | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        if not (isinstance(target, ast.Name) and target.id == name and value is not None):
            continue
        if isinstance(value, ast.Call) and value.args:
            value = value.args[0]
        if isinstance(value, (ast.Set, ast.Tuple, ast.List)):
            return {
                e.value for e in value.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            }
    return None


def _reviews_report_producers_create_review_request() -> list[Violation]:
    """Every report-producing capability reaches Finalize, which stages its review.

    A ReviewRequest exists only because Finalize stages one for the stages that
    completed and produced a report (E8.1). A capability that emits a report
    contract but is not planned in a workflow stage order never passes through
    Finalize, so its report would be distributed without anyone looking at it.
    Four things keep that chain intact, and each is checked:

    * REPORT_OUTPUT_SCHEMAS still names every report contract of section 8.1;
    * every capability whose output is one of them is planned in a stage order;
    * Finalize still asks ``report_stages`` and calls ``stage_run_review_request``;
    * ``report_stages`` still decides by the output contract (``is_report_producing``).
    """
    registry_path = REPO_ROOT / _CAPABILITY_REGISTRY_REL
    planner_path = REPO_ROOT / _AGENT_PLANNER_REL
    if not registry_path.exists():
        return []
    try:
        registry_tree = ast.parse(registry_path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []

    schemas = _frozenset_strings(registry_tree, "REPORT_OUTPUT_SCHEMAS")
    if schemas is None:
        return [Violation(
            registry_path, 0,
            "REPORT_OUTPUT_SCHEMAS not found -- this guard can no longer tell which "
            "capabilities produce reports",
        )]
    violations: list[Violation] = []
    for missing in sorted(_REQUIRED_REPORT_CONTRACTS - schemas):
        violations.append(Violation(
            registry_path, 0,
            f"report contract '{missing}' is missing from REPORT_OUTPUT_SCHEMAS -- runs "
            "producing it would pass without human review",
        ))

    planned: set[str] = set()
    if planner_path.exists():
        try:
            tuples = _string_tuple_assignments(ast.parse(planner_path.read_text(encoding="utf-8")))
        except SyntaxError:
            tuples = {}
        for name in _PLANNER_STAGE_TUPLES:
            planned |= tuples.get(name, set())
    for stage, (output, execution) in sorted(_capability_outputs(registry_tree).items()):
        if output in schemas and (execution != "planned" or stage not in planned):
            violations.append(Violation(
                registry_path, 0,
                f"capability '{stage}' produces report contract '{output}' but is not planned "
                f"in a workflow stage order (execution='{execution}') -- it never reaches "
                "Finalize, so no ReviewRequest is created for its report",
            ))

    required = (
        (REPO_ROOT / _WORKFLOW_REL, "review_request_service.report_stages(",
         "Finalize no longer asks which completed stages produced a report"),
        (REPO_ROOT / _WORKFLOW_REL, "review_request_service.stage_run_review_request(",
         "Finalize no longer stages a ReviewRequest for a report-producing run"),
        (REPO_ROOT / _REVIEW_REQUEST_SERVICE_REL, "is_report_producing(",
         "report_stages no longer decides by the capability's output contract"),
    )
    for path, needle, why in required:
        if not path.exists() or needle not in path.read_text(encoding="utf-8"):
            violations.append(Violation(path, 0, f"'{needle}' not found: {why}"))
    return violations


def _called_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def _decorated_with(fn: ast.AST, attrs: frozenset[str], owner: str | None = None) -> bool:
    for dec in getattr(fn, "decorator_list", []):
        target = dec.func if isinstance(dec, ast.Call) else dec
        if (
            isinstance(target, ast.Attribute)
            and target.attr in attrs
            and (owner is None or (isinstance(target.value, ast.Name) and target.value.id == owner))
        ):
            return True
    return False


def _reviews_report_consumers_carry_review_block() -> list[Violation]:
    """Every surface that hands out an AI report also hands out its review state.

    E8.3 added the review envelope to the report routes and E8.4 to the MCP
    tools, by hand. A route or tool added later against the same data would ship
    the report without saying it is an unreviewed draft. Two directions:

    * a FastAPI route handler that reads report data (``get_run_intelligence``,
      ``get_run_mode_summary``, decision-report versions, run summaries) must
      attach the envelope;
    * an MCP tool that calls a backend report route must append
      ``review_notice.review_lines``.
    """
    violations: list[Violation] = []
    routers = REPO_ROOT / "backend" / "app" / "routers"
    for path in sorted(routers.glob("*.py")) if routers.exists() else []:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            if not _decorated_with(fn, _ROUTE_DECORATORS):
                continue
            called = _called_names(fn)
            sources = called & _REPORT_SOURCE_CALLS
            if sources and not called & _REVIEW_ENVELOPE_CALLS:
                violations.append(Violation(
                    path, fn.lineno,
                    f"route '{fn.name}' returns AI report data ({', '.join(sorted(sources))}) "
                    "without the review envelope",
                ))

    tools = REPO_ROOT / "mcp" / "tools"
    for path in sorted(tools.glob("*.py")) if tools.exists() else []:
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            if not _decorated_with(fn, frozenset({"tool"}), owner="mcp"):
                continue
            body = ast.get_source_segment(text, fn) or ""
            if _MCP_REPORT_PATH.search(body) and "review_notice.review_lines(" not in body:
                violations.append(Violation(
                    path, fn.lineno,
                    f"MCP tool '{fn.name}' returns an AI report without review_state",
                ))
    return violations


_AGENT_CATALOG_REL = "backend/app/services/agent_catalog.py"


def _agents_catalog_schema_complete() -> list[Violation]:
    """Every registered capability's input schema names a real model.

    The agent catalog (E1.1) publishes each capability's input JSON Schema and
    generates its invoke wrapper from the model the registry names. Many of
    those names were labels with nothing behind them -- ``TestRun`` is an ORM
    row, ``InvestigationPlanV1`` exists nowhere -- so the catalog could only
    offer a ``SubjectRef`` for them. A ratchet: the labels that exist today are
    baselined; a new capability must name a model defined in one of the
    modules ``agent_catalog.CATALOG_SCHEMA_MODULES`` lists.
    """
    registry_path = REPO_ROOT / _CAPABILITY_REGISTRY_REL
    catalog_path = REPO_ROOT / _AGENT_CATALOG_REL
    if not registry_path.exists():
        return []
    if not catalog_path.exists():
        return [Violation(
            registry_path, 0,
            f"{_AGENT_CATALOG_REL} is missing -- registered capabilities have no "
            "catalog entry and no invoke wrapper",
        )]
    try:
        registry_tree = ast.parse(registry_path.read_text(encoding="utf-8"))
        catalog_tree = ast.parse(catalog_path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []

    modules = _string_tuple_assignments(catalog_tree).get("CATALOG_SCHEMA_MODULES")
    if not modules:
        return [Violation(
            catalog_path, 0,
            "CATALOG_SCHEMA_MODULES not found -- this guard cannot tell where input models live",
        )]
    violations: list[Violation] = []
    models: set[str] = set()
    for module in sorted(modules):
        module_path = REPO_ROOT / "backend" / (module.replace(".", "/") + ".py")
        if not module_path.exists():
            violations.append(Violation(
                catalog_path, 0, f"CATALOG_SCHEMA_MODULES names '{module}', which does not exist",
            ))
            continue
        try:
            module_tree = ast.parse(module_path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        models |= {node.name for node in module_tree.body if isinstance(node, ast.ClassDef)}

    calls: list[ast.Call] = []
    for node in ast.walk(registry_tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        first = node.args[0]
        if name == "_capability" and isinstance(first, ast.Constant) and isinstance(first.value, str):
            calls.append(node)
    for call in sorted(calls, key=lambda c: c.lineno):
        stage = call.args[0].value  # type: ignore[attr-defined]
        inputs = next(
            (
                kw.value.value for kw in call.keywords
                if kw.arg == "inputs" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
            ),
            "",
        )
        model = inputs[:-2] if inputs.endswith("[]") else inputs
        if model not in models:
            violations.append(Violation(
                registry_path, call.lineno,
                f"capability '{stage}' declares input schema '{inputs}' but no model of that "
                "name is defined in CATALOG_SCHEMA_MODULES -- its catalog entry publishes no "
                "input schema and its invoke wrapper accepts only a SubjectRef",
            ))
    return violations


def _agents_capability_has_executor() -> list[Violation]:
    """Every declared capability has something that actually runs it.

    ``defect_commander`` sat in the registry with ``permission="mutating"`` and
    ``dependencies=("root_cause_analysis",)`` -- reading exactly like a pipeline
    stage -- while appearing in no workflow's stage order. It had never written
    a single ``agent_stage_results`` row on the deployment. Nothing was wrong
    with the agent; it runs on demand via ``POST /api/v1/agents/defect-command``.
    What was wrong was the record, which described a stage nobody plans.

    The rule has two directions, and both matter:

    * a capability that says ``execution="planned"`` must appear in a stage
      order, or it is describing a stage that never runs;
    * a capability that appears in a stage order must NOT claim to be
      ``on_demand`` / ``child_spawned`` / ``runtime``, or the declaration is
      lying in the other direction.
    """
    registry_path = REPO_ROOT / _CAPABILITY_REGISTRY_REL
    planner_path = REPO_ROOT / _AGENT_PLANNER_REL
    if not registry_path.exists() or not planner_path.exists():
        return []
    try:
        registry_tree = ast.parse(registry_path.read_text(encoding="utf-8"))
        planner_tree = ast.parse(planner_path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []

    capabilities = _declared_capabilities(registry_tree)
    tuples = _string_tuple_assignments(planner_tree)
    planned: set[str] = set()
    for name in _PLANNER_STAGE_TUPLES:
        planned |= tuples.get(name, set())

    # Fail loudly rather than silently reading an empty plan: an empty `planned`
    # would report every capability as an orphan, and a renamed tuple would make
    # this guard quietly stop covering a whole workflow type.
    missing_tuples = [n for n in _PLANNER_STAGE_TUPLES if n not in tuples]
    if missing_tuples:
        return [Violation(
            planner_path, 0,
            f"stage-order tuple(s) {missing_tuples} not found — this guard reads "
            "the planner by name and has lost sight of a workflow type",
        )]

    violations: list[Violation] = []
    for stage, execution in sorted(capabilities.items()):
        if execution == "planned" and stage not in planned:
            violations.append(Violation(
                registry_path, 0,
                f"capability '{stage}' declares execution='planned' but no workflow "
                "stage order contains it — it describes a stage nothing runs; give "
                "it an executor or declare execution='on_demand'/'child_spawned'/'runtime'",
            ))
        elif execution in _NON_PLANNED_EXECUTIONS and stage in planned:
            violations.append(Violation(
                registry_path, 0,
                f"capability '{stage}' declares execution='{execution}' but a workflow "
                "stage order plans it — the declaration contradicts the planner",
            ))
    return violations


def _agents_routing_metadata_populated() -> list[Violation]:
    """``analysis_router.classify_test`` must populate a ``_routing``
    dict on every return so per-test rows carry mode-used /
    fallback-from / fallback-reason. Without it, the UI cannot
    explain why a given test was classified by rules vs. LLM."""
    path = REPO_ROOT / "backend" / "app" / "services" / "analysis_router.py"
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    if '"_routing"' not in text and "_routing'" not in text:
        return [Violation(
            path, 0,
            "analysis_router.classify_test does not assign _routing — "
            "decision traceability contract is broken",
        )]
    return []


# ── AI prompt-manifest guard (AI-F2) ─────────────────────────────────────────
# Every LLM prompt is registered in backend/app/services/prompt_registry.py
# (MCP templates in mcp/prompts/templates.py::PROMPT_TEMPLATES) and pinned —
# sha256(text)[:12] + version — in prompt_manifest.json. A prompt edit without
# a deliberate manifest bump fails here; a manifest bump without a fresh
# eval-gate attestation (prompt_manifest_eval.json) also fails here. This is
# the CI blocker that makes "no prompt change ships without an eval run" real.
# Stdlib-only mirror of app.services.prompt_registry's checks: sources are
# parsed via ast, never imported.

_PROMPT_REGISTRY_PATH = REPO_ROOT / "backend" / "app" / "services" / "prompt_registry.py"
_PROMPT_MANIFEST_PATH = REPO_ROOT / "backend" / "app" / "services" / "prompt_manifest.json"
_PROMPT_ATTESTATION_PATH = REPO_ROOT / "backend" / "app" / "services" / "prompt_manifest_eval.json"
_MCP_PROMPT_TEMPLATES_PATH = REPO_ROOT / "mcp" / "prompts" / "templates.py"
_EVAL_ATTESTATION_WATCHED_PATHS = (
    "backend/app/services/llm_factory.py",
    "backend/app/services/model_router.py",
    "backend/app/services/agent_capability_registry.py",
    "backend/app/agents/reviewer_agent.py",
)
_PROMPT_HASH_LEN = 12
_PROMPT_ATTEST_HINT = (
    "cd backend && python -m app.services.prompt_registry --write-manifest && "
    "python -m app.services.prompt_registry --attest <change-id> "
    "(add --offline without a live DB)"
)


def _prompt_content_hash(text: str) -> str:
    """MUST mirror app.services.prompt_registry.content_hash."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_PROMPT_HASH_LEN]


def _prompt_manifest_digest(prompts: dict) -> str:
    """MUST mirror app.services.prompt_registry.manifest_digest."""
    canonical = json.dumps(prompts, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _eval_attestation_watched_sources(repo_root: Optional[Path] = None) -> dict[str, str]:
    root = repo_root or REPO_ROOT
    return {
        relative: (
            hashlib.sha256(
                (root / relative).read_text(encoding="utf-8").encode("utf-8")
            ).hexdigest()
            if (root / relative).exists()
            else "missing"
        )
        for relative in _EVAL_ATTESTATION_WATCHED_PATHS
    }


def _extract_registry_prompts(path: Path) -> tuple[dict, list[tuple[int, str]]]:
    """``{id: {"version", "content_hash", "line"}}`` from ``_register(...)`` calls."""
    prompts: dict = {}
    problems: list[tuple[int, str]] = []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError) as exc:
        return {}, [(0, f"cannot parse prompt registry: {exc}")]
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_register"
        ):
            continue
        try:
            pid = ast.literal_eval(node.args[0])
            version = int(ast.literal_eval(node.args[1]))
            text = ast.literal_eval(node.args[2])
        except (ValueError, TypeError, IndexError):
            problems.append((
                node.lineno,
                "_register(...) call is not fully literal — the manifest "
                "guard cannot hash it; keep prompt texts as plain string "
                "literals",
            ))
            continue
        prompts[pid] = {
            "version": version,
            "content_hash": _prompt_content_hash(str(text)),
            "line": node.lineno,
        }
    if not prompts and not problems:
        problems.append((0, "no _register(...) calls found in the prompt registry"))
    return prompts, problems


def _extract_mcp_prompts(path: Path) -> tuple[dict, list[tuple[int, str]]]:
    """``{id: {"version", "content_hash", "line"}}`` from ``PROMPT_TEMPLATES``."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError) as exc:
        return {}, [(0, f"cannot parse MCP prompt templates: {exc}")]
    templates: dict = {}
    versions: dict = {}
    line = 0
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]
            value = node.value
        else:
            continue
        if value is None:
            continue
        try:
            if "PROMPT_TEMPLATES" in names:
                templates = dict(ast.literal_eval(value))
                line = node.lineno
            elif "PROMPT_TEMPLATE_VERSIONS" in names:
                versions = dict(ast.literal_eval(value))
        except (ValueError, TypeError):
            return {}, [(node.lineno, "PROMPT_TEMPLATES is not a literal dict")]
    if not templates:
        return {}, [(0, "no PROMPT_TEMPLATES dict found in MCP templates module")]
    return {
        pid: {
            "version": int(versions.get(pid, 1)),
            "content_hash": _prompt_content_hash(str(text)),
            "line": line,
        }
        for pid, text in templates.items()
    }, []


def _ai_prompt_manifest_sync(
    registry_path: Optional[Path] = None,
    manifest_path: Optional[Path] = None,
    attestation_path: Optional[Path] = None,
    mcp_path: Optional[Path] = None,
) -> list[Violation]:
    registry_path = registry_path or _PROMPT_REGISTRY_PATH
    manifest_path = manifest_path or _PROMPT_MANIFEST_PATH
    attestation_path = attestation_path or _PROMPT_ATTESTATION_PATH
    mcp_path = mcp_path or _MCP_PROMPT_TEMPLATES_PATH

    violations: list[Violation] = []

    current: dict = {}
    reg_prompts, reg_problems = _extract_registry_prompts(registry_path)
    for line, msg in reg_problems:
        violations.append(Violation(registry_path, line, msg))
    current.update({pid: (entry, registry_path) for pid, entry in reg_prompts.items()})

    if mcp_path.exists():
        mcp_prompts, mcp_problems = _extract_mcp_prompts(mcp_path)
        for line, msg in mcp_problems:
            violations.append(Violation(mcp_path, line, msg))
        current.update({pid: (entry, mcp_path) for pid, entry in mcp_prompts.items()})

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        pinned = manifest["prompts"]
        assert isinstance(pinned, dict)
    except (OSError, ValueError, KeyError, AssertionError) as exc:
        violations.append(Violation(
            manifest_path, 0,
            f"prompt manifest missing/unreadable ({exc}) — {_PROMPT_ATTEST_HINT}",
        ))
        return violations

    for pid, (entry, src_path) in sorted(current.items()):
        pin = pinned.get(pid)
        if pin is None:
            violations.append(Violation(
                src_path, entry["line"],
                f"prompt {pid!r} is not pinned in the manifest — {_PROMPT_ATTEST_HINT}",
            ))
            continue
        if pin.get("content_hash") != entry["content_hash"]:
            violations.append(Violation(
                src_path, entry["line"],
                f"prompt {pid!r} text drifted from the manifest (hash "
                f"{entry['content_hash']} != pinned {pin.get('content_hash')}). "
                f"Bump its version, then: {_PROMPT_ATTEST_HINT}",
            ))
        elif pin.get("version") != entry["version"]:
            violations.append(Violation(
                src_path, entry["line"],
                f"prompt {pid!r} version {entry['version']} != pinned "
                f"{pin.get('version')} — {_PROMPT_ATTEST_HINT}",
            ))
    for pid in sorted(pinned):
        if pid not in current:
            violations.append(Violation(
                manifest_path, 0,
                f"manifest pins {pid!r} but no such prompt is registered "
                f"(stale entry) — {_PROMPT_ATTEST_HINT}",
            ))

    # Attestation: the manifest digest must carry a green eval-gate run.
    digest = _prompt_manifest_digest(pinned)
    try:
        attestation = json.loads(attestation_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        violations.append(Violation(
            attestation_path, 0,
            f"eval-gate attestation missing/unreadable ({exc}) — a prompt-"
            f"manifest change requires an eval run: {_PROMPT_ATTEST_HINT}",
        ))
        return violations
    if attestation.get("manifest_digest") != digest:
        violations.append(Violation(
            attestation_path, 0,
            "prompt manifest changed WITHOUT a fresh eval-gate attestation "
            f"(attested digest {str(attestation.get('manifest_digest'))[:12]}… != "
            f"current {digest[:12]}…) — {_PROMPT_ATTEST_HINT}",
        ))
    watched_sources = _eval_attestation_watched_sources()
    if attestation.get("watched_sources") != watched_sources:
        violations.append(Violation(
            attestation_path, 0,
            "model routing or reviewer sources changed WITHOUT a fresh eval-gate "
            f"attestation — {_PROMPT_ATTEST_HINT}",
        ))
    if attestation.get("verdict") != "pass":
        violations.append(Violation(
            attestation_path, 0,
            f"attested eval-gate verdict is {attestation.get('verdict')!r}, not "
            "pass — the prompt change did not clear the eval gate; fix the "
            "regression (or re-baseline deliberately) and re-attest",
        ))
    return violations


# ── Registry ─────────────────────────────────────────────────────────────────

# ── repo.no-gitignored-source ────────────────────────────────────────────────
#
# `.gitignore` used to carry broad security globs — `*credentials*`,
# `*secrets*`, `*api_key*`, `*apikey*` — that matched at every depth and did
# not care about file type, so they also matched ordinary source. Since
# 2026-11-12 it names secret files by name and shape instead; this guard stays
# so that a future broad pattern cannot swallow source again.
#
# The broad globs cost real incidents twice:
#
#   1. A regression test named ``test_no_shared_default_credentials.py`` was
#      silently excluded. ``git add`` printed a hint and committed everything
#      else, so a security fix landed UNGUARDED.
#   2. A production module named ``project_credentials_service.py`` — the one
#      ``routers/projects.py`` imports — was excluded the same way. Had that
#      commit gone through unchecked, ``main`` would have carried a router
#      importing a file that is not in the repository.
#
# Both were caught by hand, by remembering to run ``git check-ignore``. This
# guard is that habit, automated.
#
# ``git check-ignore`` is the authority — reimplementing gitignore matching is
# how a guard ends up disagreeing with the thing it guards.

# ``backend/tests`` and ``frontend/tests`` are NOT optional here. Incident 1
# above was a TEST file — ``test_no_shared_default_credentials.py`` — and a
# roots tuple covering only application code misses the exact case that
# motivated this guard. Verified: with ``backend/tests`` absent, recreating
# incident 1 did not trip the gate.
_SOURCE_ROOTS = (
    "backend/app", "backend/tests", "backend/scripts", "backend/migrations",
    "frontend/src", "frontend/tests",
    "cli", "mcp", "client", "scripts",
)
_SOURCE_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".jsx", ".java", ".go", ".sql"}
_SOURCE_SKIP_DIRS = {
    "__pycache__", "node_modules", ".venv", "venv", "dist", "build", "target",
    ".mypy_cache", ".pytest_cache", ".ruff_cache",
}

_GITIGNORED_SOURCE_HINT = (
    "Rename the file so it no longer matches the pattern (that is what "
    "project_credentials_service.py -> project_access_revocation_service.py "
    "was), or narrow the glob in .gitignore if it is genuinely too broad. "
    "Never reach for `git add -f`: the next person to add the file will not "
    "know to."
)


def _source_candidates() -> list[str]:
    """Repo-relative POSIX paths of the source files worth checking."""
    out: list[str] = []
    for root in _SOURCE_ROOTS:
        base = REPO_ROOT / root
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in _SOURCE_SUFFIXES:
                continue
            if _SOURCE_SKIP_DIRS & set(path.parts):
                continue
            out.append(path.relative_to(REPO_ROOT).as_posix())
    return out


def _git_tracked(paths: Iterable[str]) -> set[str]:
    """The subset of ``paths`` git already tracks."""
    proc = subprocess.run(
        ["git", "ls-files", "-z", "--"],
        cwd=REPO_ROOT, capture_output=True,
    )
    if proc.returncode != 0:
        return set()
    tracked = set(proc.stdout.decode("utf-8", "replace").split("\0"))
    return {p for p in paths if p in tracked}


def _repo_no_gitignored_source() -> list[Violation]:
    # Local-only files (scripts/local-only-paths.txt) are ignored ON PURPOSE:
    # maintainers keep them on disk, out of git. They are not "source that git
    # add would silently drop".
    local_only = _local_only_patterns()
    candidates = [
        path for path in _source_candidates()
        if not _matches_local_only(path, local_only)
    ]

    # Fail-open check. If the scan finds nothing, "no violations" would mean
    # "the walk broke", not "the tree is clean" — the same shape as a check
    # that reports OK because it could not look.
    if len(candidates) < 100:
        return [Violation(
            REPO_ROOT / ".gitignore", 0,
            f"the source scan found only {len(candidates)} files; the guard "
            "cannot have looked properly, so a pass here would be meaningless",
        )]

    # ``--no-index`` asks the question that matters: does the PATH match an
    # ignore pattern? Without it, git answers "no" for anything already
    # tracked, and CI — where every file is tracked — could never fail.
    #
    # ``-c core.ignorecase=false`` pins the ANSWER to the one CI gets. A Windows
    # checkout sets ``core.ignorecase = true``, so git matched the lowercase
    # glob ``*apikey*`` against camelCase source like ``ApiKeysPage.tsx``;
    # case-sensitive Linux CI did not. The same tree therefore failed the gate
    # locally and passed it in CI — five violations that only existed on one
    # platform. A guard whose verdict depends on the developer's filesystem
    # teaches people to ignore it. CI is the authority, so ask CI's question.
    proc = subprocess.run(
        ["git", "-c", "core.ignorecase=false",
         "check-ignore", "--stdin", "-v", "--no-index"],
        cwd=REPO_ROOT,
        # BYTES, deliberately. On Windows a TEXT stdin translates "\n" into
        # "\r\n", git takes the CR as part of the filename, and every answer
        # comes back wrong. This cost a full round of bogus measurements.
        input=b"\n".join(p.encode() for p in candidates),
        capture_output=True,
    )
    # 0 = something matched, 1 = nothing matched. Anything else is git
    # failing, which must not read as "clean".
    if proc.returncode not in (0, 1):
        return [Violation(
            REPO_ROOT / ".gitignore", 0,
            "git check-ignore failed "
            f"({proc.stderr.decode('utf-8', 'replace').strip()[:200]}) — "
            "the guard could not look, which is not the same as a pass",
        )]

    matches: list[tuple[str, str]] = []
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        rule, sep, path = line.rpartition("\t")
        if sep:
            matches.append((path, rule))

    tracked = _git_tracked(p for p, _ in matches)
    violations: list[Violation] = []
    for path, rule in sorted(matches):
        if path in tracked:
            message = (
                f"source file matches the ignore rule `{rule}` — it survives "
                "only because it is already tracked. Delete-and-recreate, or "
                "any tool that re-adds it, loses it silently"
            )
        else:
            message = (
                f"UNTRACKED source file matches the ignore rule `{rule}` — "
                "`git add` will skip it and your commit will land without it"
            )
        violations.append(Violation(REPO_ROOT / path, 0, message))

    # The COMMIT's verdict, beside the TREE's. The pass above asks CI's
    # case-sensitive question, so the tree passes or fails the same everywhere.
    # But `git add` on THIS checkout uses this checkout's case rule: on Windows
    # (core.ignorecase = true) `*apikey*` matched a NEW `ApiKeysPage.test.tsx`,
    # CI's question said "not ignored", the gate passed, and `git add -A`
    # silently left the file out of the UX redesign P5 commit. So: untracked
    # files only (a tracked file is past that risk), asked the way this
    # checkout's git asks. On Linux the two answers agree and nothing new is
    # reported, so CI's verdict is unchanged.
    flagged = {path for path, _ in matches}
    tracked_now = _git_tracked(candidates)
    untracked = [p for p in candidates if p not in tracked_now and p not in flagged]
    if untracked:
        local = subprocess.run(
            ["git", "check-ignore", "--stdin", "-v", "--no-index"],
            cwd=REPO_ROOT,
            input=b"\n".join(p.encode() for p in untracked),  # bytes: see above
            capture_output=True,
        )
        if local.returncode not in (0, 1):
            violations.append(Violation(
                REPO_ROOT / ".gitignore", 0,
                "git check-ignore (this checkout's case rule) failed — the "
                "guard could not look, which is not the same as a pass",
            ))
        else:
            asked = set(untracked)
            for line in local.stdout.decode("utf-8", "replace").splitlines():
                rule, sep, path = line.rpartition("\t")
                if sep and path in asked:
                    violations.append(Violation(
                        REPO_ROOT / path, 0,
                        f"UNTRACKED source file is ignored by THIS checkout's git "
                        f"(`{rule}`, core.ignorecase) though not on CI — `git add` "
                        "here skips it and the commit lands without it",
                    ))
    return violations


# ── repo.dockerignore-covers-pytest-scratch ──────────────────────────────────
#
# pytest creates its ``--basetemp`` roots owner-only on Windows. The container
# build's context walk cannot stat them, so a single leftover scratch directory
# fails the image build outright:
#
#   copier: get: getting extended attributes for "/.pytest_cache_t0":
#   listing extended attributes of "/.pytest_cache_t0": permission denied
#
# Each ``.dockerignore`` grew one pattern per incident — ``.pytest_cache/``,
# then ``.pytest_tmp*/`` (underscore basetemps), then ``.pytest-*/`` (hyphen
# basetemps). Every one of those was written AFTER a build had already broken,
# and each covered only the spelling that broke it. On 2026-09-18
# ``.pytest_cache_t0`` — underscore, but a *cache* rather than a *tmp* — slipped
# past all three and failed the mcp image build.
#
# Matching the literal patterns would re-make the same mistake at guard level.
# This guard asserts BEHAVIOUR: every scratch directory name pytest can produce
# must be excluded by *some* declared pattern. It also folds in whatever
# variants are actually sitting in the working tree right now, so a session that
# invents a fourth spelling trips the gate instead of the next build.
_DOCKERIGNORE_CONTEXTS = ("backend", "frontend", "mcp")

# Spellings that have each cost a broken build, plus the shapes adjacent to
# them. Hard-coded so the guard can never pass vacuously on a clean tree.
_PYTEST_SCRATCH_NAMES = (
    ".pytest_cache",
    ".pytest_cache_t0",
    ".pytest_cache_t23",
    ".pytest_tmp",
    ".pytest_tmp_ui003_full",
    ".pytest-tmp-m10",
    ".pytest-cache-m10",
)

_DOCKERIGNORE_PYTEST_HINT = (
    "Widen the pattern to cover the whole class rather than the one spelling "
    "that broke — `.pytest*/` and `**/.pytest*/` match every basetemp and "
    "cache root pytest produces. Adding a fourth exact spelling only moves the "
    "next failure."
)


def _dockerignore_patterns(path: Path) -> list[str]:
    """Declared patterns, comments and blank lines removed.

    The files are CRLF on this repo; podman strips the carriage return itself
    (verified 2026-09-18 against an LF/CRLF pair on a synthetic context), but
    the guard must strip it too. ``str.strip()`` removes it as ordinary
    whitespace; a pattern that kept one would match nothing, silently.
    """
    out: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.append(line)
    return out


def _excludes_dir(patterns: list[str], name: str) -> bool:
    """Does any pattern exclude a directory called ``name`` at any depth?"""
    for pattern in patterns:
        if pattern.startswith("!"):
            continue
        candidate = pattern.rstrip("/")
        if candidate.startswith("**/"):
            candidate = candidate[3:]
        if fnmatch.fnmatch(name, candidate):
            return True
    return False


# ── repo.no-repo-relative-basetemp ───────────────────────────────────────────
#
# pytest already writes ``tmp_path`` under the system temp and rotates it down
# to the last three runs. Overriding that with a repo-relative ``--basetemp``
# buys nothing and costs a directory per run that nothing ever deletes: on
# 2026-09-20 the working tree held 186 ``.pytest*`` roots at the repo root
# alone, and k3ssetup/deploy-k3s.sh refused to build from it because
# ignored files still enter the Docker build context. Worse, pytest creates
# those roots owner-only on Windows, so they are unreadable to git — they hide
# from ``git status`` entirely — and to the image build's context walk.
#
# Four ``.dockerignore`` patterns and one ``.gitignore`` pattern were each
# widened after a build or a deploy had already broken on a spelling the
# previous one missed. This guard removes the thing being spelled.
#
# Scope is INVOCATIONS, not prose. qa/ defect reports and CHANGELOG entries
# describe the historical bug and must keep saying ``--basetemp``; so must the
# ignore machinery and the DEVELOPER_GUIDE row that explain why the patterns
# exist.
_BASETEMP_FLAG = re.compile(r"--basetemp(?:=|\b)")
_BASETEMP_SCOPES = ("scripts/", "architecture/", ".github/", "backend/", "cli/",
                    "mcp/", "client/", "frontend/", "k3ssetup/")
_BASETEMP_SUFFIXES = {".py", ".sh", ".md", ".yml", ".yaml"}
# The ignore machinery and the guard's own tests NAME the flag, they do not run
# it, so they are exempt. The other evidence archives need no entry here and
# must not get one: ``qa/`` and root-level files like ``CHANGELOG.md`` are not
# under _BASETEMP_SCOPES, so they are never candidates in the first place. An
# exemption for them would be dead code that no test can exercise — which is
# how the first draft of this guard shipped, and mutation testing caught it.
_BASETEMP_EXEMPT_FILES = {
    "architecture/DEVELOPER_GUIDE.md",
    "scripts/quality_gate.py",
    "scripts/test_quality_gate.py",
    "scripts/clean_scratch.sh",
    "scripts/test_clean_scratch.py",
}
_BASETEMP_HINT = (
    "Delete the --basetemp argument. pytest's default basetemp lives under the "
    "system temp, is unique per run (so concurrent suites cannot clobber each "
    "other) and is rotated down to the last three runs — which is exactly what "
    "the unique suffixes on the old repo-relative paths were emulating, without "
    "leaving 186 undeletable directories in the working tree. If a run genuinely "
    "needs its scratch on a specific volume, pass an ABSOLUTE path outside the "
    "repository."
)


def _repo_no_repo_relative_basetemp() -> list[Violation]:
    """No tracked command tells pytest to write its scratch inside the repo."""
    proc = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=False,
    )
    if proc.returncode != 0:
        return [Violation(REPO_ROOT / ".gitignore", 0,
                          "git ls-files failed; the guard could not look")]
    tracked = [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]

    candidates = [
        rel for rel in tracked
        if rel.startswith(_BASETEMP_SCOPES)
        and Path(rel).suffix in _BASETEMP_SUFFIXES
        and rel not in _BASETEMP_EXEMPT_FILES
    ]

    # Fail loud, not open: an empty candidate set would pass the whole tree.
    if len(candidates) < 50:
        return [Violation(REPO_ROOT / ".gitignore", 0,
                          f"only {len(candidates)} files were scanned; the "
                          "guard cannot have looked properly")]

    violations: list[Violation] = []
    for rel in candidates:
        path = REPO_ROOT / rel
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "--basetemp" not in text:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if _BASETEMP_FLAG.search(line):
                violations.append(Violation(
                    path, number,
                    "--basetemp points pytest scratch into the repository",
                ))
    return violations


def _repo_dockerignore_covers_pytest_scratch() -> list[Violation]:
    """Every build context excludes every pytest scratch-directory spelling."""
    names = list(_PYTEST_SCRATCH_NAMES)
    # Fold in anything actually on disk, so a new spelling is caught here
    # rather than by the next person whose build dies.
    for found in REPO_ROOT.glob("**/.pytest*"):
        try:
            if found.is_dir() and found.name not in names:
                names.append(found.name)
        except OSError:
            # Owner-only scratch dirs can refuse even is_dir(). The name is
            # what matters, and a name we cannot stat is exactly the kind that
            # breaks the build — keep it.
            if found.name not in names:
                names.append(found.name)

    violations: list[Violation] = []
    for context in _DOCKERIGNORE_CONTEXTS:
        path = REPO_ROOT / context / ".dockerignore"
        if not path.exists():
            continue
        patterns = _dockerignore_patterns(path)
        for name in sorted(names):
            if not _excludes_dir(patterns, name):
                violations.append(Violation(
                    path, 0,
                    f"no pattern excludes the pytest scratch directory "
                    f"`{name}` — a leftover one fails the image build's "
                    f"context walk with a permission-denied stat",
                ))
    return violations


# ── Every test suite is executed by CI (re-audit N2) ─────────────────────────
#
# The MCP server's suite (100+ tests, including the principal-isolation tests
# for the auth gate that became its security boundary) was collected by
# nothing: the `mcp-test` job only `ast.parse`d the files. The SDK/CLI suites,
# the Java SDK and the Go SDK had each shipped the same gap before, one at a
# time, and each was closed by adding a job after a defect got through.
# This guard asks the question once for the whole tree: every tracked test
# suite must be run by a workflow step.
#
# Stdlib only (the quality-gate job installs no PyYAML), so the workflows are
# read textually: jobs, their `defaults.run.working-directory`, steps, each
# step's `working-directory` and `run` text, and `cd <dir>` inside a script.

_TEST_FILE_NAME = re.compile(
    r"(^test_[^/]*\.py$|^[^/]*_test\.py$"
    r"|\.(test|spec)\.(ts|tsx|js|jsx|mjs|cjs)$"
    r"|Test\.java$|_test\.go$)"
)
_TEST_DIR_NAMES = {"tests", "test", "__tests__"}
# Anchored at the INVOKED program: `pip install pytest` names pytest too, and
# with no path argument it would read as "run every suite under the root".
# Leading `VAR=value ` assignments are skipped one at a time in
# _invokes_test_runner, not by a repeated group in front of the program
# pattern, which CodeQL flagged as exponential backtracking (py/redos).
_ENV_ASSIGNMENT = re.compile(r"[A-Z_][A-Z0-9_]*=\S*\s+")
_TEST_RUNNER = re.compile(
    r"(?:python3?(?:\.\d+)?\s+-m\s+pytest\b|pytest\b|go\s+test\b"
    r"|mvn\b.*\stest\b|npm\s+(?:run\s+)?test\b|node\s+--test\b"
    r"|npx\s+(?:vitest|playwright\s+test)\b|vitest\b|gradle\b.*\stest\b)"
)


def _invokes_test_runner(command: str) -> bool:
    """Does ``command`` run a test runner, after any leading ``VAR=value`` assignments?"""
    position = 0
    while assignment := _ENV_ASSIGNMENT.match(command, position):
        position = assignment.end()
    return _TEST_RUNNER.match(command, position) is not None
_PATHLIKE_TOKEN = re.compile(r"(/|\.(py|mjs|cjs|js|ts|tsx)$)")

# Suites CI deliberately does not run, with the reason. Prefix match on the
# unit path. Keep this list short and every entry justified.
_SUITES_NOT_RUN_IN_CI: dict[str, str] = {
    "frontend/tests": (
        "Playwright e2e against a LIVE deployment (`make test-e2e`); "
        "needs a running stack and credentials. The ci-e2e subset runs in "
        "CI, and the docs-diagram subset runs in docs-diagram-render."
    ),
    "client/examples/": (
        "sample projects users copy; their tests exercise a published SDK "
        "against a running server, and are not tests of this repo"
    ),
}


def _test_units(tracked: Iterable[str]) -> set[str]:
    """Collapse tracked test files into suites ("units").

    A file inside a directory named ``tests``/``test``/``__tests__`` belongs to
    its TOPMOST such directory; any other test file is its own unit. Python
    files named ``test_*.py`` count only inside a test directory or under
    ``scripts/``: ``backend/app/routers/test_runs.py`` is product code about
    test runs, and ``backend/test_db.py`` is a manual script.
    """
    units: set[str] = set()
    for path in tracked:
        parts = path.split("/")
        if not _TEST_FILE_NAME.search(parts[-1]) or parts[-1] == "conftest.py":
            continue
        test_dir = next(
            (i for i, part in enumerate(parts[:-1]) if part in _TEST_DIR_NAMES),
            None,
        )
        if test_dir is not None:
            units.add("/".join(parts[: test_dir + 1]))
        elif parts[-1].endswith(".py") and parts[0] != "scripts":
            continue
        else:
            units.add(path)
    return units


# A suite is RUN only if its failure can fail the build (QA-B45-P3): a step or
# job that can never execute (`if: false`), whose failure is ignored
# (`continue-on-error: true`), or a command whose exit status is thrown away
# (`|| true`, `; true`, `set +e` earlier in the script) runs nothing that gates.
_LITERAL_FALSE = {"false", "0", "null", "''", '""'}
# The right-hand side of `||` that still fails the step.
_KEEPS_FAILURE = re.compile(r"\bexit\s+(?:[1-9]|\$)|\bfalse\b|\breturn\s+[1-9]")


def _yaml_expression(value: str) -> str:
    """The expression inside a YAML scalar: comment, quotes and ``${{ }}`` removed."""
    value = re.sub(r"\s+#.*$", "", value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1].strip()
    wrapped = re.fullmatch(r"\$\{\{(.*)\}\}", value)
    if wrapped:
        value = wrapped.group(1).strip()
    return value.lower()


_EXPR_TOKEN = re.compile(
    r"\s*(?:(\|\||&&|==|!=|!|\(|\)|,)|('(?:[^']|'')*')|(-?\d+(?:\.\d+)?)|([a-z_][a-z0-9_.\-*]*))"
)
_UNKNOWN = object()   # a value no static reading can know (env.X, matrix.Y, a function)
_EVENT = object()     # github.event_name
_NULL = object()


def _truth(value: object) -> Optional[bool]:
    """GitHub truthiness: false, 0, '' and null are false. None = undecidable."""
    if value is _UNKNOWN or value is _EVENT:
        return None
    if value is _NULL:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value != 0
    if isinstance(value, str):
        return value != ""
    return None


class _Expr:
    """A GitHub Actions expression, decided statically where it can be
    (QA-B45-R2-2): literals, ``!``, ``&&``, ``||``, ``==``/``!=`` and
    parentheses. ``github.event_name`` compared with a string is decided
    against the workflow's own triggers when they are known. Every other
    context value or function (``env.X``, ``matrix.Y``, ``always()``) is
    undecidable. Three-valued: True, False, or None."""

    def __init__(self, text: str, events: Optional[set[str]]) -> None:
        self.toks: list[tuple[str, object]] = []
        pos = 0
        while text[pos:].strip():
            m = _EXPR_TOKEN.match(text, pos)
            if not m or m.end() == pos:
                raise ValueError(text[pos:])
            pos = m.end()
            op, string, number, ident = m.groups()
            if op:
                self.toks.append(("op", op))
            elif string is not None:
                self.toks.append(("lit", string[1:-1].replace("''", "'")))
            elif number is not None:
                self.toks.append(("lit", float(number)))
            else:
                self.toks.append(("id", ident))
        self.i = 0
        self.events = events

    def _peek(self, op: str) -> bool:
        return self.i < len(self.toks) and self.toks[self.i] == ("op", op)

    def _take(self) -> tuple[str, object]:
        if self.i >= len(self.toks):
            raise ValueError("unexpected end")
        tok = self.toks[self.i]
        self.i += 1
        return tok

    def parse(self) -> object:
        value = self._or()
        if self.i != len(self.toks):
            raise ValueError("trailing tokens")
        return value

    def _or(self) -> object:
        left = self._and()
        while self._peek("||"):
            self._take()
            right = self._and()
            lt, rt = _truth(left), _truth(right)
            left = True if True in (lt, rt) else (False if lt is False and rt is False else _UNKNOWN)
        return left

    def _and(self) -> object:
        left = self._not()
        while self._peek("&&"):
            self._take()
            right = self._not()
            lt, rt = _truth(left), _truth(right)
            left = False if False in (lt, rt) else (True if lt is True and rt is True else _UNKNOWN)
        return left

    def _not(self) -> object:
        if self._peek("!"):
            self._take()
            truth = _truth(self._not())
            return _UNKNOWN if truth is None else not truth
        return self._compare()

    def _compare(self) -> object:
        left = self._atom()
        if self._peek("==") or self._peek("!="):
            op = self._take()[1]
            equal = self._equal(left, self._atom())
            return _UNKNOWN if equal is None else (equal if op == "==" else not equal)
        return left

    def _equal(self, a: object, b: object) -> Optional[bool]:
        if a is _EVENT or b is _EVENT:
            other = b if a is _EVENT else a
            if isinstance(other, str) and self.events is not None and other not in self.events:
                return False  # the workflow is never triggered by that event
            return None
        if a is _UNKNOWN or b is _UNKNOWN or type(a) is not type(b):
            return None  # GitHub coerces across types; do not guess
        return a == b

    def _atom(self) -> object:
        kind, tok = self._take()
        if (kind, tok) == ("op", "("):
            value = self._or()
            if not self._peek(")"):
                raise ValueError("unbalanced")
            self._take()
            return value
        if kind == "lit":
            return tok
        if kind != "id":
            raise ValueError(str(tok))
        if tok in ("true", "false"):
            return tok == "true"
        if tok == "null":
            return _NULL
        if self._peek("("):  # a function call: skip its arguments
            depth = 0
            while True:
                call = self._take()
                if call == ("op", "("):
                    depth += 1
                elif call == ("op", ")"):
                    depth -= 1
                    if depth == 0:
                        return _UNKNOWN
        return _EVENT if tok == "github.event_name" else _UNKNOWN


def _constant_truth(expression: str, events: Optional[set[str]] = None) -> Optional[bool]:
    """True/False when ``expression`` is decidable without running; else None."""
    if not expression:
        return None
    try:
        return _truth(_Expr(expression, events).parse())
    except (ValueError, IndexError):
        return None


def _key_disables(key: str, value: str, events: Optional[set[str]] = None) -> bool:
    """Does a step/job ``if:`` or ``continue-on-error:`` stop it from gating?

    ``if:``: only when the expression is statically FALSE (``false``,
    ``false || false``, ``!true``, ``1 == 2``, an event the workflow is never
    triggered by). ``continue-on-error:`` fails safe (QA-B45-R2-2): unless
    the value is statically false, it may be true at run time, and then the
    step's failure is ignored -- ``${{ env.SOFT }}`` and
    ``${{ matrix.experimental }}`` count as NOT gating.
    """
    truth = _constant_truth(_yaml_expression(value), events)
    if key == "continue-on-error":
        return truth is not False
    return truth is False


def _swallows_failure(command: str) -> bool:
    """Is a runner command's exit status discarded (``|| true``, ``; :``)?"""
    if re.search(r";\s*(?:true|:)\s*(?:[;&|#]|$)", command):
        return True
    for rhs in command.split("||")[1:]:
        rhs = rhs.strip()
        if not (_KEEPS_FAILURE.search(rhs) or _invokes_test_runner(rhs)):
            return True
    return False


def _errexit_after(command: str, errexit: bool) -> bool:
    """The shell's ``errexit`` state after the ``set`` builtins in ``command``."""
    for args in re.findall(r"\bset((?:\s+[+-][A-Za-z]+(?:\s+errexit\b)?)+)", command):
        for flags, option in re.findall(r"([+-][A-Za-z]+)(\s+errexit\b)?", args):
            if "e" in flags[1:] or (flags[1:] == "o" and option):
                errexit = flags[0] == "-"
    return errexit


# R-B45-R2-6: a pipe and an `&&` list discard a runner's status too.
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
# pytest options that collect or print and run no test.
_NO_TEST_RUN = re.compile(r"(?:^|\s)(?:--collect-only|--co|--help|--version)(?=\s|=|$)")


def _pipefail_after(command: str, pipefail: bool) -> bool:
    """The shell's ``pipefail`` state after the ``set`` builtins in ``command``
    (``set -o pipefail``, ``set -euo pipefail``, ``set +o pipefail``)."""
    for args in re.findall(r"\bset((?:\s+[+-][A-Za-z]+(?:\s+(?!-)[A-Za-z]+)?)+)", command):
        for flags, option in re.findall(r"([+-][A-Za-z]+)(?:\s+((?!-)[A-Za-z]+))?", args):
            if flags[1:].endswith("o") and option == "pipefail":
                pipefail = flags[0] == "-"
    return pipefail


def _shell_flags(shell: Optional[str]) -> tuple[bool, bool]:
    """``(errexit, pipefail)`` a step's ``shell:`` starts with on a Linux runner.

    No ``shell:``: Actions runs ``bash -e {0}``, WITHOUT pipefail. ``shell:
    bash``: ``bash --noprofile --norc -eo pipefail {0}``. ``shell: sh``:
    ``sh -e {0}``. A custom command line (``bash -x {0}``) has what it says.
    """
    if not shell:
        return True, False
    value = shell.strip().strip("'\"")
    if value == "bash":
        return True, True
    if value == "sh":
        return True, False
    program = value.split()[0].rsplit("/", 1)[-1] if value.split() else ""
    if program in ("bash", "sh"):
        # A custom command line runs exactly what it says (QA-B45-R3-2):
        # `bash -l {0}` (the conda idiom) has neither -e nor pipefail.
        flags = "".join(re.findall(r"(?:^|\s)-([A-Za-z]+)", value))
        errexit = "e" in flags or bool(re.search(r"-o\s+errexit\b", value))
        return errexit, "pipefail" in value
    if program in ("pwsh", "powershell", "cmd"):
        # A native command's failure does not stop the script; the step exits
        # with the LAST command's code. No shell pipelines of this kind.
        return False, False
    return True, False


def _masked_by_pipe_or_list(command: str, pipefail: bool, is_last: bool) -> bool:
    """Is the runner's status (the command's FIRST element) lost to a pipe or
    an ``&&`` list? The rule, precisely:

    * ``runner | tee log``: a pipeline's status is its LAST command's unless
      ``pipefail`` is on, so a failing runner exits 0 and ``-e`` never fires.
    * ``runner && next``: bash ignores ``-e`` for every command of an
      ``&&``/``||`` list except the last, so the runner failing does not stop
      the script. The list's own status IS the runner's failure, though: as
      the script's last command, ``pytest && echo ok`` still fails the step.
      Only a list that something runs after (a later line, or ``; x``)
      discards it. ``a && b`` does not mask ``a`` by itself.
    * ``||`` is judged by :func:`_swallows_failure`.

    Quoted text is ignored, so ``-k 'a|b'`` is not a pipe.
    """
    bare = re.sub(r"(?:^|\s)#.*$", "", _QUOTED.sub("''", command))
    ops = re.findall(r"\|\||&&|\|&|\||;", bare)
    if not ops:
        return False
    if ops[0] in ("|", "|&") and not pipefail:
        return True
    list_ops = [op for op in ops if op not in ("|", "|&")]
    if list_ops and list_ops[0] == "&&" and "||" not in list_ops:
        return not is_last or ";" in list_ops
    return False


# QA-B45-R2-2: a workflow gates a change only if a push or pull request runs it.
_GATING_EVENTS = {"push", "pull_request", "pull_request_target", "merge_group", "workflow_call"}


def _workflow_events(text: str) -> Optional[set[str]]:
    """The events in a workflow's top-level ``on:``, or None if there is none."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        m = re.match(r"""^(?:on|"on"|'on'):\s*(.*?)\s*(?:#.*)?$""", line)
        if not m:
            continue
        value = m.group(1)
        if value:
            if value.startswith("["):
                return {v.strip().strip("'\"") for v in value.strip("[]").split(",") if v.strip()}
            return {value.strip("'\"")}
        events: set[str] = set()
        for child in lines[index + 1:]:
            if not child.strip() or child.lstrip().startswith("#"):
                continue
            if not child.startswith(" "):
                break
            key = re.match(r"^  (?:- )?([A-Za-z_]+)", child)
            if key and len(child) - len(child.lstrip()) == 2:
                events.add(key.group(1))
        return events
    return None


def _workflow_gates(text: str) -> bool:
    """Only a workflow a push or pull request triggers can fail a change:
    ``workflow_dispatch``/``schedule``-only workflows run nothing that gates.
    ``workflow_call`` counts (a gating workflow may call it); a workflow with
    no readable ``on:`` does not, so a parse failure is loud, not a pass."""
    events = _workflow_events(text)
    return events is not None and bool(events & _GATING_EVENTS)


def _job_needs(lines: list[str], index: int, value: str) -> list[str]:
    """The jobs a ``needs:`` at ``lines[index]`` names (scalar, flow or block)."""
    value = re.sub(r"\s+#.*$", "", value).strip()
    if value:
        return [v.strip().strip("'\"") for v in value.strip("[]").split(",") if v.strip()]
    names = []
    for child in lines[index + 1:]:
        item = re.match(r"^\s{6,}-\s*['\"]?([A-Za-z0-9_-]+)", child)
        if not item:
            break
        names.append(item.group(1))
    return names


def _workflow_test_commands(text: str) -> list[tuple[str, str]]:
    """``(effective working dir, command line)`` for every test-runner command
    in one workflow file whose failure can fail the build. The directory is
    repo-relative POSIX, ``""`` = root."""

    def norm(directory: str) -> str:
        directory = directory.strip().strip("'\"")
        while directory.startswith("./"):
            directory = directory[2:]
        return "" if directory in (".", "") else directory.rstrip("/")

    lines = text.splitlines()
    events = _workflow_events(text)
    # Job-level `if:` / `continue-on-error:` / `needs:` may sit anywhere in the
    # job mapping (after `steps:` too), so collect them before walking steps.
    disabled_jobs: set[int] = set()
    job_start = -1
    job_starts: dict[str, int] = {}
    job_needs: dict[str, list[str]] = {}
    job_if: dict[str, str] = {}
    workflow_shell: Optional[str] = None
    in_defaults = False
    for index, line in enumerate(lines):
        # workflow-level `defaults: run: shell:` (before `jobs:`)
        if re.match(r"^\S", line):
            in_defaults = bool(re.match(r"^defaults:\s*$", line))
        shell_default = re.match(r"^    shell:\s*(\S.*?)\s*$", line)
        if in_defaults and shell_default:
            workflow_shell = shell_default.group(1)
        job = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if job and not in_defaults:
            job_start = index
            job_starts[job.group(1)] = index
        current = next((n for n, s in job_starts.items() if s == job_start), None)
        job_key = re.match(r"^    (if|continue-on-error):\s*(.*)$", line)
        if job_key and current is not None:
            if job_key.group(1) == "if":
                job_if[current] = job_key.group(2)
            if _key_disables(job_key.group(1), job_key.group(2), events):
                disabled_jobs.add(job_start)
        needs = re.match(r"^    needs:\s*(.*)$", line)
        if needs and current is not None:
            job_needs[current] = _job_needs(lines, index, needs.group(1))
    # QA-B45-R2-2: a job that `needs:` a skipped job is skipped too, unless
    # its own `if:` runs it regardless (always(), failure(), cancelled()).
    changed = True
    while changed:
        changed = False
        skipped = {name for name, start in job_starts.items() if start in disabled_jobs}
        for name, start in job_starts.items():
            condition = (job_if.get(name) or "").lower()
            if start in disabled_jobs or any(f in condition for f in ("always()", "failure()", "cancelled()")):
                continue
            if skipped & set(job_needs.get(name, [])):
                disabled_jobs.add(start)
                changed = True

    commands: list[tuple[str, str]] = []
    job_default = ""
    job_shell = workflow_shell
    job_disabled = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):          # a new job
            job_default = ""
            job_shell = workflow_shell
            job_disabled = i in disabled_jobs
        wd = re.match(r"^\s{4,}(?:- )?working-directory:\s*(\S+)", line)
        if wd and re.match(r"^\s{4,8}working-directory:", line) and not _in_step(lines, i):
            job_default = norm(wd.group(1))
        job_sh = re.match(r"^\s{4,8}shell:\s*(\S.*?)\s*$", line)
        if job_sh and not _in_step(lines, i):
            job_shell = job_sh.group(1)
        step = re.match(r"^(\s*)- ", line)
        if step and _in_steps_list(lines, i):
            indent = len(step.group(1))
            j = i + 1
            while j < len(lines) and (
                not lines[j].strip()
                or len(lines[j]) - len(lines[j].lstrip()) > indent
            ):
                j += 1
            block = lines[i:j]
            step_wd = job_default
            step_shell = job_shell
            step_disabled = job_disabled
            run_lines: list[str] = []
            for k, bline in enumerate(block):
                body = bline[indent + 2:] if k == 0 else bline
                m_wd = re.match(r"^\s*working-directory:\s*(\S+)", body)
                if m_wd and len(bline) - len(bline.lstrip()) <= indent + 2:
                    step_wd = norm(m_wd.group(1))
                m_shell = re.match(r"^\s*shell:\s*(\S.*?)\s*$", body)
                if m_shell and (k == 0 or len(bline) - len(bline.lstrip()) == indent + 2):
                    step_shell = m_shell.group(1)
                m_key = re.match(r"^\s*(if|continue-on-error):\s*(.*)$", body)
                if (m_key and (k == 0 or len(bline) - len(bline.lstrip()) == indent + 2)
                        and _key_disables(m_key.group(1), m_key.group(2), events)):
                    step_disabled = True
                m_run = re.match(r"^(\s*)run:\s*(.*)$", body)
                if m_run and (k == 0 or len(bline) - len(bline.lstrip()) == indent + 2):
                    inline = m_run.group(2).strip()
                    key_indent = indent + 2
                    if inline and inline[0] not in "|>":
                        run_lines = [inline]
                    else:
                        folded = inline.startswith(">")
                        rest = [
                            b.strip() for b in block[k + 1:]
                            if b.strip() and len(b) - len(b.lstrip()) > key_indent
                        ]
                        run_lines = [" ".join(rest)] if folded else rest
            cwd = step_wd
            joined: list[str] = []
            for raw in run_lines:
                if joined and joined[-1].endswith("\\"):
                    joined[-1] = joined[-1][:-1] + " " + raw
                else:
                    joined.append(raw)
            # Actions runs bash with `-e` (and no pipefail) unless `shell:` says otherwise.
            errexit, pipefail = _shell_flags(step_shell)
            for position, command in enumerate(joined):
                cd = re.match(r"^cd\s+(\S+)\s*$", command)
                if cd:
                    target = norm(cd.group(1))
                    cwd = f"{cwd}/{target}".strip("/") if cwd else target
                    continue
                if _invokes_test_runner(command) and not (
                    # Without errexit a runner's failure is dropped unless it
                    # is the script's LAST command, whose status is the
                    # step's (QA-B45-R3-2).
                    step_disabled or (not errexit and position != len(joined) - 1)
                    or _swallows_failure(command)
                    or _masked_by_pipe_or_list(command, pipefail, position == len(joined) - 1)
                    or _NO_TEST_RUN.search(_QUOTED.sub("''", command))
                ):
                    commands.append((cwd, command))
                errexit = _errexit_after(command, errexit)
                pipefail = _pipefail_after(command, pipefail)
            i = j
            continue
        i += 1
    return commands


def _in_steps_list(lines: list[str], index: int) -> bool:
    """Is ``lines[index]`` (a ``- `` item) directly inside a ``steps:`` key?"""
    indent = len(lines[index]) - len(lines[index].lstrip())
    for back in range(index - 1, -1, -1):
        prev = lines[back]
        if not prev.strip() or prev.lstrip().startswith("#"):
            continue
        prev_indent = len(prev) - len(prev.lstrip())
        if prev_indent < indent:
            return prev.strip() == "steps:"
    return False


def _in_step(lines: list[str], index: int) -> bool:
    """Is ``lines[index]`` inside a step (below a ``steps:`` key)?"""
    indent = len(lines[index]) - len(lines[index].lstrip())
    for back in range(index - 1, -1, -1):
        prev = lines[back]
        if not prev.strip():
            continue
        prev_indent = len(prev) - len(prev.lstrip())
        if prev.strip() == "steps:" and prev_indent < indent:
            return True
        if re.match(r"^  [A-Za-z0-9_-]+:\s*$", prev):
            return False
    return False


_RUNNER_WORDS = {
    "python", "python3", "pytest", "go", "test", "mvn", "npm", "run", "node",
    "npx", "vitest", "playwright", "gradle", "./gradlew",
}
# Options whose NEXT token is a value, not a path.
_VALUE_OPTIONS = {"-m", "-k", "-p", "-n", "-o", "--tb", "--rootdir", "--basetemp",
                  "--junitxml", "--junit-xml", "--cov", "--reporter"}
# Options that narrow a run to a config file's selection: never "the whole package".
_CONFIG_OPTIONS = {"-c", "--config"}


def _command_paths(command: str) -> tuple[list[str], bool]:
    """``(path arguments, restricted)`` of one runner command.

    The runner words at the head (``python -m pytest``, ``npm run test``,
    ``mvn ... test``) and option values are not paths; every other argument
    is. ``restricted`` is set by ``--config``: ``playwright test --config
    docs.config.ts`` runs that config's selection, not the package.
    """
    tokens = command.split()
    while tokens and re.match(r"^[A-Z_][A-Z0-9_]*=", tokens[0]):
        tokens.pop(0)
    paths: list[str] = []
    restricted = False
    head = True
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token.startswith("-"):
            name = token.split("=", 1)[0]
            if name in _CONFIG_OPTIONS:
                restricted = True
            if "=" not in token and (name in _VALUE_OPTIONS or name in _CONFIG_OPTIONS):
                skip_next = True
            continue
        if head and token in _RUNNER_WORDS:
            continue
        head = False
        paths.append(token.strip("'\""))
    return paths, restricted


def _unit_is_run(unit: str, commands: list[tuple[str, str]]) -> bool:
    for cwd, command in commands:
        if cwd and not (unit == cwd or unit.startswith(cwd + "/")):
            continue
        rel = unit[len(cwd) + 1:] if cwd else unit
        paths, restricted = _command_paths(command)
        if not paths:
            # `npm run test`, `mvn test`, bare `pytest`: the whole package --
            # unless a config file narrows the selection.
            if not restricted:
                return True
            continue
        for token in paths:
            while token.startswith("./"):
                token = token[2:]
            token = token.removesuffix("...").rstrip("/")     # `go test ./...`
            if token in ("", ".") or rel == token or rel.startswith(token + "/"):
                return True
    return False


def _ci_every_test_suite_runs() -> list[Violation]:
    proc = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=False,
    )
    if proc.returncode != 0:
        return [Violation(REPO_ROOT / ".github", 0,
                          "git ls-files failed; the guard could not look")]
    tracked = [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]
    units = _test_units(tracked)

    workflows = sorted((REPO_ROOT / ".github" / "workflows").glob("*.y*ml"))
    commands: list[tuple[str, str]] = []
    for workflow in workflows:
        commands += _gating_workflow_commands(workflow.read_text(encoding="utf-8"))

    # Fail loud, not open: a parser that found nothing would pass every suite.
    if len(units) < 5 or len(commands) < 5:
        return [Violation(
            REPO_ROOT / ".github" / "workflows" / "ci.yml", 0,
            f"found {len(units)} test suites and {len(commands)} test commands; "
            "the guard cannot have looked properly",
        )]

    violations: list[Violation] = []
    for unit in sorted(units):
        if any(unit == p.rstrip("/") or unit.startswith(p) for p in _SUITES_NOT_RUN_IN_CI):
            continue
        if not _unit_is_run(unit, commands):
            violations.append(Violation(
                REPO_ROOT / unit, 0,
                f"test suite `{unit}` is not executed by any workflow step that "
                "can fail the build (a step/job whose `if:` is statically false or "
                "that needs a skipped job, a `continue-on-error:` that is not "
                "statically false, a workflow no push/pull_request triggers, or a "
                "command whose exit status is swallowed -- `|| true`, a pipe "
                "without pipefail, a non-final `&&` list, `--collect-only` -- does "
                "not count) — its tests are decoration until a job runs them",
            ))
    return violations


def _gating_workflow_commands(text: str) -> list[tuple[str, str]]:
    """The gating runner commands of one workflow: none unless a push or pull
    request triggers it (QA-B45-R2-2)."""
    return _workflow_test_commands(text) if _workflow_gates(text) else []


# ── Dependabot covers every package manifest (re-audit M23) ─────────────────
#
# dependabot.yml covered backend pip, frontend npm and the Actions. mcp/, cli/,
# the Python/JS/Java/Go SDKs and every base image got no update PRs at all, and
# nothing said so. Manifests are enumerated from the tracked tree, so a new
# package is covered the day it lands or the gate fails.

_MANIFEST_ECOSYSTEMS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(^|/)requirements[^/]*\.txt$"), "pip"),
    (re.compile(r"(^|/)pyproject\.toml$"), "pip"),
    (re.compile(r"(^|/)setup\.py$"), "pip"),
    (re.compile(r"(^|/)Pipfile$"), "pip"),              # Dependabot runs pipenv under "pip"
    (re.compile(r"(^|/)package\.json$"), "npm"),
    (re.compile(r"(^|/)pom\.xml$"), "maven"),
    (re.compile(r"(^|/)build\.gradle(\.kts)?$"), "gradle"),
    (re.compile(r"(^|/)Cargo\.toml$"), "cargo"),
    (re.compile(r"(^|/)go\.mod$"), "gomod"),
    (re.compile(r"(^|/)Dockerfile[^/]*$"), "docker"),
    # Dependabot's own compose filename pattern (dependabot-core
    # docker_compose/file_fetcher.rb). The service images in these files
    # (Ollama 0.5.4, Grafana 11.3.0) sat behind known advisories with no
    # update PR until the 2026-11-12 review.
    (re.compile(r"(^|/)(docker-)?compose(-\w+)?(\.[\w-]+)?\.ya?ml$", re.IGNORECASE), "docker-compose"),
)
_DEPENDABOT_EXEMPT: dict[str, str] = {
    "client/examples/": (
        "sample projects users copy; their pins show a working setup and are "
        "not dependencies of this repo"
    ),
}


def _dependabot_dir(raw: str) -> str:
    return "/" + raw.strip().strip("'\"").strip("/")


def _dependabot_entries(text: str) -> set[tuple[str, str]]:
    """``(ecosystem, directory or glob)`` pairs declared in a dependabot.yml.

    Reads both ``directory: /x`` and the plural ``directories:`` list (block
    or ``[flow]`` form), whose items may be globs (``/libs/*``, ``/**``).
    """
    entries: set[tuple[str, str]] = set()
    ecosystem: str | None = None
    list_indent: int | None = None          # inside a block `directories:` list
    for line in text.splitlines():
        eco = re.match(r"""^\s*-\s*package-ecosystem:\s*["']?([\w-]+)["']?\s*(#.*)?$""", line)
        if eco:
            ecosystem, list_indent = eco.group(1), None
            continue
        if list_indent is not None:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            item = re.match(r"""^(\s*)-\s*(["']?)([^"'\s#]+)\2\s*(#.*)?$""", line)
            if item and len(item.group(1)) >= list_indent and ecosystem:
                entries.add((ecosystem, _dependabot_dir(item.group(3))))
                continue
            list_indent, ecosystem = None, None
        directory = re.match(r"""^\s+directory:\s*["']?([^"'\s#]+)["']?\s*(#.*)?$""", line)
        if directory and ecosystem:
            entries.add((ecosystem, _dependabot_dir(directory.group(1))))
            ecosystem = None
            continue
        plural = re.match(r"""^(\s+)directories:\s*(\[[^\]]*\])?\s*(#.*)?$""", line)
        if plural and ecosystem:
            if plural.group(2):
                for raw in plural.group(2)[1:-1].split(","):
                    if raw.strip():
                        entries.add((ecosystem, _dependabot_dir(raw)))
                ecosystem = None
            else:
                list_indent = len(plural.group(1))
    return entries


def _dependabot_glob(pattern: str) -> re.Pattern[str]:
    """Dependabot's ``directories`` glob: ``*`` one path segment, ``**`` any depth."""
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("/**", i):
            out += "(?:/.*)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out)


def _dependabot_covers(entries: set[tuple[str, str]], ecosystem: str, directory: str) -> bool:
    for eco, pattern in entries:
        if eco != ecosystem:
            continue
        if pattern == directory:
            return True
        if any(c in pattern for c in "*?") and _dependabot_glob(pattern).fullmatch(directory):
            return True
    return False


def _dependabot_gaps(tracked: Iterable[str], text: str) -> list[tuple[str, str, str]]:
    """``(manifest path, ecosystem, directory)`` for every manifest with no entry."""
    entries = _dependabot_entries(text)
    gaps = []
    for path in sorted(tracked):
        if "node_modules/" in path or any(path.startswith(p) for p in _DEPENDABOT_EXEMPT):
            continue
        ecosystem = next((eco for pattern, eco in _MANIFEST_ECOSYSTEMS if pattern.search(path)), None)
        if ecosystem is None:
            continue
        directory = "/" + path.rpartition("/")[0]
        if directory == "/":
            directory = "/"
        if not _dependabot_covers(entries, ecosystem, directory.rstrip("/") or "/"):
            gaps.append((path, ecosystem, directory))
    if any(p.startswith(".github/workflows/") for p in tracked) and ("github-actions", "/") not in entries:
        gaps.append((".github/workflows", "github-actions", "/"))
    return gaps


def _ci_dependabot_covers_every_manifest() -> list[Violation]:
    config = REPO_ROOT / ".github" / "dependabot.yml"
    proc = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=False)
    tracked = [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]
    if proc.returncode != 0 or not config.exists():
        return [Violation(config, 0, "git ls-files failed or dependabot.yml is missing; the guard could not look")]
    text = config.read_text(encoding="utf-8")
    manifests = [p for p in tracked if any(pat.search(p) for pat, _ in _MANIFEST_ECOSYSTEMS)]
    if len(manifests) < 5 or not _dependabot_entries(text):
        return [Violation(config, 0, f"found {len(manifests)} manifests and "
                          f"{len(_dependabot_entries(text))} dependabot entries; "
                          "the guard cannot have looked properly")]
    return [
        Violation(REPO_ROOT / path, 0,
                  f"{ecosystem} manifest has no dependabot entry "
                  f"(package-ecosystem: {ecosystem}, directory: {directory})")
        for path, ecosystem, directory in _dependabot_gaps(tracked, text)
    ]



# ── agents.pipeline-status-writes-via-state-machine (E7.1) ────────────────────
#
# ``agent_pipeline_runs.status`` has exactly one legal writer,
# app/services/workflow_run_state.py. Five modules used to assign the column
# directly and the vocabulary drifted (``partial``, ``cancelled``, a read-time
# rewrite to ``failed``). This guard finds ``<row>.status = <expr>`` where
# <row> is a name bound to an AgentPipelineRun in the same function body.

_PIPELINE_ROW_NAMES = frozenset({"pipeline", "existing_pipeline", "prev_run", "pipeline_run", "agent_pipeline"})
_STATE_MACHINE_PATH = ("backend", "app", "services", "workflow_run_state.py")


def _binds_pipeline_run(func: ast.AST) -> set[str]:
    """Names in ``func`` bound from an expression that mentions AgentPipelineRun,
    plus the conventional pipeline-row names when the function mentions the model
    at all."""
    mentions = any(
        isinstance(n, ast.Name) and n.id == "AgentPipelineRun" for n in ast.walk(func)
    )
    names: set[str] = set()
    if not mentions:
        return names
    names |= _PIPELINE_ROW_NAMES
    for node in ast.walk(func):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if any(isinstance(n, ast.Name) and n.id == "AgentPipelineRun" for n in ast.walk(node.value)):
                names.add(node.targets[0].id)
    return names


def _agents_pipeline_status_writes_via_state_machine() -> list[Violation]:
    root = REPO_ROOT / "backend" / "app"
    allowed = REPO_ROOT.joinpath(*_STATE_MACHINE_PATH)
    violations: list[Violation] = []
    for path in iter_files(root, (".py",)):
        if path == allowed:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            rows = _binds_pipeline_run(func)
            if not rows:
                continue
            for node in ast.walk(func):
                if not isinstance(node, ast.Assign):
                    continue
                for target in node.targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and target.attr == "status"
                        and isinstance(target.value, ast.Name)
                        and target.value.id in rows
                    ):
                        violations.append(Violation(
                            path,
                            node.lineno,
                            f"{target.value.id}.status assigned directly; use "
                            "workflow_run_state.apply_transition / guarded_transition",
                        ))
    return violations


# ── agents.no-partial-pipeline-status (E7.1) ──────────────────────────────────

_RETIRED_PIPELINE_STATUSES = frozenset({"partial", "cancelled", "canceled"})


def _agents_no_partial_pipeline_status() -> list[Violation]:
    """``AgentPipelineRun.status`` compared with / filtered by / assigned a
    retired literal. Migration 0173 backfilled the rows; a comparison against a
    value the column can never hold again matches nothing forever."""
    root = REPO_ROOT / "backend" / "app"
    violations: list[Violation] = []
    for path in iter_files(root, (".py",)):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        consts = _module_level_string_sequences(tree)
        for node in ast.walk(tree):
            literals: list[tuple[str, int]] = []
            owner: Optional[ast.AST] = None
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("in_", "notin_", "not_in")
                    and isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr == "status"):
                owner = node.func.value.value
                for arg in node.args:
                    if isinstance(arg, (ast.List, ast.Tuple, ast.Set)):
                        literals += [(e.value, e.lineno) for e in arg.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                    elif isinstance(arg, ast.Name) and arg.id in consts:
                        literals += consts[arg.id]
            elif isinstance(node, ast.Compare) and isinstance(node.left, ast.Attribute) and node.left.attr == "status":
                owner = node.left.value
                for comp in node.comparators:
                    if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                        literals.append((comp.value, comp.lineno))
                    elif isinstance(comp, (ast.List, ast.Tuple, ast.Set)):
                        literals += [(e.value, e.lineno) for e in comp.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
            if owner is None or not (isinstance(owner, ast.Name) and owner.id == "AgentPipelineRun"):
                continue
            for value, lineno in literals:
                if value.lower() in _RETIRED_PIPELINE_STATUSES:
                    violations.append(Violation(
                        path, lineno,
                        f"AgentPipelineRun.status compared with retired literal {value!r}; "
                        "rows are completed(+stage_quality=degraded) or failed(cancelled: ...) since 0173",
                    ))
    return violations


# ── agents.agent-mode-single-writer (architecture E4.4, section 4.1) ─────────
#
# An agent's autonomy ``mode`` has exactly one writable home:
# ``agent_configs.mode``, written only by app/services/agent_config_service.py.
# E4.4 removed ``agent_policies``. ``agent_runs.mode`` is a per-run ledger
# record of the mode a run executed under, not a policy, so AgentRun is not one
# of the models this guard watches.

_MODE_MODELS = frozenset({"AgentConfig"})
_MODE_ROW_NAMES = frozenset({"row", "policy", "config", "agent_config", "agent_policy", "existing"})
_MODE_WRITER_PATH = ("backend", "app", "services", "agent_config_service.py")
_MODE_SQL_RE = re.compile(
    r"\b(?:update|insert\s+into)\s+agent_configs\b.*\bmode\b",
    re.IGNORECASE | re.DOTALL,
)


def _mentions_mode_model(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Name) and n.id in _MODE_MODELS for n in ast.walk(node))


def _mode_row_names(func: ast.AST) -> set[str]:
    """Names in ``func`` that hold an AgentConfig row."""
    if not _mentions_mode_model(func):
        return set()
    names = set(_MODE_ROW_NAMES)
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and _mentions_mode_model(node.value)
        ):
            names.add(node.targets[0].id)
    return names


def _agents_agent_mode_single_writer() -> list[Violation]:
    root = REPO_ROOT / "backend" / "app"
    allowed = REPO_ROOT.joinpath(*_MODE_WRITER_PATH)
    violations: list[Violation] = []
    for path in iter_files(root, (".py",)):
        if path == allowed:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        # First message per line wins; one line is one violation.
        found: dict[int, str] = {}
        for node in ast.walk(tree):
            # AgentConfig(..., mode=...)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in _MODE_MODELS
                and any(kw.arg == "mode" for kw in node.keywords)
            ):
                found.setdefault(node.lineno, f"{node.func.id}(mode=...) outside agent_config_service")
            # Raw SQL that writes the column.
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and _MODE_SQL_RE.search(node.value):
                found.setdefault(node.lineno, "raw SQL writes agent mode outside agent_config_service")
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            rows = _mode_row_names(func)
            if not rows:
                continue
            for node in ast.walk(func):
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if (
                            isinstance(target, ast.Attribute)
                            and target.attr == "mode"
                            and isinstance(target.value, ast.Name)
                            and target.value.id in rows
                        ):
                            found.setdefault(node.lineno, f"{target.value.id}.mode assigned outside agent_config_service")
                # insert(...)/update(...).values(mode=...) or .values({"mode": ...})
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "values":
                    keyed = any(kw.arg == "mode" for kw in node.keywords) or any(
                        isinstance(arg, ast.Dict)
                        and any(isinstance(k, ast.Constant) and k.value == "mode" for k in arg.keys)
                        for arg in node.args
                    )
                    if keyed:
                        found.setdefault(node.lineno, ".values(mode=...) on an agent config/policy table outside agent_config_service")
        violations.extend(Violation(path, line, message) for line, message in found.items())
    return violations


_WORKFLOW_BUILTIN_BUILDERS = {
    "offline": "workflow._build_offline_graph",
    "deep": "workflow._build_deep_graph",
    "live": "workflow._build_live_graph",
}


def _dotted_ast_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_ast_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _workflows_builtins_match_compiled() -> list[Violation]:
    """Keep the executable three-way topology parity test strong and collected.

    The actual comparison needs LangGraph and the backend dependency graph, so
    ``backend/tests/test_workflow_compiler.py`` executes it. This pure-stdlib
    guard makes that test part of the architecture contract: deleting a built-in
    case, substituting fake executors, or narrowing the assertion to nodes only
    fails the lightweight quality-gate job as well as the backend suite.
    """
    path = REPO_ROOT / "backend" / "tests" / "test_workflow_compiler.py"

    def violation(message: str, line: int = 0) -> list[Violation]:
        return [Violation(path, line, message)]

    try:
        source = path.read_text(encoding="utf-8")
    except OSError:
        return violation("built-in workflow topology parity test is missing")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return violation("built-in workflow topology parity test cannot be parsed", exc.lineno or 0)

    test = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "test_builtin_definitions_compile_to_the_live_graph_topology"
        ),
        None,
    )
    if test is None:
        return violation("collected built-in workflow topology parity test is missing")

    skipped = {
        _dotted_ast_name(decorator.func if isinstance(decorator, ast.Call) else decorator)
        for decorator in test.decorator_list
    }
    if any(name.endswith((".skip", ".skipif", ".xfail")) for name in skipped):
        return violation("built-in workflow topology parity test must not be skipped or xfailed", test.lineno)

    covered: list[tuple[str, str]] = []
    for decorator in test.decorator_list:
        if (
            not isinstance(decorator, ast.Call)
            or not _dotted_ast_name(decorator.func).endswith(".parametrize")
            or len(decorator.args) < 2
            or not isinstance(decorator.args[1], (ast.List, ast.Tuple))
        ):
            continue
        for row in decorator.args[1].elts:
            if not isinstance(row, (ast.List, ast.Tuple)) or len(row.elts) != 2:
                continue
            workflow_id, builder = row.elts
            if isinstance(workflow_id, ast.Constant) and isinstance(workflow_id.value, str):
                covered.append((workflow_id.value, _dotted_ast_name(builder)))
    if (
        len(covered) != len(_WORKFLOW_BUILTIN_BUILDERS)
        or dict(covered) != _WORKFLOW_BUILTIN_BUILDERS
    ):
        return violation(
            "parity test must cover exactly offline/deep/live and their live graph builders",
            test.lineno,
        )

    assignments = {
        target.id: statement.value
        for statement in test.body
        if isinstance(statement, (ast.Assign, ast.AnnAssign))
        for target in (
            statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        )
        if isinstance(target, ast.Name)
    }
    body_expr = assignments.get("body")
    body_ok = (
        isinstance(body_expr, ast.Call)
        and _dotted_ast_name(body_expr.func) == "definitions.body_from_item"
        and len(body_expr.args) == 1
        and isinstance(body_expr.args[0], ast.Call)
        and _dotted_ast_name(body_expr.args[0].func) == "definitions.builtin"
        and len(body_expr.args[0].args) == 1
        and isinstance(body_expr.args[0].args[0], ast.Name)
        and body_expr.args[0].args[0].id == "workflow_id"
    )
    if not body_ok:
        return violation("parity test must compile the selected built-in definition", test.lineno)

    compiled_expr = assignments.get("compiled")
    executor_kw = None
    if isinstance(compiled_expr, ast.Call):
        executor_kw = next(
            (kw.value for kw in compiled_expr.keywords if kw.arg == "node_executors"),
            None,
        )
    compile_ok = (
        isinstance(compiled_expr, ast.Call)
        and _dotted_ast_name(compiled_expr.func) == "compile_workflow"
        and len(compiled_expr.args) >= 1
        and isinstance(compiled_expr.args[0], ast.Name)
        and compiled_expr.args[0].id == "body"
        and isinstance(executor_kw, ast.Call)
        and _dotted_ast_name(executor_kw.func) == "workflow.workflow_node_executors"
    )
    if not compile_ok:
        return violation("parity test must compile with the real workflow node executors", test.lineno)

    def topology_of_compiled(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and _dotted_ast_name(node.func) == "_topology"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Attribute)
            and _dotted_ast_name(node.args[0]) == "compiled.graph"
        )

    def topology_of_live(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and _dotted_ast_name(node.func) == "_topology"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Call)
            and _dotted_ast_name(node.args[0].func) == "legacy_builder"
        )

    full_comparison = any(
        isinstance(statement, ast.Assert)
        and isinstance(statement.test, ast.Compare)
        and len(statement.test.ops) == 1
        and isinstance(statement.test.ops[0], ast.Eq)
        and len(statement.test.comparators) == 1
        and (
            (
                topology_of_compiled(statement.test.left)
                and topology_of_live(statement.test.comparators[0])
            )
            or (
                topology_of_live(statement.test.left)
                and topology_of_compiled(statement.test.comparators[0])
            )
        )
        for statement in test.body
    )
    if not full_comparison:
        return violation("parity test must compare full node, edge, and branch topology", test.lineno)
    return []


GUARDS: list[Guard] = [
    Guard(
        name="backend.no-print",
        description="No print() in backend/app/ — use structlog.",
        check=_backend_no_print,
        fix_hint="Replace print(...) with logger.info(...) / .warning(...) / .error(...).",
    ),
    Guard(
        name="backend.analysis-router",
        description="Direct calls to run_triage_agent / RulesEngine / MLClassifier — must go through services.analysis_router.",
        check=_backend_analysis_router_bypass,
        fix_hint="Replace with `await analysis_router.classify_test(...)` so mode + fallback + routing metadata are recorded.",
    ),
    Guard(
        name="backend.finalize-run",
        description="Ingestion owners (ingestion_pipeline, worker.tasks) must call finalize_run().",
        check=_backend_finalize_run_wired,
        fix_hint="After persisting TestCase rows, call services.ingestion_pipeline.finalize_run(...) inside a try/except.",
    ),
    Guard(
        name="backend.pii-log-redaction",
        description="logger.* calls passing PII (email / password / api_key) verbatim.",
        check=_backend_pii_log_redaction,
        fix_hint="Wrap the value with privacy_service.sanitize_for_logging(...) before logging.",
    ),
    Guard(
        name="backend.structlog-positional-args",
        description=(
            "structlog logger called with positional %s args — explodes "
            "with TypeError mid-call (BoundLogger.warning is (event, **kw))."
        ),
        check=_backend_structlog_positional_args,
        fix_hint=(
            "Use kwargs: ``logger.warning(\"event_name\", error=str(exc))``. "
            "See memory/feedback_structlog_positional_args.md."
        ),
    ),
    Guard(
        name="backend.stdlib-logger-kwargs",
        description=(
            "stdlib logging.Logger called with structlog-style keyword "
            "fields — Logger._log() raises TypeError when the line runs, "
            "which in an except block destroys the diagnostic and skips "
            "the scrubbed re-raise."
        ),
        check=_backend_stdlib_logger_kwargs,
        fix_hint=(
            "Use the module's structlog logger for keyword fields "
            "(``_slog.error(\"x_failed\", error_type=...)``), or keep "
            "stdlib and format positionally "
            "(``logger.error(\"x failed: %s\", exc)``). This is the "
            "mirror of backend.structlog-positional-args."
        ),
    ),
    Guard(
        name="backend.dedup-lock-allows-retry",
        description=(
            "A task that calls self.retry() must pass owner= to _is_duplicate "
            "— otherwise the retry meets the failed attempt's own dedup "
            "lock, logs 'skipping duplicate' and returns success having "
            "done nothing, so the work is dropped silently."
        ),
        check=_backend_dedup_lock_allows_retry,
        fix_hint=(
            "Set ``dedup_owner = str(self.request.id)`` and pass "
            "``owner=dedup_owner`` so the same task id can reacquire, and "
            "release the lock on the error path so a redelivery after the "
            "retries are exhausted is not refused for the whole TTL. If "
            "suppressing the retry is deliberate (the side effect is "
            "irreversible, e.g. mail already sent), mark the call "
            "``at-most-once:`` in a comment and say why."
        ),
    ),
    Guard(
        name="backend.activity-registry-emitted",
        description=(
            "Every event type registered in services/activity/events.py has a "
            "producer in backend/app (W21 ACT-01) - a registered name nothing "
            "records is a filter option that matches nothing."
        ),
        check=_backend_activity_registry_emitted,
        fix_hint=(
            "Record the event where the action happens (services.activity."
            "service.record), or remove the name from the registry with a "
            "REMOVED note. Never baseline a new name."
        ),
    ),
    Guard(
        name="backend.activity-coverage",
        description=(
            "Every project-scoped mutation lands a row in the project "
            "activity ledger (epic ACT) - a router that records nothing "
            "looks normal while the feed silently omits what it changed."
        ),
        check=_backend_activity_coverage,
        fix_hint=(
            "Call services.activity.service.record(...) from the handler "
            "(or from the service it delegates to) with a registered "
            "event_type. If the endpoint genuinely is not an activity - a "
            "preview, a dry-run - mark it with an `activity: none` comment "
            "on the line above the decorator, with a reason."
        ),
    ),
    Guard(
        name="backend.audit-write-discipline",
        description=(
            "Audit tables (settings_audit_log / access_audit_logs / "
            "test_case_audit_logs / identity_events / "
            "project_activity_events) are append-only: no "
            "UPDATE anywhere, no DELETE outside the retention purge."
        ),
        check=_backend_audit_write_discipline,
        fix_hint=(
            "Append a NEW audit row instead of mutating one. If a purge is "
            "genuinely needed, extend services/retention_service.py (the "
            "audit-clock deleter) rather than deleting inline — the model "
            "docstrings promise exactly that boundary."
        ),
    ),
    Guard(
        name="backend.analytics-epoch-bump",
        description=(
            "Every function that commits an analytics mutation (registry of "
            "base writers, source-discovered TestRun/TestCase/Project writes, "
            "and their callers) awaits a cache_service epoch bump AFTER the "
            "commit (VIZ-212). A get_db route handler commits again at exit."
        ),
        check=_backend_analytics_epoch_bump,
        fix_hint=(
            "After the commit: `from app.services.cache_service import "
            "bump_analytics_epoch` then `await bump_analytics_epoch(project_id)` "
            "(bump_analytics_epochs(ids) for a sweep, once per project). Never "
            "before the commit, never in except/finally, never via "
            "create_task. A get_db route handler must `await db.commit()` "
            "explicitly and bump after it — get_db's own commit runs after the "
            "handler returns. A path that truly changes nothing analytics "
            "reads: `# analytics-epoch: none — <reason>`. A new primitive "
            "writer goes in _ANALYTICS_MUTATION_BASES."
        ),
    ),
    Guard(
        name="frontend.modal-dialog-role",
        description=(
            "A `fixed inset-0` modal overlay must carry role=\"dialog\" "
            "(or role=\"presentation\" when the dialog role is on the panel "
            "inside it) — otherwise getByRole('dialog') cannot see it."
        ),
        check=_frontend_modal_dialog_role,
        fix_hint=(
            "Add role=\"dialog\" aria-modal=\"true\" and name it with "
            "aria-labelledby pointing at the modal heading's id — a static "
            "aria-label goes stale when the title is dynamic. A full-screen "
            "overlay that genuinely is not a dialog can opt out with a "
            "`not-a-dialog` comment on the element. A new modal on a page "
            "also needs an allow-list entry in frontend.no-page-modals: "
            "details and forms open in the page."
        ),
    ),
    Guard(
        name="frontend.no-page-modals",
        description=(
            "No page modal, SidePanel, fixed full-height edge panel or native "
            "confirm() in frontend/src/pages or components outside the reviewed "
            "OR-03 allow-list: details and forms open in the page."
        ),
        check=_frontend_no_page_modals,
        fix_hint=(
            "Use components/ui/inPage: MasterDetail + DetailPane for an item's "
            "detail beside its list, InlineFormSection (inside an "
            "InlineRowSection under a table row) for a form or a read-only "
            "panel, never a `fixed` full-height edge panel; InlineConfirm for "
            "a confirmation. A genuine overlay of an OR-03 class (a popover "
            "anchored to its control, an app-wide drawer, a chart's full "
            "screen) needs an entry in _NO_PAGE_MODALS_ALLOWED naming the "
            "kinds it tolerates (dialog, side-panel, edge-panel, confirm) and "
            "its reason, reviewed in the PR."
        ),
    ),
    Guard(
        name="frontend.clipboard-util",
        description="navigator.clipboard.writeText outside utils/clipboard.ts — breaks on HTTP origins.",
        check=_frontend_clipboard_util,
        fix_hint="`import { copyTextToClipboard } from '@/utils/clipboard'` and call that instead.",
    ),
    Guard(
        name="frontend.ai-output-hedging",
        description=(
            "AI output rendered as a verdict — a bare \"Root cause:\", "
            "\"Root Cause Summary\", \"the cause is …\" or \"is caused by\" "
            "in UI copy. AI conclusions are suggestions to confirm."
        ),
        check=_frontend_ai_output_hedging,
        fix_hint=(
            "Hedge the copy (\"Suggested root cause\", \"likely caused by\") "
            "and render the conclusion inside components/ai/AISuggestion so "
            "it carries the badge, basis and provenance (US-15.1). Pipeline "
            "STAGE names like \"Root Cause Analysis\" are already allowed."
        ),
    ),
    Guard(
        name="frontend.ai-word-allowlisted",
        description=(
            "A hard-coded \"AI\" in a string literal or JSX text of frontend/src/**/*.tsx "
            "(tests excluded) that is not on the reviewed allow-list: \"AI\" claims a "
            "language model answered."
        ),
        check=_frontend_ai_word_allowlisted,
        fix_hint=(
            "Say what produced the result: producedByWord()/engineLabel() from "
            "components/ai/AISuggestion for an engine-dependent label, or a neutral "
            "word (\"Triage result\", \"Failures by category\", \"Verdict\"). A use that "
            "is true (the text shows only when a model answered, or names a feature "
            "only a model can do) goes in _AI_WORD_ALLOWED as (relpath, text) with a "
            "one-line reason, reviewed in the PR."
        ),
    ),
    Guard(
        name="frontend.all-projects-literal",
        description="Literal 'all' assigned to project_id — never send to backend.",
        check=_frontend_all_projects_literal,
        fix_hint="Use `activeProjectId === ALL_PROJECTS_ID` guard and pass `null` to the API.",
    ),
    Guard(
        name="frontend.no-unbuilt-stubs",
        description="No 'Phase 2' / 'coming soon' / 'next iteration' stubs or their comments in frontend/src.",
        check=_frontend_no_unbuilt_stubs,
        fix_hint="Do not render what is not built: drop the control (or its CTA row) and its comment.",
    ),
    Guard(
        name="frontend.page-header-only",
        description="Routed pages render PageHeader, never a page-made <h1> (pages/dev and tests exempt).",
        check=_frontend_page_header_only,
        fix_hint="Use `<PageHeader compact title=… helpTopic={helpTopicParam(path)} />` from components/ui/PageHeader.",
    ),
    Guard(
        name="frontend.nav-item-budget",
        description="The sidebar (navConfig NAV_ITEMS) holds at most 14 items.",
        check=_frontend_nav_item_budget,
        fix_hint="Make the page a section tab, a ⋯ item or an Admin page; a 15th sidebar item is a design-spec decision.",
    ),
    Guard(
        name="frontend.tabs-primitive-only",
        description='A tab bar is the Tabs primitive, never a hand-rolled role="tablist".',
        check=_frontend_tabs_primitive_only,
        fix_hint="Use `Tabs` from components/ui/Tabs (with `useTabParam` for a page's own tabs).",
    ),
    Guard(
        name="frontend.type-scale",
        description=(
            "Count ratchet (UIX-04a): a file's arbitrary text-[Npx] sizes plus numeric inline "
            "fontSize (outside the chart kit) in pages/ and components/ may not rise."
        ),
        check=lambda: _count_ratchet_check(_TYPE_SCALE),
        fix_hint=(
            "Use the type scale (text-2xs 11 px, text-xs 12, text-sm 13, text-base 14, text-md 16, "
            "text-lg …). A file only ever goes down; the baseline is lowered with --update-baseline."
        ),
        update=lambda: _count_ratchet_update(_TYPE_SCALE),
    ),
    Guard(
        name="frontend.status-text-on-tint",
        description=(
            "Count ratchet (UIX-03): lines painting text-[var(--status-X)] on bg-[var(--status-X-bg…)] "
            "(status text on its own tint, under 4.5:1 in 21 of 36 theme pairs) may not rise."
        ),
        check=lambda: _count_ratchet_check(_STATUS_TEXT_ON_TINT),
        fix_hint=(
            "Paint the text with var(--status-<s>-ink) (or render StatusBadge / DecisionChip, which "
            "already do); a line moved to the ink lowers the count."
        ),
        update=lambda: _count_ratchet_update(_STATUS_TEXT_ON_TINT),
    ),
    Guard(
        name="frontend.status-hue-semantics",
        description=(
            "Count ratchet (UIX-07): direct var(--status-failed) / var(--status-broken) reads in "
            "frontend/src (outside the chart kit and the vocabulary files) may not rise."
        ),
        check=lambda: _count_ratchet_check(_STATUS_HUE_SEMANTICS),
        fix_hint=(
            "A UI meaning reads --ui-danger / --ui-warning (+ -bg / -bd / -ink); a result or decision "
            "view reads RESULT_STATUS_TOKEN / DECISION_TOKEN from components/ui/statusVocabulary."
        ),
        update=lambda: _count_ratchet_update(_STATUS_HUE_SEMANTICS),
    ),
    Guard(
        name="frontend.adhoc-spinners",
        description=(
            "Count ratchet (UIX-11): hand-made animate-spin spinners in pages/ and components/ "
            "(outside components/ui) may not rise."
        ),
        check=lambda: _count_ratchet_check(_ADHOC_SPINNERS),
        fix_hint="Use LoadingSpinner (components/ui/LoadingSpinner) or a skeleton.",
        update=lambda: _count_ratchet_update(_ADHOC_SPINNERS),
    ),
    Guard(
        name="frontend.button-primitives",
        description=(
            "UIX-08: no <button> / <a> / <Link> painted with the primary fill, the accent fill + "
            "text-white, a status / ui tint + text-white, or such a style object — the .btn-* "
            "primitives own buttons (toggle tracks exempt)."
        ),
        check=_frontend_button_primitives,
        fix_hint=(
            "className=\"btn-primary\" (\"btn-primary btn-sm\" for a 12 px button; \"btn-danger\" for a "
            "destructive one); keep the layout classes, drop the hand-written padding, radius, colours, "
            "hover: and disabled:. A toggle track carries role=\"switch\" or data-toggle-track."
        ),
    ),
    Guard(
        name="frontend.load-error-wording",
        description=(
            "UIX-11: no \"Failed to load\" in frontend/src code (comments exempt); \"Something went "
            "wrong\" only on the crash screen, the chunk error, MFA's retry line and the export failure."
        ),
        check=_frontend_load_error_wording,
        fix_hint="Say \"Could not load {thing}.\" (the wording of chartMessages and utils/loadError).",
    ),
    Guard(
        name="frontend.table-headers",
        description=(
            "Count ratchet (UIX-06): <th> tags carrying their own className= or style= in pages/ and "
            "components/ (outside components/ui) may not rise."
        ),
        check=lambda: _count_ratchet_check(_TABLE_HEADERS),
        fix_hint=(
            "Use Table / Th / ThSort / Td / Tr from components/ui/Table (density comfortable / dense / "
            "compact; `numeric` on a number column's header and cells)."
        ),
        update=lambda: _count_ratchet_update(_TABLE_HEADERS),
    ),
    Guard(
        name="frontend.adhoc-card-surfaces",
        description=(
            "Count ratchet (UIX-09): hand-made card surfaces (bg-[var(--color-bg-card)] classes and "
            "background(Color): 'var(--color-bg-card)' style values) in pages/ and components/ (outside "
            "components/ui, components/layout and components/charts) may not rise."
        ),
        check=lambda: _count_ratchet_check(_ADHOC_CARD_SURFACES),
        fix_hint=(
            "A panel is Panel / PanelHeader (components/ui/PanelHeader) or the .card class; a stat tile is "
            "MetricCard (size=\"sm\" inside a panel)."
        ),
        update=lambda: _count_ratchet_update(_ADHOC_CARD_SURFACES),
    ),
    Guard(
        name="backend.project-scope-guard-placement",
        description="Access checks must not sit inside an `if not project_id` branch.",
        check=_backend_project_scope_guard_placement,
        fix_hint="Call resolve_project_scope(db, user, project_id) unconditionally; it 403s a non-admin naming a project they cannot access.",
    ),
    Guard(
        name="backend.write-routes-state-a-role",
        description=(
            "Every POST/PUT/PATCH/DELETE route in backend/app/routers states a role (require_role, "
            "require_project_role, require_instance_admin, or a body check with "
            "holds_role_for_project_write), or is in _ROLE_FREE_WRITE_ROUTES with its reason."
        ),
        check=_backend_write_routes_state_a_role,
        fix_hint=(
            "Add Depends(require_role(UserRole.X)) or Depends(require_permission(Permission.X)) to the route. "
            "Only when no role applies (the caller's own data, a read-shaped POST, a machine credential, a "
            "sign-in step) add it to _ROLE_FREE_WRITE_ROUTES with that reason."
        ),
    ),
    Guard(
        name="backend.single-role-rank-helper",
        description=(
            "Outside app/core/permissions.py and app/core/deps.py: no _ROLE_ORDER.index(...), no literal list "
            "of 3+ UserRole members, no role compared with VIEWER (enterprise roles E00)."
        ),
        check=_backend_single_role_rank_helper,
        fix_hint=(
            "Rank a role with app.core.permissions.rank_index(role) (job roles count as VIEWER); use "
            "permissions.LADDER for the order; compare rank_index(role) == 0 instead of role == VIEWER."
        ),
    ),
    Guard(
        name="frontend.single-role-order",
        description=(
            "Outside src/lib/roles.ts, src/types/permissions.ts and src/hooks/usePermissions.ts: no "
            "ROLE_ORDER.indexOf(...) and no literal list of the five ranks (enterprise roles E00)."
        ),
        check=_frontend_single_role_order,
        fix_hint=(
            "Rank a role with roleRank / roleAtLeast from @/lib/roles (job roles count as VIEWER); use RANK_ROLES "
            "from @/types/permissions for the order."
        ),
    ),
    Guard(
        name="backend.cloud-providers-are-priced",
        description="Every non-self-hosted LLM provider has price-table entries.",
        check=_backend_cloud_providers_are_priced,
        fix_hint="Add a (provider, model-regex, ModelPrice) row to services/llm_pricing.py PRICE_TABLE.",
    ),
    Guard(
        name="backend.metrics-are-emitted",
        description=(
            "Every declared Prometheus metric is emitted from production code "
            "— a declared-but-unincremented metric exports a confident 0.0 (or "
            "no series at all), so its dashboard panel and alert rule are "
            "permanently empty."
        ),
        check=_backend_metrics_are_emitted,
        fix_hint=(
            "Increment/observe it at the code path it describes (wrapped in a "
            "try/except so telemetry cannot break the request), or delete the "
            "declaration. Tests do not count as emitters."
        ),
    ),
    Guard(
        name="frontend.ingest-formats-match-backend",
        description="The upload UI's advertised formats equal what /ingest/file accepts.",
        check=_ingest_formats_match_ui,
        fix_hint=(
            "Add or remove the format on BOTH sides so they match: "
            "reportUploadService.ts::SUPPORTED_FORMATS (value + label, and the "
            "ReportFormat union) and routers/ingest.py::_SUPPORTED_FORMATS. A new "
            "backend parser also needs its detection wired in _detect_format. If "
            "either registry is refactored, update this guard's parser too."
        ),
    ),
    Guard(
        name="backend.settings-are-consumed",
        description="Every Settings field is read somewhere — no dead config knobs.",
        check=_backend_settings_are_consumed,
        fix_hint="Reference it in code (or a compose/k8s/env surface), or remove the field.",
    ),
    Guard(
        name="frontend.refresh-intervals-from-config",
        description="SWR poll cadences come from config/refreshIntervals.ts tiers.",
        check=_frontend_refresh_intervals_from_config,
        fix_hint="`import { REFRESH_INTERVALS } from '@/config/refreshIntervals'` and use REALTIME / ACTIVE / POLLING / BACKGROUND (0 = disabled is fine).",
    ),
    Guard(
        name="frontend.sdk-symbols-fresh",
        description=(
            "frontend/src/components/live/sdkSymbols.json matches the exported "
            "surface of client/go and client/js, so the /live snippet test checks "
            "real SDK names."
        ),
        check=_frontend_sdk_symbols_fresh,
        fix_hint=(
            "Run `python scripts/gen_sdk_symbols.py` and commit the JSON, then run "
            "`npx vitest run src/components/live/sdkSnippets.test.ts` in frontend/ "
            "and fix any snippet that names a symbol the SDK no longer has."
        ),
    ),
    Guard(
        name="frontend.single-axios",
        description="Only one axios.create() allowed (services/api.ts).",
        check=_frontend_single_axios,
        fix_hint="`import { api } from '@/services/api'` and reuse it (or use getData/postData from services/http.ts).",
    ),
    Guard(
        name="frontend.swr-only-fetching",
        description="Pages must fetch via SWR hooks, not raw fetch/axios.",
        check=_frontend_swr_only_fetching,
        fix_hint="Move the call into a hook under src/hooks/ that wraps useSWR / useProjectScopedSWR.",
    ),
    Guard(
        name="database.single-alembic-head",
        description="Single Alembic head — no merge conflicts in down_revision chain.",
        check=_database_single_alembic_head,
        fix_hint="Re-base your migration's down_revision onto the current head (see feedback_alembic_head_conflicts memory).",
    ),
    Guard(
        name="backend.model-imports-resolve",
        description=(
            "Every 'from app.models.postgres import X' names a real class — a "
            "function-local import of a misspelled model is invisible until it "
            "runs, and a broad except turns it into a warning."
        ),
        check=_backend_model_imports_resolve,
        fix_hint=(
            "Correct the class name (check app/models/postgres.py — e.g. the "
            "perf_baselines table's class is PerfBaseline, not "
            "PerformanceBaseline)."
        ),
    ),
    Guard(
        name="backend.managed-test-case-status-single-writer",
        description=(
            "ManagedTestCase.status transitions are owned exclusively by "
            "services.test_case_lifecycle_service; constructors may set only "
            "the initial state."
        ),
        check=_backend_managed_test_case_status_single_writer,
        fix_hint=(
            "Call test_case_lifecycle_service.transition(...) instead of "
            "assigning status directly. Generic setattr helpers must "
            "explicitly reject the 'status' field."
        ),
    ),
    Guard(
        name="backend.status-enum-vocab",
        description=(
            "Literals filtered against an enum-backed string column "
            "(status, role, channel, ...) must be values of that enum — a mismatched "
            "vocabulary makes the query match nothing, silently and "
            "forever."
        ),
        check=_backend_status_enum_vocab,
        fix_hint=(
            "Build the filter from the enum "
            "(``FlakyQuarantineStatus.QUARANTINED.value``), never from a "
            "hand-written string. See FIX-002: the Fixer selected zero "
            "candidates on every run while reporting success."
        ),
    ),
    Guard(
        name="backend.streaming-body-not-rebound",
        description=(
            "`async with response[\"Body\"] as X` rebinds X to the bare "
            "aiohttp ClientResponse, silently dropping aiobotocore's "
            "StreamingBody proxy — the shape that made S3 stream_object raise "
            "TypeError on every call it ever made."
        ),
        check=_backend_streaming_body_not_rebound,
        fix_hint=(
            "Bind the proxy before entering the context: "
            "``body = response[\"Body\"]`` then ``async with body:`` and use "
            "``body``. Entering the context is still required (it releases the "
            "connection); only the ``as`` is wrong. No behavioural test can "
            "catch this — a no-argument read() works on ClientResponse too, so "
            "the bug stays invisible until someone passes a size."
        ),
    ),
    Guard(
        name="repo.no-gitignored-source",
        description=(
            "No source file is matched by .gitignore — the security globs "
            "(*credentials*, *secrets*, *api_key*) match at every depth and "
            "have twice silently excluded real code from a commit."
        ),
        check=_repo_no_gitignored_source,
        fix_hint=_GITIGNORED_SOURCE_HINT,
    ),
    Guard(
        name="repo.dockerignore-covers-pytest-scratch",
        description=(
            "Every build context's .dockerignore excludes every pytest "
            "scratch-directory spelling — an owner-only leftover fails the "
            "image build's context walk, and each pattern so far was added "
            "after a build had already broken on a spelling it missed."
        ),
        check=_repo_dockerignore_covers_pytest_scratch,
        fix_hint=_DOCKERIGNORE_PYTEST_HINT,
    ),
    Guard(
        name="repo.no-repo-relative-basetemp",
        description=(
            "No tracked command passes a repo-relative --basetemp: pytest's "
            "own default is unique per run and rotated, while an in-repo root "
            "is created owner-only on Windows, hides from git and enters the "
            "Docker build context (186 of them on 2026-09-20)."
        ),
        check=_repo_no_repo_relative_basetemp,
        fix_hint=_BASETEMP_HINT,
    ),
    Guard(
        name="database.downgrade-implemented",
        description="Every migration has a real downgrade() body.",
        check=_database_downgrade_implemented,
        fix_hint="Implement the inverse operations, or add a one-line docstring explaining why rollback is unsupported.",
    ),
    Guard(
        name="agents.base-agent-subclass",
        description="Every agent in app/agents/ subclasses BaseAgent.",
        check=_agents_base_agent_subclass,
        fix_hint="`class FooAgent(BaseAgent):` so stage tracking + decision log + OTEL spans work.",
    ),
    Guard(
        name="agents.log-decision-present",
        description=(
            "Every agent that implements run() calls self.log_decision(...) "
            "at least once — following inheritance, so a subclass that "
            "overrides run() owes its own decision trail."
        ),
        check=_agents_log_decision_present,
        fix_hint=(
            "Log every non-trivial routing/fallback/skip branch via "
            "`await self.log_decision(...)`. A subclass that only extends "
            "behaviour can delegate with `await super().run(state)` instead — "
            "the parent's decisions still fire."
        ),
    ),
    Guard(
        name="agents.pipeline-status-writes-via-state-machine",
        description=(
            "agent_pipeline_runs.status is written only through "
            "app/services/workflow_run_state.py (E7.1). Direct assignment "
            "re-opens the vocabulary drift that produced 'partial', "
            "'cancelled' and the read-time 30-minute 'failed' rewrite."
        ),
        check=_agents_pipeline_status_writes_via_state_machine,
        fix_hint=(
            "Replace `pipeline.status = ...` with "
            "`apply_transition(pipeline, PipelineRunStatus.X, error=...)`, or "
            "`await guarded_transition(db, id, expected=..., to=...)` where two "
            "writers can race."
        ),
    ),
    Guard(
        name="agents.no-partial-pipeline-status",
        description=(
            "AgentPipelineRun.status is never compared with or filtered by the "
            "retired literals 'partial' / 'cancelled' (E7.1, migration 0173)."
        ),
        check=_agents_no_partial_pipeline_status,
        fix_hint=(
            "Degraded runs are status='completed' with "
            "execution_metadata.stage_quality='degraded' (use "
            "workflow_run_state.is_resumable); cancelled runs are "
            "status='failed' with error 'cancelled: ...'."
        ),
    ),
    Guard(
        name="agents.catalog-schema-complete",
        description=(
            "Every registered capability's input schema names a Pydantic model "
            "defined in agent_catalog.CATALOG_SCHEMA_MODULES, so the catalog can "
            "publish its input JSON Schema and invoke wrapper (architecture E1.1)."
        ),
        check=_agents_catalog_schema_complete,
        fix_hint=(
            "Define the input model in one of the modules CATALOG_SCHEMA_MODULES "
            "lists (or add its module there). Without it the catalog entry reads "
            "input_schema_resolved=false and the invoke wrapper accepts only a "
            "SubjectRef."
        ),
    ),
    Guard(
        name="agents.agent-mode-single-writer",
        description=(
            "An agent's mode has one writable home, agent_configs.mode, written "
            "only by services/agent_config_service.py (architecture section 4.1, E4.4)."
        ),
        check=_agents_agent_mode_single_writer,
        fix_hint=(
            "Change an agent's mode through agent_config_service.put_config. A "
            "retired compatibility API must project from agent_configs and stay read-only."
        ),
    ),
    Guard(
        name="workflows.builtins-match-compiled",
        description=(
            "The offline/deep/live definitions remain diff-tested against the "
            "live compiled graph topology with real node executors."
        ),
        check=_workflows_builtins_match_compiled,
        fix_hint=(
            "Keep test_builtin_definitions_compile_to_the_live_graph_topology "
            "parameterized over offline/deep/live, compile definitions.builtin(...) "
            "with workflow.workflow_node_executors(), and compare the complete "
            "_topology of both graphs."
        ),
    ),
    Guard(
        name="reviews.report-producers-create-review-request",
        description=(
            "Every capability whose output is a report contract is planned in a "
            "workflow stage order, so it reaches Finalize, which stages its "
            "ReviewRequest (architecture E8.6)."
        ),
        check=_reviews_report_producers_create_review_request,
        fix_hint=(
            "Plan the stage in an agent_planner _*_STAGES tuple, keep its output "
            "schema in REPORT_OUTPUT_SCHEMAS, and keep Finalize's report_stages / "
            "stage_run_review_request calls. A report that skips Finalize is "
            "distributed without anyone looking at it."
        ),
    ),
    Guard(
        name="reviews.report-consumers-carry-review-block",
        description=(
            "Every API route that returns AI report data attaches the review "
            "envelope, and every MCP tool that returns one appends review_state "
            "(architecture E8.6)."
        ),
        check=_reviews_report_consumers_carry_review_block,
        fix_hint=(
            "In a router: envelope = await review_envelope_for_run(db, run_id); "
            "merge envelope.fields() into the payload and envelope.apply_headers(response). "
            "In an MCP tool: end the result with review_notice.review_lines(data)."
        ),
    ),
    Guard(
        name="agents.capability-has-executor",
        description=(
            "Every capability in the registry is actually executed by "
            "something: planned in a workflow stage order, spawned as a "
            "child, exposed on demand, or runtime bookkeeping."
        ),
        check=_agents_capability_has_executor,
        fix_hint=(
            "Either add the stage to the right _*_STAGES tuple in "
            "app/services/agent_planner.py, or declare how it really runs: "
            "_capability(\"name\", execution=\"on_demand\", ...). "
            "defect_commander read as a mutating pipeline stage for months "
            "while having no executor at all."
        ),
    ),
    Guard(
        name="agents.routing-metadata",
        description="analysis_router.classify_test populates the _routing dict on every return.",
        check=_agents_routing_metadata_populated,
        fix_hint="Set `result['_routing'] = {...}` before returning from classify_test (mode_requested / mode_resolved / mode_used / fallback_*).",
    ),
    Guard(
        name="ai.prompt-manifest-sync",
        description=(
            "Every LLM prompt (registry + MCP templates) matches its pinned "
            "hash in prompt_manifest.json, and prompts plus model-routing and "
            "reviewer sources carry a green eval-gate attestation."
        ),
        check=_ai_prompt_manifest_sync,
        fix_hint=(
            "Bump the prompt's version in app/services/prompt_registry.py "
            "(or PROMPT_TEMPLATE_VERSIONS for mcp.* prompts), then: "
            + _PROMPT_ATTEST_HINT
            + ". See architecture/AI_EVALUATION.md."
        ),
    ),
    Guard(
        name="ci.every-test-suite-runs",
        description=(
            "Every tracked test suite (a tests/ dir, or a test file outside "
            "one) is executed by a workflow step — a suite nothing runs is "
            "decoration (the MCP auth-gate tests were, re-audit N2)."
        ),
        check=_ci_every_test_suite_runs,
        fix_hint=(
            "Add a step that runs the suite (pytest <path>, npm test, go test, "
            "mvn test) to .github/workflows/ci.yml. A suite that genuinely "
            "cannot run in CI goes in _SUITES_NOT_RUN_IN_CI with the reason."
        ),
    ),
    Guard(
        name="ci.dependabot-covers-every-manifest",
        description=(
            "Every tracked package manifest (requirements/pyproject/setup.py/"
            "Pipfile, package.json, pom.xml, build.gradle, Cargo.toml, go.mod, "
            "Dockerfile, docker-compose*.yml) and the workflows have a "
            ".github/dependabot.yml entry, "
            "`directory:` or `directories:` (re-audit M23, QA-B45-P4)."
        ),
        check=_ci_dependabot_covers_every_manifest,
        fix_hint=(
            "Add `- package-ecosystem: <eco>` with `directory: /<dir>` to "
            ".github/dependabot.yml. Sample projects go in _DEPENDABOT_EXEMPT "
            "with the reason."
        ),
    ),
    Guard(
        name="repo.no-local-only-paths",
        description=(
            "No tracked path matches scripts/local-only-paths.txt (run evidence, "
            "working notes, live probes, owner tooling), and .gitignore ignores each."
        ),
        check=_repo_no_local_only_paths,
        fix_hint=(
            "Keep the file on disk but out of git: `git rm --cached <path>` and add "
            "it to .gitignore. If it should be public after all, remove its "
            "pattern from scripts/local-only-paths.txt and .gitignore together."
        ),
    ),
    Guard(
        name="repo.no-private-markers",
        description=(
            "No tracked file names the private host testlookup.local, a Windows "
            "user-profile path, a 192.168.x.y address outside tests, or a "
            "real-looking qai_ API key."
        ),
        check=_repo_no_private_markers,
        fix_hint=(
            "Use testlookup.localhost / localhost / testlookup.example.com, "
            "repo-relative paths, a documented placeholder (qai_your_api_key_here), "
            "and put site addresses in local site configuration "
            "(TESTLOOKUP_K3S_ENV)."
        ),
    ),
    Guard(
        name="repo.no-bare-name-package-install",
        description=(
            "No tracked file tells a reader to `pip install testlookup...` or "
            "`npm install testlookup...` by bare name; the names are not registered."
        ),
        check=_repo_no_bare_name_package_install,
        fix_hint=(
            "Write the supported install: a path (`pip install ./cli`, "
            "`pip install .` in the SDK directory), the wheel or tarball the "
            "deployment serves, or `name @ git+https://...`. A line that names the "
            "bare form only to warn against it goes in _BARE_INSTALL_MENTIONS."
        ),
    ),
    Guard(
        name="licenses.shipped-allowlist",
        description=(
            "Every shipped npm package and Python dependency is under a license on "
            "scripts/license-allowlist.json; GPL/AGPL/LGPL/SSPL/BUSL/non-commercial "
            "are refused outright."
        ),
        check=_licenses_shipped_allowlist,
        fix_hint=(
            "Pick a dependency under a permissive license. A new Python dependency "
            "needs its SPDX license in scripts/license-allowlist.json; an npm "
            "package without a license field needs an npm_overrides entry after "
            "you have checked its LICENSE file."
        ),
    ),
    Guard(
        name="deps.no-python-jose",
        description=(
            "No manifest declares python-jose and no Python file imports it, "
            "stubs it into sys.modules, or skips on it (GHSA-3qf3-8w2g-rqmx, "
            "unfixed; the backend signs with PyJWT)."
        ),
        check=_deps_no_python_jose,
        fix_hint=(
            "Use PyJWT. Import JWTError / ExpiredSignatureError from "
            "app.core.security; a test that needs the JWT library skips on "
            "pytest.importorskip('jwt')."
        ),
    ),
    Guard(
        name="k3s.build-tag-placeholder",
        description=(
            "k8s/overlays/k3s/kustomization.yaml must keep newTag: "
            "BUILD_TAG_PLACEHOLDER for every locally-built image at rest."
        ),
        check=_k3s_build_tag_placeholder,
        fix_hint=(
            "Run `git checkout -- k8s/overlays/k3s/kustomization.yaml` "
            "to restore the placeholder. A previous deploy-k3s.sh run "
            "was likely killed before its EXIT trap could fire."
        ),
    ),
]

GUARD_BY_NAME = {g.name: g for g in GUARDS}


# ── CLI ──────────────────────────────────────────────────────────────────────


def _run_count_guard(guard: Guard, update_baseline: bool) -> bool:
    """A count ratchet: its check compares per-file counts with its own JSON
    baseline, so there are no fingerprints to subtract here."""
    if update_baseline:
        assert guard.update is not None
        guard.update()
        print(f"{BLUE}== {guard.name}{RESET}: wrote per-file counts to "
              f"{guard.baseline_path.relative_to(REPO_ROOT).as_posix()}")
        return True
    new = guard.check()
    if not new:
        print(f"{GREEN}OK{RESET}  {guard.name} {DIM}({guard.description}){RESET}")
        return True
    print(f"{RED}FAIL{RESET} {guard.name} -- {len(new)} file"
          f"{'s' if len(new) != 1 else ''} above the baseline count:")
    for v in new:
        print(f"    {v.format()}")
    if guard.fix_hint:
        print(f"  {DIM}fix: {guard.fix_hint}{RESET}")
    return False


def run_guard(guard: Guard, update_baseline: bool) -> bool:
    if guard.update is not None:
        return _run_count_guard(guard, update_baseline)
    baseline = guard.load_baseline()
    raw = assign_occurrences(guard.check())
    keys = {v.key for v in raw}

    # Entries that are not 16-hex fingerprints are leftovers from the old
    # <relpath>:<lineno> scheme. They tolerate nothing, so say so loudly
    # instead of letting the guard report every baselined violation as new
    # with no explanation.
    legacy = sorted(k for k in baseline if not _BASELINE_KEY_RE.match(k))
    fingerprints = {k for k in baseline if _BASELINE_KEY_RE.match(k)}

    new = [v for v in raw if v.key not in fingerprints]
    stale = fingerprints - keys

    if update_baseline:
        guard.save_baseline(raw)
        if not guard.baseline_path.exists():
            print(f"{BLUE}== {guard.name}{RESET}: clean, and has no baseline "
                  f"file — left without one (absolute rule, not a ratchet)")
        else:
            print(f"{BLUE}== {guard.name}{RESET}: wrote {len(keys)} entries to "
                  f"{guard.baseline_path.relative_to(REPO_ROOT)}")
        return True

    if legacy:
        print(f"{YELLOW}!!{RESET}  {guard.name}: {len(legacy)} baseline "
              f"{'entries use' if len(legacy) != 1 else 'entry uses'} the old "
              f"<path>:<lineno> format and now tolerate nothing. Regenerate "
              f"with `python scripts/quality_gate.py --only {guard.name} "
              f"--update-baseline`.")
        for k in legacy:
            print(f"    {DIM}legacy: {k}{RESET}")

    if not new and not stale and not legacy:
        print(f"{GREEN}OK{RESET}  {guard.name} {DIM}({guard.description}){RESET}")
        return True

    if stale:
        # Baseline drift means the code is cleaner than the baseline
        # claims. Not a failure — just nudge the developer to rerun
        # ``--update-baseline``. The key is a hash, so print the annotation
        # recorded beside it or the entry is unactionable.
        print(f"{YELLOW}!!{RESET}  {guard.name}: {len(stale)} baseline "
              f"entries are stale (the code is fixed). Run "
              f"`python scripts/quality_gate.py --only {guard.name} "
              f"--update-baseline` to prune.")
        for k in sorted(stale, key=lambda e: (baseline.get(e, ""), e)):
            note = baseline.get(k) or "(no recorded location)"
            print(f"    {DIM}stale: {k}  {note}{RESET}")

    if new:
        print(f"{RED}FAIL{RESET} {guard.name} -- {len(new)} new violation"
              f"{'s' if len(new) != 1 else ''}:")
        for v in new:
            print(f"    {v.format()}")
        if guard.fix_hint:
            print(f"  {DIM}fix: {guard.fix_hint}{RESET}")
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true",
                        help="Print every guard name and exit.")
    parser.add_argument("--only", nargs="+", metavar="GUARD",
                        help="Run a subset of guards (by name).")
    parser.add_argument("--update-baseline", action="store_true",
                        help="Rewrite the baseline file(s) for the selected guard(s). "
                             "Disabled in CI by convention — review baseline changes in PRs.")
    args = parser.parse_args()

    if args.list:
        for g in GUARDS:
            print(f"  {g.name:<40}  {g.description}")
        return 0

    selected: list[Guard]
    if args.only:
        unknown = [n for n in args.only if n not in GUARD_BY_NAME]
        if unknown:
            print(f"{RED}unknown guard(s){RESET}: {unknown}", file=sys.stderr)
            print(f"  valid names: {', '.join(GUARD_BY_NAME)}", file=sys.stderr)
            return 2
        selected = [GUARD_BY_NAME[n] for n in args.only]
    else:
        selected = GUARDS

    print(f"{BLUE}TestLookup quality gate — {len(selected)} guard"
          f"{'s' if len(selected) != 1 else ''}{RESET}")
    failures = 0
    for g in selected:
        ok = run_guard(g, update_baseline=args.update_baseline)
        if not ok:
            failures += 1

    if failures:
        print(f"\n{RED}quality gate FAILED -- {failures} guard"
              f"{'s' if failures != 1 else ''} blocked{RESET}", file=sys.stderr)
        return 1
    print(f"\n{GREEN}quality gate passed{RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
