"""The deterministic run summary counts BROKEN tests as failing and says when it quotes a model.

Found on the homelab scratch project (2026-11-28): a 9-test run with 2 FAILED and 1 BROKEN
read "completed with 2 failing tests at a 66.7% pass rate", and its "Top AI Findings" quoted
root causes mistral-nemo had written while the summary was labelled "not AI-generated".
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.services import run_summary_service as svc

RUN = uuid.uuid4()
FAILED_NOTE = ("AI analysis could not complete. Reason: Could not parse structured output from agent "
               "(invalid_json). Manual investigation required.")


def _run(failed=2, broken=1):
    return SimpleNamespace(
        id=RUN, project_id=uuid.uuid4(), build_number="qa-6", branch="main", total_tests=9,
        passed_tests=9 - failed - broken, failed_tests=failed, broken_tests=broken, skipped_tests=0,
        pass_rate=round(100 * (9 - failed - broken) / 9, 2),
        updated_at=datetime(2026, 11, 28, tzinfo=timezone.utc), created_at=None,
    )


def _analysis(provider, cause="The test fails on the checkout total.", category="PRODUCT_BUG"):
    return SimpleNamespace(llm_provider=provider, root_cause_summary=cause, failure_category=category)


class _DB:
    """Answers the three reads in order: the run, its analyses, its release decision."""

    def __init__(self, run, analyses):
        self.answers = [
            SimpleNamespace(scalar_one_or_none=lambda: run),
            SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: analyses)),
            SimpleNamespace(scalar_one_or_none=lambda: None),
        ]

    async def execute(self, _stmt):
        return self.answers.pop(0)


@pytest.mark.asyncio
async def test_broken_tests_are_counted_as_failing():
    summary, _ = await svc.build_fallback_summary_with_origin(_DB(_run(failed=2, broken=1), []), str(RUN))

    assert "completed with 3 failing tests at a 66.7% pass rate" in summary.executive_summary


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "analyses, quotes_model_text",
    [
        ([_analysis("openrouter")], True),
        ([_analysis("none"), _analysis("ollama")], True),
        ([_analysis("none"), _analysis(None)], False),
        ([_analysis("openrouter", cause="  ")], False),  # nothing of the model's is quoted
        ([_analysis("openrouter", cause=FAILED_NOTE)], False),  # the product's note, not the model's
        ([], False),
    ],
    ids=["model", "rules-and-model", "rules-only", "model-without-a-cause", "failed-explanation-note",
         "no-analyses"],
)
async def test_the_summary_says_whether_it_quotes_model_written_text(analyses, quotes_model_text):
    summary, quotes = await svc.build_fallback_summary_with_origin(_DB(_run(), analyses), str(RUN))

    assert quotes is quotes_model_text
    if quotes_model_text:
        assert "The test fails on the checkout total." in summary.markdown_report


@pytest.mark.asyncio
async def test_the_failed_explanation_note_is_not_listed_as_a_finding():
    analyses = [_analysis("openrouter", cause=FAILED_NOTE), _analysis("none", cause="Rules: the total is off by 3.")]

    summary, quotes = await svc.build_fallback_summary_with_origin(_DB(_run(), analyses), str(RUN))

    assert "could not complete" not in summary.markdown_report
    assert "Rules: the total is off by 3." in summary.markdown_report and quotes is False


@pytest.mark.asyncio
async def test_the_old_entry_point_still_answers_the_summary_alone():
    summary = await svc.build_fallback_summary(_DB(_run(), [_analysis("openrouter")]), str(RUN))

    assert summary.build_number == "qa-6" and "3 failing tests" in summary.executive_summary


@pytest.mark.asyncio
async def test_a_missing_run_is_none():
    db = _DB(None, [])

    assert await svc.build_fallback_summary_with_origin(db, str(RUN)) is None
    assert await svc.build_fallback_summary(_DB(None, []), str(RUN)) is None
