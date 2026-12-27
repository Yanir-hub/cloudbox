"""Object-storage adapters used by the file lifecycle service.

The local adapter makes a checkout usable without AWS credentials.  The S3
adapter keeps file bytes out of the API process and pins downloads to the
version verified at upload completion.
"""

from __future__ import annotations

import os
import tempfile
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError


class StorageError(Exception):
    """An object-storage operation failed or violated a storage invariant."""


class ObjectMissing(StorageError):
    """The requested object has not been uploaded or no longer exists."""


@dataclass(frozen=True)
class StoredObject:
    size_bytes: int
    content_type: str
    version_id: str | None = None


def _validated_key(key: str) -> str:
    """Reject paths that cannot be safely shared by local and S3 adapters."""

    if not isinstance(key, str) or not key or len(key) > 1024:
        raise StorageError("Invalid storage key.")
    if "\\" in key or ":" in key or "\x00" in key:
        raise StorageError("Invalid storage key.")
    parts = key.split("/")
    if PurePosixPath(key).is_absolute() or any(part in ("", ".", "..") for part in parts):
        raise StorageError("Invalid storage key.")
    return key


def _attachment_header(name: str) -> str:
    # The ASCII fallback is intentionally fixed.  The RFC 5987 value preserves
    # the display name without letting quotes or line breaks alter headers.
    safe_name = name.replace("\r", "").replace("\n", "").replace("\x00", "")
    return f"attachment; filename=\"download\"; filename*=UTF-8''{quote(safe_name, safe='')}"


class LocalStorage:
    """Filesystem storage for development, with bounded, atomic writes."""

    def __init__(self, settings: Any) -> None:
        self.root = Path(settings.local_storage_path).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._locks: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()
        self._locks_guard = threading.Lock()

    def _lock_for(self, key: str) -> Any:
        with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def check(self) -> None:
        """Fail early if the configured object directory is unavailable."""

        if not self.root.is_dir():
            raise StorageError("The local object directory is unavailable.")

    def local_path(self, key: str) -> Path:
        _validated_key(key)
        candidate = self.root.joinpath(*key.split("/")).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise StorageError("Invalid storage key.") from exc
        if candidate == self.root:
            raise StorageError("Invalid storage key.")
        return candidate

    def upload_form(
        self, key: str, size_bytes: int, content_type: str, file_id: str
    ) -> dict[str, Any]:
        _validated_key(key)
        return {
            "method": "PUT",
            "url": f"/api/files/{file_id}/content",
            "fields": {},
            "headers": {"Content-Type": "application/octet-stream"},
        }

    def write(
        self, key: str, source: BinaryIO, expected_size: int, content_type: str
    ) -> StoredObject:
        if expected_size < 0:
            raise StorageError("The expected object size cannot be negative.")
        destination = self.local_path(key)
        with self._lock_for(key):
            temporary_path: Path | None = None
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                descriptor, temporary_name = tempfile.mkstemp(
                    prefix=".cloudbox-upload-", dir=destination.parent
                )
                temporary_path = Path(temporary_name)
                size = 0
                with os.fdopen(descriptor, "wb") as output:
                    while chunk := source.read(1024 * 1024):
                        if not isinstance(chunk, (bytes, bytearray, memoryview)):
                            raise StorageError("The upload stream must contain bytes.")
                        size += len(chunk)
                        if size > expected_size:
                            raise StorageError("The uploaded file exceeds its declared size.")
                        output.write(chunk)
                    if size != expected_size:
                        raise StorageError("The uploaded file does not match its declared size.")
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary_path, destination)
                return StoredObject(size_bytes=size, content_type=content_type)
            except OSError as exc:
                raise StorageError("The local object could not be written.") from exc
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)

    def inspect(self, key: str) -> StoredObject:
        path = self.local_path(key)
        with self._lock_for(key):
            try:
                if not path.is_file():
                    raise ObjectMissing("The uploaded object does not exist.")
                return StoredObject(
                    size_bytes=path.stat().st_size,
                    content_type="application/octet-stream",
                )
            except FileNotFoundError as exc:
                raise ObjectMissing("The uploaded object does not exist.") from exc
            except OSError as exc:
                raise StorageError("The local object could not be inspected.") from exc

    def delete(self, key: str) -> None:
        path = self.local_path(key)
        with self._lock_for(key):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                raise StorageError("The local object could not be deleted.") from exc


class S3Storage:
    """Private, versioned S3 storage using the SDK credential provider chain."""

    def __init__(self, settings: Any) -> None:
        self.bucket = settings.s3_bucket
        if not self.bucket:
            raise StorageError("S3_BUCKET is required for S3 storage.")
        self.upload_ttl_seconds = settings.upload_ttl_seconds
        self.download_ttl_seconds = settings.download_ttl_seconds
        self.client = boto3.client(
            "s3",
            region_name=settings.aws_region,
            endpoint_url=settings.s3_endpoint_url or None,
            config=Config(
                signature_version="s3v4",
                retries={"mode": "standard", "max_attempts": 3},
                connect_timeout=5,
                read_timeout=15,
            ),
        )

    def check(self) -> None:
        try:
            status = self.client.get_bucket_versioning(Bucket=self.bucket).get("Status")
        except (BotoCoreError, ClientError) as exc:
            raise StorageError("The S3 bucket configuration could not be verified.") from exc
        if status != "Enabled":
            raise StorageError("S3 bucket versioning must be enabled.")

    def upload_form(
        self, key: str, size_bytes: int, content_type: str, file_id: str
    ) -> dict[str, Any]:
        _validated_key(key)
        if size_bytes < 0:
            raise StorageError("The expected object size cannot be negative.")
        try:
            form = self.client.generate_presigned_post(
                Bucket=self.bucket,
                Key=key,
                Fields={"Content-Type": content_type},
                Conditions=[
                    {"Content-Type": content_type},
                    ["content-length-range", size_bytes, size_bytes],
                ],
                ExpiresIn=self.upload_ttl_seconds,
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageError("Upload authorization could not be created.") from exc
        return {"method": "POST", "url": form["url"], "fields": form["fields"], "headers": {}}

    def inspect(self, key: str) -> StoredObject:
        _validated_key(key)
        try:
            result = self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code")) in {
                "404",
                "NoSuchKey",
                "NotFound",
                "NoSuchVersion",
            }:
                raise ObjectMissing("The uploaded object does not exist.") from exc
            raise StorageError("The S3 object could not be inspected.") from exc
        except BotoCoreError as exc:
            raise StorageError("The S3 object could not be inspected.") from exc
        version_id = result.get("VersionId")
        if not version_id or version_id == "null":
            raise StorageError("The uploaded object has no immutable S3 version.")
        return StoredObject(
            size_bytes=int(result["ContentLength"]),
            content_type=result.get("ContentType", "application/octet-stream"),
            version_id=version_id,
        )

    def download_url(self, key: str, name: str, version_id: str | None) -> str:
        _validated_key(key)
        if not version_id or version_id == "null":
            raise StorageError("A verified S3 object version is required for download.")
        try:
            return self.client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self.bucket,
                    "Key": key,
                    "VersionId": version_id,
                    "ResponseContentDisposition": _attachment_header(name),
                    "ResponseContentType": "application/octet-stream",
                },
                ExpiresIn=self.download_ttl_seconds,
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageError("Download authorization could not be created.") from exc

    def delete(self, key: str) -> None:
        """Permanently remove every version and delete marker for one exact key.

        The caller retains DELETING metadata until upload authorization expires,
        so an outstanding POST cannot resurrect a file after final cleanup.
        """

        _validated_key(key)
        try:
            paginator = self.client.get_paginator("list_object_versions")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=key):
                objects = [
                    {"Key": entry["Key"], "VersionId": entry["VersionId"]}
                    for entry in page.get("Versions", []) + page.get("DeleteMarkers", [])
                    if entry["Key"] == key
                ]
                for offset in range(0, len(objects), 1000):
                    result = self.client.delete_objects(
                        Bucket=self.bucket,
                        Delete={"Objects": objects[offset : offset + 1000], "Quiet": True},
                    )
                    if result.get("Errors"):
                        raise StorageError("Some S3 object versions could not be deleted.")
        except (BotoCoreError, ClientError) as exc:
            raise StorageError("The S3 object could not be deleted.") from exc


def make_storage(settings: Any):
    if settings.storage_backend == "local":
        return LocalStorage(settings)
    if settings.storage_backend == "s3":
        return S3Storage(settings)
    if settings.storage_backend == "neon":
        from app.neon_storage import NeonStorage

        return NeonStorage(settings)
    raise StorageError("Unsupported storage backend.")
