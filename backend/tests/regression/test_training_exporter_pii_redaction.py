"""Regression: the reasoning-track fine-tune export leaked PII (audit S3).

Training exports can carry test names, error messages, root-cause summaries,
and raw Mongo ReAct traces. Those fields may contain environment URLs, emails,
and secrets, so anyone with access to the training bucket (or any model trained
on it) must receive only the redacted form.

Fix: free text and structured assistant values pass through the redaction
boundary before they land in the corpus. These tests pin:

1. ``_format_reasoning_chain`` redacts each ReAct step;
2. classifier and reasoning assistant JSON is redacted before serialization;
3. the common JSONL boundary redacts every track without corrupting JSON.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("sqlalchemy")

from app.services.privacy_service import sanitize_for_persistence  # noqa: E402
from app.services.training.exporter import TrainingDataExporter  # noqa: E402

pytestmark = pytest.mark.regression

# A string the redactor is known to scrub (mirror the webhook/privacy fixtures).
_EMAIL = "alice@example.com"
# The redactor emits typed placeholders (e.g. [REDACTED_EMAIL]); match the prefix.
_REDACTED = "[REDACTED"


def test_redaction_fixture_actually_scrubs_the_marker():
    """Guard: if the redactor stops scrubbing emails this whole test is moot,
    so assert the boundary really transforms our marker before relying on it."""
    assert sanitize_for_persistence(f"contact {_EMAIL} now") != f"contact {_EMAIL} now"
    assert _EMAIL not in sanitize_for_persistence(f"contact {_EMAIL} now")


def test_format_reasoning_chain_redacts_each_step():
    steps = [
        f"Observation: failed to reach db, admin {_EMAIL} notified",
        "   ",  # whitespace-only → dropped (behaviour preserved)
        f"Action: email {_EMAIL}",
    ]
    turns = TrainingDataExporter._format_reasoning_chain(steps)

    # whitespace-only step still dropped
    assert len(turns) == 2
    for turn in turns:
        assert turn["role"] == "assistant"
        assert _EMAIL not in turn["content"]
        assert _REDACTED in turn["content"]


def test_classifier_assistant_json_redacts_values_before_serializing():
    example = TrainingDataExporter._make_classifier_example(
        test_name=f"checkout for {_EMAIL}",
        error_message=f"api_key=\"{_EMAIL}\"",
        category="PRODUCT_BUG",
        root_cause=f"api_key=\"{_EMAIL}\"",
        confidence=95,
        source="manual_correct",
    )

    assistant = example["messages"][-1]
    payload = json.loads(assistant["content"])
    assert payload["category"] == "PRODUCT_BUG"
    assert payload["confidence"] == 95
    assert _EMAIL not in payload["reasoning"]
    assert _REDACTED in payload["reasoning"]


def test_reasoning_assistant_json_redacts_values_before_serializing():
    example = TrainingDataExporter._make_reasoning_example(
        prompt=f"Investigate failure reported by {_EMAIL}",
        steps=[f"step touching {_EMAIL}"],
        analysis={
            "failure_category": "PRODUCT_BUG",
            "root_cause_summary": f"api_key=\"{_EMAIL}\"",
            "details": {"email": _EMAIL},
        },
    )

    payload = json.loads(example["messages"][-1]["content"])
    assert payload["failure_category"] == "PRODUCT_BUG"
    assert _EMAIL not in json.dumps(payload)
    assert _REDACTED in json.dumps(payload)
    assert [m["role"] for m in example["messages"]] == [
        "system", "user", "assistant", "assistant",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("track", "example", "preserved", "json_label"),
    [
        (
            "classifier",
            {
                "messages": [
                    {"role": "user", "content": f"Test: checkout for {_EMAIL}"},
                    {
                        "role": "assistant",
                        "content": json.dumps({
                            "category": "PRODUCT_BUG",
                            "reasoning": f"api_key=\"{_EMAIL}\"",
                        }),
                    },
                ],
                "_meta": {"source": "manual_correct"},
            },
            "PRODUCT_BUG",
            "category",
        ),
        (
            "reasoning",
            {
                "messages": [
                    {"role": "user", "content": f"Investigate {_EMAIL}"},
                    {
                        "role": "assistant",
                        "content": json.dumps({
                            "failure_category": "FLAKY",
                            "root_cause_summary": f"token={_EMAIL}",
                        }),
                    },
                ],
            },
            "FLAKY",
            "failure_category",
        ),
        (
            "embedding",
            {
                "anchor": f"checkout for {_EMAIL}: failed",
                "positive": f"payment for {_EMAIL}: failed",
                "negative": f"search for {_EMAIL}: timeout",
                "label": "INFRASTRUCTURE",
            },
            "INFRASTRUCTURE",
            None,
        ),
    ],
)
async def test_common_jsonl_boundary_redacts_both_artifacts_without_losing_structure(
    track, example, preserved, json_label
):
    exporter = TrainingDataExporter()
    upload = AsyncMock()

    with patch.object(exporter, "_upload_jsonl", upload), \
         patch("app.services.training.exporter.settings.FINETUNE_EVAL_HOLDOUT", 0.5):
        await exporter._write_jsonl(track, [example, example])

    artifacts = [call.args[1] for call in upload.await_args_list]
    assert len(artifacts) == 2
    for records in artifacts:
        assert len(records) == 1
        record = records[0]
        serialized = json.dumps(record)
        assert _EMAIL not in serialized
        assert _REDACTED in serialized
        assert preserved in serialized
        if json_label is not None:
            assert [message["role"] for message in record["messages"]] == [
                "user", "assistant",
            ]
            payload = json.loads(record["messages"][-1]["content"])
            assert payload[json_label] == preserved
