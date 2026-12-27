"""S3 lifecycle integration tests with an independent in-memory object store."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.lifecycle import cleanup_once
from app.models import DeletedObject, FileRecord, now
from app.storage import ObjectMissing, StorageError, StoredObject
from tests.conftest import register, start_upload


class FakeS3Storage:
    """Model versioned objects without implementing or calling the AWS SDK."""

    def __init__(self) -> None:
        self.objects: dict[str, list[StoredObject]] = {}
        self.inspect_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.download_calls: list[tuple[str, str, str | None]] = []
        self.deletion_outage = False

    def upload_form(self, key, size_bytes, content_type, file_id):
        return {
            "method": "POST",
            "url": "https://storage.invalid/upload",
            "fields": {"key": key},
            "headers": {},
        }

    def put(self, key: str, size_bytes: int = 5, version_id: str = "version-1") -> None:
        self.objects.setdefault(key, []).append(StoredObject(size_bytes, "text/plain", version_id))

    def inspect(self, key: str) -> StoredObject:
        self.inspect_calls.append(key)
        if not self.objects.get(key):
            raise ObjectMissing("Not uploaded")
        return self.objects[key][-1]

    def download_url(self, key: str, name: str, version_id: str | None) -> str:
        self.download_calls.append((key, name, version_id))
        return f"https://storage.invalid/download?versionId={version_id}"

    def delete(self, key: str) -> None:
        self.delete_calls.append(key)
        if self.deletion_outage:
            raise StorageError("Simulated storage outage")
        self.objects.pop(key, None)


@pytest.fixture
def fake_s3(client, application):
    # Depend on the client fixture so local startup/checks finish before the
    # adapter swap. These tests never initialize a boto3 client or contact AWS.
    storage = FakeS3Storage()
    application.state.storage = storage
    application.state.settings.storage_backend = "s3"
    application.state.settings.upload_grace_seconds = 120
    return storage


def create_s3_file(client, application, storage):
    headers = register(client)
    upload = start_upload(client, headers)
    file_id = upload["file"]["id"]
    key = upload["upload"]["fields"]["key"]
    storage.put(key)
    response = client.post(f"/api/files/{file_id}/complete", headers=headers)
    assert response.status_code == 200, response.text
    return headers, file_id, key


def expire_upload(application, file_id):
    with application.state.session_factory() as db:
        file = db.get(FileRecord, file_id)
        file.upload_expires_at = now() - timedelta(
            seconds=application.state.settings.upload_grace_seconds + 1
        )
        db.commit()


def test_s3_deletion_waits_for_expiry_then_preserves_cleanup_intent(client, application, fake_s3):
    headers, file_id, key = create_s3_file(client, application, fake_s3)
    path = f"/api/files/{file_id}"

    assert client.delete(path, headers=headers).status_code == 202
    assert client.delete(path, headers=headers).status_code == 202
    assert key not in fake_s3.objects
    assert client.post(f"{path}/complete", headers=headers).status_code == 409
    assert client.post(f"{path}/download", headers=headers).status_code == 409
    with application.state.session_factory() as db:
        assert db.get(FileRecord, file_id).status == "DELETING"
        assert db.get(DeletedObject, key) is None

    expire_upload(application, file_id)
    result = cleanup_once(application)

    assert result["cleaned"] == 1
    assert client.get("/api/files").json()["total"] == 0
    assert client.delete(path, headers=headers).status_code == 204
    with application.state.session_factory() as db:
        assert db.get(FileRecord, file_id) is None
        assert db.get(DeletedObject, key) is not None


def test_s3_late_uploads_are_reaped_after_file_metadata_is_gone(client, application, fake_s3):
    headers, file_id, key = create_s3_file(client, application, fake_s3)
    expire_upload(application, file_id)
    assert client.delete(f"/api/files/{file_id}", headers=headers).status_code == 204

    # Simulate a transfer that started while authorized but finished after the
    # grace period and after the normal file row was permanently removed.
    fake_s3.put(key, version_id="late-version-2")
    assert key in fake_s3.objects
    cleanup_once(application)
    assert key not in fake_s3.objects

    # The durable intent survives successful sweeps, including one with no
    # object present, so still-later arrivals are also discovered.
    cleanup_once(application)
    fake_s3.put(key, version_id="even-later-version-3")
    cleanup_once(application)
    assert key not in fake_s3.objects
    with application.state.session_factory() as db:
        assert db.get(FileRecord, file_id) is None
        assert db.get(DeletedObject, key) is not None


def test_s3_deletion_outage_keeps_file_state_until_retry_succeeds(client, application, fake_s3):
    headers, file_id, key = create_s3_file(client, application, fake_s3)
    expire_upload(application, file_id)
    fake_s3.deletion_outage = True

    assert client.delete(f"/api/files/{file_id}", headers=headers).status_code == 202
    assert cleanup_once(application)["pending"] == 1
    assert key in fake_s3.objects
    with application.state.session_factory() as db:
        assert db.get(FileRecord, file_id).status == "DELETING"
        assert db.get(DeletedObject, key) is None

    fake_s3.deletion_outage = False
    assert cleanup_once(application)["cleaned"] == 1
    assert key not in fake_s3.objects
    with application.state.session_factory() as db:
        assert db.get(FileRecord, file_id) is None
        assert db.get(DeletedObject, key) is not None


def test_s3_tombstone_survives_a_later_storage_outage(client, application, fake_s3):
    headers, file_id, key = create_s3_file(client, application, fake_s3)
    expire_upload(application, file_id)
    assert client.delete(f"/api/files/{file_id}", headers=headers).status_code == 204
    fake_s3.put(key, version_id="late-version")
    fake_s3.deletion_outage = True

    cleanup_once(application)
    assert key in fake_s3.objects
    with application.state.session_factory() as db:
        assert db.get(DeletedObject, key) is not None

    fake_s3.deletion_outage = False
    cleanup_once(application)
    assert key not in fake_s3.objects
    with application.state.session_factory() as db:
        assert db.get(DeletedObject, key) is not None


def test_s3_duplicate_completion_preserves_the_verified_version(client, application, fake_s3):
    headers, file_id, key = create_s3_file(client, application, fake_s3)
    assert fake_s3.inspect_calls == [key]
    fake_s3.put(key, version_id="replayed-upload-version-2")

    repeated = client.post(f"/api/files/{file_id}/complete", headers=headers)

    assert repeated.status_code == 200
    assert repeated.json()["status"] == "READY"
    assert fake_s3.inspect_calls == [key]
    with application.state.session_factory() as db:
        assert db.get(FileRecord, file_id).version_id == "version-1"
    download = client.post(f"/api/files/{file_id}/download", headers=headers)
    assert download.status_code == 200
    assert fake_s3.download_calls == [(key, "notes.txt", "version-1")]
    assert download.json()["url"].endswith("versionId=version-1")


def test_s3_completion_does_not_accept_an_object_of_the_wrong_size(client, application, fake_s3):
    headers = register(client)
    upload = start_upload(client, headers)
    file_id = upload["file"]["id"]
    key = upload["upload"]["fields"]["key"]
    fake_s3.put(key, size_bytes=99, version_id="wrong-size-version")

    response = client.post(f"/api/files/{file_id}/complete", headers=headers)

    assert response.status_code == 409
    with application.state.session_factory() as db:
        file = db.get(FileRecord, file_id)
        assert file.status == "PENDING"
        assert file.version_id is None
    fake_s3.put(key, size_bytes=5, version_id="correct-size-version")
    assert client.post(f"/api/files/{file_id}/complete", headers=headers).status_code == 200
    with application.state.session_factory() as db:
        assert db.get(FileRecord, file_id).version_id == "correct-size-version"


def test_s3_tombstone_batches_rotate_instead_of_starving_later_keys(client, application, fake_s3):
    old_time = now() - timedelta(days=1)
    with application.state.session_factory() as db:
        for number in range(101):
            key = f"deleted/object-{number:03d}"
            db.add(
                DeletedObject(
                    storage_key=key,
                    created_at=old_time,
                    last_checked_at=old_time,
                )
            )
            fake_s3.put(key)
        db.commit()

    cleanup_once(application)
    assert len(fake_s3.objects) == 1
    cleanup_once(application)
    assert fake_s3.objects == {}
    with application.state.session_factory() as db:
        assert len(db.scalars(select(DeletedObject)).all()) == 101
