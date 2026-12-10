"""Uploader-controlled fields that used to be stored exactly as they arrived.

Failure text has always been redacted at ingest. These fields were not, although whoever holds an ingest key
chooses every byte of them: Allure ``{"name", "value"}`` parameters, the CI job link, step names, and the raw
Allure result document kept in MongoDB. All values below are synthetic.
"""
import pytest

from app.models.schemas import http_ci_run_url
from app.services import redaction_service
from app.services.ingestion import _redact_dict_or_list, _scrubbed_allure_document
from app.services.ingestion_sanitization import scrub_label_text
from app.services.redaction_service import redact_credential_shapes, redact_dict, redact_text

FAKE_PAT = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


class TestNameValueParameters:
    def test_a_pair_named_like_a_secret_loses_its_value(self):
        stored = _redact_dict_or_list(
            [
                {"name": "password", "value": "hunter2-EXAMPLE"},
                {"name": "apiKey", "value": "FAKE-key-EXAMPLE-01"},
                {"key": "db_password", "values": ["a", "b"]},
                {"name": "browser", "value": "chrome"},
                {"name": "password", "value": None},
            ],
            redact_dict,
        )
        assert stored == [
            {"name": "password", "value": "[REDACTED]"},
            {"name": "apiKey", "value": "[REDACTED]"},
            {"key": "db_password", "values": "[REDACTED]"},
            {"name": "browser", "value": "chrome"},
            {"name": "password", "value": None},
        ]

    def test_masked_parameters_still_drop_their_value(self):
        assert _redact_dict_or_list({"name": "x", "value": "v", "mode": "masked"}, redact_dict) == {
            "name": "x", "value": None, "mode": "masked", "masked": True,
        }


class TestCiRunUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://ci.example/job/app/123/",
            "https://github.com/acme/app/actions/runs/1234567890/job/987654321",
            "https://gitlab.example/acme/app/-/pipelines/42?ref=main",
        ],
    )
    def test_an_ordinary_link_is_stored_unchanged(self, url):
        assert http_ci_run_url(url) == url

    def test_credentials_are_stripped_before_the_link_is_stored(self):
        stored = http_ci_run_url("https://deploy:tok3nvalue@ci.example/job/1?token=abc123def&x=1")
        assert stored == "https://ci.example/job/1?token=[REDACTED]&x=1"
        assert http_ci_run_url(stored) == stored  # idempotent: the run-matching key is stable

    def test_non_http_values_are_still_dropped(self):
        assert http_ci_run_url("javascript:alert(1)") is None
        assert http_ci_run_url(None) is None


class TestRawAllureDocument:
    DOC = {
        "uuid": "0d3f6a1c-9c1e-4f6e-8a55-1d2e3f4a5b6c",
        "historyId": "9f86d081884c7d659a2feaa0c55ad015",
        "name": "test_login",
        "status": "failed",
        "start": 1765200000000,
        "statusDetails": {
            "message": "expected 200 got 401 for https://svc:p4ssw0rd-EXAMPLE@api.example/x",
            "trace": 'File "t.py", line 3\n  Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345',
        },
        "parameters": [{"name": "password", "value": "hunter2-EXAMPLE"}, {"name": "browser", "value": "chrome"}],
        "labels": [{"name": "tag", "value": "smoke"}],
        "steps": [{"name": "open page", "status": "passed", "attachments": [{"source": "a1-attachment.png"}]}],
    }

    def test_no_secret_survives_and_the_structure_does(self):
        stored = _scrubbed_allure_document(self.DOC)
        flat = repr(stored)
        for needle in ("p4ssw0rd-EXAMPLE", "hunter2-EXAMPLE", "abcdefghijklmnopqrstuvwxyz012345"):
            assert needle not in flat
        # what the stack-trace tool and the exports read is still there
        assert stored["uuid"] == self.DOC["uuid"] and stored["historyId"] == self.DOC["historyId"]
        assert stored["status"] == "failed" and stored["start"] == 1765200000000
        assert stored["statusDetails"]["message"].startswith("expected 200 got 401")
        assert stored["parameters"][1] == {"name": "browser", "value": "chrome"}
        assert stored["labels"] == self.DOC["labels"] and stored["steps"][0]["name"] == "open page"

    def test_the_caller_s_document_is_not_mutated(self):
        before = repr(self.DOC)
        _scrubbed_allure_document(self.DOC)
        assert repr(self.DOC) == before


class TestLabels:
    @pytest.mark.parametrize(
        "name",
        [
            "Given I open the login page",
            "Password: reset flow works",
            "Then status is 200 for build 4155550100 at 10.0.0.1",
            "com.example.pages.LoginPage.enterCredentials(String,String)",
            "step",
            "",
        ],
    )
    def test_ordinary_step_names_are_left_alone(self, name):
        assert scrub_label_text(name) == name

    @pytest.mark.parametrize(
        "name, needle",
        [
            ("When I log in as jane.doe@example.com", "jane.doe@example.com"),
            ("call https://svc:s3cr3tpw-EXAMPLE@api.internal/v1", "s3cr3tpw-EXAMPLE"),
            (f"use token {FAKE_PAT}", FAKE_PAT),
            ("send Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345", "abcdefghijklmnopqrstuvwxyz012345"),
        ],
    )
    def test_credentials_and_addresses_are_removed(self, name, needle):
        stored = scrub_label_text(name)
        assert needle not in stored
        assert scrub_label_text(stored) == stored

    def test_emails_can_be_kept_for_a_field_that_names_a_person(self):
        assert scrub_label_text("jane.doe@example.com", emails=False) == "jane.doe@example.com"


def test_the_word_heuristics_were_moved_not_changed():
    """``redact_text`` must apply the same patterns in the same order as before the split."""
    sources = [pattern.pattern for pattern, _ in redaction_service._CREDENTIAL_PATTERNS]
    assignment = [pattern.pattern for pattern, _ in redaction_service._ASSIGNMENT_PATTERNS]
    assert len(assignment) == 4 and sources[8:12] == assignment
    assert [p for p in sources if p not in assignment] == [
        pattern.pattern for pattern, _ in redaction_service._SHAPE_CREDENTIAL_PATTERNS
    ]
    assert redact_text("password=hunter2-EXAMPLE") == "password=[REDACTED]"
    assert redact_credential_shapes("password=hunter2-EXAMPLE") == "password=hunter2-EXAMPLE"
