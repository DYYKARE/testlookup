"""Public GitHub is recognised by the API base's hostname, not a substring.

Commit links once asked ``"api.github.com" in base``, so a configured base
such as ``https://evil.example/api.github.com`` or
``https://api.github.com.evil.example`` was taken for public GitHub (CodeQL
py/incomplete-url-substring-sanitization, after the OSS release, 2026-10-12).
They now go through ``github_urls.github_html_root``.

That hostname check then read a base typed without a scheme (``api.github.com``)
as an Enterprise host, where the substring check had linked github.com: commit
links became ``api.github.com/owner/repo/commit/<sha>`` (2026-10-12).
"""
from __future__ import annotations

import pytest

from app.services.commit_attribution_service import _commit_html_url
from app.services.github_urls import PUBLIC_GITHUB, github_html_root


@pytest.mark.parametrize(
    "api_base",
    [None, "", "https://api.github.com", "https://api.github.com/", "HTTPS://API.GITHUB.COM"],
)
def test_the_public_api_is_github_dot_com(api_base):
    assert github_html_root(api_base) == PUBLIC_GITHUB


@pytest.mark.parametrize(
    ("api_base", "root"),
    [
        ("https://ghe.corp/api/v3", "https://ghe.corp"),
        ("https://ghe.corp/api", "https://ghe.corp"),
        ("https://ghe.corp/api/v3/", "https://ghe.corp"),
        # The substring check took these for public GitHub.
        ("https://evil.example/api.github.com", "https://evil.example/api.github.com"),
        ("https://api.github.com.evil.example", "https://api.github.com.evil.example"),
        ("https://api.github.com.evil.example/api/v3", "https://api.github.com.evil.example"),
    ],
)
def test_any_other_host_is_its_own_root(api_base, root):
    assert github_html_root(api_base) == root


def test_commit_links_follow_the_rule():
    sha = "a" * 40
    assert _commit_html_url("acme/webapp", "https://api.github.com", sha) == f"https://github.com/acme/webapp/commit/{sha}"
    assert (
        _commit_html_url("acme/webapp", "https://evil.example/api.github.com", sha)
        == f"https://evil.example/api.github.com/acme/webapp/commit/{sha}"
    )


@pytest.mark.parametrize(
    "api_base",
    ["api.github.com", "api.github.com/", "API.GitHub.com", "api.github.com:443", " api.github.com "],
)
def test_a_scheme_less_public_api_is_still_github_dot_com(api_base):
    assert github_html_root(api_base) == PUBLIC_GITHUB


@pytest.mark.parametrize(
    ("api_base", "root"),
    [
        ("ghe.corp/api/v3", "ghe.corp"),
        ("api.github.com.evil.example", "api.github.com.evil.example"),
        ("evil.example/api.github.com", "evil.example/api.github.com"),
        ("api.github.com@evil.example", "api.github.com@evil.example"),
    ],
)
def test_any_other_scheme_less_base_is_left_as_typed(api_base, root):
    assert github_html_root(api_base) == root


def test_a_scheme_less_public_api_links_commits_to_github_dot_com():
    sha = "b" * 40
    assert _commit_html_url("acme/webapp", "api.github.com", sha) == f"https://github.com/acme/webapp/commit/{sha}"
