"""ValidationRunner implementations for the Fixer.

A ``ValidationRunner`` reruns a single test M times against a candidate patch
and returns ``validated`` (ALL reruns passed), ``failed`` (the fix did not
validate), or ``error`` (infra trouble — the fix's merit is unknown). The
Fixer opens a PR ONLY on ``validated`` in suggest mode; ``failed`` and
``error`` NEVER surface a fix.

Runners (behind the common interface):

* :class:`NoRunner` — the ``type:"none"`` default. Always ``error`` "no
  runner configured". The Fixer can then only run shadow diagnostics.
* :class:`DockerEphemeralRunner` — the flagship. Ephemeral container on the
  worker: acquire a ref through the connection-pinned GitHub archive API,
  apply the patch, run the command M times, destroy the workspace. CPU/mem/timeout
  limits, ``--network=none`` by default, non-root user, no secret/DB mounts.
  Built via the ``docker`` CLI with a strict argv LIST — NEVER ``shell=True``
  and NEVER f-string-interpolating an untrusted test name/patch into a shell
  string. This is security-critical (see :func:`build_command_tokens`).
* :class:`WorkflowDispatchRunner` — GitHub ``workflow_dispatch`` + poll the
  run conclusion, reusing the GitHub integration's PAT/SSRF/error patterns.
  BASELINE ONLY: the dispatched workflow runs the default branch and is not
  given the patch, so every result carries ``patch_applied=False`` and the
  Fixer never opens a pull request from it.
* :class:`FakeRunner` — deterministic in-memory runner for tests.

NOTE (quality gate ``agents.base-agent-subclass``): this module is listed in
``_SUPPORT_AGENT_FILES`` — the runners are sandbox executors, not LangGraph
pipeline agents, so they intentionally do not subclass ``BaseAgent``.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import os
import posixpath
import re
import shlex
import shutil
import tarfile
import tempfile
import time
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from io import RawIOBase
from pathlib import PurePosixPath
from typing import Any, Iterator, Optional, Protocol, Sequence
from urllib.parse import quote, urljoin, urlsplit

import httpx
import structlog

from app.agents.fixer.state import (
    RESULT_ERROR,
    RESULT_FAILED,
    RESULT_VALIDATED,
    RunAttempt,
    ValidationResult,
    ValidationSpec,
    is_valid_runner_image,
)
from app.core.http_client import create_integration_http_client
from app.services.url_safety import IntegrationScope

logger = structlog.get_logger("agents.fixer.runners")

# Placeholder the policy's command_template uses for the (untrusted) test
# selector. Substituted as a SINGLE argv element — never concatenated into a
# shell string.
_SELECTOR_PLACEHOLDER = "{test_selector}"

# A ref that looks like a commit SHA (abbrev or full) — needs an explicit
# fetch under --depth 1 because shallow clones don't carry arbitrary SHAs.
_SHA_LIKE_RE = re.compile(r"^[0-9a-f]{7,40}$")

# Env var names that may be forwarded into the sandbox (guards against a
# poisoned allowlist entry like ``-e`` smuggling extra docker flags).
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_ARCHIVE_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_ARCHIVE_REDIRECTS = 5
_MAX_ARCHIVE_DOWNLOAD_SECONDS = 120.0
_MAX_ARCHIVE_DOWNLOAD_BYTES = 256 * 1024 * 1024
_MAX_ARCHIVE_DECOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
_MAX_ARCHIVE_ENTRIES = 100_000
_MAX_ARCHIVE_UNPACKED_BYTES = 1024 * 1024 * 1024

_LOCAL_ONLY_GIT_OPTIONS = (
    "-c", "protocol.allow=never",
    "-c", "protocol.http.allow=never",
    "-c", "protocol.https.allow=never",
    "-c", "protocol.ssh.allow=never",
    "-c", "protocol.git.allow=never",
    "-c", "protocol.ext.allow=never",
    "-c", "protocol.file.allow=always",
)


def redact_secrets(text: str, *secrets: Optional[str]) -> str:
    """Replace every known secret value in ``text`` with ``***``. Used on any
    captured output that can leave the runner (stored reasons are API-readable
    via the fix-attempts endpoints)."""
    out = text or ""
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out


class ValidationRunner(ABC):
    """Interface: rerun a test against a patch and report validated/failed/error."""

    type: str = "abstract"

    @abstractmethod
    async def run_validation(self, spec: ValidationSpec) -> ValidationResult:
        ...


# ── argv builders (pure, security-critical, unit-tested) ─────────────────────


def build_command_tokens(command_template: str, test_selector: str) -> list[str]:
    """Tokenize the policy command template and substitute the UNTRUSTED test
    selector as a single argv element.

    Security: ``command_template`` is split with ``shlex`` into tokens; the
    ``{test_selector}`` placeholder is replaced token-locally with the raw
    selector value. Because the result is an argv LIST fed to
    ``execve``-style ``create_subprocess_exec`` / ``docker run`` (no shell,
    no word-splitting), a selector like ``foo; rm -rf / #`` stays one inert
    argument and cannot inject a command. NEVER build a shell string from
    these values.
    """
    tokens = shlex.split(command_template)
    out: list[str] = []
    for tok in tokens:
        if _SELECTOR_PLACEHOLDER in tok:
            out.append(_selector_argument(tok.replace(_SELECTOR_PLACEHOLDER, test_selector), tok))
        else:
            out.append(tok)
    if _SELECTOR_PLACEHOLDER not in command_template:
        # Template didn't reference the selector — append it as one trailing
        # argument so the command still targets the specific test.
        out.append(_selector_argument(test_selector, _SELECTOR_PLACEHOLDER))
    return out


class UnsafeTestSelectorError(ValueError):
    """The test selector would be read by the test runner as an option."""


def _selector_argument(argument: str, template_token: str) -> str:
    """``argument`` (a template token with the selector filled in), or a refusal.

    The selector is the uploaded test's name. It cannot inject a command, but
    as an argument of its own it can be an OPTION: a test named ``--version``
    made ``pytest -x {test_selector}`` print a version and exit 0, which
    counted as a validated fix. Refused when the selector is what makes the
    argument start with ``-``, or when it is empty or carries a NUL; a template
    that writes the dash itself (``-Dtest={test_selector}``) is the operator's.
    """
    if not argument.strip() or "\x00" in argument:
        raise UnsafeTestSelectorError("the test selector is empty or contains a NUL character")
    if argument.lstrip().startswith("-") and not template_token.lstrip().startswith("-"):
        raise UnsafeTestSelectorError(
            "the test selector starts with '-' and would be read as an option of the test command"
        )
    return argument


def build_clone_argv(repo_url: str, ref: str, workspace: str, token: Optional[str]) -> list[str]:
    """Argv for a local-only shallow clone used by fixture repositories.

    Network repository acquisition belongs to the scoped archive transport,
    never Git. Reject URL, UNC and scp-like forms, then disable every Git
    protocol except ``file`` so config-based URL rewrites cannot reopen a
    network path. ``token`` remains in the signature for caller compatibility
    but is deliberately never placed in argv.
    """
    value = str(repo_url or "")
    parsed = urlsplit(value)
    if (
        not value
        or parsed.scheme
        or parsed.netloc
        or value.startswith(("//", "\\\\"))
        or re.match(r"^[^/\\]+:", value)
    ):
        raise ValueError("remote repository URLs are not allowed for local Git acquisition")
    # ``--`` guards against a repo_url that begins with a dash.
    return _local_git_argv(
        "clone", "--depth", "1", "--no-single-branch", "--", value, workspace,
    )


def _local_git_argv(*args: str) -> list[str]:
    """Run a Git helper with network protocols disabled."""
    return ["git", *_LOCAL_ONLY_GIT_OPTIONS, *args]


def _isolated_git_environment(control_dir: str, workspace: str) -> dict[str, str]:
    """Build an environment that cannot inherit host or repository Git config."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("GIT_")
    }
    env.update({
        "HOME": control_dir,
        "XDG_CONFIG_HOME": control_dir,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CEILING_DIRECTORIES": os.path.realpath(workspace),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_ALLOW_PROTOCOL": "file",
    })
    return env


@contextmanager
def _staged_candidate_patch(patch: str, control_dir: str) -> Iterator[str]:
    """Stage a 0600 patch outside repository-controlled files, then remove it."""
    patch_fd, patch_path = tempfile.mkstemp(
        prefix="candidate-", suffix=".patch", dir=control_dir,
    )
    try:
        with os.fdopen(patch_fd, "w", encoding="utf-8") as patch_file:
            patch_file.write(patch)
        yield patch_path
    finally:
        with suppress(FileNotFoundError):
            os.remove(patch_path)


def _http_origin(url: str) -> tuple[str, str, int]:
    """Return a normalized HTTP origin or reject a non-HTTP archive target."""
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("repository archive target must be an HTTP(S) origin without userinfo")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("repository archive target has an invalid port") from exc
    return parsed.scheme, parsed.hostname.lower(), port


class _ArchiveSource(Protocol):
    def read(self, size: int, /) -> bytes:
        raise NotImplementedError


class _BoundedArchiveReader(RawIOBase):
    """Expose at most ``limit`` decoded bytes to the tar parser.

    The extra byte requested at the boundary distinguishes an exact-size
    stream from an oversized one without allowing an unbounded source read.
    """

    def __init__(self, source: _ArchiveSource, limit: int) -> None:
        super().__init__()
        if limit < 0:
            raise ValueError("repository archive decompressed limit must be non-negative")
        self._source = source
        self._remaining = limit

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> bytes:
        permitted = self._remaining + 1
        read_size = permitted if size is None or size < 0 else min(size, permitted)
        chunk = self._source.read(read_size)
        if len(chunk) > self._remaining:
            raise RuntimeError(
                "repository archive exceeded its decompressed size limit"
            )
        self._remaining -= len(chunk)
        return chunk


async def _download_repository_archive(
    archive_url: str,
    ref: str,
    token: Optional[str],
    destination: str,
) -> None:
    """Download one repository tarball through GitHub-scoped pinned sockets.

    Redirects are followed explicitly so every hop uses the same scoped
    transport. The credential is retained only for HTTPS requests to the
    configured origin; cross-origin archive links must be self-authorizing.
    An outer deadline bounds the complete redirect and body-download sequence.
    """
    initial_url = f"{archive_url.rstrip('/')}/{quote(ref or 'main', safe='')}"
    credential_origin = _http_origin(initial_url)
    current_url = initial_url
    base_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "TestLookup/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    try:
        async with asyncio.timeout(_MAX_ARCHIVE_DOWNLOAD_SECONDS):
            async with create_integration_http_client(
                scope=IntegrationScope.GITHUB,
                timeout=httpx.Timeout(_MAX_ARCHIVE_DOWNLOAD_SECONDS, connect=10.0),
            ) as client:
                for redirect_count in range(_MAX_ARCHIVE_REDIRECTS + 1):
                    current_origin = _http_origin(current_url)
                    headers = dict(base_headers)
                    if (
                        token
                        and current_origin == credential_origin
                        and current_origin[0] == "https"
                    ):
                        headers["Authorization"] = f"Bearer {token}"

                    async with client.stream(
                        "GET", current_url, headers=headers, follow_redirects=False,
                    ) as response:
                        if response.status_code in _ARCHIVE_REDIRECT_STATUSES:
                            location = response.headers.get("location")
                            if not location:
                                raise RuntimeError(
                                    "repository archive redirect omitted its location"
                                )
                            if redirect_count >= _MAX_ARCHIVE_REDIRECTS:
                                raise RuntimeError(
                                    "repository archive exceeded its redirect limit"
                                )
                            next_url = urljoin(str(response.url), location)
                            next_origin = _http_origin(next_url)
                            if (
                                current_origin[0] == "https"
                                and next_origin[0] != "https"
                            ):
                                raise RuntimeError(
                                    "repository archive refused an HTTPS downgrade"
                                )
                            current_url = next_url
                            continue
                        if response.status_code != 200:
                            raise RuntimeError(
                                f"repository archive HTTP {response.status_code}"
                            )

                        declared = response.headers.get("content-length")
                        if declared:
                            try:
                                declared_bytes = int(declared)
                            except ValueError as exc:
                                raise RuntimeError(
                                    "repository archive had an invalid content length"
                                ) from exc
                            if not 0 <= declared_bytes <= _MAX_ARCHIVE_DOWNLOAD_BYTES:
                                raise RuntimeError(
                                    "repository archive exceeded its download limit"
                                )

                        downloaded = 0
                        with open(destination, "wb") as archive_file:
                            async for chunk in response.aiter_bytes():
                                downloaded += len(chunk)
                                if downloaded > _MAX_ARCHIVE_DOWNLOAD_BYTES:
                                    raise RuntimeError(
                                        "repository archive exceeded its download limit"
                                    )
                                archive_file.write(chunk)
                        return
    except TimeoutError as exc:
        raise RuntimeError(
            "repository archive exceeded its download time limit"
        ) from exc

    raise RuntimeError("repository archive could not be downloaded")


def _archive_path_parts(member: tarfile.TarInfo) -> tuple[str, ...]:
    """Return one unambiguous POSIX member path without normalizing input."""
    name = member.name
    if not name or "\x00" in name or "\\" in name:
        raise RuntimeError("repository archive contained an invalid path")
    if name.endswith("/"):
        if not member.isdir() or name.endswith("//"):
            raise RuntimeError("repository archive contained an ambiguous path")
        name = name[:-1]
    if not name or name.startswith("/") or posixpath.normpath(name) != name:
        raise RuntimeError("repository archive contained an ambiguous path")
    parts = PurePosixPath(name).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise RuntimeError("repository archive contained an invalid path")
    return parts


def _path_within_repository(repository_root: str, parts: tuple[str, ...]) -> str:
    """Resolve a stripped archive path and require it to stay in the final root."""
    root = os.path.abspath(repository_root)
    target = os.path.abspath(os.path.join(root, *parts))
    try:
        contained = os.path.commonpath((root, target)) == root
    except ValueError:
        contained = False
    if not contained:
        raise RuntimeError("repository archive path escaped the repository root")
    return target


def _validate_archive_symlink(
    member: tarfile.TarInfo,
    relative_parts: tuple[str, ...],
    repository_root: str,
) -> None:
    """Validate a symlink as it will resolve after the outer root is stripped."""
    linkname = member.linkname
    if (
        not linkname
        or "\x00" in linkname
        or "\\" in linkname
        or linkname.startswith("/")
        or posixpath.normpath(linkname) != linkname
    ):
        raise RuntimeError("repository archive contained an unsafe link")
    relative_parent = (
        posixpath.join(*relative_parts[:-1]) if len(relative_parts) > 1 else "."
    )
    resolved = posixpath.normpath(posixpath.join(relative_parent, linkname))
    if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
        raise RuntimeError("repository archive link escaped the repository root")
    resolved_parts = () if resolved == "." else PurePosixPath(resolved).parts
    if any(part.casefold() == ".git" for part in resolved_parts):
        raise RuntimeError("repository archive link targeted Git metadata")
    _path_within_repository(repository_root, resolved_parts)


def _validate_materialized_repository(repository_root: str) -> None:
    """Recheck extracted links and Git metadata at the final filesystem boundary."""
    root = os.path.realpath(repository_root)
    for current, directories, files in os.walk(root, followlinks=False):
        for name in [*directories, *files]:
            if name.casefold() == ".git":
                raise RuntimeError("repository archive contained embedded Git metadata")
            path = os.path.join(current, name)
            if not os.path.islink(path):
                continue
            resolved = os.path.realpath(path)
            try:
                contained = os.path.commonpath((root, resolved)) == root
            except ValueError:
                contained = False
            if not contained:
                raise RuntimeError("repository archive link escaped the repository root")


def _extract_repository_archive(archive_path: str, workspace: str) -> None:
    """Safely materialize one stripped repository root from a GitHub tarball."""
    if (
        not os.path.isdir(workspace)
        or os.path.islink(workspace)
        or os.listdir(workspace)
    ):
        raise RuntimeError("repository workspace must be an empty directory")
    final_root = os.path.realpath(workspace)
    staging = tempfile.mkdtemp(prefix="fixer-archive-")
    try:
        root: Optional[str] = None
        entry_count = 0
        unpacked = 0
        seen_paths: set[tuple[str, ...]] = set()
        non_directory_paths: set[tuple[str, ...]] = set()
        parent_paths: set[tuple[str, ...]] = set()
        # Decode the normal GitHub tarball format before the parser and bound
        # every read from that decoded stream. Tar must not auto-decompress
        # behind the limiter because it parses PAX/GNU metadata before yielding
        # a member to the entry and stored-size checks below.
        with open(archive_path, "rb") as compressed_archive:
            with gzip.GzipFile(fileobj=compressed_archive, mode="rb") as decoded_archive:
                bounded_archive = _BoundedArchiveReader(
                    decoded_archive, _MAX_ARCHIVE_DECOMPRESSED_BYTES,
                )
                # Stream members so an oversized entry table is rejected without
                # retaining attacker-controlled TarInfo objects for the whole archive.
                with tarfile.open(fileobj=bounded_archive, mode="r|") as archive:
                    for member in archive:
                        entry_count += 1
                        if entry_count > _MAX_ARCHIVE_ENTRIES:
                            raise RuntimeError("repository archive exceeded its entry limit")
                        if getattr(member, "sparse", None) is not None:
                            raise RuntimeError("repository archive contained sparse metadata")
                        if member.isfile():
                            if member.size < 0:
                                raise RuntimeError("repository archive contained an invalid size")
                            unpacked += member.size
                            if unpacked > _MAX_ARCHIVE_UNPACKED_BYTES:
                                raise RuntimeError(
                                    "repository archive exceeded its unpacked size limit"
                                )
                        elif not member.isdir() and not member.issym():
                            # Git trees contain files, directories and symlinks. Hard
                            # links and special devices have no repository-tree
                            # meaning and introduce order- or host-dependent behavior.
                            raise RuntimeError(
                                "repository archive contained an unsupported entry type"
                            )

                        parts = _archive_path_parts(member)
                        current_root = parts[0]
                        if root is None:
                            root = current_root
                        elif current_root != root:
                            raise RuntimeError(
                                "repository archive must contain one repository root"
                            )
                        relative_parts = parts[1:]
                        if not relative_parts:
                            if not member.isdir():
                                raise RuntimeError(
                                    "repository archive root was not a directory"
                                )
                        elif any(part.casefold() == ".git" for part in relative_parts):
                            raise RuntimeError(
                                "repository archive contained embedded Git metadata"
                            )

                        _path_within_repository(final_root, relative_parts)
                        if relative_parts in seen_paths:
                            raise RuntimeError(
                                "repository archive contained a duplicate path"
                            )
                        if any(
                            relative_parts[:index] in non_directory_paths
                            for index in range(1, len(relative_parts))
                        ):
                            raise RuntimeError(
                                "repository archive contained a path collision"
                            )
                        if not member.isdir() and relative_parts in parent_paths:
                            raise RuntimeError(
                                "repository archive contained a path collision"
                            )
                        seen_paths.add(relative_parts)
                        for index in range(1, len(relative_parts)):
                            parent_paths.add(relative_parts[:index])
                        if not member.isdir():
                            non_directory_paths.add(relative_parts)
                        if member.issym():
                            _validate_archive_symlink(member, relative_parts, final_root)

                        # Python's data filter rejects absolute/traversing paths,
                        # devices, and links escaping the extraction destination.
                        archive.extract(member, staging, filter="data")

        if root is None:
            raise RuntimeError("repository archive was empty")
        source_root = os.path.join(staging, root)
        if not os.path.isdir(source_root) or os.path.islink(source_root):
            raise RuntimeError("repository archive root was not a directory")
        _validate_materialized_repository(source_root)
        for name in os.listdir(source_root):
            shutil.move(os.path.join(source_root, name), os.path.join(workspace, name))
        # Relative links keep their meaning when the outer archive directory is
        # stripped; verify that exact final layout before any host Git command.
        _validate_materialized_repository(workspace)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


async def _acquire_repository_archive(spec: ValidationSpec, workspace: str) -> None:
    """Download and extract the network repository without invoking Git."""
    archive_fd, archive_path = tempfile.mkstemp(prefix="fixer-source-", suffix=".tar")
    os.close(archive_fd)
    try:
        await _download_repository_archive(
            str(spec.repository_archive_url), spec.ref, spec.clone_token, archive_path,
        )
        _extract_repository_archive(archive_path, workspace)
    finally:
        with suppress(FileNotFoundError):
            os.remove(archive_path)


def build_docker_run_argv(
    *,
    image: str,
    command_tokens: list[str],
    workspace: str,
    cpus: float,
    memory: str,
    user: str,
    allow_network_egress: bool,
    timeout_s: int,
    name: Optional[str] = None,
    env_allowlist: Sequence[str] = (),
) -> list[str]:
    """Argv for one ephemeral, sandboxed rerun. Strict LIST — no shell.

    Enforced: ``--rm`` (ephemeral), ``--network=none`` unless the policy
    opened egress, cpu/memory caps, non-root ``--user``, read-write bind of
    ONLY the acquired workspace (no secret/DB mounts), and an in-container
    ``timeout`` wrapper so a hung test cannot outlive its budget.

    Hardening: every capability dropped, ``no-new-privileges`` (a setuid
    binary in the image cannot raise privileges), and a read-only root
    filesystem. Repository acquisition and ``git apply`` happen on the worker
    BEFORE the container starts, so the container only needs to write where
    the test run writes: ``/work`` (the bind-mounted workspace, still
    read-write — pytest caches, ``__pycache__``, build output) and ``/tmp``
    (a tmpfs that disappears with the container). A command that writes
    anywhere else in the image (for example a tool cache under the image
    user's home directory) now fails; point that tool at ``/tmp`` or
    ``/work`` in the command template.

    ``image`` is re-validated here (defense in depth — the config write path
    already validates): a value like ``--privileged`` would otherwise land in
    docker run's flag position and break the sandbox.

    ``env_allowlist`` names are forwarded via bare ``-e NAME`` (pass-through
    from the worker env — the value never appears in the argv/process list).
    Nothing else from the worker environment reaches the container.
    """
    if not is_valid_runner_image(image):
        raise ValueError(f"invalid runner_image {image!r} — refusing to build docker argv")
    network = "bridge" if allow_network_egress else "none"
    argv = [
        "docker", "run", "--rm",
        "--network", network,
        "--cpus", str(cpus),
        "--memory", memory,
        "--pids-limit", "512",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "--tmpfs", "/tmp",
        "--user", user,
        "--workdir", "/work",
        # Bind ONLY the workspace.
        "-v", workspace + ":/work",
    ]
    if name:
        argv += ["--name", name]
    for env_name in env_allowlist:
        if _ENV_NAME_RE.match(str(env_name)):
            argv += ["-e", str(env_name)]
    argv += [
        "--entrypoint", "",
        image,
        # In-container hard timeout so a hang is killed even if the outer
        # asyncio timeout races. ``timeout`` is a single argv token.
        "timeout", str(int(timeout_s)),
        *command_tokens,
    ]
    return argv


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


# ── NoRunner ─────────────────────────────────────────────────────────────────


class NoRunner(ValidationRunner):
    """The ``type:"none"`` default. Always ``error`` — a fix is NEVER validated
    and therefore NEVER surfaced as a PR. This is the invariant's backstop."""

    type = "none"

    async def run_validation(self, spec: ValidationSpec) -> ValidationResult:
        return ValidationResult(
            status=RESULT_ERROR,
            runs=[],
            error="no runner configured — set fixer.runner.type to docker or workflow_dispatch",
        )


# ── DockerEphemeralRunner ────────────────────────────────────────────────────


class DockerEphemeralRunner(ValidationRunner):
    """Flagship runner: ephemeral Docker container on the worker."""

    type = "docker"

    def __init__(self, *, user: str = "1000:1000") -> None:
        self._user = user

    @staticmethod
    async def docker_available() -> bool:
        """True when the ``docker`` CLI is present and responsive. Never raises."""
        if shutil.which("docker") is None:
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", "version", "--format", "{{.Server.Version}}",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=15)
            return proc.returncode == 0
        except Exception:  # noqa: BLE001
            return False

    async def _run(
        self,
        argv: list[str],
        *,
        timeout_s: int,
        cwd: Optional[str] = None,
        env: Optional[dict[str, str]] = None,
    ) -> tuple[int, str]:
        """Run an argv list (NO shell) and return (returncode, combined_output)."""
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=cwd,
            env=env,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Reap the killed process so it never lingers as a zombie.
            try:
                await proc.wait()
            except Exception:  # noqa: BLE001 — best-effort reap
                pass
            return 124, "timeout"
        return int(proc.returncode or 0), (out or b"").decode("utf-8", "replace")

    async def run_validation(self, spec: ValidationSpec) -> ValidationResult:
        if not await self.docker_available():
            return ValidationResult(
                status=RESULT_ERROR, runs=[], error="docker CLI unavailable on the worker",
            )
        if not spec.runner_image:
            return ValidationResult(
                status=RESULT_ERROR, runs=[], error="runner_image not configured",
            )
        if not is_valid_runner_image(spec.runner_image):
            # First layer of the two-layer check (build_docker_run_argv raises
            # as the hard backstop): a malformed image is an infra error, and
            # in particular NEVER reaches docker run's flag position.
            return ValidationResult(
                status=RESULT_ERROR, runs=[],
                error=f"invalid runner_image {str(spec.runner_image)[:100]!r}",
            )

        workspace = tempfile.mkdtemp(prefix="fixer-ws-")
        control_dir: Optional[str] = None
        try:
            control_dir = tempfile.mkdtemp(prefix="fixer-control-")
            if os.path.commonpath((
                os.path.realpath(workspace), os.path.realpath(control_dir),
            )) == os.path.realpath(workspace):
                raise RuntimeError("Fixer control directory overlapped the workspace")
            git_env = _isolated_git_environment(control_dir, workspace)

            # 1. Materialize the requested ref. Production GitHub/GHE sources
            #    use the connection-pinned integration transport for every
            #    request and redirect. Plain local paths remain available for
            #    fixture repositories, with every network Git protocol denied.
            if spec.repository_archive_url:
                await _acquire_repository_archive(spec, workspace)
            else:
                clone_argv = build_clone_argv(
                    spec.repo_url, spec.ref, workspace, spec.clone_token,
                )
                rc, out = await self._run(
                    clone_argv,
                    timeout_s=min(120, spec.timeout_s),
                    env=git_env,
                )
                if rc != 0:
                    safe_out = redact_secrets(out, spec.clone_token)
                    return ValidationResult(
                        status=RESULT_ERROR, runs=[], error=f"clone failed: {safe_out[-300:]}",
                    )
                # Local SHA-like refs still need an explicit shallow fetch.
                if _SHA_LIKE_RE.match(spec.ref or ""):
                    rc, out = await self._run(
                        _local_git_argv(
                            "-C", workspace, "fetch", "--depth", "1", "origin", spec.ref,
                        ),
                        timeout_s=min(120, spec.timeout_s),
                        env=git_env,
                    )
                    if rc == 0:
                        rc, out = await self._run(
                            _local_git_argv(
                                "-C", workspace, "checkout", "--quiet", "FETCH_HEAD",
                            ),
                            timeout_s=60,
                            env=git_env,
                        )
                else:
                    rc, out = await self._run(
                        _local_git_argv(
                            "-C", workspace, "checkout", "--quiet", spec.ref, "--",
                        ),
                        timeout_s=60,
                        env=git_env,
                    )
                if rc != 0:
                    safe_out = redact_secrets(out, spec.clone_token)
                    return ValidationResult(
                        status=RESULT_ERROR, runs=[],
                        error=f"checkout of ref {spec.ref!r} failed: {safe_out[-300:]}",
                    )

            # 2. Apply the candidate patch.
            with _staged_candidate_patch(spec.patch, control_dir) as patch_path:
                rc, out = await self._run(
                    _local_git_argv(
                        "apply", "--no-index", "--verbose", patch_path,
                    ),
                    timeout_s=60,
                    cwd=workspace,
                    env=git_env,
                )
            if rc != 0:
                return ValidationResult(
                    status=RESULT_ERROR, runs=[], error=f"patch did not apply: {out[-300:]}",
                )

            # Workspace ownership: the worker runs as the fixed non-root UID
            # 1000 (backend/Dockerfile useradd -u 1000) and the container runs
            # with --user 1000:1000 (self._user default), so the workspace is
            # already writable by the container user (pytest caches etc.).
            # The previous 0o777 tree walk let ANY local user inject code
            # into the workspace before the run — deliberately removed.

            # 3. Run the command M times in ephemeral containers.
            command_tokens = build_command_tokens(
                spec.test_identity.command_template, spec.test_identity.test_selector,
            )
            runs: list[RunAttempt] = []
            for n in range(1, max(1, spec.reruns) + 1):
                container_name = f"fixer-{uuid.uuid4().hex}"
                argv = build_docker_run_argv(
                    image=spec.runner_image,
                    command_tokens=command_tokens,
                    workspace=workspace,
                    cpus=spec.cpus,
                    memory=spec.memory,
                    user=self._user,
                    allow_network_egress=spec.allow_network_egress,
                    timeout_s=spec.timeout_s,
                    name=container_name,
                    env_allowlist=spec.env_allowlist,
                )
                started = time.monotonic()
                rc, out = await self._run(argv, timeout_s=spec.timeout_s + 30)
                duration_ms = int((time.monotonic() - started) * 1000)
                if rc == 124:
                    # Killing the docker CLI client leaves the container
                    # running — remove it by name (best-effort).
                    await self._run(["docker", "rm", "-f", container_name], timeout_s=30)
                runs.append(RunAttempt(
                    n=n, passed=(rc == 0), duration_ms=duration_ms, log_digest=_digest(out),
                ))

            all_passed = bool(runs) and all(r.passed for r in runs)
            return ValidationResult(
                status=RESULT_VALIDATED if all_passed else RESULT_FAILED,
                runs=runs,
                logs_ref=None,
            )
        except Exception as exc:  # noqa: BLE001 — infra fault is error, not failed
            safe = redact_secrets(str(exc), spec.clone_token)
            logger.warning("docker_runner_error", error=safe)
            return ValidationResult(status=RESULT_ERROR, runs=[], error=safe[:300])
        finally:
            shutil.rmtree(workspace, ignore_errors=True)
            if control_dir is not None:
                shutil.rmtree(control_dir, ignore_errors=True)


# ── WorkflowDispatchRunner ───────────────────────────────────────────────────


class WorkflowDispatchRunner(ValidationRunner):
    """GitHub ``workflow_dispatch`` v1: dispatch a reference validation workflow
    and poll its run conclusion. Reuses the GitHub integration's PAT/SSRF/
    error patterns. When the integration is missing/offline, returns
    ``error`` — never a spurious ``validated``.

    Baseline only. The workflow is dispatched on ``spec.ref`` (the default
    branch) and ``spec.patch`` is not sent anywhere, so the run reruns the
    UNPATCHED test. Every result that carries a run therefore sets
    ``patch_applied=False``; the workflow records it as "baseline only" and
    opens no pull request. Validating the patch itself needs the fix branch
    pushed first and the workflow dispatched on that branch — not built yet.
    """

    type = "workflow_dispatch"

    def __init__(
        self,
        *,
        api_base_url: Optional[str],
        repo_owner: Optional[str],
        repo_name: Optional[str],
        pat: Optional[str],
        poll_timeout_s: int = 900,
    ) -> None:
        self._api_base_url = (api_base_url or "").rstrip("/")
        self._repo_owner = repo_owner
        self._repo_name = repo_name
        self._pat = pat
        self._poll_timeout_s = poll_timeout_s

    async def run_validation(self, spec: ValidationSpec) -> ValidationResult:
        if not (self._api_base_url and self._repo_owner and self._repo_name and self._pat):
            return ValidationResult(
                status=RESULT_ERROR, runs=[], error="github integration not configured for workflow_dispatch",
            )
        if not spec.workflow_ref:
            return ValidationResult(
                status=RESULT_ERROR, runs=[], error="workflow_ref not configured",
            )
        from app.core.http_client import create_integration_http_client

        from app.services.github_checks_service import _ssrf_block_reason

        dispatch_url = (
            f"{self._api_base_url}/repos/{self._repo_owner}/{self._repo_name}"
            f"/actions/workflows/{spec.workflow_ref}/dispatches"
        )
        block = await _ssrf_block_reason(
            dispatch_url, scope=IntegrationScope.GITHUB
        )
        if block:
            return ValidationResult(status=RESULT_ERROR, runs=[], error=f"blocked target: {block}")
        headers = {
            "Authorization": f"Bearer {self._pat}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "TestLookup/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        # Correlation id: threaded through the dispatch inputs so the poll can
        # match OUR run (a reference workflow is expected to echo it into its
        # run-name/display title). Without it, "latest run" could be anyone's.
        correlation_id = uuid.uuid4().hex
        inputs = {
            "ref": spec.ref,
            "test_selector": spec.test_identity.test_selector,
            "reruns": str(spec.reruns),
            "correlation_id": correlation_id,
        }
        # Captured BEFORE the dispatch so the poll's created-filter can never
        # see runs older than our dispatch.
        dispatched_at = datetime.now(timezone.utc)
        try:
            async with create_integration_http_client(
                scope=IntegrationScope.GITHUB, timeout=20.0
            ) as client:
                resp = await client.post(
                    dispatch_url, headers=headers,
                    json={"ref": spec.ref, "inputs": inputs},
                )
            if resp.status_code not in (201, 204):
                return ValidationResult(
                    status=RESULT_ERROR, runs=[],
                    error=f"dispatch HTTP {resp.status_code}: {resp.text[:200]}",
                )
        except Exception as exc:  # noqa: BLE001
            return ValidationResult(status=RESULT_ERROR, runs=[], error=f"dispatch failed: {exc}")

        conclusion, last_note = await self._poll_conclusion(
            headers, spec.workflow_ref,
            correlation_id=correlation_id, head_branch=spec.ref, since=dispatched_at,
        )
        if conclusion is None:
            # Honest "not observed": no run we can attribute to this dispatch
            # completed before the deadline. An unrelated run's conclusion is
            # NEVER used.
            detail = f" (last: {last_note})" if last_note else ""
            return ValidationResult(
                status=RESULT_ERROR, runs=[],
                error=f"dispatched workflow run not observed before poll timeout{detail}",
            )
        passed = conclusion == "success"
        return ValidationResult(
            status=RESULT_VALIDATED if passed else RESULT_FAILED,
            runs=[RunAttempt(n=1, passed=passed, duration_ms=0, log_digest=_digest(conclusion))],
            logs_ref=None,
            # The dispatched run never saw spec.patch — see the class docstring.
            patch_applied=False,
        )

    @staticmethod
    def match_dispatched_run(
        runs: list[dict[str, Any]], *, correlation_id: str, head_branch: Optional[str],
    ) -> Optional[dict[str, Any]]:
        """Pick OUR dispatched run out of a workflow_runs listing. Preference:
        the correlation id echoed into the run ``name``/``display_title``;
        fall back to a ``head_branch`` match. ``None`` when nothing matches —
        an unrelated run must never be treated as ours."""
        for run in runs:
            title = f"{run.get('name') or ''} {run.get('display_title') or ''}"
            if correlation_id and correlation_id in title:
                return run
        if head_branch:
            for run in runs:
                if run.get("head_branch") == head_branch:
                    return run
        return None

    async def _poll_conclusion(
        self,
        headers: dict[str, str],
        workflow_ref: str,
        *,
        correlation_id: str,
        head_branch: Optional[str],
        since: datetime,
    ) -> tuple[Optional[str], Optional[str]]:
        """Poll for OUR dispatched run's conclusion. Returns
        ``(conclusion, last_note)`` — conclusion None when no attributable run
        completed before the deadline; last_note carries the most recent
        error/status so the timeout message is diagnosable."""
        from app.core.http_client import create_integration_http_client

        runs_url = (
            f"{self._api_base_url}/repos/{self._repo_owner}/{self._repo_name}"
            f"/actions/workflows/{workflow_ref}/runs"
        )
        params = {
            "event": "workflow_dispatch",
            "created": ">=" + since.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "per_page": "10",
        }
        deadline = time.monotonic() + self._poll_timeout_s
        last_note: Optional[str] = None
        while time.monotonic() < deadline:
            await asyncio.sleep(10)
            try:
                async with create_integration_http_client(
                    scope=IntegrationScope.GITHUB, timeout=20.0
                ) as client:
                    resp = await client.get(runs_url, headers=headers, params=params)
                if resp.status_code != 200:
                    last_note = f"poll HTTP {resp.status_code}"
                    continue
                runs = (resp.json() or {}).get("workflow_runs") or []
                matched = self.match_dispatched_run(
                    runs, correlation_id=correlation_id, head_branch=head_branch,
                )
                if matched is None:
                    last_note = "no run matching this dispatch observed yet"
                    continue
                if matched.get("status") == "completed":
                    return str(matched.get("conclusion") or ""), last_note
                last_note = f"matched run {matched.get('id')} status={matched.get('status')}"
            except Exception as exc:  # noqa: BLE001
                last_note = f"{type(exc).__name__}: {exc}"
                continue
        return None, last_note


# ── FakeRunner (tests) ───────────────────────────────────────────────────────


class FakeRunner(ValidationRunner):
    """Deterministic in-memory runner for the FakeRunner end-to-end tests.

    ``outcome`` is one of validated | failed | error. It records the spec it
    received so tests can assert on selectors/patches without a container."""

    type = "fake"

    def __init__(self, *, outcome: str = RESULT_VALIDATED, reruns: int = 5) -> None:
        self._outcome = outcome
        self._reruns = reruns
        self.received_specs: list[ValidationSpec] = []

    async def run_validation(self, spec: ValidationSpec) -> ValidationResult:
        self.received_specs.append(spec)
        if self._outcome == RESULT_ERROR:
            return ValidationResult(status=RESULT_ERROR, runs=[], error="fake infra error")
        m = max(1, self._reruns if self._reruns else spec.reruns)
        passed = self._outcome == RESULT_VALIDATED
        runs = [
            RunAttempt(n=i + 1, passed=passed if i < m else False, duration_ms=5, log_digest=_digest(f"fake-{i}"))
            for i in range(m)
        ]
        if self._outcome == RESULT_FAILED:
            # First rerun fails → not all pass → failed.
            runs[0] = RunAttempt(n=1, passed=False, duration_ms=5, log_digest=_digest("fake-fail"))
        return ValidationResult(
            status=RESULT_VALIDATED if passed else RESULT_FAILED, runs=runs,
        )


# ── Factory ──────────────────────────────────────────────────────────────────


def build_runner(
    runner_config: dict[str, Any],
    *,
    github_ctx: Optional[dict[str, Any]] = None,
) -> ValidationRunner:
    """Construct the runner named by ``runner_config['type']``. Unknown/absent
    type resolves to :class:`NoRunner` (fail-safe — never validates)."""
    rtype = str((runner_config or {}).get("type") or "none")
    if rtype == "docker":
        return DockerEphemeralRunner()
    if rtype == "workflow_dispatch":
        ctx = github_ctx or {}
        return WorkflowDispatchRunner(
            api_base_url=ctx.get("api_base_url"),
            repo_owner=ctx.get("repo_owner"),
            repo_name=ctx.get("repo_name"),
            pat=ctx.get("pat"),
        )
    if rtype == "fake":  # tests only — not an exposed config value
        return FakeRunner()
    return NoRunner()
