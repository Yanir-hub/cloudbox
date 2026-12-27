"""Configuration checks must not depend on a developer's .env or cloud access."""

import os

import pytest
from pydantic import ValidationError

from app.config import Settings


@pytest.fixture(autouse=True)
def isolated_settings_environment(monkeypatch):
    setting_names = {name.casefold() for name in Settings.model_fields}
    for name in tuple(os.environ):
        if name.casefold() in setting_names:
            monkeypatch.delenv(name)


def production_settings(**overrides):
    values = {
        "app_env": "production",
        "secret_key": "unique-production-test-secret-at-least-32-characters",
        "database_url": "postgresql+psycopg://user:password@database/cloudbox",
        "storage_backend": "s3",
        "s3_bucket": "private-cloudbox-test",
        "cookie_secure": True,
        "public_base_url": "https://cloudbox.example.com",
        "render_external_hostname": None,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_valid_production_configuration_does_not_connect_to_services():
    settings = production_settings()

    assert settings.app_env == "production"
    assert settings.public_base_url == "https://cloudbox.example.com"
    assert settings.storage_backend == "s3"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"secret_key": ""}, "SECRET_KEY"),
        ({"secret_key": "short-secret"}, "SECRET_KEY"),
        ({"secret_key": "development-only-change-this-before-deploying"}, "SECRET_KEY"),
        ({"cookie_secure": False}, "COOKIE_SECURE"),
        ({"database_url": "sqlite:///cloudbox.db"}, "PostgreSQL"),
        ({"storage_backend": "local"}, "S3 storage"),
        ({"s3_bucket": None}, "S3_BUCKET"),
        ({"public_base_url": None}, "PUBLIC_BASE_URL or RENDER_EXTERNAL_HOSTNAME"),
        ({"public_base_url": "http://cloudbox.example.com"}, "HTTPS PUBLIC_BASE_URL"),
    ],
)
def test_production_rejects_incomplete_or_insecure_configuration(overrides, message):
    with pytest.raises(ValidationError, match=message):
        production_settings(**overrides)


def test_production_rejects_the_default_development_secret():
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(
            _env_file=None,
            app_env="production",
            database_url="postgresql+psycopg://user:password@database/cloudbox",
            storage_backend="s3",
            s3_bucket="private-cloudbox-test",
            cookie_secure=True,
            public_base_url="https://cloudbox.example.com",
        )


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_postgres_connection_urls_use_the_installed_psycopg_driver(scheme):
    settings = Settings(
        _env_file=None,
        database_url=f"{scheme}://user:password@database:5432/cloudbox?sslmode=require",
    )

    assert settings.database_url == (
        "postgresql+psycopg://user:password@database:5432/cloudbox?sslmode=require"
    )


def test_sqlite_development_configuration_remains_available():
    settings = Settings(
        _env_file=None,
        app_env="development",
        database_url="sqlite:///./data/cloudbox.db",
        storage_backend="local",
        cookie_secure=False,
    )

    assert settings.database_url == "sqlite:///./data/cloudbox.db"
    assert settings.storage_backend == "local"


@pytest.mark.parametrize(
    "origin",
    [
        "cloudbox.example.com",
        "https://",
        "ftp://cloudbox.example.com",
        "https://cloudbox.example.com/app",
        "https://cloudbox.example.com?next=elsewhere",
        "https://cloudbox.example.com#fragment",
        "https://user:password@cloudbox.example.com",
        "https://user@cloudbox.example.com",
    ],
)
def test_public_base_url_rejects_non_origins(origin):
    with pytest.raises(ValidationError, match="canonical origin"):
        Settings(_env_file=None, public_base_url=origin)


def test_canonical_origin_removes_a_trailing_slash():
    settings = production_settings(public_base_url="https://cloudbox.example.com/")

    assert settings.public_base_url == "https://cloudbox.example.com"


def test_development_accepts_an_http_origin_with_a_port():
    settings = Settings(_env_file=None, public_base_url="http://localhost:8000/")

    assert settings.public_base_url == "http://localhost:8000"


def test_render_hostname_supplies_the_production_public_origin():
    settings = production_settings(
        public_base_url=None,
        render_external_hostname="cloudbox.onrender.com",
        allowed_hosts=" localhost, 127.0.0.1, , custom.example.com ",
    )

    assert settings.hosts == [
        "localhost",
        "127.0.0.1",
        "custom.example.com",
        "cloudbox.onrender.com",
    ]


def test_insecure_explicit_origin_is_rejected_even_with_render_hostname():
    with pytest.raises(ValidationError, match="HTTPS PUBLIC_BASE_URL"):
        production_settings(
            public_base_url="http://cloudbox.example.com",
            render_external_hostname="cloudbox.onrender.com",
        )
