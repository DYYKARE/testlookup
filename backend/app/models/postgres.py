"""SQLAlchemy ORM models — all PostgreSQL tables."""
import uuid
from datetime import date, datetime, time, timezone
from enum import Enum as PyEnum
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.postgres import Base

# Re-export stable enums so existing imports from this module keep working
from app.models.enums import (  # noqa: F401
    CriticalityLevel,
    ExecutionPath,
    InvestigationDepth,
    PipelineRunStatus,
    RegressionClassification,
    SearchType,
    WorkflowType,
)


# ── Enums ────────────────────────────────────────────────────

class TestStatus(str, PyEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    BROKEN = "BROKEN"
    UNKNOWN = "UNKNOWN"


class LaunchStatus(str, PyEnum):
    IN_PROGRESS = "IN_PROGRESS"
    PASSED = "PASSED"
    FAILED = "FAILED"
    STOPPED = "STOPPED"


class IngestionSource(str, PyEnum):
    """How a TestRun's results entered TestLookup.

    * ``live``   — SDK live-stream session (events buffered in Redis, drained).
    * ``sdk``    — SDK/CI batch POST to /api/v1/ingest (JSON results).
    * ``upload`` — operator manually uploaded a report file via the UI.
    * ``file``   — Allure/TestNG file landed via the MinIO webhook (sentinel) path.
    * ``unknown``— pre-migration rows whose origin couldn't be inferred.
    """
    LIVE = "live"
    SDK = "sdk"
    UPLOAD = "upload"
    FILE = "file"
    UNKNOWN = "unknown"


class FailureCategory(str, PyEnum):
    PRODUCT_BUG = "PRODUCT_BUG"
    INFRASTRUCTURE = "INFRASTRUCTURE"
    TEST_DATA = "TEST_DATA"
    AUTOMATION_DEFECT = "AUTOMATION_DEFECT"
    FLAKY = "FLAKY"
    UNKNOWN = "UNKNOWN"


class Severity(str, PyEnum):
    BLOCKER = "BLOCKER"
    CRITICAL = "CRITICAL"
    MAJOR = "MAJOR"
    MINOR = "MINOR"
    TRIVIAL = "TRIVIAL"


class UserRole(str, PyEnum):
    # The authority ladder (ranks), lowest first. Exactly five rungs.
    VIEWER = "VIEWER"
    TESTER = "TESTER"
    QA_ENGINEER = "QA_ENGINEER"
    QA_LEAD = "QA_LEAD"
    ADMIN = "ADMIN"
    # Job roles and the agent principal (enterprise roles E00). Not rungs: each
    # counts as VIEWER on a guard that names no permission, and holds an
    # explicit permission set (app/core/permissions.py).
    RELEASE_MANAGER = "RELEASE_MANAGER"
    PROJECT_MANAGER = "PROJECT_MANAGER"
    PRODUCT_MANAGER = "PRODUCT_MANAGER"
    DEVELOPER = "DEVELOPER"
    AGENT = "AGENT"


class TestCaseLifecycleState(str, PyEnum):
    """Stored lifecycle vocabulary for authored ``ManagedTestCase`` rows."""

    DRAFT = "draft"
    REVIEW_REQUESTED = "review_requested"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    ACTIVE = "active"
    REJECTED = "rejected"
    NEEDS_UPDATE = "needs_update"
    DEPRECATED = "deprecated"
    ARCHIVED = "archived"


class TriageStatus(str, PyEnum):
    """Per-failure triage workflow state (migration 0088).

    Distinct from ``TestStatus`` (which is the test's execution outcome).
    Every auto-assigned FAILED/BROKEN TestCase starts at ``PENDING_REVIEW``
    and is moved off the ``/my-failures`` inbox once the assignee or a
    QA Lead picks one of the resolved states.
    """
    PENDING_REVIEW         = "PENDING_REVIEW"         # default — appears on /my-failures
    REVIEWED_APPROVED      = "REVIEWED_APPROVED"      # no action — accepted as-is after review
    DEFECT_CREATED         = "DEFECT_CREATED"         # defect/bug logged; notes hold the link
    WONT_FIX               = "WONT_FIX"               # deprecated test / accepted failure
    AUTOMATION_SCRIPT_ISSUE = "AUTOMATION_SCRIPT_ISSUE"  # test code bug, not a product bug
    FLAKY_TEST             = "FLAKY_TEST"             # nondeterministic — quarantine candidate


class NotificationChannel(str, PyEnum):
    EMAIL = "email"
    SLACK = "slack"
    TEAMS = "teams"


class NotificationEventType(str, PyEnum):
    RUN_FAILED = "run_failed"
    RUN_PASSED = "run_passed"
    HIGH_FAILURE_RATE = "high_failure_rate"
    AI_ANALYSIS_COMPLETE = "ai_analysis_complete"
    QUALITY_GATE_FAILED = "quality_gate_failed"
    FLAKY_TEST_DETECTED = "flaky_test_detected"
    # ── Transition events (PMF US-7.1) — fire on state CHANGES, never
    # per-run. Evaluated by services/notification_transitions.py against
    # the notification_test_states store; routed through the same
    # NotificationPreference.events lists as the per-run events above.
    TEST_NEWLY_FAILING = "test.newly_failing"
    TEST_RECOVERED = "test.recovered"
    TEST_NEWLY_FLAKY = "test.newly_flaky"
    TEST_QUARANTINED = "test.quarantined"
    TEST_UNQUARANTINED = "test.unquarantined"
    # ── Quarantine lifecycle events (PMF US-5.4 / US-5.5) — event-driven
    # from flaky_quarantine_service hook points, same as the two above.
    TEST_QUARANTINE_STALE = "test.quarantine_stale"
    TEST_READY_TO_UNQUARANTINE = "test.ready_to_unquarantine"
    # ── Duration regressions (EXEC-05) — fire when a test or suite BECOMES
    # slower than its baseline (the first slow run, not every slow run),
    # staged by services/duration_regression_service.py. Opt-in: no default
    # preference subscribes to them. The delivery relay converts every staged
    # row through this enum, so a value missing here fails its delivery.
    TEST_NEWLY_SLOW = "test.newly_slow"
    SUITE_NEWLY_SLOW = "suite.newly_slow"
    # ── Outbound webhook circuit breaker (W10 INT-07) — staged by
    # services/webhook_breaker.py as one explicit email delivery per recipient
    # (the subscription's last editor and the project's QA leads) when a
    # subscription is paused after N consecutive failed deliveries.
    WEBHOOK_CIRCUIT_OPENED = "webhook.circuit_opened"
    # TRND-03: an expected run did not arrive (run_cadence_service; opt-in, no
    # default preference subscribes to it).
    RUN_MISSED = "run.missed"


# ── Models ───────────────────────────────────────────────────

class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        # W31 STRAT-12 (migration 0253): the read-side "Erased user" projection's lookup
        Index("ix_users_erased_at", "erased_at", postgresql_where=text("erased_at IS NOT NULL")),
        # Enterprise roles E01-S01 (migration 0267): "this sponsor's agents" and the FK's RESTRICT check.
        Index(
            "ix_users_sponsor_user_id", "sponsor_user_id",
            postgresql_where=text("sponsor_user_id IS NOT NULL"),
            sqlite_where=text("sponsor_user_id IS NOT NULL"),
        ),
        # A human has no sponsor; an agent has a sponsor and the role AGENT (twin of migration 0267).
        CheckConstraint(
            "principal_type IN ('human', 'agent') AND ("
            "(principal_type = 'human' AND sponsor_user_id IS NULL) OR "
            "(principal_type = 'agent' AND sponsor_user_id IS NOT NULL AND COALESCE(role, '') = 'AGENT'))",
            name="ck_users_principal_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    full_name: Mapped[Optional[str]] = mapped_column(String(255))
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(String(20), default=UserRole.VIEWER.value)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Machine account (migration 0136) for integrations that intentionally own
    # a service identity. Network MCP uses each caller's bearer token instead.
    # Non-admin users only see projects they belong to, so service accounts are
    # enrolled in every project at creation time; without the flag the backend
    # has no way to tell one apart from a human.
    is_service_account: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=text("false")
    )
    # An account no human logs in as (migration 0175): today the per-project
    # default QA lead. The review gate refuses these (architecture section 8.3).
    # Backfilled from the qa-lead.testlookup.local email domain; a column rather
    # than the domain because any admin can type that domain into a new user.
    is_synthetic: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=text("false")
    )
    # True for self-registered users until they complete their first-time password reset
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    # Avatar colour slug chosen by the user (e.g. "blue", "emerald"); null = default slate
    avatar_color: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # ── MFA + account lockout (migration 0117) ───────────────────────────────
    # ``mfa_enabled`` is the ONLY authority on whether a second factor is
    # required for this account. The TOTP seed lives in ``secret_refs``
    # (scope ``user_totp``), and the two can disagree — a seed that will not
    # decrypt after a botched APP_SECRET_KEY rotation reads back as "absent".
    # An absent seed with this flag set means **MFA is broken**, never "MFA is
    # off": see ``services/mfa_service.load_totp_secret``.
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    mfa_enrolled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Highest TOTP time-step already accepted for this user. A code is only
    # honoured when its step is strictly greater, which makes replay of a code
    # inside its own ±1-step validity window impossible. Stored in Postgres
    # rather than Redis on purpose: durable, global across workers, and it
    # cannot be "unavailable" while the login it guards is still serviceable.
    mfa_last_used_step: Mapped[Optional[int]] = mapped_column(BigInteger)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Consecutive failed password *or* second-factor attempts. Reset only by a
    # fully successful login (password AND second factor).
    failed_login_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())
    # W31 STRAT-12 (migration 0253): set IN the erasure's Postgres phase, never cleared. "Erased" on any
    # surface means this is NOT NULL; the row itself is never deleted (it is the pseudonymous key every
    # kept row points at).
    erased_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Enterprise roles E00 (migration 0266): extra job roles a person holds on the instance besides ``role``
    # (RELEASE_MANAGER, PROJECT_MANAGER, PRODUCT_MANAGER, DEVELOPER only). ``role`` alone gives the rank;
    # these only add permissions (app/core/permissions.py). NULL = none.
    additional_roles: Mapped[Optional[list]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    # Enterprise roles E01-S01 (migration 0267): an AI agent is a ``users`` row with ``principal_type='agent'``,
    # the role AGENT and a human sponsor accountable for it (``ON DELETE RESTRICT``). It never signs in; it uses
    # project-bound, scoped, expiring keys, and may do only what its grants AND its sponsor allow
    # (``app/core/agent_principals.py``). After ``agent_expires_at`` it gets 401.
    principal_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="human", server_default=text("'human'")
    )
    sponsor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT", name="fk_users_sponsor_user_id"),
        nullable=True,
    )
    agent_purpose: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    agent_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentPermissionGrant(Base):
    """What an AI agent is registered to do in one project (enterprise roles E01-S02, migration 0267).

    Effective = these grants ∩ the sponsor's effective permissions there ∖ ``AGENT_FORBIDDEN``
    (``app/core/agent_principals.py``), so a grant never outlives the sponsor's own permission.
    """
    __tablename__ = "agent_permission_grants"
    __table_args__ = (
        UniqueConstraint("agent_user_id", "project_id", "permission", name="uq_agent_permission_grants"),
        Index("ix_agent_permission_grants_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    permission: Mapped[str] = mapped_column(String(64), nullable=False)
    granted_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class MfaRecoveryCode(Base):
    """Single-use recovery code for a user with TOTP enabled.

    Only the SHA-256 digest is stored, so a database compromise cannot recover
    a usable code. Recovery codes are minted with ~130 bits of entropy from
    ``secrets.token_hex``, which is why a plain digest is adequate here and a
    password KDF is not — there is nothing to brute-force. (Same reasoning as
    ``ApiKey.key_hash`` and ``ReportShareLink.token_hash``.)

    A used code is retained with ``used_at`` set rather than deleted, so
    "which codes are still live" and "a recovery code was burned on
    <date>" both remain answerable. Rows are deleted only when the whole set
    is regenerated or MFA is disabled.
    """
    __tablename__ = "mfa_recovery_codes"
    __table_args__ = (
        Index("ix_mfa_recovery_user", "user_id"),
        Index("ix_mfa_recovery_code_hash", "code_hash", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    description: Mapped[Optional[str]] = mapped_column(Text)
    jira_project_key: Mapped[Optional[str]] = mapped_column(String(50))
    splunk_index: Mapped[Optional[str]] = mapped_column(String(255))
    ocp_namespace: Mapped[Optional[str]] = mapped_column(String(255))
    jenkins_job_pattern: Mapped[Optional[str]] = mapped_column(String(500))
    component_owner_map: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)  # added migration 0020
    # Java source roots (migration 0215, W07 FAIL-08): ``[{"prefix": str,
    # "root": str}, ...]`` in priority order; NULL and [] mean "none". Read and
    # validated by ``codeowners_service.load_source_roots``.
    source_roots: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    start_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))   # added migration 0022
    end_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))     # added migration 0022
    tags: Mapped[Optional[list]] = mapped_column(JSON)                                # added migration 0022
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # W17 ADM-04 (migration 0232): stamped by archive, cleared by restore; NULL on
    # a project archived before 0232 (when / by whom unknown).
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL", name="fk_projects_archived_by"),
        nullable=True,
    )
    manager_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(                     # added migration 0076
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Default QA lead — every new TestSuite materialised during ingest gets a
    # TestSuiteOwner row pointing here (migration 0079). When set, this is the
    # first fallback in the owner-resolution chain (TestSuiteOwner row →
    # default_qa_lead_user_id → manager_user_id). Enforced as QA_LEAD on this
    # project (or ADMIN) at the application layer — no CHECK constraint here
    # because ProjectMember.role is the source of truth.
    default_qa_lead_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(             # added migration 0079
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Whether AI reports still awaiting human review may be exported or notified
    # (migration 0175, architecture section 8.2). Default off; enforced in E8.4.
    allow_unreviewed_distribution: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=text("false")
    )
    # W28 TCM-02: a test case needs an approved review before Active; default off
    # (migration 0222, owner decision OR-04).
    require_case_review: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=text("false")
    )
    # W13 TCL-03 (migration 0228): the share of authored cases the project aims
    # to automate; the library health measures against it. 0-100, enforced by
    # ``ck_projects_automation_target_pct`` in the migration only (as for
    # require_case_review, the ORM declares no constraint the app relies on).
    automation_target_pct: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=60, server_default=text("60")
    )
    # W36 STRAT-03 (migration 0255, owner decision D30): offer "Create epic for
    # this cluster" on recurring systemic failure clusters; default off. Declared
    # after automation_target_pct: 0255 appends the column, and
    # test_migration_0228_0229 pins automation_target_pct right after
    # require_case_review.
    cluster_epic_suggestions: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=text("false")
    )
    # Migration 0272: keep no byte-exact copy of an uploaded report file under
    # ``uploads/<project>/<run>/`` (the worker parses it and discards it).
    # Default off: the original is archived for audit and replay, as before.
    discard_raw_uploads: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    # Relationships
    test_runs: Mapped[list["TestRun"]] = relationship("TestRun", back_populates="project", lazy="dynamic")
    test_suites: Mapped[list["TestSuite"]] = relationship(
        "TestSuite", back_populates="project", cascade="all, delete-orphan"
    )
    canonical_test_cases: Mapped[list["CanonicalTestCase"]] = relationship(
        "CanonicalTestCase", back_populates="project", cascade="all, delete-orphan"
    )


class TestRun(Base):
    """Represents a single CI/CD pipeline execution (Jenkins build)."""
    __tablename__ = "test_runs"
    __table_args__ = (
        # Historical rows without a source identity keep the legacy build
        # uniqueness behavior. New source-aware ingests use the identity index
        # below, allowing distinct CI jobs/URLs to share a build label.
        Index(
            "uq_test_runs_legacy_build",
            "project_id", "build_number", "jenkins_job",
            unique=True,
            postgresql_where=text("ingestion_identity IS NULL"),
        ),
        # New reusable ingests carry an explicit source identity. Historical
        # rows remain nullable so this index is safe to roll out additively.
        Index(
            "uq_test_runs_project_ingestion_identity",
            "project_id", "ingestion_identity",
            unique=True,
            postgresql_where=text("ingestion_identity IS NOT NULL"),
        ),
        Index("ix_test_runs_project_status", "project_id", "status"),
        Index("ix_test_runs_created_at", "created_at"),
        # P3-3: Composite index for analytics queries that filter by project + status + time range
        Index("ix_test_runs_project_status_created", "project_id", "status", "created_at"),
        # US-4.3: PR-scoped lookups ("all runs for PR N") for PR summary comments.
        # Partial — most runs have no PR; keeps the index tiny.
        Index(
            "ix_test_runs_project_pr",
            "project_id", "pr_number",
            postgresql_where=text("pr_number IS NOT NULL"),
        ),
        # Migration 0152: the release axis. Column order matches how these
        # queries are actually shaped — tenant-scoped first (project_id is
        # never absent), then narrowed to a release, then bounded by the
        # window. Release-first would not serve the far commoner
        # project+window read that carries no release filter.
        Index(
            "ix_test_runs_project_release_created",
            "project_id", "primary_release_id", "created_at",
        ),
        # Migration 0214 (W07 FAIL-05): the Runs list's AI-verdict filter
        # (``/runs?recommendation=GO|CONDITIONAL_GO|NO_GO``) inside a project
        # window, built CONCURRENTLY on the existing table.
        Index(
            "ix_test_runs_project_recommendation_created",
            "project_id", "ai_recommendation", "created_at",
        ),
        # Migration 0245 (W23b FAIL-12): one series of a project's runs (a branch, or the runs with
        # no branch), newest first -- the bisect narrowing's walk. Built CONCURRENTLY.
        Index("ix_test_runs_project_branch_created", "project_id", text("coalesce(lower(branch), '')"), "created_at"),
        # Migration 0259 (D-19): a project's runs by RUN TIME -- when the run
        # executed, else when it was received (``services/run_time.py``). Every
        # chart window and the runs-list window filter on this expression.
        # Built CONCURRENTLY.
        Index("ix_test_runs_project_run_time", "project_id", text("coalesce(start_time, created_at)")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    build_number: Mapped[str] = mapped_column(String(100), nullable=False)
    jenkins_job: Mapped[Optional[str]] = mapped_column(String(500))
    trigger_source: Mapped[Optional[str]] = mapped_column(String(50))  # push | schedule | manual
    branch: Mapped[Optional[str]] = mapped_column(String(255))
    commit_hash: Mapped[Optional[str]] = mapped_column(String(64))
    status: Mapped[LaunchStatus] = mapped_column(String(20), default=LaunchStatus.IN_PROGRESS)
    # How this run's results entered TestLookup (live | sdk | upload | file |
    # unknown). Drives the "Uploaded" badge and lets dashboards distinguish
    # manual uploads from CI-driven runs. See IngestionSource. (migration 0091)
    ingestion_source: Mapped[str] = mapped_column(
        String(20), nullable=False, default=IngestionSource.UNKNOWN.value, server_default="unknown"
    )

    # CI context (US-4.3, migration 0101) — populated by SDK/CLI auto-detection
    # from standard CI env vars, or explicitly by API callers. pr_number is the
    # anchor for PR-scoped features (sticky PR summary comments, commit
    # attribution); ci_run_url deep-links back to the CI job.
    ci_provider: Mapped[Optional[str]] = mapped_column(String(30))    # github_actions|jenkins|gitlab_ci|azure_devops|circleci|other
    ci_repo: Mapped[Optional[str]] = mapped_column(String(300))       # e.g. "org/repo"
    pr_number: Mapped[Optional[int]] = mapped_column(Integer)
    ci_actor: Mapped[Optional[str]] = mapped_column(String(120))
    ci_run_url: Mapped[Optional[str]] = mapped_column(String(1000))
    # SHA-256 of the canonical source/project/build identity. Nullable for
    # manual uploads and legacy rows; reusable API/CI ingests populate it.
    ingestion_identity: Mapped[Optional[str]] = mapped_column(String(64), index=True)

    # Outcome of the most recent normalized batch ingest. ``NULL`` means the
    # run predates this contract or came from a writer (for example live
    # streaming) that does not use the batch pipeline.  Batch writers always
    # set all four fields together before committing, so readers can distinguish
    # a complete run from one that accepted only part of its report.
    ingestion_attempted_tests: Mapped[Optional[int]] = mapped_column(Integer)
    ingestion_rejected_tests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    ingestion_complete: Mapped[Optional[bool]] = mapped_column(Boolean)
    # Bounded, redacted samples only. The full rejected row and driver message
    # may contain test data or SQL parameters and are deliberately not stored.
    ingestion_rejection_reasons: Mapped[Optional[list]] = mapped_column(
        JSONB, nullable=True
    )

    # Environment this run executed against (migration 0129, roadmap Phase 0).
    # Optional on the wire — pre-0129 runs and callers that never send it keep
    # NULL, and readers derive a fallback key rather than pretending every old
    # run shared one environment. Consumed by the per-test history timeline and
    # as the "environment consistency" signal in the flakiness score.
    environment: Mapped[Optional[str]] = mapped_column(String(100))

    # The release this run counts toward, denormalized from the run's PRIMARY
    # link (migration 0152). Lets every windowed analytics read add a release
    # filter as one more indexed predicate on a query shape that already
    # exists, instead of joining ``release_test_run_links`` — which would also
    # double-count a run linked to two releases in any aggregate.
    #
    # Answers for PRIMARY membership only, the same caveat ``primary_suite_name``
    # carries: ``/runs`` reads the link table and so returns the wider set.
    #
    # NULL is a real state meaning "not attributed", not a backfill gap: an
    # in-flight live run has no link yet by design, and a swallowed linker
    # error leaves one permanently unattributed. Release-scoped reads must not
    # assume every run has a release.
    #
    # Maintained by ``release_linker.sync_primary_release`` from every path
    # that changes ``is_primary``, and repaired by the reconciliation sweep —
    # there is no single writer to point at.
    primary_release_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("releases.id", ondelete="SET NULL"), nullable=True
    )

    # The run's AI verdict as the Runs table shows it (migration 0214, W07
    # FAIL-05): ``run_verdict.ai_recommendation_of`` of the run's SERVABLE
    # intelligence snapshot -- GO | CONDITIONAL_GO | NO_GO, or NULL for "no
    # verdict". A projection, not a source: written ONLY by
    # ``intelligence_snapshot_service`` (``save_snapshot`` sets it in the
    # snapshot's own transaction; ``invalidate`` / ``stage_invalidate`` clear
    # it), each write leaving ``updated_at`` where it was. The list filter also
    # requires a servable snapshot, so a schema bump cannot make it disagree
    # with the pill.
    ai_recommendation: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    # Aggregated counts
    total_tests: Mapped[int] = mapped_column(Integer, default=0)
    passed_tests: Mapped[int] = mapped_column(Integer, default=0)
    failed_tests: Mapped[int] = mapped_column(Integer, default=0)
    skipped_tests: Mapped[int] = mapped_column(Integer, default=0)
    broken_tests: Mapped[int] = mapped_column(Integer, default=0)
    # Results whose reported status was outside PASSED/FAILED/SKIPPED/BROKEN.
    # Without this column the four above did not add up to ``total_tests`` and
    # an uninterpretable result was invisible in every breakdown.
    unknown_tests: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pass_rate: Mapped[Optional[float]] = mapped_column(Float)
    # The SUM of the run's test durations ("Test time (summed)"), not how long
    # the run took: parallel tests make it larger than the wall clock below.
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer)

    # Execution wall clock (EXEC-02, migration 0203), written by
    # ``suite_execution_service.upsert_for_run``. ``timing_source`` says where
    # the wall clock came from: ``report`` (the report stated it), ``derived``
    # (the union of the suites' start/finish spans) or ``derived_sum`` (no wall
    # clock is known; only the summed time exists and ``wall_clock_ms`` stays
    # NULL). NULL ``timing_source`` = not timed yet (the backfill reaches it).
    exec_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    exec_finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    wall_clock_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    timing_source: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)

    # OpenShift metadata
    ocp_pod_name: Mapped[Optional[str]] = mapped_column(String(255))
    ocp_node: Mapped[Optional[str]] = mapped_column(String(255))
    ocp_namespace: Mapped[Optional[str]] = mapped_column(String(255))
    ocp_metadata: Mapped[Optional[dict]] = mapped_column(JSON)

    # S3 references
    minio_prefix: Mapped[Optional[str]] = mapped_column(String(1000))
    tags: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)          # TG-1: custom + system tags

    # Suite attribution — populated by ingestion finalize from TestCase.suite_name.
    # primary_suite_name = dominant suite (most test cases; alphabetical tiebreak),
    # suite_names = full sorted list of distinct suites in this run.
    primary_suite_name: Mapped[Optional[str]] = mapped_column(String(500), index=True)
    suite_names: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)

    # 15-day durable archive of sanitized SDK events for live-stream runs.
    # Written at session-close time so /runs/{id}/recover-live can replay
    # test_case rows long after the 25-hour Redis buffer TTL has lapsed
    # (migration 0086, 2026-05-16). Null for non-live runs and for live
    # runs whose archive has been purged after the 15-day window.
    event_archive: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    event_archive_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Duration regressions of this run (EXEC-05, migration 0204):
    # ``{measured, reason, spikes[], suites[], ...}`` written once by
    # ``duration_regression_service.evaluate_duration_regressions``. NULL means
    # "not evaluated" (a run from before the column, or a finalize that has not
    # reached the step), never "no regressions". Read by the run page, the
    # release gate's opt-in ``perf_regression`` rule and the nightly baseline
    # sweep (``baseline_fed_through``: rows it must not feed twice).
    duration_findings: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    # Runtime / dependency / image / allowlisted-env context of this run (FAIL-13, migration 0245):
    # ``{v, runtime{}, dependency_fingerprints{}, image_digests{}, env{}}`` as accepted by
    # ``schemas.RunContext`` (validated, env values redacted BEFORE it is stored). NULL means
    # "not recorded by this reporter", never "no drift". Written once (fill-if-null) by
    # ``run_context_service.stamp_run_context`` on every ingest path; read by ``run_diff_service.config_drift``.
    # Never a prompt input (the analysis prompt's ``{run_context}`` variable is a different thing).
    run_context: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    start_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    end_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    # Relationships
    project: Mapped["Project"] = relationship("Project", back_populates="test_runs")
    test_cases: Mapped[list["TestCase"]] = relationship("TestCase", back_populates="test_run", lazy="dynamic")


class LiveIngestionAttempt(Base):
    """Durable record that an accepted live batch reached projection."""

    __tablename__ = "live_ingestion_attempts"
    __table_args__ = (
        UniqueConstraint(
            "session_id", "batch_id", name="uq_live_ingestion_attempt_session_batch"
        ),
        Index("ix_live_ingestion_attempt_run_created", "run_id", "created_at"),
        CheckConstraint("event_count >= 0", name="ck_live_ingestion_attempt_count"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[str] = mapped_column(String(255), nullable=False)
    batch_id: Mapped[str] = mapped_column(String(255), nullable=False)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False)
    first_event_id: Mapped[Optional[str]] = mapped_column(String(64))
    last_event_id: Mapped[Optional[str]] = mapped_column(String(64))
    first_stream_id: Mapped[Optional[str]] = mapped_column(String(64))
    last_stream_id: Mapped[Optional[str]] = mapped_column(String(64))
    projected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LiveEventReceipt(Base):
    """Per-event idempotency receipt and bounded sanitized attempt evidence."""

    __tablename__ = "live_event_receipts"
    __table_args__ = (
        UniqueConstraint("event_id", name="uq_live_event_receipt_event"),
        Index("ix_live_event_receipt_run_stream", "run_id", "stream_id"),
        CheckConstraint("event_index >= 0", name="ck_live_event_receipt_index"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    attempt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("live_ingestion_attempts.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    stream_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event_index: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    projected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LiveProjectionCheckpoint(Base):
    """Committed per-run high watermark for Redis evidence projection."""

    __tablename__ = "live_projection_checkpoints"

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), primary_key=True
    )
    stream_key: Mapped[str] = mapped_column(String(500), nullable=False)
    consumer_group: Mapped[str] = mapped_column(String(100), nullable=False)
    last_stream_id: Mapped[str] = mapped_column(String(64), nullable=False)
    last_event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
        onupdate=func.now()
    )


class RunDownstreamOutbox(Base):
    """Durable intent to publish one post-ingestion operation."""

    __tablename__ = "run_downstream_outbox"
    __table_args__ = (
        # 0264: retained SLI acceptance cohorts filter the timestamp first.
        Index("ix_run_downstream_outbox_created_at", "created_at"),
        UniqueConstraint(
            "run_id",
            "operation",
            "input_version",
            name="uq_run_downstream_operation_version",
        ),
        Index(
            "ix_run_downstream_outbox_due_project",
            "status",
            "next_attempt_at",
            "project_id",
            "created_at",
        ),
        CheckConstraint(
            "status IN ('waiting', 'pending', 'sending', 'published', "
            "'processing', 'completed', 'failed')",
            name="ck_run_downstream_outbox_status",
        ),
        CheckConstraint(
            "attempts >= 0",
            name="ck_run_downstream_outbox_attempts_nonnegative",
        ),
        CheckConstraint(
            "dispatch_failures >= 0",
            name="ck_run_downstream_outbox_dispatch_failures_nonnegative",
        ),
        CheckConstraint(
            "execution_attempts >= 0",
            name="ck_run_downstream_outbox_execution_attempts_nonnegative",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    operation: Mapped[str] = mapped_column(String(60), nullable=False)
    input_version: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    queue: Mapped[str] = mapped_column(String(80), nullable=False, default="default")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    dispatch_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    execution_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dispatch_token: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    processing_task_id: Mapped[Optional[str]] = mapped_column(
        String(80), nullable=True
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processing_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completion_detail: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), server_default=func.now()
    )


class SemanticReindexJob(Base):
    """Durable, fenced progress for one global or project semantic rebuild."""

    __tablename__ = "semantic_reindex_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'finalizing', 'succeeded')",
            name="ck_semantic_reindex_job_status",
        ),
        CheckConstraint(
            "state_version = 1",
            name="ck_semantic_reindex_job_state_version",
        ),
        CheckConstraint(
            "processed_count >= 0",
            name="ck_semantic_reindex_job_processed_count",
        ),
        UniqueConstraint("job_id", name="uq_semantic_reindex_jobs_job_id"),
        Index(
            "ix_semantic_reindex_jobs_status_lease",
            "status", "lease_expires_at",
        ),
    )

    # One reusable row per scope. A newly started rebuild replaces the completed
    # job fields and increments the fence, so an old worker can never checkpoint
    # into the new job.
    scope_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, default=uuid.uuid4
    )
    state_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="running", server_default="running"
    )
    high_water_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    high_water_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    cursor_created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cursor_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    processed_count: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    lease_owner: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    fence_token: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=1, server_default="1"
    )
    # Which embedding generation the job builds (migration 0226, W12 SRCH-02).
    # A legacy-generation rebuild of test_case_search (scope "global" /
    # "project:<id>") writes collection "test_case_search" with embedder
    # "default" (backfilled on every row older than 0226); a build of a NEW
    # generation reuses this keyset job under scope_key "generation:<tag>" and
    # sets both when it claims the row. None = a row written before 0226.
    collection: Mapped[Optional[str]] = mapped_column(String(63))      # the physical collection this job writes
    embedder_key: Mapped[Optional[str]] = mapped_column(String(200))   # "default" | "ollama:<model>" | "openai:<model>"
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
        onupdate=func.now()
    )


class TestCase(Base):
    """Individual test case result within a run."""
    __tablename__ = "test_cases"
    __table_args__ = (
        # One row per logical test per run. The file-ingestion path
        # (services/ingestion._upsert_test_case) already treats
        # (test_run_id, test_fingerprint) as the idempotency key; this
        # constraint enforces the same contract for the live-stream bulk
        # insert (worker/tasks.persist_live_session), so a task retry after
        # a partial commit can't create duplicate per-test rows. Added in
        # migration 0089.
        UniqueConstraint(
            "test_run_id", "test_fingerprint",
            name="uq_test_cases_run_fingerprint",
        ),
        Index("ix_test_cases_run_status", "test_run_id", "status"),
        # Run-scoped suite-breakdown reads (coverage/summary/suite_history) —
        # migration 0090. Sibling of ix_test_cases_run_status.
        Index("ix_test_cases_run_suite", "test_run_id", "suite_name"),
        Index("ix_test_cases_fingerprint", "test_fingerprint"),
        Index("ix_test_cases_canonical", "canonical_test_case_id"),
        Index("ix_test_cases_semantic_reindex_keyset", "created_at", "id"),
        # Hot path: ``/my-failures`` filters by ``assigned_to_user_id +
        # triage_status = 'PENDING_REVIEW'``. Composite index keeps the
        # inbox query a single index scan (added migration 0088).
        Index(
            "ix_test_cases_assignee_triage",
            "assigned_to_user_id", "triage_status",
        ),
        # "Slowest N tests of this run" and the run timing breakdown without
        # sorting the whole run (migration 0202, built CONCURRENTLY).
        Index(
            "ix_test_cases_run_duration",
            "test_run_id", text("duration_ms DESC NULLS LAST"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    test_fingerprint: Mapped[str] = mapped_column(String(64), index=True)  # hash(test_name + class_name)
    # Junction to the project-scoped catalog. Populated by ingestion (migration 0075).
    # SET NULL on canonical deletion so existing run rows survive a suite cleanup.
    canonical_test_case_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("canonical_test_cases.id", ondelete="SET NULL"), nullable=True
    )

    # Core fields from Allure/TestNG
    test_name: Mapped[str] = mapped_column(String(1000), nullable=False)
    full_name: Mapped[Optional[str]] = mapped_column(String(2000))
    suite_name: Mapped[Optional[str]] = mapped_column(String(500))
    class_name: Mapped[Optional[str]] = mapped_column(String(500))
    package_name: Mapped[Optional[str]] = mapped_column(String(500))
    status: Mapped[TestStatus] = mapped_column(String(20), nullable=False, default=TestStatus.UNKNOWN)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer)

    # Allure labels
    severity: Mapped[Optional[Severity]] = mapped_column(String(20))
    feature: Mapped[Optional[str]] = mapped_column(String(500))
    story: Mapped[Optional[str]] = mapped_column(String(500))
    epic: Mapped[Optional[str]] = mapped_column(String(500))
    owner: Mapped[Optional[str]] = mapped_column(String(255))
    tags: Mapped[Optional[list]] = mapped_column(JSON)

    # Failure info
    failure_category: Mapped[Optional[FailureCategory]] = mapped_column(String(30))
    # Migration 0258: who set ``failure_category``: "human" (a correction, the
    # bulk Classify) or "analysis"; NULL reads as "analysis". The pipeline's
    # mirror replaces an analysis's label and never a person's (D-85).
    failure_category_source: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text)

    # Per-execution assignee — set by ``finalize_run`` for every FAILED/BROKEN
    # TestCase in the run (migration 0080). Resolution order at assignment
    # time: TestSuiteOwner row for the suite → Project.default_qa_lead_user_id
    # → Project.manager_user_id → NULL. Historical rows retain the owner they
    # were assigned to at ingest time; reassigning a suite owner later does
    # NOT retroactively rewrite past assignments — preserve the action ledger.
    assigned_to_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(            # added migration 0080
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # ── Triage workflow (migration 0088) ────────────────────────────
    # Every auto-assigned FAILED/BROKEN row starts at PENDING_REVIEW.
    # The /my-failures inbox filters to PENDING_REVIEW only; moving to
    # any other status removes the row from the assignee's queue. PASSED
    # / SKIPPED rows carry PENDING_REVIEW too but no UI surfaces them —
    # the default keeps the column NOT NULL without a per-status branch
    # in the assigner.
    triage_status: Mapped[TriageStatus] = mapped_column(
        String(30),
        nullable=False,
        default=TriageStatus.PENDING_REVIEW.value,
        server_default=TriageStatus.PENDING_REVIEW.value,
    )
    # Free-form notes set when the assignee moves status off PENDING_REVIEW —
    # typically a Jira link for DEFECT_CREATED or a rationale for
    # WONT_FIX / REVIEWED_APPROVED. Cap is 2k chars to keep the row
    # bounded; longer write-ups belong on the linked defect.
    triage_notes: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    triage_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    triage_updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    # ── Per-run granular metadata (migration 0093) ──────────────────
    # Nullable, populated by the Allure/pytest parsers for the run that
    # produced this row. Unlike the step/attachment snapshot (which is
    # latest-run-only on the canonical anchor), these live on each per-run
    # ``test_cases`` row. retry_count = # of retries Allure recorded;
    # is_flaky_run = the run-level flaky flag the framework reported;
    # stack_trace = full failure trace (error_message is the short head);
    # step_count = # of top-level steps captured for the snapshot.
    retry_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    is_flaky_run: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    stack_trace: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    step_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Source identity/provenance for enriched test-detail reads (migration
    # 0140). These are intentionally nullable: not every producer has stable
    # external identifiers or reports its framework version.
    source_uuid: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_history_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_test_case_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    parser_format: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    parser_version: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    source_parameters: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    source_links: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    source_labels: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    source_extensions: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    service_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    component_names: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # Explicitly distinguishes a producer that supplied usable top-level steps
    # from a sparse/malformed report. It is non-null so clients never need to
    # infer presence from the legacy nullable ``step_count`` field.
    steps_present: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))

    # ── Execution timing (migration 0202, EXEC-01) ──────────────────
    # What the report (or live stream) said about WHEN the test ran; every
    # column NULL when the format does not carry it (JUnit, xUnit). UTC.
    # ``duration_ms`` keeps its meaning: the total the framework reported.
    # ``timing_source`` is ``report`` | ``derived`` | ``live``
    # (``app.services.report_timings.TIMING_SOURCES``).
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    setup_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    call_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    teardown_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    worker_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    timing_source: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)

    # S3 reference
    minio_s3_prefix: Mapped[Optional[str]] = mapped_column(String(1000))
    has_attachments: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    # Relationships
    test_run: Mapped["TestRun"] = relationship("TestRun", back_populates="test_cases")
    history: Mapped[list["TestCaseHistory"]] = relationship("TestCaseHistory", back_populates="test_case")
    ai_analysis: Mapped[Optional["AIAnalysis"]] = relationship("AIAnalysis", back_populates="test_case", uselist=False)
    defects: Mapped[list["Defect"]] = relationship("Defect", back_populates="test_case")
    canonical_test_case: Mapped[Optional["CanonicalTestCase"]] = relationship(
        "CanonicalTestCase", back_populates="test_cases"
    )


class TestSuite(Base):
    """Project-scoped grouping of test cases.

    Replaces the prior string-based ``suite_name`` model with a first-class
    entity. Every project gets a row with ``is_default=True`` named
    ``Default Suite ({project.name})`` — new test cases ingested without an
    explicit suite are auto-assigned to it.
    """
    __tablename__ = "test_suites"
    __table_args__ = (
        UniqueConstraint("project_id", "name", name="uq_test_suites_project_name"),
        Index("ix_test_suites_project_id", "project_id"),
        Index(
            "ix_test_suites_project_default",
            "project_id",
            unique=True,
            postgresql_where=text("is_default IS TRUE"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    tags: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    project: Mapped["Project"] = relationship("Project", back_populates="test_suites")
    canonical_test_cases: Mapped[list["CanonicalTestCase"]] = relationship(
        "CanonicalTestCase", back_populates="test_suite", cascade="all, delete-orphan"
    )


class TestSuiteOwner(Base):
    """Explicit owner for a (project, suite_name) pair (migration 0076).

    Keyed by suite_name (string) to match the legacy aggregated Test Suites
    view served from ``/api/v1/test-management/suites``. Falls back to
    ``Project.manager_user_id`` when no row exists for a given suite.
    """
    __tablename__ = "test_suite_owners"
    __table_args__ = (
        UniqueConstraint("project_id", "suite_name", name="uq_test_suite_owners_proj_suite"),
        Index("ix_test_suite_owners_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    suite_name: Mapped[str] = mapped_column(String(500), nullable=False)
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), server_default=func.now()
    )


class SuiteRunReview(Base):
    """Human-in-the-loop overlay on AI analysis for a (run, suite) (migration 0076).

    Non-gating: the AI pipeline still completes runs without waiting for a
    review. State machine: pending → confirmed | acknowledged | review_later.
    Unique on ``(test_run_id, suite_name)`` so each run+suite has at most one
    review (later updates mutate the row instead of inserting).
    """
    __tablename__ = "suite_run_reviews"
    __table_args__ = (
        UniqueConstraint("test_run_id", "suite_name", name="uq_suite_run_reviews_run_suite"),
        Index("ix_suite_run_reviews_project_suite", "project_id", "suite_name"),
        Index("ix_suite_run_reviews_state", "state"),
        Index("ix_suite_run_reviews_test_run_id", "test_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    suite_name: Mapped[str] = mapped_column(String(500), nullable=False)
    test_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    reviewer_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default=text("'pending'"))
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), server_default=func.now()
    )


SUITE_REVIEW_STATES = ("pending", "confirmed", "acknowledged", "review_later")


class SuiteExecution(Base):
    """How long one suite of one run took (EXEC-02, migration 0203).

    One row per run per EFFECTIVE suite (``analytics_scope.effective_suite_sql``),
    keyed by ``suite_key`` = ``run_compare_service.normalize_suite_name`` of it,
    so a re-finalize or a live re-drain upserts the same row. Written by
    ``suite_execution_service.upsert_for_run`` and the one-shot backfill.

    ``summed_ms`` is the sum of the suite's test durations; ``wall_ms`` is how
    long it took on the clock, from ``source``: ``report`` (the report stated
    it), ``derived`` (earliest case start to latest case finish) or
    ``derived_sum`` (no wall clock known: ``wall_ms`` and ``parallelism`` stay
    NULL rather than repeat the sum). ``setup_ms`` / ``teardown_ms`` are
    suite-level fixtures (before-all / after-all) as the report states them.
    ``run_created_at`` and ``branch`` are copied from the run because derived
    rows have no ``started_at`` and history reads window on the run's time.
    Deleted with its run (CASCADE).
    """
    __tablename__ = "suite_executions"
    __table_args__ = (
        UniqueConstraint("test_run_id", "suite_key", name="uq_suite_executions_run_suite"),
        Index("ix_suite_executions_project_suite_run", "project_id", "suite_key", "run_created_at"),
        Index("ix_suite_executions_test_run_id", "test_run_id"),
        CheckConstraint(
            "source IN ('report', 'derived', 'derived_sum')", name="ck_suite_executions_source"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    test_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    suite_name: Mapped[str] = mapped_column(String(500), nullable=False)
    suite_key: Mapped[str] = mapped_column(String(500), nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    wall_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    summed_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    setup_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    teardown_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    test_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Tests carrying both a start and a finish (the ones a derived wall clock spans).
    timed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    passed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    broken: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    unknown: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # summed_ms / wall_ms, 2 places; NULL when the wall clock is unknown.
    parallelism: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    run_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    branch: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), server_default=func.now()
    )


class TestExecutionReview(Base):
    """Per-TestCase human review overlay for AI-flagged failures (migration 0081).

    When the AI analysis pipeline flags a failure as ``requires_human_review``
    (model missing, low confidence, fallback path), the UI shows a "Pending
    Human Review" tag. This row records the human's verdict once they look:
    ``reviewed`` (AI was right), ``defect_filed`` (ticket created;
    ``defect_link`` captures the URL), ``false_positive`` (flake or test bug;
    downstream un-tags), or ``reproducible`` (failure confirmed locally,
    awaiting fix).

    Naming note: the older ``test_case_reviews`` table belongs to the
    managed-test-AUTHORING workflow (review of an authored test definition
    before it's published). This table is keyed on ``test_cases.id`` —
    the execution row — and is unrelated.

    One row per test_case_id (UNIQUE). Transitions mutate the row in-place;
    cross-test audit lives in ``test_case_audit_logs`` for cases that need a
    timeline. Keep this table small and queryable for the inbox + dashboards.
    """
    __tablename__ = "test_execution_reviews"
    __table_args__ = (
        UniqueConstraint("test_case_id", name="uq_ter_test_case_id"),
        CheckConstraint(
            "state IN ('pending_review', 'reviewed', 'defect_filed', "
            "'false_positive', 'reproducible')",
            name="ck_ter_state_valid",
        ),
        CheckConstraint(
            "state <> 'defect_filed' OR NULLIF(BTRIM(defect_link), '') IS NOT NULL",
            name="ck_ter_defect_link_required",
        ),
        Index("ix_ter_project_state", "project_id", "state"),
        Index("ix_ter_reviewed_by", "reviewed_by_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_cases.id", ondelete="CASCADE"), nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    state: Mapped[str] = mapped_column(
        String(30), nullable=False, default="pending_review",
        server_default=text("'pending_review'"),
    )
    reviewed_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    defect_link: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    transitioned_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), server_default=func.now(),
    )


# State machine for TestExecutionReview. Transitions are validated in the
# application layer (test_execution_review_service). pending_review is the
# implicit initial state — rows are auto-inserted when the user first
# transitions an AI-flagged failure.
TEST_EXECUTION_REVIEW_STATES = (
    "pending_review",
    "reviewed",
    "defect_filed",
    "false_positive",
    "reproducible",
)


class CanonicalTestCase(Base):
    """Project-scoped test case identity.

    Merges the prior ``SuiteMembership`` lifecycle model with a relational
    anchor that the per-run ``test_cases`` table FKs to. Identified by
    ``(project_id, test_fingerprint)`` — one row per logical test per project.
    Every CanonicalTestCase belongs to exactly one TestSuite; manual re-linking
    moves the row between suites without losing run history.
    """
    __tablename__ = "canonical_test_cases"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "test_fingerprint", name="uq_canonical_test_cases_project_fp"
        ),
        Index("ix_ctc_project_id", "project_id"),
        Index("ix_ctc_test_suite_id", "test_suite_id"),
        Index("ix_ctc_project_status", "project_id", "status"),
        Index("ix_ctc_fingerprint", "test_fingerprint"),
        Index(
            "uq_ctc_managed_test_case_id",
            "managed_test_case_id",
            unique=True,
            postgresql_where=text("managed_test_case_id IS NOT NULL"),
        ),
        # The three run pointers' ON DELETE SET NULL actions (migration 0249): partial, so the
        # referential UPDATE's strict ``<col> = $1`` can use them and the deleted_at one stays small.
        Index(
            "ix_ctc_first_seen_run",
            "first_seen_run_id",
            postgresql_where=text("first_seen_run_id IS NOT NULL"),
        ),
        Index(
            "ix_ctc_last_seen_run",
            "last_seen_run_id",
            postgresql_where=text("last_seen_run_id IS NOT NULL"),
        ),
        Index(
            "ix_ctc_deleted_at_run",
            "deleted_at_run_id",
            postgresql_where=text("deleted_at_run_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    # RESTRICT so a suite with cases can't be silently dropped — UI must reassign or move cases first.
    test_suite_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_suites.id", ondelete="RESTRICT"), nullable=False
    )
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    test_name: Mapped[str] = mapped_column(String(1000), nullable=False)
    class_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    # Lifecycle (merged from suite_memberships). Values:
    #   status: active | deleted | needs_review
    #   source: execution | managed | linked
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", server_default="active")
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="execution", server_default="execution")

    # Run lifecycle pointers (SET NULL — a run deletion shouldn't orphan the catalog row).
    first_seen_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    last_seen_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    deleted_at_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )

    # Optional cross-link to the authored / AI-generated catalog.
    managed_test_case_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("managed_test_cases.id", ondelete="SET NULL"), nullable=True
    )
    retirement_confirmed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    retirement_confirmed_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    retirement_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    deleted_observed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    review_tag: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    tags: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    project: Mapped["Project"] = relationship("Project", back_populates="canonical_test_cases")
    test_suite: Mapped["TestSuite"] = relationship("TestSuite", back_populates="canonical_test_cases")
    test_cases: Mapped[list["TestCase"]] = relationship("TestCase", back_populates="canonical_test_case")
    managed_test_case: Mapped[Optional["ManagedTestCase"]] = relationship("ManagedTestCase")
    # Latest-run-only granular snapshot (migration 0093). delete-orphan so the
    # ingestion delete-then-insert overwrite clears the prior snapshot when the
    # collection is reassigned; CASCADE in the DB covers canonical-row deletion.
    steps: Mapped[list["TestStep"]] = relationship(
        "TestStep",
        back_populates="canonical_test_case",
        cascade="all, delete-orphan",
        lazy="select",
    )
    attachments: Mapped[list["TestAttachment"]] = relationship(
        "TestAttachment",
        back_populates="canonical_test_case",
        cascade="all, delete-orphan",
        lazy="select",
    )


class TestStep(Base):
    """One granular step in the LATEST-RUN-ONLY snapshot for a logical test.

    LOCKED retention model (migration 0093): steps anchor to the project-scoped
    ``canonical_test_cases`` identity — exactly ONE snapshot per
    ``(project_id, test_fingerprint)`` — NOT to the per-run ``test_cases`` rows
    that accumulate. On ingest of a newer run, ingestion DELETEs this canonical
    test's steps and INSERTs the new ones inside the ingestion-pipeline
    transaction. ``source_test_run_id`` is provenance only (which run produced
    the snapshot). ``parent_step_id`` (self-FK, CASCADE) models nested steps.
    """
    __tablename__ = "test_steps"
    __table_args__ = (
        Index("ix_test_steps_canonical_ordinal", "canonical_test_case_id", "ordinal"),
        Index("ix_test_steps_parent", "parent_step_id"),
        Index("ix_test_steps_source_run", "source_test_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    canonical_test_case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("canonical_test_cases.id", ondelete="CASCADE"), nullable=False
    )
    source_test_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    parent_step_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_steps.id", ondelete="CASCADE"), nullable=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    depth: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    name: Mapped[str] = mapped_column(String(2000), nullable=False)
    keyword: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    start_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    assertion_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    assertion_trace: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    expected_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    actual_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    parameters: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    canonical_test_case: Mapped["CanonicalTestCase"] = relationship(
        "CanonicalTestCase", back_populates="steps"
    )
    # Self-referential nesting. delete-orphan + CASCADE so trimming a parent's
    # children (delete-then-insert) cleans up the subtree.
    children: Mapped[list["TestStep"]] = relationship(
        "TestStep",
        back_populates="parent",
        cascade="all, delete-orphan",
        lazy="select",
    )
    parent: Mapped[Optional["TestStep"]] = relationship(
        "TestStep", back_populates="children", remote_side="TestStep.id"
    )
    attachments: Mapped[list["TestAttachment"]] = relationship(
        "TestAttachment",
        back_populates="test_step",
        cascade="all, delete-orphan",
        lazy="select",
    )


class TestStepRun(Base):
    """Per-run, compact step-outcome history for cross-run step-flip analysis.

    Distinct from :class:`TestStep`, which is a LATEST-RUN-ONLY snapshot
    (delete+reinsert on every ingest) and therefore cannot answer "which step
    flipped between run N-1 and run N". ``test_step_runs`` instead RETAINS one
    flat row per ``(canonical_test_case_id, source_test_run_id, ordinal)`` so a
    test's step outcomes accumulate across runs (migration 0097).

    Deliberately compact: only the identity (ordinal/depth/name/keyword) and the
    per-run signal (status/duration_ms) needed to detect a step-flip. The heavy,
    PII-bearing columns (assertion_message/trace, expected/actual, parameters,
    attachments) live ONLY on the latest-run :class:`TestStep` snapshot and are
    NOT duplicated per run. ``source_test_run_id`` is CASCADE (the row IS about
    that run — when the run is deleted its step history goes with it), unlike the
    snapshot's SET NULL provenance pointer.

    Written by ingestion alongside the snapshot, idempotent per ``(canonical,
    run)`` (delete this run's rows then reinsert). NEVER committed by the
    service — the ingestion router owns the commit.
    """
    __tablename__ = "test_step_runs"
    __table_args__ = (
        # One row per step-position per run — the idempotency invariant — and
        # the composite index for both the per-(canonical, run) overwrite delete
        # and the per-canonical cross-run scan the step-flip analysis walks.
        UniqueConstraint(
            "canonical_test_case_id",
            "source_test_run_id",
            "ordinal",
            name="uq_test_step_runs_canonical_run_ordinal",
        ),
        # FK index for the run-deletion CASCADE.
        Index("ix_test_step_runs_source_run", "source_test_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    canonical_test_case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("canonical_test_cases.id", ondelete="CASCADE"), nullable=False
    )
    source_test_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    depth: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    name: Mapped[str] = mapped_column(String(2000), nullable=False)
    keyword: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TestAttachment(Base):
    """Index-only attachment metadata for the latest-run snapshot.

    Phase 1 stores references (``source_ref``) only — bytes are not proxied.
    Anchored to the canonical test (CASCADE) like steps; ``test_step_id``
    (CASCADE, nullable) links a step-scoped attachment, NULL = test-level.
    Migration 0093.
    """
    __tablename__ = "test_attachments"
    __table_args__ = (
        Index("ix_test_attachments_canonical", "canonical_test_case_id"),
        Index("ix_test_attachments_step", "test_step_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    canonical_test_case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("canonical_test_cases.id", ondelete="CASCADE"), nullable=False
    )
    test_step_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_steps.id", ondelete="CASCADE"), nullable=True
    )
    source_test_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    source_ref: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    media_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    canonical_test_case: Mapped["CanonicalTestCase"] = relationship(
        "CanonicalTestCase", back_populates="attachments"
    )
    test_step: Mapped[Optional["TestStep"]] = relationship(
        "TestStep", back_populates="attachments"
    )


class TestCaseHistory(Base):
    """Denormalized history for fast timeline queries."""
    __tablename__ = "test_case_history"
    __table_args__ = (
        Index("ix_history_fingerprint_date", "test_fingerprint", "created_at"),
        # Covering variant (migration 0098) for the windowed flaky-count scan
        # (_count_flaky_tests): partition/order by (test_fingerprint, created_at)
        # then filter status — including status makes that scan index-only.
        Index("ix_history_fingerprint_date_status", "test_fingerprint", "created_at", "status"),
        # FK indexes added in migration 0082: PostgreSQL does not index a
        # foreign key by itself, and these columns are joined on hot paths.
        Index("ix_history_test_case_id", "test_case_id"),
        Index("ix_history_test_run_id",  "test_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_cases.id", ondelete="CASCADE"), nullable=False)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[TestStatus] = mapped_column(String(20), nullable=False)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer)
    failure_category: Mapped[Optional[FailureCategory]] = mapped_column(String(30))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    test_case: Mapped["TestCase"] = relationship("TestCase", back_populates="history")


class AIAnalysis(Base):
    """Stored AI triage results per test case: the LATEST answer (fast read).

    ``created_at`` means "last generated at" (AIH-01): the pipeline upsert
    rewrites it, with ``llm_provider`` / ``llm_model``, on every re-analysis,
    so readers that order by it pick the newest analysis. Every earlier answer
    is kept as an immutable row of :class:`AIAnalysisVersion`.
    """
    __tablename__ = "ai_analysis"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_cases.id", ondelete="CASCADE"), unique=True)
    root_cause_summary: Mapped[Optional[str]] = mapped_column(Text)
    failure_category: Mapped[Optional[FailureCategory]] = mapped_column(String(30))
    backend_error_found: Mapped[bool] = mapped_column(Boolean, default=False)
    pod_issue_found: Mapped[bool] = mapped_column(Boolean, default=False)
    is_flaky: Mapped[bool] = mapped_column(Boolean, default=False)
    confidence_score: Mapped[Optional[int]] = mapped_column(Integer)
    recommended_actions: Mapped[Optional[list]] = mapped_column(JSON)
    evidence_references: Mapped[Optional[list]] = mapped_column(JSON)
    # Tools actually invoked by the ReAct agent during investigation.
    # Empty list = fast-classifier path. Added in migration 0015.
    tools_used: Mapped[Optional[list]] = mapped_column(JSON)
    # Role-aware recommended actions keyed by qa/developer/sre/release_manager.
    # Added in migration 0016.
    role_actions: Mapped[Optional[dict]] = mapped_column(JSON)
    llm_provider: Mapped[Optional[str]] = mapped_column(String(50))
    llm_model: Mapped[Optional[str]] = mapped_column(String(100))
    requires_human_review: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Migration 0063: per-test decision audit. Contains the ``_audit`` dict
    # that analysis_agent builds at classification time — analysis_mode,
    # mode_requested, fallback_from, fallback_reason, confidence_adjustments,
    # retry_count, duration. Rendered by the decision-trail UI so QA leads
    # can answer "why did the AI choose this engine for this test?" without
    # querying Mongo event logs.
    routing_metadata: Mapped[Optional[dict]] = mapped_column(JSONB)

    # Relationships
    test_case: Mapped["TestCase"] = relationship("TestCase", back_populates="ai_analysis")


class AIAnalysisVersion(Base):
    """One immutable version of a test result's AI analysis (AIH-01, migration 0205).

    ``ai_analysis`` holds the latest answer per test case; every answer any of
    the four writers produced (pipeline, single-test analyze, human correction,
    bulk reclassify) is appended here, with its trigger, its pipeline or actor
    and a ``content_sha256`` (``ai_history_core.analysis_content_sha256``,
    byte-identical to ``ANALYSIS_CONTENT_SHA256_SQL``).

    Dedup: a pipeline version is unique per ``(test_case_id, pipeline_run_id)``
    (a replayed pipeline inserts nothing); the other triggers are skipped when
    the hash equals the latest version's. Rows die with their run (runs clock,
    D41: CASCADE) and are capped per test by the retention policy.
    ``test_run_id`` / ``project_id`` / ``test_fingerprint`` are denormalised so
    retention, export and history lists need no join.
    """
    __tablename__ = "ai_analysis_versions"
    __table_args__ = (
        UniqueConstraint("test_case_id", "version", name="uq_ai_analysis_versions_case_version"),
        CheckConstraint("version >= 1", name="ck_ai_analysis_versions_version"),
        Index("ix_ai_analysis_versions_run", "test_run_id"),
        Index(
            "ix_ai_analysis_versions_project_fp",
            "project_id", "test_fingerprint", text("created_at DESC"),
        ),
        Index(
            "ix_ai_analysis_versions_pipeline",
            "pipeline_run_id",
            postgresql_where=text("pipeline_run_id IS NOT NULL"),
        ),
        Index(
            "uq_ai_analysis_versions_case_pipeline",
            "test_case_id", "pipeline_run_id",
            unique=True,
            postgresql_where=text("trigger = 'pipeline' AND pipeline_run_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    test_case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_cases.id", ondelete="CASCADE"), nullable=False,
    )
    test_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # pipeline | manual_analyze | human_correction | bulk_reclassify | backfill
    # (ai_history_core.TEST_TRIGGERS; a code constant, no CHECK).
    trigger: Mapped[str] = mapped_column(String(24), nullable=False)
    pipeline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="SET NULL"), nullable=True,
    )
    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    failure_category: Mapped[Optional[str]] = mapped_column(String(30))
    confidence_score: Mapped[Optional[int]] = mapped_column(Integer)
    root_cause_summary: Mapped[Optional[str]] = mapped_column(Text)
    is_flaky: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False,
    )
    backend_error_found: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False,
    )
    pod_issue_found: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False,
    )
    requires_human_review: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False,
    )
    # JSON (not JSONB), mirroring ai_analysis: the backfill copies the values
    # verbatim and a ``\u0000`` inside one would fail a JSONB cast.
    recommended_actions: Mapped[Optional[list]] = mapped_column(JSON)
    evidence_references: Mapped[Optional[list]] = mapped_column(JSON)
    tools_used: Mapped[Optional[list]] = mapped_column(JSON)
    role_actions: Mapped[Optional[dict]] = mapped_column(JSON)
    llm_provider: Mapped[Optional[str]] = mapped_column(String(50))
    llm_model: Mapped[Optional[str]] = mapped_column(String(100))
    analysis_mode: Mapped[Optional[str]] = mapped_column(String(20))
    # Slim provenance: analysis_mode, mode_requested, fallback_from,
    # fallback_reason, prompt_versions, eval_manifest_checksum,
    # model_config_snapshot{provider, model}, confidence_basis, source.
    provenance: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class Defect(Base):
    """Defect records linked to test cases or failure clusters."""
    __tablename__ = "defects"
    __table_args__ = (
        Index(
            "ix_defects_test_case_open_unique",
            "test_case_id",
            unique=True,
            postgresql_where=text("resolution_status = 'OPEN' AND test_case_id IS NOT NULL"),
        ),
        # FK index added in migration 0082: PostgreSQL does not index a
        # foreign key by itself, and defects are listed per project.
        Index("ix_defects_project_id", "project_id"),
        # Composite for the release-gate open-CRITICAL count (migration 0098):
        # count_open_critical_defects filters (project_id, resolution_status,
        # severity) on every /release-gate + /overview render.
        Index(
            "ix_defects_project_status_severity",
            "project_id",
            "resolution_status",
            "severity",
        ),
        # One-click Jira dedup lookup (migration 0105): every create request
        # probes (project_id, signature_fingerprint) for an open linked
        # defect before filing a new issue. Partial — legacy rows have no
        # signature.
        Index(
            "ix_defects_project_signature",
            "project_id",
            "signature_fingerprint",
            postgresql_where=text("signature_fingerprint IS NOT NULL"),
        ),
        # "Defects assigned in this project" (migration 0213, DEF-01). Partial:
        # most defects are unassigned.
        Index(
            "ix_defects_project_assignee",
            "project_id",
            "assignee_user_id",
            postgresql_where=text("assignee_user_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # nullable since migration 0019 — cluster promotion may not map to a single test case
    test_case_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    jira_ticket_id: Mapped[Optional[str]] = mapped_column(String(50))
    jira_ticket_url: Mapped[Optional[str]] = mapped_column(String(1000))
    jira_status: Mapped[Optional[str]] = mapped_column(String(50))
    ai_confidence_score: Mapped[Optional[int]] = mapped_column(Integer)
    failure_category: Mapped[Optional[FailureCategory]] = mapped_column(String(30))
    resolution_status: Mapped[str] = mapped_column(String(50), default="OPEN")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Cluster promotion fields — added migration 0019
    cluster_id: Mapped[Optional[str]] = mapped_column(String(255))
    title: Mapped[Optional[str]] = mapped_column(String(255))
    description: Mapped[Optional[str]] = mapped_column(Text())
    severity: Mapped[Optional[str]] = mapped_column(String(20))  # CRITICAL/HIGH/MEDIUM/LOW
    component: Mapped[Optional[str]] = mapped_column(String(255))
    owner_team: Mapped[Optional[str]] = mapped_column(String(255))
    # The person working on it (migration 0213, DEF-01). Deleting the user
    # leaves the defect unassigned. Set only through the triage PATCH, which
    # applies the release-owner eligibility rule (active, not a service or
    # synthetic account, ADMIN or a member of the project).
    assignee_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    labels: Mapped[Optional[list]] = mapped_column(JSON)
    criticality_scores: Mapped[Optional[dict]] = mapped_column(JSON)

    # ── Release scope (migration 0157) ───────────────────────────────────────
    #
    # Two columns, because a defect has two relationships to a release and
    # conflating them makes the gate wrong in opposite directions.

    #: Where the defect was FOUND — derived from the failing test's run. A fact
    #: about history, so it does not change when the defect is later found to
    #: affect something else. NULL for defects filed by hand or predating the
    #: release axis, which is a legitimate state rather than a gap to backfill.
    release_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("releases.id", ondelete="SET NULL"), nullable=True
    )

    #: Which releases the defect IMPACTS, as a list of release ids.
    #:
    #: Distinct from ``release_id``, and the distinction is the point. A defect
    #: found in 2.3.0 and still open blocks 2.4.0 as well; one found in 2.4.0
    #: and fixed before 2.5.0 branched blocks neither. Gating on "found in this
    #: release" alone lets every inherited defect through AND blocks a release
    #: for defects somebody already fixed — wrong in both directions at once.
    #:
    #: NULL means "not asserted", and the read path falls back to ``release_id``
    #: rather than treating NULL as "affects nothing". A defect nobody has
    #: triaged for impact is not thereby harmless.
    affects_releases: Mapped[Optional[list]] = mapped_column(JSON)
    evidence_bundle: Mapped[Optional[dict]] = mapped_column(JSON)
    duplicate_of: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    is_duplicate: Mapped[bool] = mapped_column(Boolean, default=False)
    promotion_source: Mapped[Optional[str]] = mapped_column(String(50))  # cluster_promotion | manual | jira_import (migration 0027)
    # Phase 4: Approval workflow (migration 0041)
    approval_status: Mapped[str] = mapped_column(String(20), default="approved")  # suggested | pending_review | approved | executed | rejected
    approved_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    policy_evaluation: Mapped[Optional[dict]] = mapped_column(JSON)  # policy check result snapshot

    # ── One-click Jira linking + status sync (PMF US-6.1/US-6.2, migration 0105) ──
    # Failure signature this defect was filed for (test fingerprint, or a
    # stable hash of the cluster label). Dedup key for one-click creates.
    signature_fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Bumped each time a create request dedups onto this defect; the Jira
    # issue gets a "recurred in build X" comment alongside.
    recurrence_count: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, server_default="0",
    )
    last_recurrence_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # When the sync-back beat last refreshed the ``jira_status`` mirror.
    external_status_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Jira reports Done-category while the signature still failed recently →
    # "closed in Jira but still failing" warning badge.
    external_status_conflict: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=text("false"),
    )

    # Relationships
    test_case: Mapped[Optional["TestCase"]] = relationship("TestCase", back_populates="defects")
    approver: Mapped[Optional["User"]] = relationship("User", foreign_keys=[approved_by])


class DefectCandidate(Base):
    """Staging area for defect candidates before promotion to full defects."""
    __tablename__ = "defect_candidates"
    __table_args__ = (
        Index("ix_defect_cand_run", "run_id"),
        Index("ix_defect_cand_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    cluster_id: Mapped[str] = mapped_column(String(20), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="HIGH")
    owner_team: Mapped[Optional[str]] = mapped_column(String(255))
    component: Mapped[Optional[str]] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    duplicate_of: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    is_duplicate: Mapped[bool] = mapped_column(Boolean, default=False)
    evidence_bundle: Mapped[Optional[dict]] = mapped_column(JSON)
    criticality_scores: Mapped[Optional[dict]] = mapped_column(JSON)
    composite_score: Mapped[Optional[float]] = mapped_column(Float)
    failure_category: Mapped[Optional[str]] = mapped_column(String(30))
    member_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")  # pending | promoted | dismissed
    promoted_defect_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("defects.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class CoverageSnapshot(Base):
    """One coverage snapshot a project a UTC day (W08 TRND-07, migration 0217).

    Written by the daily beat (``take_coverage_snapshot`` through
    ``coverage_snapshot_service.stage_snapshot``: an upsert on
    ``(project_id, snapshot_day)``) and read by the Coverage History tab. The
    count columns keep their 0001 names; since W08 they mean:

    * ``total_tests`` -- tests in the catalogue on ``snapshot_day``;
    * ``automated_count`` -- distinct tests exercised in the 30 UTC days
      ending ``snapshot_day``;
    * ``total_suites`` -- distinct suites exercised in those 30 days.

    ``snapshot_date`` is when the row was written, ``snapshot_day`` the day it
    describes (the API speaks those clear names).
    """
    __tablename__ = "coverage_snapshots"
    __table_args__ = (
        Index("uq_coverage_snapshots_project_day", "project_id", "snapshot_day", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    #: The UTC day the snapshot describes: one row a project a day.
    snapshot_day: Mapped[date] = mapped_column(Date, nullable=False)
    #: When the row was written (the transaction's ``now()``).
    snapshot_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    #: Suites exercised in the 30 days ending ``snapshot_day``.
    total_suites: Mapped[int] = mapped_column(Integer, default=0)
    #: Tests in the catalogue on ``snapshot_day``.
    total_tests: Mapped[int] = mapped_column(Integer, default=0)
    #: Distinct tests exercised in the 30 days ending ``snapshot_day``.
    automated_count: Mapped[int] = mapped_column(Integer, default=0)
    #: Up to 50 per-suite rows (the ``coverage_stats`` suite rule); JSONB in the table.
    suite_coverage: Mapped[Optional[dict]] = mapped_column(JSONB)


class TimelineNote(Base):
    """A note pinned on a project's daily charts (W08 TRND-04, migration 0218).

    An inclusive UTC day range (``starts_on`` .. ``ends_on``; a one-day note
    has both equal), 1-280 characters of text, and optionally ONE suite
    (``suite_name``; ``None`` = every suite of the project). Created by a QA
    engineer or above; changed or removed by its author or a QA lead or above
    (``timeline_note_service.can_edit``).
    """
    __tablename__ = "timeline_notes"
    __table_args__ = (
        CheckConstraint("ends_on >= starts_on", name="ck_timeline_notes_range"),
        CheckConstraint("char_length(text) BETWEEN 1 AND 280", name="ck_timeline_notes_text"),
        Index("ix_timeline_notes_project_starts", "project_id", "starts_on"),
    )

    #: Not a column: the author's display name, set by the service when it
    #: loads the note with its author (``timeline_note_service``).
    created_by_name = None

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    suite_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    starts_on: Mapped[date] = mapped_column(Date, nullable=False)
    ends_on: Mapped[date] = mapped_column(Date, nullable=False)
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    # Last: the attribute named ``text`` shadows sqlalchemy's ``text()`` for the
    # rest of this class body.
    text: Mapped[str] = mapped_column(String(280), nullable=False)


class ProjectInsight(Base):
    """One EPISODE of one detector firing on one subject (W23a FAIL-11, migration 0243).

    Opened the first time an evaluation fires; CONFIRMED by every later
    evaluation that still fires (``last_seen_at`` / ``severity`` /
    ``evidence`` refreshed, ``detection_count`` + 1); RESOLVED once —
    ``cleared`` (a measured evaluation judged the subject quiet) or ``stale``
    (not confirmed for ``insight_vocab.STALE_AFTER_HOURS``). A resolved row is
    never reopened: the next firing of the subject is a new row.

    ``kind`` / ``severity`` / ``resolved_reason`` are plain strings over
    ``insight_vocab`` (the CHECKs list the same literals, pinned by the
    vocabulary parity test). The upsert identity is the partial unique index
    over the OPEN rows; both partial indexes carry a ``sqlite_where`` twin, and
    every CHECK uses only ``IN`` / ``=`` / boolean logic, so a SQLite
    ``create_all`` still builds the table. No FK targets ``test_runs``: the
    evidence carries run ids as values.
    """

    __tablename__ = "project_insights"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('perf_drift', 'flake_rising', 'coverage_drop', 'cost_budget')",
            name="ck_project_insights_kind",
        ),
        CheckConstraint("severity IN ('low', 'medium', 'high')", name="ck_project_insights_severity"),
        CheckConstraint(
            "resolved_reason IS NULL OR resolved_reason IN ('cleared', 'stale')",
            name="ck_project_insights_resolved_reason",
        ),
        CheckConstraint("(resolved_at IS NULL) = (resolved_reason IS NULL)", name="ck_project_insights_resolved_pair"),
        Index(
            "uq_project_insights_open", "project_id", "kind", "subject_key", "window_key",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
            sqlite_where=text("resolved_at IS NULL"),
        ),
        Index("ix_project_insights_project_last_seen", "project_id", "last_seen_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    #: ``insight_vocab.INSIGHT_KINDS``.
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #: "suite:<lower(trim(suite))>" | "test:<fingerprint>" | "project" | "budget".
    subject_key: Mapped[str] = mapped_column(String(600), nullable=False)
    #: The display name (suite / test name as stored); rendered as React text only.
    subject_label: Mapped[str] = mapped_column(String(1000), nullable=False)
    #: "7d" | "month:YYYY-MM" — the comparison the detector makes.
    window_key: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The latest evaluation's; ``insight_vocab.INSIGHT_SEVERITIES``.
    severity: Mapped[str] = mapped_column(String(10), nullable=False)
    #: Per kind (numbers, ids, names; no user free text).
    evidence: Mapped[dict] = mapped_column(JSONB, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    #: The last evaluation that confirmed it.
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Confirmations in this episode (not a dedup key).
    detection_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: ``insight_vocab.INSIGHT_RESOLVE_REASONS``; set iff ``resolved_at`` is.
    resolved_reason: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    dismissed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    dismissed_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: Snapshot at dismissal (full name, else the username — never an e-mail);
    #: still says who after the user is gone.
    dismissed_by_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class InsightDetectorState(Base):
    """The last evaluation of each detector for each project (W23a FAIL-11, migration 0243).

    Absence is not health: a detector that could not measure stores
    ``measured = False`` with a ``reason_code`` (an ``insight_vocab.NOT_MEASURED``
    key), and the list shows that sentence instead of "no insights".
    """

    __tablename__ = "insight_detector_states"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('perf_drift', 'flake_rising', 'coverage_drop', 'cost_budget')",
            name="ck_insight_detector_states_kind",
        ),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(20), primary_key=True)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    measured: Mapped[bool] = mapped_column(Boolean, nullable=False)
    #: A ``NOT_MEASURED`` key; NULL when measured (``perf_tests_flag_off`` for perf's half-measured case).
    reason_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    #: Subjects the detector could judge.
    subjects_measured: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    #: Subjects firing (before the ``MAX_SUBJECTS_PER_DETECTOR`` cap).
    firing: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))


class RunCadence(Base):
    """One expected run cadence: "a run of <suite | any> arrives by <time>" (W23a TRND-03, migration 0244).

    TestLookup's own EXPECTATION — nothing reads or writes CI; pausing it
    pauses the expectation and its alerts, nothing else. ``mode`` is
    ``weekly`` (``weekdays`` bitmask, bit i = ``run_cadence_vocab.WEEKDAYS[i]``,
    + ``expected_by``, the LOCAL wall-clock deadline) or ``cron`` (a
    normalised ``m h * * dow``); the CHECKs keep the two shapes exclusive.
    ``suite_key`` is the lower + trimmed suite (NULL = any run of the
    project); the two partial unique indexes allow one "any run" cadence and
    one cadence per suite per project, each with a ``sqlite_where`` twin.
    ``effective_from`` is when the CURRENT definition took effect;
    ``checked_through`` is the beat's cursor (the last decided window end).
    """

    __tablename__ = "run_cadences"
    __table_args__ = (
        CheckConstraint("mode IN ('weekly', 'cron')", name="ck_run_cadences_mode"),
        CheckConstraint(
            "(mode = 'weekly' AND weekdays BETWEEN 1 AND 127 AND expected_by IS NOT NULL AND cron IS NULL) "
            "OR (mode = 'cron' AND cron IS NOT NULL AND weekdays IS NULL AND expected_by IS NULL)",
            name="ck_run_cadences_mode_fields",
        ),
        CheckConstraint("grace_minutes BETWEEN 0 AND 720", name="ck_run_cadences_grace"),
        CheckConstraint(
            "(paused_until IS NULL) = (paused_reason IS NULL) AND (paused_until IS NULL) = (paused_at IS NULL)",
            name="ck_run_cadences_pause_fields",
        ),
        CheckConstraint("(suite_name IS NULL) = (suite_key IS NULL)", name="ck_run_cadences_suite_pair"),
        Index(
            "uq_run_cadences_project_any", "project_id",
            unique=True,
            postgresql_where=text("suite_key IS NULL"),
            sqlite_where=text("suite_key IS NULL"),
        ),
        Index(
            "uq_run_cadences_project_suite", "project_id", "suite_key",
            unique=True,
            postgresql_where=text("suite_key IS NOT NULL"),
            sqlite_where=text("suite_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    #: As typed (trimmed); NULL = any run of the project.
    suite_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    #: ``analytics_scope.suite_keys([suite_name])[0]`` (lower + trim); NULL iff ``suite_name`` is.
    suite_key: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    #: ``run_cadence_vocab.CADENCE_MODES``.
    mode: Mapped[str] = mapped_column(String(10), nullable=False)
    #: Weekly only: bitmask 1..127, bit i = ``WEEKDAYS[i]`` (Mon = bit 0).
    weekdays: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    #: Weekly only: the LOCAL wall-clock deadline (no tz), minute precision.
    expected_by: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    #: Cron only: normalised "m h * * dow" (single spaces).
    cron: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    grace_minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=60, server_default=text("60"))
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    checked_through: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_reason: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    paused_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    # Last: the attribute named ``timezone`` shadows ``datetime.timezone`` for
    # the rest of this class body. IANA name, validated with ``ZoneInfo``.
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)


class RunCadenceWindow(Base):
    """What the cadence beat DECIDED for one expected window (W23a TRND-03, migration 0244).

    The window of deadline *k* is ``(deadline[k-1] + grace, deadline[k] +
    grace]`` (UTC). ``outcome`` is ``met`` / ``missed`` / ``paused``
    (``run_cadence_vocab.WINDOW_OUTCOMES``); unique on ``(cadence_id,
    window_start)``, so a redelivered tick decides nothing twice and a later
    resume never rewrites history. ``project_id`` is denormalised for the
    status read.
    """

    __tablename__ = "run_cadence_windows"
    __table_args__ = (
        CheckConstraint("outcome IN ('met', 'missed', 'paused')", name="ck_run_cadence_windows_outcome"),
        CheckConstraint("window_end > window_start", name="ck_run_cadence_windows_range"),
        UniqueConstraint("cadence_id", "window_start", name="uq_run_cadence_windows_cadence_start"),
        Index("ix_run_cadence_windows_project_deadline", "project_id", "deadline"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cadence_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("run_cadences.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    #: Exclusive lower bound (UTC).
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Inclusive upper bound = deadline + grace (UTC).
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: The expected-by instant, grace excluded (UTC).
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome: Mapped[str] = mapped_column(String(10), nullable=False)
    #: Matching runs in the window.
    run_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    #: The earliest matching run's ``created_at``.
    first_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class NotificationPreference(Base):
    """Per-user, per-channel notification configuration."""
    __tablename__ = "notification_preferences"
    __table_args__ = (
        UniqueConstraint("user_id", "project_id", "channel", name="uq_notif_pref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # NULL project_id = applies to all projects
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    channel: Mapped[NotificationChannel] = mapped_column(String(20), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # JSONB list of NotificationEventType values the user subscribed to.
    # Type promoted from JSON → JSONB in migration 0083 for consistency
    # with ``WebhookSubscription.events`` and so future "list users
    # subscribed to event X" queries can use a GIN index.
    events: Mapped[list] = mapped_column(JSONB, default=list)
    # Alert only when pass_rate falls below this percentage
    failure_rate_threshold: Mapped[Optional[float]] = mapped_column(Float, default=80.0)
    # Channel-specific overrides (if None, falls back to global settings)
    email_override: Mapped[Optional[str]] = mapped_column(String(255))
    # Sealed at rest (``enc:v1:<Fernet token>``, migration 0270): read and
    # write them through ``services/notification_webhook_secret.py``.
    slack_webhook_url: Mapped[Optional[str]] = mapped_column(Text)
    teams_webhook_url: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class NotificationTestState(Base):
    """Per-(project, test_fingerprint) rolling state for transition-based
    notifications (PMF US-7.1).

    The transition engine (``services/notification_transitions.py``) updates
    one row per logical test at run finalization and emits a notification
    only when the tracked state CHANGES (pass→confirmed-failing,
    failing→recovered, entered the known-flaky set). ``last_run_id`` is the
    idempotency anchor: re-finalizing the same run skips rows already
    stamped with that run, so transitions never double-fire (per-(entity,
    run) idempotency convention).
    """
    __tablename__ = "notification_test_states"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "test_fingerprint",
            name="uq_notif_test_state_project_fp",
        ),
        # Fingerprint lookups always carry project scope (test_fingerprint
        # has no project salt); the unique constraint above backs those.
        # This index serves "all tracked states for a project" sweeps.
        Index("ix_notif_test_states_project", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    # Confirmed state of the machine: "passing" | "failing". A test flips to
    # "failing" only after consecutive_failures reaches the project threshold.
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="passing")
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The state we last actually notified about (post policy filtering).
    last_notified_state: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # Whether the fingerprint was in the known-flaky set (quarantine ∪
    # flaky-coach cache) the last time it was evaluated. False→True emits
    # test.newly_flaky; seeded silently when the row is first created so a
    # long-flaky backlog doesn't flood on the first evaluated run.
    is_known_flaky: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Idempotency anchor — the run that last advanced this row.
    last_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class NotificationTransitionPolicy(Base):
    """Per-project policy for transition-based notifications (PMF US-7.1).

    One row per project. Semantics of a MISSING row = the new-project
    default: transitions ON, per-run spam OFF. Migration 0103 backfills an
    explicit row (transitions OFF, per-run ON) for every project existing
    at upgrade time so EXISTING projects keep their current behaviour with
    no surprise change; projects created afterwards get the new defaults.
    """
    __tablename__ = "notification_transition_policies"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    # Master switch for the transition engine on this project.
    transitions_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Legacy per-run events (run_failed / run_passed / high_failure_rate).
    # False = "spam mode off": the run-completion fan-out is suppressed for
    # this project and only transition events notify.
    per_run_events_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # JSONB list of transition NotificationEventType values enabled for this
    # project (subset of the five test.* events).
    enabled_events: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # N consecutive FAILED/BROKEN results before test.newly_failing fires.
    consecutive_failure_threshold: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class TeamNotificationChannel(Base):
    """Per-(project, team) notification target for ownership-routed
    transition notifications (PMF US-7.3).

    Teams exist only as free-text ``team_name`` strings on
    ``service_ownership_rules`` rows — many rules can share one team, so
    the channel lives in its own table keyed by (project, team_name)
    instead of being duplicated per rule. A transition event whose test
    resolves (via the ownership rules) to a team with an active row here
    is delivered directly to that team's channel; everything else falls
    back to the project's default notification preferences.
    """
    __tablename__ = "team_notification_channels"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "team_name",
            name="uq_team_notif_channel_project_team",
        ),
        Index("ix_team_notif_channels_project", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    # Matches ServiceOwnershipRule.team_name (free text, case-sensitive).
    team_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # NotificationChannel value: email | slack | teams.
    channel_type: Mapped[str] = mapped_column(String(20), nullable=False)
    # Channel target: webhook URL (slack/teams) or an email address.
    target: Mapped[str] = mapped_column(String(2000), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class AgentInvestigation(Base):
    """One Investigator run against a test run (shadow mode).

    Persists the full InvestigationDetail wire shape served by
    ``GET /api/v1/investigations/{id}``: lifecycle status, mode, trigger,
    budget + spend JSONB, the per-hypothesis results (written incrementally
    as hypothesis nodes complete — the UI polls), the synthesis verdict, the
    prompt-version snapshot, and the cooperative-cancel flag.

    One ACTIVE investigation per run is enforced by the partial unique index
    ``uq_agent_investigations_one_active_per_run`` (migration 0108) over
    ``ACTIVE_STATUSES`` — the API's 409 is backed by a real constraint.
    """
    __tablename__ = "agent_investigations"
    __table_args__ = (
        Index("ix_agent_investigations_project_created", "project_id", "created_at"),
        Index("ix_agent_investigations_run", "run_id"),
        Index(
            "uq_agent_investigations_active_run_scope",
            "run_id",
            unique=True,
            postgresql_where=text(
                "scope_type = 'run' AND status IN ('queued', 'running', 'synthesizing')"
            ),
        ),
        Index(
            "uq_agent_investigations_active_failure_cluster",
            "parent_pipeline_run_id",
            "failure_cluster_id",
            unique=True,
            postgresql_where=text(
                "scope_type = 'failure_cluster' "
                "AND status IN ('queued', 'running', 'synthesizing')"
            ),
        ),
        Index(
            "ux_agent_investigations_spawn_key",
            "spawn_key",
            unique=True,
            postgresql_where=text("spawn_key IS NOT NULL"),
        ),
        CheckConstraint(
            "scope_type IN ('run', 'failure_cluster')",
            name="ck_agent_investigation_scope_type",
        ),
        CheckConstraint(
            "spawn_depth >= 0 AND spawn_depth <= 8",
            name="ck_agent_investigation_spawn_depth",
        ),
        CheckConstraint(
            "cluster_scope_sha256 IS NULL "
            "OR cluster_scope_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_agent_investigation_cluster_scope_sha256",
        ),
        CheckConstraint(
            "spawn_key IS NULL OR spawn_key ~ '^[0-9a-f]{64}$'",
            name="ck_agent_investigation_spawn_key_sha256",
        ),
        CheckConstraint(
            "jsonb_typeof(cluster_member_test_ids) = 'array'",
            name="ck_agent_investigation_cluster_members_array",
        ),
        CheckConstraint(
            "(scope_type = 'run' AND failure_cluster_id IS NULL "
            "AND cluster_scope_sha256 IS NULL AND parent_pipeline_run_id IS NULL "
            "AND parent_task_id IS NULL AND spawn_lineage_id IS NULL "
            "AND spawn_key IS NULL AND spawn_depth = 0 "
            "AND jsonb_array_length(cluster_member_test_ids) = 0) "
            "OR (scope_type = 'failure_cluster' AND failure_cluster_id IS NOT NULL "
            "AND cluster_scope_sha256 IS NOT NULL AND parent_pipeline_run_id IS NOT NULL "
            "AND parent_task_id IS NOT NULL AND length(parent_task_id) > 0 "
            "AND spawn_lineage_id IS NOT NULL AND spawn_key IS NOT NULL "
            "AND spawn_depth >= 1 AND jsonb_array_length(cluster_member_test_ids) > 0)",
            name="ck_agent_investigation_scope_consistency",
        ),
    )

    # Keep in sync with _ACTIVE_STATUSES_SQL in migration 0108.
    ACTIVE_STATUSES = ("queued", "running", "synthesizing")

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    scope_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default="run", server_default="run"
    )
    failure_cluster_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("failure_clusters.id", ondelete="CASCADE"), nullable=True
    )
    cluster_scope_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    cluster_member_test_ids: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    parent_pipeline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="CASCADE"), nullable=True
    )
    parent_task_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    spawn_lineage_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    spawn_depth: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    spawn_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    selection_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # queued | running | synthesizing | completed | cancelled | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    # shadow | suggest | act (act reserved — no actions taken this slice)
    mode: Mapped[str] = mapped_column(String(10), nullable=False, default="shadow")
    # manual | auto:newly_failing | auto:gate_no_go
    triggered_by: Mapped[str] = mapped_column(String(40), nullable=False, default="manual")
    # Authenticated user who manually requested the investigation. Automatic
    # triggers and historical rows keep NULL; review separation-of-duties uses
    # this durable value after the request context is gone.
    requested_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # {"max_llm_calls": int, "max_tokens": int, "max_seconds": int}
    budget: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # {"llm_calls": int, "tokens": int, "cost_usd": float, "seconds": float}
    spend: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # List of hypothesis dicts in the pinned wire shape (id/title/status/
    # confidence/confidence_basis/summary/evidence/started_at/completed_at).
    hypotheses: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # {"primary_cause", "narrative", "confidence", "recommended_actions"}
    verdict: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    prompt_versions: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # {"provider": str, "model": str} when an LLM was engaged; NULL offline.
    model_info: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # Cooperative cancel: the cancel endpoint sets the flag; nodes check it
    # between stages and the runner finalizes status="cancelled".
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cancelled_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class AgentChildDispatchOutbox(Base):
    """Durable dispatch record for a planner-spawned Investigator child."""

    __tablename__ = "agent_child_dispatch_outbox"
    __table_args__ = (
        Index(
            "ix_agent_child_dispatch_status_next_attempt",
            "status",
            "next_attempt_at",
        ),
        CheckConstraint(
            "spawn_key ~ '^[0-9a-f]{64}$'",
            name="ck_agent_child_outbox_spawn_key_sha256",
        ),
        CheckConstraint(
            "attempts >= 0",
            name="ck_agent_child_outbox_attempts_nonnegative",
        ),
        CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'failed')",
            name="ck_agent_child_outbox_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    spawn_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    investigation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_investigations.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    parent_pipeline_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        onupdate=func.now(),
        server_default=func.now(),
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class AgentRun(Base):
    """Agent activity ledger: one row per agent
    execution — what ran, why, what it proposed, what it actually did
    (always nothing in shadow/suggest), and what it cost.

    Written on every investigation completion/cancel/failure; mirrored as a
    durable event to the Mongo pipeline event log; snapshotted into release
    compliance packs (``agent_activity.json``).
    """
    __tablename__ = "agent_runs"
    __table_args__ = (
        Index("ix_agent_runs_project_agent_created", "project_id", "agent_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[str] = mapped_column(String(50), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    mode: Mapped[str] = mapped_column(String(10), nullable=False, default="shadow")
    trigger: Mapped[str] = mapped_column(String(40), nullable=False, default="manual")
    # completed | cancelled | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    actions_proposed: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    actions_taken: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prompt_registry_digest: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Optional deep-link into the detail surface (e.g. /investigations/<id>).
    details_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FixAttempt(Base):
    """One (fixer run, candidate test, attempt) of the Fixer.

    The Fixer selects flaky/quarantined tests, generates a test-code-only
    candidate fix, validates it by rerunning the test in a sandbox, and — in
    suggest mode only — opens a DRAFT PR. This row is the progress surface
    the UI polls (``GET .../fixer/attempts``) and the per-stage audit trail.

    ``status`` walks the pinned lifecycle: ``selected`` → ``diagnosing`` →
    ``generating`` → ``validating`` → one terminal of ``validated`` (all
    reruns passed; shadow mode, or suggest with no PR opened),
    ``rejected_globs`` (the diff touched a non-test file — rejected BEFORE
    any execution), ``failed_validation`` (the fix did not validate),
    ``pr_opened`` (validated + a draft PR was created), ``error`` (infra
    trouble — no runner, docker unavailable, generation offline — or the
    runner could not run the patch: a ``workflow_dispatch`` rerun is of the
    unpatched branch, and its ``reason`` starts "baseline only"), or
    ``skipped_budget`` (a budget cap or the kill switch stopped it).

    Invariant: a PR is opened ONLY from ``validated`` in suggest mode.
    ``error`` and ``failed_validation`` NEVER produce a ``pr_url``.
    """
    __tablename__ = "fix_attempts"
    __table_args__ = (
        Index("ix_fix_attempts_project_created", "project_id", "created_at"),
        Index("ix_fix_attempts_fixer_run", "fixer_run_id"),
    )

    # Terminal statuses (never advance further). Kept in sync with the router
    # contract and the pipeline. ``validated`` is terminal in shadow mode and
    # the pre-PR state in suggest mode.
    TERMINAL_STATUSES = (
        "validated", "rejected_globs", "failed_validation",
        "pr_opened", "error", "skipped_budget",
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    # Correlation id grouping every attempt in one fixer run (not a FK — a
    # fixer run's standalone record is its agent_runs ledger row).
    fixer_run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    test_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="selected")
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    patch_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Full unified diff (test-code-only). NULL when nothing was generated.
    patch: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    validation_reruns: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    validation_passed: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    runner_type: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    runner_log_digest: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    # True when the policy opened container egress (default is --network=none).
    egress_opened: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pr_url: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    pr_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # open | merged | closed — maintained by the outcome poller beat.
    pr_state: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    ledger_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentPipelineRun(Base):
    """Tracks a single execution of the multi-agent pipeline for a test run."""
    __tablename__ = "agent_pipeline_runs"
    __table_args__ = (
        Index("ix_agent_pipeline_runs_created_at", "created_at"),  # 0264 cohort horizon
        Index("ix_pipeline_runs_test_run", "test_run_id"),
        Index("ix_pipeline_runs_status", "status"),
        CheckConstraint(
            "spawn_depth >= 0 AND spawn_depth <= 8",
            name="ck_agent_pipeline_spawn_depth",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'retry_wait', 'completed', 'passed', 'failed')",
            name="ck_agent_pipeline_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    # The authenticated user who caused this pipeline identity to be created.
    # Automatic/outbox runs remain NULL. Review settlement uses this durable
    # attribution for the mode=act separation-of-duties check.
    requested_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    parent_pipeline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="SET NULL"), nullable=True
    )
    parent_task_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    spawn_depth: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    workflow_type: Mapped[str] = mapped_column(String(20), default="offline")  # offline | live | deep
    # Closed vocabulary (migration 0173, CHECK ck_agent_pipeline_status):
    # pending | running | retry_wait | completed | passed | failed.
    # Written ONLY through app/services/workflow_run_state.py. ``partial`` is
    # gone: a finished run with failed/skipped stages is ``completed`` with
    # execution_metadata.stage_quality == "degraded".
    status: Mapped[str] = mapped_column(String(20), default=PipelineRunStatus.PENDING.value)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Retry / lease / review columns (migration 0173). E7.1 adds them; E7.2
    # (retry), E7.3 (lease + fencing) and E7.5 (review -> passed) fill them.
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default="5")
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_owner: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    fencing_token: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    review_policy: Mapped[str] = mapped_column(
        String(40), nullable=False, default="human_required", server_default="human_required"
    )
    # E7.4: set when a manual retry could not resume this run's id (its frozen
    # config no longer matches the live one) and started a fresh run instead.
    # Points at the run being replaced, so a lineage is followable.
    rerun_of: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="SET NULL"), nullable=True
    )
    # Pipeline-level provenance (added in migration 0017)
    execution_metadata: Mapped[Optional[dict]] = mapped_column(JSON)    # {tools_used, schema_version, fallback_used, run_budget, budget_spend}
    provenance_metadata: Mapped[Optional[dict]] = mapped_column(JSON)   # {generated_by, tools_used_count, generated_at}

    # Relationships
    stages: Mapped[list["AgentStageResult"]] = relationship("AgentStageResult", back_populates="pipeline_run", cascade="all, delete-orphan")


class PipelineEventOutbox(Base):
    """Project-scoped event intent awaiting idempotent Mongo materialization."""

    __tablename__ = "pipeline_event_outbox"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'sending', 'delivered', 'failed')", name="ck_pipeline_event_outbox_status"),
        CheckConstraint("attempts >= 0", name="ck_pipeline_event_outbox_attempts"),
        Index("ix_pipeline_event_outbox_schedule", "status", "next_attempt_at", "created_at"),
        Index("ix_pipeline_event_outbox_lease", "status", "lease_expires_at"),
        Index("ix_pipeline_event_outbox_delivered", "status", "delivered_at"),
        Index("ix_pipeline_event_outbox_project", "project_id", "status"),
        Index("ix_pipeline_event_outbox_pipeline", "pipeline_id"),
        Index("ix_pipeline_event_outbox_timeline", "pipeline_run_id", "created_at"),
        Index("ix_pipeline_event_outbox_run", "test_run_id"),
        Index("ix_pipeline_event_outbox_test_case", "test_case_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    pipeline_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("agent_pipeline_runs.id", ondelete="CASCADE"))
    test_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"))
    test_case_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_cases.id", ondelete="CASCADE"))
    pipeline_run_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    status: Mapped[str] = mapped_column(String(12), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[Optional[str]] = mapped_column(String(48))
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class AgentStageResult(Base):
    """Per-stage result for an AgentPipelineRun."""
    __tablename__ = "agent_stage_results"
    __table_args__ = (
        # pipeline_run_id index created in migration 0004 (ix_stage_results_pipeline);
        # declared here so the model reflects the real schema.
        Index("ix_stage_results_pipeline", "pipeline_run_id"),
        # (stage_name, status) backs agent_cost_service.check_alerts' 24h
        # repeated-failure count — migration 0090.
        Index("ix_agent_stage_results_stage_status", "stage_name", "status"),
        Index(
            "ux_agent_stage_pipeline_task_key",
            "pipeline_run_id",
            "task_key",
            unique=True,
            postgresql_where=text("task_key IS NOT NULL"),
        ),
        Index(
            "ux_agent_stage_pipeline_idempotency",
            "pipeline_run_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        CheckConstraint("attempt >= 1", name="ck_agent_stage_attempt_positive"),
        CheckConstraint(
            "idempotency_key IS NULL OR idempotency_key ~ '^[0-9a-f]{64}$'",
            name="ck_agent_stage_idempotency_sha256",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    pipeline_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_pipeline_runs.id", ondelete="CASCADE"), nullable=False)
    task_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    capability_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    parent_task_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    failure_cluster_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("failure_clusters.id", ondelete="SET NULL"), nullable=True
    )
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    selected: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    required: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    dependencies: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    allocated_budget: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    stop_reason: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    stage_name: Mapped[str] = mapped_column(String(50), nullable=False)  # ingestion|anomaly|analysis|summary|triage
    status: Mapped[str] = mapped_column(String(20), default="pending")   # pending|running|completed|failed|skipped
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    result_data: Mapped[Optional[dict]] = mapped_column(JSON)
    error: Mapped[Optional[str]] = mapped_column(Text)
    # Stage-level skip context (added in migration 0017)
    skipped_reason: Mapped[Optional[str]] = mapped_column(Text)          # human-readable reason for skip
    execution_path: Mapped[Optional[str]] = mapped_column(String(50))    # ExecutionPath enum value
    fallback_used: Mapped[Optional[bool]] = mapped_column(Boolean)       # true when deterministic fallback ran
    # Stage-level checkpoint for pipeline resume (added in migration 0039)
    checkpoint_data: Mapped[Optional[dict]] = mapped_column(JSON)        # serialized stage output for resume
    # Phase 6: Agent observability & cost control (migration 0043)
    input_tokens: Mapped[Optional[int]] = mapped_column(Integer)
    output_tokens: Mapped[Optional[int]] = mapped_column(Integer)
    total_tokens: Mapped[Optional[int]] = mapped_column(Integer)
    llm_calls_count: Mapped[Optional[int]] = mapped_column(Integer)
    cost_usd: Mapped[Optional[float]] = mapped_column(Float)
    error_category: Mapped[Optional[str]] = mapped_column(String(30))    # transient | permanent | provider_error | token_limit | timeout
    confidence_score: Mapped[Optional[int]] = mapped_column(Integer)     # 0-100
    evidence_count: Mapped[Optional[int]] = mapped_column(Integer)       # number of evidence items produced
    route_rationale: Mapped[Optional[str]] = mapped_column(Text)         # why this stage was selected/skipped
    # Migration 0061: structured decision trail — ordered list of
    # {at, decision_point, chosen, rationale, context} records produced by
    # BaseAgent.log_decision(). This is the authoritative per-stage record
    # of *why* the agent chose each branch, used by the traceability UI.
    decision_log: Mapped[Optional[list]] = mapped_column(JSON)
    fallback_reason: Mapped[Optional[str]] = mapped_column(String(200))  # short reason when fallback_used=True
    analysis_mode: Mapped[Optional[str]] = mapped_column(String(20))     # llm|ml|rules|auto — engine actually used

    # Relationships
    pipeline_run: Mapped["AgentPipelineRun"] = relationship("AgentPipelineRun", back_populates="stages")


class ChatSession(Base):
    """A conversation session between a user and the Conversation Agent."""
    __tablename__ = "chat_sessions"
    __table_args__ = (
        Index("ix_chat_sessions_user", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True)
    # Optional immutable-report anchor used by report-grounded chat sessions.
    active_test_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True, index=True)
    active_report_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    active_report_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    title: Mapped[Optional[str]] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    # Relationships
    messages: Mapped[list["ChatMessage"]] = relationship("ChatMessage", back_populates="session", cascade="all, delete-orphan")


class ChatMessage(Base):
    """A single message in a ChatSession."""
    __tablename__ = "chat_messages"
    __table_args__ = (
        Index("ix_chat_messages_session", "session_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)  # user | assistant
    content: Mapped[str] = mapped_column(Text, nullable=False)
    sources: Mapped[Optional[list]] = mapped_column(JSON)  # [{type, id, label}]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    session: Mapped["ChatSession"] = relationship("ChatSession", back_populates="messages")


class FeedbackRating(str, PyEnum):
    CORRECT = "correct"
    INCORRECT = "incorrect"
    PARTIALLY_CORRECT = "partially_correct"


class AIFeedback(Base):
    """
    Human feedback on AI triage results — the primary training signal.

    Sources:
      - manual: engineer rates analysis card in the UI (explicit)
      - jira_resolved: Jira ticket created by AI was resolved (implicit positive)
      - jira_invalid: Jira ticket closed as invalid/won't-fix (implicit negative)
      - category_correction: engineer changed the failure_category in the UI
    """
    __tablename__ = "ai_feedback"
    __table_args__ = (
        CheckConstraint(
            "eval_manifest_checksum IS NULL OR eval_manifest_checksum ~ '^[0-9a-f]{64}$'",
            name="ck_ai_feedback_eval_manifest_checksum",
        ),
        Index("ix_ai_feedback_analysis", "analysis_id"),
        Index("ix_ai_feedback_created", "created_at"),
        Index("ix_ai_feedback_rating", "rating"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    analysis_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_analysis.id", ondelete="CASCADE"), nullable=False)
    test_case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_cases.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    rating: Mapped[FeedbackRating] = mapped_column(String(25), nullable=False)
    corrected_category: Mapped[Optional[FailureCategory]] = mapped_column(String(30), nullable=True)
    corrected_root_cause: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # "manual" | "jira_resolved" | "jira_invalid" | "category_correction"
    source: Mapped[str] = mapped_column(String(50), default="manual")
    # Whether this record has been exported into a training batch
    exported: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # Eval manifest that produced the AI analysis this label grades. NULL is
    # retained for legacy/direct-analysis rows and is excluded from release
    # gates rather than guessed (architecture E9.10).
    eval_manifest_checksum: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class DecisionReportFeedback(Base):
    """Structured human feedback bound to one immutable DecisionReport version."""
    __tablename__ = "decision_report_feedback"
    __table_args__ = (
        Index("ix_decision_report_feedback_report", "project_id", "test_run_id", "report_id", "report_version"),
        Index("ix_decision_report_feedback_created", "created_at"),
        UniqueConstraint("user_id", "idempotency_key", name="uq_decision_report_feedback_user_idempotency"),
        CheckConstraint("report_version >= 1", name="ck_decision_report_feedback_report_version_positive"),
        CheckConstraint("feedback_kind IN ('utility', 'claim_correction')", name="ck_decision_report_feedback_kind"),
        CheckConstraint("utility_rating IS NULL OR utility_rating IN ('useful', 'partially_useful', 'not_useful')", name="ck_decision_report_feedback_utility_rating"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    report_id: Mapped[str] = mapped_column(String(64), nullable=False)
    report_version: Mapped[int] = mapped_column(Integer, nullable=False)
    report_evidence_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    feedback_kind: Mapped[str] = mapped_column(String(30), nullable=False)  # utility | claim_correction
    utility_rating: Mapped[Optional[str]] = mapped_column(String(25), nullable=True)
    claim_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    claim_kind: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    correction_type: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    corrected_value: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    evidence_refs: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
class ModelVersion(Base):
    """
    Registry of fine-tuned model versions per training track.

    Tracks the full lifecycle: training → evaluation → active/retired.
    The model_registry service uses this table + Redis for hot-swap lookups.
    """
    __tablename__ = "model_versions"
    __table_args__ = (
        Index("ix_model_versions_track_status", "track", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Track: "classifier" | "reasoning" | "embedding"
    track: Mapped[str] = mapped_column(String(30), nullable=False)
    # Human-readable model name (e.g. "qwen2.5:7b-testlookup-v3", "ft:gpt-4o-mini:testlookup-2025-07")
    model_name: Mapped[str] = mapped_column(String(200), nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    # Status: "training" | "evaluating" | "active" | "retired" | "failed"
    status: Mapped[str] = mapped_column(String(20), default="training")
    # Training metadata
    training_examples: Mapped[int] = mapped_column(Integer, default=0)
    holdout_examples: Mapped[int] = mapped_column(Integer, default=0)
    # Evaluation metrics
    eval_accuracy: Mapped[Optional[float]] = mapped_column(Float)
    baseline_accuracy: Mapped[Optional[float]] = mapped_column(Float)
    eval_details: Mapped[Optional[dict]] = mapped_column(JSON)
    # Provider-specific job ID (OpenAI fine-tuning job ID, Ollama model tag, etc.)
    provider_job_id: Mapped[Optional[str]] = mapped_column(String(200))
    # Path to JSONL training file in MinIO
    training_file_path: Mapped[Optional[str]] = mapped_column(String(1000))
    promoted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    retired_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class FailureCluster(Base):
    """Semantic cluster of failures grouped by root-cause similarity."""
    __tablename__ = "failure_clusters"
    __table_args__ = (
        Index("ix_failure_clusters_run", "test_run_id"),
        UniqueConstraint(
            "pipeline_run_id",
            "cluster_id",
            name="uq_failure_clusters_pipeline_cluster",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    pipeline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("agent_pipeline_runs.id", ondelete="SET NULL"), nullable=True)
    cluster_id: Mapped[str] = mapped_column(String(20), nullable=False)           # e.g. "cl_001"
    label: Mapped[str] = mapped_column(String(500), nullable=False)               # short human-readable label
    representative_error: Mapped[Optional[str]] = mapped_column(Text)
    member_test_ids: Mapped[list] = mapped_column(JSON, default=list)             # list[str] UUIDs
    size: Mapped[int] = mapped_column(Integer, default=1)
    cohesion_score: Mapped[Optional[float]] = mapped_column(Float)
    regression_classification: Mapped[Optional[str]] = mapped_column(String(50))  # added in migration 0018
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RunCommitRange(Base):
    """Commit range associated with a run — Epic 8 US-8.1 (migration 0110).

    One row per run (``run_id`` UNIQUE, idempotent per run). Records the
    commits landed since the run's last-green baseline. ``source``:
    ``connector`` (fetched from the GitHub integration), ``supplied``
    (caller pushed the list on ingest — air-gapped path, no VCS call;
    supplied always wins over connector), or ``unavailable`` (neither
    path yielded data — honest empty state). ``commits`` is a bounded
    list of ``{sha, author, message, files, committed_at}`` ordered
    oldest→newest. Suspect ranking (US-8.2) reads this table.

    ``base_source`` (migration 0116) records HOW ``base_commit`` was
    anchored — a strong anchor and a weak one must never look alike:

      - ``supplied``           — the caller pushed the base ref itself.
      - ``green_baseline``     — last fully-green prior run (strongest).
      - ``last_completed_run`` — most recent completed prior run, regardless
        of pass/fail. WEAKER: "landed since" is then only true relative to
        that run, not relative to a known-good state.
      - ``unavailable``        — no base could be determined.
    """
    __tablename__ = "run_commit_ranges"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_run_commit_ranges_run"),
        # (project_id, resolved_at) covers both the project-only lookups the
        # old single-column index served (leftmost prefix) and the
        # TIA-readiness scan, which windows by resolved_at within a project.
        Index("ix_run_commit_ranges_project_resolved", "project_id", "resolved_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    base_commit: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    head_commit: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    base_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False, server_default="unavailable")
    # supplied | green_baseline | last_completed_run | unavailable
    base_source: Mapped[str] = mapped_column(
        String(30), nullable=False, default="unavailable", server_default="unavailable",
    )
    commits: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    resolved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DeepFinding(Base):
    """Deep investigation result per failure cluster.

    Writers (AI-F4): the deep pipeline persists one row per
    (test_run_id, cluster_id) via ``agents/deep_persistence.py``
    (``log_evidence.origin == "pipeline"``); the demo seed scripts tag
    theirs ``origin == "seed"``. ``causal_chain`` / ``affected_services`` /
    ``contract_violations`` are only populated by seeds today. The
    ``contract_validation`` and ``log_intelligence`` stages DO run in the
    deep graph and produce findings, but nothing folds their output into
    these columns — so they stay None rather than carrying a value this
    table would imply came from the cluster synthesis.
    """
    __tablename__ = "deep_findings"
    __table_args__ = (
        Index("ix_deep_findings_run", "test_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    cluster_id: Mapped[str] = mapped_column(String(20), nullable=False)
    root_cause: Mapped[Optional[str]] = mapped_column(Text)
    failure_category: Mapped[Optional[FailureCategory]] = mapped_column(String(30))
    confidence_score: Mapped[Optional[int]] = mapped_column(Integer)
    causal_chain: Mapped[Optional[list]] = mapped_column(JSON)                    # list[{step, service, finding}]
    evidence: Mapped[Optional[list]] = mapped_column(JSON)                        # list[{source, excerpt}]
    affected_services: Mapped[Optional[list]] = mapped_column(JSON)               # list[str]
    contract_violations: Mapped[Optional[list]] = mapped_column(JSON)             # list[contract-violation dicts]
    log_evidence: Mapped[Optional[dict]] = mapped_column(JSON)
    recommended_actions: Mapped[Optional[list]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReleaseDecision(Base):
    """Release gate decision produced by ReleaseRiskAgent."""
    __tablename__ = "release_decisions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False, unique=True)
    pipeline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    recommendation: Mapped[str] = mapped_column(String(20), nullable=False)       # GO | NO_GO | CONDITIONAL_GO
    risk_score: Mapped[int] = mapped_column(Integer, nullable=False, default=50)  # 0-100
    blocking_issues: Mapped[Optional[list]] = mapped_column(JSON)
    conditions_for_go: Mapped[Optional[list]] = mapped_column(JSON)
    reasoning: Mapped[Optional[str]] = mapped_column(Text)
    # 7-dimension deterministic scores (added in migration 0015)
    dimension_scores: Mapped[Optional[dict]] = mapped_column(JSON)
    composite_risk: Mapped[Optional[float]] = mapped_column(Float)
    score_model_version: Mapped[Optional[int]] = mapped_column(Integer)           # added in migration 0018
    human_override: Mapped[Optional[str]] = mapped_column(Text)                   # QA lead override reason
    overridden_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Release Council (migration 0021)
    input_snapshot: Mapped[Optional[dict]] = mapped_column(JSON)                 # deterministic context assembly snapshot
    override_audit: Mapped[Optional[list]] = mapped_column(JSON)                 # [{timestamp, actor_id, actor_name, before, after, reason}]
    original_recommendation: Mapped[Optional[str]] = mapped_column(String(20))   # AI recommendation before override
    original_risk_score: Mapped[Optional[int]] = mapped_column(Integer)          # risk_score before override
    # Policy-based release gates (ENT-02, migration 0032)
    policy_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("release_gate_policies.id", ondelete="SET NULL"), nullable=True)
    policy_evaluation: Mapped[Optional[dict]] = mapped_column(JSON)              # full evaluation result
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class NotificationLog(Base):
    """Audit trail for every dispatched notification."""
    __tablename__ = "notification_logs"
    __table_args__ = (
        Index("ix_notif_log_user_created", "user_id", "created_at"),
        Index("ix_notif_log_project", "project_id"),
        Index(
            "uq_notification_log_delivery_key",
            "delivery_key",
            unique=True,
        ),
        Index(
            "ix_notification_log_delivery_due",
            "status",
            "next_delivery_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True)
    run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    preference_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("notification_preferences.id", ondelete="SET NULL"), nullable=True
    )
    delivery_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    delivery_metadata: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    delivery_attempts: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, server_default="0"
    )
    delivery_token: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    delivery_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    delivery_lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_delivery_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | sent | failed | skipped
    error_detail: Mapped[Optional[str]] = mapped_column(Text)
    # Ownership routing audit (PMF US-7.3): which team channel this delivery
    # was routed to, or the reason it fell back to the default channels
    # (unowned | no_team_channel | mixed_ownership | routing_error |
    # delivery_failed). NULL for pre-routing rows and non-transition events.
    routed_team: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    routing_fallback: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ── Test Case Management ──────────────────────────────────────────────────────

class ManagedTestCase(Base):
    """Manually authored or AI-generated test case with full lifecycle management."""
    __tablename__ = "managed_test_cases"
    __table_args__ = (
        Index("ix_mtc_project_status", "project_id", "status"),
        Index("ix_mtc_project_fingerprint", "project_id", "test_fingerprint"),
        Index("ix_mtc_project_last_executed", "project_id", "last_executed_at"),
        Index("ix_mtc_author", "author_id"),
        # "Test cases assigned to me" across projects (/activity/mine part C,
        # beside ix_mtc_author); most cases are unassigned (migration 0238).
        Index("ix_mtc_assignee", "assignee_id", postgresql_where=text("assignee_id IS NOT NULL")),
        Index("ix_mtc_fingerprint", "test_fingerprint"),
        Index("ix_mtc_dup_fingerprint", "dup_fingerprint"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)

    # Core content
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    objective: Mapped[Optional[str]] = mapped_column(Text)          # What this test verifies
    preconditions: Mapped[Optional[str]] = mapped_column(Text)
    steps: Mapped[Optional[list]] = mapped_column(JSON)             # [{step_number, action, expected_result}]
    expected_result: Mapped[Optional[str]] = mapped_column(Text)
    test_data: Mapped[Optional[str]] = mapped_column(Text)          # Required test data / fixtures

    # Classification
    test_type: Mapped[str] = mapped_column(String(50), default="functional")  # unit|integration|e2e|performance|security|smoke|regression|functional
    priority: Mapped[str] = mapped_column(String(20), default="medium")       # critical|high|medium|low
    severity: Mapped[str] = mapped_column(String(20), default="major")        # blocker|critical|major|minor|trivial
    feature_area: Mapped[Optional[str]] = mapped_column(String(500))
    suite_name: Mapped[Optional[str]] = mapped_column(String(500))            # Legacy free-text suite label; superseded by test_suite_id when set.
    # Migration 0087 — structured anchor to the canonical suite entity.
    # Nullable so historical rows + create-without-suite paths keep working;
    # SET NULL on delete so a suite drop doesn't cascade authored cases away.
    test_suite_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_suites.id", ondelete="SET NULL"), nullable=True
    )
    tags: Mapped[Optional[list]] = mapped_column(JSON)              # list[str]
    # Optional authored parameter definitions. Values are masked at the rich
    # detail boundary when the author marks them sensitive.
    parameters: Mapped[Optional[list]] = mapped_column(JSON)

    # Lifecycle state machine
    # draft → review_requested → under_review → approved → active → deprecated
    # under_review → rejected → draft
    status: Mapped[str] = mapped_column(
        String(30), default=TestCaseLifecycleState.DRAFT.value, index=True
    )
    version: Mapped[int] = mapped_column(Integer, default=1)
    lifecycle_state_changed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    approved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    approved_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    needs_update_reason: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    deprecation_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    deprecated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deprecated_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    archived_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    archived_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # W28 TCM-01 "edited after approval" (migration 0222): the version saved by a
    # steps / expected-result / preconditions edit while the project required
    # review and the case was approved or active. NULL = not edited since its
    # approval. Cleared by the lifecycle on an approval or when the case leaves
    # Approved / Active; never set while review is off.
    edited_since_approval_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Attribution
    author_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    assignee_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewer_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    # Automation linkage
    is_automated: Mapped[bool] = mapped_column(Boolean, default=False)
    automation_status: Mapped[str] = mapped_column(String(30), default="not_automated")  # not_automated|in_progress|automated|broken
    test_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))  # Links to executed TestCase

    # Duplicate detection (Phase 4, migration 0094). Normalised content hash
    # used as the Tier-0 exact-match blocking key; nullable + indexed
    # (ix_mtc_dup_fingerprint). Populated lazily by the detector — no backfill.
    dup_fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # AI metadata
    ai_generated: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_generation_prompt: Mapped[Optional[str]] = mapped_column(Text)
    ai_quality_score: Mapped[Optional[int]] = mapped_column(Integer)    # 0-100
    ai_review_notes: Mapped[Optional[dict]] = mapped_column(JSON)       # {issues, suggestions, score}

    # Execution tracking
    estimated_duration_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    last_executed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_execution_status: Mapped[Optional[str]] = mapped_column(String(20))  # PASSED|FAILED|BLOCKED

    # RAG lineage (RAG-11 / RAG-12)
    generation_batch_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("generation_batches.id", ondelete="SET NULL", use_alter=True), nullable=True,
    )
    is_stale: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    stale_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Tier 2 item 9 — RAG faithfulness guardrails.
    # Score in the range 0.0-1.0 produced by
    # ``services/rag_faithfulness_service.evaluate`` when the case was
    # generated. Null = never evaluated. The auto-accept path in the RAG
    # review workflow refuses to mark a case accepted below the
    # configured threshold and sets ``needs_review_reason`` to surface
    # the case on the review queue instead.
    faithfulness_score: Mapped[Optional[float]] = mapped_column(Float)
    faithfulness_evaluator: Mapped[Optional[str]] = mapped_column(String(30))  # ollama|ragas|human
    faithfulness_evaluated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    needs_review_reason: Mapped[Optional[str]] = mapped_column(String(500))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class TestCaseVersion(Base):
    """Immutable snapshot of a ManagedTestCase at each save."""
    __tablename__ = "test_case_versions"
    __table_args__ = (
        Index("ix_tcv_test_case", "test_case_id"),
        UniqueConstraint(
            "test_case_id", "version", name="uq_test_case_versions_case_version"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)

    # Snapshot fields
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    objective: Mapped[Optional[str]] = mapped_column(Text)
    preconditions: Mapped[Optional[str]] = mapped_column(Text)
    steps: Mapped[Optional[list]] = mapped_column(JSON)
    parameters: Mapped[Optional[list]] = mapped_column(JSON)
    expected_result: Mapped[Optional[str]] = mapped_column(Text)
    test_data: Mapped[Optional[str]] = mapped_column(Text)
    test_type: Mapped[Optional[str]] = mapped_column(String(50))
    priority: Mapped[Optional[str]] = mapped_column(String(20))
    severity: Mapped[Optional[str]] = mapped_column(String(20))
    feature_area: Mapped[Optional[str]] = mapped_column(String(500))
    suite_name: Mapped[Optional[str]] = mapped_column(String(500))
    test_suite_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    tags: Mapped[Optional[list]] = mapped_column(JSON)
    estimated_duration_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    is_automated: Mapped[Optional[bool]] = mapped_column(Boolean)
    automation_status: Mapped[Optional[str]] = mapped_column(String(30))
    test_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(30), nullable=False)

    # Change metadata
    changed_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    change_summary: Mapped[Optional[str]] = mapped_column(String(500))   # human label: "Updated steps 3-5"
    change_type: Mapped[str] = mapped_column(String(30), default="updated")  # created|updated|status_changed|approved|deprecated
    changed_fields: Mapped[Optional[list]] = mapped_column(JSON)
    # W28 TCM-04 (migration 0222): the kind of writer that saved this version
    # (person | ai | api; NULL = not recorded, before 0222) and the case's
    # owner at this version.
    source: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    assignee_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TestCaseReview(Base):
    """Review cycle for a ManagedTestCase."""
    __tablename__ = "test_case_reviews"
    __table_args__ = (
        Index("ix_tcr_test_case", "test_case_id"),
        Index("ix_tcr_reviewer", "reviewer_id"),
        Index(
            "uq_test_case_reviews_one_open_per_case",
            "test_case_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'in_progress')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False)
    reviewer_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    requested_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    # Status: pending|in_progress|approved|rejected|changes_requested|ai_completed
    status: Mapped[str] = mapped_column(String(30), default="pending")

    # AI review output
    ai_review_completed: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_quality_score: Mapped[Optional[int]] = mapped_column(Integer)
    ai_review_notes: Mapped[Optional[dict]] = mapped_column(JSON)    # {coverage_gaps, issues, suggestions, score_breakdown}
    ai_reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # Human review
    human_notes: Mapped[Optional[str]] = mapped_column(Text)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class TestCaseComment(Base):
    """Threaded comment on a ManagedTestCase."""
    __tablename__ = "test_case_comments"
    __table_args__ = (
        Index("ix_tcc_test_case", "test_case_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False)
    author_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    content: Mapped[str] = mapped_column(Text, nullable=False)
    comment_type: Mapped[str] = mapped_column(String(30), default="general")  # general|review|suggestion|question
    parent_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_case_comments.id", ondelete="SET NULL"), nullable=True)
    step_number: Mapped[Optional[int]] = mapped_column(Integer)     # Optional: anchors comment to a step
    is_resolved: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class TestCaseRequirementLink(Base):
    """A requirement key a person typed on an authored test case (W13 TCL-06, migration 0229).

    MANUAL only: no source column, no knowledge-source key, no backfill.
    ``requirement_key`` is the key as written; ``requirement_key_norm`` the
    same key through ``core.test_library_vocab.normalize_requirement_key``,
    the form every comparison uses (unique per case). ``project_id`` is the
    case's, denormalised so a project's known keys are one index read.
    ``link_type``: ``verifies`` | ``partially_verifies`` | ``related``
    (``REQUIREMENT_LINK_TYPES``). A link is not a content edit: it never bumps
    the case version; the timeline and the ledger record it.
    """
    __tablename__ = "test_case_requirement_links"
    __table_args__ = (
        CheckConstraint(
            "link_type IN ('verifies', 'partially_verifies', 'related')", name="ck_tcrl_link_type",
        ),
        CheckConstraint("requirement_key_norm <> ''", name="ck_tcrl_key_norm_nonempty"),
        UniqueConstraint("test_case_id", "requirement_key_norm", name="uq_tcrl_case_key"),
        Index("ix_tcrl_project_key", "project_id", "requirement_key_norm"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    test_case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False
    )
    requirement_key: Mapped[str] = mapped_column(String(200), nullable=False)
    requirement_key_norm: Mapped[str] = mapped_column(String(200), nullable=False)
    requirement_title: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    link_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default="verifies", server_default=text("'verifies'")
    )
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DuplicateTestCaseCandidate(Base):
    """One detected near-duplicate PAIR of authored ManagedTestCases (Phase 4).

    Tiered, offline-first, per-project duplicate detection (migration 0094).
    Exactly one row per logical pair: the producer enforces canonical ordering
    ``case_a_id < case_b_id`` (also a DB CHECK), and the pair is idempotent on
    ``(project_id, case_a_id, case_b_id)``.

    EXPLAINABILITY is first-class: every row carries the component breakdown
    (``component_scores``), an aggregate ``score`` (0.0-1.0), a human-readable
    ``reason``, the detection ``method`` (fingerprint|structural|semantic), and a
    ``band`` (exact|strong|possible).

    MERGE IS NON-DESTRUCTIVE this phase: resolving a pair only flips ``status``
    (open → merged|dismissed) and may set a soft deprecate flag on the losing
    case. It never deletes cases or redirects ``test_fingerprint``.
    """
    __tablename__ = "duplicate_test_case_candidates"
    __table_args__ = (
        UniqueConstraint("project_id", "case_a_id", "case_b_id", name="uq_dup_candidate_pair"),
        CheckConstraint("case_a_id < case_b_id", name="ck_dup_candidate_canonical_order"),
        Index("ix_dup_candidate_project_status", "project_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    case_a_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False
    )
    case_b_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False
    )
    band: Mapped[str] = mapped_column(String(20), nullable=False)        # exact|strong|possible
    score: Mapped[float] = mapped_column(Float, nullable=False)          # 0.0-1.0
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)   # human-readable explanation
    method: Mapped[str] = mapped_column(String(20), nullable=False)      # fingerprint|structural|semantic
    component_scores: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open", server_default=text("'open'"))


class DismissedDuplicatePair(Base):
    """Suppression record so a dismissed duplicate pair stays dismissed (Phase 4).

    Consulted by the detector before staging a candidate so a re-detection run
    never resurfaces a pair the user already dismissed. Same canonical ordering
    (``case_a_id < case_b_id``, DB CHECK) + uniqueness on
    ``(project_id, case_a_id, case_b_id)`` as the candidate table.
    """
    __tablename__ = "dismissed_duplicate_pairs"
    __table_args__ = (
        UniqueConstraint("project_id", "case_a_id", "case_b_id", name="uq_dismissed_dup_pair"),
        CheckConstraint("case_a_id < case_b_id", name="ck_dismissed_dup_canonical_order"),
        Index("ix_dismissed_dup_project", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    case_a_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False
    )
    case_b_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False
    )
    dismissed_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    dismissed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TestPlan(Base):
    """Named collection of test cases forming an executable test plan."""
    __tablename__ = "test_plans"
    __table_args__ = (
        Index("ix_tp_project", "project_id"),
        Index("ix_tp_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)

    name: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    objective: Mapped[Optional[str]] = mapped_column(Text)

    # Status: draft|active|in_progress|completed|archived
    status: Mapped[str] = mapped_column(String(30), default="draft")

    # Schedule
    planned_start_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    planned_end_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    actual_start_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    actual_end_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # Attribution
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    assigned_to_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    ai_generated: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_generation_context: Mapped[Optional[str]] = mapped_column(Text)

    # Aggregates (denormalized for fast reads)
    total_cases: Mapped[int] = mapped_column(Integer, default=0)
    executed_cases: Mapped[int] = mapped_column(Integer, default=0)
    passed_cases: Mapped[int] = mapped_column(Integer, default=0)
    failed_cases: Mapped[int] = mapped_column(Integer, default=0)
    blocked_cases: Mapped[int] = mapped_column(Integer, default=0)
    tags: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)          # TG-1: custom tags

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class TestPlanItem(Base):
    """A test case entry within a TestPlan."""
    __tablename__ = "test_plan_items"
    __table_args__ = (
        Index("ix_tpi_plan", "plan_id"),
        UniqueConstraint("plan_id", "test_case_id", name="uq_plan_test_case"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_plans.id", ondelete="CASCADE"), nullable=False)
    test_case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False)

    order_index: Mapped[int] = mapped_column(Integer, default=0)
    priority_override: Mapped[Optional[str]] = mapped_column(String(20))  # overrides test case priority

    # Execution tracking
    # not_run|in_progress|passed|failed|blocked|skipped
    execution_status: Mapped[str] = mapped_column(String(30), default="not_run")
    executed_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    executed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    execution_notes: Mapped[Optional[str]] = mapped_column(Text)
    actual_duration_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    # W28 TCM-05 (migration 0222): the case version the recorded (latest)
    # execution ran against. NULL = not run, or run before 0222.
    executed_case_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Optional link to an actual automated test run result
    test_case_result_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TestStrategy(Base):
    """AI-generated or manually authored test strategy document for a project."""
    __tablename__ = "test_strategies"
    __table_args__ = (
        Index("ix_ts_project", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)

    name: Mapped[str] = mapped_column(String(500), nullable=False)
    version_label: Mapped[str] = mapped_column(String(50), default="v1.0")
    status: Mapped[str] = mapped_column(String(30), default="draft")   # draft|active|archived

    # Strategy document sections
    objective: Mapped[Optional[str]] = mapped_column(Text)
    scope: Mapped[Optional[str]] = mapped_column(Text)
    out_of_scope: Mapped[Optional[str]] = mapped_column(Text)
    test_approach: Mapped[Optional[str]] = mapped_column(Text)
    risk_assessment: Mapped[Optional[list]] = mapped_column(JSON)      # [{risk, likelihood, impact, mitigation}]
    test_types: Mapped[Optional[list]] = mapped_column(JSON)           # [{type, priority, tools, coverage_target_pct}]
    entry_criteria: Mapped[Optional[list]] = mapped_column(JSON)       # list[str]
    exit_criteria: Mapped[Optional[list]] = mapped_column(JSON)        # list[str]
    environments: Mapped[Optional[list]] = mapped_column(JSON)         # [{name, type, purpose}]
    automation_approach: Mapped[Optional[str]] = mapped_column(Text)
    defect_management: Mapped[Optional[str]] = mapped_column(Text)

    # AI Generation metadata
    ai_generated: Mapped[bool] = mapped_column(Boolean, default=True)
    generation_context: Mapped[Optional[str]] = mapped_column(Text)    # prompt / requirements text used
    ai_model_used: Mapped[Optional[str]] = mapped_column(String(100))

    # Attribution
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


# ── Knowledge Source Registry (RAG-1) ─────────────────────────────────────────


class KnowledgeSourceType(str, PyEnum):
    JIRA_ISSUE = "jira_issue"
    JIRA_EPIC = "jira_epic"
    CONFLUENCE_PAGE = "confluence_page"
    UPLOADED_DOC = "uploaded_document"
    INTERNAL_URL = "internal_url"
    EXTERNAL_URL = "external_url"


class KnowledgeSyncStatus(str, PyEnum):
    PENDING = "pending"
    SYNCING = "syncing"
    SYNCED = "synced"
    FAILED = "failed"
    SKIPPED = "skipped"


class KnowledgeClassification(str, PyEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class KnowledgeSource(Base):
    """Registry of external knowledge sources attached to a project for RAG-grounded test generation."""
    __tablename__ = "knowledge_sources"
    __table_args__ = (
        UniqueConstraint("project_id", "canonical_url", name="uq_ks_project_url"),
        Index("ix_ks_project_type", "project_id", "source_type"),
        Index("ix_ks_project_status", "project_id", "sync_status"),
        Index("ix_ks_owner", "owner_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)

    source_type: Mapped[str] = mapped_column(String(30), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    canonical_url: Mapped[str] = mapped_column(String(2000), nullable=False)
    external_id: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    owner_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    sync_status: Mapped[str] = mapped_column(String(20), nullable=False, default=KnowledgeSyncStatus.PENDING.value)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    classification: Mapped[str] = mapped_column(String(20), nullable=False, default=KnowledgeClassification.INTERNAL.value)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    storage_path: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class KnowledgeSyncEvent(Base):
    """Audit log for every sync attempt on a KnowledgeSource."""
    __tablename__ = "knowledge_sync_events"
    __table_args__ = (
        Index("ix_kse_source_created", "source_id", "created_at"),
        Index("ix_kse_project_created", "project_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_sources.id", ondelete="CASCADE"), nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    trigger: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    previous_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    content_changed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    chunk_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KnowledgeChunk(Base):
    """PostgreSQL metadata for each chunk stored in ChromaDB knowledge_chunks collection."""
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        Index("ix_kc_source_active", "source_id", "is_active"),
        Index("ix_kc_project_active", "project_id", "is_active"),
        Index("ix_kc_sync_version", "source_id", "sync_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_sources.id", ondelete="CASCADE"), nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    vector_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    section_heading: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    requirement_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_text_preview: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    token_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sync_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── RAG Generation Lineage (RAG-8 / RAG-9 / RAG-11 / RAG-12) ────────────────


class GenerationBatch(Base):
    """One row per AI test-case generation request (grounded or raw)."""
    __tablename__ = "generation_batches"
    __table_args__ = (
        Index("ix_gb_project_created", "project_id", "created_at"),
        Index("ix_gb_author", "created_by_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    prompt_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_ids: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    generation_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="raw")
    generation_config: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    cases_generated: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cases_accepted: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cases_rejected: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    coverage_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    prompt_redacted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    llm_model_used: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class GenerationCaseSource(Base):
    """Maps a generated ManagedTestCase to the KnowledgeChunks cited for it."""
    __tablename__ = "generation_case_sources"
    __table_args__ = (
        UniqueConstraint("case_id", "chunk_vector_id", name="uq_gcs_case_chunk"),
        Index("ix_gcs_case_id", "case_id"),
        Index("ix_gcs_batch_id", "batch_id"),
        Index("ix_gcs_source_id", "source_id"),
        Index("ix_gcs_stale", "is_stale"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("generation_batches.id", ondelete="CASCADE"), nullable=False)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("managed_test_cases.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="CASCADE"), nullable=False)
    chunk_vector_id: Mapped[str] = mapped_column(String(64), nullable=False)

    relevance_score: Mapped[Optional[float]] = mapped_column(nullable=True)
    section_heading: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    chunk_text_preview: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    source_content_hash_at_generation: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    is_stale: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    stale_detected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RequirementCoverage(Base):
    """Tracks which requirements are covered/uncovered by a generation batch."""
    __tablename__ = "requirement_coverage"
    __table_args__ = (
        UniqueConstraint("batch_id", "requirement_id", name="uq_rc_batch_req"),
        Index("ix_rc_batch_id", "batch_id"),
        Index("ix_rc_project_req", "project_id", "requirement_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("generation_batches.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    requirement_id: Mapped[str] = mapped_column(String(200), nullable=False)
    requirement_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    coverage_status: Mapped[str] = mapped_column(String(20), nullable=False, default="uncovered")
    covered_by_case_ids: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LiveSession(Base):
    """
    Tracks an active live test execution session from a client machine.

    Client machines register a session before streaming events.
    The session_token (stored as a SHA-256 hash here; plaintext lives in Redis)
    is used for lightweight authentication on the hot-path batch endpoint —
    avoiding JWT decode + DB query overhead at 10k+ concurrent sessions.
    """
    __tablename__ = "live_sessions"
    __table_args__ = (
        Index("ix_live_sessions_project_status", "project_id", "status"),
        Index("ix_live_sessions_token_hash", "session_token_hash"),
        Index("ix_live_sessions_started_at", "started_at"),
        # Partial UNIQUE: only one *active* session may exist per (project, run).
        # Completed/stale sessions do not participate, so a CI job can retry safely.
        # Protects against duplicate event streams when two runners race on the same run_id.
        Index(
            "ux_live_sessions_active_project_run",
            "project_id", "run_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    # NOT a FK to ``test_runs.id`` despite the name. This is the
    # SDK-supplied build/run identifier (slug, e.g. "build-1042" or a
    # Jenkins-job-name+number string) that the client sends in the
    # ``X-Run-ID`` header on the streaming endpoints. The canonical
    # ``test_runs.id`` UUID is resolved from this slug via
    # ``canonical_test_run_uuid()`` in worker/tasks.py before any FK
    # write — see memory ``feedback_live_session_slug_vs_uuid.md`` for
    # the production incident that made this distinction expensive.
    run_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    client_name: Mapped[str] = mapped_column(String(255), nullable=False)
    machine_id: Mapped[Optional[str]] = mapped_column(String(255))
    build_number: Mapped[Optional[str]] = mapped_column(String(100))
    framework: Mapped[Optional[str]] = mapped_column(String(50))
    branch: Mapped[Optional[str]] = mapped_column(String(255))
    commit_hash: Mapped[Optional[str]] = mapped_column(String(64))
    # SHA-256 hash of the plaintext session token (never store plaintext)
    session_token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)  # active|completed|stale
    release_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Human-readable launch label (analogous to ReportPortal's rp.launch).
    # Sourced from `testlookup.launch` in properties / system props / env vars
    # and surfaced in Live Execution and Runs columns. Nullable: legacy
    # sessions and clients that don't set it fall back to build_number.
    launch_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Run-level suite identifier supplied by the SDK (testlookup.suite, with
    # testlookup.launch as the fallback). Persisted so `upsert_test_run` can
    # stamp TestRun.primary_suite_name immediately at session close — no need
    # to wait for per-event aggregation.
    suite_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    total_tests: Mapped[int] = mapped_column(Integer, default=0)
    events_received: Mapped[int] = mapped_column(Integer, default=0)
    extra_metadata: Mapped[Optional[dict]] = mapped_column(JSON)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_event_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TestCaseAuditLog(Base):
    """Append-only compliance audit trail for all test management actions.

    **Append-only by application convention, not by database enforcement.**
    There is no UPDATE trigger, no revoked grant and no WORM storage on this
    table — the only trigger in the whole migration set is the search-vector
    one in ``0001``. What actually holds the property is the
    ``backend.audit-write-discipline`` quality gate
    (``scripts/quality_gate.py``): it fails CI on any application code that
    UPDATEs an audit table, or DELETEs from one outside
    ``services/retention_service.py``.

    Rows ARE removed — deliberately — by the US-11.4 retention purge on the
    **audit clock** (``ProjectRetentionPolicy.audit_days``; floor 365 days,
    default 2555 ≈ 7 years, and validated to be ≥ ``runs_days`` so audit rows
    outlive the runs they describe). Purges only run for projects that
    explicitly enable a policy, and every execute-mode purge writes its own
    ``settings_audit_log`` record.

    Beyond that boundary, durability is the **operator's** responsibility:
    anyone holding direct Postgres credentials can still rewrite or drop rows.
    Real immutability comes from outside the application — restricted
    UPDATE/DELETE grants for the app role, WORM / object-lock storage for
    shipped logs, and off-host backups.
    """
    __tablename__ = "test_case_audit_logs"
    __table_args__ = (
        Index("ix_tcal_entity", "entity_type", "entity_id"),
        Index("ix_tcal_project_created", "project_id", "created_at"),
        Index("ix_tcal_actor", "actor_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    entity_type: Mapped[str] = mapped_column(String(30), nullable=False)   # test_case|test_plan|test_strategy|review
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True)
    # Action type
    action: Mapped[str] = mapped_column(String(50), nullable=False)        # created|updated|status_changed|reviewed|approved|rejected|deleted|assigned|executed|ai_generated|ai_reviewed

    # Actor (snapshot name in case user is deleted)
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_name: Mapped[Optional[str]] = mapped_column(String(200))

    # Change payload
    old_values: Mapped[Optional[dict]] = mapped_column(JSON)
    new_values: Mapped[Optional[dict]] = mapped_column(JSON)
    details: Mapped[Optional[str]] = mapped_column(Text)
    reason: Mapped[Optional[str]] = mapped_column(String(500))
    policy_snapshot: Mapped[Optional[dict]] = mapped_column(JSON)
    transition_from: Mapped[Optional[str]] = mapped_column(String(30))
    transition_to: Mapped[Optional[str]] = mapped_column(String(30))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


# ── Suite Membership Traceability (TS-1) ─────────────────────────────────────


class SuiteMembership(Base):
    """Tracks which test cases belong to which suite, linked to the run that confirmed membership."""
    __tablename__ = "suite_memberships"
    __table_args__ = (
        UniqueConstraint("project_id", "suite_name", "test_fingerprint", name="uq_suite_membership"),
        Index("ix_sm_project_suite", "project_id", "suite_name"),
        Index("ix_sm_fingerprint", "test_fingerprint"),
        Index("ix_sm_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    suite_name: Mapped[str] = mapped_column(String(500), nullable=False)
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    test_name: Mapped[str] = mapped_column(String(1000), nullable=False)
    class_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    managed_test_case_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("managed_test_cases.id", ondelete="SET NULL"), nullable=True,
    )
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="execution")  # execution | managed | linked
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")      # active | deleted | needs_review
    last_seen_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    first_seen_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    deleted_at_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    review_tag: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    tags: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)          # TG-4: custom suite tags
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class SuiteMembershipEvent(Base):
    """Immutable audit log of suite membership changes detected during sync."""
    __tablename__ = "suite_membership_events"
    __table_args__ = (
        Index("ix_sme_project_suite", "project_id", "suite_name", "created_at"),
        Index("ix_sme_run", "run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    suite_name: Mapped[str] = mapped_column(String(500), nullable=False)
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    test_name: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    event_type: Mapped[str] = mapped_column(String(20), nullable=False)  # added | deleted | modified | restored
    run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    old_values: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    new_values: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SuiteMembershipParityRun(Base):
    """One comparison of the legacy suite memberships with the canonical model (W25a HYG-04; migration 0248).

    An instance-wide run (no ``project_id`` column: project ids live inside the
    JSON for display only). ``trigger`` / ``status`` are the
    ``suite_parity_vocab`` vocabularies (CHECKed). Written ONLY by
    ``worker/suite_parity_runner.py``: the claim (``running``) and the outcome
    (``clean`` / ``diffs`` / ``failed``). The rows are the evidence of D26's
    7-day clock; ``uq_smpr_one_running`` keeps one comparison at a time.
    """

    __tablename__ = "suite_membership_parity_runs"
    __table_args__ = (
        CheckConstraint("trigger IN ('beat', 'admin')", name="ck_smpr_trigger"),
        CheckConstraint("status IN ('running', 'clean', 'diffs', 'failed')", name="ck_smpr_status"),
        CheckConstraint("(status = 'running') = (finished_at IS NULL)", name="ck_smpr_finished"),
        Index("ix_smpr_started", text("started_at DESC")),
        # one comparison at a time (the beat vs "Compare now")
        Index("uq_smpr_one_running", "status", unique=True, postgresql_where=text("status = 'running'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: suite_parity_vocab.RUN_TRIGGERS
    trigger: Mapped[str] = mapped_column(String(10), nullable=False)
    requested_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: suite_parity_vocab.RUN_STATUSES
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: settings.CANONICAL_DELETION_WINDOW_RUNS at run time
    window_runs: Mapped[int] = mapped_column(Integer, nullable=False)
    projects_checked: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    keys_compared: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    blocking_diffs: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    expected_divergences: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    #: {reason: n} for every reason of both tuples + INFO_COUNTS, zeros included
    counts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    #: [{project_id, blocking, expected}] ≤ PER_PROJECT_MAX
    per_project: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    #: [{reason, project_id, suite, fingerprint, test_name, legacy, canonical}] ≤ SAMPLE_PER_REASON per reason
    sample: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    #: an exception TYPE name or "interrupted"; never a message
    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


# ── Release Management ────────────────────────────────────────────────────────


class LinkSource(str, PyEnum):
    """How a run came to be attributed to a release (migration 0150).

    The ordering here is the resolution ladder's own precedence, strongest
    evidence first. Everything from ``RULE_MATCH`` down is an *inference*, and
    the release scorecard reports the split so a verdict never hides how much
    of its evidence was asserted versus derived.
    """

    #: The client / upload form / live session named the release outright.
    EXPLICIT_CLIENT = "explicit_client"
    #: A human assigned it through the UI or the manual link endpoint.
    MANUAL_UI = "manual_ui"
    #: Resolved from the run's own git context against a synced external
    #: release — currently a GitHub milestone on the PR the run was built from
    #: (migration 0155). An assertion rather than an inference: GitHub itself
    #: maintains that link between code and release, so nothing here was
    #: guessed from patterns or dates.
    EXTERNAL_MATCH = "external_match"
    #: A project attribution rule matched (branch, tag, build pattern, env).
    RULE_MATCH = "rule_match"
    #: The run fell inside a release's declared cutoff window.
    CUTOFF_WINDOW = "cutoff_window"
    #: Fell through to whichever release was active — the terminal rung.
    ACTIVE_RELEASE = "active_release"
    #: Pre-0150 link against the old ``is_default`` bucket. Inference, and the
    #: weakest kind: the bucket never rotated, so it says nothing about which
    #: release was underway.
    DEFAULT_FALLBACK = "default_fallback"
    #: Pre-0150 link whose provenance is not recoverable. Deliberately distinct
    #: from DEFAULT_FALLBACK so a backfilled row is never read as a measured one.
    UNKNOWN = "unknown"


#: Sources that represent a positive assertion about which release a run
#: belongs to, rather than something the system worked out. Used by the
#: attribution-mix reporting and by rotation, which must not treat an
#: auto-attributed release as evidence a human is managing it.
ASSERTED_LINK_SOURCES = frozenset(
    {
        LinkSource.EXPLICIT_CLIENT.value,
        LinkSource.MANUAL_UI.value,
        # An external match belongs here, not with the inferences: the
        # milestone-to-PR link is maintained by GitHub, so the attribution is
        # read from a system of record rather than derived from a pattern or a
        # date range. A release whose evidence is all external_match is fully
        # attributed, and the scorecard should say so.
        LinkSource.EXTERNAL_MATCH.value,
    }
)


class Release(Base):
    """A software release tracked through the QA lifecycle."""
    __tablename__ = "releases"
    __table_args__ = (
        Index("ix_releases_project_status", "project_id", "status"),
        # Migration 0077: at most one default release per project.
        Index(
            "ix_releases_project_default",
            "project_id",
            unique=True,
            postgresql_where=text("is_default IS TRUE"),
        ),
        # Migration 0150: at most one ACTIVE release per project. Same shape as
        # the default index above, which it supersedes — see ``is_active``.
        Index(
            "ix_releases_project_active",
            "project_id",
            unique=True,
            postgresql_where=text("is_active IS TRUE"),
        ),
        # Migration 0153. Release-over-release comparison orders within a
        # project, never globally, so the project column leads.
        Index("ix_releases_project_sort", "project_id", "sort_key"),
        # Migration 0155. Partial: most releases are local and carry NULL
        # here, and Postgres treats NULLs as distinct — so an unfiltered
        # unique index would constrain nothing it was written for.
        Index(
            "ix_releases_external_identity",
            "project_id", "source_system", "external_id",
            unique=True,
            postgresql_where=text("external_id IS NOT NULL"),
        ),
        # Migration 0211 (REL-02). Partial: most releases made by ingest or
        # sync carry no owner, and the only read is "releases this user owns".
        Index(
            "ix_releases_owner",
            "owner_user_id",
            postgresql_where=text("owner_user_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    version: Mapped[Optional[str]] = mapped_column(String(100))
    description: Mapped[Optional[str]] = mapped_column(Text)

    # Status: planning|in_progress|released|cancelled|archived
    #
    # ``archived`` was missing from this list while
    # ``release_lifecycle_service.TERMINAL_STATUSES`` already branched on it —
    # so the epic's "archive a decided release rather than delete it" rule
    # referred to a state this comment said did not exist. Declared here now;
    # that tuple remains the single source of truth for which of these are
    # terminal.
    #
    # NOT constrained to a closed set, deliberately. Live rows and existing
    # tests also carry ``ready``, ``pending`` and ``active``, so fronting this
    # String column with a strict enum would 422 real data — the exact failure
    # this codebase has hit before (a strict Pydantic enum over a String column
    # silently rejecting a drifted value, and the UI showing an empty page with
    # no toast). Closing the vocabulary needs a data audit and a migration of
    # its own.
    status: Mapped[str] = mapped_column(String(30), default="planning")

    # Migration 0077: project-level default — used when ingestion / live
    # session create receives no explicit release_name. At most one row per
    # project (partial unique index above).
    #
    # SUPERSEDED by ``is_active`` in migration 0150. Kept as a dormant column
    # for one release so S0 has a real downgrade path; nothing reads it. Do not
    # add new readers — use ``is_active``.
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # Migration 0150. The project's CURRENT release: where a run with no
    # release from the client lands. Unlike ``is_default`` this rotates as
    # releases ship, so membership carries real information about which release
    # was underway. At most one per project (partial unique index above), and
    # ``release_lifecycle_service`` guarantees at least one — so every project
    # has exactly one at every moment.
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # True while no human has named this release — set on every auto-created
    # row, cleared on rename. Drives the "name your release" prompt and the
    # cross-project count of teams who have not set releases up, and keeps an
    # auto-created placeholder out of the rotation successor pool (ingest fills
    # the ``planning`` pool with arbitrary client-supplied strings, so "the next
    # planning release" is not a curated queue).
    is_auto_named: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # The interval this release held ``is_active``. Attribution resolves the
    # active release AS OF a run's execution time from these columns rather
    # than reading the mutable flag at ingest — otherwise an archive uploaded
    # after a rotation is attributed to the release that came next.
    # ``deactivated_at IS NULL`` on the currently-active row.
    activated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    deactivated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # ── Identity and ordering (migration 0151) ───────────────────────────────

    # major | minor | patch | hotfix | rc. Drives gate-policy resolution: a
    # one-line hotfix and a major release should not face identical thresholds.
    release_type: Mapped[Optional[str]] = mapped_column(String(20))

    # Total-order encoding of the version, computed on write by
    # ``services/release_sort_key.compute_sort_key``. Sorting by ``name`` puts
    # 2.10.0 before 2.9.0, and a naive zero-pad still sorts an RC after its own
    # GA — see that module for the encoding and why each part of it exists.
    # No ``index=True``: that would declare a single-column ``ix_releases_sort_key``
    # that no migration creates, and the only intended read is project-scoped
    # ordering, which ``ix_releases_project_sort`` (declared below, created in
    # 0153) already serves. Model and database must name the same indexes or
    # the inventory in either one is a lie.
    sort_key: Mapped[Optional[str]] = mapped_column(String(64))

    # Explicit predecessor for release-over-release comparison. Defaults to the
    # previous sort_key but is overridable, because a hotfix's baseline is its
    # parent release, not whatever shipped most recently.
    baseline_release_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("releases.id", ondelete="SET NULL"), nullable=True
    )

    # The span in which runs belong to this release. An ATTRIBUTION INPUT (the
    # ladder's cutoff-window rung) and a UI default window — deliberately not a
    # filter on the release truth table: a run attributed by the active-release
    # fallback is by definition outside every cutoff window, so filtering the
    # verdict by this span would exclude exactly the runs it was built from.
    cutoff_start_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    cutoff_end_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # Pairs with TestRun.environment (migration 0129) for environment-aware
    # attribution rules and phase criteria.
    target_environment: Mapped[Optional[str]] = mapped_column(String(100))

    # ── External ownership (migration 0155) ──────────────────────────────────
    # TestLookup is not the system of record for release IDENTITY — releases
    # live in Jira fix versions and GitHub/GitLab milestones, varying by team.
    # It owns release QUALITY: attribution, criteria, policy, the verdict.
    #
    # NULL means "ours", which is the common case (hand-created and
    # ingest-created releases) and not a gap to backfill.
    #
    # When source_system is set, the NAME is the external system's — a local
    # rename is reverted by the next sync, which writes `existing.name` from
    # the milestone/fix-version title. `update_release` refuses it rather than
    # accepting an edit that silently disappears later.
    #
    # This comment used to claim name/version/dates/status were all read-only.
    # Only the name is: neither sync writes `version`, `planned_date` or
    # `released_at`, and `status` is TestLookup's on PURPOSE — jira_release_sync
    # explicitly declines to map Jira's `released` flag onto it, because an
    # external tool must not be able to mark a release shipped that the gate
    # never approved. Over-claiming here would have justified blocking edits
    # the sync never touches.
    source_system: Mapped[Optional[str]] = mapped_column(String(20))

    #: The provider's STABLE id. Sync keys on this, never on the name:
    #: renaming a milestone must update the existing release rather than orphan
    #: its run history and mint a second one.
    external_id: Mapped[Optional[str]] = mapped_column(String(255))
    external_url: Mapped[Optional[str]] = mapped_column(String(1000))
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # Target/actual dates
    planned_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    released_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # Attribution
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    # Migration 0211 (REL-02): the person accountable for the release. NULL =
    # "No owner" (ingest- and sync-created releases, or an owner whose user row
    # was deleted: ``SET NULL``). Distinct from ``created_by_id``: ownership is
    # reassignable, authorship is not. A service / synthetic account is never a
    # valid owner (``release_owner_service.validate_owner``).
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    # Relationships
    phases: Mapped[list["ReleasePhase"]] = relationship(
        "ReleasePhase", back_populates="release", cascade="all, delete-orphan",
        order_by="ReleasePhase.order_index",
    )
    test_run_links: Mapped[list["ReleaseTestRunLink"]] = relationship(
        "ReleaseTestRunLink", back_populates="release", cascade="all, delete-orphan",
    )


class ReleaseOutcome(Base):
    """A human-marked production incident or rollback for a release (E9.9)."""

    __tablename__ = "release_outcomes"
    __table_args__ = (
        CheckConstraint(
            "outcome_kind IN ('incident', 'rollback')",
            name="ck_release_outcomes_kind",
        ),
        CheckConstraint(
            "length(trim(reason)) >= 3",
            name="ck_release_outcomes_reason",
        ),
        Index("ix_release_outcomes_release_marked", "release_id", "marked_at"),
        Index("ix_release_outcomes_project_marked", "project_id", "marked_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    release_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("releases.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    outcome_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    marked_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    marked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AttributionMatchField(str, PyEnum):
    """What a rule looks at on the run (migration 0154).

    Every value must be a column that exists on ``TestRun`` at ingest time —
    a rule matching on something derived later would evaluate against NULL
    and silently never fire.
    """

    BRANCH = "branch"
    BUILD_NUMBER = "build_number"
    ENVIRONMENT = "environment"
    TAG = "tag"


class ReleaseAttributionRule(Base):
    """Per-project rule mapping run metadata to a release (migration 0154).

    The bridge for teams that cannot send an explicit ``release_name``: match
    on what a run already carries and name the release it belongs to. Without
    these, such projects fall straight to the active release, which cannot tell
    a hotfix branch from a release candidate from trunk CI.
    """

    __tablename__ = "release_attribution_rules"
    __table_args__ = (
        Index("ix_attribution_rules_project_priority", "project_id", "priority"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    #: Lower evaluates first. Deliberately not unique — ties break on
    #: (created_at, id) in the evaluator, so ordering stays deterministic
    #: without making a reorder a multi-statement dance.
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100, server_default="100")
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )

    match_field: Mapped[str] = mapped_column(String(30), nullable=False)
    #: Glob, not regex. User-authored input: a regex is easy to get subtly
    #: wrong and is a denial-of-service surface.
    match_pattern: Mapped[str] = mapped_column(String(255), nullable=False)

    #: By NAME, not id — a rule usually predates the release it names, and the
    #: name resolves through the same auto-create path every other rung uses.
    target_release_name: Mapped[str] = mapped_column(String(255), nullable=False)

    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), server_default=func.now()
    )


class ReleasePhase(Base):
    """A phase / milestone within a Release lifecycle."""
    __tablename__ = "release_phases"
    __table_args__ = (
        Index("ix_release_phases_release", "release_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    release_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("releases.id", ondelete="CASCADE"), nullable=False)

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Phase type: planning|development|code_freeze|qa_testing|uat|staging|production
    phase_type: Mapped[str] = mapped_column(String(50), default="qa_testing")
    # Status: pending|in_progress|completed|skipped
    status: Mapped[str] = mapped_column(String(30), default="pending")
    description: Mapped[Optional[str]] = mapped_column(Text)

    order_index: Mapped[int] = mapped_column(Integer, default=0)

    planned_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    planned_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    actual_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    actual_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # Quality criteria for this phase (pass_rate_threshold, max_open_defects, etc.)
    exit_criteria: Mapped[Optional[dict]] = mapped_column(JSON)
    notes: Mapped[Optional[str]] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    # Relationships
    release: Mapped["Release"] = relationship("Release", back_populates="phases")


class ReleaseTestRunLink(Base):
    """Links a test run to a release for metrics aggregation."""
    __tablename__ = "release_test_run_links"
    __table_args__ = (
        UniqueConstraint("release_id", "test_run_id", name="uq_release_test_run"),
        Index("ix_rtr_links_release", "release_id"),
        # Migration 0151. The hot read runs the OTHER way: fetch_release_map
        # does an IN over run ids on every run-list render and had no index to
        # use, so it sequentially scanned.
        Index("ix_rtr_links_test_run", "test_run_id"),
        # Exactly one primary release per run. Partial-unique so the secondary
        # memberships a cherry-pick needs stay legal — this constrains which
        # link analytics read, not how many a run may have.
        Index(
            "ix_rtr_links_primary",
            "test_run_id",
            unique=True,
            postgresql_where=text("is_primary IS TRUE"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    release_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("releases.id", ondelete="CASCADE"), nullable=False)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    phase_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("release_phases.id", ondelete="SET NULL"), nullable=True)

    # HOW this link came to be (migration 0150). See ``LinkSource``. Without
    # it a deliberate assignment and an automatic fallback are the same row,
    # so a release scorecard cannot say how much of its evidence was inferred
    # — which is exactly what a GO/NO_GO built on that evidence needs to state.
    #
    # Nullable only because rows predating 0150 exist; the backfill stamps
    # every one of them, and all writers supply a value. A NULL that appears
    # after 0150 means a writer skipped the linker.
    link_source: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)

    # Which of a run's links analytics should read (migration 0151). The table
    # is many-to-many by design — a hotfix build can genuinely be validated for
    # both 2.3.1 and 2.4.0 — but a run-list badge and a per-release pass rate
    # each need ONE answer, and picking arbitrarily is what made the release
    # column non-deterministic for multi-linked runs.
    is_primary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # Who made this link, when a human did. NULL for automatic attribution —
    # the actor is then recorded by ``link_source`` instead.
    linked_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # Denormalized from the release. A link may only join a run and a release
    # in the SAME project; before 0151 nothing enforced that at any layer, so a
    # caller could pull another project's results into their release and from
    # there into its scorecard and signed compliance pack.
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)

    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    release: Mapped["Release"] = relationship("Release", back_populates="test_run_links")


class SecretRef(Base):
    """Stores sensitive values (API keys, tokens, passwords) separately from settings."""
    __tablename__ = "secret_refs"
    __table_args__ = (
        Index("ix_secret_refs_scope_key", "scope", "key_name", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    scope: Mapped[str] = mapped_column(String(100), nullable=False)          # e.g. "smtp", "ai_config", "integrations"
    provider: Mapped[str] = mapped_column(String(50), nullable=False, default="db")  # "db" | "vault" | "aws_sm"
    key_name: Mapped[str] = mapped_column(String(255), nullable=False)       # e.g. "jira_api_token"
    encrypted_value: Mapped[Optional[str]] = mapped_column(Text)             # stored encrypted; NULL if external
    external_ref: Mapped[Optional[str]] = mapped_column(String(500))         # W20 ADM-10: "vault:<path>#<key>" when provider="vault"
    masked_value: Mapped[Optional[str]] = mapped_column(String(50))          # e.g. "sk-...abc1"
    rotation_status: Mapped[str] = mapped_column(String(30), default="active")
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class AppSetting(Base):
    """Key-value store for application-level configuration (e.g. SMTP settings)."""
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # Secret backing (migration 0023)
    secret_ref_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("secret_refs.id", ondelete="SET NULL"), nullable=True)
    is_secret_backed: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        onupdate=func.now(),
        server_default=func.now(),
    )


class SettingsAuditLog(Base):
    """Append-only audit trail for settings and secret changes.

    **Append-only by application convention, not by database enforcement** —
    no UPDATE trigger, no revoked grant, no WORM storage. The property is held
    by the ``backend.audit-write-discipline`` quality gate
    (``scripts/quality_gate.py``), which fails CI on application code that
    UPDATEs an audit table or DELETEs from one outside
    ``services/retention_service.py``.

    Unlike the other audit tables this one is **never purged**: it has no
    project scope and it holds the retention purge-audit records themselves
    (``setting_key = "retention_purge:{project_id}"``), so the US-11.4 audit
    clock deliberately skips it. It therefore grows without bound until an
    operator prunes it out-of-band.

    Beyond that, durability is the **operator's** responsibility: direct
    Postgres credentials can still rewrite or drop rows. Real immutability
    comes from restricted UPDATE/DELETE grants for the app role, WORM /
    object-lock storage for shipped logs, and off-host backups.
    """
    __tablename__ = "settings_audit_log"
    __table_args__ = (
        Index("ix_settings_audit_key", "setting_key"),
        Index("ix_settings_audit_actor", "actor_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    setting_key: Mapped[str] = mapped_column(String(100), nullable=False)
    action: Mapped[str] = mapped_column(String(30), nullable=False)      # "created" | "updated" | "secret_rotated"
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_name: Mapped[Optional[str]] = mapped_column(String(200))
    changed_fields: Mapped[Optional[list]] = mapped_column(JSON)         # field names only, no secret values
    # W17 ADM-07 (migration 0232): the administrator's optional "why", written once with the row.
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── User Management ───────────────────────────────────────────────────────────

class ProjectMember(Base):
    """Per-project role assignment for a user."""
    __tablename__ = "project_members"
    __table_args__ = (
        UniqueConstraint("user_id", "project_id", name="uq_project_member"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[UserRole] = mapped_column(String(20), nullable=False, default=UserRole.QA_ENGINEER.value)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # W20 ADM-09: NULL = granted by a person; "scim:<group>" = created by SCIM group reconciliation.
    source: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    # Enterprise roles E00 (migration 0266): extra job roles in this project besides ``role``. On a write
    # the instance roles and these project roles intersect (app/core/permissions.py). NULL = none.
    additional_roles: Mapped[Optional[list]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)


class ApiKey(Base):
    """Scoped personal access token (PAT) for CI/CD and API access.

    When ``project_id`` is NULL the key is **user-scoped** and inherits the
    owning user's project permissions.  When set, the key is
    **project-scoped** — requests using this key are restricted to the
    specified project.
    """
    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    key_hint: Mapped[str] = mapped_column(String(12), nullable=False)  # first 8 chars shown in UI
    scopes: Mapped[list] = mapped_column(JSON, default=list)  # e.g. ["test:write","report:read"]
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # The key that minted this one (POST /api/v1/keys authenticated by a key),
    # or NULL when a signed-in user minted it. Revoking a key revokes every
    # active key below it (re-audit N35, migration 0168).
    minted_by_key_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("api_keys.id", ondelete="SET NULL", name="fk_api_keys_minted_by_key_id"),
        nullable=True,
        index=True,
    )


class RunIntelligenceSnapshot(Base):
    """Cached run intelligence payload for fast page loads."""
    __tablename__ = "run_intelligence_snapshots"
    __table_args__ = (
        Index("ix_ris_run_id", "run_id", unique=True),
        Index("ix_ris_generated", "generated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False, unique=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    fallback_used: Mapped[bool] = mapped_column(Boolean, default=False)
    stale: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class EvidenceArtifact(Base):
    """Tenant-bound immutable evidence captured from an executed tool."""
    __tablename__ = "evidence_artifacts"
    __table_args__ = (
        Index("ix_evidence_run_id", "run_id"),
        Index("ix_evidence_cluster", "cluster_id"),
        Index("ix_evidence_project_run", "project_id", "run_id"),
        Index("ix_evidence_run_test", "run_id", "test_case_id"),
        Index("ix_evidence_pipeline", "producer_pipeline_run_id"),
        Index("ux_evidence_idempotency", "idempotency_key", unique=True),
        CheckConstraint(
            "content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_evidence_content_sha256",
        ),
        CheckConstraint(
            "content_size_bytes IS NULL OR content_size_bytes >= 0",
            name="ck_evidence_content_size_nonnegative",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Migration 0146 (H1) — was CASCADE + NOT NULL, which silently undid the
    # retention purge's own artifact protection: the purge deliberately spares
    # artifacts cited by a published decision report, and then the run DELETE
    # cascaded them away anyway. It also made the artifacts clock behave as
    # min(artifacts_days, runs_days), so an artifact younger than its own
    # retention window died with its run.
    #
    # Every run-owned parent edge uses SET NULL. Changing only run_id would not
    # help: deleting the run also cascades through its TestCase and
    # AgentPipelineRun rows. ``project_id`` is stamped before those links
    # detach so the artifact stays scoped and remains purgeable later.
    run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=True,
    )
    producer_pipeline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="SET NULL"), nullable=True,
    )
    cluster_id: Mapped[Optional[str]] = mapped_column(String(20))
    test_case_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True
    )
    artifact_type: Mapped[str] = mapped_column(String(50), nullable=False)      # stack_trace | log_anomaly | api_contract | metric | build_change | config_diff
    source_system: Mapped[str] = mapped_column(String(100), nullable=False)     # splunk | mongodb | prometheus | github | ocp | chromadb
    uri_or_ref: Mapped[Optional[str]] = mapped_column(String(1000))
    summary_excerpt: Mapped[Optional[str]] = mapped_column(Text)
    relevance_score: Mapped[Optional[float]] = mapped_column(Float)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    source_version: Mapped[Optional[str]] = mapped_column(String(100))
    content_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    content_size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger)
    media_type: Mapped[Optional[str]] = mapped_column(String(100))
    sensitivity: Mapped[Optional[str]] = mapped_column(String(20))
    freshness: Mapped[Optional[str]] = mapped_column(String(20))
    observed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    integrity_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="legacy_unverified"
    )
    retention_class: Mapped[str] = mapped_column(
        String(30), nullable=False, default="artifacts"
    )
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RunBaseline(Base):
    """Records which baseline was selected for a run and why."""
    __tablename__ = "run_baselines"
    __table_args__ = (
        Index("ix_run_baselines_run_id", "run_id", unique=True),
        Index("ix_run_baselines_baseline", "baseline_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False, unique=True)
    baseline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    selection_reason: Mapped[str] = mapped_column(String(100), nullable=False)
    classification: Mapped[str] = mapped_column(String(50), nullable=False)
    baseline_build_number: Mapped[Optional[str]] = mapped_column(String(100))
    pass_rate_delta: Mapped[Optional[float]] = mapped_column(Float)
    commit_range: Mapped[Optional[dict]] = mapped_column(JSON)
    config_drift: Mapped[Optional[list]] = mapped_column(JSON)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    #: W22a ACT-04 (migration 0240): stamped by the purge executor before it
    #: deletes the baseline run (the FIRST purge date sticks); the SET NULL then
    #: clears ``baseline_run_id`` while ``baseline_build_number`` is kept, so
    #: the run page can say "Baseline build N was purged on D.".
    baseline_purged_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class RunDiff(Base):
    """Persisted diff payload for a run — avoids recomputation."""
    __tablename__ = "run_diffs"
    __table_args__ = (
        Index("ix_run_diffs_run_id", "run_id", unique=True),
        # FK index added in migration 0085 (PostgreSQL does not index a
        # foreign key by itself). Used by "show every
        # run diffed against baseline X" queries. RunBaseline.baseline_run_id
        # already has a matching index (``ix_run_baselines_baseline``).
        Index("ix_run_diffs_baseline_run_id", "baseline_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False, unique=True)
    baseline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    diff_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RunComparisonReport(Base):
    """Cached AI report for a run or suite comparison."""
    __tablename__ = "run_comparison_reports"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "left_run_id",
            "right_run_id",
            "suite_name_normalized",
            "prompt_version",
            name="uq_run_comparison_report_scope",
        ),
        Index("ix_run_comparison_reports_project", "project_id", "created_at"),
        Index("ix_run_comparison_reports_runs", "left_run_id", "right_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    left_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    right_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    suite_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    suite_name_normalized: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    compare_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    ai_report: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    fallback_used: Mapped[bool] = mapped_column(Boolean, default=False)
    prompt_version: Mapped[str] = mapped_column(String(50), nullable=False, default="run_compare_v1")
    model_name: Mapped[Optional[str]] = mapped_column(String(200))
    created_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class IntegrationHealthCheck(Base):
    """Integration health status: the latest snapshot per (provider, scope).

    Scope ``''`` = deployment-wide (every row before migration 0223); else a
    project id (per-project GitHub / GitLab rows, W10 INT-04). The primary key
    is ``(provider, scope_key)`` since 0223.
    """
    __tablename__ = "integration_health_checks"

    provider: Mapped[str] = mapped_column(String(50), primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(64), primary_key=True, default="", server_default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    message: Mapped[Optional[str]] = mapped_column(Text)
    response_ms: Mapped[Optional[int]] = mapped_column(Integer)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_success_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class IntegrationProbeResult(Base):
    """Historical record of each integration health probe (OPS-01)."""
    __tablename__ = "integration_probe_results"
    __table_args__ = (
        Index("ix_ipr_provider_time", "provider", "checked_at"),
        # Migration 0223 (W10 INT-04): one project's history.
        Index("ix_ipr_provider_scope_time", "provider", "scope_key", "checked_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    # '' = a deployment-wide probe; else the project id (migration 0223).
    scope_key: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # healthy | degraded | down | auth_error | timeout
    response_ms: Mapped[Optional[int]] = mapped_column(Integer)
    message: Mapped[Optional[str]] = mapped_column(Text)
    auth_valid: Mapped[Optional[bool]] = mapped_column(Boolean)
    payload_valid: Mapped[Optional[bool]] = mapped_column(Boolean)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TenantOnboardingStatus(Base):
    """Tracks onboarding wizard progress per project."""
    __tablename__ = "tenant_onboarding_status"
    __table_args__ = (
        Index("ix_tos_project_step", "project_id", "step_key", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    step_key: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProductUsageEvent(Base):
    """Tracks product adoption events for analytics."""
    __tablename__ = "product_usage_events"
    __table_args__ = (
        Index("ix_pue_user", "user_id"),
        Index("ix_pue_event", "event_name"),
        Index("ix_pue_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True)
    event_name: Mapped[str] = mapped_column(String(100), nullable=False)
    event_payload: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AccessAuditLog(Base):
    """Append-only audit trail for user role and project membership changes.

    **Append-only by application convention, not by database enforcement** —
    no UPDATE trigger, no revoked grant, no WORM storage. The property is held
    by the ``backend.audit-write-discipline`` quality gate
    (``scripts/quality_gate.py``), which fails CI on application code that
    UPDATEs an audit table or DELETEs from one outside
    ``services/retention_service.py``.

    Rows ARE removed — deliberately — by the US-11.4 retention purge on the
    **audit clock** (``ProjectRetentionPolicy.audit_days``; floor 365 days,
    default 2555 ≈ 7 years, validated ≥ ``runs_days``), and only for projects
    that explicitly enabled a policy.

    Beyond that boundary, durability is the **operator's** responsibility:
    direct Postgres credentials can still rewrite or drop rows. Real
    immutability comes from restricted UPDATE/DELETE grants for the app role,
    WORM / object-lock storage for shipped logs, and off-host backups.
    """
    __tablename__ = "access_audit_logs"
    __table_args__ = (
        Index("ix_aal_actor", "actor_user_id"),
        Index("ix_aal_target", "target_user_id"),
        Index("ix_aal_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_name: Mapped[Optional[str]] = mapped_column(String(200))
    target_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True)
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    before_value: Mapped[Optional[dict]] = mapped_column(JSON)
    after_value: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserInvitation(Base):
    """Email invite token for onboarding new users."""
    __tablename__ = "user_invitations"
    __table_args__ = (
        Index("uq_user_invitations_token_hash", "token_hash", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    role: Mapped[UserRole] = mapped_column(String(20), nullable=False, default=UserRole.QA_ENGINEER)
    # W17b ADM-01 (migration 0233): the raw token is never stored. ``token`` is
    # kept (nullable, always NULL) only so the column is not dropped; the link
    # carries the raw token in a URL fragment and ``token_hash`` is its sha256.
    token: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, unique=True)
    token_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    invited_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_used: Mapped[bool] = mapped_column(Boolean, default=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL", name="fk_user_invitations_accepted_user"), nullable=True,
    )
    #: ``[{"project_id": "<uuid>", "role": "<project role>"}]`` granted on accept.
    project_memberships: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    # Enterprise roles D-16 (migration 0266): extra job roles the invitee gets on accept; NULL = none.
    additional_roles: Mapped[Optional[list]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PasswordResetToken(Base):
    """A single-use password-reset link (W17b ADM-02, migration 0233). Hash only.

    ``issued_by_user_id`` NULL = the user asked for it (forgot password); set =
    an administrator issued it from User Management.
    """
    __tablename__ = "password_reset_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    issued_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    request_ip_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Test Health Coach ────────────────────────────────────────────────────────

class TestHealthRecommendation(Base):
    """Persisted test health findings per run from TestHealthAgent."""
    __tablename__ = "test_health_recommendations"
    __table_args__ = (
        Index("ix_thr_run", "test_run_id"),
        Index("ix_thr_test_case", "test_case_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    test_case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_cases.id", ondelete="CASCADE"), nullable=False)
    test_name: Mapped[str] = mapped_column(String(1000), nullable=False)
    health_score: Mapped[int] = mapped_column(Integer, nullable=False)
    violations: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    critical_count: Mapped[int] = mapped_column(Integer, default=0)
    warning_count: Mapped[int] = mapped_column(Integer, default=0)
    recommendation: Mapped[Optional[str]] = mapped_column(Text)
    anti_patterns: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FlakyCoachResult(Base):
    """Project-level flaky test coaching results with quarantine recommendations."""
    __tablename__ = "flaky_coach_results"
    __table_args__ = (
        Index("ix_fcr_project", "project_id"),
        Index("ix_fcr_fingerprint", "test_fingerprint"),
        Index("ix_fcr_quarantine", "quarantine_recommendation"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    test_name: Mapped[str] = mapped_column(String(1000), nullable=False)
    suite_name: Mapped[Optional[str]] = mapped_column(String(500))
    failure_rate: Mapped[float] = mapped_column(Float, nullable=False)
    total_runs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_runs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    flaky_since: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_failure_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    quarantine_recommendation: Mapped[str] = mapped_column(String(30), nullable=False, default="MONITOR")
    stabilization_actions: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    impact_score: Mapped[float] = mapped_column(Float, default=0.0)
    status_history: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    # FLK-P2: Wilson 95% confidence band on the failure ratio (failed_runs /
    # total_runs). Nullable — historical rows + manual-triage entries carry no
    # statistical interval until the next refresh recomputes them.
    flaky_confidence_low: Mapped[Optional[float]] = mapped_column(Float)
    flaky_confidence_high: Mapped[Optional[float]] = mapped_column(Float)
    # FLK-P3: ML flakiness-confidence ∈ [0, 1] from the model trained on human
    # quarantine decisions. Nullable — only set when a trained model is
    # available at refresh time.
    is_flaky_confidence: Mapped[Optional[float]] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


# ── SSO / SAML / SCIM (ENT-01) ────────────────────────────────────────────────


class SSOProviderType(str, PyEnum):
    SAML = "SAML"
    OIDC = "OIDC"  # W20 ADM-08b: authorization code + PKCE (services/oidc_service.py)


class SSOEnforcementMode(str, PyEnum):
    OPTIONAL = "OPTIONAL"          # users can still use password login
    SSO_REQUIRED = "SSO_REQUIRED"  # all non-admin users must use SSO


class IdentityEventType(str, PyEnum):
    SSO_LOGIN = "SSO_LOGIN"
    SSO_LOGIN_FAILED = "SSO_LOGIN_FAILED"
    SSO_CONFIG_CREATED = "SSO_CONFIG_CREATED"
    SSO_CONFIG_UPDATED = "SSO_CONFIG_UPDATED"
    SSO_CONFIG_DELETED = "SSO_CONFIG_DELETED"
    SSO_TEST_CONNECTION = "SSO_TEST_CONNECTION"
    SCIM_USER_CREATED = "SCIM_USER_CREATED"
    SCIM_USER_UPDATED = "SCIM_USER_UPDATED"
    SCIM_USER_DEACTIVATED = "SCIM_USER_DEACTIVATED"
    SCIM_USER_REACTIVATED = "SCIM_USER_REACTIVATED"
    SCIM_SYNC_ERROR = "SCIM_SYNC_ERROR"
    SCIM_TOKEN_CREATED = "SCIM_TOKEN_CREATED"
    SCIM_TOKEN_REVOKED = "SCIM_TOKEN_REVOKED"
    ADMIN_FALLBACK_LOGIN = "ADMIN_FALLBACK_LOGIN"
    JIT_PROVISIONED = "JIT_PROVISIONED"
    ROLE_MAPPED = "ROLE_MAPPED"
    # A first SSO sign-in was linked to an existing local account (only while the configuration's
    # ``link_existing_accounts_by_email`` is on, never for an ADMIN). ``user_id`` is the account,
    # ``detail`` holds the IdP subject (``external_id``), the e-mail and the provider type.
    ACCOUNT_LINKED = "ACCOUNT_LINKED"
    # W20 ADM-08c: the IdP's signed LogoutRequest ended a user's sessions (only after the signature verified).
    SSO_LOGOUT = "SSO_LOGOUT"
    # ── MFA + account lockout (0117) ─────────────────────────────────────
    # ``IdentityEvent.event_type`` is a ``String(40)`` fronted by this enum —
    # the documented enum/column drift trap. Every value below is <= 40 chars
    # and ``tests/test_mfa.py::test_identity_event_types_fit_column`` fails CI
    # if a future addition is not.
    #
    # Deliberately absent: a per-attempt LOGIN_FAILED event. ``identity_events``
    # retains failures indefinitely (see the model docstring), so anything an
    # unauthenticated attacker can emit at will accumulates forever. The events
    # here are either operator-initiated or bounded by the lockout threshold.
    # ── Local sign-in and account lifecycle (security review 2026-12) ────
    # These left only a process log line, so "who signed in, changed a password
    # or created an account, and when" could not be answered from the audit
    # trail. Each is written by an authenticated or successfully authenticating
    # caller, so none can be emitted at will; a failed password sign-in still
    # writes nothing here (see above; the lockout events cover a burst).
    LOGIN_SUCCESS = "LOGIN_SUCCESS"
    PASSWORD_CHANGED = "PASSWORD_CHANGED"
    PASSWORD_RESET_REDEEMED = "PASSWORD_RESET_REDEEMED"
    USER_CREATED = "USER_CREATED"
    USER_REGISTERED = "USER_REGISTERED"
    USER_INVITED = "USER_INVITED"
    INVITATION_REVOKED = "INVITATION_REVOKED"
    INVITATION_ACCEPTED = "INVITATION_ACCEPTED"
    LOGOUT = "LOGOUT"
    LOGOUT_ALL = "LOGOUT_ALL"
    API_KEY_CREATED = "API_KEY_CREATED"
    MFA_ENROLL_STARTED = "MFA_ENROLL_STARTED"
    MFA_ENABLED = "MFA_ENABLED"
    MFA_DISABLED = "MFA_DISABLED"
    MFA_VERIFY_SUCCESS = "MFA_VERIFY_SUCCESS"
    MFA_VERIFY_FAILED = "MFA_VERIFY_FAILED"
    MFA_RECOVERY_CODE_USED = "MFA_RECOVERY_CODE_USED"
    MFA_RECOVERY_CODES_REISSUED = "MFA_RECOVERY_CODES_REISSUED"
    MFA_BREAKGLASS_RESET = "MFA_BREAKGLASS_RESET"
    MFA_POLICY_UPDATED = "MFA_POLICY_UPDATED"
    ACCOUNT_LOCKED = "ACCOUNT_LOCKED"
    ACCOUNT_UNLOCKED = "ACCOUNT_UNLOCKED"
    # ``DELETE /api/v1/keys/{id}``: ``user_id`` is the key's owner, ``actor_id``
    # who revoked it (an ADMIN may revoke anyone's key, for incident response).
    API_KEY_REVOKED = "API_KEY_REVOKED"
    # ── W38 (W31 F-2): SCIM DELETE → an optional erasure (contract D-8..D-10) ──
    # The operator setting changed (actor = the admin, detail {before, after}); an erase-mode DELETE whose
    # erasure was refused and fell back to deactivation (success=False, detail {code}); an erase-mode DELETE
    # that started an erasure (no actor, detail {job_id, scim_token_id}).
    SCIM_DELETE_ACTION_UPDATED = "SCIM_DELETE_ACTION_UPDATED"
    SCIM_ERASURE_REFUSED = "SCIM_ERASURE_REFUSED"
    SCIM_USER_ERASURE_STARTED = "SCIM_USER_ERASURE_STARTED"
    # ── Enterprise roles E01: AI agent principals (``services/agent_principal_service.py``) ──
    # ``user_id`` is the agent, ``actor_id`` who acted; ``detail`` carries the grants before and after
    # (project id -> permissions), the reason of a revocation, or the key's hint, project and scopes.
    AGENT_REGISTERED = "AGENT_REGISTERED"
    AGENT_UPDATED = "AGENT_UPDATED"
    AGENT_REVOKED = "AGENT_REVOKED"
    AGENT_KEY_CREATED = "AGENT_KEY_CREATED"
    # The agent was revoked because its sponsor was deactivated or erased (same transaction).
    AGENT_SPONSOR_DEACTIVATED = "AGENT_SPONSOR_DEACTIVATED"


class SSOConfiguration(Base):
    """Tenant/system-level SSO configuration for a SAML identity provider."""
    __tablename__ = "sso_configurations"
    __table_args__ = (
        Index("ix_sso_config_active", "is_active"),
        Index(
            "uq_sso_config_single_active",
            "is_active",
            unique=True,
            postgresql_where=text("is_active IS TRUE"),
            sqlite_where=text("is_active IS TRUE"),
        ),
        # W20 ADM-08b (migration 0237): the SAML fields are NULL-able for an OIDC row, never for a SAML one.
        CheckConstraint(
            "(provider_type <> 'SAML' OR (idp_entity_id IS NOT NULL AND idp_sso_url IS NOT NULL"
            " AND idp_certificate IS NOT NULL AND sp_entity_id IS NOT NULL AND sp_acs_url IS NOT NULL))"
            " AND (provider_type <> 'OIDC' OR (oidc_issuer IS NOT NULL AND oidc_client_id IS NOT NULL))",
            name="ck_sso_config_fields_by_provider",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_type: Mapped[SSOProviderType] = mapped_column(String(20), nullable=False, default=SSOProviderType.SAML.value)
    # SAML-specific fields (NULL on an OIDC row; the CHECK above keeps a SAML row complete)
    idp_entity_id: Mapped[Optional[str]] = mapped_column(String(1000))
    idp_sso_url: Mapped[Optional[str]] = mapped_column(String(2000))
    idp_slo_url: Mapped[Optional[str]] = mapped_column(String(2000))
    idp_certificate: Mapped[Optional[str]] = mapped_column(Text)  # PEM-encoded X.509 cert
    sp_entity_id: Mapped[Optional[str]] = mapped_column(String(1000))
    sp_acs_url: Mapped[Optional[str]] = mapped_column(String(2000))
    # OIDC-specific fields (W20 ADM-08b). The client secret lives in secret_refs (scope "sso_oidc", key = id).
    oidc_issuer: Mapped[Optional[str]] = mapped_column(String(1000))
    oidc_client_id: Mapped[Optional[str]] = mapped_column(String(255))
    oidc_scopes: Mapped[Optional[str]] = mapped_column(String(500))  # space-separated; NULL = "openid email profile"
    oidc_groups_claim: Mapped[Optional[str]] = mapped_column(String(255))  # NULL = "groups"
    # Audience restriction (if different from sp_entity_id)
    audience: Mapped[Optional[str]] = mapped_column(String(1000))
    # Role mapping: JSON dict mapping IdP group/attribute values to UserRole values
    # e.g. {"admins": "ADMIN", "qa-leads": "QA_LEAD", "engineers": "QA_ENGINEER"}
    role_mapping: Mapped[Optional[dict]] = mapped_column(JSON, default=dict)
    # Default role for users that don't match any role mapping
    default_role: Mapped[UserRole] = mapped_column(String(20), nullable=False, default=UserRole.VIEWER.value)
    # Group attribute name in SAML assertion (e.g. "memberOf", "groups")
    group_attribute: Mapped[Optional[str]] = mapped_column(String(255))
    # Enforcement
    enforcement_mode: Mapped[SSOEnforcementMode] = mapped_column(
        String(20), nullable=False, default=SSOEnforcementMode.OPTIONAL.value
    )
    # Migration 0257. Off: a first SSO sign-in whose e-mail belongs to an existing local account is refused.
    # On: it is linked to that account (OIDC: only a verified e-mail; SAML: only when the NameID is that
    # e-mail). An ADMIN account is never linked, whatever this says (sso_service.jit_provision_or_link).
    link_existing_accounts_by_email: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    last_test_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_test_success: Mapped[Optional[bool]] = mapped_column(Boolean)
    last_test_error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class FederatedIdentity(Base):
    """Links an external IdP subject to a local User."""
    __tablename__ = "federated_identities"
    __table_args__ = (
        UniqueConstraint("sso_config_id", "external_id", name="uq_federated_identity"),
        Index("ix_federated_user", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    sso_config_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sso_configurations.id", ondelete="CASCADE"), nullable=False)
    external_id: Mapped[str] = mapped_column(String(1000), nullable=False)  # SAML NameID or SCIM externalId
    external_email: Mapped[Optional[str]] = mapped_column(String(255))
    external_display_name: Mapped[Optional[str]] = mapped_column(String(500))
    external_groups: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class SCIMGroup(Base):
    """W20 ADM-09: a group one SSO directory (or explicit instance authority) pushes over SCIM."""

    __tablename__ = "scim_groups"
    __table_args__ = (
        UniqueConstraint("authority_key", "display_name", name="uq_scim_group_authority_display_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # ``instance`` is the explicit owner for unbound provisioning and quarantines groups created before 0268.
    # A bound token uses ``sso:<configuration UUID>``; routers compare this key before exposing the row.
    authority_key: Mapped[str] = mapped_column(
        String(40), nullable=False, default="instance", server_default="instance"
    )
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    external_id: Mapped[Optional[str]] = mapped_column(String(255))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SCIMGroupMember(Base):
    __tablename__ = "scim_group_members"
    __table_args__ = (Index("ix_scim_group_members_user", "user_id"),)

    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scim_groups.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)


class SCIMGroupMapping(Base):
    """W20 ADM-09: an administrator's grant — members of the group get ``project_role`` on the project."""

    __tablename__ = "scim_group_mappings"
    __table_args__ = (UniqueConstraint("group_id", "project_id", name="uq_scim_group_mapping"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scim_groups.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    project_role: Mapped[str] = mapped_column(String(20), nullable=False)


class SCIMToken(Base):
    """Bearer token for SCIM 2.0 provisioning endpoints."""
    __tablename__ = "scim_tokens"
    __table_args__ = (
        Index("ix_scim_token_hash", "token_hash", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)  # SHA-256
    token_hint: Mapped[str] = mapped_column(String(12), nullable=False)  # first 8 chars + "..."
    # Nullable is the deliberate instance-wide mode. A bound token is delegated
    # directory authority, so deleting that directory retires the credential.
    sso_config_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("sso_configurations.id", ondelete="CASCADE")
    )
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IdentityEvent(Base):
    """Append-only audit trail for SSO, SCIM, and identity lifecycle events.

    **Append-only by application convention, not by database enforcement** —
    no UPDATE trigger, no revoked grant, no WORM storage. The property is held
    by the ``backend.audit-write-discipline`` quality gate
    (``scripts/quality_gate.py``), which fails CI on application code that
    UPDATEs an audit table or DELETEs from one outside
    ``services/retention_service.py``.

    The project retention clocks do not apply: this table has no project
    scope. A separate default-off instance policy can expire only successful
    SSO_LOGIN, SSO_LOGOUT and MFA_VERIFY_SUCCESS records after explicit admin
    approval, subject to independent instance identity holds. SCIM_USER_CREATED
    rows remain live authorization evidence; all other types, failed routine
    records and unknown future types stay retained. Policy/hold/purge receipts
    remain in the never-purged settings audit trail.

    Beyond that, durability is the **operator's** responsibility: direct
    Postgres credentials can still rewrite or drop rows. Real immutability
    comes from restricted UPDATE/DELETE grants for the app role, WORM /
    object-lock storage for shipped logs, and off-host backups.
    """
    __tablename__ = "identity_events"
    __table_args__ = (
        Index("ix_identity_event_type", "event_type"),
        Index("ix_identity_event_user", "user_id"),
        Index("ix_identity_event_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_type: Mapped[IdentityEventType] = mapped_column(String(40), nullable=False)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    sso_config_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("sso_configurations.id", ondelete="SET NULL"))
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    actor_name: Mapped[Optional[str]] = mapped_column(String(200))
    detail: Mapped[Optional[dict]] = mapped_column(JSON)
    ip_address: Mapped[Optional[str]] = mapped_column(String(45))  # IPv4 or IPv6
    success: Mapped[bool] = mapped_column(Boolean, default=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Release Gate Policies (ENT-02) ────────────────────────────────────────────


class ReleaseGatePolicy(Base):
    """Versioned release gate policy — per-project or system-wide default."""
    __tablename__ = "release_gate_policies"
    __table_args__ = (
        Index("ix_rgp_project_active", "project_id", "is_active"),
        # Covers project scopes only: ``project_id`` is NULL for the system
        # default, and Postgres treats NULLs as distinct, so the system scope's
        # version guard is ``uq_rgp_system_version`` below (migration 0210).
        UniqueConstraint("project_id", "version", name="uq_rgp_project_version"),
        # Migration 0210 (GATE-03): at most one ACTIVE policy per scope. Two
        # partial indexes because the system scope is ``project_id IS NULL``,
        # which a unique index on ``project_id`` cannot constrain. Names and
        # predicates are identical to the migration's.
        Index(
            "uq_rgp_one_active_project",
            "project_id",
            unique=True,
            postgresql_where=text("is_active IS TRUE AND project_id IS NOT NULL"),
        ),
        Index(
            "uq_rgp_one_active_system",
            "is_active",
            unique=True,
            postgresql_where=text("is_active IS TRUE AND project_id IS NULL"),
        ),
        Index(
            "uq_rgp_system_version",
            "version",
            unique=True,
            postgresql_where=text("project_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    rules: Mapped[dict] = mapped_column(JSON, nullable=False)  # PolicyDocument JSON
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    is_draft: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=False)
    activated_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    activated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


# ── Report Share Links (ENT-03) ───────────────────────────────────────────────


class ReportShareLink(Base):
    """Time-limited share token for run intelligence reports.

    The raw token is shown once at creation and never persisted. Only the
    SHA-256 hex digest (``token_hash``) is stored, so a DB compromise cannot
    recover active share tokens.
    """
    __tablename__ = "report_share_links"
    __table_args__ = (
        Index("ix_rsl_token_hash", "token_hash", unique=True),
        Index("ix_rsl_run", "run_id"),
        Index("ix_rsl_expires", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    report_layout: Mapped[str] = mapped_column(String(20), nullable=False, default="executive")
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_by_name: Mapped[Optional[str]] = mapped_column(String(200))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    access_count: Mapped[int] = mapped_column(Integer, default=0)
    last_accessed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RefreshTokenRecord(Base):
    """Server-side record of issued refresh tokens for rotation and replay detection.

    Each refresh token carries a random ``jti`` claim; only the SHA-256 hex digest
    is persisted. On refresh, the record is marked ``rotated_to_id`` and a new
    record is created. Presenting an already-rotated or revoked token triggers
    family-wide revocation for the owning user (``replay_detected = true``).
    """
    __tablename__ = "refresh_token_records"
    __table_args__ = (
        Index("ix_rtr_jti_hash", "jti_hash", unique=True),
        Index("ix_rtr_user_id", "user_id"),
        Index("ix_rtr_expires_at", "expires_at"),
        Index("ix_rtr_family_id", "family_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    jti_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    rotated_to_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    replay_detected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # The session this token belongs to (migration 0271): set at sign-in and
    # copied on every rotation. NULL on tokens issued before the migration,
    # until their next rotation. The rest is what the owner sees in their
    # session list; ``client_address`` and ``client_agent`` (the User-Agent
    # header) are the sign-in's
    # and are personal data (subject_data_inventory).
    family_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    session_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    client_address: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
    client_agent: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)


# ── Service Ownership (ENT-04) ────────────────────────────────────────────────


class ServiceOwnershipRule(Base):
    """Maps a matcher pattern (suite, component, package, path) to a team/service owner."""
    __tablename__ = "service_ownership_rules"
    __table_args__ = (
        Index("ix_sor_project", "project_id"),
        Index("ix_sor_active", "project_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    # Matcher: what this rule matches against
    match_type: Mapped[str] = mapped_column(String(30), nullable=False)  # suite_name | component | package | path | label
    match_pattern: Mapped[str] = mapped_column(String(500), nullable=False)  # glob or exact match
    # Ownership target
    service_name: Mapped[str] = mapped_column(String(255), nullable=False)
    team_name: Mapped[str] = mapped_column(String(255), nullable=False)
    team_contact: Mapped[Optional[str]] = mapped_column(String(500))  # email, slack channel, etc.
    # Priority for conflict resolution (higher = evaluated first)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


# ── Project classification hints (W07 FAIL-10, migration 0216) ───────────────

# Literal copies of ``classification_hint_service.MATCH_FIELDS`` /
# ``HINT_CATEGORIES`` (and of migration 0216's frozen ones): one test
# (``tests/test_migration_0216_classification_hints.py``) holds the three equal.
_HINT_MATCH_FIELDS = ("error_message", "test_name", "suite_name", "class_name")
_HINT_CATEGORIES = ("PRODUCT_BUG", "INFRASTRUCTURE", "TEST_DATA", "AUTOMATION_DEFECT", "FLAKY")


def _hint_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _hint_check(column: str, values: tuple[str, ...]) -> str:
    # Built, not written out: tests/test_activity_events.py reads the activity
    # table's category CHECK out of this file by regex (a quote, the column
    # name, IN and an opening bracket), and a second literal of that shape
    # earlier in the file would be the one it found.
    return f"{column} IN ({_hint_in(values)})"


class ClassificationHint(Base):
    """A QA lead's rule: "<field> contains <text> -> <category>" for one project.

    Applied before any classification engine runs (a human correction of the
    same test still wins); the oldest enabled matching hint, in
    ``(created_at, id)`` order, is the one used. Case-insensitive substring
    match, never a user regex; one rule per (project, field, lower(text)).
    """
    __tablename__ = "classification_hints"
    __table_args__ = (
        CheckConstraint(
            _hint_check("match_field", _HINT_MATCH_FIELDS),
            name="ck_classification_hints_match_field",
        ),
        CheckConstraint(
            _hint_check("category", _HINT_CATEGORIES),
            name="ck_classification_hints_category",
        ),
        Index("ix_classification_hints_project_enabled", "project_id", "enabled"),
        Index(
            "uq_classification_hints_project_rule",
            "project_id", "match_field", text("lower(pattern)"),
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    match_field: Mapped[str] = mapped_column(String(20), nullable=False)
    pattern: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(30), nullable=False)
    note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


# ── Saved Views & Digest Subscriptions (ENT-05) ──────────────────────────────


class SavedView(Base):
    """Persisted filter/scope configuration — personal or shared.

    The `filters` JSON field supports both legacy filter-only payloads and
    analytics widget configurations (AC-2):
      Legacy: {"severity": "critical", "date_range": 7}
      Analytics: {"page": "dashboard", "widgets": ["w1", "w2"], "filters": {...}, "version": 1}
    """
    __tablename__ = "saved_views"
    __table_args__ = (
        Index("ix_sv_user", "user_id"),
        Index("ix_sv_project", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    page: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)  # dashboard | trends | coverage | defects
    filters: Mapped[dict] = mapped_column(JSON, nullable=False)  # {severity, category, owner, date_range, widgets, ...}
    is_shared: Mapped[bool] = mapped_column(Boolean, default=False)  # visible to all project members
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)  # auto-load on page visit
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class SearchQueryEvent(Base):
    """One search a person ran on the /search page (migration 0227, W12 SRCH-05). NO query text: q_hash is an
    HMAC-SHA256 keyed from APP_SECRET_KEY over the normalised query (search_usage_service.query_hash), so a
    database reader cannot dictionary-reverse it; no user id (no per-person trail). Kept 30 days
    (USAGE_RETENTION_DAYS), deleted nightly by purge_search_usage_events and by a project's retention purge."""
    __tablename__ = "search_query_events"
    __table_args__ = (
        Index("ix_search_query_events_project_created", "project_id", text("created_at DESC")),
        Index("ix_search_query_events_created", "created_at"),
        CheckConstraint("q_length >= 0 AND word_count >= 0 AND filter_count >= 0 AND result_count >= 0 "
                        "AND latency_ms >= 0", name="ck_search_query_events_nonnegative"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True
    )
    q_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    q_length: Mapped[int] = mapped_column(SmallInteger, nullable=False)          # characters of the stripped query (≤ 500)
    word_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")   # free-text words
    filter_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")
    entity_scope: Mapped[str] = mapped_column(String(20), nullable=False)        # SEARCH_SCOPES
    mode_requested: Mapped[str] = mapped_column(String(10), nullable=False)      # SEARCH_MODES
    mode_used: Mapped[str] = mapped_column(String(10), nullable=False)
    fallback_reason: Mapped[Optional[str]] = mapped_column(String(30))           # FALLBACK_REASONS
    result_count: Mapped[int] = mapped_column(Integer, nullable=False)
    counts_exact: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ReleaseGateDecision(Base):
    """A go/no-go verdict for a RELEASE, not for a run (migration 0156).

    ``ReleaseDecision`` — the table this sits beside, not replaces — is keyed
    ``test_run_id`` UNIQUE: exactly one verdict per run, answering "is this run
    shippable?". That is a real question, and it is not the one a release
    manager asks. "Is 2.4.0 shippable?" is a judgement over the whole set of
    runs attributed to the release, and it has no run to hang off.

    Append-only, deliberately
    -------------------------
    A verdict is evidence about a moment. Re-evaluating UPDATEs nothing: it
    inserts a new row and demotes the previous one, so the history of what was
    decided, on what evidence, under which policy, survives. A gate that
    rewrites its own past cannot be audited, and "why did we ship that?" is
    exactly the question this table exists to answer months later.

    Two partial unique indexes
    --------------------------
    One CURRENT release-level verdict per release, and one CURRENT verdict per
    phase — with history rows carrying ``is_current = false`` and constrained by
    neither. Partial rather than plain, for the same reason ``is_active`` is on
    ``Release``: an unfiltered unique index would collapse the history this
    table is built to keep.

    Phase-level rows land here from S6b; the column and its index exist now so
    that slice does not need a second migration against a live table.

    Everything is SNAPSHOTTED
    -------------------------
    ``denominator``, ``run_ids``, ``policy_snapshot`` and ``status_rollup`` are
    stored, not recomputed on read. A policy edited next month must not silently
    restate last month's verdict, and a run deleted by retention must not change
    what the gate saw. The FK to the policy is kept for provenance and is
    ``SET NULL`` — the snapshot is the authority, the pointer is the reference.
    """

    __tablename__ = "release_gate_decisions"
    __table_args__ = (
        # At most one CURRENT release-level verdict per release. ``phase_id IS
        # NULL`` distinguishes the release-level row from the phase rows below;
        # without that clause a phase verdict would contend for the same slot.
        Index(
            "ix_rgd_release_current",
            "release_id",
            unique=True,
            postgresql_where=text("is_current IS TRUE AND phase_id IS NULL"),
        ),
        # And at most one CURRENT verdict per phase. Separate index rather than
        # one over (release_id, phase_id): Postgres treats NULLs as distinct, so
        # a single index would not constrain the release-level rows at all.
        Index(
            "ix_rgd_phase_current",
            "release_id", "phase_id",
            unique=True,
            postgresql_where=text("is_current IS TRUE AND phase_id IS NOT NULL"),
        ),
        # History reads are always "this release, newest first".
        Index("ix_rgd_release_created", "release_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    release_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("releases.id", ondelete="CASCADE"), nullable=False
    )
    #: NULL for the release-level verdict; set for a phase gate (S6b).
    phase_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("release_phases.id", ondelete="CASCADE"), nullable=True
    )

    #: Exactly one row per (release[, phase]) carries this. See the indexes.
    is_current: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    #: GO | CONDITIONAL_GO | NO_GO | NOT_EVALUATED.
    #:
    #: ``NOT_EVALUATED`` is a first-class verdict, not an error and not a
    #: default. Below the evidence floor the honest answer is "we cannot say",
    #: and collapsing that into GO ("nothing failed") or NO_GO ("no proof")
    #: would each be a confident lie in a different direction. Absence is not
    #: health, and it is not sickness either.
    verdict: Mapped[str] = mapped_column(String(20), nullable=False)

    # ── The snapshot: what was true when this verdict was formed ─────────────

    #: Tests in scope for the verdict. Stored because a later ingest changes it,
    #: and a percentage whose denominator has moved is not the number that was
    #: decided on.
    denominator: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: How many of those actually carried evidence. Paired with the denominator
    #: so a reader can tell "90% passed" from "90% of the 10% we saw passed".
    evidence_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: The exact runs the rollup consumed, so the verdict remains explicable
    #: after retention deletes them.
    run_ids: Mapped[Optional[list]] = mapped_column(JSON)
    #: Counts per status in the five-value mapping.
    status_rollup: Mapped[Optional[dict]] = mapped_column(JSON)
    #: Which rung of the attribution ladder claimed each run. A verdict built
    #: mostly from active-release fallback is weaker evidence than one built
    #: from explicit client names, and the scorecard says so.
    attribution_mix: Mapped[Optional[dict]] = mapped_column(JSON)
    #: Whether every normalized source row in the selected batch runs was
    #: accepted, plus the rejected count per incomplete run. Snapshotted so a
    #: retry or retention cannot rewrite why a historical gate refused GO.
    ingestion_complete: Mapped[Optional[bool]] = mapped_column(Boolean)
    incomplete_runs: Mapped[Optional[dict]] = mapped_column(JSON)

    #: Provenance pointer. SET NULL: the snapshot below is the authority.
    policy_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("release_gate_policies.id", ondelete="SET NULL"), nullable=True
    )
    #: The policy AS EVALUATED. A policy edited later must not restate a past
    #: verdict.
    policy_snapshot: Mapped[Optional[dict]] = mapped_column(JSON)

    #: What this release was compared against. Defaults to the release's own
    #: ``baseline_release_id`` but is snapshotted, because that pointer is
    #: editable.
    baseline_release_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("releases.id", ondelete="SET NULL"), nullable=True
    )

    blocking_reasons: Mapped[Optional[list]] = mapped_column(JSON)
    conditions_for_go: Mapped[Optional[list]] = mapped_column(JSON)

    #: NULL for an automatic evaluation; set when a human recorded it.
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class UserUIDismissal(Base):
    """A UI prompt this user has dismissed (migration 0145).

    Deliberately generic: one row per ``(user_id, dismissal_key)``. The first
    consumer is the retention-activation nudge, which exists because
    ``ProjectRetentionPolicy.enabled`` defaults to ``False`` and nothing in the
    product ever asked an operator to turn retention on — the feature shipped
    present, discoverable, and inert.

    Per-USER, not per-browser. ``localStorage`` was the cheaper option and is
    wrong here: the same operator on a second machine would be re-prompted to
    enable a destructive background job they had already declined.

    Writes are idempotent — dismissing twice is a no-op, so the endpoint can be
    retried safely and a double-clicked button cannot raise.
    """
    __tablename__ = "user_ui_dismissals"
    __table_args__ = (
        UniqueConstraint("user_id", "dismissal_key", name="uq_user_ui_dismissal"),
        Index("ix_uuid_user", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    dismissal_key: Mapped[str] = mapped_column(String(100), nullable=False)
    dismissed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DigestSchedule(str, PyEnum):
    DAILY = "DAILY"
    WEEKLY = "WEEKLY"
    PER_RUN = "PER_RUN"
    PER_RELEASE = "PER_RELEASE"
    PER_SUITE = "PER_SUITE"
    # Tier 2 item 12 — auto-retro. Fires every Monday 07:00 UTC and
    # renders an AI-written "week in review" for the subscribed team.
    WEEKLY_RETRO = "WEEKLY_RETRO"


class DigestSubscription(Base):
    """User subscription to a scheduled or event-driven report delivery."""
    __tablename__ = "digest_subscriptions"
    __table_args__ = (
        Index("ix_ds_user", "user_id"),
        Index("ix_ds_next", "next_delivery_at"),
        Index("ix_ds_schedule_active", "schedule", "is_active", "is_paused"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    saved_view_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("saved_views.id", ondelete="SET NULL"), nullable=True)
    # W09 NTF-04 (migration 0221): the bound view's name, snapshotted on every
    # bind. ``saved_view_id IS NULL AND saved_view_name IS NOT NULL`` = the view
    # was deleted (the FK is ON DELETE SET NULL), so the digest can say so.
    saved_view_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    schedule: Mapped[DigestSchedule] = mapped_column(String(20), nullable=False, default=DigestSchedule.WEEKLY.value)
    channel: Mapped[NotificationChannel] = mapped_column(String(20), nullable=False, default=NotificationChannel.EMAIL.value)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    # EM-2: Scope and trigger fields for event-driven subscriptions
    scope_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, default="project")   # project | release | suite | global
    scope_value: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)                     # suite name, release id, etc.
    trigger_filter: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, default="all")    # all | failed_only | degraded_only
    # PMF US-7.4: zero-change window behaviour. True (default) = send the
    # "No changes since last digest" one-liner; False = skip delivery
    # entirely for that window.
    send_when_unchanged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # PMF US-7.5: attach the self-contained HTML analysis report (1d for
    # DAILY, 7d for WEEKLY) to email digest deliveries. Default off.
    report_attachment: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # ``last_delivered_at`` doubles as the delta-window watermark (US-7.4):
    # each scheduled delivery reports changes since the previous send.
    last_delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    next_delivery_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # OBS-E03-S01: an atomic schedule claim must not erase unfinished due
    # work. This original slot survives retry claims until sent/policy-skipped.
    # The token fences late writes from an older attempt or schedule edit.
    pending_delivery_since_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    delivery_observation_token: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    last_delivery_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_content_generated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_delivery_outcome: Mapped[Optional[str]] = mapped_column(String(20))
    delivery_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


# ── AI Evaluation (OPS-02) ────────────────────────────────────────────────────


class AIEvalDataset(Base):
    """Labeled evaluation dataset for measuring AI quality over time."""
    __tablename__ = "ai_eval_datasets"
    __table_args__ = (
        Index("ix_aed_task_type", "task_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    task_type: Mapped[str] = mapped_column(String(50), nullable=False)  # classification | root_cause | release_decision | duplicate_detection
    # Each item: {input: {...}, expected_output: {...}, metadata: {...}}
    items: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    item_count: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())


class AIEvalRun(Base):
    """Record of running an evaluation dataset against a model version."""
    __tablename__ = "ai_eval_runs"
    __table_args__ = (
        Index("ix_aer_dataset", "dataset_id"),
        Index("ix_aer_time", "evaluated_at"),
        # W16 (migration 0231): the vocabularies of services/ai_eval_vocab.py.
        CheckConstraint("metric_kind IN ('label_agreement','replay')", name="ck_aer_metric_kind"),
        CheckConstraint(
            "status IN ('queued','running','completed','partial','failed')", name="ck_aer_status"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dataset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_eval_datasets.id", ondelete="CASCADE"), nullable=False)
    model_name: Mapped[str] = mapped_column(String(200), nullable=False)
    model_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("model_versions.id", ondelete="SET NULL"))
    task_type: Mapped[str] = mapped_column(String(50), nullable=False)
    # Aggregate metrics
    precision: Mapped[Optional[float]] = mapped_column(Float)
    recall: Mapped[Optional[float]] = mapped_column(Float)
    f1_score: Mapped[Optional[float]] = mapped_column(Float)
    accuracy: Mapped[Optional[float]] = mapped_column(Float)
    agreement_rate: Mapped[Optional[float]] = mapped_column(Float)  # human-AI agreement
    # Detailed per-item results
    # Promoted JSON → JSONB in migration 0084 for consistency with the
    # sibling ``AIEvalGateRun.manifest`` (and the rest of the eval gate
    # schema), unlocking GIN-indexed predicates like
    # ``item_results @> '[{"correct": false}]'::jsonb`` if/when the
    # eval-drift dashboards need them.
    item_results: Mapped[Optional[list]] = mapped_column(JSONB)  # [{input, expected, actual, correct}]
    total_items: Mapped[int] = mapped_column(Integer, default=0)
    correct_items: Mapped[int] = mapped_column(Integer, default=0)
    fallback_used: Mapped[bool] = mapped_column(Boolean, default=False)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer)
    # W16 AGT-09 (migration 0231): a REPLAY of a candidate. Constant server
    # defaults, so every legacy row reads label_agreement / completed; the
    # Python-side defaults fill a row at flush (an UNFLUSHED row still reads
    # None — AIEvalRunResponse maps that to the default). No onupdate column:
    # the worker sets heartbeat_at explicitly.
    metric_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="label_agreement", server_default=text("'label_agreement'")
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="completed", server_default=text("'completed'")
    )
    candidate: Mapped[Optional[dict]] = mapped_column(JSONB)  # EvalCandidateResolved
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL", name="fk_aer_project_id")
    )
    requested_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL", name="fk_aer_requested_by")
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    scored_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    unscored_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    error_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    items_capped: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    error_code: Mapped[Optional[str]] = mapped_column(String(100))
    metrics: Mapped[Optional[list]] = mapped_column(JSONB)  # [EvalMetric] (replay runs only)


class AIEvalItemOutput(Base):
    """One replayed item of a candidate evaluation run (W16 AGT-09, 0231).

    Written one at a time by the worker (``INSERT … ON CONFLICT (eval_run_id,
    item_index) DO NOTHING``); deleting the run (or its dataset) deletes them.
    ``expected`` / ``output`` are stored sanitized and re-sanitized on read.
    """
    __tablename__ = "ai_eval_item_outputs"
    __table_args__ = (
        UniqueConstraint("eval_run_id", "item_index", name="uq_aeio_run_item"),
        Index("ix_aeio_run_status", "eval_run_id", "status"),
        CheckConstraint("status IN ('correct','incorrect','unscored','error')", name="ck_aeio_status"),
        CheckConstraint("item_index >= 0", name="ck_aeio_item_index_nonnegative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    eval_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_eval_runs.id", ondelete="CASCADE"), nullable=False
    )
    item_index: Mapped[int] = mapped_column(Integer, nullable=False)
    item_key: Mapped[Optional[str]] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # ITEM_STATUSES
    error_code: Mapped[Optional[str]] = mapped_column(String(100))
    expected: Mapped[dict] = mapped_column(JSONB, nullable=False)
    output: Mapped[Optional[dict]] = mapped_column(JSONB)
    score: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer)
    tokens: Mapped[Optional[int]] = mapped_column(Integer)
    mode_used: Mapped[Optional[str]] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ── AI Evaluation Baselines (P5 — Evaluation as Release Gate) ────────────────


class AIEvalBaseline(Base):
    """Baseline metrics per agent/task_type for comparison gating."""
    __tablename__ = "ai_eval_baselines"
    __table_args__ = (
        Index("ix_aeb_task_agent", "task_type", "agent_name"),
        UniqueConstraint("task_type", "agent_name", "prompt_version", name="uq_aeb_task_agent_prompt"),
        # W16 (migration 0231).
        CheckConstraint("metric_kind IN ('label_agreement','replay')", name="ck_aeb_metric_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_type: Mapped[str] = mapped_column(String(50), nullable=False)
    agent_name: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(50), nullable=False, default="v1")
    model_name: Mapped[Optional[str]] = mapped_column(String(200))
    # Baseline metrics
    baseline_accuracy: Mapped[Optional[float]] = mapped_column(Float)
    baseline_precision: Mapped[Optional[float]] = mapped_column(Float)
    baseline_recall: Mapped[Optional[float]] = mapped_column(Float)
    baseline_f1: Mapped[Optional[float]] = mapped_column(Float)
    # Gate thresholds
    min_accuracy: Mapped[float] = mapped_column(Float, default=0.80)
    min_f1: Mapped[float] = mapped_column(Float, default=0.75)
    max_regression_pct: Mapped[float] = mapped_column(Float, default=5.0)  # max allowed drop (%)
    # Metadata
    eval_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("ai_eval_runs.id", ondelete="SET NULL"))
    dataset_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("ai_eval_datasets.id", ondelete="SET NULL"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())
    # W16 (0231): every pre-W16 baseline is a legacy label-agreement one.
    metric_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="label_agreement", server_default=text("'label_agreement'")
    )


class AIEvalGateRun(Base):
    """Historical record of an agent-stack release gate decision."""
    __tablename__ = "ai_eval_gate_runs"
    __table_args__ = (
        Index("ix_aeg_change_id", "change_id"),
        Index("ix_aeg_status", "status"),
        Index("ix_aeg_manifest_checksum", "manifest_checksum_sha256"),
        Index("ix_aeg_evaluated_at", "evaluated_at"),
        Index(
            "ix_aeg_tier_comparison_lookup",
            "project_id",
            "agent_id",
            "candidate_tier",
            "evaluated_at",
            postgresql_where=text("gate_type = 'tier_comparison'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    change_id: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    manifest_checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    gate_results: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    blocking_gates: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    version_changes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # E9.3: typed manifest selectors. Nullable for pre-G2 release-gate rows.
    gate_type: Mapped[Optional[str]] = mapped_column(String(40))
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    agent_id: Mapped[Optional[str]] = mapped_column(String(80))
    baseline_tier: Mapped[Optional[str]] = mapped_column(String(20))
    candidate_tier: Mapped[Optional[str]] = mapped_column(String(20))
    sample_count: Mapped[Optional[int]] = mapped_column(Integer)
    evaluated_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AIEvalShadowPair(Base):
    """A bounded live tier pair awaiting a human or golden-input label."""
    __tablename__ = "ai_eval_shadow_pairs"
    __table_args__ = (
        UniqueConstraint("project_id", "agent_id", "sample_key", name="uq_ai_eval_shadow_pair_sample"),
        Index("ix_aesp_project_agent_created", "project_id", "agent_id", "created_at"),
        CheckConstraint("label_status IN ('pending', 'human_labelled', 'golden_match')", name="ck_aesp_label_status"),
        CheckConstraint("total_tokens >= 0", name="ck_aesp_tokens_nonnegative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[str] = mapped_column(String(80), nullable=False)
    sample_key: Mapped[str] = mapped_column(String(128), nullable=False)
    incumbent_tier: Mapped[str] = mapped_column(String(20), nullable=False)
    candidate_tier: Mapped[str] = mapped_column(String(20), nullable=False)
    incumbent_output: Mapped[dict] = mapped_column(JSONB, nullable=False)
    candidate_output: Mapped[dict] = mapped_column(JSONB, nullable=False)
    incumbent_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    candidate_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    label_status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    label: Mapped[Optional[dict]] = mapped_column(JSONB)
    labelled_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    labelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AIEvalReviewerQuality(Base):
    """A G3 reviewer-quality observation batch or scheduled 30-day rollup."""

    __tablename__ = "ai_eval_reviewer_quality"
    __table_args__ = (
        CheckConstraint(
            "source IN ('observation_batch', 'scheduled')",
            name="ck_aerq_source",
        ),
        CheckConstraint(
            "status IN ('pass', 'fail', 'insufficient_samples')",
            name="ck_aerq_status",
        ),
        CheckConstraint(
            "clean_sample_count >= 0 AND human_outcome_count >= 0",
            name="ck_aerq_sample_counts_nonnegative",
        ),
        CheckConstraint(
            "window_started_at <= window_ended_at",
            name="ck_aerq_window_order",
        ),
        Index(
            "ix_aerq_project_agent_evaluated",
            "project_id",
            "agent_id",
            "evaluated_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[str] = mapped_column(String(80), nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    manifest_checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    mutation_observations: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    clean_observations: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    human_outcomes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    metrics: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    regressions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    semantic_sample_counts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    clean_sample_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    human_outcome_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deterministic_recall: Mapped[Optional[float]] = mapped_column(Float)
    second_model_recall: Mapped[Optional[float]] = mapped_column(Float)
    recall_delta: Mapped[Optional[float]] = mapped_column(Float)
    false_flag_rate: Mapped[Optional[float]] = mapped_column(Float)
    false_omission_rate: Mapped[Optional[float]] = mapped_column(Float)
    auto_disable_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    auto_disable_applied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    evaluated_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DecisionReportEvalCycle(Base):
    """Durable evidence for a report-level evaluation corpus cycle.

    **RET-D16 — deliberately outside the project-scoped purge, and it must
    stay that way.** This table has neither ``project_id`` nor ``test_run_id``,
    which the retention epic flagged as "structurally unreachable by any
    project-scoped purge, forever".

    The decision recorded here is that adding a scope column would be WRONG,
    not merely unnecessary. A cycle evaluates the report-generation corpus as
    a whole and spans reports drawn from many projects; stamping any single
    ``project_id`` on it would be a lie, and purging it when that project was
    deleted would destroy an attestation that still describes live behaviour
    elsewhere. It belongs with the eval-gate evidence (``prompt_manifest_eval``),
    not with tenant data.

    Unbounded growth is bounded by cadence instead of by a clock: ``cycle_key``
    is unique and one row is written per evaluation cycle — an attestation
    event, orders of magnitude rarer than a test run. If that cadence ever
    changes, this needs a DEPLOYMENT-wide clock, not a project-scoped one.
    """
    __tablename__ = "decision_report_eval_cycles"
    __table_args__ = (
        Index("ix_drec_corpus_evaluated", "corpus_version", "evaluated_at"),
        Index("ix_drec_status", "status"),
        UniqueConstraint("cycle_key", name="uq_drec_cycle_key"),
        CheckConstraint(
            "status IN ('pass', 'warn', 'fail')",
            name="ck_drec_status",
        ),
        CheckConstraint(
            "corpus_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_drec_corpus_hash",
        ),
        CheckConstraint("report_count >= 0", name="ck_drec_report_count"),
        CheckConstraint(
            "consecutive_passes >= 0",
            name="ck_drec_consecutive_nonnegative",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cycle_key: Mapped[str] = mapped_column(String(128), nullable=False)
    corpus_version: Mapped[str] = mapped_column(String(120), nullable=False)
    corpus_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    report_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    metrics: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    checks: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    unavailable_metrics: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    consecutive_passes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    evaluated_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class DecisionReportSupersessionRequest(Base):
    """Durable, idempotent request to publish a child-enriched report version.

    The parent deep pipeline never carries child prompts or evidence through a
    broker payload.  It records this small, tenant-bound request instead; a
    worker later re-resolves the immutable parent report and terminal child
    rows before publishing a new DecisionReportV1 version.
    """
    __tablename__ = "decision_report_supersession_requests"
    __table_args__ = (
        UniqueConstraint(
            "parent_pipeline_run_id",
            name="uq_drsr_parent_pipeline",
        ),
        Index("ix_drsr_status_next_attempt", "status", "next_attempt_at"),
        CheckConstraint(
            "status IN ('pending', 'processing', 'published', 'rejected', 'failed')",
            name="ck_drsr_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_drsr_attempts_nonnegative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    test_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    parent_pipeline_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    reason: Mapped[str] = mapped_column(String(120), nullable=False, default="children_terminal")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    claimed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    published_report_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    published_report_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), server_default=func.now()
    )


# ── Agent Memory (P3 — Unified Memory & Retrieval) ──────────────────────────


class AgentMemoryEntry(Base):
    """
    Unified memory linking a run/snapshot to related entities (clusters, defects,
    release decisions, ownership) for project-scoped historical recall.

    Each entry represents a single relationship discovered during a pipeline run.
    Agents query these entries to retrieve similar historical failures, prior
    defect decisions, and release outcomes for the same project.
    """
    __tablename__ = "agent_memory_entries"
    __table_args__ = (
        Index("ix_ame_project_id", "project_id"),
        Index("ix_ame_run_id", "run_id"),
        Index("ix_ame_entity", "entity_type", "entity_id"),
        Index("ix_ame_project_entity", "project_id", "entity_type"),
        Index("ix_ame_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    pipeline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("agent_pipeline_runs.id", ondelete="SET NULL"), nullable=True)

    # What this memory links to
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    # Entity types: cluster | defect_candidate | release_decision | evidence |
    #               ownership | analysis | anomaly | summary | baseline
    entity_id: Mapped[str] = mapped_column(String(200), nullable=False)  # UUID or cluster_id string

    # Searchable context for similarity recall
    error_signature: Mapped[Optional[str]] = mapped_column(Text)  # representative error for vector matching
    failure_category: Mapped[Optional[str]] = mapped_column(String(50))
    root_cause_summary: Mapped[Optional[str]] = mapped_column(Text)

    # Memory payload — entity-specific details for recall
    payload: Mapped[Optional[dict]] = mapped_column(JSON)  # entity-type-specific data
    confidence: Mapped[Optional[int]] = mapped_column(Integer)  # 0-100
    resolution: Mapped[Optional[str]] = mapped_column(String(50))  # resolved | open | wont_fix | duplicate
    # Provenance and lifecycle are first-class authority fields. Consumers
    # must not infer trust or freshness from arbitrary payload keys.
    source_type: Mapped[str] = mapped_column(String(40), nullable=False, default="pipeline_agent")
    trust_level: Mapped[str] = mapped_column(String(30), nullable=False, default="derived")
    lifecycle_status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    source_snapshot_id: Mapped[Optional[str]] = mapped_column(String(128))
    source_hash: Mapped[Optional[str]] = mapped_column(String(64))
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    superseded_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("agent_memory_entries.id", ondelete="SET NULL"),
        nullable=True,
    )
    superseded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentActionLedger(Base):
    """Append-only proposal/execution ledger for agent-originated actions.

    The ledger is the durable approval boundary for external mutations. The
    request payload is sanitized and hashed at proposal time; execution and
    rollback outcomes are recorded separately so a caller can never replace a
    proposal with a different payload under the same idempotency key.
    """

    __tablename__ = "agent_action_ledger"
    __table_args__ = (
        Index("ix_agent_action_project_created", "project_id", "created_at"),
        Index("ix_agent_action_status", "project_id", "status"),
        Index("ix_agent_action_target", "project_id", "target_type", "target_id"),
        UniqueConstraint(
            "project_id", "idempotency_key", name="uq_agent_action_project_idempotency"
        ),
        CheckConstraint(
            "status IN ('proposed', 'pending_review', 'approved', 'executing', "
            "'executed', 'failed', 'rejected', 'rolled_back')",
            name="ck_agent_action_status",
        ),
        CheckConstraint(
            "request_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_agent_action_request_hash",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    test_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    pipeline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("agent_pipeline_runs.id", ondelete="SET NULL"), nullable=True)
    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    action_type: Mapped[str] = mapped_column(String(60), nullable=False)
    target_type: Mapped[str] = mapped_column(String(60), nullable=False)
    target_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="proposed", server_default="proposed")
    approval_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    request_payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    approved_by: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    execution_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    execution_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    result_payload: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    rollback_payload: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    error_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ── Human review gate (migration 0175, architecture E8.1) ────────────────────
REVIEW_KINDS: tuple[str, ...] = ("report", "eval_drift")
REVIEW_SUBJECT_TYPES: tuple[str, ...] = (
    "pipeline_run", "invocation", "decision_report", "summary", "capability",
)
REVIEW_STATES: tuple[str, ...] = ("pending_review", "accepted", "rejected", "superseded")
REVIEW_REASON_CODES: tuple[str, ...] = (
    "wrong_category", "unsupported_claim", "missing_evidence",
    "contradiction", "stale_data", "other",
)


def _review_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


class ReviewRequest(Base):
    """One human review for one AI report-producing run (architecture section 8.1).

    Every AI-generated report is a proposal until a human accepts it. There is
    one LIVE request per subject -- the reports a run produced inherit its review
    state -- enforced by a partial unique index; superseded rows are kept, so
    the history of who accepted what survives a re-run.

    ``notes`` is free text and is never exported (section 8.1); ``reason_code``
    is the closed vocabulary that becomes an eval label.
    """

    __tablename__ = "review_requests"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_review_in(REVIEW_KINDS)})", name="ck_review_requests_kind"),
        CheckConstraint(
            f"subject_type IN ({_review_in(REVIEW_SUBJECT_TYPES)})",
            name="ck_review_requests_subject_type",
        ),
        CheckConstraint(f"state IN ({_review_in(REVIEW_STATES)})", name="ck_review_requests_state"),
        CheckConstraint(
            f"reason_code IS NULL OR reason_code IN ({_review_in(REVIEW_REASON_CODES)})",
            name="ck_review_requests_reason_code",
        ),
        CheckConstraint(
            "state <> 'rejected' OR reason_code IS NOT NULL",
            name="ck_review_requests_rejection_has_reason",
        ),
        CheckConstraint(
            "state NOT IN ('accepted', 'rejected') OR reviewed_at IS NOT NULL",
            name="ck_review_requests_settled_has_time",
        ),
        CheckConstraint(
            "evidence_bundle_sha256 IS NULL OR evidence_bundle_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_review_requests_evidence_hash",
        ),
        CheckConstraint(
            "eval_manifest_checksum IS NULL OR eval_manifest_checksum ~ '^[0-9a-f]{64}$'",
            name="ck_review_requests_eval_manifest_checksum",
        ),
        Index("ix_review_requests_project_state", "project_id", "state", "created_at"),
        Index(
            "uq_review_requests_live_subject",
            "kind", "subject_type", "subject_id",
            unique=True,
            postgresql_where=text("state <> 'superseded'"),
        ),
        Index(
            "ix_review_requests_pending_scope",
            "project_id", "test_run_id", "workflow_type",
            postgresql_where=text("state = 'pending_review'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="report", server_default="report")
    subject_type: Mapped[str] = mapped_column(String(30), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)
    pipeline_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="SET NULL"), nullable=True
    )
    test_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    workflow_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    capability_id: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    state: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending_review", server_default="pending_review"
    )
    requested_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by: Mapped[str] = mapped_column(String(40), nullable=False, default="system", server_default="system")
    reviewed_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reason_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    evidence_bundle_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Eval manifest that produced the reviewed subject. This becomes label
    # provenance when a settled review is used by an evaluation dataset.
    eval_manifest_checksum: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    ai_disclaimer_version: Mapped[str] = mapped_column(String(40), nullable=False)
    superseded_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("review_requests.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


#: ``agent_invocations.mode``. Frozen copy in migration 0176.
INVOCATION_MODES = ("sync", "async")


class AgentInvocation(Base):
    """One call of a single agent through the public API (architecture E1.2).

    Carries no status of its own: the invocation runs as the pipeline run named
    by ``pipeline_run_id`` (minted here before the worker creates that run, so
    it is not a foreign key), and status, attempts and review are read from it.
    """

    __tablename__ = "agent_invocations"
    __table_args__ = (
        CheckConstraint(f"mode IN ({_review_in(INVOCATION_MODES)})", name="ck_agent_invocations_mode"),
        Index("ix_agent_invocations_project_created", "project_id", "created_at"),
        Index("ix_agent_invocations_run_agent", "test_run_id", "agent_id", "created_at"),
        Index("ux_agent_invocations_pipeline_run", "pipeline_run_id", unique=True),
        # E1.3: keys are independent per user, project and invocation route
        # (migration 0190 aligns the durable authority with the Redis claim).
        Index(
            "ux_agent_invocations_scoped_idempotency_key",
            "requested_by",
            "project_id",
            "agent_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        # W23c AGT-11 (migration 0246): an inline input and its hash come together.
        CheckConstraint(
            "(input_payload IS NULL) = (input_sha256 IS NULL)",
            name="ck_agent_invocations_input_pair",
        ),
        # The regex operator is PostgreSQL-only: rendered on PostgreSQL alone so a
        # SQLite create_all of this table (JSONB compiled as JSON) still builds.
        CheckConstraint(
            "input_sha256 IS NULL OR input_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_agent_invocations_input_sha256",
        ).ddl_if(dialect="postgresql"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(80), nullable=False)
    stage_name: Mapped[str] = mapped_column(String(60), nullable=False)
    test_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False)
    pipeline_run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    workflow_type: Mapped[str] = mapped_column(String(20), nullable=False)
    mode: Mapped[str] = mapped_column(String(10), nullable=False, default="async", server_default="async")
    requested_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    correlation_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # When the invocation was last handed to a worker (migration 0177); a retry of a
    # lost dispatch restarts this clock and leaves created_at alone.
    dispatched_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Sticky cancellation intent covers the broker window before the worker
    # creates the pipeline row (migration 0191).
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # E1.3 (migration 0178): the client's Idempotency-Key and the fingerprint of the
    # request it created; a replay with a different request is refused.
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    request_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # E4.2/T11: credential-free, resolved project/request policy. The worker
    # copies this into the pipeline run before executing any stage. base_url and
    # API keys are deliberately absent and remain environment-owned.
    resolved_config_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # W23c AGT-11 (migration 0246): the inline input of this invocation, REDACTED before it was
    # stored (untrusted_input.scrub on every string), as canonical JSON; NULL = a stored-subject
    # invocation (the server assembled the input from the run). Frozen: a retry / resume replays it.
    input_payload: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # sha256 of the canonical compact JSON of input_payload (the redacted bytes); the review's evidence hash.
    input_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


#: Agent configuration modes, loosest last (architecture section 4.1). Migration
#: 0179 holds a frozen copy; tests/test_agent_configs.py keeps them in step.
AGENT_CONFIG_MODES: tuple[str, ...] = ("shadow", "suggest", "act")


class AgentConfig(Base):
    """A project's configuration of one agent (architecture E4.1, section 4.2).

    ``mode`` and ``enabled`` are columns; ``config`` holds the rest of the
    validated ``AgentConfigV1`` document. A missing row means the defaults.
    Every write bumps ``config_version``.
    """

    __tablename__ = "agent_configs"
    __table_args__ = (
        UniqueConstraint("project_id", "agent_id", name="uq_agent_configs_project_agent"),
        CheckConstraint(f"mode IN ({_review_in(AGENT_CONFIG_MODES)})", name="ck_agent_configs_mode"),
        CheckConstraint("config_version >= 1", name="ck_agent_configs_version_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(80), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    mode: Mapped[str] = mapped_column(String(10), nullable=False, default="shadow", server_default="shadow")
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


WORKFLOW_BASES: tuple[str, ...] = ("offline", "deep", "live")
WORKFLOW_DEFINITION_STATUSES: tuple[str, ...] = ("draft", "published")


class WorkflowDefinition(Base):
    """One immutable-on-publish version of a project workflow (E3.1)."""

    __tablename__ = "workflow_definitions"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "workflow_id", "version",
            name="uq_workflow_definitions_project_workflow_version",
        ),
        CheckConstraint("version >= 1", name="ck_workflow_definitions_version_positive"),
        CheckConstraint(
            f"base IN ({_review_in(WORKFLOW_BASES)})",
            name="ck_workflow_definitions_base",
        ),
        CheckConstraint(
            f"status IN ({_review_in(WORKFLOW_DEFINITION_STATUSES)})",
            name="ck_workflow_definitions_status",
        ),
        CheckConstraint(
            "(status = 'published' AND published_at IS NOT NULL) OR "
            "(status = 'draft' AND published_at IS NULL)",
            name="ck_workflow_definitions_published_at",
        ),
        CheckConstraint(
            "eval_verdict IS NULL OR eval_verdict IN "
            "('pass', 'fail', 'insufficient_samples')",
            name="ck_workflow_definitions_eval_verdict",
        ),
        CheckConstraint(
            "eval_coverage IS NULL OR (eval_coverage >= 0 AND eval_coverage <= 1)",
            name="ck_workflow_definitions_eval_coverage",
        ),
        CheckConstraint(
            "(eval_verdict IS NULL AND eval_coverage IS NULL AND "
            "eval_gate_run_id IS NULL AND evaluated_at IS NULL) OR "
            "(eval_verdict IS NOT NULL AND eval_coverage IS NOT NULL AND "
            "eval_gate_run_id IS NOT NULL AND evaluated_at IS NOT NULL)",
            name="ck_workflow_definitions_eval_evidence",
        ),
        CheckConstraint(
            "(eval_regression_accepted IS FALSE AND eval_regression_reason IS NULL AND "
            "eval_regression_accepted_by IS NULL AND eval_regression_accepted_at IS NULL) OR "
            "(eval_regression_accepted IS TRUE AND eval_verdict = 'fail' AND "
            "length(trim(eval_regression_reason)) > 0 AND "
            "eval_regression_accepted_by IS NOT NULL AND eval_regression_accepted_at IS NOT NULL)",
            name="ck_workflow_definitions_regression_acceptance",
        ),
        Index("ix_workflow_definitions_project_status", "project_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    workflow_id: Mapped[str] = mapped_column(String(80), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    base: Mapped[str] = mapped_column(String(16), nullable=False)
    definition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", server_default="draft")
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # E9.5: the latest G4 dry-run is copied onto the definition so list/get
    # responses can show whether the version was measured before publication.
    eval_verdict: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    eval_coverage: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    eval_gate_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("ai_eval_gate_runs.id", ondelete="SET NULL"), nullable=True
    )
    evaluated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    eval_regression_accepted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    eval_regression_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    eval_regression_accepted_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    eval_regression_accepted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ProjectWorkflowDefault(Base):
    """A project's default workflow for one base (W14 AGT-08, migration 0230).

    A trigger that names no workflow resolves this row at task start
    (``services/workflow_default_service.resolve_run_workflow``); no row means
    the built-in runs. ``workflow_version`` NULL = the latest PUBLISHED version
    at each run's start. No foreign key to ``workflow_definitions`` and no
    relationship attributes: a default that no longer resolves is recorded as
    ``default_unavailable`` on the pipeline and the built-in runs instead.
    """

    __tablename__ = "project_workflow_defaults"
    __table_args__ = (
        PrimaryKeyConstraint("project_id", "base", name="pk_project_workflow_defaults"),
        CheckConstraint("base IN ('offline','deep')", name="ck_pwd_base"),
        CheckConstraint("workflow_id LIKE 'wf.%'", name="ck_pwd_workflow_is_fork"),
        CheckConstraint(
            "workflow_version IS NULL OR workflow_version >= 1", name="ck_pwd_version_positive"
        ),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    base: Mapped[str] = mapped_column(String(20), primary_key=True, nullable=False)
    workflow_id: Mapped[str] = mapped_column(String(80), nullable=False)
    workflow_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class WorkflowReplayCorpus(Base):
    """A project run output cached for deterministic workflow evaluation (E9.5)."""

    __tablename__ = "workflow_replay_corpus"
    __table_args__ = (
        UniqueConstraint(
            "agent_id", "prompt_version", "input_hash",
            name="uq_workflow_replay_agent_prompt_input",
        ),
        CheckConstraint(
            "input_hash ~ '^[0-9a-f]{64}$'",
            name="ck_workflow_replay_input_hash",
        ),
        CheckConstraint("cost_usd >= 0", name="ck_workflow_replay_cost_nonnegative"),
        CheckConstraint("latency_ms >= 0", name="ck_workflow_replay_latency_nonnegative"),
        Index(
            "ix_workflow_replay_project_run",
            "project_id",
            "pipeline_run_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    pipeline_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_pipeline_runs.id", ondelete="CASCADE"), nullable=False
    )
    test_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[str] = mapped_column(String(80), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(120), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(80), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    output: Mapped[dict] = mapped_column(JSONB, nullable=False)
    stage_status: Mapped[str] = mapped_column(String(20), nullable=False)
    degraded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AgentActionDispatchOutbox(Base):
    """Durable delivery intent for approved actions; never contains prompts."""

    __tablename__ = "agent_action_dispatch_outbox"
    __table_args__ = (
        Index("ix_agent_action_outbox_status_next", "status", "next_attempt_at"),
        CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'failed')",
            name="ck_agent_action_outbox_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_agent_action_outbox_attempts_nonnegative"),
        UniqueConstraint("action_id", name="uq_agent_action_outbox_action"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    action_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_action_ledger.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ── Feature Flags (Tier 0A) ──────────────────────────────────────────────────
#
# Generic feature flag store replacing the hand-rolled ``KNOWLEDGE_RAG_ENABLED``
# Redis→DB→env fallback. Every new feature lands behind a flag so enterprise
# customers can toggle it per-project, per-role, or by gradual rollout.
#
# Resolution order consulted by ``services/feature_flags.is_enabled``:
#   1. In-process cache (30s TTL)   — avoids hammering Redis on every request
#   2. Redis cache (30s TTL)         — shared across workers
#   3. Postgres row (authoritative)  — this table
#   4. Environment variable fallback — only for legacy flags during migration
#
# Every create/update/delete writes a SettingsAuditLog entry so the flag
# history is a first-class audit trail for regulated customers.


class NightlyJobObservation(Base):
    """Bounded operational state shared by the scheduled workers and API."""

    __tablename__ = "nightly_job_observations"

    schedule_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    monitoring_since: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    enabled_since: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_attempt_slot_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_attempt_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_success_slot_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_success_finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class FeatureFlag(Base):
    """Named capability toggle gated by project, role, and rollout percent."""
    __tablename__ = "feature_flags"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Short machine-readable identifier, e.g. "cypress_ingest", "llm_cost_budget".
    # Unique — there's exactly one row per flag.
    key: Mapped[str] = mapped_column(String(80), nullable=False, unique=True, index=True)
    description: Mapped[Optional[str]] = mapped_column(Text)

    # Global kill switch. When False, the flag is off for everyone regardless
    # of project/role/rollout overrides — use this to disable a flag that's
    # misbehaving in production without losing its project-scoped history.
    enabled_global: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Project allow-list. NULL or empty = all projects. When populated, only
    # projects whose UUID is in the list see the flag as enabled (subject to
    # ``enabled_global`` still being True).
    enabled_projects: Mapped[Optional[list]] = mapped_column(JSONB)  # list[str UUID]

    # Role allow-list using the UserRole enum values as strings. NULL or empty
    # = all roles. Otherwise the user's role must be in the list.
    enabled_roles: Mapped[Optional[list]] = mapped_column(JSONB)  # list[str]

    # Deterministic percentage rollout (0-100). 0 = disabled for rollout; 100
    # = enabled for everyone who passed the project/role gates. Bucket hash is
    # ``sha1(f"{key}:{user_id or project_id}")`` for stable assignment.
    rollout_percent: Mapped[int] = mapped_column(Integer, default=100, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), server_default=func.now(),
    )
    # Last admin to change the flag — populated by the router from the JWT claims.
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


# ── LLM Cost Budget (Tier 1 item 2) ──────────────────────────────────────────
#
# Usage-based billing primitive. Every project gets:
#
# * ``ProjectLlmQuota`` (optional, one row per project) — the billing config:
#   how many included dollars per period, the overage rate, the hard cap,
#   and what to do when the cap is hit (soft warn, auto-downgrade to ML,
#   auto-downgrade to rules, or hard block).
#
# * ``ProjectLlmUsage`` (one row per project per period) — the running meter:
#   atomically incremented by ``services/llm_cost_budget.record_usage`` from
#   ``BaseAgent.mark_stage_done`` every time a stage persists its cost.
#
# When no ``ProjectLlmQuota`` row exists the project is considered unlimited —
# usage is still recorded for reporting, but no cap is enforced.
#
# The at-cap behaviour is evaluated inside ``analysis_agent.run`` *before*
# the per-test routing decision so every classification for the rest of the
# stage sees the downgraded mode. The downgrade is recorded as a decision
# log entry so the decision trail UI surfaces it.


class QuotaCapAction(str, PyEnum):
    SOFT_WARN = "SOFT_WARN"                         # log + metric, do not gate
    AUTO_DOWNGRADE_TO_ML = "AUTO_DOWNGRADE_TO_ML"   # force analysis_mode=ml
    AUTO_DOWNGRADE_TO_RULES = "AUTO_DOWNGRADE_TO_RULES"  # force analysis_mode=rules
    HARD_BLOCK = "HARD_BLOCK"                        # refuse LLM work entirely


class ProjectLlmQuota(Base):
    """Per-project LLM spend config used by the usage-based billing gate."""
    __tablename__ = "project_llm_quota"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Billing period length. Currently only ``MONTHLY`` is supported; the
    # column exists so we can add daily/quarterly budgets without a migration.
    period_type: Mapped[str] = mapped_column(String(20), default="MONTHLY", nullable=False)

    # Dollars included in the plan per period (what the customer pre-paid for).
    included_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    # Billing-dashboard figure (overage_usd x this = charge, AIC-06:
    # ``llm_cost_budget.overage_figures``); never enforced.
    overage_rate_usd: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)

    # The absolute ceiling. Below ``hard_cap_usd`` the ``at_cap_action`` may
    # trigger at ``soft_warn_pct``. Above ``hard_cap_usd`` the hard action
    # always fires regardless of config.
    hard_cap_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    # Percentage of ``hard_cap_usd`` at which the configured action starts
    # firing. Default 100 means "only trigger at the hard cap". Setting it to
    # 80 gives ops a warning lane that surfaces on the billing page before
    # customers hit the wall.
    soft_warn_threshold_pct: Mapped[int] = mapped_column(Integer, default=100, nullable=False)

    # Behaviour when usage crosses ``soft_warn_threshold_pct * hard_cap_usd``.
    at_cap_action: Mapped[str] = mapped_column(
        String(32),
        default=QuotaCapAction.AUTO_DOWNGRADE_TO_ML.value,
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), server_default=func.now(),
    )
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


# ── Flaky Auto-Quarantine (Tier 1 item 3) ───────────────────────────────────
#
# Workflow:
#
#   [DETECTED] agent spots a flaky pattern
#        ↓ (agent proposes immediately if flip-rate >= configured floor)
#   [PROPOSED] waiting for QA Lead approval
#        ↓ (QA Lead clicks Approve)            ↘ (Reject)
#   [APPROVED] approved, will be active on next ingestion  → [REJECTED]
#        ↓ (first ingestion after approval)
#   [QUARANTINED] active — test cases tagged 'quarantined', excluded
#                  from release gate scoring                ↙ (Release manually)
#        ↓ (quarantine window nearing end)                  → [RELEASED]
#   [RECHECK_SCHEDULED] celery beat task evaluates recent runs
#        ↓ flip-rate below threshold → [RELEASED]
#        ↓ flip-rate still high → [RE_QUARANTINED] (fresh window, fresh
#          recheck_at) ── and that row is swept back to [RECHECK_SCHEDULED]
#          when the new recheck_at passes, so the cycle repeats until the
#          test either stabilises (→ RELEASED) or is released by hand.
#
# NOTE: a re-quarantine KEEPS the status RE_QUARANTINED — it does not write
# QUARANTINED again. Both are therefore windowed, sweepable states, and any
# sweep over one must cover the other (see flaky_quarantine_service.
# _RECHECKABLE_STATES). This comment used to claim the row went back to
# QUARANTINED; it never did, and the sweep that only selected QUARANTINED
# left every re-quarantined test stranded in an active state for ever.
#
# Auxiliary terminal states:
#   - EXPIRED  — proposal sat in PROPOSED too long without action
#   - REJECTED — QA Lead refused the proposal
#
# Uniqueness: at most one row per (project_id, test_fingerprint) may be in a
# live (non-terminal) state at a time. Terminal-state rows are retained
# as history so QA leads can see previous quarantine decisions for a test.


class FlakyQuarantineStatus(str, PyEnum):
    DETECTED = "DETECTED"
    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    QUARANTINED = "QUARANTINED"
    RECHECK_SCHEDULED = "RECHECK_SCHEDULED"
    RELEASED = "RELEASED"
    RE_QUARANTINED = "RE_QUARANTINED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


# Non-terminal states — used in the partial UNIQUE index and the "active
# quarantine" lookup that the ingestion pipeline runs on every ingest.
_LIVE_QUARANTINE_STATES = (
    FlakyQuarantineStatus.DETECTED.value,
    FlakyQuarantineStatus.PROPOSED.value,
    FlakyQuarantineStatus.APPROVED.value,
    FlakyQuarantineStatus.QUARANTINED.value,
    FlakyQuarantineStatus.RECHECK_SCHEDULED.value,
    FlakyQuarantineStatus.RE_QUARANTINED.value,
)


# ── Failure attribution verdict (roadmap Phase 4, migration 0133) ──────────
#
# One composed verdict per failure, with the five signals it was composed from
# stored beside it. The snapshot is not decoration: when a verdict disagrees
# with an engineer the useful question is WHICH INPUT was wrong, and that is
# unanswerable from a bare label. Signals also move (scores recompute nightly,
# clusters rebuild on a window), so without the snapshot yesterday's verdict
# cannot be explained with today's data.
#
# There is deliberately no "suppressed" column. Roughly 1 in 6 newly-flaky
# tests reflected a real production bug, so the schema does not offer the
# option of silencing a failure.
class FailureAttribution(Base):
    __tablename__ = "failure_attribution"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    test_case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_cases.id", ondelete="CASCADE"), nullable=False,
    )
    test_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False,
    )
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    # Ranks what a human sees. Never used to hide anything.
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    rationale: Mapped[str] = mapped_column(String(1000), default="", nullable=False)
    inputs: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )

    __table_args__ = (
        Index("ux_failure_attribution_test_case", "test_case_id", unique=True),
        Index("ix_failure_attribution_run", "test_run_id"),
        Index("ix_failure_attribution_project_verdict", "project_id", "verdict"),
    )


# ── Systemic flake clusters (roadmap Phase 3, migration 0132) ──────────────
#
# Tests that fail TOGETHER across runs. Deliberately NOT ``FailureCluster``:
# that one is keyed test_run_id (within a single run) and built by semantic
# embedding of error messages, whereas this is across runs and built from
# literal co-failure. Two tests can co-fail on every network blip while
# reporting entirely different errors — message similarity would never join
# them.
class SystemicFlakeCluster(Base):
    __tablename__ = "systemic_flake_cluster"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    cluster_key: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(String(500), nullable=False)
    # NULL / "unknown" is a legitimate answer. Naming a cause we cannot
    # evidence would be exactly the fabrication this roadmap exists to avoid.
    cause_family: Mapped[Optional[str]] = mapped_column(String(40))
    size: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cohesion: Mapped[Optional[float]] = mapped_column(Float)
    co_failure_runs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    window_days: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
    # VIZ-207 (migration 0193): sha256 of the sorted member fingerprints, first
    # 32 hex chars (``systemic_cluster_service.membership_key``). ``cluster_key``
    # is a RANK ("sfc_001" = the largest tonight) and row ids change on every
    # sweep (full delete + re-insert); this is the identity that survives a
    # sweep -- for an UNCHANGED member set only: one test joining or leaving is
    # a new key. NULL only for a row written by pre-0193 code.
    membership_key: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        Index("ux_systemic_cluster_project_key", "project_id", "cluster_key", unique=True),
        # Non-unique on purpose: a duplicate written by a bug must not abort the
        # nightly store_clusters (unique only on (project_id, cluster_key)).
        Index("ix_systemic_cluster_project_membership", "project_id", "membership_key"),
    )


class SystemicFlakeClusterMember(Base):
    __tablename__ = "systemic_flake_cluster_member"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cluster_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("systemic_flake_cluster.id", ondelete="CASCADE"), nullable=False,
    )
    # Fingerprint, not test_case_id: membership is about the TEST across runs.
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    test_name: Mapped[Optional[str]] = mapped_column(String(1000))
    failure_runs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    __table_args__ = (
        Index(
            "ux_systemic_member_cluster_fingerprint",
            "cluster_id", "test_fingerprint", unique=True,
        ),
    )


class SystemicClusterEpic(Base):
    """A Jira epic a person filed for a recurring systemic cluster (W36 STRAT-03; migration 0255).

    Keyed by ``membership_key`` -- the cluster identity that survives the
    nightly delete + re-insert of ``systemic_flake_cluster`` (for an UNCHANGED
    member set). A member change is a new key and so no link (OD-4: no overlap
    matching). One epic per (project, membership_key): ``uq_sce_project_membership``.
    ``cluster_label`` / ``member_fingerprints`` snapshot the cluster at filing.
    Never a ``Defect`` row (it would count in /defects, the KPIs and the gate).
    """

    __tablename__ = "systemic_cluster_epics"
    __table_args__ = (
        Index("uq_sce_project_membership", "project_id", "membership_key", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE", name="fk_sce_project_id_projects"),
        nullable=False,
    )
    membership_key: Mapped[str] = mapped_column(String(32), nullable=False)
    jira_key: Mapped[str] = mapped_column(String(50), nullable=False)
    jira_url: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    cluster_label: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    member_fingerprints: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL", name="fk_sce_created_by_users"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )


# ── Continuous flakiness score (roadmap Phase 2, migration 0131) ───────────
#
# A bounded 0-1 score fused from four signals, replacing a binary label. The
# components and weights are stored with it so the score can be decomposed and
# recomputed — a number users cannot audit is a number they are asked to trust
# on faith.
#
# ``confidence`` is separate from ``score`` on purpose: a test seen 4 times and
# one seen 400 can both yield 0.5, and collapsing that is how a thin-history
# guess starts looking like a measurement.
class FlakyScore(Base):
    __tablename__ = "flaky_score"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    test_name: Mapped[Optional[str]] = mapped_column(String(1000))
    score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    components: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    weights: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    observation_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    confidence: Mapped[str] = mapped_column(String(20), default="none", nullable=False)
    window_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )

    __table_args__ = (
        Index("ux_flaky_score_project_fingerprint", "project_id", "test_fingerprint", unique=True),
        Index("ix_flaky_score_project_score", "project_id", "score"),
    )


# ── Flaky-classifier calibration (roadmap Phase 0, migration 0130) ─────────
#
# Measured quality of the error-signature matching we already ship, per
# project. Published measurement of that technique found specificity swinging
# from 100% to no-better-than-random ACROSS projects, so "does our classifier
# work here?" is a per-project empirical question, not a global assumption.
#
# Written by a scheduled backtest; read by nobody in Phase 0 — measuring is the
# whole deliverable. A later phase gates suppression on these numbers.
class FlakyClassifierCalibration(Base):
    __tablename__ = "flaky_classifier_calibration"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    method: Mapped[str] = mapped_column(String(50), nullable=False)
    # NULL means "not enough data to answer" — never coerce this to 0.0, which
    # would read as "measured, and terrible" instead of "unmeasured".
    specificity: Mapped[Optional[float]] = mapped_column(Float)
    sample_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    true_negatives: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    false_positives: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    insufficient_reason: Mapped[Optional[str]] = mapped_column(String(200))
    window_days: Mapped[int] = mapped_column(Integer, default=90, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )

    __table_args__ = (
        Index("ux_flaky_calibration_project_method", "project_id", "method", unique=True),
    )


# ── Flaky detection timing (roadmap Phase 6, migration 0135) ───────────────
#
# When a test entered the corpus, and when the system first had a defensible
# thing to say about it. Both ends have to be OBSERVED — an inferred first-seen
# would track whatever window happened to be read rather than the test's own
# history — so the first observation is written once and never recomputed.
#
# ``first_seen_is_exact`` is the honesty column: true only when the
# fingerprint's earliest surviving run falls inside the window that screened
# it. Rows where it is false are excluded from latency statistics rather than
# contributing a fabricated zero.
class FlakyDetectionState(Base):
    __tablename__ = "flaky_detection_state"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    test_name: Mapped[Optional[str]] = mapped_column(String(1000))
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
    )
    first_seen_is_exact: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False,
    )
    screen_reason: Mapped[str] = mapped_column(String(32), nullable=False)
    first_screened_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # NULL means "still unscoreable" — a real state, not a missing value.
    first_scored_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    first_scored_confidence: Mapped[Optional[str]] = mapped_column(String(20))
    observation_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_swept_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )

    __table_args__ = (
        Index(
            "ux_flaky_detection_state_project_fingerprint",
            "project_id",
            "test_fingerprint",
            unique=True,
        ),
        Index("ix_flaky_detection_state_project_scored", "project_id", "first_scored_at"),
        Index("ix_flaky_detection_state_project_swept", "project_id", "last_swept_at"),
    )


# ── Performance Baselines (Tier 2 item 10) ─────────────────────────────────
#
# Running duration statistics per (project_id, test_fingerprint). Used by
# ``perf_regression_service`` to detect per-test latency spikes and surface
# them as a first-class category in release gate scoring.
#
# Design: rolling stats updated in O(1) by Welford's online algorithm so
# we never have to scan the full TestCase history at scoring time. The
# nightly beat task ``refresh_perf_baselines`` sweeps new test cases
# into their baselines; the release gate reads the table directly.


class PerfBaseline(Base):
    """Per-test running duration statistics."""
    __tablename__ = "perf_baselines"
    __table_args__ = (
        Index("ix_perf_baseline_project", "project_id"),
        UniqueConstraint(
            "project_id", "test_fingerprint", name="uq_perf_baseline_fingerprint",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)

    # Denormalized for the release gate UI — avoids a second lookup per
    # baseline when rendering "top perf regressions".
    test_name: Mapped[Optional[str]] = mapped_column(String(500))
    suite_name: Mapped[Optional[str]] = mapped_column(String(500))

    sample_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    mean_ms: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # Welford accumulator for variance — see ``perf_regression_service``.
    # Stored as-is so the nightly refresh can keep extending the series
    # without re-scanning history.
    m2: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    stddev_ms: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    p95_ms: Mapped[Optional[float]] = mapped_column(Float)
    last_observed_ms: Mapped[Optional[int]] = mapped_column(Integer)
    last_observed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )


# ── Outbound Webhook Subscriptions (Tier 2 item 6) ─────────────────────────
#
# Per-project customer-managed subscriptions to TestLookup events. When a
# supported event fires (``run.completed``, ``defect.promoted``, etc.) the
# webhook service scans active subscriptions that include the event type
# in their ``events`` list and enqueues one delivery job per match.
#
# The secret used to HMAC-sign each delivery lives in ``secret_service``
# under scope ``webhook_subscription`` so a DB dump cannot recover it.
# This table stores only the boolean ``has_secret`` flag for the UI.


class WebhookSubscription(Base):
    """Customer-managed outbound webhook subscription."""
    __tablename__ = "webhook_subscriptions"
    __table_args__ = (
        Index("ix_webhook_sub_project", "project_id"),
        Index("ix_webhook_sub_enabled", "enabled", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    target_url: Mapped[str] = mapped_column(String(1000), nullable=False)

    # Array of event types this subscription wants — e.g.
    # ``["run.completed", "defect.promoted"]``. Validated server-side
    # against the ``SUPPORTED_EVENTS`` set in
    # ``services/webhook_service.py`` before insert/update.
    events: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    has_secret: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Per-subscription retry budget. The delivery Celery task honours
    # this — defaults to 5 attempts so a transient outage still delivers
    # via exponential backoff.
    max_retries: Mapped[int] = mapped_column(Integer, default=5, nullable=False)

    # Bookkeeping surfaces to the settings UI + Integration Health page.
    last_delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_failure_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    failure_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_delivered: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Circuit breaker (migration 0224, W10 INT-07). ``failure_count`` above
    # counts ATTEMPTS and is never reset; ``consecutive_failures`` counts
    # DELIVERIES that ended FAILED or DLQ with this subscription's bookkeeping
    # (a retried attempt counts once, when its retries are spent), and a
    # SUCCESS resets it to 0. When it reaches ``breaker_threshold`` the
    # subscription is paused: ``enabled = false``, ``disabled_reason =
    # 'circuit_open'``, ``disabled_at`` stamped. A person's disable writes
    # ``'manual'``; Re-enable resets the counter and clears both.
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    breaker_threshold: Mapped[int] = mapped_column(Integer, default=10, server_default="10", nullable=False)
    disabled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    disabled_reason: Mapped[Optional[str]] = mapped_column(String(40))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class WebhookDelivery(Base):
    """Audit trail for every webhook delivery attempt.

    One row per (subscription, event emission). Retries update the same
    row — ``attempt_count`` is incremented and the final outcome lands in
    ``status``. Rows older than 30 days are pruned by a celery beat task
    to keep the table bounded.
    """
    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        Index("ix_webhook_delivery_sub_created", "subscription_id", "created_at"),
        Index("ix_webhook_delivery_status", "status", "created_at"),
        Index(
            "ix_webhook_delivery_dispatch_due",
            "status",
            "next_dispatch_at",
        ),
        Index(
            "uq_webhook_delivery_delivery_key",
            "delivery_key",
            unique=True,
        ),
        Index("ix_webhook_delivery_run_id", "run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    subscription_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("webhook_subscriptions.id", ondelete="CASCADE"), nullable=False,
    )
    run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    event_payload: Mapped[Optional[dict]] = mapped_column(JSONB)  # full JSON sent to the target
    delivery_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # PENDING | SENDING | PROCESSING | SUCCESS | FAILED | DLQ
    status: Mapped[str] = mapped_column(String(20), default="PENDING", nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    dispatch_attempts: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, server_default="0"
    )
    dispatch_failures: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, server_default="0"
    )
    next_dispatch_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dispatch_lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dispatch_token: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    http_status: Mapped[Optional[int]] = mapped_column(Integer)
    response_preview: Mapped[Optional[str]] = mapped_column(String(2000))
    error: Mapped[Optional[str]] = mapped_column(Text)

    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── GitHub Integration (Tier 1 item 5) ─────────────────────────────────────
#
# Per-project outbound GitHub Checks API integration. When a test run
# finishes, the ingestion pipeline posts a check run to the commit SHA
# from the run, giving developers a green/red check on their PR that
# deep-links back to Run Intelligence.
#
# Token storage: the Personal Access Token is NOT stored on this row.
# Instead, ``services/secret_service`` holds the encrypted value under
# scope ``github_integration`` + key ``project:{project_id}:pat``. This
# row only holds a boolean ``has_pat`` hint for the UI so we can render
# "token configured" without exposing the value.


class GitHubIntegration(Base):
    """Per-project GitHub Checks API integration config."""
    __tablename__ = "github_integrations"
    __table_args__ = (
        Index("ix_github_integrations_project", "project_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    repo_owner: Mapped[str] = mapped_column(String(255), nullable=False)
    repo_name: Mapped[str] = mapped_column(String(255), nullable=False)

    # Defaults to public GitHub. Enterprise customers override this to
    # e.g. ``https://ghe.corp.example.com/api/v3`` so the service points
    # at GitHub Enterprise Server. No trailing slash.
    api_base_url: Mapped[str] = mapped_column(
        String(500),
        default="https://api.github.com",
        nullable=False,
    )

    # Cosmetic only — the real token lives in secret_service under
    # scope "github_integration", key "project:{project_id}:pat". This
    # flag lets the UI show "token configured" without roundtripping
    # through the secret service for the list view.
    has_pat: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # W19 INT-06 (migration 0234): ``pat`` (the stored PAT) or ``app`` (an
    # installation token minted from the deployment's GitHub App via
    # ``services/github_auth.py``, the ONLY reader of either credential).
    auth_kind: Mapped[str] = mapped_column(String(10), default="pat", server_default="pat", nullable=False)
    installation_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)

    # PMF US-4.1 — sticky PR summary comment mode (migration 0102):
    # off | failures_only | always. ``failures_only`` still UPDATES an
    # existing marker comment on a green run so a red→green PR shows green.
    pr_comment_mode: Mapped[str] = mapped_column(
        String(20),
        default="failures_only",
        server_default="failures_only",
        nullable=False,
    )

    # Last successful post bookkeeping — surfaced on the Integration
    # Health dashboard so stale configs are visible.
    last_posted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    last_error_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class GitLabIntegration(Base):
    """Per-project GitLab integration config (PMF Epic 3 US-3.1).

    Mirror of ``GitHubIntegration`` for GitLab (self-managed or gitlab.com).
    Drives the sticky **MR note** (US-3.2) and **commit status** (US-3.2)
    outbound surfaces. The PAT lives in ``secret_service`` under scope
    ``gitlab_integration``, key ``project:{project_id}:pat`` — never a column,
    so a DB dump cannot recover active tokens.
    """
    __tablename__ = "gitlab_integrations"
    __table_args__ = (
        Index("ix_gitlab_integrations_project", "project_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False,
    )

    # Self-managed instances override this to e.g. ``https://gitlab.mycorp.com``.
    # The API root is ``{base_url}/api/v4``. No trailing slash.
    base_url: Mapped[str] = mapped_column(
        String(500),
        default="https://gitlab.com",
        server_default="https://gitlab.com",
        nullable=False,
    )

    # URL-encoded ``group/project`` path OR numeric project id. Matches the
    # run's ``ci_repo`` (``CI_PROJECT_PATH``) for the MR-note repo guard.
    project_path: Mapped[str] = mapped_column(String(500), default="", server_default="", nullable=False)

    # Sticky MR note mode — off | failures_only | always. ``failures_only``
    # still UPDATES an existing marker note on a green run so a red→green MR
    # shows green.
    mr_comment_mode: Mapped[str] = mapped_column(
        String(20),
        default="failures_only",
        server_default="failures_only",
        nullable=False,
    )

    # Whether to POST a commit status (pipeline "check") per run verdict.
    commit_status_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False,
    )

    # Cosmetic — the real token lives in secret_service. Lets the UI show
    # "token configured" without roundtripping the secret service.
    has_pat: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False,
    )

    # Integration Health bookkeeping.
    last_posted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    last_error_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


# ── Release Compliance Export Pack (Tier 1 item 4) ─────────────────────────
#
# One row per generated signoff ZIP. The actual pack lives in MinIO — this
# table is the authoritative index so ops can find every pack ever produced
# for a given release, verify its SHA-256 manifest, and re-download it for
# regulators. Rows are retained for the full retention window even after
# the release itself is deleted (``ondelete=SET NULL`` on ``release_id``)
# so the audit trail survives production housekeeping.


class CompliancePack(Base):
    """Generated compliance export pack (ZIP) for a release decision."""
    __tablename__ = "compliance_packs"
    __table_args__ = (
        Index("ix_compliance_packs_release", "release_id"),
        Index("ix_compliance_packs_project", "project_id", "generated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    release_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("releases.id", ondelete="SET NULL"),
        nullable=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    # Which test run the decision was computed against. Kept even if the
    # run is later purged — the snapshot we captured into the pack remains
    # in MinIO, this column is just a pointer for fast lookups.
    test_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"),
        nullable=True,
    )

    # MinIO object key for the ZIP. Bucket is implicit (``compliance-packs``).
    minio_key: Mapped[str] = mapped_column(String(500), nullable=False)

    # SHA-256 of the generated manifest.json. ``manifest.json`` itself
    # contains SHA-256 digests of every other file in the ZIP, so this
    # single hex digest is the root of a **tamper-EVIDENT checksum chain**:
    # if this hash matches the manifest, and the manifest matches each
    # file, the pack is unmodified since generation.
    #
    # Signed since W11 (REL-11, migration 0225): a new pack also carries
    # ``signature.json``, an Ed25519 signature by the deployment's key over
    # this digest, the pack id and the key id (``signature`` /
    # ``signing_key_id`` below). ``signature.json`` sits OUTSIDE the chain it
    # signs -- manifest.json never lists it -- so this digest is computed
    # exactly as before. Signing proves the deployment's key signed this
    # exact manifest. The private key is stored encrypted beside the data
    # (Fernet under APP_SECRET_KEY), so it defends against storage-only
    # tampering, NOT against an actor holding both the database and
    # APP_SECRET_KEY: keep the public key and the digests off-host (WORM /
    # object lock on the compliance-packs bucket) for that.
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # Base64 Ed25519 signature over services.compliance_signing.SIGNED_STATEMENT
    # (pack id, manifest_sha256, key id). NULL = unsigned: every pack generated
    # before 0225, or one generated while the signing key was unreadable.
    signature: Mapped[Optional[str]] = mapped_column(Text)
    # compliance_signing_keys.key_id. No FK on purpose: an id the keys table
    # does not know verifies as ``unknown_key`` instead of failing a join.
    signing_key_id: Mapped[Optional[str]] = mapped_column(String(64))

    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Retention window. Default 7 years (2557 days) matches the common
    # SOX/HIPAA/SOC-2 retention floor; ADMIN can override at generation time.
    retention_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
    )

    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
    generated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Structured metadata written by the service: policy_version, run_id,
    # recommendation, dim_scores. Lets the list view render without pulling
    # the ZIP.
    metadata_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB)
    notes: Mapped[Optional[str]] = mapped_column(Text)


class ComplianceSigningKey(Base):
    """The deployment's Ed25519 compliance-pack signing keys (migration 0225, W11 REL-11, D14).

    The PUBLIC key lives here for ever (an old pack keeps verifying after a
    rotation); the PRIVATE key lives only in secret_refs (scope
    SIGNING_SECRET_SCOPE, key_name = key_id), Fernet-encrypted by
    secret_service, and is expired (ciphertext cleared) when the key is
    retired. At most one active key (uq_compliance_signing_keys_active).
    """
    __tablename__ = "compliance_signing_keys"
    __table_args__ = (
        Index(
            "uq_compliance_signing_keys_active",
            "algorithm",
            unique=True,
            postgresql_where=text("retired_at IS NULL"),
            # The same partial index where tests build the table on SQLite;
            # without it a retired key beside the active one would collide.
            sqlite_where=text("retired_at IS NULL"),
        ),
    )

    # "k-" + the first 16 hex of sha256(raw 32-byte public key).
    key_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    algorithm: Mapped[str] = mapped_column(
        String(20), nullable=False, default="ed25519", server_default="ed25519",
    )
    # SubjectPublicKeyInfo PEM. Never the private key.
    public_key_pem: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
    created_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    retired_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    retired_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    # The rotation's typed reason (settings_audit_log holds field names only).
    retired_reason: Mapped[Optional[str]] = mapped_column(String(500))


class FlakyQuarantineRequest(Base):
    """Workflow record for proposing, approving, and enforcing quarantine
    of a flaky test.

    One row per quarantine lifecycle. When an approved quarantine is
    ``RELEASED`` and the test flakes again, a fresh row is created rather
    than reusing the old one — this keeps the history immutable and lets
    QA leads see every past decision on the same test.
    """
    __tablename__ = "flaky_quarantine_requests"
    __table_args__ = (
        Index("ix_fqr_project_status", "project_id", "status"),
        Index("ix_fqr_fingerprint", "project_id", "test_fingerprint"),
        # Partial unique: only one LIVE row per (project, fingerprint). Uses
        # a raw ``text()`` predicate because Alembic's autogenerate cannot
        # express enum-membership with mapped_column metadata alone. The
        # corresponding index is created in migration 0065.
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    test_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    test_name: Mapped[Optional[str]] = mapped_column(String(500))   # denormalized for display
    suite_name: Mapped[Optional[str]] = mapped_column(String(500))  # denormalized for display

    status: Mapped[str] = mapped_column(
        String(32),
        default=FlakyQuarantineStatus.PROPOSED.value,
        nullable=False,
    )

    # Detection context — populated when the agent or a human creates the row.
    detection_method: Mapped[str] = mapped_column(String(50), default="pass_fail_ratio")
    flip_rate: Mapped[Optional[float]] = mapped_column(Float)          # 0.0-1.0
    flip_window_size: Mapped[Optional[int]] = mapped_column(Integer)   # runs considered
    pass_count: Mapped[Optional[int]] = mapped_column(Integer)
    fail_count: Mapped[Optional[int]] = mapped_column(Integer)

    # Lifecycle timestamps.
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
    last_failure_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    proposed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # D-53 (migration 0260): the person who proposed it; NULL = detected
    # automatically (or proposed before 0260). SET NULL keeps the row when the
    # user is deleted.
    proposed_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    approved_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    rejected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    rejected_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    # Quarantine window — populated on approval.
    quarantine_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    quarantine_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    quarantine_duration_days: Mapped[int] = mapped_column(Integer, default=14, nullable=False)
    recheck_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # Structured rationale for display — used by both the detection agent
    # ({"method": "...", "flip_rate": 0.42, "sample_size": 20, "last_5": "PFPFP"})
    # and by humans to record the reason for approve/reject/release.
    rationale: Mapped[Optional[dict]] = mapped_column(JSONB)
    reviewer_notes: Mapped[Optional[str]] = mapped_column(Text)

    # ── Lifecycle: owner + ticket + SLA (PMF US-5.4, migration 0104) ────────
    # Resolved on activation via the ownership rules for the test's suite,
    # falling back to the approving QA lead. SET NULL so deleting a user
    # never breaks the quarantine history.
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    # Auto-created INTERNAL defect record (Jira posting is Epic 6).
    defect_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("defects.id", ondelete="SET NULL"), nullable=True,
    )
    # SLA snapshot taken at activation (project policy default at that
    # moment). NULL on rows quarantined before 0104 — no SLA is enforced
    # retroactively for them.
    sla_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Precomputed ``quarantine_start + sla_days`` — the staleness sweep and
    # the ``stale`` property compare against this instead of re-deriving.
    stale_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Set (once) by the staleness sweep when it emits test.quarantine_stale
    # — the idempotency anchor for the once-per-entry notification.
    stale_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # ── Lifecycle: auto-promotion out of quarantine (PMF US-5.5) ────────────
    # Consecutive fully-PASSED runs since activation; a single FAILED/BROKEN
    # result resets it to 0. Advanced at run finalization by
    # ``flaky_quarantine_service.update_quarantine_stability``.
    consecutive_passes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Idempotency stamp: the last run that advanced the counter — a
    # re-finalized (or Celery-retried) run advances nothing.
    last_stability_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True,
    )
    # True once the pass streak reaches the project policy threshold and
    # auto_promote is OFF — surfaced on /quarantine + the CI manifest so a
    # QA lead can one-click release. Reset to False when a failure breaks
    # the streak.
    ready_to_promote: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Once-per-crossing anchor for the optional test.ready_to_unquarantine
    # notification (cleared when a failure resets the streak).
    ready_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )

    @property
    def stale(self) -> bool:
        """True when this quarantine is currently effective AND has out-lived
        its SLA window. Derived (not stored) so list/manifest responses are
        always current without waiting for the sweep."""
        if self.stale_at is None or self.status not in (
            FlakyQuarantineStatus.QUARANTINED.value,
            FlakyQuarantineStatus.RECHECK_SCHEDULED.value,
            FlakyQuarantineStatus.RE_QUARANTINED.value,
        ):
            return False
        stale_at = self.stale_at
        if stale_at.tzinfo is None:
            stale_at = stale_at.replace(tzinfo=timezone.utc)
        return stale_at <= datetime.now(timezone.utc)


class QuarantineLifecyclePolicy(Base):
    """Per-project quarantine lifecycle configuration (PMF US-5.4/5.5/5.6).

    One row per project; a MISSING row resolves to the defaults in
    ``flaky_quarantine_service.EffectiveLifecyclePolicy`` (SLA 14 days,
    no auto-defect, no auto-promote, promote after 20 consecutive passes,
    detection floor 20% flip rate over 10 runs) — no project-creation hook
    needed.
    """
    __tablename__ = "quarantine_lifecycle_policies"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True,
    )
    # US-5.4 — days an active quarantine may sit before it is flagged stale.
    sla_days: Mapped[int] = mapped_column(Integer, default=14, nullable=False)
    # US-5.4 — auto-create an internal defect record on activation.
    auto_create_defect: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # US-5.5 — release automatically at the pass-streak threshold; when
    # False the row is only flagged ready_to_promote for human release.
    auto_promote: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    promote_after_passes: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    # Migration 0134. How many tests may sit in quarantine at once before the
    # UI warns. Crossing it warns, never blocks — refusing to quarantine a
    # genuinely broken test would just push the noise back into the build.
    # 0 means unlimited. Fowler's <=8 is a rule of thumb, so it is per-project.
    max_active_quarantined: Mapped[int] = mapped_column(
        Integer, default=8, server_default="8", nullable=False,
    )
    # US-5.6 — auto-quarantine proposal thresholds consumed by the flaky
    # sentinel agent (flips-in-window floor).
    detection_flip_rate_threshold: Mapped[float] = mapped_column(Float, default=0.20, nullable=False)
    detection_min_runs: Mapped[int] = mapped_column(Integer, default=10, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )


class ValueMetricAssumptions(Base):
    """Per-project tunable assumptions for the engineer-hours-saved model
    (PMF US-12.1, migration 0112).

    One row per project; a MISSING row resolves to the defaults in
    ``value_metrics_service.EffectiveAssumptions`` (triage 20 min/failure,
    blocked-run wait 30 min, defect filing 15 min) — no project-creation
    hook needed (same pattern as ``QuarantineLifecyclePolicy``).

    Every defaulted column carries a matching ``server_default`` so the
    migration DDL and the ORM cannot drift (the #433 lesson).
    """
    __tablename__ = "value_metric_assumptions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True,
    )
    # Minutes of engineer time avoided per auto-clustered failure. Default 20
    # sits inside the published 15-25 min refocus/context-switch band.
    triage_minutes_per_failure: Mapped[float] = mapped_column(
        Float, default=20.0, server_default=text("20.0"), nullable=False,
    )
    # Minutes of wait cost avoided per CI run unblocked by quarantine.
    blocked_run_wait_minutes: Mapped[float] = mapped_column(
        Float, default=30.0, server_default=text("30.0"), nullable=False,
    )
    # Minutes of defect-filing/round-trip time avoided per duplicate failure absorbed.
    defect_filing_minutes: Mapped[float] = mapped_column(
        Float, default=15.0, server_default=text("15.0"), nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class RunTombstone(Base):
    """A run that was deliberately deleted, and must not come back (0148, S2c).

    Five code paths create a ``TestRun`` from a caller-supplied id on a SELECT
    miss — the stream stub, ``persist_live_session``, the live-session drainer,
    the live-persist Celery task, and ``ingestion_pipeline`` when a ``run_id``
    is passed. Each is correct on its own terms; together they are why a
    per-run delete could not previously be offered. Delete a run while any is
    in flight and the row reappears seconds later with its events, objects and
    archive already gone.

    Refusing to delete an ``IN_PROGRESS`` run narrows that window but does not
    close it: a Celery task already holding the id does not re-read the status.

    ``run_id`` is the primary key and is deliberately NOT a foreign key to
    ``test_runs`` — the row it names has been deleted, which is the whole
    point. Retention retires tombstones on the audit clock so this does not
    become a table that only grows.
    """

    __tablename__ = "run_tombstones"
    __table_args__ = (
        Index("ix_run_tombstones_project_deleted", "project_id", "deleted_at"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    deleted_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    deletion_job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("deletion_jobs.id", ondelete="SET NULL"), nullable=True
    )


class DeletionJob(Base):
    """One record of a deletion actually happening (migration 0147, S2b).

    Retention already writes a purge record into ``settings_audit_log``, which
    is never purged and stays the compliance evidence. This table is the
    OPERATIONAL surface: what ran, what it removed, and — the part the audit row
    cannot express — whether it is still running, and whether it finished.

    **Written on its own session.** A ``failed`` or ``partial`` status written
    inside the transaction that failed is erased by that transaction's rollback,
    so the only states a same-session writer can ever record are the successful
    ones. Same reason the purge-audit row is written after the commit.

    ``resolved_run_ids`` records exactly which runs went, and ``candidate_hash``
    fingerprints that set. Today that is an audit detail; criteria deletion
    (S5) reuses both to freeze a previewed candidate set and refuse to execute
    if the world moved underneath it.

    Status vocabulary is limited to states something can actually reach:
    ``queued|previewed|running|awaiting_collection|completed|failed|partial|expired``.
    ``previewed`` was withheld until S5's preview endpoint gave it a producer;
    ``awaiting_collection`` (the criteria worker, after a verified ``collect``
    export) and ``expired`` (the export janitor beat) arrived with W22b's
    export-before-delete. ``cancelled`` is still NOT declared, because nothing
    can produce it — shipping a state nothing writes is the defect this epic
    catalogues elsewhere.

    Export before delete (W22b ACT-03, migration 0241): a criteria deletion
    may build an archive first (``export_tier`` / ``export_target``); nothing
    is deleted until ``export_verified_at`` is set (the stored archive was
    re-read and verified) and, for ``collect``, until an acknowledgement with
    the exact ``export_manifest_sha256`` arrives before ``collect_expires_at``.
    """

    __tablename__ = "deletion_jobs"
    __table_args__ = (
        Index("ix_deletion_jobs_project_started", "project_id", "started_at"),
        Index("ix_deletion_jobs_status", "status"),
        # W22b (migration 0241): the export vocabularies of retention_vocab
        # (EXPORT_TIERS / EXPORT_TARGETS), NULL together = no export.
        CheckConstraint(
            "export_tier IS NULL OR export_tier IN ('summary', 'evidence', 'full')",
            name="ck_deletion_jobs_export_tier",
        ),
        CheckConstraint(
            "export_target IS NULL OR export_target IN ('collect', 'retain')",
            name="ck_deletion_jobs_export_target",
        ),
        CheckConstraint(
            "(export_tier IS NULL) = (export_target IS NULL)",
            name="ck_deletion_jobs_export_pair",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    #: scheduled | criteria | single_entity — see deletion_job_service.KIND_*.
    #: No other kind is declared: a value nothing writes is a filter that
    #: matches nothing forever.
    job_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #: queued | previewed | running | awaiting_collection | completed |
    #: failed | partial | expired — deletion_job_service.REACHABLE_STATUSES.
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")

    #: The validated criteria this job ran on. NULL for the scheduled purge,
    #: which runs on the project's policy rather than an ad-hoc selection.
    criteria: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    resolved_run_ids: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    candidate_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    counts: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    #: NULL = not measured. Never 0 — an unmeasured reclamation and a
    #: reclamation of nothing are opposite findings.
    #:
    #: Since W22b the criteria and single-run deletion workers write the
    #: EXACT object-store bytes under the deleted runs' safe prefixes (NULL
    #: when the listing failed). The scheduled purge lists no sizes and keeps
    #: NULL ("not measured") — unlike a 0 default, which would report every
    #: purge as having reclaimed nothing.
    bytes_reclaimed: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    holds_honoured: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    references_broken: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    requested_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # ── Export before delete (W22b ACT-03, migration 0241) ──────────────────
    # Every column nullable with no default: a job written before 0241 (and
    # every job without an export) reads NULL.
    #: retention_vocab.EXPORT_TIERS; NULL = no export.
    export_tier: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    #: retention_vocab.EXPORT_TARGETS; NULL together with export_tier.
    export_target: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    #: The stored ZIP's size (after verification).
    export_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    #: A collect acknowledgement must carry exactly this digest.
    export_manifest_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    #: SHA-256 of the whole stored object (the re-read compare; a header).
    export_archive_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    #: The storage key in the compliance bucket. NEVER in a response or a log line.
    export_location: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    #: Set by the worker after the stored archive was re-read and verified;
    #: deletion requires it.
    export_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: {"estimates": {...} (staged at preview), "run_ids_excluded", "missing_run_ids",
    #: "file_count", "objects_not_archived", "signing": {"state", "key_id"?}, "verify_attempts"}
    export_meta: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    collect_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The FIRST collect POST.
    collected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL", name="fk_deletion_jobs_acknowledged_by"), nullable=True,
    )


class ProjectDataJob(Base):
    """One project export or import (W24 ADM-05 phase 1: settings + catalog; migration 0247).

    A NEW table rather than a ``deletion_jobs`` kind: an import has no project
    until its transaction commits (``project_id`` NULL until then) and must
    survive the project it created being archived (``SET NULL``, never
    CASCADE). ``kind`` / ``status`` are the ``project_export_vocab``
    vocabularies (CHECKed). ``storage_key`` (the export archive, or the
    import's upload) is NEVER returned and never logged. W30 (migration 0252):
    ``options`` / ``upload`` / ``cleanup``, the ``uploading`` status (a parted
    import upload) and its CHECK.
    """

    __tablename__ = "project_data_jobs"
    __table_args__ = (
        CheckConstraint("kind IN ('export', 'import')", name="ck_project_data_jobs_kind"),
        CheckConstraint(
            "status IN ('uploading', 'queued', 'running', 'succeeded', 'failed', 'expired')",
            name="ck_project_data_jobs_status",
        ),
        CheckConstraint("status <> 'uploading' OR kind = 'import'", name="ck_project_data_jobs_uploading_is_import"),
        Index("ix_pdj_project_requested", "project_id", text("requested_at DESC")),
        # one queued / running export per project (409 export_running)
        Index(
            "uq_pdj_one_live_export", "project_id", unique=True,
            postgresql_where=text("kind = 'export' AND status IN ('queued', 'running')"),
        ),
        # the import's idempotency key; a failed job's token may be reused
        Index(
            "uq_pdj_import_token", "requested_by_id", "client_token", unique=True,
            postgresql_where=text("kind = 'import' AND status <> 'failed'"),
        ),
        Index("ix_pdj_status_requested", "status", "requested_at"),           # the janitor
        Index("ix_pdj_requester_kind", "requested_by_id", "kind", text("requested_at DESC")),   # "your imports"
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: project_export_vocab.JOB_KINDS
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    #: project_export_vocab.JOB_STATUSES
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="queued", server_default=text("'queued'"))
    #: export: the source; import: the created project (set IN the import transaction)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    #: export: the source's name at request time; import: the manifest's source name
    project_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    requested_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: import only: the idempotency token (uq_pdj_import_token)
    client_token: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    #: export: the archive; import: the upload (NULL once removed). NEVER in a response or a log line.
    storage_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    file_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    manifest_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    archive_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    signature: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    signing_key_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    #: export: rows written per entity; import: rows inserted per entity
    counts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    #: import: ProjectDataImportReport.model_dump(mode="json")
    report: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    #: {"done": int, "total": int} — tables finished / tables in the plan
    progress: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    #: project_export_vocab.ERROR_SENTENCES key; ``error`` is its sentence
    error_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: export only: finished_at + EXPORT_TTL_HOURS; the janitor removes the object after it
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: W30: export → ProjectDataOptions (include_history, history_days, max_runs); a parted import →
    #: {"parted": true, "parts", "bytes", "sha256"} (the start's whole-file digest — never logged); never NULL.
    #: The ORM default is the untyped '{}' (Postgres coerces it to jsonb exactly as 0252's '{}'::jsonb; the SQLite
    #: route / runner fixtures can create the table without patching it)
    options: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'"))
    #: W30: a parted import while status == "uploading": {"parts", "bytes", "received", "received_bytes",
    #: "part_sha256": {"<n>": hex}, "part_bytes": {"<n>": int}}; NULL otherwise (none_as_null: a Python None is SQL
    #: NULL, never the JSON null a plain JSONB column stores)
    upload: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    #: W30: an import's ledger of what it wrote OUTSIDE Postgres ({"project_id", "run_ids", "pipeline_ids"});
    #: deferred — never loaded by the list / job reads (undefer it where the runner / janitor needs it)
    cleanup: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True, deferred=True)


class SubjectRightsJob(Base):
    """One personal-data export or erasure of ONE person (W31 STRAT-12; migration 0253).

    A NEW table rather than a third ``project_data_jobs`` kind: W24's janitor and
    re-dispatcher read that table without a kind filter, and an erasure carries
    its own resumable state (``phase`` = the LAST phase committed). ``kind`` /
    ``status`` / ``source`` / ``phase`` are the ``subject_rights_vocab``
    vocabularies (CHECKed). ``subject_user_id`` is ``RESTRICT``: the user row is
    never deleted (an erasure pseudonymises it in place). ``storage_key`` (the
    export archive) is NEVER returned and never logged.
    """

    __tablename__ = "subject_rights_jobs"
    __table_args__ = (
        CheckConstraint("kind IN ('export', 'erasure')", name="ck_srj_kind"),
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'expired')", name="ck_srj_status",
        ),
        CheckConstraint("source IN ('self', 'admin', 'scim')", name="ck_srj_source"),   # W38 0256: + 'scim'
        CheckConstraint(
            "phase IS NULL OR phase IN ('lockout', 'postgres', 'objects', 'redis', 'done')", name="ck_srj_phase",
        ),
        # W38 0256: an erasure is started by an administrator or an IdP's SCIM DELETE, never self-service
        CheckConstraint("kind <> 'erasure' OR source IN ('admin', 'scim')", name="ck_srj_erasure_is_admin"),
        Index("ix_srj_subject_kind", "subject_user_id", "kind", text("requested_at DESC")),   # lists + refusals
        # one queued / running job per subject and kind (409 export_running / erasure_running)
        Index(
            "uq_srj_one_live_export", "subject_user_id", unique=True,
            postgresql_where=text("kind = 'export' AND status IN ('queued', 'running')"),
        ),
        Index(
            "uq_srj_one_live_erasure", "subject_user_id", unique=True,
            postgresql_where=text("kind = 'erasure' AND status IN ('queued', 'running')"),
        ),
        Index("ix_srj_status_requested", "status", "requested_at"),                           # the janitor
        Index("ix_srj_requester", "requested_by_id", text("requested_at DESC")),               # "my exports"
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: subject_rights_vocab.JOB_KINDS
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    #: subject_rights_vocab.JOB_STATUSES
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="queued", server_default=text("'queued'"))
    #: subject_rights_vocab.REQUEST_SOURCES — an erasure is "admin" or "scim" (ck_srj_erasure_is_admin, W38 0256)
    source: Mapped[str] = mapped_column(String(8), nullable=False, default="admin", server_default=text("'admin'"))
    #: erasure only: the LAST committed subject_rights_vocab.ERASURE_PHASES value
    phase: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    subject_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    requested_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: export: the archive (NULL once removed). NEVER in a response or a log line.
    storage_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    file_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    manifest_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    archive_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    signature: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    signing_key_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    #: export: rows per archive member; erasure: rows changed per inventory location key (merged per phase)
    counts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    #: subject_rights_vocab.ERROR_SENTENCES key; ``error`` is its sentence
    error_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: export only: finished_at + EXPORT_TTL_HOURS; the janitor removes the object after it
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class SubjectErasureRequest(Base):
    """A person's request to have their account erased (W38: W31 F-1; migration 0256).

    A request is NOT a job (D-1): ``POST /users/{id}/erasure`` stays the only
    thing that starts an erasure, and running it closes the pending request in
    the same commit (``accepted`` + ``erasure_job_id``, D-5). ``status`` /
    ``decline_code`` are the ``subject_rights_vocab.ERASURE_REQUEST_STATUSES`` /
    ``DECLINE_CODES`` vocabularies (CHECKed); there is no free text anywhere
    (D-2). One pending request per person (``uq_ser_one_pending``, D-3).
    ``subject_user_id`` is ``RESTRICT`` (the user row is never deleted); a
    decided row is kept and reads "Erased user" after the erasure (D-7).
    """

    __tablename__ = "subject_erasure_requests"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'withdrawn', 'declined', 'accepted')", name="ck_ser_status"),
        CheckConstraint("(status = 'pending') = (decided_at IS NULL)", name="ck_ser_decided"),
        CheckConstraint(
            "decline_code IS NULL OR decline_code IN ('legal_obligation', 'active_contract', "
            "'identity_unconfirmed', 'other')",
            name="ck_ser_decline_code",
        ),
        CheckConstraint("(status = 'declined') = (decline_code IS NOT NULL)", name="ck_ser_declined_has_code"),
        # one pending request per person (409 request_pending; the backstop of the route's FOR UPDATE)
        Index("uq_ser_one_pending", "subject_user_id", unique=True, postgresql_where=text("status = 'pending'")),
        Index("ix_ser_status_requested", "status", text("requested_at DESC")),                 # the queue
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    subject_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    #: subject_rights_vocab.ERASURE_REQUEST_STATUSES
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default=text("'pending'")
    )
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    #: set exactly when the request leaves "pending" (ck_ser_decided)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: the administrator who declined / whose erasure accepted it; NULL for a withdrawal and a SCIM erasure
    decided_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: subject_rights_vocab.DECLINE_CODES — set exactly for a declined request (ck_ser_declined_has_code)
    decline_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    #: the erasure that accepted the request
    erasure_job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("subject_rights_jobs.id", ondelete="SET NULL"), nullable=True
    )


class RetentionHold(Base):
    """A retention hold on a project, a release, a run or a compliance pack (W22a ACT-05, migration 0239).

    While a hold is LIVE (``released_at IS NULL AND (expires_at IS NULL OR
    expires_at > now)``) nothing it covers is purged or deleted: every purge
    and deletion path excludes it with a ``NOT EXISTS`` anti-join
    (``services/retention_hold_service.py``). A project hold has
    ``entity_id IS NULL`` and covers the whole project; a release hold also
    pins the release's runs, packs and their decision reports; a run hold (and
    every run a release hold pins) also pins its baseline run, one hop.

    ``entity_id`` deliberately has NO foreign key: the entity is polymorphic
    (``entity_type`` says which table), and it cannot be deleted while the
    hold lives. ``entity_label`` and the two ``*_by_name`` columns are
    snapshots taken when the row is written. A hold is never deleted —
    releasing it stamps ``released_at`` with a required ``release_reason``.
    The state (live / expired / released, ``retention_vocab.HOLD_STATES``) is
    derived on read and never stored.

    Every CHECK uses only ``length`` / ``trim`` / ``IN`` / boolean logic, so a
    SQLite ``create_all`` still builds the table; ``postgresql_where`` is
    ignored there.
    """

    __tablename__ = "retention_holds"
    __table_args__ = (
        CheckConstraint(
            "entity_type IN ('project', 'release', 'run', 'compliance_pack')",
            name="ck_retention_holds_entity_type",
        ),
        CheckConstraint(
            "(entity_type = 'project' AND entity_id IS NULL) OR (entity_type <> 'project' AND entity_id IS NOT NULL)",
            name="ck_retention_holds_entity_id",
        ),
        CheckConstraint("length(trim(reason)) >= 3", name="ck_retention_holds_reason"),
        CheckConstraint(
            "released_at IS NULL OR release_reason IS NOT NULL",
            name="ck_retention_holds_release_reason",
        ),
        Index(
            "ix_retention_holds_live", "project_id", "entity_type", "entity_id",
            postgresql_where=text("released_at IS NULL"),
        ),
        Index("ix_retention_holds_project_placed", "project_id", "placed_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    #: project | release | run | compliance_pack — ``retention_vocab.HOLD_ENTITY_TYPES``.
    entity_type: Mapped[str] = mapped_column(String(20), nullable=False)
    #: NULL = the whole project. Deliberately no FK (polymorphic).
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    #: Snapshot at placement ("release 2026.10", "Build 4471", "pack of
    #: 2026-10-02", "the whole project") — survives a later rename.
    entity_label: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    placed_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: Snapshot: full name, else the username — never an e-mail.
    placed_by_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    placed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    released_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    released_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    released_by_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    release_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class ReportExportStatus(str, PyEnum):
    """VIZ-607: a background report export's life. No ``cancelled``: nothing
    can produce it, and a state nothing writes is a filter that matches
    nothing forever."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ReportExport(Base):
    """VIZ-607: one background export of a report (migration 0194).

    Rendered by ``generate_report_export`` on the ``default`` queue; the file
    lives in object storage at ``storage_key`` until ``expires_at`` (requested
    + 7 days), when the nightly sweep deletes it and this row. The life cycle
    and its guarantees (claim, fencing by ``attempts``, failures written on
    their own session, retry) are in ``services/report_export_service``.
    """

    __tablename__ = "report_exports"
    __table_args__ = (
        Index("ix_report_exports_project_user_requested", "project_id", "requested_by_id", "requested_at"),
        Index("ix_report_exports_expires_at", "expires_at"),
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed')",
            name="ck_report_exports_status",
        ),
        CheckConstraint("format IN ('pdf', 'xlsx')", name="ck_report_exports_format"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    requested_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: Which report. Only ``summary`` today.
    report: Mapped[str] = mapped_column(String(40), nullable=False)
    format: Mapped[str] = mapped_column(String(10), nullable=False)
    #: ``mode``, ``days``, ``release_ids``, ``suite_names``: what the worker
    #: needs to rebuild -- and re-authorise -- the requester's scope.
    params: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ReportExportStatus.QUEUED.value
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    storage_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    filename: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    #: NULL until the file exists: an unmeasured size is not a 0-byte file.
    size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProjectRetentionPolicy(Base):
    """Per-project data retention policy (PMF US-11.4, migration 0113).

    One row per project; a MISSING row — and, since W22b (migration 0242),
    every NULL column of the seven inheritable fields (``enabled``, the four
    day windows, ``keep_last_runs``, ``purge_window_start_utc``) — inherits,
    PER FIELD: the instance policy (``InstanceRetentionPolicy``) when it sets
    the field, else the code defaults in
    ``retention_service.EffectiveRetentionPolicy`` (disabled; raw events
    90 d, runs 365 d, artifacts 180 d, audit 2555 d ≈ 7 y; keep 10; window
    02:00 UTC) — no project-creation hook needed (``ValueMetricAssumptions``
    pattern). Explicit project values always win.

    Four retention classes, each with its own clock:

    * ``raw_events_days``  — live event docs + ``TestRun.event_archive`` +
      raw ingest payloads in Mongo.
    * ``runs_days``        — TestRun rows (Postgres CASCADE) + run-scoped
      Mongo docs + the run's MinIO uploads.
    * ``artifacts_days``   — MinIO report/upload/pipeline artifacts.
    * ``audit_days``       — access/test-case audit rows,
      pipeline event log, expired compliance packs. Must be ≥
      ``runs_days`` (enforced in the service) so audit records always
      outlive the runs they describe. ``settings_audit_log`` (which holds
      the purge-audit records themselves) is NEVER purged.

    The six policy columns (``enabled``, the four windows, ``keep_last_runs``)
    carry NO ``default`` and NO ``server_default`` since migration 0242,
    because NULL means "inherit" — DDL and ORM dropped them together so they
    cannot drift (the #433 lesson). The resolver is the ONLY reader of a NULL.

    Schedule (W22b ACT-06, migration 0242): ``purge_window_start_utc``
    (0-23, NULL = inherit) is the UTC hour the hourly beat purges the project
    in; ``purge_paused_until`` skips the scheduled purge until then
    (project-only, never inherited).

    AI history caps (AIH-06, migration 0206): ``ai_versions_per_run`` (per
    kind) and ``ai_versions_per_test``; NULL = the code defaults 20 / 10
    (``ai_history_core.DEFAULT_CAP_PER_RUN`` / ``DEFAULT_CAP_PER_TEST``). They
    apply at write time whatever ``enabled`` says; ``enabled`` only gates the
    scheduled sweep.

    Keep-last floor (W22a ACT-04, migration 0240): ``keep_last_runs`` (0-1000,
    NULL = inherit, code default 10) — the scheduled purge always keeps the newest N runs
    of the project, plus its newest PASSED run and the newest PASSED run of
    each suite; ``0`` keeps only the PASSED runs. The runs clock only.
    """
    __tablename__ = "project_retention_policies"
    __table_args__ = (
        CheckConstraint(
            "ai_versions_per_run IS NULL OR ai_versions_per_run BETWEEN 1 AND 100",
            name="ck_retention_ai_versions_per_run",
        ),
        CheckConstraint(
            "ai_versions_per_test IS NULL OR ai_versions_per_test BETWEEN 1 AND 100",
            name="ck_retention_ai_versions_per_test",
        ),
        CheckConstraint(
            "keep_last_runs >= 0 AND keep_last_runs <= 1000",
            name="ck_retention_keep_last_runs",
        ),
        CheckConstraint(
            "purge_window_start_utc IS NULL OR purge_window_start_utc BETWEEN 0 AND 23",
            name="ck_retention_purge_window",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True,
    )
    # NULL = inherit (W22b, migration 0242): the effective value is this
    # column, else the instance policy's, else the code default — resolved per
    # field ONLY in ``retention_service.get_effective_policy`` (and its SQL
    # twin). No ``default`` / ``server_default`` on purpose. Purges only run
    # for projects whose EFFECTIVE ``enabled`` is true; an explicit ``false``
    # is never overridden by the instance default.
    enabled: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    raw_events_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    runs_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    artifacts_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    audit_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ai_versions_per_run: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ai_versions_per_test: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    keep_last_runs: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    #: The UTC hour (0-23) the hourly beat purges this project in; NULL =
    #: inherit (the instance's hour, else 02:00).
    purge_window_start_utc: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    #: The scheduled purge skips the project until then. Project-only (never
    #: inherited); the manual "Purge now" ignores it.
    purge_paused_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class InstanceRetentionPolicy(Base):
    """The instance-wide retention defaults (W22b ACT-06, migration 0242).

    ONE row (``id = 1``, CHECK ``ck_instance_retention_single_row``; inserted
    by the migration). A project that leaves a field NULL (or has no policy
    row) inherits the field from here, per field; a NULL here means the code
    default (``retention_service.EffectiveRetentionPolicy``).

    ``enabled`` ships ``false`` (the owner's D12) and is switched on ONLY by
    the previewed, typed, audited admin action
    (``retention_instance_service.enable_instance_policy``); a project's
    explicit ``enabled = false`` is never overridden. ``enabled_at`` /
    ``enabled_by_id`` record the last enable. The AI caps are NOT inherited.
    """
    __tablename__ = "instance_retention_policy"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_instance_retention_single_row"),
        CheckConstraint(
            "purge_window_start_utc IS NULL OR purge_window_start_utc BETWEEN 0 AND 23",
            name="ck_instance_retention_window",
        ),
        CheckConstraint(
            "keep_last_runs IS NULL OR keep_last_runs BETWEEN 0 AND 1000",
            name="ck_instance_retention_keep_last",
        ),
    )

    #: Always 1 — no sequence; the migration inserts the row.
    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False, default=1)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False,
    )
    raw_events_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    runs_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    artifacts_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    audit_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    keep_last_runs: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    #: NULL = 02:00 UTC (the code default window).
    purge_window_start_utc: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    enabled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    enabled_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False,
    )
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class ProjectLlmUsage(Base):
    """Running per-period LLM cost meter for a project.

    One row per ``(project_id, period_start)``. ``record_usage`` upserts with
    atomic arithmetic increments so two workers writing concurrently don't
    clobber each other. The ``(project_id, period_start)`` unique index is
    what makes the upsert safe.
    """
    __tablename__ = "project_llm_usage"
    __table_args__ = (
        UniqueConstraint("project_id", "period_start", name="uq_project_period"),
        Index("ix_llm_usage_period", "period_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    total_cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    total_input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_llm_calls: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Incremented every time ``check_and_apply_cap`` returns a downgrade /
    # hard-block decision. Used by the billing dashboard to show whether a
    # project has been capped in the current period.
    cap_hits: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    last_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )


# ── Project Activity Ledger (epic ACT) ───────────────────────────────────────


class ProjectActivityEvent(Base):
    """Append-only, project-scoped product feed of everything that happens.

    **This is a derived read surface, not the compliance record.** The four
    compliance tables (``access_audit_logs``, ``settings_audit_log``,
    ``test_case_audit_logs``, ``identity_events``) keep their role and their
    retention guarantees; where a ledger row mirrors one of them it carries
    ``source_table`` / ``source_id`` so a reader can get back to the row that
    legally matters.

    **Append-only by application convention, not by database enforcement** —
    same boundary as the other audit tables, held by the
    ``backend.audit-write-discipline`` quality gate
    (``scripts/quality_gate.py``), which fails CI on application code that
    UPDATEs this table or DELETEs from it outside
    ``services/retention_service.py``.

    Rows ARE removed by the US-11.4 retention purge on the **audit clock**
    (``ProjectRetentionPolicy.audit_days``; floor 365 days, validated to be
    >= ``runs_days`` so ledger rows outlive the runs they describe), and only
    for projects that explicitly enabled a policy.

    ``ON DELETE CASCADE`` on ``project_id`` is deliberate and has one visible
    consequence: there is no ``project.deleted`` event here, because the row
    would be deleted by the very thing it records. That event goes to
    ``access_audit_logs``, whose FK is ON DELETE SET NULL.

    ``entity_id`` is TEXT, not UUID, on purpose: live-stream sessions address
    runs by slug (``LiveSession.run_id``), and forcing a cast here would either
    drop those events or 500 the ingest path.
    """

    __tablename__ = "project_activity_events"
    __table_args__ = (
        # The feed, and each of its filters, in the keyset order
        # (occurred_at DESC, id DESC). Every filter is an ANDed column on THIS
        # table — never an OR across tables, which is what forced a Seq Scan on
        # the search path and is documented in the epic as trap T9.
        Index("ix_pae_project_time", "project_id", "occurred_at", "id"),
        Index("ix_pae_project_category_time", "project_id", "category", "occurred_at", "id"),
        Index("ix_pae_project_entity", "project_id", "entity_type", "entity_id", "occurred_at"),
        Index("ix_pae_project_actor", "project_id", "actor_id", "occurred_at"),
        # What one person did while signed in, across every project
        # (/activity/mine part A, keyset order). Partial: an API key's rows
        # carry its owner's actor_id and would fill it (migration 0238).
        Index(
            "ix_pae_actor_time",
            "actor_id",
            text("occurred_at DESC"),
            text("id DESC"),
            postgresql_where=text("actor_type = 'user'"),
        ),
        Index(
            "ix_pae_project_release",
            "project_id",
            "release_id",
            "occurred_at",
            postgresql_where=text("release_id IS NOT NULL"),
        ),
        Index("ix_pae_project_event_type", "project_id", "event_type", "occurred_at"),
        Index("ix_pae_group_key", "project_id", "group_key"),
        # The two closed vocabularies get DB-level CHECKs. ``event_type`` does
        # NOT: it is validated in Python against the registry so that adding an
        # event is a code change rather than a migration, and a row whose name
        # was later retired still reads back.
        #
        # These literals are duplicated in ``services/activity/events.py`` and
        # in migration 0165 because models must not import services. The three
        # are held together by
        # ``tests/test_activity_events.py::test_vocabularies_agree_everywhere``,
        # which fails CI the moment one of them drifts.
        CheckConstraint(
            "category IN ('runs', 'analysis', 'release', 'quality', "
            "'configuration', 'membership', 'test_management', 'integration', "
            "'agent', 'system')",
            name="ck_pae_category",
        ),
        CheckConstraint(
            "actor_type IN ('user', 'api_key', 'service_account', 'system', "
            "'agent')",
            name="ck_pae_actor_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
    )
    release_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("releases.id", ondelete="SET NULL"), nullable=True,
    )

    #: When the thing actually happened. Producers may pass a true time (a
    #: worker recording a run that finished before the task was picked up);
    #: otherwise it defaults to now(). The feed orders on this, not on
    #: ``recorded_at``.
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
    #: When the row was written. Kept separately so a backdated event cannot
    #: hide when the system learned about it.
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )

    category: Mapped[str] = mapped_column(String(20), nullable=False)
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    schema_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)

    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    #: Snapshot, so the feed still names who did it after the user is deleted.
    actor_name: Mapped[Optional[str]] = mapped_column(String(200))
    #: API key prefix, agent name, or Celery task name — whatever identifies a
    #: non-human actor. Never the key itself.
    actor_ref: Mapped[Optional[str]] = mapped_column(String(120))

    entity_type: Mapped[str] = mapped_column(String(40), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(120), nullable=False)
    #: Snapshot for rendering after the entity is gone.
    entity_label: Mapped[Optional[str]] = mapped_column(String(300))

    target_type: Mapped[Optional[str]] = mapped_column(String(40))
    target_id: Mapped[Optional[str]] = mapped_column(String(120))

    #: The human sentence shown in the feed. Redacted at write time and
    #: trigram-indexed for ``?q=``.
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    #: {"before": {...}, "after": {...}, "changed_fields": [...]} — redacted at
    #: write time, never at read time. Returned only by the single-event
    #: endpoint, never by the feed.
    diff: Mapped[Optional[dict]] = mapped_column(JSON)
    #: Small display facts for the row: counts, reason, PR number, ticket key.
    context: Mapped[Optional[dict]] = mapped_column(JSON)

    #: The compliance row this mirrors, when there is one.
    source_table: Mapped[Optional[str]] = mapped_column(String(40))
    source_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)

    #: Correlates with the structlog request id, for tracing a feed row back to
    #: the request that produced it.
    request_id: Mapped[Optional[str]] = mapped_column(String(64))
    #: Producer-set key for bulk bursts and for the 60-second duplicate
    #: suppression that makes retried Celery tasks idempotent.
    group_key: Mapped[Optional[str]] = mapped_column(String(120))


class DropFolderBuild(Base):
    """One build folder ``<project>/runs/<build>/`` seen by the drop-folder watcher (W34 STRAT-13; migration 0254).

    ``status`` is ``services/drop_folder_watcher.BUILD_STATUSES`` (CHECKed):
    ``pending`` (no sentinel yet; HEADed each sweep for 24 h) -> ``queued`` (the
    sentinel went to ``ingest_test_run``; ``task_id`` + ``queued_at`` set,
    ``ck_dfb_queued_has_task``) | ``baseline`` (the sentinel predates the
    watcher's first sweep: history, never queued) | ``abandoned`` (24 h without a
    sentinel) | ``refused`` (the key fails ``sentinel_key_problem``). Every status
    but ``pending`` is terminal. Rows are NOT deleted with runs: a deleted
    slug-prefixed run, whose objects stay in the bucket, must not come back.
    ``project_segment`` is the key's first segment (a project id or slug).
    """

    __tablename__ = "drop_folder_builds"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'queued', 'baseline', 'abandoned', 'refused')", name="ck_dfb_status",
        ),
        CheckConstraint(
            "status <> 'queued' OR (queued_at IS NOT NULL AND task_id IS NOT NULL)", name="ck_dfb_queued_has_task",
        ),
        Index("uq_dfb_build_prefix", "build_prefix", unique=True),                     # lookups + the upsert target
        Index(
            "ix_dfb_pending_first_seen", "first_seen_at", postgresql_where=text("status = 'pending'"),
        ),                                                                              # the 24 h abandonment
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    build_prefix: Mapped[str] = mapped_column(String(1024), nullable=False)
    project_segment: Mapped[str] = mapped_column(String(100), nullable=False)
    #: drop_folder_watcher.BUILD_STATUSES
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default="pending", server_default=text("'pending'")
    )
    sentinel_etag: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    sentinel_last_modified: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    queued_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class UploadDispatchReceipt(Base):
    """Durable upload identity created before its object or broker publication."""

    __tablename__ = "upload_dispatch_receipts"
    __table_args__ = (
        UniqueConstraint("project_id", "actor_digest", "kind", "idempotency_digest", name="uq_upload_receipt_idempotency"),
        CheckConstraint("kind IN ('batch','file')", name="ck_upload_receipt_kind"),
        CheckConstraint("state IN ('pending','parsing','ingesting','succeeded','failed')", name="ck_upload_receipt_state"),
        CheckConstraint("(state IN ('succeeded','failed')) = (completed_at IS NOT NULL)", name="ck_upload_receipt_terminal"),
        Index("ix_upload_receipt_cleanup", text("payload_deleted_at ASC NULLS FIRST"), "completed_at", postgresql_where=text("completed_at IS NOT NULL")),
        Index("ix_upload_receipt_project_created", "project_id", "created_at"),
        Index("ix_upload_receipt_outstanding", "project_id", postgresql_where=text("payload_deleted_at IS NULL")),
        CheckConstraint("payload_deleted_at IS NULL OR completed_at IS NOT NULL", name="ck_upload_receipt_cleanup_terminal"),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    # No run FK: durable admission precedes the worker's TestRun INSERT.
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # Keep cleanup custody if a project is removed outside the soft-delete API.
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    actor_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    idempotency_digest: Mapped[Optional[str]] = mapped_column(String(64))
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(1000), nullable=False)
    task_kwargs: Mapped[dict] = mapped_column(JSONB, nullable=False)
    state: Mapped[str] = mapped_column(String(12), nullable=False, server_default="pending")
    status_payload: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    payload_ready_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    payload_deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
