"""Defensive pins for Fixer repository acquisition.

Network repositories are downloaded as GitHub archives through the existing
GitHub-scoped, connection-pinned HTTP transport. Git remains available only
for local fixtures and has every network protocol disabled.
"""
from __future__ import annotations

import asyncio
import io
import os
import stat
import tarfile
from pathlib import Path

import httpx
import pytest

pytest.importorskip("sqlalchemy")

from app.agents.fixer import runners  # noqa: E402
from app.agents.fixer.state import FixCandidate  # noqa: E402
from app.agents.fixer.workflow import _build_spec, _repository_archive_url  # noqa: E402
from app.services.url_safety import IntegrationScope  # noqa: E402


def _archive_members(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for member, content in entries:
            if content is None:
                archive.addfile(member)
            else:
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def _archive(entries: dict[str, bytes]) -> bytes:
    return _archive_members([
        (tarfile.TarInfo(name), content) for name, content in entries.items()
    ])


def _symlink(name: str, target: str) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.type = tarfile.SYMTYPE
    member.linkname = target
    return member


def test_enterprise_archive_keeps_the_configured_api_origin():
    assert _repository_archive_url(
        "https://ghe.corp.example/api/v3", "acme", "web app",
    ) == "https://ghe.corp.example/api/v3/repos/acme/web%20app/tarball"


def test_validation_spec_uses_archive_instead_of_remote_git():
    candidate = FixCandidate(
        test_fingerprint="fingerprint", test_name="tests/test_app.py::test_ok",
        suite_name="suite", flip_rate=0.5, flip_window_size=10,
    )
    archive_url = "https://ghe.corp.example/api/v3/repos/acme/app/tarball"
    spec = _build_spec(
        candidate,
        "--- a/tests/test_app.py\n+++ b/tests/test_app.py\n",
        {"runner_image": "python:3.14-slim"},
        3,
        {
            "repository_archive_url": archive_url,
            "default_branch": "release/2026",
            "pat": "secret-pat",
        },
    )

    assert spec.repository_archive_url == archive_url
    assert spec.repo_url == ""
    assert spec.ref == "release/2026"
    assert spec.clone_token == "secret-pat"


def test_archive_redirects_reuse_github_scope_without_forwarding_pat(monkeypatch, tmp_path):
    test_source = b"def test_ok():\n    assert True\n"
    body = _archive({"repo-deadbeef/tests/test_ok.py": test_source})
    requests: list[httpx.Request] = []
    scopes: list[IntegrationScope] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "ghe.corp.example":
            return httpx.Response(
                302, headers={"Location": "https://objects.example/repository.tar.gz"},
            )
        return httpx.Response(200, content=body)

    def client_factory(*, scope, timeout):
        scopes.append(scope)
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False, timeout=timeout,
        )

    monkeypatch.setattr(runners, "create_integration_http_client", client_factory)
    archive_path = tmp_path / "repository.tar"
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    asyncio.run(runners._download_repository_archive(
        "https://ghe.corp.example/api/v3/repos/acme/app/tarball",
        "release/2026", "secret-pat", str(archive_path),
    ))
    runners._extract_repository_archive(str(archive_path), str(workspace))

    assert scopes == [IntegrationScope.GITHUB]
    assert [request.url.host for request in requests] == [
        "ghe.corp.example", "objects.example",
    ]
    assert str(requests[0].url).endswith("/release%2F2026")
    assert requests[0].headers["Authorization"] == "Bearer secret-pat"
    assert "Authorization" not in requests[1].headers
    assert (workspace / "tests" / "test_ok.py").read_bytes() == test_source


def test_archive_redirect_refuses_https_downgrade(monkeypatch, tmp_path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302, headers={"Location": "http://objects.example/repository.tar.gz"},
        )

    def client_factory(*, scope, timeout):
        assert scope == IntegrationScope.GITHUB
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False, timeout=timeout,
        )

    monkeypatch.setattr(runners, "create_integration_http_client", client_factory)
    with pytest.raises(RuntimeError, match="HTTPS downgrade"):
        asyncio.run(runners._download_repository_archive(
            "https://ghe.corp.example/api/v3/repos/acme/app/tarball",
            "main", "secret-pat", str(tmp_path / "repository.tar"),
        ))

    assert len(requests) == 1
    assert requests[0].headers["Authorization"] == "Bearer secret-pat"


def test_archive_authorization_is_never_sent_over_http(monkeypatch, tmp_path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=_archive({"repo/file.py": b"safe"}))

    def client_factory(*, scope, timeout):
        assert scope == IntegrationScope.GITHUB
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False, timeout=timeout,
        )

    monkeypatch.setattr(runners, "create_integration_http_client", client_factory)
    asyncio.run(runners._download_repository_archive(
        "http://ghe.corp.example/api/v3/repos/acme/app/tarball",
        "main", "secret-pat", str(tmp_path / "repository.tar"),
    ))

    assert len(requests) == 1
    assert "Authorization" not in requests[0].headers


def test_archive_download_has_one_total_deadline(monkeypatch, tmp_path):
    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(1)
            yield b"late"

        async def aclose(self):
            pass

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=SlowBody())

    def client_factory(*, scope, timeout):
        assert scope == IntegrationScope.GITHUB
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False, timeout=timeout,
        )

    monkeypatch.setattr(runners, "create_integration_http_client", client_factory)
    monkeypatch.setattr(runners, "_MAX_ARCHIVE_DOWNLOAD_SECONDS", 0.001)
    with pytest.raises(RuntimeError, match="download time limit"):
        asyncio.run(runners._download_repository_archive(
            "https://ghe.corp.example/api/v3/repos/acme/app/tarball",
            "main", "secret-pat", str(tmp_path / "repository.tar"),
        ))


@pytest.mark.parametrize(
    "repo_url",
    [
        "https://rebind.example/acme/app.git",
        "ssh://git@rebind.example/acme/app.git",
        "git@rebind.example:acme/app.git",
        "file:///tmp/repository",
        "//rebind.example/acme/app.git",
    ],
)
def test_remote_git_sources_fail_before_subprocess(repo_url):
    with pytest.raises(ValueError, match="remote repository URLs"):
        runners.build_clone_argv(repo_url, "main", "/workspace", "secret-pat")


def test_local_git_source_disables_network_protocols():
    argv = runners.build_clone_argv("/fixtures/repository", "main", "/workspace", "secret-pat")
    assert argv[0] == "git" and "clone" in argv
    assert "protocol.allow=never" in argv
    assert "protocol.https.allow=never" in argv
    assert "protocol.ssh.allow=never" in argv
    assert "protocol.file.allow=always" in argv
    assert not any("secret-pat" in argument for argument in argv)


def test_archive_extraction_rejects_paths_outside_workspace(tmp_path):
    archive_path = tmp_path / "repository.tar"
    archive_path.write_bytes(_archive({"repo/../../outside.py": b"owned"}))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(RuntimeError, match="ambiguous path"):
        runners._extract_repository_archive(str(archive_path), str(workspace))
    assert not (tmp_path / "outside.py").exists()


def test_archive_rejects_link_escape_after_stripping_outer_root(tmp_path):
    archive_path = tmp_path / "repository.tar"
    archive_path.write_bytes(_archive_members([
        (_symlink("repo/nested/link", "../../outside.py"), None),
    ]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(RuntimeError, match="link escaped"):
        runners._extract_repository_archive(str(archive_path), str(workspace))
    assert not (tmp_path / "outside.py").exists()


def test_archive_preserves_symlink_that_stays_inside_final_root(tmp_path):
    archive_path = tmp_path / "repository.tar"
    archive_path.write_bytes(_archive_members([
        (tarfile.TarInfo("repo/target.py"), b"safe"),
        (_symlink("repo/nested/link.py", "../target.py"), None),
    ]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    runners._extract_repository_archive(str(archive_path), str(workspace))

    assert (workspace / "nested" / "link.py").is_symlink()
    assert (workspace / "nested" / "link.py").read_bytes() == b"safe"


def test_archive_rejects_oversized_decoded_metadata(monkeypatch, tmp_path):
    member = tarfile.TarInfo("repo/test.py")
    member.pax_headers = {"comment": "x" * 8_192}
    archive_path = tmp_path / "repository.tar.gz"
    archive_path.write_bytes(_archive_members([(member, b"safe")]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(runners, "_MAX_ARCHIVE_DECOMPRESSED_BYTES", 1_024)

    with pytest.raises(RuntimeError, match="decompressed size limit"):
        runners._extract_repository_archive(str(archive_path), str(workspace))

    assert list(workspace.iterdir()) == []


def test_archive_reader_caps_each_decoded_read():
    class RecordingStream(io.BytesIO):
        def __init__(self, value: bytes) -> None:
            super().__init__(value)
            self.read_sizes: list[int] = []

        def read(self, size: int = -1) -> bytes:
            self.read_sizes.append(size)
            return super().read(size)

    decoded = RecordingStream(b"x" * 2_048)
    bounded = runners._BoundedArchiveReader(decoded, 1_024)

    with pytest.raises(RuntimeError, match="decompressed size limit"):
        bounded.read(1_000_000)

    assert decoded.read_sizes == [1_025]


def test_archive_decompressed_limit_allows_normal_github_tarball(monkeypatch, tmp_path):
    archive_path = tmp_path / "repository.tar.gz"
    archive_path.write_bytes(_archive({"repo/test.py": b"safe"}))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(runners, "_MAX_ARCHIVE_DECOMPRESSED_BYTES", 16 * 1_024)

    runners._extract_repository_archive(str(archive_path), str(workspace))

    assert (workspace / "test.py").read_bytes() == b"safe"


@pytest.mark.parametrize("metadata_path", ["repo/.git/config", "repo/src/.GIT/config"])
def test_archive_rejects_embedded_git_metadata(tmp_path, metadata_path):
    archive_path = tmp_path / "repository.tar"
    archive_path.write_bytes(_archive({metadata_path: b"[core]\n"}))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(RuntimeError, match="Git metadata"):
        runners._extract_repository_archive(str(archive_path), str(workspace))


def test_archive_rejects_hardlink_metadata(tmp_path):
    hardlink = tarfile.TarInfo("repo/copy.py")
    hardlink.type = tarfile.LNKTYPE
    hardlink.linkname = "repo/target.py"
    archive_path = tmp_path / "repository.tar"
    archive_path.write_bytes(_archive_members([
        (tarfile.TarInfo("repo/target.py"), b"safe"),
        (hardlink, None),
    ]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(RuntimeError, match="unsupported entry type"):
        runners._extract_repository_archive(str(archive_path), str(workspace))


def test_archive_rejects_duplicate_final_paths(tmp_path):
    archive_path = tmp_path / "repository.tar"
    archive_path.write_bytes(_archive_members([
        (tarfile.TarInfo("repo/file.py"), b"first"),
        (tarfile.TarInfo("repo/file.py"), b"second"),
    ]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(RuntimeError, match="duplicate path"):
        runners._extract_repository_archive(str(archive_path), str(workspace))


def test_patch_staging_and_git_configuration_are_isolated(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/repository/supplied/config")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.https://evil.example.insteadOf")

    env = runners._isolated_git_environment(str(control), str(workspace))
    with runners._staged_candidate_patch("diff --git a/a b/a\n", str(control)) as raw_path:
        patch_path = Path(raw_path)
        assert patch_path.parent == control
        assert os.path.commonpath((workspace, patch_path)) != str(workspace)
        assert stat.S_IMODE(patch_path.stat().st_mode) == 0o600
    assert not patch_path.exists()

    assert env["HOME"] == str(control)
    assert env["XDG_CONFIG_HOME"] == str(control)
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_CONFIG_COUNT"] == "0"
    assert env["GIT_ALLOW_PROTOCOL"] == "file"
    assert "GIT_CONFIG_SYSTEM" not in env
    assert "GIT_CONFIG_KEY_0" not in env
