"""Celery application configuration."""
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
import re
from collections.abc import Mapping

from celery import Task
from celery.signals import (
    before_task_publish,
    celeryd_init,
    setup_logging,
    task_postrun,
    task_prerun,
    worker_process_init,
    worker_process_shutdown,
    worker_ready,
    worker_shutting_down,
    worker_shutdown,
)
from celery.schedules import crontab
from kombu import Exchange, Queue

from app.core.config import settings
from app.worker.tracing import TracingCelery
from app.worker.nightly_schedule import (
    PERF_BASELINE_REFRESH, QUARANTINE_MAINTENANCE, SCHEDULE_HEADER, stamp_nightly_slot,
)
from app.worker.queue_inventory import (
    AGENT_CHILDREN_QUEUE, AI_ANALYSIS_QUEUE, CRITICAL_QUEUE, DEFAULT_QUEUE,
    INGESTION_QUEUE, all_task_queue_names,
)


class TimeLimitedTask(Task):
    """A task's inherited soft time limit never exceeds its own hard limit.

    Celery 5.7 refuses ``apply_async`` (beat's dispatch included) when ``soft_time_limit > time_limit``. A task that
    declares only ``time_limit=120`` inherits ``task_soft_time_limit`` (1740 s, below) at bind time, so 34 tasks --
    every outbox relay, run_ai_analysis, execute_agent_action -- could no longer be sent at all (W47; found by the
    local beat run). Celery 5.6 accepted the pair and the hard limit fired first, so those tasks never saw a soft
    limit; capping the inherited soft limit at the hard one keeps that while passing 5.7's check. A soft limit the
    task declares itself is left alone, so a real author error still fails loudly.
    """

    @classmethod
    def bind(cls, app):
        declared_soft = cls.__dict__.get("soft_time_limit") is not None
        bound = super().bind(app)
        if not declared_soft and cls.time_limit and cls.soft_time_limit and cls.soft_time_limit > cls.time_limit:
            cls.soft_time_limit = cls.time_limit
        return bound


celery_app = TracingCelery(
    "testlookup",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=["app.worker.tasks", "app.worker.training_tasks"],
    task_cls=TimeLimitedTask,
)
before_task_publish.connect(stamp_nightly_slot)


@celery_app.task(bind=True, name="app.worker.celery_app.queue_delivery_probe")
def queue_delivery_probe(self, correlation_id: str) -> dict[str, str]:
    """Return transport attribution for the release queue-consumption proof."""
    delivery = self.request.delivery_info or {}
    return {
        "correlation_id": str(correlation_id),
        "routing_key": str(delivery.get("routing_key") or ""),
        "worker": str(self.request.hostname or ""),
    }

# ── Priority queues ────────────────────────────────────────────────────────────
# critical  (9)  — live test analysis, immediate user-facing results
# ingestion (7)  — test report parsing from MinIO
# ai_analysis(5) — parent offline/deep pipelines
# agent_children(3) — bounded cluster Investigator children (isolated workers)
# default   (1)  — notifications, snapshots, housekeeping

_default_exchange = Exchange("default", type="direct")

# Phase 2.4 — declare every ingestion shard queue at boot so workers can
# subscribe without re-deriving the list. The legacy ``ingestion`` queue
# stays declared for non-shardable tasks (``ingest_test_run`` etc.) and
# for tests / deployments where ``LIVE_INGEST_SHARD_COUNT=0``. Build the
# tuple imperatively so the shard count is read from settings at startup,
# not frozen at module-import time.
def _build_task_queues() -> tuple[Queue, ...]:
    return tuple(
        Queue(name, _default_exchange, routing_key=name, queue_arguments={"x-max-priority": 10})
        for name in all_task_queue_names()
    )


celery_app.conf.task_queues = _build_task_queues()

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_default_queue=DEFAULT_QUEUE,
    task_default_exchange="default",
    task_default_routing_key=DEFAULT_QUEUE,
    task_routes={
        "app.worker.tasks.run_live_test_analysis":          {"queue": CRITICAL_QUEUE},
        "app.worker.tasks.ingest_test_run":                 {"queue": INGESTION_QUEUE},
        "app.worker.tasks.run_ai_analysis":                 {"queue": AI_ANALYSIS_QUEUE},
        "app.worker.tasks.run_agent_pipeline":              {"queue": AI_ANALYSIS_QUEUE},
        "app.worker.tasks.run_agent_child_investigation":   {"queue": AGENT_CHILDREN_QUEUE},
        "app.worker.tasks.generate_run_compare_report":     {"queue": AI_ANALYSIS_QUEUE},
        "app.worker.tasks.precompute_suite_comparisons_for_run": {"queue": AI_ANALYSIS_QUEUE},
        "app.worker.tasks.generate_ai_test_cases_task":     {"queue": AI_ANALYSIS_QUEUE},
        "app.worker.tasks.create_ai_test_plan_task":         {"queue": AI_ANALYSIS_QUEUE},
        "app.worker.tasks.generate_ai_strategy_task":        {"queue": AI_ANALYSIS_QUEUE},
        "app.worker.tasks.run_fixer_run_task":               {"queue": AI_ANALYSIS_QUEUE},
        "app.worker.training_tasks.export_training_data":   {"queue": DEFAULT_QUEUE},
        "app.worker.training_tasks.check_finetune_trigger": {"queue": DEFAULT_QUEUE},
        "app.worker.training_tasks.run_finetune_pipeline":  {"queue": DEFAULT_QUEUE},
        "app.worker.tasks.reindex_search":                    {"queue": DEFAULT_QUEUE},
        # W12 SRCH-02: a re-embed into a new generation runs on the AI worker,
        # one <= 480 s slice per invocation (never in the API process).
        "app.worker.tasks.rebuild_embedding_generation":    {"queue": AI_ANALYSIS_QUEUE},
        "app.worker.tasks.run_retention_purges":            {"queue": DEFAULT_QUEUE},
        "app.worker.tasks.purge_reset_run_stores":          {"queue": DEFAULT_QUEUE},
        # W07 FAIL-04: may wait minutes for a defect-candidate build; kept off ai_analysis.
        "app.worker.tasks.rebuild_run_snapshot":            {"queue": DEFAULT_QUEUE},
        # W34 STRAT-13: the every-minute drop-folder sweep (it queues ingest_test_run on "ingestion").
        "app.worker.tasks.watch_drop_folders":              {"queue": DEFAULT_QUEUE},
        "app.worker.tasks.*":                               {"queue": DEFAULT_QUEUE},
    },
    # Redis keeps late-acked deliveries in ``unacked`` until this timeout.
    # Keep it above the 31-minute hard task limit so a healthy long-running
    # task is not duplicated, while still bounding recovery after a worker or
    # broker failure. Durable child outbox reconciliation is the faster
    # recovery path for cluster investigations.
    broker_transport_options={"visibility_timeout": 3600},
    beat_schedule={
        "daily-coverage-snapshot": {
            "task": "app.worker.tasks.take_coverage_snapshot",
            "schedule": crontab(hour=0, minute=5),
        },
        # F-11: the only scheduled quality reading. Every other eval path is
        # event-driven (the gate fires on a prompt change and never otherwise),
        # so drift between changes was invisible. 04:00 UTC keeps it clear of
        # the 02:00 purge and the 03:00 finetune check.
        "daily-agent-eval": {
            "task": "app.worker.tasks.run_scheduled_agent_eval",
            "schedule": crontab(hour=4, minute=0),
            "options": {"queue": "default"},
        },
        # E9.6/G5: compare the two completed seven-day windows after the
        # nightly producer has populated Sunday's final observations.
        "weekly-agent-quality-drift": {
            "task": "app.worker.tasks.run_weekly_agent_quality_drift",
            "schedule": crontab(hour=6, minute=0, day_of_week="monday"),
            "options": {"queue": "default"},
        },
        # PMF US-11.4 + W22b ACT-06: the per-project retention purge, HOURLY.
        # Each project is purged in its own window hour (purge_window_start_utc,
        # inherited from the instance default, else 02:00 UTC -- so a deployment
        # that sets nothing purges at the hour it always did), and skipped while
        # paused. Only projects whose EFFECTIVE policy is enabled are touched;
        # each takes a per-project Redis lock (fail closed: Redis down -> that
        # project is skipped this hour); per-project try/except inside the task
        # so one failure can't stop the sweep; each purge gets a
        # settings_audit_log purge record.
        "hourly-retention-purge": {
            "task": "app.worker.tasks.run_retention_purges",
            "schedule": crontab(minute=0),
        },
        # W12 SRCH-05: search_query_events keep a FIXED 30-day window
        # (deployment-wide, NULL-project rows included), after the 02:00 purge.
        "nightly-search-usage-purge": {
            "task": "app.worker.tasks.purge_search_usage_events",
            "schedule": crontab(hour=2, minute=40),
            "options": {"queue": "default"},
        },
        # W16 AGT-13: pending (unlabelled) shadow pairs older than 30 days,
        # deployment-wide, after the 02:40 search-usage purge.
        "expire-unlabelled-shadow-pairs": {
            "task": "app.worker.tasks.expire_unlabelled_shadow_pairs",
            "schedule": crontab(hour=2, minute=50),
            "options": {"queue": "default"},
        },
        # W16 AGT-13: label pending root-cause pairs from the test's own human
        # feedback, after the 03:10 ML classifier training.
        "golden-match-shadow-pairs": {
            "task": "app.worker.tasks.golden_match_shadow_pairs",
            "schedule": crontab(hour=3, minute=50),
            "options": {"queue": "default"},
        },
        # W16 AGT-09: a candidate replay whose worker went silent for 15 min is
        # settled partial / worker_lost (its scored items kept), never re-run.
        "reconcile-stale-eval-runs": {
            "task": "app.worker.tasks.reconcile_stale_eval_runs",
            "schedule": crontab(minute="*/10"),
            "options": {"queue": "default"},
        },
        # VIZ-607: report export files older than 7 days, and their rows.
        "nightly-report-export-sweep": {
            "task": "app.worker.tasks.sweep_report_exports",
            "schedule": crontab(hour=1, minute=15),
        },
        # Continuous learning pipeline
        "weekly-training-export": {
            "task": "app.worker.training_tasks.export_training_data",
            "schedule": crontab(hour=2, minute=0, day_of_week="sunday"),
        },
        "daily-finetune-trigger-check": {
            "task": "app.worker.training_tasks.check_finetune_trigger",
            "schedule": crontab(hour=3, minute=0),
        },
        # W04 AIC-05: nightly ML classifier retrain (services/ml/training_job).
        # 03:10 UTC, between the finetune trigger check (03:00) and the
        # flaky-confidence retrain (03:30): the trainer is CPU-bound sklearn on
        # the worker child. Gated by ML_RETRAIN_ENABLED (the nightly run only;
        # "Train now" ignores it); a no-op below ML_MIN_TRAINING_SAMPLES, and
        # skipped while a manual run holds ml:retrain:lock. Routed to `default`
        # by the app.worker.tasks.* wildcard.
        "nightly-ml-classifier-training": {
            "task": "app.worker.tasks.train_ml_classifier",
            "schedule": crontab(hour=3, minute=10),
            "kwargs": {"triggered_by": "beat"},
        },
        "hourly-search-reindex": {
            "task": "app.worker.tasks.reindex_search",
            "schedule": crontab(minute=30),
        },
        # ENT-05: Scheduled digest delivery
        "daily-digest-dispatch": {
            "task": "app.worker.tasks.dispatch_scheduled_digests",
            "schedule": crontab(hour=7, minute=0),  # Daily at 07:00 UTC
        },
        # OPS-01: Integration health probes (every 15 minutes)
        "integration-health-probes": {
            "task": "app.worker.tasks.run_integration_health_probes",
            "schedule": crontab(minute="*/15"),
        },
        # PMF US-6.2: mirror Jira status onto linked OPEN defects (same
        # 15-minute cadence as the integration probes; offset by 5 minutes
        # so the two don't hit Jira in the same instant). Capped at ~50
        # issues per cycle inside the service — rate-limit respecting.
        "jira-defect-status-sync": {
            "task": "app.worker.tasks.sync_jira_defect_statuses",
            "schedule": crontab(minute="5-59/15"),
        },
        # RAG-6: Knowledge source freshness re-sync (every 4 hours)
        "knowledge-source-resync": {
            "task": "app.worker.tasks.resync_stale_knowledge_sources",
            "schedule": crontab(minute=0, hour="*/4"),
        },
        # Migration 0150: prove the active-release invariant rather than
        # assume it. Hourly at :20 — frequent enough that a violation is
        # repaired long before it can misattribute a day's runs.
        #
        # The :20 offset does NOT avoid the nightly retention purge, and this
        # comment used to claim it did. `crontab(minute=20)` fires EVERY hour,
        # so it runs at 02:20 like every other hour; it is clear of the purge's
        # start MINUTE, not of its window. A sweep reading run→release
        # membership while retention deletes test_runs underneath it still
        # observes a moving target — the sweep is idempotent and re-runs
        # hourly, which is what actually makes that survivable.
        "reconcile-active-releases": {
            "task": "app.worker.tasks.reconcile_active_releases",
            "schedule": crontab(minute=20),
        },
        # Migration 0152: the denormalized primary_release_id has four writers
        # and no single owner, so drift is swept rather than assumed away.
        # :50 keeps it clear of the active-release sweep at :20 — the two read
        # overlapping rows and a repair racing a detection would log noise.
        "reconcile-primary-releases": {
            "task": "app.worker.tasks.reconcile_primary_releases",
            "schedule": crontab(minute=50),
        },
        # Migration 0151/0153 leave sort_key NULL rather than reimplementing
        # the encoder in SQL — see the task docstring. :35 keeps it clear of
        # the two sibling sweeps at :20 and :50.
        "reconcile-release-sort-keys": {
            "task": "app.worker.tasks.reconcile_release_sort_keys",
            "schedule": crontab(minute=35),
        },
        # FLK-P3: nightly retrain of the flaky-confidence model from human
        # quarantine decisions. No-op-safe until enough labeled decisions exist.
        "nightly-flaky-confidence-training": {
            "task": "app.worker.tasks.train_flaky_confidence_model",
            "schedule": crontab(hour=3, minute=30),
        },
        # Safety net for live sessions whose clients forgot to send
        # run_complete — without this the runs only show in Live Execution
        # and never propagate to Runs / Overview / Coverage / Failures /
        # Trends. The task is idempotent.
        #
        # 5-minute idle threshold (lowered from 10 on 2026-05-16 after a
        # reference K3s install repro showed 5 ``running`` sessions in the API when
        # only 2 were emitting telemetry — the Live page now flags stale
        # rows immediately at the 60s mark via ``utils/liveSessionFreshness``
        # but the DB still owned the lie for up to 15 minutes). Sweep
        # every 2 minutes so worst-case staleness is ~7 minutes total
        # (5 min threshold + 2 min between sweeps).
        #
        # Tuning note: most test frameworks emit start/end events per
        # test, so legitimate inter-event gaps are well under a minute.
        # Workloads with single tests that take >5 min between events
        # (load tests, long e2e flows) should bump this back to 10 or
        # add SDK-side heartbeats. The Redis ``last_event_at`` hash is
        # the truth source for staleness — see the task body for the
        # NULL-last_event handling.
        "close-stale-live-sessions": {
            "task": "app.worker.tasks.close_stale_live_sessions",
            "schedule": crontab(minute="*/2"),
            "kwargs": {"idle_minutes": 5},
        },
        # Safety net for agent_pipeline_runs that got stuck in
        # status='running' — typically because a stage crashed mid-task
        # (OOM-kill, SIGKILL, asyncpg connection drop) before the outer
        # ``_mark_pipeline_done`` had a chance to record the failure.
        # The reaper marks any pipeline that has a failed stage OR has
        # been running past the task time_limit as ``failed``. The
        # /agents read-time derivation already shows the correct badge,
        # but this updates the DB so historical filters work cleanly.
        "reap-stuck-agent-pipelines": {
            "task": "app.worker.tasks.reap_stuck_agent_pipelines",
            "schedule": crontab(minute="*/10"),
        },
        "relay-agent-child-dispatch-outbox": {
            "task": "app.worker.tasks.relay_agent_child_dispatch_outbox",
            "schedule": crontab(minute="*"),
        },
        "process-decision-report-supersessions": {
            "task": "app.worker.tasks.process_decision_report_supersessions",
            "schedule": crontab(minute="*"),
        },
        "relay-agent-action-dispatch-outbox": {
            "task": "app.worker.tasks.relay_agent_action_dispatch_outbox",
            "schedule": crontab(minute="*"),
        },
        # W15 AGT-03 (D-13): an agent action left ``executing`` past its
        # 10-minute lease → failed / outcome_unknown, never retried.
        "reap-stuck-agent-actions": {
            "task": "app.worker.tasks.reap_stuck_agent_actions",
            "schedule": crontab(minute="*/5"),
        },
        "relay-run-downstream-outbox": {
            "task": "app.worker.tasks.relay_run_downstream_outbox",
            "schedule": crontab(minute="*"),
        },
        "relay-pipeline-event-outbox": {
            "task": "app.worker.tasks.relay_pipeline_event_outbox",
            "schedule": crontab(minute="*"),
            "options": {"expires": 55},
        },
        "relay-queued-criteria-deletions": {
            "task": "app.worker.tasks.relay_queued_criteria_deletions",
            "schedule": crontab(minute="*"),
        },
        # W22b ACT-03: the export janitor. Expires uncollected archives (their
        # jobs end `expired`, nothing deleted), fails exports a dead worker left
        # unverified, and removes archives no job may keep. It deletes no run.
        "sweep-deletion-exports": {
            "task": "app.worker.tasks.sweep_deletion_exports",
            "schedule": crontab(minute="*/15"),
            "options": {"queue": "default"},
        },
        # W24 ADM-05: the project-data janitor -- the ONLY expiry path of a
        # project export (72 h), removes uploads no job keeps, fails jobs a dead
        # worker left running (``interrupted``) and re-sends lost enqueues. A
        # separate task from sweep-deletion-exports (its query and counters are
        # untouched). Hourly at :35, clear of the :20 / :50 release sweeps.
        "sweep-project-data-jobs": {
            "task": "app.worker.tasks.sweep_project_data_jobs",
            "schedule": crontab(minute=35),
            "options": {"queue": "default"},
        },
        # W31 STRAT-12: the subject-rights janitor -- the ONLY expiry path of a
        # person's data export (72 h), fails exports a dead worker left running
        # (``interrupted``), re-sends a lost export enqueue (at most 3 times) and
        # every unfinished erasure (no cap: a half-erased account must finish).
        # Separate from the W24 janitor above (its queries are untouched).
        "sweep-subject-rights-jobs": {
            "task": "app.worker.tasks.sweep_subject_rights_jobs",
            "schedule": crontab(minute=50),
            "options": {"queue": "default"},
        },
        "recover-waiting-run-finalizations": {
            "task": "app.worker.tasks.recover_waiting_run_finalizations",
            "schedule": crontab(minute="*"),
        },
        "relay-pending-webhook-deliveries": {
            "task": "app.worker.tasks.relay_pending_webhook_deliveries",
            "schedule": crontab(minute="*"),
        },
        "relay-pending-notification-deliveries": {
            "task": "app.worker.tasks.relay_pending_notification_deliveries",
            "schedule": crontab(minute="*"),
        },
        # Tier 1 item 3: flaky-test quarantine maintenance (nightly at 04:00 UTC).
        # No-op until the ``flaky_auto_quarantine`` feature flag is enabled.
        "nightly-flaky-quarantine-maintenance": {
            "task": "app.worker.tasks.run_flaky_quarantine_maintenance",
            "schedule": crontab(hour=QUARANTINE_MAINTENANCE.hour, minute=QUARANTINE_MAINTENANCE.minute),
            "options": {"headers": {SCHEDULE_HEADER: QUARANTINE_MAINTENANCE.key}},
        },
        # Tier 2 item 10: per-test duration baseline refresh (nightly at
        # 04:30 UTC, after quarantine maintenance so its reclassifications
        # land first). No-op until ``perf_regression_detection`` flag is on.
        "nightly-perf-baseline-refresh": {
            "task": "app.worker.tasks.refresh_perf_baselines",
            "schedule": crontab(hour=PERF_BASELINE_REFRESH.hour, minute=PERF_BASELINE_REFRESH.minute),
            "options": {"headers": {SCHEDULE_HEADER: PERF_BASELINE_REFRESH.key}},
        },
        # Tier 2 item 12: weekly auto-retro digest dispatch (Mondays
        # 07:00 UTC, same time as the existing daily digest pass). The
        # dispatcher inspects each subscription and only fires those
        # with ``schedule == WEEKLY_RETRO`` on the right day of week.
        "monday-weekly-retro-digests": {
            "task": "app.worker.tasks.dispatch_scheduled_digests",
            "schedule": crontab(hour=7, minute=5, day_of_week="monday"),
        },
        # Weekly flaky-debt review drafts to the teams' notification
        # channels (Mondays 07:10 UTC, right after the digest passes).
        # Teams without a channel get their draft folded into the weekly
        # digest instead. Deterministic text only — no LLM calls.
        "monday-weekly-flaky-debt-reviews": {
            "task": "app.worker.tasks.dispatch_weekly_flaky_debt_reviews",
            "schedule": crontab(hour=7, minute=10, day_of_week="monday"),
        },
        # The Fixer: scheduled fixer runs. No-op unless a
        # project's fixer policy is enabled with the matching schedule. Daily
        # at 06:00 UTC; weekly on Mondays at 06:15 UTC.
        "daily-fixer-runs": {
            "task": "app.worker.tasks.dispatch_scheduled_fixer_runs",
            "schedule": crontab(hour=6, minute=0),
            "args": ("daily",),
        },
        "weekly-fixer-runs": {
            "task": "app.worker.tasks.dispatch_scheduled_fixer_runs",
            "schedule": crontab(hour=6, minute=15, day_of_week="monday"),
            "args": ("weekly",),
        },
        # AI-2 outcome loop: poll open fixer-created PR states every 30 min and
        # feed merged/closed outcomes back through record_fix_outcome (AI-5).
        "poll-fixer-pr-outcomes": {
            "task": "app.worker.tasks.poll_fixer_pr_outcomes",
            "schedule": crontab(minute="*/30"),
        },
        # P2-3 (DB audit 2026-05-16): nightly check for orphan TestSuite
        # rows left behind by finalize_run's per-step isolation. Emits a
        # structured WARNING + Prometheus counter per orphan so ops can
        # decide whether to reassign / delete; the task never mutates
        # data itself. Scheduled at 05:00 UTC, AFTER the perf-baseline
        # refresh at 04:30 — ingestion typically lands earlier in the
        # night and any suite_sync/canonical_sync split is well past
        # the 60-minute "still mid-ingest" cooldown by 05:00.
        "nightly-orphan-test-suite-flag": {
            "task": "app.worker.tasks.flag_orphan_test_suites",
            "schedule": crontab(hour=5, minute=0),
        },
        # Phase I follow-up: project-wide canonical-deletion reconcile.
        # finalize_run already calls the same service per-run; this beat
        # is the safety net for (a) ingest-time isolated-session failures
        # and (b) quiet projects with no new runs. 05:30 UTC keeps it
        # downstream of orphan-suite flagging so we don't race the
        # late-night ingestion tail.
        "nightly-canonical-deletion-reconcile": {
            "task": "app.worker.tasks.reconcile_canonical_deletions",
            "schedule": crontab(hour=5, minute=30),
        },
        # W25a HYG-04 (D26): compare the legacy suite memberships with the
        # canonical model once a UTC day — 45 minutes AFTER the 05:30
        # reconcile, so the night's canonical retirements are applied before
        # the comparison reads them. Read-only over the catalog; its only write
        # is its own suite_membership_parity_runs row. Seven consecutive clean
        # days unlock the W25d cutover; the runner skips once the cutover flag
        # is off; F-W25-2 removes this entry.
        "daily-suite-membership-parity": {
            "task": "app.worker.tasks.run_suite_membership_parity",
            "schedule": crontab(hour=6, minute=15),
            "kwargs": {"trigger": "beat"},
            "options": {"queue": "default", "ignore_result": True},
        },
        # Roadmap Phase 0: measure per-project flaky-classifier specificity.
        # Retrospective 90-day backtest per project, so it runs off-peak and
        # well after the nightly ingestion tail. Read-only as far as the
        # product is concerned — nothing consumes the result yet.
        "nightly-flaky-classifier-calibration": {
            "task": "app.worker.tasks.calibrate_flaky_classifiers",
            "schedule": crontab(hour=5, minute=45),
        },
        # Roadmap Phase 2: recompute the continuous flakiness score. Runs after
        # calibration so a project's measured classifier quality is fresh when
        # the score is read alongside it.
        "nightly-flaky-score-recompute": {
            "task": "app.worker.tasks.recompute_flaky_scores",
            "schedule": crontab(hour=6, minute=10),
        },
        # Roadmap Phase 3: rebuild systemic co-failure clusters. After
        # scoring so a cluster and its members' scores describe the same
        # window.
        "nightly-systemic-cluster-recompute": {
            "task": "app.worker.tasks.recompute_systemic_clusters",
            "schedule": crontab(hour=6, minute=40),
        },
        # Roadmap Phase 6, tier 1: screen new and directly-modified
        # fingerprints. Off the ingest path on purpose — screening buys nothing
        # by being synchronous, since this product ingests results rather than
        # executing tests, and a screening bug must not be able to cost an
        # ingestion.
        #
        # 30 minutes is the FLOOR of the per-project recommendation, not a
        # borrowed constant: beat schedules are global, so the fast tier runs at
        # the fastest interval any project could want and each project's own
        # cadence is reported by /metrics/detection-timing. Every run is a
        # no-op for projects with the flag off.
        "screen-new-test-fingerprints": {
            "task": "app.worker.tasks.screen_new_test_fingerprints",
            "schedule": crontab(minute="*/30"),
        },
        # Roadmap Phase 6, tier 2: the whole-corpus pass, for the
        # environment- and dependency-induced flakiness a diff cannot reach.
        # After the score recompute (06:10) and cluster rebuild (06:40) so a
        # fingerprint that just cleared the evidence floor has its latency
        # clock closed the same night. Nightly and deliberately not faster —
        # it is measured against the score's own 30-day window.
        "nightly-flaky-detection-sweep": {
            "task": "app.worker.tasks.sweep_flaky_detection",
            "schedule": crontab(hour=6, minute=55),
        },
        # Backfill /my-failures inbox: any FAILED/BROKEN TestCase still
        # unassigned (project had no owner config at ingest time, or a
        # finalize_run step failed in isolation) gets re-resolved here.
        # The assignment service is idempotent — only NULL rows are
        # touched — so running every 15 minutes is safe and catches new
        # rows fast enough that QA leads aren't waiting for the next
        # ingest to see their queue populate.
        "backfill-unassigned-failures": {
            "task": "app.worker.tasks.backfill_unassigned_failures",
            "schedule": crontab(minute="*/15"),
        },
        # Phase 4.5: incremental drain of live-stream event buffers.
        # Without this, the 50K LTRIM cap on long-running sessions
        # silently drops the oldest per-test rows; HINCRBY aggregates
        # stay accurate so TestRun.total_tests reports a number the
        # test_cases table can't back up. The 30s cadence keeps the
        # window of at-risk events bounded; the per-run SET-NX lock
        # in the drainer makes overlapping ticks safe.
        # ``timedelta`` (not ``crontab``) — celery beat supports both,
        # and 30s isn't expressible with crontab granularity.
        "drain-active-live-sessions": {
            "task": "app.worker.tasks.drain_active_live_sessions",
            "schedule": timedelta(seconds=30),
        },
        # Retroactive placeholder synthesis for historical TestRuns
        # whose failure counters are populated but whose test_cases
        # table is empty (live-stream buffer was evicted or the SDK
        # never sent test_result events). Inserts the same placeholder
        # rows that ``persist_live_session`` now creates at write
        # time, so old runs flow into /my-failures + /test-management
        # alongside new ones. Hourly cadence — idempotent, and the
        # 15-min ``backfill-unassigned-failures`` beat then assigns
        # them within minutes. First run after deploy backfills the
        # entire history (capped at 500 runs/project).
        "backfill-placeholder-test-cases": {
            "task": "app.worker.tasks.backfill_placeholder_test_cases",
            "schedule": crontab(minute=10),  # once per hour at :10
        },
        # EXEC-02 one-shot: time every run that predates ``suite_executions``
        # (migration 0203) as ``derived_sum`` rows, 500 runs a chunk behind the
        # Redis cursor ``suite_exec.backfill_cursor``. Each tick resumes where
        # the last stopped; once the cursor says ``done`` a tick is a single
        # Redis read, so the entry stops doing work when the backfill is
        # complete. New runs are timed by finalize, not by this.
        "backfill-suite-executions": {
            "task": "app.worker.tasks.backfill_suite_executions",
            "schedule": crontab(minute="*/10"),
        },
        # AIH-01 one-shot: give every run analysed before AI history existed its
        # first ``ai_run_versions`` (a run_summary and an analysis_digest), 100
        # runs a chunk behind the Redis cursor ``ai_history.backfill_cursor``.
        # Offset from the suite backfill's ticks; once the cursor says ``done``
        # a tick is a single Redis read. New analyses are versioned by the
        # pipeline hook, not by this.
        "backfill-ai-run-versions": {
            "task": "app.worker.tasks.backfill_ai_run_versions",
            "schedule": crontab(minute="5,15,25,35,45,55"),
        },
        # Auto-recovery for completed live_stream runs whose
        # close_session → persist_live_session handoff dropped on the
        # floor (silent apply_async failure, queue backpressure, worker
        # restart). Re-stages ``TestRun.event_archive`` into Redis and
        # re-queues the persist task so the REAL test names land in
        # ``test_cases`` within ~2 minutes — before the hourly
        # ``backfill-placeholder-test-cases`` task would mask them
        # with ``[ingestion gap …]`` rows.
        "auto-recover-completed-live-runs": {
            "task": "app.worker.tasks.auto_recover_completed_live_runs",
            "schedule": timedelta(minutes=2),
        },
        # Phase 4 — tiered duplicate authored-test-case detection. Sweeps every
        # project nightly at 06:00 UTC (downstream of the 05:30 canonical-
        # deletion reconcile so the catalog is settled first) and upserts
        # ``duplicate_test_case_candidates`` for the /test-management Duplicates
        # review queue. Offline-first + idempotent — the worker task owns the
        # per-project commit; the detection service stages only. Can also be
        # triggered ad-hoc per project from the router.
        "nightly-duplicate-detection": {
            "task": "app.worker.tasks.run_duplicate_detection",
            "schedule": crontab(hour=6, minute=0),
        },
        # W23a FAIL-11: cross-run insights, HOURLY at :40 (free of every other
        # hourly minute: :00 purge, :10, :20, :30, :35, :50 and the */15 /
        # 5-59/15 sets). Per active project whose cross_run_insights is on:
        # four read-only detectors, EACH on its own short session and commit
        # (one failing detector rolls back nothing of the others), never two
        # sessions open at once; a global Redis lock, fail CLOSED (Redis down
        # -> the hour is skipped and the next one re-evaluates). Rules only, no
        # LLM; nobody is notified.
        "hourly-cross-run-insights": {
            "task": "app.worker.tasks.detect_cross_run_insights",
            "schedule": crontab(minute=40),
            "options": {"queue": "default"},
        },
        # W23a TRND-03: the expected-run cadence check, every 15 minutes at
        # :07 / :22 / :37 / :52 (off the */15 and 5-59/15 sets). Decides each
        # expected window that ended since the cadence's cursor; one session
        # and commit per project that HAS a cadence; a global Redis lock, fail
        # CLOSED (the cursor does not move, the next tick catches up: a miss is
        # late, never lost or doubled). Observe only: nothing touches CI.
        "quarter-hourly-run-cadence-check": {
            "task": "app.worker.tasks.check_run_cadences",
            "schedule": crontab(minute="7-59/15"),
            "options": {"queue": "default"},
        },
        # W34 STRAT-13: the drop-folder polling watcher, every minute. Only a
        # deployment that declares project-scoped storage principals may list
        # each active project's <id>/runs/ and <slug>/runs/ and queue a new
        # <build>/upload_complete.json through ingest_test_run. A global Redis
        # lock fails CLOSED (one sweep at a time; Redis down -> the minute is
        # skipped); the deployment gate or feature flag off -> no storage call.
        # History at the first sweep is never queued.
        "watch-drop-folders": {
            "task": "app.worker.tasks.watch_drop_folders",
            "schedule": crontab(minute="*"),
            "options": {"queue": "default"},
        },
    },
    # Prevent memory bloat from stale results
    result_expires=3600,
    # Worker reliability
    worker_prefetch_multiplier=1,   # fair dispatch — one task at a time per slot
    task_acks_late=True,            # ack only after task completes (safe retries on crash)
    # If the broker connection drops while a late-acked task is executing,
    # cancel the child process so Redis can redeliver the message instead of
    # leaving an in-flight task detached from the consumer.  Durable child
    # outbox rows remain the source of truth; this setting only bounds the
    # broker-side recovery path.
    worker_cancel_long_running_tasks_on_connection_loss=True,
    worker_max_tasks_per_child=200, # recycle worker process after 200 tasks (prevent leaks)
    # Time limits: soft sends SIGTERM to task coroutine, hard sends SIGKILL
    task_soft_time_limit=1740,      # 29 min soft (pipeline tasks can run up to 30 min)
    task_time_limit=1860,           # 31 min hard
    # Connection resilience
    broker_connection_retry_on_startup=True,
    broker_connection_max_retries=10,
)


# ── Beat must not subscribe to task results ──────────────────────────────────
#
# Celery beat is fire-and-forget: it dispatches periodic tasks and never reads
# what they return. But ``Celery.send_task`` does this (``app/base.py``; celery
# 5.7.0 defaults to None where 5.6.3 had False -- both falsy, so nothing changed):
#
#     ignore_result = options.pop('ignore_result', None)
#     ...
#     if not ignore_result:
#         self.backend.on_task_call(P, task_id)
#
# With the Redis result backend, ``on_task_call`` starts a **result consumer** --
# a pub/sub subscription per dispatched task -- inside the long-lived beat
# process. They accumulate until the backend connection cannot be re-established
# and beat dies with:
#
#     celery.beat.SchedulingError: Couldn't apply scheduled task <name>:
#     Retry limit exceeded while trying to reconnect to the Celery result store
#     backend. The Celery application must be restarted.
#
# After that beat logs "Sending due task" but the publish never lands, so EVERY
# periodic task silently stops while the container still reports healthy. Observed
# on the local stack 2026-09-19: the worker received nothing for 20+ minutes,
# every queue sat at depth 0, and 20 `run_downstream_outbox` rows stayed `pending`
# with `attempts=0` -- no AI pipeline, no webhooks, no notifications. It looks
# exactly like a broken relay, and it is not: invoking
# ``claim_downstream_dispatches`` directly claimed all 20 rows correctly.
#
# Note ``ignore_result`` is read from the per-call **options**, NOT from
# ``conf.task_ignore_result`` -- setting that would change nothing here. And beat
# reaches ``send_task`` rather than ``Task.apply_async`` because the task is not
# registered in the beat process, so the task-level ``ignore_result`` attribute
# is not consulted either. The option has to be on the schedule entry.
#
# Injected in a loop rather than typed into all 45 entries: a per-entry option is
# a rule the author of entry 46 has to remember, and this failure is invisible
# until periodic work silently stops.
for _entry in celery_app.conf.beat_schedule.values():
    _options = _entry.setdefault("options", {})
    _options.setdefault("ignore_result", True)
del _entry, _options


# ── Post-fork DB pool isolation ──────────────────────────────────────────────
#
# Celery's default pool is prefork: ``--concurrency=N`` forks N children from
# this parent process. ``get_engine()`` / ``get_session_factory()`` are
# ``@lru_cache``'d, so if ANYTHING touches the database in the parent before the
# fork, every child inherits the same SQLAlchemy pool — and therefore the same
# open asyncpg sockets (same file descriptors). Two children driving one socket
# produces exactly:
#
#     asyncpg.exceptions._base.InterfaceError:
#     cannot perform operation: another operation is in progress
#
# observed on the ingestion worker during a 60-run bulk upload, where it made
# most first attempts fail and retry.
#
# ``worker/loop_runner.py`` handles the *event loop* half of this
# problem (BUG-003) — a pool bound to a loop that was since closed. It cannot
# help here: that is per-process bookkeeping, and this is one pool shared ACROSS
# processes by fork.
#
# The fix is to make each child build its own engine. Note it must CLEAR the
# caches, not dispose them: ``dispose()`` in a child would close sockets the
# parent and sibling children are still using. Clearing means the next
# ``get_engine()`` inside this child constructs a fresh engine, and the inherited
# one is simply never used again here.
@setup_logging.connect
def _configure_structured_logging(**_kwargs: object) -> None:
    """The worker and beat log through the API's pipeline (``configure_logging``): ``LOG_FORMAT``, the service fields
    and the privacy redaction processor on every record, messages included.

    Only ``app.main`` called ``configure_logging()``, and no worker or beat process imports it, so their lines went
    through structlog's unconfigured defaults and Celery's own handlers: no ``_privacy_redaction`` (e-mail and secret
    masking) and no JSON (found writing W32's log-store guidance, 2026-11-05). A receiver on this signal also tells
    Celery not to replace the root logger's handlers with its own."""
    from app.core.logging_config import configure_logging

    configure_logging()


@worker_process_init.connect
def _reset_db_pool_after_fork(**_kwargs: object) -> None:
    """Give every prefork child its own DB engine and connection pool."""
    from app.db.postgres import get_engine, get_session_factory

    get_engine.cache_clear()
    get_session_factory.cache_clear()

    # A loop the parent built shares its selector with the parent; the child
    # must never use or close it (re-audit M1, worker/loop_runner.py).
    from app.worker.loop_runner import forget_inherited_loop

    forget_inherited_loop()

    # Each prefork child is a separate process, so the offline embedder guard
    # has to be installed in every one of them. Without this the child that
    # happens to run reindex_search would download the weights that
    # AI_OFFLINE_MODE is supposed to forbid — which is exactly how the
    # 1 GiB worker got OOM-killed in a restart loop.
    try:
        from app.services.local_embedder_guard import install_offline_embedder_guard

        install_offline_embedder_guard()
    except Exception:  # noqa: BLE001 — never block a worker child on the guard
        pass


# ── Prometheus: worker-side metrics ───────────────────────────────────────────
#
# TestLookupTaskLatencyHigh alerts on celery_task_runtime_seconds. Only the
# worker sees task execution, so the backend cannot emit it — the worker has to
# expose its own scrape target.
#
# Prefork means each child keeps a private registry, so the exporting process
# would otherwise publish only its own numbers. prometheus_client multiprocess
# mode solves it: children write metric files into PROMETHEUS_MULTIPROC_DIR and
# the exporter aggregates them. Without that directory set we deliberately do
# NOT start the server — publishing one child's view as if it were the whole
# worker is worse than publishing nothing.

_TASK_STARTED_AT: dict[str, float] = {}


def _task_log_context(task=None, task_id=None) -> dict[str, object]:
    """Canonical task identity and allowlisted diagnostic correlation only.

    Headers and task arguments are not an authority boundary. In particular,
    never copy arbitrary broker headers or payload fields into log context.
    """
    request = getattr(task, "request", None)
    retries = getattr(request, "retries", 0)
    context: dict[str, object] = {
        "celery_task_id": task_id or getattr(request, "id", None) or "unknown",
        "celery_task_name": getattr(task, "name", None) or "unknown",
        "celery_retry": retries if isinstance(retries, int) and retries >= 0 else 0,
    }
    headers = getattr(request, "headers", None)
    if not isinstance(headers, Mapping):
        headers = {}
    candidates = {
        "request_id": (
            headers.get("request_id"), headers.get("x-request-id"), headers.get("X-Request-ID"),
        ),
        "correlation_id": (headers.get("correlation_id"), getattr(request, "correlation_id", None)),
    }
    for field, values in candidates.items():
        for value in values:
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value):
                context[field] = value
                break
    return context


@task_prerun.connect
def _bind_task_log_context(task_id=None, task=None, **_kwargs: object) -> None:
    """Start every execution with fresh context, including retries/reused children."""
    from structlog.contextvars import bind_contextvars, clear_contextvars, get_contextvars

    request = getattr(task, "request", None)
    if request is not None and getattr(request, "is_eager", False):
        # Eager tasks run inside the caller's request/context rather than a
        # worker child. Restore that caller after this execution completes.
        request._testlookup_parent_log_context = get_contextvars()
    clear_contextvars()
    bind_contextvars(**_task_log_context(task=task, task_id=task_id))


@celeryd_init.connect
def _prepare_worker_metrics_directory(**_kwargs: object) -> None:
    """Keep the launcher's early reset, with a fallback for direct Celery CLI use.

    Celery imports task modules before celeryd_init. The reference launcher
    clears old metric files before those imports and this idempotent check
    preserves current parent files already mapped by prometheus_client.
    """
    try:
        from app.worker.worker_process import prepare_startup

        prepare_startup(READY_SENTINEL)
    except Exception as exc:  # noqa: BLE001 — direct legacy launches keep their failure diagnostics
        import structlog

        structlog.get_logger(__name__).error(
            "worker_metrics_directory_reset_failed",
            error_type=type(exc).__name__,
        )


@task_prerun.connect
def _record_task_start(task_id=None, task=None, **_kwargs: object) -> None:
    import time

    if task_id:
        _TASK_STARTED_AT[task_id] = time.perf_counter()


@task_postrun.connect
def _record_task_runtime(task_id=None, task=None, **_kwargs: object) -> None:
    """Observe execution time. Never let instrumentation fail a task."""
    import time

    started = _TASK_STARTED_AT.pop(task_id, None) if task_id else None
    if started is None:
        return
    try:
        from app.core.metrics import celery_task_runtime_seconds
        from app.core.metric_dimensions import task_queue_family

        queue = ""
        request = getattr(task, "request", None)
        if request is not None:
            queue = getattr(request, "delivery_info", {}).get("routing_key", "") or ""
        celery_task_runtime_seconds.labels(
            task_name=_metric_task_name(task),
            queue_name=task_queue_family(queue),
        ).observe(time.perf_counter() - started)
    except Exception:  # noqa: BLE001 — metrics must never break the task
        pass


@lru_cache(maxsize=1)
def _metric_task_names() -> frozenset[str]:
    """Freeze deployed task identities, never growing with received headers."""
    from app.core.metric_dimensions import MAX_METRIC_TASK_NAMES

    # An eager task or an early signal can reach this before worker startup
    # imports the configured task modules. Freeze the complete code registry,
    # rather than permanently admitting only Celery's built-in tasks. Import
    # failures leave the cache empty so a partial registry is never frozen.
    loader = getattr(celery_app, "loader", None)
    if loader is not None:
        loader.import_default_modules()
    return frozenset(sorted(celery_app.tasks)[:MAX_METRIC_TASK_NAMES])


def _metric_task_name(task: object) -> str:
    name = getattr(task, "name", None)
    return name if isinstance(name, str) and name in _metric_task_names() else "other"


@task_postrun.connect
def _record_task_outcome(task_id=None, task=None, state=None, **_kwargs: object) -> None:
    """Count task outcomes so failure and retry are visible to Prometheus.

    ``testlookup_celery_tasks_total`` backs
    TestLookupFlakyQuarantineMaintenanceFailing and
    TestLookupPerfBaselineRefreshFailing. Nothing anywhere incremented it, so
    both alerts were structurally unable to fire — verified against the live
    deployment's /metrics, 0 samples. Same class as ``celery_queue_length``
    and ``celery_task_runtime_seconds`` before it.

    It is also the only signal that separates a task still retrying from one
    that has failed terminally — queue depth cannot, because a task waiting
    on a retry countdown is not on the queue at all.

    Known Celery states retain their names; custom states share ``other``.
    Task names must belong to the frozen, capped deployed code registry.
    """
    try:
        from app.core.metrics import celery_tasks_total
        from app.core.metric_dimensions import TASK_STATES, bounded_dimension

        celery_tasks_total.labels(
            task_name=_metric_task_name(task),
            status=bounded_dimension(str(state or "unknown").lower(), TASK_STATES),
        ).inc()
    except Exception:  # noqa: BLE001 — metrics must never break the task
        pass


@task_postrun.connect
def _clear_task_log_context(task=None, state=None, **_kwargs: object) -> None:
    """Postrun runs for success, failure and retry; none may leak into the next task."""
    from structlog.contextvars import bind_contextvars, clear_contextvars

    try:
        if settings.OTEL_EXPORTER_OTLP_LOGS_ENDPOINT:
            import structlog

            outcome = {"SUCCESS": "success", "FAILURE": "failure", "RETRY": "retry"}.get(state, "other")
            task_logger = structlog.get_logger(__name__)
            log = task_logger.warning if outcome in {"failure", "retry"} else task_logger.info
            log("celery_task_execution", state=outcome)
    finally:
        clear_contextvars()
        request = getattr(task, "request", None)
        parent_context = getattr(request, "_testlookup_parent_log_context", None)
        if request is not None and getattr(request, "is_eager", False) and isinstance(parent_context, dict):
            del request._testlookup_parent_log_context
            bind_contextvars(**parent_context)


#: Generation-owned state. The stdlib launcher clears it before Celery imports.
READY_SENTINEL = "/tmp/celery-worker-ready"


@worker_ready.connect
def _mark_worker_ready(**_kwargs: object) -> None:
    """Signal readiness with a file instead of a control-channel round-trip.

    The readiness probe used to run ``celery inspect ping --timeout=10`` inside
    a 15 s exec. That measures how *responsive* the worker is, not whether it
    is working — and under a saturated prefork pool (four children pinned at
    the CPU limit) the reply misses the deadline. Kubernetes then marks a
    perfectly healthy worker NotReady.

    For a queue consumer with no Service in front of it, readiness gates only
    the rollout, so that failure mode is worse than useless: it **deadlocks the
    deploy**. Observed on the reference K3s install — the new ReplicaSet never reported
    Ready, so the Deployment could not scale down the old one, and an
    OOM-looping pod from the previous revision stayed alive serving the queue
    while the replacement sat NotReady beside it.

    ``worker_ready`` fires after the consumer has connected to the broker and
    begun consuming. Publish the current launch generation and process identity
    so a preserved file cannot make its replacement ready before startup.
    The stdlib probes verify this state without importing Celery or contacting
    the broker, and liveness checks the current parent process.
    """
    from app.worker.worker_process import mark_ready

    mark_ready(READY_SENTINEL)


@worker_shutdown.connect
def _clear_worker_ready(**_kwargs: object) -> None:
    """Release only this parent's state after its shutdown finishes."""
    from app.worker.worker_process import clear_current

    clear_current(READY_SENTINEL)


@worker_shutting_down.connect
def _stop_worker_readiness(**_kwargs: object) -> None:
    """Warm shutdown stops new readiness while the live parent drains children."""
    from app.worker.worker_process import clear_ready

    clear_ready(READY_SENTINEL)


@worker_ready.connect
def _start_metrics_server(**_kwargs: object) -> None:
    """Expose /metrics from the worker parent, aggregating child processes."""
    import os

    multiproc_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if not multiproc_dir:
        return
    try:
        from prometheus_client import CollectorRegistry, multiprocess, start_http_server

        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        port = int(os.environ.get("WORKER_METRICS_PORT", "9100"))
        start_http_server(port, registry=registry)
        _start_metrics_file_guard()
    except Exception as exc:  # noqa: BLE001 — a metrics port must never stop a worker
        import structlog

        structlog.get_logger(__name__).error(
            "worker_metrics_server_start_failed",
            port=os.environ.get("WORKER_METRICS_PORT", "9100"),
            error=str(exc),
        )


def _reap_dead_child_metric_gauges(metric_dir: Path) -> None:
    """Remove only live gauges whose process is confirmed absent on POSIX.

    A killed/OOM child cannot run ``worker_process_shutdown``. This directory
    belongs to one worker parent and its children; a successful or denied
    existence probe must preserve that process's observations. Counters,
    histograms and non-live gauges retain their existing lifecycle.
    """
    import os

    if os.name != "posix":
        return

    from prometheus_client import multiprocess

    try:
        files = tuple(metric_dir.glob("gauge_live*_*.db"))
    except OSError:
        return
    pids: set[int] = set()
    for metric_file in files:
        match = re.fullmatch(
            r"gauge_live(?:all|sum|min|max|mostrecent)_([1-9][0-9]*)\.db",
            metric_file.name,
        )
        if match is None:
            continue
        try:
            if metric_file.is_symlink() or not metric_file.is_file():
                continue
            pids.add(int(match.group(1)))
        except (OSError, ValueError):
            continue

    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                multiprocess.mark_process_dead(pid, path=str(metric_dir))
            except OSError:
                # Child shutdown may have removed the same gauge already.
                pass
        except (OSError, OverflowError):
            # Permission denied or an unrepresentable PID is not proof of death.
            continue


def _start_metrics_file_guard() -> None:
    """Recycle the worker before dead-child metric files become unbounded.

    Counter and histogram files cannot be deleted when a prefork child exits:
    doing so would lose completed task observations. The orchestrator already
    restarts workers, so a bounded container lifecycle preserves observations
    until the final scrape and lets Prometheus handle the subsequent reset.
    """
    import os
    import signal
    import threading

    metric_dir = Path(os.environ["PROMETHEUS_MULTIPROC_DIR"])
    max_files = int(os.environ.get("WORKER_METRICS_MAX_FILES", "256"))
    interval = float(os.environ.get("WORKER_METRICS_FILE_CHECK_SECONDS", "60"))
    final_scrape_grace = float(
        os.environ.get("WORKER_METRICS_FINAL_SCRAPE_GRACE_SECONDS", "65")
    )

    def guard() -> None:
        import structlog

        logger = structlog.get_logger(__name__)
        while True:
            _reap_dead_child_metric_gauges(metric_dir)
            if len(list(metric_dir.glob("*.db"))) > max_files:
                logger.warning(
                    "worker_metrics_file_limit_reached",
                    directory=str(metric_dir),
                    max_files=max_files,
                )
                # Prometheus scrapes workers every 30 seconds in the shipped config.
                # Keep the complete registry available for two final scrapes
                # before asking Celery to shut down gracefully.
                threading.Event().wait(final_scrape_grace)
                os.kill(os.getpid(), signal.SIGTERM)
                return
            threading.Event().wait(interval)

    threading.Thread(
        target=guard,
        name="prometheus-multiproc-file-guard",
        daemon=True,
    ).start()


@worker_process_shutdown.connect
def _clear_dead_child_metrics(**_kwargs: object) -> None:
    """Tell prometheus_client this child is gone.

    ``--max-tasks-per-child`` recycles prefork children constantly (200 tasks
    here), so without this the multiprocess directory accumulates a file set per
    dead PID for the life of the pod.

    ``mark_process_dead`` clears the *gauge* files for the PID; counter and
    histogram files are deliberately left, because their observations already
    happened and dropping them would rewrite history — a task that ran is a task
    that ran, whether or not the worker that ran it still exists.
    """
    import os

    if not os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        return
    try:
        from prometheus_client import multiprocess

        multiprocess.mark_process_dead(os.getpid())
    except Exception:  # noqa: BLE001 — never block worker shutdown
        pass


@worker_process_shutdown.connect
def _close_worker_loop(**_kwargs: object) -> None:
    """Drain this child's loop -- engine, Redis, httpx -- on the loop that owns them.

    Re-audit M1: tasks now share one event loop per child, so the drain that
    used to run after every task runs once, here.
    """
    try:
        from app.worker.loop_runner import shutdown_worker_loop

        shutdown_worker_loop()
    except Exception:  # noqa: BLE001 -- never block worker shutdown
        pass


# Register completion last so the operational execution log observes the
# consumer span before its context is restored. No Celery instrumentation
# package or task wrapper is required.
from app.worker.tracing import (  # noqa: E402
    finish_task_trace, initialize_worker_tracing, propagate_traceparent, shutdown_worker_tracing, start_task_trace,
)

worker_process_init.connect(initialize_worker_tracing, weak=False)
worker_process_shutdown.connect(shutdown_worker_tracing, weak=False)
before_task_publish.connect(propagate_traceparent, weak=False)
task_prerun.connect(start_task_trace, weak=False)
task_postrun.connect(finish_task_trace, weak=False)

# Queue delay sampling is independent of tracing and uses a single reserved
# scalar header. Runtime histogram_count remains the completion-attempt signal.
from app.worker.queue_wait import finish_queue_wait, observe_queue_wait, stamp_publish_time  # noqa: E402

before_task_publish.connect(stamp_publish_time, weak=False, dispatch_uid="testlookup.queue_wait.publish")
task_prerun.connect(observe_queue_wait, weak=False, dispatch_uid="testlookup.queue_wait.start")
task_postrun.connect(finish_queue_wait, weak=False, dispatch_uid="testlookup.queue_wait.finish")
