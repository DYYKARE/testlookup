"""Auto-assign failed test cases to suite owners at ingest time (migration 0080).

When a test run is finalised, every TestCase whose status is ``FAILED`` or
``BROKEN`` is assigned to the resolved owner of its suite. The resolution
chain mirrors ``suite_review_service.resolve_suite_owner``:

    TestSuiteOwner row for the suite
      → ``Project.default_qa_lead_user_id`` (the default QA lead)
      → ``Project.manager_user_id``        (legacy fallback)
      → NULL                                (unassigned; admin fix needed)

Why a separate module: the assignment runs as one of several isolated steps
in ``finalize_run`` (see ``ingestion_pipeline._run_isolated``). Keeping the
batch resolution + UPDATE logic out of ``suite_review_service`` keeps that
service focused on per-request owner mutations and reviews. This module is
read-mostly + one batch UPDATE per run.

Idempotency: only writes to ``TestCase.assigned_to_user_id`` rows where the
value is currently NULL. A re-run of ``finalize_run`` (e.g. live-stream
recovery) will not overwrite a human reassignment that happened between
runs. The ingest pipeline runs each step in its own session and swallows
failures, so a hiccup here cannot break the broader run finalisation.
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from typing import Optional

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.postgres import (
    Project,
    ProjectMember,
    ServiceOwnershipRule,
    TestCase,
    TestRun,
    TestStatus,
    TestSuiteOwner,
    UserRole,
)

logger = structlog.get_logger(__name__)

# Statuses considered "needs action" — assign these to the suite owner.
# UNKNOWN deliberately excluded: it's the ingestion default for cases the
# parser couldn't classify; treating it as "failed" would generate spurious
# action items.
ACTIONABLE_STATUSES = ("FAILED", "BROKEN")

# Project-member fallback role priority. When neither
# ``Project.default_qa_lead_user_id`` nor ``Project.manager_user_id`` is
# configured, pick from project members with these roles. QA_LEAD first
# (the role authorised to triage); ADMIN only as the last resort so a
# project with no QA Lead at all still gets failures into someone's
# inbox.
_FALLBACK_MEMBER_ROLES = (UserRole.QA_LEAD.value, UserRole.ADMIN.value)


async def _resolve_qa_lead_pool(
    db: AsyncSession, project_id: uuid.UUID,
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """Return ``(qa_leads, admins)`` for the project — both lists ordered
    by ``ProjectMember.created_at ASC`` so the hash-mod-N distribution
    below is deterministic across runs.

    Used as the SECONDARY assignment surface when neither an explicit
    ``TestSuiteOwner`` row nor the suite's configured owner matches.
    The user's stated requirement is "failures should be assigned to
    all users with QA Lead roles for the project" — i.e. spread, don't
    concentrate.
    """
    result = await db.execute(
        select(ProjectMember.user_id, ProjectMember.role)
        .where(
            ProjectMember.project_id == project_id,
            ProjectMember.role.in_(_FALLBACK_MEMBER_ROLES),
        )
        .order_by(ProjectMember.created_at.asc())
    )
    rows = list(result.all())
    qa_leads = [r.user_id for r in rows if r.role == UserRole.QA_LEAD.value]
    admins = [r.user_id for r in rows if r.role == UserRole.ADMIN.value]
    return qa_leads, admins


def _pick_pool_member(
    pool: list[uuid.UUID],
    fingerprint: Optional[str],
    salt: str = "",
) -> Optional[uuid.UUID]:
    """Deterministically pick one user from ``pool`` based on the test's
    fingerprint. Same fingerprint always lands with the same person so
    repeat failures don't get spread across multiple inboxes.

    ``salt`` lets the caller bias the bucket selection (e.g. project_id)
    so the same fingerprint in two different projects still distributes
    independently.
    """
    if not pool:
        return None
    if not fingerprint:
        # Pre-fingerprint legacy rows — fall back to the first member.
        return pool[0]
    digest = hashlib.md5(f"{salt}:{fingerprint}".encode()).hexdigest()
    idx = int(digest, 16) % len(pool)
    return pool[idx]


@dataclass
class ProjectAssignmentContext:
    """Project-invariant lookups for the per-run resolver.

    Built once per project so ``backfill_unassigned_failures`` doesn't re-run
    the same 4-7 queries for every one of up to 200 runs (audit 2026-07 #13).
    ``path_rules is None`` means "not loaded yet" — the resolver loads them
    lazily the first time a failure actually reaches the path-owner branch
    and caches them back onto the context.
    """

    default_qa_lead_id: Optional[uuid.UUID]
    manager_id: Optional[uuid.UUID]
    qa_lead_pool: list[uuid.UUID]
    admin_pool: list[uuid.UUID]
    path_rules: Optional[list[ServiceOwnershipRule]] = None
    handle_map: dict[str, uuid.UUID] = field(default_factory=dict)
    # FAIL-08: the project's Java source roots, loaded with the path rules
    # (once per project) so a JVM frame can be located; [] = Java unlocated.
    java_roots: list[dict[str, str]] = field(default_factory=list)


async def _load_project_context(
    db: AsyncSession, project_id: uuid.UUID,
) -> ProjectAssignmentContext:
    """Load the project-invariant assignment inputs (pools + config)."""
    project_row = (
        await db.execute(
            select(Project.default_qa_lead_user_id, Project.manager_user_id)
            .where(Project.id == project_id)
        )
    ).first()
    default_qa_lead_id: Optional[uuid.UUID] = (
        project_row[0] if project_row else None
    )
    manager_id: Optional[uuid.UUID] = project_row[1] if project_row else None

    qa_lead_pool, admin_pool = await _resolve_qa_lead_pool(db, project_id)
    if default_qa_lead_id and default_qa_lead_id not in qa_lead_pool:
        # Honour the configured default even if it isn't a member row yet.
        qa_lead_pool = [default_qa_lead_id, *qa_lead_pool]
    return ProjectAssignmentContext(
        default_qa_lead_id=default_qa_lead_id,
        manager_id=manager_id,
        qa_lead_pool=qa_lead_pool,
        admin_pool=admin_pool,
    )


async def _ensure_path_rules_loaded(
    db: AsyncSession, project_id: uuid.UUID, ctx: ProjectAssignmentContext,
) -> None:
    """Lazily load the project's path rules + member-scoped handle map onto
    ``ctx`` — deferred until a failure actually reaches the path-owner
    precedence branch, and cached across runs when ``ctx`` is shared."""
    if ctx.path_rules is not None:
        return
    from app.services import codeowners_service

    ctx.path_rules = await codeowners_service.load_path_rules(db, project_id)
    if ctx.path_rules:
        handles = {
            h
            for h in (
                codeowners_service.owner_handle_for_rule(r) for r in ctx.path_rules
            )
            if h
        }
        if handles:
            ctx.handle_map = await codeowners_service.resolve_handles_to_users(
                db, handles, project_id=project_id,
            )
        # FAIL-08: only worth reading when a path rule could match the path a
        # Java frame yields. One statement per project; never raises.
        ctx.java_roots = await codeowners_service.load_source_roots(db, project_id)


async def assign_failed_tests_to_suite_owners(
    db: AsyncSession,
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    context: Optional[ProjectAssignmentContext] = None,
) -> dict[str, int]:
    """Assign every actionable failure in ``run_id`` to a triager.

    Resolution per failure:
      1. Explicit ``TestSuiteOwner`` row for the (project, suite_name).
      1b. **Path/CODEOWNERS owner** (US-8.4): derive the failure's
         repo-relative file path from its stack trace / error message
         (``locate_in_trace``), glob-match it against the project's active
         ``path`` ownership rules, and resolve the matched owner ``@handle``
         to a User by username/email. Assigns by *path ownership*, never by
         last committer (monorepo guardrail: owner ≠ author is the point).
         Java frames are located through the project's source roots
         (FAIL-08). Non-locatable failures (e.g. Java traces in a project
         with no source roots) and unresolvable handles
         (``@org/team`` or unknown ``@handle``) skip this step.
      2. Otherwise distribute across the **project's QA Lead pool** via
         a deterministic hash of ``test_fingerprint`` — repeat failures
         of the same test always land with the same person, but the
         pool gets spread evenly so no single QA Lead's inbox
         monopolises every failure. The pool is built from project
         members with role ``QA_LEAD``; ``Project.default_qa_lead_user_id``
         is folded into the pool (deduplicated) so a configured
         default is still represented but never monopolises.
      3. If no QA_LEAD members exist, fall back to
         ``Project.manager_user_id`` (legacy field), then to the
         project's ADMIN pool (same hash distribution).
      4. Unassigned — left NULL.

    The function:
      * Fetches all FAILED/BROKEN test cases in the run.
      * Batch-fetches every ``TestSuiteOwner`` for the involved suites in one
        round trip.
      * Buckets failures by resolved owner so writes are batched.
      * Writes only to rows currently NULL so human reassignments are
        preserved.

    ``context`` (optional) supplies pre-loaded project-invariant lookups —
    the backfill passes one per project so 200 runs don't re-run the same
    queries; the default ``None`` keeps the single-run path self-contained.

    Returns ``{assigned, already_assigned, unassigned}`` for observability.
    """
    counts = {"assigned": 0, "already_assigned": 0, "unassigned": 0, "path_owner": 0}

    # 1. Fetch failed/broken cases for this run. ``test_fingerprint`` is
    # the stable identity that the pool-distribution hash keys off of;
    # ``suite_name`` may be NULL for cases that landed in the default
    # suite — handle those via the default-suite fallback below.
    # Traces are consumed only by the path locator — select a bounded
    # 4000-char prefix, not whole multi-MB blobs.
    failures_result = await db.execute(
        select(
            TestCase.id,
            TestCase.suite_name,
            TestCase.assigned_to_user_id,
            TestCase.test_fingerprint,
            # US-8.4: the stack trace / error message drive path-owner
            # resolution (locate_in_trace → repo-relative path → path rule).
            func.substr(TestCase.stack_trace, 1, 4000).label("stack_trace"),
            func.substr(TestCase.error_message, 1, 4000).label("error_message"),
        )
        .where(
            TestCase.test_run_id == run_id,
            TestCase.status.in_(ACTIONABLE_STATUSES),
        )
    )
    failures = list(failures_result.all())
    if not failures:
        return counts

    # 2. Resolve the project-level fields + QA Lead pool (or reuse the
    # caller's pre-loaded context). Pool is built from QA_LEAD members +
    # the configured default (if any) so a default QA lead who isn't yet a
    # project member still receives their share — useful during the brief
    # window after a project is created and before membership is fully
    # provisioned.
    if context is None:
        context = await _load_project_context(db, project_id)
    manager_id = context.manager_id
    qa_lead_pool = context.qa_lead_pool
    admin_pool = context.admin_pool

    # 3. Resolve the default-suite name so cases with NULL suite_name (rare
    # post-Phase 2 but still possible from legacy ingest paths) map to its
    # owner correctly. ``get_or_create_default_suite`` is idempotent and
    # cheap to call here.
    # Effective-suite resolution: live-stream runs from older SDKs leave
    # ``tc.suite_name`` NULL but carry the real label on
    # ``TestRun.primary_suite_name``. Fold it in so an explicit
    # ``TestSuiteOwner`` for that suite is honoured instead of falling through
    # to the default-suite owner / QA-lead pool. (Recurring effective-suite
    # pattern: owner/suite resolution must consider BOTH tc.suite_name AND
    # tr.primary_suite_name.)
    run_primary_suite = (
        await db.execute(
            select(TestRun.primary_suite_name).where(TestRun.id == run_id)
        )
    ).scalar_one_or_none()
    run_primary_suite = (run_primary_suite or "").strip() or None

    suite_names_in_run = {f.suite_name for f in failures if f.suite_name}
    if run_primary_suite:
        suite_names_in_run.add(run_primary_suite)
    # The default suite is only needed when a NULL-suite failure can't fall
    # back to the run's primary suite.
    needs_default = (
        any(f.suite_name in (None, "") for f in failures) and not run_primary_suite
    )
    default_suite_name: Optional[str] = None
    if needs_default:
        from app.services.test_suite_service import get_or_create_default_suite
        project_obj = (
            await db.execute(select(Project).where(Project.id == project_id))
        ).scalar_one_or_none()
        if project_obj is not None:
            default_suite = await get_or_create_default_suite(db, project_obj)
            default_suite_name = default_suite.name
            suite_names_in_run.add(default_suite_name)

    # 4. Batch-fetch explicit owner rows for every suite involved.
    owner_by_suite: dict[str, uuid.UUID] = {}
    if suite_names_in_run:
        owner_rows = (
            await db.execute(
                select(TestSuiteOwner.suite_name, TestSuiteOwner.owner_user_id)
                .where(
                    TestSuiteOwner.project_id == project_id,
                    TestSuiteOwner.suite_name.in_(suite_names_in_run),
                )
            )
        ).all()
        for row in owner_rows:
            if row.owner_user_id is not None:
                owner_by_suite[row.suite_name] = row.owner_user_id

    # 4b. Path/CODEOWNERS ownership (US-8.4). This precedence sits BETWEEN
    # the explicit ``TestSuiteOwner`` lookup and the QA-lead pool: an
    # explicit human suite owner still wins, but a path/CODEOWNERS owner
    # beats round-robin distribution. Monorepo guardrail: we assign by PATH
    # ownership, never by who committed — a last-committer surface
    # deliberately does not exist here. Non-locatable failures (no derivable
    # path, e.g. Java traces when the project lists no source roots) fall
    # through to the QA-lead pool. An owner
    # handle that resolves to no *project-member* User (``@org/team``, an
    # unknown ``@handle``, or a non-member) is skipped — we never assign to
    # a stranger. Rules + the member-scoped handle map are loaded LAZILY on
    # the first failure that actually reaches this branch (most runs with
    # explicit suite owners never pay for it) and cached on ``context``.
    from app.services import codeowners_service

    # 5. Bucket the failure ids by resolved owner. Each failure
    # independently resolves its owner via the chain documented in the
    # docstring — explicit suite-owner row > path/CODEOWNERS owner >
    # QA-Lead-pool distribution > manager fallback > ADMIN-pool distribution
    # > NULL. WRITES are batched: one UPDATE per (resolved owner) bucket below.
    salt = str(project_id)
    by_owner: dict[uuid.UUID, list[uuid.UUID]] = {}
    for f in failures:
        if f.assigned_to_user_id is not None:
            counts["already_assigned"] += 1
            continue
        suite_key = f.suite_name or run_primary_suite or default_suite_name
        owner_id: Optional[uuid.UUID] = (
            owner_by_suite.get(suite_key) if suite_key else None
        )
        # Path/CODEOWNERS owner — only when no explicit suite owner matched.
        if owner_id is None:
            await _ensure_path_rules_loaded(db, project_id, context)
            if context.path_rules:
                path = codeowners_service.locate_failure_path(
                    f.stack_trace, f.error_message, java_roots=context.java_roots,
                )
                if path:
                    rule = codeowners_service.match_path_rule(path, context.path_rules)
                    if rule is not None:
                        handle = codeowners_service.owner_handle_for_rule(rule)
                        resolved = (
                            context.handle_map.get(handle.lower()) if handle else None
                        )
                        if resolved is not None:
                            owner_id = resolved
                            counts["path_owner"] += 1
        if owner_id is None and qa_lead_pool:
            owner_id = _pick_pool_member(qa_lead_pool, f.test_fingerprint, salt)
        if owner_id is None and manager_id is not None:
            owner_id = manager_id
        if owner_id is None and admin_pool:
            owner_id = _pick_pool_member(admin_pool, f.test_fingerprint, salt)
        if owner_id is None:
            counts["unassigned"] += 1
            continue
        by_owner.setdefault(owner_id, []).append(f.id)

    # 6. One UPDATE per owner bucket. The ``assigned_to_user_id IS NULL``
    # guard is redundant given step 5's filter but kept for safety in case
    # of concurrent writes from a parallel pipeline — which is exactly why
    # the count reports the UPDATE's rowcount (effect), not len(ids)
    # (intent). Falls back to len(ids) only when the driver doesn't report
    # a rowcount.
    # analytics-epoch: none — sets assigned_to_user_id only; /analytics/top-failing shows it as the row owner and lives with its 300 s TTL
    for owner_id, ids in by_owner.items():
        result = await db.execute(
            update(TestCase)
            .where(
                TestCase.id.in_(ids),
                TestCase.assigned_to_user_id.is_(None),
            )
            .values(assigned_to_user_id=owner_id)
        )
        rc = getattr(result, "rowcount", None)
        counts["assigned"] += rc if isinstance(rc, int) and rc >= 0 else len(ids)

    logger.info(
        "failed_tests_assigned",
        project_id=str(project_id),
        run_id=str(run_id),
        assigned=counts["assigned"],
        already_assigned=counts["already_assigned"],
        unassigned=counts["unassigned"],
        path_owner_assigned=counts["path_owner"],
        distinct_owners=len(by_owner),
        qa_lead_pool_size=len(qa_lead_pool),
        admin_pool_size=len(admin_pool),
    )
    return counts


async def backfill_unassigned_failures(
    db: AsyncSession,
    project_id: Optional[uuid.UUID] = None,
    max_runs: int = 200,
) -> dict[str, int]:
    """Retroactively assign FAILED/BROKEN TestCases left unassigned by earlier
    ingests (e.g., before the project-member fallback shipped, or before a
    project had any owner config).

    Walks the most recent ``max_runs`` runs that still contain at least one
    actionable TestCase with ``assigned_to_user_id IS NULL`` and re-runs the
    per-run resolver. Idempotent because the resolver itself only writes to
    rows currently NULL.

    Project-invariant lookups (owner config, QA-lead/admin pools, path rules
    + handle map) are loaded ONCE per project and shared across that
    project's runs — previously each of up to 200 runs re-ran all of them
    (~1,400 queries per sweep; audit 2026-07 #13).
    """
    stmt = (
        select(TestRun.id, TestRun.project_id)
        .join(TestCase, TestCase.test_run_id == TestRun.id)
        .where(
            TestCase.assigned_to_user_id.is_(None),
            TestCase.status.in_(_actionable_status_values()),
        )
    )
    if project_id is not None:
        stmt = stmt.where(TestRun.project_id == project_id)
    stmt = stmt.group_by(TestRun.id, TestRun.project_id).order_by(
        TestRun.created_at.desc()
    ).limit(max_runs)

    pairs = list((await db.execute(stmt)).all())
    totals = {"runs": 0, "assigned": 0, "unassigned": 0}
    contexts: dict[uuid.UUID, ProjectAssignmentContext] = {}
    for run_id, pid in pairs:
        ctx = contexts.get(pid)
        if ctx is None:
            ctx = await _load_project_context(db, pid)
            contexts[pid] = ctx
        counts = await assign_failed_tests_to_suite_owners(
            db, pid, run_id, context=ctx,
        )
        totals["runs"] += 1
        totals["assigned"] += counts.get("assigned", 0)
        totals["unassigned"] += counts.get("unassigned", 0)
    logger.info(
        "failed_tests_backfill_complete",
        project_id=str(project_id) if project_id else None,
        **totals,
    )
    return totals


def _actionable_status_values() -> tuple[str, ...]:
    """Materialise the actionable status values for ``IN (...)`` filters
    (TestCase.status is a String(20) column, not the enum). Kept as a
    helper to avoid drifting from ACTIONABLE_STATUSES.
    """
    return tuple(s.value if isinstance(s, TestStatus) else s for s in ACTIONABLE_STATUSES)


async def release_work_of_removed_member(
    db: AsyncSession, project_id: uuid.UUID, user_id: uuid.UUID
) -> dict[str, int]:
    """Take a person's open failures and suite ownership in a project off them.

    Called when a member is removed. An assignment used to outlive the
    membership: the person kept the failures in their list, could still triage
    them, and as a suite's explicit owner kept receiving its new failures.
    Failures still waiting for review go back to unassigned; triaged ones keep
    their record of who handled them. Stages only; the caller commits.
    """
    from app.models.postgres import TriageStatus

    project_runs = select(TestRun.id).where(TestRun.project_id == project_id)
    unassigned = await db.execute(
        update(TestCase)
        .where(
            TestCase.assigned_to_user_id == user_id,
            TestCase.triage_status == TriageStatus.PENDING_REVIEW.value,
            TestCase.test_run_id.in_(project_runs),
        )
        .values(assigned_to_user_id=None)
        .execution_options(synchronize_session=False)
    )
    unowned = await db.execute(
        update(TestSuiteOwner)
        .where(TestSuiteOwner.project_id == project_id, TestSuiteOwner.owner_user_id == user_id)
        .values(owner_user_id=None)
        .execution_options(synchronize_session=False)
    )
    return {
        "failures_unassigned": int(getattr(unassigned, "rowcount", 0) or 0),
        "suites_unowned": int(getattr(unowned, "rowcount", 0) or 0),
    }
