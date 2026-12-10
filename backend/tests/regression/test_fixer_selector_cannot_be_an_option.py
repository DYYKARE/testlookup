"""The uploaded test name cannot become an option of the Fixer's test command.

``pytest -x {test_selector}`` with a test named ``--version`` ran
``pytest -x --version``: exit 0, no test executed, and the fix counted as validated.
"""
from __future__ import annotations

import pytest

from app.agents.fixer.runners import UnsafeTestSelectorError, build_command_tokens


@pytest.mark.parametrize("selector", ["--version", "-x", "--collect-only", " --co", "-p no:cacheprovider", "--rootdir=/"])
@pytest.mark.parametrize("template", ["pytest -x {test_selector}", "pytest -x", "npx jest {test_selector}"])
def test_a_selector_that_reads_as_an_option_is_refused(template: str, selector: str) -> None:
    with pytest.raises(UnsafeTestSelectorError):
        build_command_tokens(template, selector)


@pytest.mark.parametrize("selector", ["", "   ", "tests/a.py\x00--version"])
def test_an_empty_selector_or_one_with_a_nul_is_refused(selector: str) -> None:
    with pytest.raises(UnsafeTestSelectorError):
        build_command_tokens("pytest -x {test_selector}", selector)


def test_an_ordinary_selector_is_one_argument() -> None:
    assert build_command_tokens("pytest -x {test_selector}", "tests/test_a.py::test_b[x-1]") == [
        "pytest", "-x", "tests/test_a.py::test_b[x-1]",
    ]
    assert build_command_tokens("pytest -x", "tests/test_a.py") == ["pytest", "-x", "tests/test_a.py"]
    assert build_command_tokens("pytest {test_selector}", "a; rm -rf / #") == ["pytest", "a; rm -rf / #"]


def test_a_dash_the_operator_wrote_in_the_template_is_kept() -> None:
    assert build_command_tokens("mvn -q test -Dtest={test_selector}", "CheckoutTest#pays") == [
        "mvn", "-q", "test", "-Dtest=CheckoutTest#pays",
    ]
    assert build_command_tokens("pytest -k {test_selector}", "checkout and not slow") == [
        "pytest", "-k", "checkout and not slow",
    ]


def test_the_refusal_is_a_value_error_the_runner_reports_as_an_error() -> None:
    assert issubclass(UnsafeTestSelectorError, ValueError)


# ── the same name in the pull request the Fixer opens ───────────────────────


def test_a_test_name_cannot_mention_link_or_break_out_in_pull_request_text() -> None:
    from types import SimpleNamespace

    from app.agents.fixer.pipeline import _pr_body, plain_test_label

    hostile = "test_pay` @acme/owners fixes #1\n## Approved by @maintainer"
    label = plain_test_label(hostile)
    assert "\n" not in label and "`" not in label
    assert "@acme" not in label and "#1" not in label
    assert "acme/owners" in label and "maintainer" in label

    candidate = SimpleNamespace(test_name=hostile, test_fingerprint="fp")
    body = _pr_body(candidate, {"reruns": 3, "passed": 3}, "", "https://tl.example.test/l", runner_type="docker")
    test_line = next(line for line in body.splitlines() if line.startswith("**Test:**"))
    assert test_line.count("`") == 2 and "@acme" not in body and "## Approved" not in body.splitlines()


def test_an_ordinary_test_name_reads_the_same() -> None:
    from app.agents.fixer.pipeline import plain_test_label

    assert plain_test_label("tests/test_pay.py::test_refund[eur-1]") == "tests/test_pay.py::test_refund[eur-1]"
    assert plain_test_label("") == "(unnamed test)"
    assert len(plain_test_label("x" * 500)) == 200


def test_the_commit_message_and_title_use_the_label() -> None:
    import inspect

    from app.agents.fixer import pipeline

    source = inspect.getsource(pipeline)
    assert "stabilise {candidate.test_name" not in source
    assert "flaky test {candidate.test_name" not in source
    assert source.count("plain_test_label(candidate.test_name") == 3
