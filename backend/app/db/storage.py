"""Storage Provider abstraction for S3, MinIO, and Local File System."""
import asyncio
import logging
import os
import shutil
import stat
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, AsyncGenerator, BinaryIO, cast

from app.core.config import settings

logger = logging.getLogger("db.storage")

# Read granularity for ``stream_object`` on every provider.
_STREAM_CHUNK_SIZE = 65536
# Copy granularity for ``LocalStorageProvider.put_object_stream`` (1 MiB).
_COPY_CHUNK_SIZE = 1 << 20


@dataclass(frozen=True)
class ObjectHead:
    """What ``head_object`` reports about one stored object (W34 STRAT-13).

    ``last_modified`` is timezone-aware (UTC) on every backend. ``etag`` is the
    server's ETag without its quotes on S3 (an MD5 for a single-part upload);
    on the local backend it is a change token built from the file's mtime and
    size, never a digest of the content.
    """

    key: str
    etag: str
    size: int
    last_modified: datetime


def _aware_utc(value: datetime) -> datetime:
    """``value`` as an aware UTC datetime (a naive value is taken as UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _require_folder_prefix(prefix: str) -> None:
    """A "folder" listing needs ``""`` (the bucket's top level) or a prefix
    ending in ``/``: S3 would otherwise group a partial name (``proj/ru`` ->
    ``proj/runs/``), which the local backend cannot mirror."""
    if prefix and not prefix.endswith("/"):
        raise ValueError("list_common_prefixes requires a prefix ending in '/'")


class StorageProvider(ABC):
    """Abstract base class for storage operations."""

    @abstractmethod
    async def list_objects(self, prefix: str, bucket: str | None = None) -> list[dict]:
        raise NotImplementedError()

    @abstractmethod
    async def get_object_content(self, key: str, bucket: str | None = None) -> bytes:
        raise NotImplementedError()

    @abstractmethod
    async def stream_object(self, key: str, bucket: str | None = None) -> AsyncGenerator[bytes, None]:
        yield b""
        raise NotImplementedError()

    @abstractmethod
    async def put_object(self, key: str, content: bytes, content_type: str = "application/json", bucket: str | None = None) -> None:
        raise NotImplementedError()

    async def put_object_stream(
        self,
        key: str,
        fileobj: BinaryIO,
        *,
        size: int,
        content_type: str = "application/zip",
        bucket: str | None = None,
    ) -> None:
        """Write ``fileobj`` (from its start) as ``key`` (W22b, ACT-03).

        NOT abstract on purpose: this default reads the file object whole and
        hands it to ``put_object``, so every existing provider double that
        implements only ``put_object`` keeps working (correct for small test
        payloads). The real providers override it to stream: S3 through a
        multipart ``upload_fileobj``, the local provider with a chunked copy.
        ``size`` is the caller's byte count (the overrides do not need it; it
        is part of the contract so a provider can pre-size an upload).
        """
        fileobj.seek(0)
        await self.put_object(key, fileobj.read(), content_type, bucket)

    @abstractmethod
    async def get_presigned_url(self, key: str, expiry: int = 3600, bucket: str | None = None) -> str:
        raise NotImplementedError()

    @abstractmethod
    async def delete_object(self, key: str, bucket: str | None = None) -> None:
        """Delete a single object. Missing objects are a no-op (idempotent —
        the retention purge must be safely re-runnable)."""
        raise NotImplementedError()

    @abstractmethod
    async def delete_prefix(self, prefix: str, bucket: str | None = None) -> int:
        """Delete every object under ``prefix``; returns the number deleted.

        ``prefix`` must be non-empty (an empty/"/" prefix would wipe the
        whole bucket — callers must never get that for free).
        """
        raise NotImplementedError()

    async def list_common_prefixes(self, prefix: str, bucket: str | None = None) -> list[str]:
        """The immediate "sub-folders" of ``prefix`` (W34 STRAT-13), each as a
        full prefix ending in ``/`` (``proj/runs/`` -> ``["proj/runs/12/", ...]``).

        Bounded: S3 pages a ``Delimiter="/"`` listing and keeps only its
        ``CommonPrefixes``; the local backend scans that ONE directory. Neither
        walks or loads the objects below the sub-folders. A missing bucket or
        directory lists as ``[]``. ``prefix`` is ``""`` or ends in ``/``.

        NOT abstract, like ``put_object_stream``: a provider double that never
        lists folders keeps working; the real providers override it.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot list sub-folders")

    async def probe_bucket(self, bucket: str | None = None) -> None:
        """Confirm storage access with a bounded metadata read."""
        raise NotImplementedError(f"{type(self).__name__} cannot probe a bucket")

    async def head_object(self, key: str, bucket: str | None = None) -> ObjectHead | None:
        """The object's ETag, size and last-modified time, or ``None`` when it
        does not exist (W34 STRAT-13). Reads no content. Any other failure
        (access denied, a timeout) raises: "absent" and "could not look" must
        not answer alike. Not abstract, for the reason above."""
        raise NotImplementedError(f"{type(self).__name__} cannot head an object")


def _is_missing_object(exc: Exception) -> bool:
    """True for S3's "no such key" answer to a HEAD or a GET.

    A HEAD response has no body, so botocore reports the bare status (``404``);
    a GET names it (``NoSuchKey``). A missing bucket also answers a HEAD with
    ``404``: for a single-object probe both mean "not there".
    """
    from botocore.exceptions import ClientError  # noqa: PLC0415

    if not isinstance(exc, ClientError):
        return False
    code = str((exc.response or {}).get("Error", {}).get("Code", ""))
    return code in ("404", "NoSuchKey", "NotFound", "NoSuchBucket")


def _is_missing_bucket(exc: Exception) -> bool:
    """True for S3's "bucket does not exist" error.

    An absent bucket is not a failure for a *read*: it holds no objects, so
    the honest answers are ``[]`` and ``0``. Reported live as an HTTP 500 from
    the read-only retention preview, and — worse — as an abort partway through
    an execute-mode purge, after the Mongo deletes had already run.

    Narrow on purpose: AccessDenied, network failures and everything else
    still raise, because "nothing there" and "we could not look" must not
    render identically.
    """
    from botocore.exceptions import ClientError  # noqa: PLC0415

    if not isinstance(exc, ClientError):
        return False
    code = (exc.response or {}).get("Error", {}).get("Code")
    return code in ("NoSuchBucket", "404")


def _require_prefix(prefix: str) -> None:
    """Refuse bucket-wiping prefixes for delete_prefix implementations."""
    if not prefix or not prefix.strip("/").strip():
        raise ValueError("delete_prefix requires a non-empty prefix")


class S3StorageProvider(StorageProvider):
    """S3/MinIO compatible storage provider with connection pooling."""

    def __init__(
        self,
        *,
        endpoint: str | None = None,
        use_ssl: bool | None = None,
        default_bucket: str | None = None,
    ):
        import aioboto3
        from botocore.client import Config

        # Single session reused across all requests — aioboto3 manages the pool internally
        self._session = aioboto3.Session()
        effective_ssl = settings.MINIO_USE_SSL if use_ssl is None else use_ssl
        self._endpoint = f"{'https' if effective_ssl else 'http'}://{endpoint or settings.MINIO_ENDPOINT}"
        self._default_bucket = default_bucket or settings.MINIO_BUCKET_NAME
        self._config = Config(
            signature_version="s3v4",
            max_pool_connections=settings.S3_MAX_POOL_CONNECTIONS,
        )

    def get_client_context(self) -> Any:
        return self._session.client(
            "s3",
            endpoint_url=self._endpoint,
            aws_access_key_id=settings.MINIO_ACCESS_KEY,
            aws_secret_access_key=settings.MINIO_SECRET_KEY,
            config=self._config,
            region_name="us-east-1",
        )

    async def probe_bucket(self, bucket: str | None = None) -> None:
        # Keep the listing operation and prefix used by existing policies.
        # The connection test only needs one response, even on a large bucket.
        async with self.get_client_context() as s3:
            await s3.list_objects_v2(Bucket=bucket or self._default_bucket, Prefix="", MaxKeys=1)

    async def list_objects(self, prefix: str, bucket: str | None = None) -> list[dict]:
        bucket = bucket or self._default_bucket
        objects = []
        try:
            async with self.get_client_context() as s3:
                paginator = s3.get_paginator("list_objects_v2")
                async for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                    for obj in page.get("Contents", []):
                        objects.append(obj)
        except Exception as exc:  # noqa: BLE001 — re-raised unless missing bucket
            if not _is_missing_bucket(exc):
                raise
            logger.debug("list_objects: bucket %s does not exist", bucket)
            return []
        return objects

    async def get_object_content(self, key: str, bucket: str | None = None) -> bytes:
        bucket = bucket or self._default_bucket
        async with self.get_client_context() as s3:
            response = await s3.get_object(Bucket=bucket, Key=key)
            # Same binding rule as stream_object below: hold the StreamingBody
            # proxy rather than whatever ``__aenter__`` hands back. This call
            # returns identical bytes either way -- verified against live MinIO
            # across empty/1B/1MiB/8MiB objects and a missing key -- because a
            # no-argument ``read()`` is valid on ClientResponse too. That is
            # precisely the hazard: the accident holds only while nobody passes
            # a size, and passing one is what broke stream_object for its whole
            # life. Bind the proxy so the next edit cannot reopen it.
            body = response["Body"]
            async with body:
                return cast(bytes, await body.read())

    async def stream_object(self, key: str, bucket: str | None = None) -> AsyncGenerator[bytes, None]:
        bucket = bucket or self._default_bucket
        async with self.get_client_context() as s3:
            response = await s3.get_object(Bucket=bucket, Key=key)
            # ``response["Body"]`` is aiobotocore's StreamingBody, a wrapt proxy
            # supporting ``read(amt)`` and ``iter_chunks``. Its ``__aenter__``
            # returns ``self.__wrapped__.__aenter__()`` -- the bare
            # ``aiohttp.ClientResponse`` -- so ``as stream`` throws the proxy away
            # and leaves an object with neither method (``read(self)``, no
            # ``iter_chunks``). That is what raised TypeError here on every call.
            # Bind the proxy; do not rebind through ``as``.
            body = response["Body"]
            async with body:
                async for chunk in body.iter_chunks(_STREAM_CHUNK_SIZE):
                    yield chunk

    async def put_object(self, key: str, content: bytes, content_type: str = "application/json", bucket: str | None = None) -> None:
        bucket = bucket or self._default_bucket
        async with self.get_client_context() as s3:
            await s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=content,
                ContentType=content_type,
            )

    async def put_object_stream(
        self,
        key: str,
        fileobj: BinaryIO,
        *,
        size: int,
        content_type: str = "application/zip",
        bucket: str | None = None,
    ) -> None:
        """Multipart upload straight from the file object (bounded memory):
        a retention archive may be hundreds of MiB and is never one ``bytes``."""
        bucket = bucket or self._default_bucket
        fileobj.seek(0)
        async with self.get_client_context() as s3:
            await s3.upload_fileobj(
                fileobj, bucket, key, ExtraArgs={"ContentType": content_type},
            )

    async def get_presigned_url(self, key: str, expiry: int = 3600, bucket: str | None = None) -> str:
        bucket = bucket or self._default_bucket
        async with self.get_client_context() as s3:
            return cast(str, await s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": bucket, "Key": key},
                ExpiresIn=expiry,
            ))

    async def delete_object(self, key: str, bucket: str | None = None) -> None:
        bucket = bucket or self._default_bucket
        async with self.get_client_context() as s3:
            # S3 DeleteObject is idempotent — deleting a missing key succeeds.
            await s3.delete_object(Bucket=bucket, Key=key)

    async def delete_prefix(self, prefix: str, bucket: str | None = None) -> int:
        _require_prefix(prefix)
        bucket = bucket or self._default_bucket
        deleted = 0
        try:
            async with self.get_client_context() as s3:
                paginator = s3.get_paginator("list_objects_v2")
                keys: list[str] = []
                async for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                    keys.extend(obj["Key"] for obj in page.get("Contents", []))
                # DeleteObjects caps at 1000 keys per request.
                for i in range(0, len(keys), 1000):
                    batch = keys[i:i + 1000]
                    await s3.delete_objects(
                        Bucket=bucket,
                        Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
                    )
                    deleted += len(batch)
        except Exception as exc:  # noqa: BLE001 — re-raised unless missing bucket
            if not _is_missing_bucket(exc):
                raise
            logger.debug("delete_prefix: bucket %s does not exist", bucket)
            return 0
        return deleted

    async def list_common_prefixes(self, prefix: str, bucket: str | None = None) -> list[str]:
        """A paged ``Delimiter="/"`` listing: only each page's ``CommonPrefixes``
        are kept, never its ``Contents`` (the objects directly at ``prefix``,
        normally none), and nothing below the sub-folders is listed at all."""
        _require_folder_prefix(prefix)
        bucket = bucket or self._default_bucket
        found: list[str] = []
        try:
            async with self.get_client_context() as s3:
                paginator = s3.get_paginator("list_objects_v2")
                async for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
                    found.extend(
                        str(entry["Prefix"]) for entry in page.get("CommonPrefixes", []) if entry.get("Prefix")
                    )
        except Exception as exc:  # noqa: BLE001 — re-raised unless missing bucket
            if not _is_missing_bucket(exc):
                raise
            logger.debug("list_common_prefixes: bucket %s does not exist", bucket)
            return []
        return found

    async def head_object(self, key: str, bucket: str | None = None) -> ObjectHead | None:
        bucket = bucket or self._default_bucket
        try:
            async with self.get_client_context() as s3:
                response = await s3.head_object(Bucket=bucket, Key=key)
        except Exception as exc:  # noqa: BLE001 — re-raised unless the object is absent
            if not _is_missing_object(exc):
                raise
            return None
        return ObjectHead(
            key=key,
            etag=str(response.get("ETag") or "").strip('"'),
            size=int(response.get("ContentLength") or 0),
            last_modified=_aware_utc(response["LastModified"]),
        )


class LocalStorageProvider(StorageProvider):
    """Local file system storage provider."""

    def __init__(self, *, default_bucket: str | None = None):
        self.base_path = Path(settings.LOCAL_STORAGE_PATH).resolve()
        self._default_bucket = default_bucket or settings.MINIO_BUCKET_NAME
        self.base_path.mkdir(parents=True, exist_ok=True)

    def _get_bucket_path(self, bucket: str | None = None) -> Path:
        bucket = bucket or self._default_bucket
        bucket_path = (self.base_path / bucket).resolve()
        try:
            bucket_path.relative_to(self.base_path)
        except ValueError as exc:
            raise ValueError("Invalid storage bucket path") from exc
        return bucket_path

    def _get_full_path(self, key: str, bucket: str | None = None) -> Path:
        bucket_path = self._get_bucket_path(bucket)
        full_path = (bucket_path / key).resolve()
        try:
            full_path.relative_to(bucket_path)
        except ValueError as exc:
            raise ValueError("Invalid storage object path") from exc
        return cast(Path, full_path)

    async def probe_bucket(self, bucket: str | None = None) -> None:
        bucket_dir = self._get_bucket_path(bucket)

        def _probe() -> None:
            try:
                with os.scandir(bucket_dir):
                    return
            except FileNotFoundError:
                # Local storage creates the bucket on first write. A fresh
                # install can read the root before it has uploaded anything.
                with os.scandir(self.base_path):
                    return

        await asyncio.to_thread(_probe)

    async def list_objects(self, prefix: str, bucket: str | None = None) -> list[dict]:
        bucket_dir = self._get_bucket_path(bucket)
        if not bucket_dir.exists():
            return []

        def _list():
            objects = []
            for root, _, files in os.walk(bucket_dir):
                for file in files:
                    full_path = Path(root) / file
                    # Calculate relative key
                    key = full_path.relative_to(bucket_dir).as_posix()
                    if key.startswith(prefix):
                        objects.append({
                            "Key": key,
                            "Size": full_path.stat().st_size,
                            "LastModified": full_path.stat().st_mtime
                        })
            return objects

        return await asyncio.to_thread(_list)

    async def get_object_content(self, key: str, bucket: str | None = None) -> bytes:
        full_path = self._get_full_path(key, bucket)
        if not full_path.exists():
            raise FileNotFoundError(f"Object not found: {key}")

        def _read():
            with open(full_path, "rb") as f:
                return f.read()

        return cast(bytes, await asyncio.to_thread(_read))

    async def stream_object(self, key: str, bucket: str | None = None) -> AsyncGenerator[bytes, None]:
        full_path = self._get_full_path(key, bucket)
        if not full_path.exists():
            raise FileNotFoundError(f"Object not found: {key}")

        f = await asyncio.to_thread(open, full_path, "rb")
        try:
            while True:
                chunk = await asyncio.to_thread(f.read, _STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
        finally:
            await asyncio.to_thread(f.close)

    async def put_object(self, key: str, content: bytes, content_type: str = "application/json", bucket: str | None = None) -> None:
        full_path = self._get_full_path(key, bucket)
        
        def _write():
            full_path.parent.mkdir(parents=True, exist_ok=True)
            with open(full_path, "wb") as f:
                f.write(content)

        await asyncio.to_thread(_write)

    async def put_object_stream(
        self,
        key: str,
        fileobj: BinaryIO,
        *,
        size: int,
        content_type: str = "application/zip",
        bucket: str | None = None,
    ) -> None:
        """Chunked copy (1 MiB) in a worker thread; the traversal guard of
        ``_get_full_path`` applies as for ``put_object``."""
        full_path = self._get_full_path(key, bucket)

        def _copy() -> None:
            full_path.parent.mkdir(parents=True, exist_ok=True)
            fileobj.seek(0)
            with open(full_path, "wb") as f:
                shutil.copyfileobj(fileobj, f, _COPY_CHUNK_SIZE)

        await asyncio.to_thread(_copy)

    async def get_presigned_url(self, key: str, expiry: int = 3600, bucket: str | None = None) -> str:
        # Local storage doesn't really have presigned URLs in the same way,
        # but could return a generic local path or API route representing it.
        # For our ingestion use case, it's rarely used to redirect clients.
        return cast(str, self._get_full_path(key, bucket).as_uri())

    async def delete_object(self, key: str, bucket: str | None = None) -> None:
        # _get_full_path runs the traversal guard — deleting with an
        # unvalidated key would be worse than reading with one.
        full_path = self._get_full_path(key, bucket)

        def _delete():
            if full_path.is_file():
                full_path.unlink()

        await asyncio.to_thread(_delete)

    async def delete_prefix(self, prefix: str, bucket: str | None = None) -> int:
        _require_prefix(prefix)
        # list_objects yields keys RELATIVE to the bucket dir (so a
        # traversal-shaped prefix simply matches nothing); each key is
        # still funneled through the _get_full_path guard before unlink.
        objects = await self.list_objects(prefix, bucket)
        deleted = 0
        for obj in objects:
            full_path = self._get_full_path(obj["Key"], bucket)

            def _delete(p=full_path) -> bool:
                if p.is_file():
                    p.unlink()
                    return True
                return False

            if await asyncio.to_thread(_delete):
                deleted += 1
        return deleted

    async def list_common_prefixes(self, prefix: str, bucket: str | None = None) -> list[str]:
        """``os.scandir`` of the ONE directory ``prefix`` names (sorted, like an
        S3 listing); nothing below it is visited. A symlinked directory is not
        listed (it could lead out of the bucket). Unlike S3, an EMPTY
        sub-directory is listed too: S3 has no folder without an object."""
        _require_folder_prefix(prefix)
        directory = self._get_full_path(prefix, bucket) if prefix else self._get_bucket_path(bucket)

        def _scan() -> list[str]:
            if not directory.is_dir():
                return []
            with os.scandir(directory) as entries:
                names = sorted(entry.name for entry in entries if entry.is_dir(follow_symlinks=False))
            return [f"{prefix}{name}/" for name in names]

        return await asyncio.to_thread(_scan)

    async def head_object(self, key: str, bucket: str | None = None) -> ObjectHead | None:
        # The traversal guard of _get_full_path applies, as for every read.
        full_path = self._get_full_path(key, bucket)

        def _stat() -> ObjectHead | None:
            try:
                info = full_path.stat()
            except (FileNotFoundError, NotADirectoryError):
                return None
            if not stat.S_ISREG(info.st_mode):
                return None
            return ObjectHead(
                key=key,
                etag=f"{info.st_mtime_ns:x}-{info.st_size:x}",
                size=info.st_size,
                last_modified=datetime.fromtimestamp(info.st_mtime, tz=timezone.utc),
            )

        return await asyncio.to_thread(_stat)


@lru_cache(maxsize=16)
def _get_concrete_storage_provider(
    backend_type: str,
    endpoint: str,
    use_ssl: bool,
    default_bucket: str,
) -> StorageProvider:
    if backend_type in ("minio", "s3"):
        return S3StorageProvider(
            endpoint=endpoint,
            use_ssl=use_ssl,
            default_bucket=default_bucket,
        )
    if backend_type == "local":
        return LocalStorageProvider(default_bucket=default_bucket)
    raise ValueError(f"Unknown STORAGE_BACKEND: {backend_type}")


class DynamicStorageProvider(StorageProvider):
    """Resolve shared runtime configuration immediately before each operation."""

    async def _provider(self) -> StorageProvider:
        from app.services.storage_config_service import get_effective_storage_config

        config = await get_effective_storage_config()
        return _get_concrete_storage_provider(
            str(config["storage_backend"]).lower(),
            str(config["minio_endpoint"]),
            bool(config["minio_use_ssl"]),
            str(config["minio_bucket_name"]),
        )

    async def probe_bucket(self, bucket: str | None = None) -> None:
        await (await self._provider()).probe_bucket(bucket)

    async def list_objects(self, prefix: str, bucket: str | None = None) -> list[dict]:
        return await (await self._provider()).list_objects(prefix, bucket)

    async def get_object_content(self, key: str, bucket: str | None = None) -> bytes:
        return await (await self._provider()).get_object_content(key, bucket)

    async def stream_object(self, key: str, bucket: str | None = None) -> AsyncGenerator[bytes, None]:
        async for chunk in (await self._provider()).stream_object(key, bucket):
            yield chunk

    async def put_object(
        self,
        key: str,
        content: bytes,
        content_type: str = "application/json",
        bucket: str | None = None,
    ) -> None:
        await (await self._provider()).put_object(key, content, content_type, bucket)

    async def put_object_stream(
        self,
        key: str,
        fileobj: BinaryIO,
        *,
        size: int,
        content_type: str = "application/zip",
        bucket: str | None = None,
    ) -> None:
        await (await self._provider()).put_object_stream(
            key, fileobj, size=size, content_type=content_type, bucket=bucket,
        )

    async def get_presigned_url(
        self,
        key: str,
        expiry: int = 3600,
        bucket: str | None = None,
    ) -> str:
        return await (await self._provider()).get_presigned_url(key, expiry, bucket)

    async def delete_object(self, key: str, bucket: str | None = None) -> None:
        await (await self._provider()).delete_object(key, bucket)

    async def delete_prefix(self, prefix: str, bucket: str | None = None) -> int:
        return await (await self._provider()).delete_prefix(prefix, bucket)

    async def list_common_prefixes(self, prefix: str, bucket: str | None = None) -> list[str]:
        return await (await self._provider()).list_common_prefixes(prefix, bucket)

    async def head_object(self, key: str, bucket: str | None = None) -> ObjectHead | None:
        return await (await self._provider()).head_object(key, bucket)


@lru_cache(maxsize=1)
def get_storage_provider() -> StorageProvider:
    """Return a singleton proxy backed by the shared runtime config authority."""
    return DynamicStorageProvider()
