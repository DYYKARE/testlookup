"""CODEOWNERS import + path-owner resolution (Epic 8 US-8.3 / US-8.4).

This module turns a GitHub ``CODEOWNERS`` file into ``path`` rows in the
existing ``service_ownership_rules`` table — **no new table, no migration**.
A CODEOWNERS line ``glob  @owner1 @owner2`` becomes one rule:

    match_type    = "path"
    match_pattern = <the raw CODEOWNERS pattern, verbatim>
    service_name  = "CODEOWNERS"          ← provenance marker (see below)
    team_name     = <primary owner handle, e.g. "@org/team" or "@alice">
    team_contact  = <full space-joined owner list>
    priority      = <file order; LATER lines get HIGHER priority>

Matching is GitHub-CODEOWNERS-faithful (``_codeowners_pattern_to_regex``):
``*`` never crosses ``/`` (so ``docs/*`` matches only direct children —
use ``docs/**`` for nested), ``**`` spans segments, a pattern without a
``/`` matches at any depth, and a leading ``/`` (or any interior ``/``)
anchors to the repo root. Rows imported before this change (stored in the
old fnmatch-normalised form, e.g. ``build/**``) still match equivalently.

Provenance
----------
Imported rows are tagged with ``service_name == "CODEOWNERS"`` (the ``created_by``
column is a ``users.id`` FK and can't hold a sentinel string). A re-import
deletes exactly the rows carrying that marker for the project and re-inserts —
so hand-authored rules (any other ``service_name``) survive untouched.

Last-match-wins
---------------
GitHub's CODEOWNERS resolves to the **last** matching line. The ownership
resolver (``ownership_resolver_service.resolve_test_ownership``) iterates rules
in ``priority DESC`` order and returns the first match, so encoding later file
lines as higher priorities reproduces GitHub's semantics exactly.

Acquisition paths
-----------------
* **fetch** — pull the file over the GitHub Contents API, reusing the
  ``github_checks_service`` connector (PAT via ``secret_service``, SSRF egress
  guard, ``async_retry``, ``AI_OFFLINE_MODE`` hard gate + ``github_checks``
  feature flag). Never raises.
* **text** — the raw CODEOWNERS body posted in the request (air-gapped /
  paste-upload). No egress.

Transaction discipline: the import helper stages (one bulk ``DELETE`` +
``db.add`` + ``flush``) and returns; the **router owns the single commit**.
"""
from __future__ import annotations

import base64
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Optional

import httpx
import structlog
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.http_client import create_integration_http_client
from app.models.postgres import (
    Project,
    ProjectMember,
    ServiceOwnershipRule,
    TestCase,
    TestRun,
    User,
)
from app.services.url_safety import IntegrationScope

logger = structlog.get_logger(__name__)

# Provenance marker written to ``service_name`` on every imported row. A
# re-import scopes its "replace" to exactly these rows.
CODEOWNERS_SERVICE = "CODEOWNERS"

# Candidate paths GitHub honours for a CODEOWNERS file, in resolution order.
_CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")

# Column caps mirror the ORM (``match_pattern`` String(500), ``team_name``
# String(255), ``team_contact`` String(500)).
_PATTERN_CAP = 500
_TEAM_NAME_CAP = 255
_TEAM_CONTACT_CAP = 500

# Hard cap on entries accepted per import — a pathological CODEOWNERS file
# must not turn one request into tens of thousands of row inserts.
MAX_IMPORT_ENTRIES = 5000

# Hand-authored ``path`` rules that must always beat CODEOWNERS should use
# priorities at or above this band; imported rules occupy ``0..N`` (file
# order). The import logs a warning when hand-authored rules sit inside the
# imported band (they'd interleave under the resolver's priority-DESC scan).
HAND_AUTHORED_PRIORITY_BAND = 1_000_000


# ── Parser ──────────────────────────────────────────────────────────────────


@dataclass
class CodeownersEntry:
    """One effective CODEOWNERS line: the raw pattern and its owner tokens
    (in file order; first is the primary owner)."""

    pattern: str
    owners: list[str] = field(default_factory=list)


def _translate_glob_body(p: str) -> str:
    """Glob → regex body with CODEOWNERS/gitignore wildcard semantics:
    ``**/`` → zero-or-more directories, ``**`` → anything (crosses ``/``),
    ``*`` → anything within one segment, ``?`` → one non-``/`` char."""
    i, n, out = 0, len(p), ""
    while i < n:
        c = p[i]
        if c == "*":
            if i + 1 < n and p[i + 1] == "*":
                if i + 2 < n and p[i + 2] == "/":
                    out += "(?:.*/)?"
                    i += 3
                    continue
                out += ".*"
                i += 2
                continue
            out += "[^/]*"
            i += 1
            continue
        if c == "?":
            out += "[^/]"
            i += 1
            continue
        out += re.escape(c)
        i += 1
    return out


@lru_cache(maxsize=4096)
def _codeowners_pattern_to_regex(pattern: str) -> "re.Pattern[str]":
    """Compile a CODEOWNERS pattern into a regex over repo-relative file
    paths, faithful to GitHub's documented semantics:

    * ``*`` matches within a path segment only — ``docs/*`` matches
      ``docs/a.md`` but NOT ``docs/sub/a.md`` (GitHub's own example).
    * ``**`` spans segments — ``docs/**`` matches both; ``a/**/b`` also
      matches ``a/b`` (zero directories).
    * ``?`` matches exactly one non-``/`` character.
    * A pattern with no ``/`` (other than a trailing one) matches at any
      depth (``*.py`` matches ``src/a.py``); a leading ``/`` — or any
      interior ``/`` (gitignore rule) — anchors to the repo root.
    * A trailing ``/`` is a directory rule: everything under a matching
      directory matches.
    * A pattern naming a file/dir without a trailing wildcard also matches
      everything under it (gitignore directory-content semantics).

    NOT implemented (rare in real files, escaped literally): character
    ranges ``[a-z]`` and ``!`` negation (GitHub itself rejects ``!``).
    """
    p = (pattern or "").strip()
    dir_rule = p.endswith("/")
    p = p.rstrip("/")
    anchored = p.startswith("/")
    if anchored:
        p = p.lstrip("/")
    elif "/" in p:
        anchored = True  # gitignore: any interior slash anchors to the root
    body = _translate_glob_body(p)
    prefix = "^" if anchored else r"^(?:.*/)?"
    if dir_rule:
        suffix = "/.*$"
    elif p.endswith("*") or p.endswith("?"):
        suffix = "$"
    else:
        suffix = "(?:/.*)?$"
    return re.compile(prefix + body + suffix)


def _looks_like_owner(token: str) -> bool:
    """A CODEOWNERS owner is ``@user`` / ``@org/team`` or a bare email."""
    if token.startswith("@") and len(token) > 1:
        return True
    return "@" in token and "." in token.split("@")[-1]


def parse_codeowners(text: str) -> list[CodeownersEntry]:
    """Parse a CODEOWNERS body into ordered entries.

    * ``#`` comments and blank lines are ignored (a ``#`` beginning a line is a
      comment; inline trailing comments are NOT stripped — GitHub treats ``#``
      inside a line literally, and so do we).
    * Each remaining line is ``pattern owner...``. A line with a pattern but
      **no owners** clears ownership in GitHub; we can't represent "no owner"
      as a rule, so such lines are dropped (they never assign anyone).
    * Order is preserved so the caller can encode last-match-wins via priority.
    """
    entries: list[CodeownersEntry] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        pattern = parts[0]
        owners = [tok for tok in parts[1:] if _looks_like_owner(tok)]
        if not owners:
            # Pattern with no valid owner token → nothing to assign.
            continue
        entries.append(CodeownersEntry(pattern=pattern, owners=owners))
    return entries


# ── Import (idempotent, CODEOWNERS-scoped replace) ──────────────────────────


async def import_codeowners_rules(
    db: AsyncSession,
    *,
    project_id: uuid.UUID,
    text: str,
    actor_id: Optional[uuid.UUID],
) -> dict[str, Any]:
    """Replace the project's CODEOWNERS-sourced ``path`` rules from ``text``.

    Deletes only rows tagged ``service_name == "CODEOWNERS"`` (hand-authored
    rules survive) in ONE bulk statement, then inserts one rule per parsed
    entry. ``priority`` is the file-order index so later lines win (GitHub
    last-match-wins) — imported rules therefore occupy the ``0..N`` priority
    band. Hand-authored ``path`` rules that must always beat CODEOWNERS
    should use ``priority >= HAND_AUTHORED_PRIORITY_BAND`` (1,000,000); the
    import warns when hand-authored rules sit inside the imported band.

    Raises ``ValueError`` when the file parses to more than
    ``MAX_IMPORT_ENTRIES`` entries (the router maps this to a 422).

    Stages the writes and returns a summary; the caller commits.
    """
    entries = parse_codeowners(text)
    if len(entries) > MAX_IMPORT_ENTRIES:
        raise ValueError(
            f"CODEOWNERS parses to {len(entries)} entries; "
            f"the import cap is {MAX_IMPORT_ENTRIES}"
        )

    # Scope the replace to CODEOWNERS-sourced rows for this project only —
    # one bulk DELETE, not a per-row ORM delete loop.
    delete_result = await db.execute(
        delete(ServiceOwnershipRule).where(
            ServiceOwnershipRule.project_id == project_id,
            ServiceOwnershipRule.service_name == CODEOWNERS_SERVICE,
        )
    )
    _rc = getattr(delete_result, "rowcount", None)
    replaced = _rc if isinstance(_rc, int) and _rc >= 0 else 0

    created = 0
    for idx, entry in enumerate(entries):
        primary = entry.owners[0]
        rule = ServiceOwnershipRule(
            project_id=project_id,
            match_type="path",
            match_pattern=entry.pattern[:_PATTERN_CAP],
            service_name=CODEOWNERS_SERVICE,
            team_name=primary[:_TEAM_NAME_CAP],
            team_contact=(" ".join(entry.owners))[:_TEAM_CONTACT_CAP],
            # Later file lines → higher priority → win under the resolver's
            # priority-DESC iteration (last-match-wins).
            priority=idx,
            created_by=actor_id,
        )
        db.add(rule)
        created += 1

    await db.flush()

    # Warn when hand-authored path rules sit inside the imported priority
    # band (0..N) — they'd interleave with imported lines instead of
    # cleanly winning or losing. Best-effort observability, never fatal.
    if created:
        overlap_count = (
            await db.execute(
                select(func.count())
                .select_from(ServiceOwnershipRule)
                .where(
                    ServiceOwnershipRule.project_id == project_id,
                    ServiceOwnershipRule.match_type == "path",
                    ServiceOwnershipRule.service_name != CODEOWNERS_SERVICE,
                    ServiceOwnershipRule.priority < created,
                )
            )
        ).scalar() or 0
        if overlap_count:
            logger.warning(
                "codeowners_import_priority_band_overlap",
                project_id=str(project_id),
                hand_authored_rules_in_band=int(overlap_count),
                imported_band_top=created - 1,
                hint=f"hand-authored path rules should use priority >= {HAND_AUTHORED_PRIORITY_BAND}",
            )

    logger.info(
        "codeowners_imported",
        project_id=str(project_id),
        parsed_entries=len(entries),
        rules_created=created,
        rules_replaced=replaced,
    )
    return {
        "imported": len(entries),
        "rules_created": created,
        "rules_replaced": replaced,
        "coverage": {"path_rules": created},
    }


# ── Fetch over the GitHub Contents API ──────────────────────────────────────


async def fetch_codeowners_text(
    db: AsyncSession, project_id: uuid.UUID, *, user: Optional[User] = None,
) -> tuple[Optional[str], str]:
    """Fetch the repo's CODEOWNERS file. Returns ``(text | None, detail)``.

    Reuses ``github_checks_service`` for the connector plumbing: the compound
    ``AI_OFFLINE_MODE`` + ``github_checks`` gate, the per-project integration
    row, the PAT from ``secret_service``, the SSRF egress guard, and
    ``async_retry``. Never raises — every failure returns ``(None, reason)`` so
    the endpoint can 422/409 cleanly instead of 500ing.
    """
    from app.services import github_checks_service as gh

    if not await gh._post_allowed(db, project_id=project_id, user=user):
        return None, "offline_or_flag_off"

    integration = await gh.get_integration(db, project_id)
    if integration is None or not integration.enabled:
        return None, "integration_disabled_or_missing"

    from app.services import github_auth

    _cred = await github_auth.get_github_token(db, project_id, integration=integration)
    pat = _cred.token if _cred else None
    if not pat:
        return None, "no_pat_configured"

    api_base = integration.api_base_url.rstrip("/")
    headers = {
        "Authorization": f"Bearer {pat}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "TestLookup/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    from app.services.resilience import async_retry

    last_detail = "not_found"
    for rel_path in _CODEOWNERS_PATHS:
        url = (
            f"{api_base}/repos/{integration.repo_owner}/"
            f"{integration.repo_name}/contents/{rel_path}"
        )
        block = await gh._ssrf_block_reason(url, scope=IntegrationScope.GITHUB)
        if block:
            return None, f"blocked_unsafe_target:{block}"

        async def _do_get(target: str = url) -> httpx.Response:
            async with create_integration_http_client(
                scope=IntegrationScope.GITHUB, timeout=15.0
            ) as client:
                return await client.get(target, headers=headers)

        try:
            resp: httpx.Response = await async_retry(
                _do_get,
                max_retries=3,
                base_delay=1.0,
                operation_name="codeowners_fetch",
            )
        except Exception as exc:  # noqa: BLE001 — never raise to the endpoint
            logger.warning(
                "codeowners_fetch_failed",
                project_id=str(project_id),
                path=rel_path,
                error=str(exc),
            )
            last_detail = f"error:{type(exc).__name__}"
            continue

        if resp.status_code == 404:
            last_detail = "not_found"
            continue
        if resp.status_code != 200:
            last_detail = f"http_{resp.status_code}"
            continue

        body = resp.json() if resp.content else {}
        content_b64 = body.get("content") or ""
        if not content_b64:
            # A 200 with no content decodes to "" and would report a
            # "successful" import of zero rules — call it what it is.
            last_detail = "empty_content"
            continue
        try:
            decoded = base64.b64decode(content_b64).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            last_detail = "decode_error"
            continue
        logger.info(
            "codeowners_fetched",
            project_id=str(project_id),
            path=rel_path,
            bytes=len(decoded),
        )
        return decoded, f"fetched:{rel_path}"

    return None, last_detail


# ── Path-owner resolution (US-8.4) ──────────────────────────────────────────
#
# Shared by the assignment service (assign time) and the /my-failures inbox
# (read-time reason derivation). Kept here so the two surfaces agree on which
# rule matches a path and how an owner handle resolves to a User.


async def load_path_rules(
    db: AsyncSession, project_id: uuid.UUID,
) -> list[ServiceOwnershipRule]:
    """Active ``path`` ownership rules for the project, priority DESC (so a
    first-match iteration honours priority / last-match-wins)."""
    result = await db.execute(
        select(ServiceOwnershipRule)
        .where(
            ServiceOwnershipRule.project_id == project_id,
            ServiceOwnershipRule.match_type == "path",
            ServiceOwnershipRule.is_active.is_(True),
        )
        .order_by(
            ServiceOwnershipRule.priority.desc(),
            ServiceOwnershipRule.created_at,
        )
    )
    return list(result.scalars().all())


def match_path_rule(
    path: str, rules: list[ServiceOwnershipRule],
) -> Optional[ServiceOwnershipRule]:
    """First rule whose pattern matches ``path`` (rules pre-sorted priority
    DESC).

    GitHub-CODEOWNERS-faithful matching via ``_codeowners_pattern_to_regex``
    (segment-scoped ``*``, root anchoring — see that function's docstring).
    This function is the single matcher for BOTH the assignment service and
    the /my-failures inbox reason derivation, so those two surfaces never
    disagree. Case-insensitive, matching the pre-audit behavior.
    """
    if not path:
        return None
    target = path.replace("\\", "/").lstrip("/").lower()
    for rule in rules:
        pattern = (rule.match_pattern or "").strip().lower()
        if not pattern:
            continue
        if _codeowners_pattern_to_regex(pattern).match(target):
            return rule
    return None


def owner_handle_for_rule(rule: ServiceOwnershipRule) -> Optional[str]:
    """The single-user owner handle a rule resolves to, or ``None``.

    ``@org/team`` team handles have no single user → ``None`` (the caller falls
    through to the next precedence; we never assign to a stranger). ``@alice``
    and bare-email owners resolve; the leading ``@`` is stripped.
    """
    handle = (rule.team_name or "").strip()
    if handle.startswith("@"):
        handle = handle[1:]
    if not handle or "/" in handle:
        return None
    return handle


async def resolve_handles_to_users(
    db: AsyncSession, handles: set[str], *, project_id: uuid.UUID,
) -> dict[str, uuid.UUID]:
    """Map ``@handle``/email → ``users.id`` by ``username`` or ``email``
    (case-insensitive), **scoped to members of ``project_id``**. Keyed by the
    lowercased handle. Unmatched handles are simply absent — the caller
    treats absence as "unresolvable → skip".

    The membership join is a security boundary: without it a CODEOWNERS
    handle could route failures (including stack traces via the inbox) to a
    user with no access to the project. Admins resolve only if they are
    members too — strict is correct here.
    """
    lowered = {h.lower() for h in handles if h}
    if not lowered:
        return {}
    rows = (
        await db.execute(
            select(User.id, User.username, User.email)
            .join(ProjectMember, ProjectMember.user_id == User.id)
            .where(
                ProjectMember.project_id == project_id,
                or_(
                    func.lower(User.username).in_(lowered),
                    func.lower(User.email).in_(lowered),
                ),
            )
        )
    ).all()
    mapping: dict[str, uuid.UUID] = {}
    for r in rows:
        if r.username and r.username.lower() in lowered:
            mapping.setdefault(r.username.lower(), r.id)
        if r.email and r.email.lower() in lowered:
            mapping.setdefault(r.email.lower(), r.id)
    return mapping


def assignment_reason(rule: ServiceOwnershipRule) -> str:
    """Compact human reason for the inbox, e.g. ``via CODEOWNERS: src/api/**``.
    Non-CODEOWNERS path rules read ``via path rule: <pattern>``."""
    source = (
        "CODEOWNERS" if rule.service_name == CODEOWNERS_SERVICE else "path rule"
    )
    return f"via {source}: {rule.match_pattern}"


# ── Java source roots (FAIL-08) ─────────────────────────────────────────────
#
# A JVM frame names a class and a file (``at com.acme.pay.CheckoutTest.pays(
# CheckoutTest.java:42)``), never a repo path. ``projects.source_roots`` (a
# JSON list of ``{"prefix": <dotted package prefix, "" = any>, "root":
# <repo-relative dir>}`` in priority order; NULL / [] = none) is what every
# locator in this module, the ingest-time assignment and the check-run
# annotations use to place it. No default root exists: with none, Java stays
# unlocated exactly as before.

MAX_SOURCE_ROOTS = 20
SOURCE_ROOTS_TOO_MANY = f"At most {MAX_SOURCE_ROOTS} source roots."
_SOURCE_ROOT_INVALID = (
    'Source root "{root}" must be a relative path inside the repository '
    "(letters, digits, . _ - /; no ..)."
)
_PREFIX_INVALID = 'Package prefix "{prefix}" must be a dotted Java package, e.g. com.acme.pay.'
_PREFIX_DUPLICATE = 'Package prefix "{prefix}" is listed twice.'
_ROOT_CHARS_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_JAVA_PACKAGE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\.[A-Za-z_][A-Za-z0-9_]*)*$")
# The preview / coverage sample (the same rows compute_coverage reads).
_SAMPLE_TRACE_CHARS = 4000
_PREVIEW_EXAMPLES = 5


class SourceRootsError(ValueError):
    """A source-roots list the service refuses; ``str(exc)`` is the 422 text."""


def _entry_field(entry: Any, name: str) -> Any:
    if isinstance(entry, dict):
        return entry.get(name)
    return getattr(entry, name, None)


def _clean_source_root(entry: Any) -> dict[str, str]:
    """One entry, stripped and shape-checked; raises ``SourceRootsError``."""
    prefix_raw = _entry_field(entry, "prefix")
    root_raw = _entry_field(entry, "root")
    prefix = prefix_raw.strip() if isinstance(prefix_raw, str) else ""
    root = root_raw.strip() if isinstance(root_raw, str) else ""
    if prefix_raw is not None and not isinstance(prefix_raw, str):
        raise SourceRootsError(_PREFIX_INVALID.format(prefix=prefix_raw))
    shown = root_raw if isinstance(root_raw, str) else ""
    if (
        not root
        or root.startswith("/")
        or re.match(r"^[A-Za-z]:", root)
        or "\\" in root
        or "://" in root
        or not _ROOT_CHARS_RE.match(root)
    ):
        raise SourceRootsError(_SOURCE_ROOT_INVALID.format(root=shown.strip()))
    root = root.rstrip("/")
    if not root or any(part == ".." for part in root.split("/")):
        raise SourceRootsError(_SOURCE_ROOT_INVALID.format(root=shown.strip()))
    if prefix and not _JAVA_PACKAGE_RE.match(prefix):
        raise SourceRootsError(_PREFIX_INVALID.format(prefix=prefix))
    return {"prefix": prefix, "root": root}


def validate_source_roots(raw: Any) -> list[dict[str, str]]:
    """The stored form of a source-roots list, or ``SourceRootsError`` with
    the one 422 text the API shows (more than 20; a root that is not a
    relative in-repo path; a prefix that is not a dotted package; a prefix
    listed twice). Order is kept: it is the priority order."""
    entries = list(raw or [])
    if len(entries) > MAX_SOURCE_ROOTS:
        raise SourceRootsError(SOURCE_ROOTS_TOO_MANY)
    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in entries:
        item = _clean_source_root(entry)
        if item["prefix"] in seen:
            raise SourceRootsError(_PREFIX_DUPLICATE.format(prefix=item["prefix"]))
        seen.add(item["prefix"])
        cleaned.append(item)
    return cleaned


def sanitize_stored_source_roots(raw: Any) -> list[dict[str, str]]:
    """The READ-side twin of ``validate_source_roots``: a bad entry (a
    hand-edited row) is DROPPED, never raised — every locator runs on a read
    or ingest path that must not fail because of one bad root."""
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in raw:
        if len(cleaned) >= MAX_SOURCE_ROOTS:
            break
        if not isinstance(entry, dict):
            continue
        try:
            item = _clean_source_root(entry)
        except SourceRootsError:
            continue
        if item["prefix"] in seen:
            continue
        seen.add(item["prefix"])
        cleaned.append(item)
    return cleaned


async def load_source_roots(
    db: AsyncSession, project_id: Optional[uuid.UUID],
) -> list[dict[str, str]]:
    """``Project.source_roots`` for ``project_id``: ``[]`` when NULL, unknown
    or unreadable; an entry failing validation is dropped. One statement;
    never raises (a locator caller is an inbox read, an ingest step or a
    check-run post — none may fail over this)."""
    if project_id is None:
        return []
    try:
        raw = await db.scalar(
            select(Project.source_roots).where(Project.id == project_id)
        )
    except Exception as exc:  # noqa: BLE001 — a read path must not fail on this
        logger.warning(
            "source_roots_load_failed",
            project_id=str(project_id),
            error=type(exc).__name__,
        )
        return []
    return sanitize_stored_source_roots(raw)


def locate_failure_path(
    stack_trace: Optional[str],
    error_message: Optional[str],
    *,
    java_roots: Optional[list[dict[str, str]]] = None,
) -> Optional[str]:
    """Repo-relative failure path from a stack trace / error message, or
    ``None``. Reuses ``github_checks_service.locate_in_trace`` (Python + JS/TS,
    and Java only through the project's ``java_roots``) — a non-locatable
    failure has no path and must fall through to the QA-lead pool."""
    from app.services.github_checks_service import locate_in_trace

    loc = (
        locate_in_trace(stack_trace, java_roots=java_roots)
        or locate_in_trace(error_message, java_roots=java_roots)
    )
    return loc[0] if loc else None


async def codeowners_reasons_for_rows(
    db: AsyncSession, rows: list[Any],
) -> dict[uuid.UUID, str]:
    """Best-effort read-time reason map for inbox rows.

    ``rows`` need ``.id``, ``.project_id``, ``.assigned_to_user_id``,
    ``.stack_trace``, ``.error_message``. A row gets a reason only when its
    located path matches a path rule whose resolved owner **equals the row's
    current assignee** — i.e. the row was (or would have been) assigned via
    path ownership. Rows spanning multiple projects are grouped so rules load
    once per project. Never raises.
    """
    reasons: dict[uuid.UUID, str] = {}
    by_project: dict[uuid.UUID, list[Any]] = {}
    for row in rows:
        pid = getattr(row, "project_id", None)
        if pid is None or getattr(row, "assigned_to_user_id", None) is None:
            continue
        by_project.setdefault(pid, []).append(row)

    for pid, prows in by_project.items():
        try:
            path_rules = await load_path_rules(db, pid)
            if not path_rules:
                continue
            handles = {
                h
                for h in (owner_handle_for_rule(r) for r in path_rules)
                if h
            }
            handle_map = await resolve_handles_to_users(db, handles, project_id=pid)
            # FAIL-08: once per project, with its path rules (never per row).
            java_roots = await load_source_roots(db, pid)
            for row in prows:
                path = locate_failure_path(
                    getattr(row, "stack_trace", None),
                    getattr(row, "error_message", None),
                    java_roots=java_roots,
                )
                if not path:
                    continue
                rule = match_path_rule(path, path_rules)
                if rule is None:
                    continue
                handle = owner_handle_for_rule(rule)
                if not handle:
                    continue
                uid = handle_map.get(handle.lower())
                if uid is not None and uid == row.assigned_to_user_id:
                    reasons[row.id] = assignment_reason(rule)
        except Exception as exc:  # noqa: BLE001 — inbox must not 500 on this
            logger.warning(
                "codeowners_reason_derivation_failed",
                project_id=str(pid),
                affected_rows=len(prows),
                error=str(exc),
            )
            continue
    return reasons


# ── Coverage (US-8.3) ───────────────────────────────────────────────────────


async def compute_coverage(
    db: AsyncSession,
    project_id: uuid.UUID,
    *,
    lookback_days: int = 30,
    sample_cap: int = 500,
) -> dict[str, Any]:
    """Fraction of recent failing-test locations covered by a ``path`` rule.

    Samples the most recent ``sample_cap`` FAILED/BROKEN test cases within
    ``lookback_days``, derives each one's repo-relative path, and counts how
    many match some active path rule. ``coverage_pct`` is over the *locatable*
    failures (Java / non-locatable failures have no path to cover and would
    otherwise drag the number down misleadingly).

    When **nothing** is locatable, ``coverage_pct`` is ``None`` — not ``0.0``.
    A ratio with an empty denominator is undefined, and the two readings lead
    somewhere different: 0.0 says "your rules cover none of your failures,
    write more rules", while ``None`` says "this metric cannot be computed for
    this project's failures". ``locate_failure_path`` leaves Java unlocated
    unless the project lists its Java source roots (FAIL-08), and TestLookup
    ingests TestNG and JUnit, so an all-Java project is a normal case rather
    than an edge one — it would have shown a permanent, unfixable 0% no matter
    how many rules were added. Confirmed live before the change: 3 sampled, 0
    located, ``coverage_pct`` 0.0, with the UI badge rendering "Coverage 0%"
    beside a tooltip that read "0/0 paths matched". With roots set, the same
    project's Java rows are located and the ratio becomes a number.

    ``source_roots`` (FAIL-08) is the count of the project's configured roots
    (present when path rules exist; the response model defaults it to 0)."""
    path_rules = await load_path_rules(db, project_id)
    codeowners_rules = sum(
        1 for r in path_rules if r.service_name == CODEOWNERS_SERVICE
    )
    summary = {
        "path_rules": len(path_rules),
        "codeowners_rules": codeowners_rules,
        "sampled": 0,
        "located": 0,
        "matched": 0,
        # None, not 0.0 — nothing has been measured yet. The early return
        # below (no path rules at all) keeps this value.
        "coverage_pct": None,
        "lookback_days": lookback_days,
    }
    if not path_rules:
        # No rule can match anything, so nothing is sampled (and the roots are
        # not read: ``source_roots`` takes the response model's default 0 —
        # the badge that reads it renders only when ``path_rules > 0``).
        return summary

    rows = await _recent_failure_sample(
        db, project_id, lookback_days=lookback_days, sample_cap=sample_cap,
    )
    # FAIL-08: Java rows count as located when the project's source roots
    # place them. Read once per call, after the sample.
    java_roots = await load_source_roots(db, project_id)

    located = 0
    matched = 0
    for r in rows:
        path = locate_failure_path(
            r.stack_trace, r.error_message, java_roots=java_roots,
        )
        if not path:
            continue
        located += 1
        if match_path_rule(path, path_rules) is not None:
            matched += 1

    summary["sampled"] = len(rows)
    summary["located"] = located
    summary["matched"] = matched
    summary["coverage_pct"] = (
        round((matched / located) * 100, 1) if located else None
    )
    summary["source_roots"] = len(java_roots)
    return summary


async def _recent_failure_sample(
    db: AsyncSession,
    project_id: uuid.UUID,
    *,
    lookback_days: int,
    sample_cap: int,
) -> list[Any]:
    """The project's newest ``sample_cap`` FAILED/BROKEN rows of the last
    ``lookback_days`` (coverage and the source-roots preview read the SAME
    sample). Only the trace locator consumes the text — a bounded 4000-char
    prefix instead of whole multi-MB blobs."""
    period_start = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    return list(
        (
            await db.execute(
                select(
                    TestCase.test_name,
                    func.substr(TestCase.stack_trace, 1, _SAMPLE_TRACE_CHARS).label("stack_trace"),
                    func.substr(TestCase.error_message, 1, _SAMPLE_TRACE_CHARS).label("error_message"),
                )
                .join(TestRun, TestRun.id == TestCase.test_run_id)
                .where(
                    TestRun.project_id == project_id,
                    TestCase.status.in_(("FAILED", "BROKEN")),
                    TestCase.created_at >= period_start,
                )
                .order_by(TestCase.created_at.desc())
                .limit(sample_cap)
            )
        ).all()
    )


async def preview_source_roots(
    db: AsyncSession,
    project_id: uuid.UUID,
    roots: list[dict[str, str]],
    *,
    lookback_days: int = 30,
    sample_cap: int = 500,
) -> dict[str, Any]:
    """What ``roots`` WOULD locate, over the coverage sample — writes nothing.

    ``java_frames`` = sampled rows whose trace (or message) holds a JVM frame;
    ``located`` = those the given roots place in the repo; ``matched`` = the
    located paths an active path rule matches; ``examples`` = up to five
    located rows (text). ``roots`` must already be validated
    (``validate_source_roots``); the router does that and answers 422."""
    from app.services.github_checks_service import has_java_frame, locate_java_frame

    path_rules = await load_path_rules(db, project_id)
    rows = await _recent_failure_sample(
        db, project_id, lookback_days=lookback_days, sample_cap=sample_cap,
    )
    java_frames = located = matched = 0
    examples: list[dict[str, str]] = []
    for r in rows:
        stack, message = r.stack_trace, r.error_message
        if not (has_java_frame(stack) or has_java_frame(message)):
            continue
        java_frames += 1
        loc = locate_java_frame(stack, roots) or locate_java_frame(message, roots)
        if loc is None:
            continue
        located += 1
        if path_rules and match_path_rule(loc[0], path_rules) is not None:
            matched += 1
        if len(examples) < _PREVIEW_EXAMPLES:
            examples.append({
                "test_name": str(getattr(r, "test_name", None) or "")[:255],
                "path": loc[0],
            })
    return {
        "sampled": len(rows),
        "java_frames": java_frames,
        "located": located,
        "matched": matched,
        "lookback_days": lookback_days,
        "examples": examples,
    }
