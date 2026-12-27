"""Bound the public demo without locking existing users out of their accounts."""

import os
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from app.config import Settings
from app.lifecycle import cleanup_once
from app.models import DeletedObject, FileRecord, LoginSession, User, now
from app.storage import ObjectMissing, StorageError, StoredObject
from tests.conftest import csrf, register, start_upload


@pytest.fixture(autouse=True)
def isolated_settings_environment(monkeypatch):
    setting_names = {name.casefold() for name in Settings.model_fields}
    for name in tuple(os.environ):
        if name.casefold() in setting_names:
            monkeypatch.delenv(name)


def test_registration_cap_rejects_new_users_without_replacing_the_session(client, application):
    application.state.settings.max_users = 1
    register(client)
    original_user = client.get("/api/auth/session").json()["user"]
    with application.state.session_factory() as db:
        session_count = db.scalar(select(func.count()).select_from(LoginSession))

    response = client.post(
        "/api/auth/register",
        json={"email": "bob@example.com", "password": "long-password-123"},
        headers=csrf(client),
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "registration_full"
    assert client.get("/api/auth/session").json()["user"] == original_user
    with application.state.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(User)) == 1
        assert db.scalar(select(func.count()).select_from(LoginSession)) == session_count


def test_existing_user_can_sign_in_after_the_registration_cap_is_reached(client, application):
    application.state.settings.max_users = 1
    headers = register(client)
    assert client.post("/api/auth/logout", headers=headers).status_code == 200

    response = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "long-password-123"},
        headers=csrf(client),
    )

    assert response.status_code == 200
    assert response.json()["user"]["email"] == "alice@example.com"
    assert client.get("/api/files").status_code == 200


def test_zero_user_cap_leaves_local_registration_unlimited(client, application):
    application.state.settings.max_users = 0
    register(client)
    register(client, email="bob@example.com")

    with application.state.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(User)) == 2


def test_duplicate_email_still_returns_conflict_below_the_registration_cap(client, application):
    application.state.settings.max_users = 3
    register(client)

    response = client.post(
        "/api/auth/register",
        json={"email": "ALICE@example.com", "password": "long-password-123"},
        headers=csrf(client),
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_unavailable"
    with application.state.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(User)) == 1


def neon_production_settings(**overrides):
    values = {
        "app_env": "production",
        "secret_key": "unique-production-test-secret-at-least-32-characters",
        "database_url": "postgresql+psycopg://user:password@database/cloudbox",
        "storage_backend": "neon",
        "s3_bucket": "private-cloudbox-test",
        "s3_endpoint_url": "https://storage.example.com",
        "cookie_secure": True,
        "public_base_url": "https://cloudbox.example.com",
        "render_external_hostname": None,
        "max_users": 20,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_neon_production_settings_accept_a_private_storage_endpoint_without_connecting():
    settings = neon_production_settings()

    assert settings.storage_backend == "neon"
    assert settings.s3_endpoint_url == "https://storage.example.com"
    assert settings.max_users == 20


def test_neon_storage_requires_its_endpoint():
    with pytest.raises(ValidationError, match="S3_ENDPOINT_URL"):
        neon_production_settings(s3_endpoint_url=None)


def test_user_cap_cannot_be_negative():
    with pytest.raises(ValidationError, match="max_users"):
        neon_production_settings(max_users=-1)


class FakeNeonStorage:
    """Exercise the API's Neon branch without boto3, credentials, or network I/O."""

    def __init__(self):
        self.objects = {}
        self.promotions = []
        self.downloads = []
        self.fail_promotion = False

    def upload_form(self, key, size_bytes, content_type, file_id):
        return {
            "method": "POST",
            "url": "https://storage.example.com/uploads",
            "fields": {"key": key},
            "headers": {},
        }

    def inspect(self, key):
        if key not in self.objects:
            raise ObjectMissing("No staged object")
        return StoredObject(len(self.objects[key]), "text/plain")

    def promote(self, key, expected_size, content_type):
        self.promotions.append(key)
        if self.fail_promotion:
            raise StorageError("Simulated promotion outage")
        final_key = f"ready/{key}"
        self.objects.setdefault(final_key, self.objects[key])
        return StoredObject(len(self.objects[final_key]), content_type)

    def download_url(self, key, name, version_id):
        self.downloads.append((key, name, version_id))
        return f"https://storage.example.com/ready/{key}?signed=example"

    def delete(self, key):
        self.objects.pop(key, None)
        self.objects.pop(f"ready/{key}", None)


@pytest.fixture
def neon_storage(application, client):
    storage = FakeNeonStorage()
    application.state.storage = storage
    application.state.settings.storage_backend = "neon"
    return storage


def test_neon_completion_promotes_once_and_downloads_the_accepted_copy(client, neon_storage):
    headers = register(client)
    upload = start_upload(client, headers)
    key = upload["upload"]["fields"]["key"]
    file_id = upload["file"]["id"]
    neon_storage.objects[key] = b"hello"

    response = client.post(f"/api/files/{file_id}/complete", headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == "READY"
    assert neon_storage.promotions == [key]
    neon_storage.objects[key] = b"other"  # Replay the still-valid staging authorization.
    assert client.post(f"/api/files/{file_id}/complete", headers=headers).status_code == 200
    assert neon_storage.promotions == [key]
    assert neon_storage.objects[f"ready/{key}"] == b"hello"
    download = client.post(f"/api/files/{file_id}/download", headers=headers)
    assert download.status_code == 200
    assert download.json()["url"].startswith(f"https://storage.example.com/ready/{key}?")
    assert neon_storage.downloads == [(key, "notes.txt", None)]


def test_neon_promotion_failure_keeps_the_upload_pending_for_retry(client, neon_storage):
    headers = register(client)
    upload = start_upload(client, headers)
    key = upload["upload"]["fields"]["key"]
    file_id = upload["file"]["id"]
    neon_storage.objects[key] = b"hello"
    neon_storage.fail_promotion = True

    response = client.post(f"/api/files/{file_id}/complete", headers=headers)

    assert response.status_code == 503
    assert client.get("/api/files").json()["items"][0]["status"] == "PENDING"
    assert client.post(f"/api/files/{file_id}/download", headers=headers).status_code == 409
    neon_storage.fail_promotion = False
    assert (
        client.post(f"/api/files/{file_id}/complete", headers=headers).json()["status"] == "READY"
    )


def test_neon_deletion_tombstone_cleans_a_late_staging_upload(client, application, neon_storage):
    headers = register(client)
    upload = start_upload(client, headers)
    key = upload["upload"]["fields"]["key"]
    file_id = upload["file"]["id"]
    neon_storage.objects[key] = b"hello"
    assert client.post(f"/api/files/{file_id}/complete", headers=headers).status_code == 200

    assert client.delete(f"/api/files/{file_id}", headers=headers).status_code == 202
    assert key not in neon_storage.objects
    assert f"ready/{key}" not in neon_storage.objects
    with application.state.session_factory() as db:
        record = db.get(FileRecord, file_id)
        record.upload_expires_at = now() - timedelta(seconds=1)
        db.commit()

    assert cleanup_once(application)["cleaned"] == 1
    with application.state.session_factory() as db:
        assert db.get(FileRecord, file_id) is None
        assert db.get(DeletedObject, key) is not None
    neon_storage.objects[key] = b"late!"

    cleanup_once(application)

    assert key not in neon_storage.objects
