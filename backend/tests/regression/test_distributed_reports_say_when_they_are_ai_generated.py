"""A shared report page and a PDF say when their analysis is model output.

With the review gate off (the default) the release recommendation and the
executive summary were printed with nothing to say a model wrote them; the
"AI-generated" banner appeared only under the enforced gate.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from app.services import report_distribution_policy as policy
from app.services.report_composition_service import ReportData
from app.services.report_distribution_policy import (
    AI_NOTICE_REVIEWED,
    AI_NOTICE_UNREVIEWED,
    DRAFT_WATERMARK,
    DistributionDecision,
    ai_provenance_notice,
)
from app.services.report_html_renderer import render_report_html
from app.services.report_pdf_renderer import render_report_pdf


def _decision(*, ai: bool, state: str = "pending", watermark: str | None = None) -> DistributionDecision:
    envelope = SimpleNamespace(ai_generated=ai, state=state, review_id=None, reviewed_at=None)
    return DistributionDecision(True, "x", envelope, watermark=watermark)  # type: ignore[arg-type]


def _report(**extra) -> ReportData:
    return ReportData(
        run_id="r1", build_number="481", branch="main", project_name="Checkout",
        generated_at="2026-12-01T09:00:00+00:00", layout="executive", pass_rate=91.5,
        total_tests=200, passed_tests=183, failed_tests=15, skipped_tests=2,
        executive_summary="Payments are unstable.", release_recommendation="NO_GO", **extra,
    )


@pytest.mark.parametrize("state", ["pending", "in_review", "rejected", ""])
def test_unreviewed_model_output_says_so(state: str) -> None:
    assert ai_provenance_notice(_decision(ai=True, state=state)) == AI_NOTICE_UNREVIEWED


def test_accepted_model_output_says_it_was_reviewed() -> None:
    assert ai_provenance_notice(_decision(ai=True, state="accepted")) == AI_NOTICE_REVIEWED


def test_a_report_that_is_not_model_output_carries_no_notice() -> None:
    assert ai_provenance_notice(_decision(ai=False)) == ""


def test_the_draft_banner_is_not_repeated() -> None:
    assert ai_provenance_notice(_decision(ai=True, watermark=DRAFT_WATERMARK)) == ""


def test_the_shared_page_prints_the_notice() -> None:
    page = render_report_html(_report(ai_notice=AI_NOTICE_UNREVIEWED))
    assert AI_NOTICE_UNREVIEWED in page and 'role="note"' in page
    assert page.index(AI_NOTICE_UNREVIEWED) < page.index("NO GO")
    assert AI_NOTICE_UNREVIEWED not in render_report_html(_report())


def test_the_shared_page_escapes_the_notice_and_prefers_the_banner() -> None:
    page = render_report_html(_report(ai_notice="<script>x</script>"))
    assert "<script>x</script>" not in page
    both = render_report_html(_report(ai_notice=AI_NOTICE_UNREVIEWED, draft_watermark=DRAFT_WATERMARK))
    assert DRAFT_WATERMARK in both and AI_NOTICE_UNREVIEWED not in both


def test_the_pdf_renders_with_the_notice() -> None:
    pdf = render_report_pdf(_report(ai_notice=AI_NOTICE_UNREVIEWED))
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    source = inspect.getsource(render_report_pdf)
    assert 'getattr(report, "ai_notice", "")' in source


@pytest.mark.parametrize("module_name", ["app.routers.shared_reports", "app.routers.reports"])
def test_every_place_that_sets_the_banner_sets_the_notice(module_name: str) -> None:
    import importlib

    source = inspect.getsource(importlib.import_module(module_name))
    banners = source.count('report.draft_watermark = decision.watermark or ""')
    assert banners >= 1
    assert source.count("report.ai_notice = ai_provenance_notice(decision)") == banners


def test_the_wording_names_the_model_and_the_review() -> None:
    assert "AI-generated" in policy.AI_NOTICE_UNREVIEWED and "not reviewed" in policy.AI_NOTICE_UNREVIEWED
    assert "AI-generated" in policy.AI_NOTICE_REVIEWED and "reviewed and accepted" in policy.AI_NOTICE_REVIEWED
