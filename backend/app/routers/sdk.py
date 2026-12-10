"""
SDK download endpoints — serves the client SDK files from ./client/ at
/api/v1/sdk/{lang}.  Registered as a PUBLIC router (no JWT required) so
developers can download SDKs without logging in first.
"""
import asyncio
import functools
import glob
import hashlib
import io
import os
import re
import zipfile

import structlog
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/sdk", tags=["SDK Downloads"])

# Path where the client/ directory is mounted inside the container.
# Override via SDK_PATH env var if needed.
SDK_BASE_PATH = os.environ.get("SDK_PATH", "/app/client_sdks")


#: Directories that hold dependencies or build output, never SDK source.
_SKIPPED_DIRECTORIES = frozenset(
    {"node_modules", "target", "dist", "build", "out", "coverage", "vendor", "__pycache__"}
)
#: Local configuration a developer keeps beside the SDK; it can hold an API key.
_SKIPPED_FILES = frozenset({"testlookup.yaml", "testlookup.yml", "testlookup.properties", "testlookup.json"})
#: The most one SDK source archive may hold before compression. The tracked
#: sources are well under a megabyte.
_MAX_SDK_ARCHIVE_BYTES = 20 * 1024 * 1024


class _SdkTooLarge(Exception):
    pass


def _is_sdk_source(name: str) -> bool:
    return not name.startswith(".") and name not in _SKIPPED_FILES and not name.endswith(".local")


def _zip_directory(dir_path: str, zip_root: str) -> io.BytesIO:
    """Zip the SDK sources under a directory into an in-memory buffer.

    The route is public, and on a development stack the directory is the
    working tree. Left out: dotfiles and dot-directories (``.env``, ``.git``),
    dependency and build directories, a local ``testlookup.yaml`` /
    ``.properties``, and anything that is not a regular file inside the
    directory (a symbolic link could point anywhere). The total is capped.
    """
    buf = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(dir_path, followlinks=False):
            dirs[:] = sorted(
                d for d in dirs
                if not d.startswith(".") and d not in _SKIPPED_DIRECTORIES
                and not os.path.islink(os.path.join(root, d))
            )
            for fname in sorted(files):
                abs_path = os.path.join(root, fname)
                if not _is_sdk_source(fname) or os.path.islink(abs_path) or not os.path.isfile(abs_path):
                    continue
                total += os.path.getsize(abs_path)
                if total > _MAX_SDK_ARCHIVE_BYTES:
                    raise _SdkTooLarge()
                arc_name = os.path.join(
                    zip_root, os.path.relpath(abs_path, dir_path)
                )
                zf.write(abs_path, arc_name)
    buf.seek(0)
    return buf


async def _source_archive(dir_path: str, zip_root: str) -> bytes:
    """The archive's bytes, built off the event loop."""
    try:
        buf = await asyncio.to_thread(_zip_directory, dir_path, zip_root)
    except _SdkTooLarge:
        logger.warning("sdk_source_archive_too_large", lang=zip_root)
        raise HTTPException(status_code=503, detail="The SDK source archive is not available.") from None
    return buf.getvalue()


def _zip_files(base_path: str, filenames: list[str], zip_root: str) -> io.BytesIO:
    """Zip an explicit SDK manifest without pulling unrelated clients in."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for filename in filenames:
            zf.write(
                os.path.join(base_path, filename),
                os.path.join(zip_root, filename),
            )
    buf.seek(0)
    return buf


_SDK_CONFIGS: dict[str, dict] = {
    "python": {
        "label": "Python",
        "type": "files",
        "path": "testlookup_reporter.py",
        "files": [
            "testlookup_reporter.py",
            "ci_context.py",
            "commit_range.py",
            # W23b FAIL-13: the run-context collector the reporter imports.
            "run_context.py",
            # W23d AGT-14: the opt-in HTTP exchange capture the reporter imports.
            "http_capture.py",
            # W18 DEV-03: the Robot Framework live listener (Listener API v3).
            "testlookup_robot_listener.py",
            "pyproject.toml",
            "README.md",
            "testlookup.yaml.example",
        ],
        "filename": "testlookup-python-sdk.zip",
    },
    "go": {
        "label": "Go",
        "type": "dir",
        "path": "go",
        "filename": "testlookup-go-sdk.zip",
    },
    "java": {
        "label": "Java",
        "type": "jar",
        "path": "java",
        "jar_path": "java/target/testlookup-reporter-1.0.0-all.jar",
        "filename": "testlookup-reporter-1.0.0-all.jar",
        "media_type": "application/java-archive",
        # Fallback: serve as ZIP of source if JAR not built
        "fallback_filename": "testlookup-java-sdk.zip",
    },
    "js": {
        "label": "JavaScript / TypeScript",
        "type": "dir",
        "path": "js",
        "filename": "testlookup-js-sdk.zip",
    },
    # W17 DEV-02: the `testlookup` CLI as a wheel, built from cli/ while the
    # image's build context is staged (CI and deploy-k3s.sh), so
    # `pip install <deployment>/api/v1/sdk/cli/<wheel>` works without a clone.
    "cli": {
        "label": "CLI",
        "type": "wheel",
        "path": "cli",
        "filename": "testlookup_cli-<version>-py3-none-any.whl",
        "media_type": "application/octet-stream",
    },
}

# A wheel file name pip accepts, for the CLI only (no path, no other package).
_CLI_WHEEL_RE = re.compile(r"^testlookup_cli-(\d+(?:\.\d+)*(?:[a-z0-9.+-]*)?)-py3-none-any\.whl$")


def _cli_wheel_paths() -> list[tuple[str, str, str]]:
    """The staged CLI wheels as ``(filename, version, path)``, newest version first.

    ``path`` comes from the directory listing, so a download serves a file the
    server found itself -- never a path assembled from the request.
    """
    folder = os.path.join(SDK_BASE_PATH, _SDK_CONFIGS["cli"]["path"])
    found: list[tuple[str, str, str]] = []
    for path in glob.glob(os.path.join(folder, "testlookup_cli-*.whl")):
        name = os.path.basename(path)
        match = _CLI_WHEEL_RE.match(name)
        if match and os.path.isfile(path):
            found.append((name, match.group(1), path))

    def _key(item: tuple[str, str, str]) -> tuple:
        return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.+-]", item[1]))

    return sorted(found, key=_key, reverse=True)


@functools.lru_cache(maxsize=16)
def _file_sha256(path: str, size: int, modified_ns: int) -> str:
    """SHA-256 of a staged file. Cached by path, size and modification time."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _wheel_sha256(path: str) -> str:
    stat = os.stat(path)
    return _file_sha256(path, stat.st_size, stat.st_mtime_ns)


def _cli_wheels() -> list[tuple[str, str]]:
    """The staged CLI wheels as ``(filename, version)``, newest version first."""
    return [(name, version) for name, version, _ in _cli_wheel_paths()]


@router.get("", summary="List available client SDKs")
async def list_sdks() -> JSONResponse:
    """Return metadata for all available SDK downloads."""
    available = []
    for lang, cfg in _SDK_CONFIGS.items():
        if cfg["type"] == "wheel":
            wheels = _cli_wheels()
            available.append({
                "lang": lang,
                "label": cfg["label"],
                "filename": wheels[0][0] if wheels else None,
                "download_url": f"/api/v1/sdk/cli/{wheels[0][0]}" if wheels else None,
                "available": bool(wheels),
            })
            continue
        full_path = os.path.join(SDK_BASE_PATH, cfg["path"])
        exists = os.path.exists(full_path)
        if cfg["type"] == "files":
            exists = all(
                os.path.isfile(os.path.join(SDK_BASE_PATH, filename))
                for filename in cfg["files"]
            )

        # For JAR-type SDKs, report whether the built JAR is available
        filename = cfg["filename"]
        if cfg["type"] == "jar":
            jar_full = os.path.join(SDK_BASE_PATH, cfg["jar_path"])
            jar_built = os.path.exists(jar_full)
            if not jar_built:
                filename = cfg["fallback_filename"]

        available.append(
            {
                "lang": lang,
                "label": cfg["label"],
                "filename": filename,
                "download_url": f"/api/v1/sdk/{lang}",
                "available": exists,
            }
        )
    return JSONResponse(content={"sdks": available})


@router.get("/cli/info", summary="The CLI wheel this deployment serves")
async def cli_info() -> JSONResponse:
    """W17 DEV-02: the newest staged CLI wheel (name, version, download path), or
    ``available: false`` when this deployment was built without one (the guide
    then shows the from-a-clone install)."""
    wheels = _cli_wheel_paths()
    if not wheels:
        return JSONResponse(content={
            "available": False, "version": None, "filename": None, "download_url": None, "sha256": None,
        })
    name, version, path = wheels[0]
    # The digest of the file this deployment serves, so that an install can
    # pin it: ``pip install <url> --hash=sha256:<digest>`` (in a requirements
    # file) refuses a wheel that differs from the one this page described.
    digest = await asyncio.to_thread(_wheel_sha256, path)
    return JSONResponse(content={
        "available": True, "version": version, "filename": name,
        "download_url": f"/api/v1/sdk/cli/{name}", "sha256": digest,
    })


@router.get("/cli/{filename}", summary="Download the CLI wheel")
async def download_cli_wheel(filename: str):
    """W17 DEV-02: one staged CLI wheel, by its exact file name (pip needs it).

    Only a name from the staged list is served: anything else -- another
    package, a path, ``..`` -- is a 404, never a file read.
    """
    match = next(((name, path) for name, _, path in _cli_wheel_paths() if name == filename), None)
    if match is None:
        raise HTTPException(status_code=404, detail="No such CLI wheel on this deployment.")
    name, path = match
    digest = await asyncio.to_thread(_wheel_sha256, path)
    return FileResponse(
        path=path, filename=name, media_type=_SDK_CONFIGS["cli"]["media_type"],
        headers={"X-Checksum-Sha256": digest},
    )


@router.get("/{lang}", summary="Download a client SDK")
async def download_sdk(lang: str):
    """
    Download the SDK for the specified language.

    - **python** — returns a ZIP containing the reporter and its required sibling modules
    - **java** — returns `testlookup-reporter-1.0.0-all.jar` (fat JAR) if built,
      otherwise falls back to a ZIP archive of the source directory
    - **go / js** — returns a ZIP archive of the SDK directory
    """
    cfg = _SDK_CONFIGS.get(lang)
    if cfg is None:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown SDK language '{lang}'. Available: {list(_SDK_CONFIGS)}",
        )

    if cfg["type"] == "wheel":
        wheels = _cli_wheels()
        if not wheels:
            raise HTTPException(status_code=503, detail="This deployment was built without the CLI wheel.")
        return await download_cli_wheel(wheels[0][0])

    full_path = os.path.join(SDK_BASE_PATH, cfg["path"])
    if not os.path.exists(full_path):
        logger.warning("sdk_file_not_found", lang=lang, path=full_path)
        raise HTTPException(
            status_code=503,
            detail=(
                "SDK files are not mounted in this environment. "
                "Add '- ./client:/app/client_sdks:ro' to the backend volumes in docker-compose.yml."
            ),
        )

    _no_cache_headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
    }

    if cfg["type"] == "files":
        missing = [
            filename
            for filename in cfg["files"]
            if not os.path.isfile(os.path.join(SDK_BASE_PATH, filename))
        ]
        if missing:
            logger.warning("sdk_file_not_found", lang=lang, files=missing)
            raise HTTPException(
                status_code=503,
                detail="Python SDK files are incomplete in this environment.",
            )
        buf = _zip_files(SDK_BASE_PATH, cfg["files"], zip_root=lang)
        data = buf.read()
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{cfg["filename"]}"',
                "Content-Length": str(len(data)),
                **_no_cache_headers,
            },
        )

    if cfg["type"] == "jar":
        # Serve the pre-built fat JAR if available, otherwise fall back to
        # zipping the source directory so developers can build locally.
        jar_full = os.path.join(SDK_BASE_PATH, cfg["jar_path"])
        if os.path.exists(jar_full):
            return FileResponse(
                path=jar_full,
                filename=cfg["filename"],
                media_type=cfg["media_type"],
                headers=_no_cache_headers,
            )
        logger.info(
            "jar_not_built_serving_source_zip",
            lang=lang,
            hint="Run 'make build-java-sdk' to build the JAR",
        )
        data = await _source_archive(full_path, lang)
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{cfg["fallback_filename"]}"',
                "Content-Length": str(len(data)),
                **_no_cache_headers,
            },
        )

    # Directory → buffer as ZIP then return with Content-Length set
    data = await _source_archive(full_path, lang)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{cfg["filename"]}"',
            "Content-Length": str(len(data)),
            **_no_cache_headers,
        },
    )
