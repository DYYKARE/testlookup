"""Trained ML models, shared across pods through the object store (re-audit M14).

``ML_MODEL_DIR`` is a directory on the local filesystem. The nightly retrain
runs in one worker pod and wrote its ``.joblib`` there; every other pod --
the API, the AI worker that actually classifies, the other replicas -- read
its own empty directory and never saw it. A retrain did not propagate, and on
a restart the model was gone. Kubernetes gave the directory no volume at all.

A ReadWriteMany volume is not portable across the supported overlays (EBS on
EKS, a PD on GKE and local-path on K3s are all ReadWriteOnce), but the object
store is present in every deployment. So:

* the object store is the source of truth: a training run PUBLISHES the
  model and its metadata under ``ML_MODEL_STORE_PREFIX`` right after its
  atomic local write;
* ``ML_MODEL_DIR`` is a pod-local cache: :func:`sync_down` copies any version
  it does not have yet, atomically, and is called from the async paths that
  are about to use a model. It is throttled, so a hot path pays one listing
  a minute at most, and the loaders' existing 60 s version check then picks
  the new file up (hot swap, no restart).

Only names that look like a model version or its metadata are accepted from
the store: an object called ``../../x`` or ``evil.pkl`` is never written, let
alone loaded.

A ``.joblib`` is a pickle, and loading a pickle runs whatever it says. So a
model comes down only with a signature this deployment made: ``publish``
writes ``<name>.sig`` (HMAC-SHA256 over the file name and bytes, keyed from
``APP_SECRET_KEY``) beside each model, and ``sync_down`` checks it before the
file reaches ``ML_MODEL_DIR``. Someone who can write to the bucket but does
not hold the application secret can no longer get code executed in every API
and worker process. ``APP_SECRET_KEY_PREVIOUS`` is accepted too, so a key
rotation does not strand the current model; ``ML_MODEL_ALLOW_UNSIGNED`` admits
models published before signatures existed, until the next training run
replaces them.

Best-effort in both directions: a publish or sync failure is logged and the
local model keeps serving. ``ML_MODEL_SYNC_ENABLED`` switches it on (the
Kubernetes base config does; a single-host install needs nothing).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import os
import re
import tempfile
import time
from pathlib import Path

import structlog

from app.core.config import settings

logger = structlog.get_logger("services.ml.model_store")

#: What may come down from the store: versioned models and their metadata.
_ALLOWED_NAME = re.compile(
    r"^(?:(?:classifier|flaky_confidence)_v\d{8}_\d{6}\.joblib"
    r"|training_metadata\.json|flaky_confidence_metadata\.json)"
)
#: A model's signature object in the store: ``<model name>.sig``. Never written to ``ML_MODEL_DIR``.
SIGNATURE_SUFFIX = ".sig"
_SIGNING_CONTEXT = b"testlookup-ml-model-signature-v1"


def _signing_keys() -> list[bytes]:
    """The current key first, then the previous one while a rotation is in progress."""
    secrets = [settings.APP_SECRET_KEY, getattr(settings, "APP_SECRET_KEY_PREVIOUS", None)]
    return [
        hmac.new(secret.encode("utf-8"), _SIGNING_CONTEXT, hashlib.sha256).digest()
        for secret in secrets if secret
    ]


def model_signature(name: str, content: bytes, *, key: bytes | None = None) -> str:
    """Hex HMAC-SHA256 over the file name and its bytes (the name is signed so one
    version cannot be served under another's name)."""
    signing_key = key if key is not None else _signing_keys()[0]
    mac = hmac.new(signing_key, name.encode("utf-8") + b"\x00", hashlib.sha256)
    mac.update(content)
    return mac.hexdigest()


def signature_is_valid(name: str, content: bytes, signature: object) -> bool:
    if isinstance(signature, bytes):
        try:
            signature = signature.decode("ascii")
        except UnicodeDecodeError:
            return False
    if not isinstance(signature, str):
        return False
    presented = signature.strip()
    return any(
        hmac.compare_digest(model_signature(name, content, key=key), presented) for key in _signing_keys()
    )


def _is_allowed_name(name: str) -> bool:
    """``fullmatch``: ``re.match`` with ``$`` accepts a trailing newline."""
    return _ALLOWED_NAME.fullmatch(name) is not None
_METADATA_NAMES = ("training_metadata.json", "flaky_confidence_metadata.json")

SYNC_INTERVAL_SECONDS = 60.0
_last_sync: float = 0.0


def _prefix() -> str:
    prefix = (settings.ML_MODEL_STORE_PREFIX or "ml-models/").strip().lstrip("/")
    return prefix if prefix.endswith("/") else prefix + "/"


def _storage():
    from app.db.storage import get_storage_provider

    return get_storage_provider()


async def publish(*paths: Path) -> list[str]:
    """Upload freshly written model files; returns the keys written."""
    if not settings.ML_MODEL_SYNC_ENABLED:
        return []
    written: list[str] = []
    try:
        storage = _storage()
        # Model files first, metadata last: a reader that sees the metadata
        # can then always find the model it describes.
        ordered = sorted(paths, key=lambda p: p.name in _METADATA_NAMES)
        for path in ordered:
            if not _is_allowed_name(path.name):
                raise ValueError(f"refusing to publish an unexpected model file name: {path.name}")
            key = _prefix() + path.name
            content_type = "application/json" if path.suffix == ".json" else "application/octet-stream"
            content = await asyncio.to_thread(path.read_bytes)
            if path.suffix == ".joblib":
                # The signature first: a reader that sees the model can then always verify it.
                await storage.put_object(
                    key + SIGNATURE_SUFFIX, model_signature(path.name, content).encode("ascii"),
                    content_type="text/plain",
                )
            await storage.put_object(key, content, content_type=content_type)
            written.append(key)
    except Exception as exc:  # noqa: BLE001 -- the local model still serves this pod
        logger.warning("ml_model_publish_failed", error=str(exc)[:300], written=written)
    else:
        logger.info("ml_model_published", keys=written)
    return written


#: Mode of a published model file: what the old ``write_bytes`` gave under
#: the usual 022 umask. mkstemp alone would leave 0600 (R-B45-R2-7).
MODEL_FILE_MODE = 0o644
_TEMP_SUFFIX = ".download"
#: A temp file older than this is the orphan of a writer that died mid-write
#: (SIGKILL, OOM). A live write takes seconds; a younger temp file may be
#: another process's write in progress, so it is left alone.
STALE_DOWNLOAD_SECONDS = 15 * 60


def _sweep_stale_downloads(model_dir: Path, *, now: float | None = None) -> list[str]:
    """Remove temp files left by a writer that died mid-write (R-B45-R2-7).

    The loaders' globs never match them, so they are clutter, not a hazard;
    but nothing else would ever remove them.
    """
    cutoff = (time.time() if now is None else now) - STALE_DOWNLOAD_SECONDS
    removed: list[str] = []
    for path in model_dir.glob("*" + _TEMP_SUFFIX):
        with contextlib.suppress(OSError):
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(path.name)
    return removed


def _write_atomically(target: Path, content: bytes) -> None:
    """Publish ``content`` at ``target`` whole or not at all (re-audit R-B45-3).

    Every gunicorn worker and Celery child in a pod shares the model
    directory and syncs on startup. A fixed temp name let two writers
    truncate and write the same file while one ``os.replace`` published it
    half written. Each write now gets its own temp file in the same directory
    (``os.replace`` is atomic only within one filesystem).
    """
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=_TEMP_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        # mkstemp creates 0600, and os.replace keeps it. The previous
        # write_bytes gave 0644 under the usual 022 umask; keep that, so a
        # process sharing ML_MODEL_DIR under another UID can still load it
        # (R-B45-R2-7).
        os.chmod(tmp_name, MODEL_FILE_MODE)
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _is_current(target: Path, *, is_metadata: bool, size: int | None) -> bool:
    """A versioned file is immutable once written, so a size match is enough."""
    return target.exists() and not is_metadata and (size is None or target.stat().st_size == size)


def _same_content(target: Path, content: bytes) -> bool:
    return target.exists() and target.read_bytes() == content


async def _signed_by_this_deployment(storage: object, key: str, name: str, content: bytes) -> bool:
    """Whether ``content`` carries a signature made with this deployment's secret.

    A model with no signature object, or one that does not verify, is not
    written (so never unpickled) unless ``ML_MODEL_ALLOW_UNSIGNED`` is on and
    the signature is merely ABSENT: a wrong signature is refused either way.
    """
    try:
        signature = await storage.get_object_content(key + SIGNATURE_SUFFIX)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 -- absent (or unreadable): treated as unsigned
        return bool(getattr(settings, "ML_MODEL_ALLOW_UNSIGNED", False))
    return signature_is_valid(name, content, signature)


async def sync_down(*, force: bool = False) -> list[str]:
    """Copy model versions this pod does not have yet. Returns the names written.

    Throttled to one listing per :data:`SYNC_INTERVAL_SECONDS` unless
    ``force``. Never raises.
    """
    global _last_sync
    if not settings.ML_MODEL_SYNC_ENABLED:
        return []
    now = time.monotonic()
    if not force and _last_sync and (now - _last_sync) < SYNC_INTERVAL_SECONDS:
        return []
    _last_sync = now

    written: list[str] = []
    try:
        storage = _storage()
        prefix = _prefix()
        model_dir = Path(settings.ML_MODEL_DIR)
        await asyncio.to_thread(model_dir.mkdir, parents=True, exist_ok=True)
        swept = await asyncio.to_thread(_sweep_stale_downloads, model_dir)
        if swept:
            logger.info("ml_model_stale_downloads_removed", files=swept)
        objects = await storage.list_objects(prefix)
        wanted: list[tuple[str, str, int | None]] = []
        for item in objects:
            key = str(item.get("key") or item.get("Key") or "")
            name = key[len(prefix):] if key.startswith(prefix) else ""
            if not _is_allowed_name(name):
                is_signature = name.endswith(SIGNATURE_SUFFIX) and _is_allowed_name(name[: -len(SIGNATURE_SUFFIX)])
                if name and not is_signature:
                    logger.warning("ml_model_store_unexpected_object", key=key)
                continue
            size = item.get("size", item.get("Size"))
            wanted.append((key, name, int(size) if isinstance(size, int) else None))
        # Models before metadata, for the same reason as publish().
        wanted.sort(key=lambda entry: entry[1] in _METADATA_NAMES)
        for key, name, size in wanted:
            # One object that cannot be fetched or written is skipped; it
            # must not cost this pod every other model (QA-B45-A6).
            try:
                target = model_dir / name
                is_metadata = name in _METADATA_NAMES
                if await asyncio.to_thread(_is_current, target, is_metadata=is_metadata, size=size):
                    continue
                content = await storage.get_object_content(key)
                if is_metadata and await asyncio.to_thread(_same_content, target, content):
                    continue
                if not is_metadata and not await _signed_by_this_deployment(storage, key, name, content):
                    logger.warning("ml_model_signature_refused", key=key)
                    continue
                # File IO off the event loop: this runs on the API's and the
                # agents' async paths (R-B45-3).
                await asyncio.to_thread(_write_atomically, target, content)
                written.append(name)
            except Exception as exc:  # noqa: BLE001 -- skip this one object
                logger.warning("ml_model_sync_object_failed", key=key, error=str(exc)[:300])
    except Exception as exc:  # noqa: BLE001 -- keep serving what this pod has
        logger.warning("ml_model_sync_failed", error=str(exc)[:300])
        return written
    if written:
        logger.info("ml_model_synced", files=written)
    return written


def reset_sync_clock() -> None:
    """Tests: forget the throttle."""
    global _last_sync
    _last_sync = 0.0
