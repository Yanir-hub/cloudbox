"""Neon object storage with a server-only snapshot for each completed upload.

Neon does not provide the enforced object versioning used by the AWS adapter.
Uploads therefore target staging keys under ``objects/``; only the backend
copies a verified upload into ``ready/objects/``. Replaying an upload form can
change the staging object, but cannot replace an already completed snapshot.
Staging and ready objects remain until deletion, so a completed file uses up
to twice its size in storage. The caller must serialize promotion and deletion
using the file's database row lock, and keep durable deletion tombstones.
"""

from __future__ import annotations

from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.storage import (
    ObjectMissing,
    StorageError,
    StoredObject,
    _attachment_header,
    _validated_key,
)


def _staging_key(key: str) -> str:
    key = _validated_key(key)
    if not key.startswith("objects/"):
        raise StorageError("Neon uploads must use a staging object key.")
    return key


def _ready_key(key: str) -> str:
    return _validated_key(f"ready/{_staging_key(key)}")


class NeonStorage:
    """Private S3-compatible storage without relying on object version IDs."""

    def __init__(self, settings: Any) -> None:
        self.bucket = settings.s3_bucket
        if not self.bucket:
            raise StorageError("S3_BUCKET is required for Neon storage.")
        if not settings.s3_endpoint_url:
            raise StorageError("S3_ENDPOINT_URL is required for Neon storage.")
        self.upload_ttl_seconds = settings.upload_ttl_seconds
        self.download_ttl_seconds = settings.download_ttl_seconds
        self.client = boto3.client(
            "s3",
            region_name=settings.aws_region,
            endpoint_url=settings.s3_endpoint_url,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"mode": "standard", "max_attempts": 3},
                connect_timeout=5,
                read_timeout=15,
            ),
        )

    def check(self) -> None:
        """Check bucket access without requiring unsupported versioning."""
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except (BotoCoreError, ClientError) as exc:
            raise StorageError("The Neon bucket could not be verified.") from exc

    def upload_form(
        self, key: str, size_bytes: int, content_type: str, file_id: str
    ) -> dict[str, Any]:
        key = _staging_key(key)
        # Validate the derived snapshot key before creating any authorization.
        _ready_key(key)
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

    def _inspect_object(self, key: str) -> StoredObject:
        try:
            result = self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code")) in {
                "404",
                "NoSuchKey",
                "NotFound",
            }:
                raise ObjectMissing("The uploaded object does not exist.") from exc
            raise StorageError("The Neon object could not be inspected.") from exc
        except BotoCoreError as exc:
            raise StorageError("The Neon object could not be inspected.") from exc
        return StoredObject(
            size_bytes=int(result["ContentLength"]),
            content_type=result.get("ContentType", "application/octet-stream"),
            version_id=None,
        )

    def inspect(self, key: str) -> StoredObject:
        return self._inspect_object(_staging_key(key))

    def promote(self, key: str, expected_size: int, content_type: str) -> StoredObject:
        """Create one backend-only snapshot, preserving it across DB retries.

        An existing snapshot may be the result of a successful copy followed by
        a failed metadata commit. Never replace it with a newer staging upload.
        The caller holds the row lock for this entire operation.
        """
        key = _staging_key(key)
        ready_key = _ready_key(key)
        if expected_size < 0:
            raise StorageError("The expected object size cannot be negative.")
        try:
            stored = self._inspect_object(ready_key)
        except ObjectMissing:
            try:
                self.client.copy_object(
                    Bucket=self.bucket,
                    Key=ready_key,
                    CopySource={"Bucket": self.bucket, "Key": key},
                    MetadataDirective="REPLACE",
                    ContentType=content_type,
                )
            except (BotoCoreError, ClientError) as exc:
                raise StorageError("The completed Neon snapshot could not be created.") from exc
            stored = self._inspect_object(ready_key)
        if stored.size_bytes != expected_size:
            raise StorageError("The completed Neon snapshot does not match its declared size.")
        return stored

    def download_url(self, key: str, name: str, version_id: str | None) -> str:
        try:
            return self.client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self.bucket,
                    "Key": _ready_key(key),
                    "ResponseContentDisposition": _attachment_header(name),
                    "ResponseContentType": "application/octet-stream",
                },
                ExpiresIn=self.download_ttl_seconds,
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageError("Download authorization could not be created.") from exc

    def delete(self, key: str) -> None:
        key = _staging_key(key)
        try:
            result = self.client.delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": key}, {"Key": _ready_key(key)}], "Quiet": True},
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageError("The Neon objects could not be deleted.") from exc
        if result.get("Errors"):
            raise StorageError("Some Neon objects could not be deleted.")
