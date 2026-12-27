import os

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import Base
from app.main import create_app


@pytest.fixture
def application(tmp_path, monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    settings = Settings(
        _env_file=None,
        database_url=url,
        app_env="test",
        storage_backend="local",
        local_storage_path=tmp_path / "objects",
        secret_key="test-secret-32-characters-minimum-long",
        cookie_secure=False,
        cleanup_interval_seconds=0,
        max_file_size_bytes=1024,
        upload_grace_seconds=0,
    )
    app = create_app(settings)
    # This URL must point at a dedicated disposable test database.
    Base.metadata.drop_all(app.state.engine)
    with app.state.engine.begin() as connection:
        from sqlalchemy import text

        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
    command.upgrade(Config("alembic.ini"), "head")
    yield app
    Base.metadata.drop_all(app.state.engine)
    app.state.engine.dispose()


@pytest.fixture
def client(application):
    with TestClient(application) as client:
        yield client


def csrf(client):
    return {"X-CSRF-Token": client.get("/api/auth/session").json()["csrf_token"]}


def register(client, email="alice@example.com", password="long-password-123"):
    response = client.post(
        "/api/auth/register", json={"email": email, "password": password}, headers=csrf(client)
    )
    assert response.status_code == 201, response.text
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def start_upload(client, headers, name="notes.txt", content=b"hello"):
    response = client.post(
        "/api/files/uploads",
        json={"name": name, "size_bytes": len(content), "content_type": "text/plain"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def uploaded_file(client, headers, name="notes.txt", content=b"hello"):
    upload = start_upload(client, headers, name, content)
    response = client.put(upload["upload"]["url"], content=content, headers=headers)
    assert response.status_code == 204, response.text
    response = client.post(f"/api/files/{upload['file']['id']}/complete", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()
