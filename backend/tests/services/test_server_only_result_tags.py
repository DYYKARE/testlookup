"""An uploaded result can never carry the ``quarantined`` marker.

The release gate (``release_rollup_service._is_quarantined``) and the run verdict
(``run_release_signals.is_blocking_failure``) set a failed test aside when its stored tags contain ``quarantined``.
That marker belongs to the server: ``ingestion_pipeline._apply_quarantine_tags`` adds it for tests under an approved
quarantine. Before this guard a client could upload the tag itself (an Allure label, an xUnit trait, the JSON
``tags`` field) and turn a NO_GO into a GO with no quarantine request and no approval.
"""
import pytest

from app.services import release_rollup_service, run_release_signals
from app.services.ingestion_sanitization import (
    SERVER_ONLY_RESULT_TAGS,
    sanitize_test_result_payload,
    strip_server_only_tags,
)


@pytest.mark.parametrize(
    "uploaded",
    ["quarantined", "Quarantined", "QUARANTINED", " quarantined ", "quarantined\n", "quaran tined", "\tquarantined"],
)
def test_uploaded_marker_is_removed_whatever_its_spelling(uploaded):
    safe = sanitize_test_result_payload(
        {"test_name": "test_pay", "status": "failed", "tags": ["smoke", uploaded, "checkout"]}
    )
    assert safe["tags"] == ["smoke", "checkout"]
    assert not release_rollup_service._is_quarantined(safe["tags"])
    assert run_release_signals.is_blocking_failure(None, safe["tags"])


def test_other_tags_and_shapes_are_untouched():
    assert sanitize_test_result_payload({"tags": ["smoke", "quarantine", "not-quarantined"]})["tags"] == [
        "smoke",
        "quarantine",
        "not-quarantined",
    ]
    assert sanitize_test_result_payload({"tags": []})["tags"] == []
    assert sanitize_test_result_payload({"tags": None})["tags"] is None
    assert "tags" not in sanitize_test_result_payload({"test_name": "t"})
    assert strip_server_only_tags("quarantined") == "quarantined"  # not a list: left for the caller's validation


def test_stored_rows_keep_the_server_marker_when_re_sanitized():
    """``live_persistence_scrub`` re-sanitizes rows the server stored; their marker is server state."""
    safe = sanitize_test_result_payload({"error_message": "boom", "tags": ["quarantined", "smoke"]}, keep_server_tags=True)
    assert safe["tags"] == ["quarantined", "smoke"]


def test_the_gate_marker_is_in_the_server_only_set():
    """If the gate ever reads another tag, it has to be reserved here too."""
    assert release_rollup_service._is_quarantined(["quarantined"])
    assert "quarantined" in SERVER_ONLY_RESULT_TAGS


def test_only_the_persisted_row_rescrub_keeps_server_tags():
    """Every upload path must call the sanitizer without ``keep_server_tags``."""
    import pathlib
    import re

    app_dir = pathlib.Path(__file__).resolve().parents[2] / "app"
    users = sorted(
        path.relative_to(app_dir).as_posix()
        for path in app_dir.rglob("*.py")
        if re.search(r"keep_server_tags\s*=\s*True", path.read_text(encoding="utf-8"))
    )
    assert users == ["services/live_persistence_scrub.py"]
