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
