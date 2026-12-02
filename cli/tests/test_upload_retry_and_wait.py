"""`testlookup upload` retries a server shedding load, and can wait for the outcome.

Re-audit M4 (code review): /api/v1/ingest/file shares the per-project batch
budget with the SDKs and sits behind the backpressure gate, so a CI upload can
now meet a 429 or a 503. The CLI failed on the first one. It follows the SDKs'
rules now: Retry-After exactly, else doubling from 0.5 s, within five minutes.

Re-audit N15: an upload is accepted before it is parsed, so a report the server
then refused -- over the result cap, unparseable -- still printed success and
exited 0. --wait polls the upload's status to the end.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from testlookup_cli.app import app
from testlookup_cli.commands import upload
from testlookup_cli.errors import (
    EXIT_AUTH,
    EXIT_NOT_FOUND,
    EXIT_PERMISSION,
    EXIT_TIMEOUT,
    EXIT_VALIDATION,
    CLIError,
    map_http_error,
)
from typer.testing import CliRunner

runner = CliRunner()


class _Resp:
    def __init__(self, status: int, body: dict | None = None, headers: dict | None = None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class _Client:
    """Scripted responses; records each request, and the bytes each POST sent."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[tuple] = []
        self.post_fields: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs["files"]["file"][1].read()))
        self.post_fields.append({"headers": dict(kwargs["headers"]), "data": dict(kwargs["data"])})
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    async def get(self, url, **_kwargs):
        self.calls.append(("GET", url, None))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


@pytest.fixture
def fake(monkeypatch):
    """A fake clock and a scripted server; nothing sleeps for real."""
    clock = {"now": 0.0}
    sleeps: list[float] = []

    async def _sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(upload, "_sleep", _sleep)
    monkeypatch.setattr(upload, "_clock", lambda: clock["now"])
    monkeypatch.setattr(upload, "get_profile", lambda name=None: {"url": "http://tl.test"})
    monkeypatch.setattr(upload.client, "_build_headers", lambda profile: {})
    state = SimpleNamespace(sleeps=sleeps, client=None)

    def _install(*responses):
        state.client = _Client(responses)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: state.client)
        return state.client

    state.install = _install
    return state


def _report(tmp_path: Path) -> Path:
    path = tmp_path / "r.xml"
    path.write_text("<testsuite/>", encoding="utf-8")
    return path


def _upload(tmp_path: Path) -> dict:
    return asyncio.run(upload._upload_file(path=_report(tmp_path), project="p", build="1"))


# ── The retry policy (the SDKs' rules) ───────────────────────────────────


@pytest.mark.parametrize(
    "value, expected",
    [("30", 30.0), (" 2.5 ", 2.5), ("-4", 0.0), ("", None), (None, None), ("soon", None)],
)
def test_retry_after_in_seconds(value, expected):
    assert upload.parse_retry_after(value) == expected


def test_retry_after_as_an_http_date():
    target = datetime.now(UTC) + timedelta(seconds=90)
    assert 85 <= upload.parse_retry_after(format_datetime(target, usegmt=True)) <= 91


def test_the_servers_retry_after_wins_exactly():
    """No doubling, no halving: what the server said."""
    assert upload.next_retry_delay("30", attempt=5, elapsed=0) == 30.0


def test_without_retry_after_the_delay_doubles_from_the_base():
    assert [upload.next_retry_delay(None, n, 0) for n in (1, 2, 3, 4)] == [0.5, 1.0, 2.0, 4.0]


def test_no_retry_past_the_total_budget():
    assert upload.next_retry_delay("10", 1, elapsed=295) is None
    assert upload.next_retry_delay(None, 1, elapsed=300) is None


# ── The upload retries ───────────────────────────────────────────────────


def test_a_429_is_retried_after_the_servers_retry_after(fake, tmp_path):
    fake.install(
        _Resp(429, {"detail": "Ingest rate limit exceeded"}, {"Retry-After": "7"}),
        _Resp(202, {"status": "accepted", "run_id": "r1", "task_id": "t1"}),
    )
    assert _upload(tmp_path)["task_id"] == "t1"
    assert fake.sleeps == [7.0]
    posts = [call for call in fake.client.calls if call[0] == "POST"]
    assert [body for _method, _url, body in posts] == [b"<testsuite/>", b"<testsuite/>"], (
        "a retry did not send the whole file again"
    )


def test_a_503_without_retry_after_backs_off_from_the_base(fake, tmp_path):
    fake.install(_Resp(503), _Resp(503), _Resp(202, {"task_id": "t1"}))
    _upload(tmp_path)
    assert fake.sleeps == [0.5, 1.0]


TASK = "11111111-1111-4111-8111-111111111111"
RUN = "22222222-2222-4222-8222-222222222222"


def _unconfirmed(**changes):
    headers = {"X-Upload-Task-ID": TASK, "X-Upload-Run-ID": RUN, "Location": f"/api/v1/ingest/uploads/{TASK}"}
    headers.update(changes)
    return _Resp(503, {"detail": "Queue confirmation unavailable; processing may still start"}, headers)


def test_receipt_bearing_503_polls_original_identity_and_never_reposts(fake, tmp_path):
    fake.install(_unconfirmed(Location="https://other.invalid/unrelated"),
                 _Resp(200, {"task_id": TASK, "run_id": RUN, "state": "pending"}),
                 _Resp(200, {"task_id": TASK, "run_id": RUN, "state": "succeeded", "result": {"total": 1}}))
    result = _upload(tmp_path)
    assert (result["task_id"], result["run_id"], result["state"], result["publication_confirmed"]) == (TASK, RUN, "succeeded", True)
    assert [method for method, _, _ in fake.client.calls] == ["POST", "GET", "GET"]
    assert all(url == f"http://tl.test/api/v1/ingest/uploads/{TASK}" for method, url, _ in fake.client.calls if method == "GET")


def test_ambiguous_receipt_with_poll_outage_still_never_reposts(fake, tmp_path):
    fake.install(_unconfirmed(), _Resp(503, headers={"Retry-After": "0"}),
                 _Resp(200, {"task_id": TASK, "run_id": RUN, "state": "succeeded"}))
    assert _upload(tmp_path)["task_id"] == TASK
    assert fake.sleeps == [1.0]
    assert len([call for call in fake.client.calls if call[0] == "POST"]) == 1


@pytest.mark.parametrize("changed", [{"task_id": RUN}, {"run_id": TASK}])
def test_unconfirmed_poll_refuses_a_different_receipt_before_progress(fake, tmp_path, changed):
    fake.install(_unconfirmed(), _Resp(200, {"task_id": TASK, "run_id": RUN, "state": "pending", **changed}))
    with pytest.raises(CLIError, match="Status identity differs"):
        _upload(tmp_path)
    assert [method for method, _, _ in fake.client.calls] == ["POST", "GET"]


def test_incomplete_receipt_cannot_fall_back_to_a_fresh_upload(fake, tmp_path):
    fake.install(_unconfirmed(**{"X-Upload-Run-ID": "invalid"}))
    with pytest.raises(CLIError, match="receipt is incomplete"):
        _upload(tmp_path)
    assert len(fake.client.calls) == 1


def test_shedding_retry_reuses_one_generated_idempotency_key(fake, tmp_path):
    import uuid

    fake.install(_Resp(429), _Resp(503), _Resp(202, {"task_id": "t1"}))
    _upload(tmp_path)
    keys = {post["headers"]["Idempotency-Key"] for post in fake.client.post_fields}
    assert len(keys) == 1
    uuid.UUID(next(iter(keys)))
    assert len({json.dumps(post["data"], sort_keys=True) for post in fake.client.post_fields}) == 1


def test_transport_ambiguity_keeps_explicit_key_without_automatic_repost(fake, tmp_path):
    fake.install(httpx.ReadTimeout("response lost"))
    with pytest.raises(CLIError, match="--idempotency-key source:job-42"):
        asyncio.run(upload._upload_file(path=_report(tmp_path), project="p", build="1", idempotency_key="source:job-42"))
    assert len(fake.client.calls) == 1
    assert fake.client.post_fields[0]["headers"]["Idempotency-Key"] == "source:job-42"


@pytest.mark.parametrize("value", ["", " leading", "newline\n", "a" * 129, "non-ascii-é", "/path"])
def test_idempotency_option_rejects_invalid_keys_before_sending(fake, tmp_path, value):
    fake.install()
    result = runner.invoke(app, ["upload", "file", str(_report(tmp_path)), "-p", "p", "-b", "1", "--idempotency-key", value])
    assert result.exit_code == 2
    assert fake.client.calls == []


def test_jenkins_upload_passes_explicit_build_metadata_and_disables_ai(fake, tmp_path, monkeypatch):
    for name in ("GITHUB_ACTIONS", "GITLAB_CI", "TESTLOOKUP_CI_PROVIDER", "TESTLOOKUP_CI_REPO",
                 "TESTLOOKUP_CI_RUN_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JENKINS_URL", "https://jenkins.example.test/")
    monkeypatch.setenv("GIT_URL", "https://git.example.test/team/checkout.git")
    monkeypatch.setenv("BUILD_URL", "https://jenkins.example.test/job/checkout/42/")
    fake.install(
        _Resp(202, {"task_id": "jenkins-receipt", "run_id": "run-42", "state": "pending"}),
        _Resp(200, {"state": "succeeded", "run_id": "run-42"}),
    )

    result = runner.invoke(app, [
        "upload", "file", str(_report(tmp_path)), "--project", "p", "--build", "42",
        "--commit", "a" * 40, "--environment", "pilot", "--format", "junit",
        "--idempotency-key", "checkout:42", "--wait", "--no-ai", "--no-run-context",
        "--no-commit-range", "--output", "json",
    ])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["run_id"] == "run-42"
    [posted] = fake.client.post_fields
    assert posted["headers"]["Idempotency-Key"] == "checkout:42"
    expected = {
        "ci_provider": "jenkins",
        "ci_repo": "team/checkout",
        "ci_run_url": "https://jenkins.example.test/job/checkout/42/",
        "commit_hash": "a" * 40,
        "environment": "pilot",
        "run_ai": "false",
    }
    assert {key: posted["data"][key] for key in expected} == expected
    assert [call[0] for call in fake.client.calls] == ["POST", "GET"]


def test_ambiguous_timeout_preserves_receipt_in_machine_output(fake, tmp_path):
    fake.install(_unconfirmed(), *[_Resp(200, {"task_id": TASK, "run_id": RUN, "state": "pending"}) for _ in range(4)])
    result = runner.invoke(app, ["upload", "file", str(_report(tmp_path)), "-p", "p", "-b", "1", "--wait", "--wait-timeout", "3", "--no-commit-range", "--no-run-context", "--output", "json"])
    assert result.exit_code == 1
    body = json.loads(result.stdout)
    assert (body["task_id"], body["run_id"], body["state"], body["publication_confirmed"]) == (TASK, RUN, "pending", False)
    assert len([call for call in fake.client.calls if call[0] == "POST"]) == 1
    assert sum(fake.sleeps) <= 3


def test_ambiguous_terminal_failure_is_nonzero_and_keeps_receipt(fake, tmp_path):
    fake.install(_unconfirmed(), _Resp(200, {"task_id": TASK, "run_id": RUN, "state": "failed", "error": {"code": "parse_error", "message": "Invalid report"}}))
    result = runner.invoke(app, ["upload", "file", str(_report(tmp_path)), "-p", "p", "-b", "1", "--no-commit-range", "--no-run-context", "--output", "json"])
    assert result.exit_code == 1
    body = json.loads(result.stdout)
    assert (body["task_id"], body["run_id"], body["state"]) == (TASK, RUN, "failed")
    assert len([call for call in fake.client.calls if call[0] == "POST"]) == 1


def test_directory_pending_receipt_stays_in_json_and_is_counted_once(fake, tmp_path):
    directory = tmp_path / "reports"
    directory.mkdir()
    _report(directory)
    fake.install(_unconfirmed(), *[_Resp(200, {"task_id": TASK, "run_id": RUN, "state": "pending"}) for _ in range(3)])
    result = runner.invoke(app, ["upload", "dir", str(directory), "-p", "p", "-b", "1", "--wait", "--wait-timeout", "3", "--no-commit-range", "--no-run-context", "--output", "json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout) == [{"task_id": TASK, "run_id": RUN, "total_results": 0, "publication_confirmed": False, "state": "pending"}]
    assert "Ingested 0/1 files (1 errors)" in result.stderr
    assert [method for method, _, _ in fake.client.calls].count("POST") == 1
    assert sum(fake.sleeps) == 3


def test_directory_terminal_receipt_failure_stays_in_json_without_second_wait(fake, tmp_path):
    directory = tmp_path / "reports"
    directory.mkdir()
    _report(directory)
    fake.install(_unconfirmed(), _Resp(200, {"task_id": TASK, "run_id": RUN, "state": "failed", "error": {"message": "Invalid report"}}))
    result = runner.invoke(app, ["upload", "dir", str(directory), "-p", "p", "-b", "1", "--wait", "--no-commit-range", "--no-run-context", "--output", "json"])
    assert result.exit_code == 1
    body = json.loads(result.stdout)[0]
    assert (body["task_id"], body["run_id"], body["state"]) == (TASK, RUN, "failed")
    assert "Ingested 0/1 files (1 errors)" in result.stderr
    assert [method for method, _, _ in fake.client.calls] == ["POST", "GET"]


def test_a_client_error_is_not_retried(fake, tmp_path):
    fake.install(_Resp(400, {"detail": "unsupported format"}))
    with pytest.raises(CLIError, match="Validation error.*unsupported format") as error:
        _upload(tmp_path)
    assert error.value.exit_code == EXIT_VALIDATION
    assert fake.sleeps == []


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [
        (400, EXIT_VALIDATION),
        (401, EXIT_AUTH),
        (403, EXIT_PERMISSION),
        (404, EXIT_NOT_FOUND),
        (408, EXIT_TIMEOUT),
        (504, EXIT_TIMEOUT),
    ],
)
def test_upload_http_errors_keep_the_stable_exit_code(fake, tmp_path, status, exit_code):
    fake.install(_Resp(status, {"detail": "refused"}))
    with pytest.raises(CLIError) as error:
        _upload(tmp_path)
    assert error.value.exit_code == exit_code


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [
        (400, EXIT_VALIDATION),
        (401, EXIT_AUTH),
        (403, EXIT_PERMISSION),
        (404, EXIT_NOT_FOUND),
        (408, EXIT_TIMEOUT),
        (504, EXIT_TIMEOUT),
    ],
)
def test_upload_file_command_preserves_http_exit_codes(
    monkeypatch, tmp_path, status, exit_code
):
    monkeypatch.setattr(upload, "resolve_commit_range", lambda **_kw: None)

    async def fail(**_kw):
        raise map_http_error(status, "refused")

    monkeypatch.setattr(upload, "_upload_file", fail)
    result = runner.invoke(
        app, ["upload", "file", str(_report(tmp_path)), "-p", "p", "-b", "1"]
    )
    assert result.exit_code == exit_code, result.output


def test_retries_stop_at_the_total_budget(fake, tmp_path):
    fake.install(*[_Resp(429, {"detail": "spent"}, {"Retry-After": "200"}) for _ in range(3)])
    with pytest.raises(Exception, match="gave up after 2 attempts"):
        _upload(tmp_path)
    assert fake.sleeps == [200.0]


# ── --wait ───────────────────────────────────────────────────────────────


def test_wait_polls_until_the_upload_succeeds(fake):
    fake.install(
        _Resp(200, {"task_id": "t1", "state": "pending"}),
        _Resp(200, {"task_id": "t1", "state": "ingesting"}),
        _Resp(200, {"task_id": "t1", "state": "succeeded", "run_id": "r1"}),
    )
    status = asyncio.run(upload._wait_for_upload("t1"))
    assert status["state"] == "succeeded"
    assert fake.sleeps == [2.0, 2.0]
    assert all(url.endswith("/api/v1/ingest/uploads/t1") for _m, url, _b in fake.client.calls)


def test_wait_returns_a_refusal_with_its_reason(fake):
    fake.install(_Resp(200, {
        "task_id": "t1", "state": "failed",
        "error": {"code": "too_many_results", "message": "Split the report."},
    }))
    assert asyncio.run(upload._wait_for_upload("t1"))["error"]["code"] == "too_many_results"


def test_wait_gives_up_at_its_timeout(fake):
    fake.install(*[_Resp(200, {"task_id": "t1", "state": "parsing"}) for _ in range(10)])
    with pytest.raises(Exception, match="still parsing after 5s"):
        asyncio.run(upload._wait_for_upload("t1", timeout=5))


def test_a_status_not_yet_written_is_waited_for(fake):
    fake.install(
        _Resp(404, {"detail": "Upload task not found or expired"}),
        _Resp(200, {"task_id": "t1", "state": "succeeded"}),
    )
    assert asyncio.run(upload._wait_for_upload("t1"))["state"] == "succeeded"


def test_an_unknown_upload_fails_after_the_grace_period(fake):
    fake.install(*[_Resp(404, {"detail": "Upload task not found or expired"}) for _ in range(40)])
    with pytest.raises(CLIError, match="Not found.*Upload task not found") as error:
        asyncio.run(upload._wait_for_upload("t1"))
    assert error.value.exit_code == EXIT_NOT_FOUND


# ── --wait rides out what a rollout does to a poll (code review of N15) ──
#
# A status poll is a GET that changes nothing, so a 429, a 5xx or a dropped
# connection says nothing about the upload. One 502 from the ingress during a
# rolling deploy failed the CI step although the upload went on to succeed.

_SUCCEEDED = {"task_id": "t1", "state": "succeeded", "run_id": "r1"}


def _dropped(kind=httpx.ConnectError, message="connection reset by peer"):
    return kind(message, request=httpx.Request("GET", "http://tl.test/api/v1/ingest/uploads/t1"))


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_a_transient_answer_while_polling_is_not_yet(fake, code):
    fake.install(_Resp(code, {"detail": "busy"}), _Resp(200, _SUCCEEDED))
    assert asyncio.run(upload._wait_for_upload("t1"))["state"] == "succeeded"
    assert fake.sleeps == [2.0]


def test_a_dropped_connection_while_polling_is_not_yet(fake):
    fake.install(_dropped(), _dropped(httpx.ReadTimeout, "timed out"), _Resp(200, _SUCCEEDED))
    assert asyncio.run(upload._wait_for_upload("t1"))["state"] == "succeeded"
    assert fake.sleeps == [2.0, 2.0]


def test_a_polls_retry_after_is_honoured(fake):
    fake.install(
        _Resp(503, {}, {"Retry-After": "7"}),
        _Resp(429, {}, {"Retry-After": "11"}),
        _Resp(200, _SUCCEEDED),
    )
    asyncio.run(upload._wait_for_upload("t1"))
    assert fake.sleeps == [7.0, 11.0]


def test_retry_after_zero_does_not_poll_in_a_hot_loop(fake):
    """Proxies send ``Retry-After: 0``; honoured exactly, QA counted 22,333
    polls in 1.5 seconds."""
    fake.install(_Resp(503, {}, {"Retry-After": "0"}), _Resp(503, {}, {"Retry-After": "0"}), _Resp(200, _SUCCEEDED))
    assert asyncio.run(upload._wait_for_upload("t1"))["state"] == "succeeded"
    assert fake.sleeps == [upload.WAIT_MIN_RETRY_SECONDS] * 2
    assert upload.WAIT_MIN_RETRY_SECONDS >= 1.0


def test_a_fractional_retry_after_is_floored_too(fake):
    """``Retry-After: 0.01`` is not zero, and polled 100 times a second (QA round 4)."""
    fake.install(_Resp(503, {}, {"Retry-After": "0.01"}), _Resp(200, _SUCCEEDED))
    assert asyncio.run(upload._wait_for_upload("t1"))["state"] == "succeeded"
    assert fake.sleeps == [upload.WAIT_MIN_RETRY_SECONDS]


def test_the_last_poll_comes_at_the_deadline_not_after_it(fake):
    """A Retry-After past the deadline is cut to the deadline."""
    fake.install(_Resp(429, {}, {"Retry-After": "60"}), _Resp(200, _SUCCEEDED))
    assert asyncio.run(upload._wait_for_upload("t1", timeout=10))["state"] == "succeeded"
    assert fake.sleeps == [10.0]


@pytest.mark.parametrize(
    ("code", "exit_code"),
    [
        (400, EXIT_VALIDATION),
        (401, EXIT_AUTH),
        (403, EXIT_PERMISSION),
        (404, EXIT_NOT_FOUND),
        (408, EXIT_TIMEOUT),
        (409, 1),
        (422, EXIT_VALIDATION),
    ],
)
def test_an_answer_that_cannot_change_fails_the_wait_at_once(
    fake, monkeypatch, code, exit_code
):
    if code == 404:
        # Move past the creation grace period so this is a terminal not-found.
        fake.sleeps.append(upload.WAIT_NOT_FOUND_GRACE_SECONDS)
        monkey_clock = iter([0.0, upload.WAIT_NOT_FOUND_GRACE_SECONDS])
        monkeypatch.setattr(upload, "_clock", lambda: next(monkey_clock))
    fake.install(_Resp(code, {"detail": "refused"}))
    with pytest.raises(CLIError) as error:
        asyncio.run(upload._wait_for_upload("t1"))
    assert error.value.exit_code == exit_code


def test_transient_answers_until_the_deadline_fail_with_the_last_one(fake):
    fake.install(*[_Resp(503) for _ in range(10)])
    with pytest.raises(Exception, match="no status for upload t1 after 5s: the last poll got HTTP 503"):
        asyncio.run(upload._wait_for_upload("t1", timeout=5))
    assert sum(fake.sleeps) == 5


def test_a_server_unreachable_until_the_deadline_fails_as_unreachable(fake):
    fake.install(*[_dropped() for _ in range(10)])
    with pytest.raises(Exception, match="Cannot reach the TestLookup server"):
        asyncio.run(upload._wait_for_upload("t1", timeout=5))
    assert sum(fake.sleeps) == 5


def test_upload_file_with_wait_survives_a_rollout(fake, monkeypatch, tmp_path):
    """The exit code a CI step reads, through the real poll loop."""
    monkeypatch.setattr(upload, "resolve_commit_range", lambda **_kw: None)

    async def _accepted(**_kw):
        return {"status": "accepted", "run_id": "r1", "task_id": "t1"}

    monkeypatch.setattr(upload, "_upload_file", _accepted)
    fake.install(
        _Resp(502), _dropped(), _Resp(503, {}, {"Retry-After": "3"}), _Resp(200, _SUCCEEDED)
    )
    res = runner.invoke(
        app, ["upload", "file", str(_report(tmp_path)), "-p", "p", "-b", "1", "--wait"]
    )
    assert res.exit_code == 0, res.output
    assert "Ingested" in res.output
    assert fake.sleeps == [2.0, 2.0, 3.0]


# ── The exit code a CI step reads ───────────────────────────────────────


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.setattr(upload, "resolve_commit_range", lambda **_kw: None)

    async def _accepted(**_kw):
        return {"status": "accepted", "run_id": "r1", "task_id": "t1", "total_results": 0}

    monkeypatch.setattr(upload, "_upload_file", _accepted)
    outcomes: dict[str, dict] = {}

    async def _waited(task_id, profile_name=None, timeout=600.0, deadline=None):
        return outcomes.get(task_id, {"task_id": task_id, "state": "succeeded"})

    monkeypatch.setattr(upload, "_wait_for_upload", _waited)
    return outcomes


_REFUSED = {
    "task_id": "t1", "state": "failed",
    "error": {"code": "too_many_results", "message": "Split the report."},
}


def test_upload_file_with_wait_fails_when_the_report_is_refused(cli, tmp_path):
    cli["t1"] = _REFUSED
    res = runner.invoke(app, ["upload", "file", str(_report(tmp_path)), "-p", "p", "-b", "1", "--wait"])
    assert res.exit_code == 1, res.output
    assert "too_many_results" in res.output


def test_upload_file_with_wait_reports_the_ingest(cli, tmp_path):
    res = runner.invoke(app, ["upload", "file", str(_report(tmp_path)), "-p", "p", "-b", "1", "--wait"])
    assert res.exit_code == 0, res.output
    assert "Ingested" in res.output


def test_upload_file_without_wait_does_not_poll(cli, monkeypatch, tmp_path):
    async def _never(*_a, **_k):
        raise AssertionError("polled without --wait")

    monkeypatch.setattr(upload, "_wait_for_upload", _never)
    res = runner.invoke(app, ["upload", "file", str(_report(tmp_path)), "-p", "p", "-b", "1"])
    assert res.exit_code == 0, res.output


def test_upload_dir_with_wait_fails_when_any_report_is_refused(cli, tmp_path):
    directory = tmp_path / "reports"
    directory.mkdir()
    for index in range(2):
        (directory / f"r{index}.xml").write_text("<testsuite/>", encoding="utf-8")
    cli["t1"] = _REFUSED
    res = runner.invoke(app, ["upload", "dir", str(directory), "-p", "p", "-b", "1", "--wait"])
    assert res.exit_code == 1, res.output
    assert "too_many_results" in res.output


# ── upload dir --wait: one deadline for every file (QA of N15) ───────────


@pytest.fixture
def dir_upload(fake, monkeypatch, tmp_path):
    """`upload dir` over real files: each accepted as task-<stem>, its status served per task."""
    monkeypatch.setattr(upload, "resolve_commit_range", lambda **_kw: None)

    async def _accepted(path, **_kw):
        return {"status": "accepted", "run_id": f"r-{path.stem}", "task_id": f"task-{path.stem}"}

    monkeypatch.setattr(upload, "_upload_file", _accepted)
    states: dict[str, str] = {}

    class _StatusServer:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def get(self, url, **_kwargs):
            task_id = url.rsplit("/", 1)[-1]
            return _Resp(200, {"task_id": task_id, "state": states.get(task_id, "pending")})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: _StatusServer())
    directory = tmp_path / "reports"
    directory.mkdir()

    def _files(count: int) -> Path:
        for index in range(count):
            (directory / f"r{index}.xml").write_text("<testsuite/>", encoding="utf-8")
        return directory

    return SimpleNamespace(states=states, files=_files, sleeps=fake.sleeps)


def _wait_dir(directory: Path):
    return runner.invoke(
        app,
        ["upload", "dir", str(directory), "-p", "p", "-b", "1", "--wait", "--wait-timeout", "30"],
    )


def test_upload_dir_waits_once_for_every_file_not_once_per_file(dir_upload):
    """QA: with the workers down, 20 files waited 20 x 600 s = 3 h 20 min."""
    res = _wait_dir(dir_upload.files(4))
    assert res.exit_code == 1, res.output
    assert sum(dir_upload.sleeps) <= 30, (
        f"waited {sum(dir_upload.sleeps):.0f}s in all for a 30s --wait-timeout"
    )
    for name in ("r0.xml", "r1.xml", "r2.xml", "r3.xml"):
        assert f"Not finished: {name}" in res.output, res.output
    assert "Ingested 0/4 files (4 errors)" in res.output


def test_upload_dir_names_only_the_files_that_did_not_finish(dir_upload):
    """A file reached after the deadline is still checked once, so one that
    finished meanwhile is not reported as unfinished."""
    dir_upload.states.update({"task-r1": "succeeded", "task-r2": "succeeded"})
    res = _wait_dir(dir_upload.files(3))
    assert res.exit_code == 1, res.output
    assert "Not finished: r0.xml" in res.output
    assert "Not finished: r1.xml" not in res.output
    assert "Not finished: r2.xml" not in res.output
    assert "Ingested 2/3 files (1 errors)" in res.output
    assert sum(dir_upload.sleeps) <= 30


def test_upload_dir_within_the_deadline_succeeds(dir_upload):
    dir_upload.states.update({f"task-r{i}": "succeeded" for i in range(3)})
    res = _wait_dir(dir_upload.files(3))
    assert res.exit_code == 0, res.output
    assert dir_upload.sleeps == []
