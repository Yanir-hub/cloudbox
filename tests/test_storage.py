"""Storage-adapter contracts, using temporary files and stubbed AWS responses."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from botocore.stub import Stubber

from app.storage import LocalStorage, ObjectMissing, S3Storage, StorageError, make_storage


@pytest.fixture
def local_storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(SimpleNamespace(local_storage_path=tmp_path / "objects"))


@pytest.fixture
def s3_storage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> S3Storage:
    # No credential discovery, metadata requests, or real AWS API calls belong
    # in these tests. Presigning is local; every other SDK call uses Stubber.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing-access-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing-secret-key")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing-session-token")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-aws-credentials"))
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    return S3Storage(
        SimpleNamespace(
            s3_bucket="cloudbox-test-bucket",
            aws_region="us-east-1",
            s3_endpoint_url=None,
            upload_ttl_seconds=300,
            download_ttl_seconds=60,
        )
    )


def test_local_upload_preserves_bytes_and_reports_size(local_storage: LocalStorage) -> None:
    content = b"\x00binary\xff\r\n" * 150_000
    stored = local_storage.write("owner/object", io.BytesIO(content), len(content), "text/plain")

    assert local_storage.local_path("owner/object").read_bytes() == content
    assert stored.size_bytes == len(content)
    assert stored.content_type == "text/plain"
    assert stored.version_id is None
    assert local_storage.inspect("owner/object").size_bytes == len(content)
    assert not list(local_storage.root.rglob(".cloudbox-upload-*"))


def test_local_zero_byte_upload(local_storage: LocalStorage) -> None:
    stored = local_storage.write("owner/empty", io.BytesIO(b""), 0, "application/octet-stream")

    assert stored.size_bytes == 0
    assert local_storage.local_path("owner/empty").read_bytes() == b""
    assert local_storage.inspect("owner/empty").size_bytes == 0


@pytest.mark.parametrize("expected_size", [2, 4])
def test_local_rejects_size_mismatch_without_partial_object(
    local_storage: LocalStorage, expected_size: int
) -> None:
    with pytest.raises(StorageError, match="declared size"):
        local_storage.write("owner/object", io.BytesIO(b"abc"), expected_size, "text/plain")

    assert not local_storage.local_path("owner/object").exists()
    assert not list(local_storage.root.rglob(".cloudbox-upload-*"))


def test_local_failed_replacement_preserves_original(local_storage: LocalStorage) -> None:
    local_storage.write("owner/object", io.BytesIO(b"original"), 8, "text/plain")

    with pytest.raises(StorageError):
        local_storage.write("owner/object", io.BytesIO(b"replacement"), 2, "text/plain")

    assert local_storage.local_path("owner/object").read_bytes() == b"original"
    assert not list(local_storage.root.rglob(".cloudbox-upload-*"))


def test_local_successful_replacement_is_complete(local_storage: LocalStorage) -> None:
    local_storage.write("owner/object", io.BytesIO(b"before"), 6, "text/plain")
    local_storage.write("owner/object", io.BytesIO(b"after"), 5, "text/plain")

    assert local_storage.local_path("owner/object").read_bytes() == b"after"
    assert not list(local_storage.root.rglob(".cloudbox-upload-*"))


def test_local_broken_stream_does_not_leave_partial_bytes(local_storage: LocalStorage) -> None:
    class BrokenStream:
        def __init__(self) -> None:
            self.reads = 0

        def read(self, size: int) -> bytes:
            self.reads += 1
            if self.reads == 1:
                return b"partial"
            raise OSError("simulated connection failure")

    with pytest.raises(StorageError, match="could not be written"):
        local_storage.write("owner/object", BrokenStream(), 20, "text/plain")

    assert not local_storage.local_path("owner/object").exists()
    assert not list(local_storage.root.rglob(".cloudbox-upload-*"))


@pytest.mark.parametrize(
    "key",
    [
        "",
        ".",
        "..",
        "../escape",
        "/absolute",
        "C:/outside",
        "safe/../../outside",
        "safe\\..\\outside",
        "safe//object",
        "safe/./object",
        "safe/../object",
        "safe/\x00object",
    ],
)
def test_local_rejects_unsafe_storage_keys(local_storage: LocalStorage, key: str) -> None:
    with pytest.raises(StorageError, match="Invalid storage key"):
        local_storage.local_path(key)


def test_local_delete_is_idempotent(local_storage: LocalStorage) -> None:
    local_storage.write("owner/object", io.BytesIO(b"data"), 4, "text/plain")

    local_storage.delete("owner/object")
    local_storage.delete("owner/object")

    with pytest.raises(ObjectMissing):
        local_storage.inspect("owner/object")


def test_local_upload_authorization_points_to_api(local_storage: LocalStorage) -> None:
    upload = local_storage.upload_form("owner/object", 4, "text/plain", "file-123")

    assert upload["method"] == "PUT"
    assert upload["url"] == "/api/files/file-123/content"
    assert upload["fields"] == {}


@pytest.mark.parametrize("status", [None, "Suspended"])
def test_s3_requires_enabled_versioning(s3_storage: S3Storage, status: str | None) -> None:
    response = {} if status is None else {"Status": status}
    with Stubber(s3_storage.client) as stubber:
        stubber.add_response("get_bucket_versioning", response, {"Bucket": "cloudbox-test-bucket"})
        with pytest.raises(StorageError, match="versioning must be enabled"):
            s3_storage.check()
        stubber.assert_no_pending_responses()


def test_s3_accepts_enabled_versioning(s3_storage: S3Storage) -> None:
    with Stubber(s3_storage.client) as stubber:
        stubber.add_response(
            "get_bucket_versioning",
            {"Status": "Enabled"},
            {"Bucket": "cloudbox-test-bucket"},
        )
        s3_storage.check()
        stubber.assert_no_pending_responses()


def test_s3_inspection_returns_verified_version(s3_storage: S3Storage) -> None:
    with Stubber(s3_storage.client) as stubber:
        stubber.add_response(
            "head_object",
            {"ContentLength": 12, "ContentType": "text/plain", "VersionId": "immutable-v1"},
            {"Bucket": "cloudbox-test-bucket", "Key": "owner/object"},
        )
        stored = s3_storage.inspect("owner/object")
        stubber.assert_no_pending_responses()

    assert stored.size_bytes == 12
    assert stored.content_type == "text/plain"
    assert stored.version_id == "immutable-v1"


@pytest.mark.parametrize("version_id", [None, "null"])
def test_s3_inspection_rejects_unversioned_objects(
    s3_storage: S3Storage, version_id: str | None
) -> None:
    response = {"ContentLength": 4}
    if version_id is not None:
        response["VersionId"] = version_id
    with Stubber(s3_storage.client) as stubber:
        stubber.add_response(
            "head_object", response, {"Bucket": "cloudbox-test-bucket", "Key": "owner/object"}
        )
        with pytest.raises(StorageError, match="no immutable S3 version"):
            s3_storage.inspect("owner/object")
        stubber.assert_no_pending_responses()


def test_s3_inspection_distinguishes_missing_objects(s3_storage: S3Storage) -> None:
    with Stubber(s3_storage.client) as stubber:
        stubber.add_client_error(
            "head_object",
            service_error_code="NoSuchKey",
            http_status_code=404,
            expected_params={"Bucket": "cloudbox-test-bucket", "Key": "owner/missing"},
        )
        with pytest.raises(ObjectMissing):
            s3_storage.inspect("owner/missing")
        stubber.assert_no_pending_responses()


def test_s3_upload_policy_constrains_key_type_and_exact_size(s3_storage: S3Storage) -> None:
    with Stubber(s3_storage.client):
        upload = s3_storage.upload_form("owner/object", 123, "text/plain", "file-123")

    policy = json.loads(base64.b64decode(upload["fields"]["policy"]))
    assert upload["method"] == "POST"
    assert upload["fields"]["key"] == "owner/object"
    assert upload["fields"]["Content-Type"] == "text/plain"
    assert {"key": "owner/object"} in policy["conditions"]
    assert {"Content-Type": "text/plain"} in policy["conditions"]
    assert ["content-length-range", 123, 123] in policy["conditions"]


def test_s3_download_is_pinned_and_forces_safe_attachment(s3_storage: S3Storage) -> None:
    with Stubber(s3_storage.client):
        url = s3_storage.download_url("owner/object", 'résumé "final"\r\n.html', "verified-v1")

    query = parse_qs(urlparse(url).query)
    assert query["versionId"] == ["verified-v1"]
    assert query["response-content-type"] == ["application/octet-stream"]
    disposition = query["response-content-disposition"][0]
    assert disposition.startswith("attachment; filename=\"download\"; filename*=UTF-8''")
    assert "r%C3%A9sum%C3%A9%20%22final%22.html" in disposition
    assert "\r" not in disposition and "\n" not in disposition
    assert query["X-Amz-Expires"] == ["60"]


@pytest.mark.parametrize("version_id", [None, "null"])
def test_s3_download_requires_a_verified_version(
    s3_storage: S3Storage, version_id: str | None
) -> None:
    with pytest.raises(StorageError, match="verified S3 object version"):
        s3_storage.download_url("owner/object", "file.txt", version_id)


def test_s3_delete_filters_prefix_neighbors_and_removes_markers(s3_storage: S3Storage) -> None:
    with Stubber(s3_storage.client) as stubber:
        stubber.add_response(
            "list_object_versions",
            {
                "IsTruncated": False,
                "Versions": [
                    {"Key": "owner/object", "VersionId": "v1"},
                    {"Key": "owner/object-extra", "VersionId": "keep-v1"},
                ],
                "DeleteMarkers": [
                    {"Key": "owner/object", "VersionId": "marker-v2"},
                    {"Key": "owner/object-extra", "VersionId": "keep-marker"},
                ],
            },
            {"Bucket": "cloudbox-test-bucket", "Prefix": "owner/object"},
        )
        stubber.add_response(
            "delete_objects",
            {},
            {
                "Bucket": "cloudbox-test-bucket",
                "Delete": {
                    "Objects": [
                        {"Key": "owner/object", "VersionId": "v1"},
                        {"Key": "owner/object", "VersionId": "marker-v2"},
                    ],
                    "Quiet": True,
                },
            },
        )
        s3_storage.delete("owner/object")
        stubber.assert_no_pending_responses()


def test_s3_delete_continues_through_version_pages(s3_storage: S3Storage) -> None:
    with Stubber(s3_storage.client) as stubber:
        stubber.add_response(
            "list_object_versions",
            {
                "IsTruncated": True,
                "NextKeyMarker": "owner/object",
                "NextVersionIdMarker": "v1",
                "Versions": [{"Key": "owner/object", "VersionId": "v1"}],
            },
            {"Bucket": "cloudbox-test-bucket", "Prefix": "owner/object"},
        )
        stubber.add_response(
            "delete_objects",
            {},
            {
                "Bucket": "cloudbox-test-bucket",
                "Delete": {
                    "Objects": [{"Key": "owner/object", "VersionId": "v1"}],
                    "Quiet": True,
                },
            },
        )
        stubber.add_response(
            "list_object_versions",
            {
                "IsTruncated": False,
                "DeleteMarkers": [{"Key": "owner/object", "VersionId": "marker-v2"}],
            },
            {
                "Bucket": "cloudbox-test-bucket",
                "Prefix": "owner/object",
                "KeyMarker": "owner/object",
                "VersionIdMarker": "v1",
            },
        )
        stubber.add_response(
            "delete_objects",
            {},
            {
                "Bucket": "cloudbox-test-bucket",
                "Delete": {
                    "Objects": [{"Key": "owner/object", "VersionId": "marker-v2"}],
                    "Quiet": True,
                },
            },
        )
        s3_storage.delete("owner/object")
        stubber.assert_no_pending_responses()


def test_s3_delete_surfaces_partial_aws_failures(s3_storage: S3Storage) -> None:
    with Stubber(s3_storage.client) as stubber:
        stubber.add_response(
            "list_object_versions",
            {"Versions": [{"Key": "owner/object", "VersionId": "v1"}]},
            {"Bucket": "cloudbox-test-bucket", "Prefix": "owner/object"},
        )
        stubber.add_response(
            "delete_objects",
            {"Errors": [{"Key": "owner/object", "VersionId": "v1", "Code": "AccessDenied"}]},
            {
                "Bucket": "cloudbox-test-bucket",
                "Delete": {
                    "Objects": [{"Key": "owner/object", "VersionId": "v1"}],
                    "Quiet": True,
                },
            },
        )
        with pytest.raises(StorageError, match="versions could not be deleted"):
            s3_storage.delete("owner/object")
        stubber.assert_no_pending_responses()


def test_s3_deleting_an_absent_key_is_successful(s3_storage: S3Storage) -> None:
    with Stubber(s3_storage.client) as stubber:
        stubber.add_response(
            "list_object_versions",
            {"IsTruncated": False},
            {"Bucket": "cloudbox-test-bucket", "Prefix": "owner/object"},
        )
        s3_storage.delete("owner/object")
        stubber.assert_no_pending_responses()


def test_storage_factory_rejects_unknown_backend() -> None:
    with pytest.raises(StorageError, match="Unsupported storage backend"):
        make_storage(SimpleNamespace(storage_backend="unsupported"))
