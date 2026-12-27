from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.lifecycle import cleanup_once
from app.models import FileRecord, LoginSession, User, now
from app.storage import StorageError, StoredObject
from tests.conftest import csrf, register, start_upload, uploaded_file


def test_home_health_and_api_docs(client):
    assert client.get("/").status_code == 200
    assert "CloudBox" in client.get("/").text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/health/live").json() == {"status": "ok"}
    assert client.get("/health/ready").json() == {"status": "ready"}
    schema = client.get("/openapi.json").json()
    assert "/api/files/uploads" in schema["paths"]


def test_signup_normalizes_email_and_hashes_password(client, application):
    headers = register(client, email="Alice@Example.com")
    session = client.get("/api/auth/session").json()
    assert session["user"]["email"] == "alice@example.com"
    assert session["csrf_token"] == headers["X-CSRF-Token"]
    with application.state.session_factory() as db:
        user = db.scalar(select(User))
        assert user.password_hash.startswith("$argon2")
        assert "long-password-123" not in user.password_hash
        login = db.scalar(select(LoginSession))
        assert len(login.token_hash) == 64


def test_logout_invalidates_copied_session(client, application):
    headers = register(client)
    stolen = client.cookies.get("cloudbox_session")
    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    with TestClient(application) as other:
        other.cookies.set("cloudbox_session", stolen)
        assert other.get("/api/files").status_code == 401
    assert client.get("/api/auth/session").json()["user"] is None


def test_login_and_wrong_password(client):
    headers = register(client)
    client.post("/api/auth/logout", headers=headers)
    wrong = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "incorrect-password"},
        headers=csrf(client),
    )
    assert wrong.status_code == 401
    response = client.post(
        "/api/auth/login",
        json={"email": "ALICE@example.com", "password": "long-password-123"},
        headers=csrf(client),
    )
    assert response.status_code == 200
    assert response.json()["user"]["email"] == "alice@example.com"


def test_duplicate_email_and_short_password(client):
    register(client)
    duplicate = client.post(
        "/api/auth/register",
        json={"email": "alice@example.com", "password": "long-password-123"},
        headers=csrf(client),
    )
    assert duplicate.status_code == 409
    short = client.post(
        "/api/auth/register",
        json={"email": "bob@example.com", "password": "short"},
        headers=csrf(client),
    )
    assert short.status_code == 422


def test_csrf_and_origin_protection(client):
    data = {"email": "alice@example.com", "password": "long-password-123"}
    assert client.post("/api/auth/register", json=data).status_code == 403
    headers = csrf(client)
    headers["Origin"] = "https://evil.example"
    assert client.post("/api/auth/register", json=data, headers=headers).status_code == 403
    headers["Origin"] = "http://testserver"
    assert client.post("/api/auth/register", json=data, headers=headers).status_code == 201


def test_every_mutating_file_route_requires_csrf(client):
    headers = register(client)
    file = uploaded_file(client, headers)
    path = f"/api/files/{file['id']}"
    assert client.patch(path, json={"name": "new.txt"}).status_code == 403
    assert client.post(f"{path}/download").status_code == 403
    assert client.post(f"{path}/complete").status_code == 403
    assert client.delete(path).status_code == 403


def test_full_file_lifecycle(client):
    headers = register(client)
    content = b"Hello CloudBox\n"
    file = uploaded_file(client, headers, content=content)
    assert file["status"] == "READY"
    path = f"/api/files/{file['id']}"
    repeated = client.post(f"{path}/complete", headers=headers)
    assert repeated.status_code == 200
    assert repeated.json() == file
    listing = client.get("/api/files").json()
    assert listing["total"] == 1
    assert listing["total_bytes"] == len(content)
    assert listing["ready_count"] == 1
    assert listing["account_total_count"] == 1
    renamed = client.patch(path, json={"name": "report.txt"}, headers=headers)
    assert renamed.json()["name"] == "report.txt"
    url = client.post(f"{path}/download", headers=headers).json()["url"]
    downloaded = client.get(url)
    assert downloaded.content == content
    assert downloaded.headers["content-type"] == "application/octet-stream"
    assert "attachment" in downloaded.headers["content-disposition"]
    assert "report.txt" in downloaded.headers["content-disposition"]
    assert client.delete(path, headers=headers).status_code == 204
    assert client.delete(path, headers=headers).status_code == 204
    assert client.get(url).status_code == 404
    assert client.get("/api/files").json()["total"] == 0


def test_pending_upload_cannot_download_or_complete(client):
    headers = register(client)
    file = start_upload(client, headers)["file"]
    path = f"/api/files/{file['id']}"
    assert client.post(f"{path}/complete", headers=headers).status_code == 409
    assert client.post(f"{path}/download", headers=headers).status_code == 409
    assert client.get(f"{path}/content").status_code == 409
    assert client.get("/api/files").json()["pending_count"] == 1


def test_user_isolation_across_all_file_routes(client, application):
    alice_headers = register(client)
    ready = uploaded_file(client, alice_headers)
    pending = start_upload(client, alice_headers)["file"]
    with TestClient(application) as bob:
        headers = register(bob, "bob@example.com")
        assert bob.get("/api/files").json()["items"] == []
        path = f"/api/files/{ready['id']}"
        assert bob.post(f"{path}/download", headers=headers).status_code == 404
        assert bob.get(f"{path}/content").status_code == 404
        assert bob.patch(path, json={"name": "stolen.txt"}, headers=headers).status_code == 404
        assert bob.post(f"{path}/complete", headers=headers).status_code == 404
        assert (
            bob.put(
                f"/api/files/{pending['id']}/content", content=b"hello", headers=headers
            ).status_code
            == 404
        )
        # Deletion is deliberately idempotent and does not expose whether another owner has this ID.
        assert bob.delete(path, headers=headers).status_code == 204
    assert client.get("/api/files").json()["total"] == 2
    assert client.get(f"/api/files/{ready['id']}/content").content == b"hello"


def test_unauthenticated_access(client):
    assert client.get("/api/files").status_code == 401
    assert client.get("/api/files/arbitrary/content").status_code == 401


@pytest.mark.parametrize("name", ["../secret", "x\\y", "\nheader", "..", "   "])
def test_invalid_names_rejected(client, name):
    headers = register(client)
    response = client.post(
        "/api/files/uploads", json={"name": name, "size_bytes": 1}, headers=headers
    )
    assert response.status_code == 422


def test_upload_limits_zero_bytes_and_size_mismatch(client):
    headers = register(client)
    oversized = client.post(
        "/api/files/uploads", json={"name": "large.bin", "size_bytes": 1025}, headers=headers
    )
    assert oversized.status_code == 413
    upload = start_upload(client, headers)
    assert (
        client.put(upload["upload"]["url"], content=b"too many bytes", headers=headers).status_code
        == 413
    )
    assert client.put(upload["upload"]["url"], content=b"hi", headers=headers).status_code == 422
    empty = uploaded_file(client, headers, name="empty.txt", content=b"")
    assert empty["size_bytes"] == 0
    assert client.get(f"/api/files/{empty['id']}/content").content == b""


def test_ready_file_cannot_be_overwritten(client):
    headers = register(client)
    file = uploaded_file(client, headers)
    response = client.put(f"/api/files/{file['id']}/content", content=b"other", headers=headers)
    assert response.status_code == 409
    assert client.get(f"/api/files/{file['id']}/content").content == b"hello"


def test_search_pagination_and_literal_wildcards(client):
    headers = register(client)
    uploaded_file(client, headers, name="Report.txt")
    uploaded_file(client, headers, name="100% done.txt")
    uploaded_file(client, headers, name="photo.png")
    result = client.get("/api/files", params={"q": "report"}).json()
    assert result["total"] == 1
    assert result["items"][0]["name"] == "Report.txt"
    assert client.get("/api/files", params={"q": "%"}).json()["total"] == 1
    first = client.get("/api/files?page_size=2").json()
    second = client.get("/api/files?page_size=2&page=2").json()
    assert first["total"] == second["total"] == 3
    assert len(first["items"]) == 2 and len(second["items"]) == 1
    assert {item["id"] for item in first["items"]}.isdisjoint(
        item["id"] for item in second["items"]
    )


def test_expired_upload_and_cleanup(client, application):
    headers = register(client)
    file = start_upload(client, headers)["file"]
    with application.state.session_factory() as db:
        record = db.get(FileRecord, file["id"])
        record.upload_expires_at = now() - timedelta(minutes=1)
        db.commit()
    assert client.post(f"/api/files/{file['id']}/complete", headers=headers).status_code == 410
    assert (
        client.put(
            f"/api/files/{file['id']}/content", content=b"hello", headers=headers
        ).status_code
        == 410
    )
    result = cleanup_once(application)
    assert result["cleaned"] == 1
    assert client.get("/api/files").json()["items"] == []


def test_failed_delete_is_retried(client, application, monkeypatch):
    headers = register(client)
    file = uploaded_file(client, headers)
    actual_delete = application.state.storage.delete

    def fail_delete(key):
        raise StorageError("simulated outage")

    monkeypatch.setattr(application.state.storage, "delete", fail_delete)
    assert client.delete(f"/api/files/{file['id']}", headers=headers).status_code == 202
    assert client.get("/api/files").json()["items"][0]["status"] == "DELETING"
    assert client.post(f"/api/files/{file['id']}/download", headers=headers).status_code == 409
    assert cleanup_once(application)["pending"] == 1
    monkeypatch.setattr(application.state.storage, "delete", actual_delete)
    assert cleanup_once(application)["cleaned"] == 1
    assert client.get("/api/files").json()["items"] == []


def test_verification_storage_failure_can_be_retried(client, application, monkeypatch):
    headers = register(client)
    upload = start_upload(client, headers)
    assert client.put(upload["upload"]["url"], content=b"hello", headers=headers).status_code == 204
    actual_inspect = application.state.storage.inspect

    def fail_inspect(key):
        raise StorageError("simulated outage")

    monkeypatch.setattr(application.state.storage, "inspect", fail_inspect)
    path = f"/api/files/{upload['file']['id']}/complete"
    assert client.post(path, headers=headers).status_code == 503
    monkeypatch.setattr(application.state.storage, "inspect", actual_inspect)
    assert client.post(path, headers=headers).json()["status"] == "READY"


def test_completion_rejects_mismatched_stored_size(client, application, monkeypatch):
    headers = register(client)
    file = start_upload(client, headers)["file"]
    monkeypatch.setattr(
        application.state.storage, "inspect", lambda key: StoredObject(99, "text/plain")
    )
    assert client.post(f"/api/files/{file['id']}/complete", headers=headers).status_code == 409
    assert client.get("/api/files").json()["items"][0]["status"] == "PENDING"


def test_expired_session_is_rejected_and_cleaned(client, application):
    register(client)
    with application.state.session_factory() as db:
        login = db.scalar(select(LoginSession))
        login.expires_at = now() - timedelta(seconds=1)
        db.commit()
    assert client.get("/api/files").status_code == 401
    cleanup_once(application)
    with application.state.session_factory() as db:
        assert db.scalar(select(LoginSession)) is None


def test_auth_rate_limit(client):
    headers = csrf(client)
    for _ in range(15):
        response = client.post(
            "/api/auth/login",
            json={"email": "unknown@example.com", "password": "wrong-password"},
            headers=headers,
        )
        assert response.status_code == 401
    response = client.post(
        "/api/auth/login",
        json={"email": "unknown@example.com", "password": "wrong-password"},
        headers=headers,
    )
    assert response.status_code == 429


def test_file_count_limit_includes_pending(client, application):
    application.state.settings.max_files_per_user = 1
    headers = register(client)
    start_upload(client, headers)
    response = client.post(
        "/api/files/uploads", json={"name": "other.txt", "size_bytes": 0}, headers=headers
    )
    assert response.status_code == 409


def test_security_headers_and_trusted_host(client):
    response = client.get("/api/auth/session")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["x-request-id"]
    assert "httponly" in response.headers["set-cookie"].lower()
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400


def test_non_ascii_csrf_is_rejected_without_server_error(client):
    client.get("/api/auth/session")
    response = client.post("/api/auth/logout", headers=[(b"x-csrf-token", b"\xff")])
    assert response.status_code == 403


def test_public_origin_works_behind_proxy(client, application):
    application.state.settings.public_base_url = "https://cloudbox.example.com"
    headers = csrf(client)
    headers["Origin"] = "https://cloudbox.example.com"
    response = client.post(
        "/api/auth/register",
        json={"email": "alice@example.com", "password": "long-password-123"},
        headers=headers,
    )
    assert response.status_code == 201


def test_swagger_exposes_csrf_header(client):
    schema = client.get("/openapi.json").json()
    parameters = schema["paths"]["/api/files/uploads"]["post"]["parameters"]
    assert any(item["name"] == "x-csrf-token" and item["in"] == "header" for item in parameters)


def test_registration_can_be_disabled(client, application):
    application.state.settings.allow_registration = False
    response = client.post(
        "/api/auth/register",
        json={"email": "alice@example.com", "password": "long-password-123"},
        headers=csrf(client),
    )
    assert response.status_code == 403


def test_unknown_routes_use_consistent_error_shape(client):
    response = client.get("/api/does-not-exist")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "request_failed"
    assert response.json()["request_id"] == response.headers["x-request-id"]
