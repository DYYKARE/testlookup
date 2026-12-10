"""The public SDK download holds SDK sources only, and is built off the event loop.

``GET /api/v1/sdk/{go|js}`` needs no sign-in and zipped whatever lay under the
SDK directory. On a development stack that directory is the working tree: a
local ``.env.local``, a ``testlookup.yaml`` with an API key and ``node_modules``
were served to anyone who could reach the API, from inside the request handler.
"""
from __future__ import annotations

import io
import os
import threading
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.routers import sdk


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "js"
    (root / "src").mkdir(parents=True)
    (root / "src" / "reporter.ts").write_text("export const a = 1\n")
    (root / "package.json").write_text("{}\n")
    (root / "README.md").write_text("# SDK\n")
    # What must not be served.
    (root / ".env.local").write_text("TESTLOOKUP_API_KEY=local\n")
    (root / "testlookup.yaml").write_text("api_key: local\n")
    (root / "settings.local").write_text("x\n")
    (root / "node_modules" / "left-pad").mkdir(parents=True)
    (root / "node_modules" / "left-pad" / "index.js").write_text("module.exports = 1\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n")
    (root / "target").mkdir()
    (root / "target" / "sdk.jar").write_bytes(b"\0" * 10)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("not part of the SDK\n")
    _link(outside, root / "src" / "linked.txt")
    _link(tmp_path, root / "linked-dir")
    return root


def _link(target: Path, link: Path) -> None:
    """Create a symlink where the account may.

    An ordinary Windows account lacks the privilege (WinError 1314). The rest of
    the tree still applies there; CI, on Linux, always has the two links.
    """
    try:
        os.symlink(target, link)
    except OSError:
        if os.name != "nt":
            raise


def _names(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return sorted(archive.namelist())


def test_only_source_files_are_in_the_archive(tree: Path) -> None:
    assert _names(sdk._zip_directory(str(tree), "js").getvalue()) == [
        "js/README.md", "js/package.json", "js/src/reporter.ts",
    ]


def test_the_real_sdk_directories_keep_their_sources() -> None:
    client = Path(__file__).resolve().parents[3] / "client"
    for lang in ("js", "go"):
        names = _names(sdk._zip_directory(str(client / lang), lang).getvalue())
        assert names, lang
        assert not [n for n in names if "/." in n or "node_modules" in n], lang
    assert "js/package.json" in _names(sdk._zip_directory(str(client / "js"), "js").getvalue())
    assert "go/go.mod" in _names(sdk._zip_directory(str(client / "go"), "go").getvalue())


@pytest.mark.asyncio
async def test_the_archive_is_built_off_the_event_loop(tree: Path, monkeypatch) -> None:
    seen: list[str] = []
    real = sdk._zip_directory

    def recording(*args):
        seen.append(threading.current_thread().name)
        return real(*args)

    monkeypatch.setattr(sdk, "_zip_directory", recording)
    data = await sdk._source_archive(str(tree), "js")
    assert "js/package.json" in _names(data)
    assert seen and seen[0] != threading.main_thread().name


@pytest.mark.asyncio
async def test_an_oversized_tree_is_refused(tree: Path, monkeypatch) -> None:
    monkeypatch.setattr(sdk, "_MAX_SDK_ARCHIVE_BYTES", 8)
    with pytest.raises(HTTPException) as refused:
        await sdk._source_archive(str(tree), "js")
    assert refused.value.status_code == 503


def test_the_download_handler_does_not_zip_on_the_event_loop() -> None:
    import inspect

    source = inspect.getsource(sdk.download_sdk)
    assert "_zip_directory(" not in source
    assert source.count("await _source_archive(") == 2
