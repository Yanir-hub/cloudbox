"""Neon adapter contracts: local presigning and stubbed storage operations."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from app.neon_storage import NeonStorage
from app.storage import ObjectMissing, StorageError

BUCKET = "cloudbox-test"
KEY = "objects/owner/file"
READY_KEY = f"ready/{KEY}"


@pytest.fixture
def neon_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing-access-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing-secret-key")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-aws-credentials"))
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    return NeonStorage(
        SimpleNamespace(
            s3_bucket=BUCKET,
            aws_region="us-east-1",
            s3_endpoint_url="https://storage.example.test",
            upload_ttl_seconds=300,
            download_ttl_seconds=60,
        )
    )


def head_response(size=5, content_type="text/plain"):
    return {"ContentLength": size, "ContentType": content_type, "VersionId": "null"}


def add_missing(stubber, key):
    stubber.add_client_error(
        "head_object",
        service_error_code="404",
        http_status_code=404,
        expected_params={"Bucket": BUCKET, "Key": key},
    )


def test_neon_requires_endpoint_and_bucket():
    with pytest.raises(StorageError, match="S3_BUCKET"):
        NeonStorage(SimpleNamespace(s3_bucket=None))
    with pytest.raises(StorageError, match="S3_ENDPOINT_URL"):
        NeonStorage(SimpleNamespace(s3_bucket=BUCKET, s3_endpoint_url=None))


def test_neon_uses_sigv4_path_addressing_and_sdk_retries(neon_storage):
    config = neon_storage.client.meta.config
    assert config.signature_version == "s3v4"
    assert config.s3["addressing_style"] == "path"
    assert config.retries["mode"] == "standard"
    assert config.connect_timeout == 5
    assert config.read_timeout == 15


def test_check_uses_head_bucket_without_versioning(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        stubber.add_response("head_bucket", {}, {"Bucket": BUCKET})
        neon_storage.check()
        stubber.assert_no_pending_responses()


def test_check_surfaces_inaccessible_bucket(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        stubber.add_client_error(
            "head_bucket",
            service_error_code="AccessDenied",
            http_status_code=403,
            expected_params={"Bucket": BUCKET},
        )
        with pytest.raises(StorageError, match="bucket could not be verified"):
            neon_storage.check()


def test_upload_policy_constrains_staging_key_exact_size_and_type(neon_storage):
    upload = neon_storage.upload_form(KEY, 5, "text/plain", "file")
    assert upload["method"] == "POST"
    assert upload["url"] == f"https://storage.example.test/{BUCKET}"
    assert upload["fields"]["key"] == KEY
    assert upload["headers"] == {}
    policy = json.loads(base64.b64decode(upload["fields"]["policy"]))
    assert {"key": KEY} in policy["conditions"]
    assert {"bucket": BUCKET} in policy["conditions"]
    assert {"Content-Type": "text/plain"} in policy["conditions"]
    assert ["content-length-range", 5, 5] in policy["conditions"]
    assert not any("ready/" in str(condition) for condition in policy["conditions"])


@pytest.mark.parametrize("key", [READY_KEY, "owner/file", "../objects/file", "objects/../file"])
def test_upload_cannot_authorize_snapshot_or_unsafe_keys(neon_storage, key):
    with pytest.raises(StorageError):
        neon_storage.upload_form(key, 5, "text/plain", "file")


def test_upload_rejects_negative_size(neon_storage):
    with pytest.raises(StorageError, match="cannot be negative"):
        neon_storage.upload_form(KEY, -1, "text/plain", "file")


def test_inspect_accepts_null_version_id(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        stubber.add_response("head_object", head_response(), {"Bucket": BUCKET, "Key": KEY})
        result = neon_storage.inspect(KEY)
    assert result.size_bytes == 5
    assert result.content_type == "text/plain"
    assert result.version_id is None


def test_inspect_distinguishes_missing_stage(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        add_missing(stubber, KEY)
        with pytest.raises(ObjectMissing):
            neon_storage.inspect(KEY)


def test_inspect_surfaces_storage_failure(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        stubber.add_client_error(
            "head_object",
            service_error_code="AccessDenied",
            http_status_code=403,
            expected_params={"Bucket": BUCKET, "Key": KEY},
        )
        with pytest.raises(StorageError, match="could not be inspected"):
            neon_storage.inspect(KEY)


def test_promote_creates_then_verifies_server_only_snapshot(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        add_missing(stubber, READY_KEY)
        stubber.add_response(
            "copy_object",
            {},
            {
                "Bucket": BUCKET,
                "Key": READY_KEY,
                "CopySource": {"Bucket": BUCKET, "Key": KEY},
                "MetadataDirective": "REPLACE",
                "ContentType": "text/plain",
            },
        )
        stubber.add_response("head_object", head_response(), {"Bucket": BUCKET, "Key": READY_KEY})
        result = neon_storage.promote(KEY, 5, "text/plain")
        stubber.assert_no_pending_responses()
    assert result.size_bytes == 5
    assert result.version_id is None


def test_promote_reuses_snapshot_after_database_failure(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        # There must be no new copy or staging HEAD in this retry path.
        stubber.add_response("head_object", head_response(), {"Bucket": BUCKET, "Key": READY_KEY})
        assert neon_storage.promote(KEY, 5, "text/plain").size_bytes == 5
        stubber.assert_no_pending_responses()


def test_promote_rejects_incorrect_existing_snapshot_without_replacing_it(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        stubber.add_response(
            "head_object", head_response(size=9), {"Bucket": BUCKET, "Key": READY_KEY}
        )
        with pytest.raises(StorageError, match="does not match its declared size"):
            neon_storage.promote(KEY, 5, "text/plain")
        stubber.assert_no_pending_responses()


def test_promote_checks_size_after_copy(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        add_missing(stubber, READY_KEY)
        stubber.add_response(
            "copy_object",
            {},
            {
                "Bucket": BUCKET,
                "Key": READY_KEY,
                "CopySource": {"Bucket": BUCKET, "Key": KEY},
                "MetadataDirective": "REPLACE",
                "ContentType": "text/plain",
            },
        )
        stubber.add_response(
            "head_object", head_response(size=9), {"Bucket": BUCKET, "Key": READY_KEY}
        )
        with pytest.raises(StorageError, match="does not match its declared size"):
            neon_storage.promote(KEY, 5, "text/plain")


def test_promote_surfaces_copy_failure(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        add_missing(stubber, READY_KEY)
        stubber.add_client_error(
            "copy_object",
            service_error_code="AccessDenied",
            http_status_code=403,
            expected_params={
                "Bucket": BUCKET,
                "Key": READY_KEY,
                "CopySource": {"Bucket": BUCKET, "Key": KEY},
                "MetadataDirective": "REPLACE",
                "ContentType": "text/plain",
            },
        )
        with pytest.raises(StorageError, match="snapshot could not be created"):
            neon_storage.promote(KEY, 5, "text/plain")


def test_promote_rejects_negative_size_before_storage_call(neon_storage):
    with Stubber(neon_storage.client):
        with pytest.raises(StorageError, match="cannot be negative"):
            neon_storage.promote(KEY, -1, "text/plain")


def test_download_uses_snapshot_without_version_and_forces_attachment(neon_storage):
    url = neon_storage.download_url(KEY, 'report "\r\n雪.txt', "ignored-version")
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    assert parsed.path == f"/{BUCKET}/{READY_KEY}"
    assert "versionId" not in params
    assert params["response-content-type"] == ["application/octet-stream"]
    assert params["X-Amz-Expires"] == ["60"]
    disposition = params["response-content-disposition"][0]
    assert disposition.startswith("attachment;")
    assert "filename*=UTF-8''" in disposition
    assert "\r" not in disposition and "\n" not in disposition


def test_delete_removes_stage_and_snapshot_idempotently(neon_storage):
    params = {
        "Bucket": BUCKET,
        "Delete": {"Objects": [{"Key": KEY}, {"Key": READY_KEY}], "Quiet": True},
    }
    with Stubber(neon_storage.client) as stubber:
        stubber.add_response("delete_objects", {}, params)
        stubber.add_response("delete_objects", {}, params)
        neon_storage.delete(KEY)
        neon_storage.delete(KEY)
        stubber.assert_no_pending_responses()


def test_delete_surfaces_partial_failure(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        stubber.add_response(
            "delete_objects",
            {"Errors": [{"Key": READY_KEY, "Code": "AccessDenied", "Message": "denied"}]},
            {
                "Bucket": BUCKET,
                "Delete": {"Objects": [{"Key": KEY}, {"Key": READY_KEY}], "Quiet": True},
            },
        )
        with pytest.raises(StorageError, match="Some Neon objects"):
            neon_storage.delete(KEY)


def test_delete_surfaces_service_failure(neon_storage):
    with Stubber(neon_storage.client) as stubber:
        stubber.add_client_error(
            "delete_objects",
            service_error_code="SlowDown",
            http_status_code=503,
            expected_params={
                "Bucket": BUCKET,
                "Delete": {"Objects": [{"Key": KEY}, {"Key": READY_KEY}], "Quiet": True},
            },
        )
        with pytest.raises(StorageError, match="could not be deleted"):
            neon_storage.delete(KEY)


def test_replayed_staging_upload_never_replaces_completed_snapshot(neon_storage):
    class FakeClient:
        def __init__(self):
            self.objects = {KEY: b"first"}
            self.copies = 0
            self.download_key = None

        def head_object(self, Bucket, Key):
            if Key not in self.objects:
                raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
            return {"ContentLength": len(self.objects[Key]), "ContentType": "text/plain"}

        def copy_object(self, Bucket, Key, CopySource, MetadataDirective, ContentType):
            self.copies += 1
            self.objects[Key] = self.objects[CopySource["Key"]]
            return {}

        def generate_presigned_url(self, method, Params, ExpiresIn):
            self.download_key = Params["Key"]
            return "https://storage.example.test/download"

    fake = FakeClient()
    neon_storage.client = fake
    neon_storage.promote(KEY, 5, "text/plain")
    fake.objects[KEY] = b"later"
    neon_storage.promote(KEY, 5, "text/plain")
    neon_storage.download_url(KEY, "notes.txt", None)
    assert fake.copies == 1
    assert fake.download_key == READY_KEY
    assert fake.objects[READY_KEY] == b"first"
    assert fake.objects[KEY] == b"later"
