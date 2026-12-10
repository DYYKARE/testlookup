"""Test names are stored without the credentials a parametrised test can put in them.

Failure text was redacted before it was stored. The name-like fields were
written as uploaded, and they are shown, searched, e-mailed and sent to Jira:
``test_login[https://user:token@host]`` kept its token.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.postgres import TestCase
from app.services import ingestion
from app.services.ingestion_sanitization import DISPLAY_NAME_FIELDS, display_names

# Built from parts so that no scanner reads a credential into this file.
TOKEN = "gh" + "p_" + "a1B2" * 9
URL_NAME = "test_login[https://ci-bot:" + "s3cr3t-not-real" + "@ci.example/job]"


def test_a_credential_in_a_name_is_removed_and_the_rest_is_kept():
    names = display_names({"test_name": URL_NAME, "suite_name": f"api {TOKEN}", "class_name": "tests.api.TestLogin"})

    assert "s3cr3t-not-real" not in names["test_name"] and names["test_name"].startswith("test_login[https://ci-bot:")
    assert TOKEN not in names["suite_name"] and names["suite_name"].startswith("api ")
    assert names["class_name"] == "tests.api.TestLogin"


@pytest.mark.parametrize(
    "name",
    [
        "test_checkout_total",
        "tests/api/test_orders.py::TestOrders::test_create[eur-2]",
        "Login › shows an error for a wrong password",
        "test_invite[ada@example.test]",          # an address is not a credential: left alone
        "com.acme.billing.InvoiceServiceTest.rounds_half_up",
    ],
)
def test_an_ordinary_name_is_stored_as_uploaded(name):
    assert display_names({"test_name": name})["test_name"] == name


def test_every_name_field_is_covered_and_missing_ones_stay_missing():
    names = display_names({"test_name": "t", "epic": 7})

    assert tuple(names) == DISPLAY_NAME_FIELDS
    assert names["full_name"] is None and names["feature"] is None
    assert names["epic"] == 7, "a non-string is not this function's business"


def test_the_scrub_is_stable_so_the_same_upload_always_stores_the_same_name():
    once = display_names({"test_name": URL_NAME})["test_name"]
    assert display_names({"test_name": once})["test_name"] == once


@pytest.mark.asyncio
async def test_the_stored_row_hides_the_credential_and_keeps_the_identity_of_the_uploaded_name():
    added: list[object] = []
    db = SimpleNamespace(add=MagicMock(side_effect=added.append), flush=AsyncMock(), execute=AsyncMock())
    run = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    case = {
        "test_name": URL_NAME, "class_name": "tests.api.TestLogin", "suite_name": f"api {TOKEN}",
        "full_name": f"tests.api.TestLogin.{URL_NAME}", "feature": "Sign-in", "status": "passed",
    }

    row = await ingestion._upsert_test_case(db, case, run, existing_was_prefetched=True)

    assert isinstance(row, TestCase)
    stored = " ".join(str(getattr(row, field)) for field in DISPLAY_NAME_FIELDS)
    assert "s3cr3t-not-real" not in stored and TOKEN not in stored
    assert row.feature == "Sign-in" and row.class_name == "tests.api.TestLogin"
    # The identity is the uploaded name's hash: history and re-ingest matching do not move.
    assert row.test_fingerprint == ingestion.make_test_fingerprint(URL_NAME, "tests.api.TestLogin")
    assert row.test_fingerprint != ingestion.make_test_fingerprint(row.test_name, row.class_name)


# ── run-level CI labels ──────────────────────────────────────────────────────


def test_a_credential_in_a_run_label_is_removed_and_ordinary_labels_are_untouched():
    from app.services.ingestion_sanitization import scrub_run_label

    assert TOKEN not in scrub_run_label(f"nightly-{TOKEN}")
    assert "s3cr3t-not-real" not in scrub_run_label("https://ci-bot:" + "s3cr3t-not-real" + "@git.example/acme/app")
    for ordinary in ("build-4711", "feature/JIRA-12-login", "acme/payments", "ada@example.test", "staging-eu"):
        assert scrub_run_label(ordinary) == ordinary
    assert scrub_run_label(None) is None and scrub_run_label(42) == 42


@pytest.mark.asyncio
async def test_the_sentinel_path_looks_the_run_up_by_the_scrubbed_labels():
    from app.models.schemas import SentinelFile

    class _Stop(Exception):
        pass

    project = SimpleNamespace(id=uuid.uuid4(), ocp_namespace=None)
    statements: list[object] = []

    async def _execute(statement):
        statements.append(statement)
        if len(statements) == 1:  # the project lookup
            return SimpleNamespace(scalar_one_or_none=lambda: project)
        raise _Stop  # the run lookup: what it matches on is what this test reads

    sentinel = SentinelFile(
        project_id=str(project.id), build_number=f"nightly-{TOKEN}", jenkins_job="acme/payments", branch="main",
    )

    with pytest.raises(_Stop):
        await ingestion._upsert_test_run(SimpleNamespace(execute=_execute), sentinel, "uploads/p/r/")

    matched_on = [str(value) for value in statements[1].compile().params.values()]
    assert any(value.startswith("nightly-") for value in matched_on)
    assert not [value for value in matched_on if TOKEN in value]
    # The caller's object is not changed; the function works on a scrubbed copy.
    assert TOKEN in sentinel.build_number


@pytest.mark.asyncio
async def test_the_api_path_scrubs_the_labels_before_the_run_is_looked_up(monkeypatch):
    from app.services import ingestion_pipeline as pipeline

    captured: dict[str, object] = {}

    class _Stop(Exception):
        pass

    def _identity(**kwargs):
        captured.update(kwargs)
        raise _Stop

    monkeypatch.setattr(pipeline, "build_ingestion_identity", _identity)

    with pytest.raises(_Stop):
        await pipeline.create_run_from_payload(
            SimpleNamespace(), run_id=str(uuid.uuid4()), project_id=str(uuid.uuid4()),
            build_number=f"nightly-{TOKEN}", ci_repo="acme/payments", jenkins_job=f"deploy {TOKEN}",
        )

    assert TOKEN not in str(captured["build_number"]) and str(captured["build_number"]).startswith("nightly-")
    assert captured["ci_repo"] == "acme/payments"
    assert TOKEN not in str(captured["jenkins_job"])
