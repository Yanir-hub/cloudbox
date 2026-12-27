from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: Literal["development", "production", "test"] = "development"
    secret_key: str = "development-only-change-this-before-deploying"
    database_url: str = "sqlite:///./data/cloudbox.db"
    storage_backend: Literal["local", "s3", "neon"] = "local"
    local_storage_path: Path = Path("data/objects")
    cookie_secure: bool = False
    allowed_hosts: str = "localhost,127.0.0.1,testserver"
    render_external_hostname: str | None = None
    public_base_url: str | None = None
    max_file_size_bytes: int = Field(default=20 * 1024 * 1024, ge=1)
    max_files_per_user: int = Field(default=1000, ge=1)
    max_users: int = Field(default=0, ge=0)
    upload_ttl_seconds: int = Field(default=300, ge=10, le=3600)
    download_ttl_seconds: int = Field(default=60, ge=10, le=600)
    upload_grace_seconds: int = Field(default=120, ge=0)
    cleanup_interval_seconds: int = Field(default=60, ge=0)
    session_ttl_seconds: int = Field(default=86400, ge=60)
    allow_registration: bool = True
    aws_region: str = "us-east-1"
    s3_bucket: str | None = None
    s3_endpoint_url: str | None = None

    @model_validator(mode="after")
    def validate_deployment(self):
        if self.public_base_url:
            parsed = urlsplit(self.public_base_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
                or parsed.username
                or parsed.password
            ):
                raise ValueError(
                    "PUBLIC_BASE_URL must be a canonical origin, such as https://example.com"
                )
            self.public_base_url = self.public_base_url.rstrip("/")
        if self.database_url.startswith("postgres://"):
            self.database_url = self.database_url.replace("postgres://", "postgresql+psycopg://", 1)
        elif self.database_url.startswith("postgresql://"):
            self.database_url = self.database_url.replace(
                "postgresql://", "postgresql+psycopg://", 1
            )
        if self.storage_backend in {"s3", "neon"} and not self.s3_bucket:
            raise ValueError("S3_BUCKET is required for cloud storage")
        if self.storage_backend == "neon" and not self.s3_endpoint_url:
            raise ValueError("S3_ENDPOINT_URL is required for Neon storage")
        if self.app_env == "production":
            if len(self.secret_key) < 32 or self.secret_key.startswith("development-"):
                raise ValueError(
                    "Production requires a unique SECRET_KEY of at least 32 characters"
                )
            if not self.cookie_secure:
                raise ValueError("Production requires COOKIE_SECURE=true and HTTPS")
            if not self.database_url.startswith("postgresql+psycopg://"):
                raise ValueError("Production requires PostgreSQL")
            if self.storage_backend not in {"s3", "neon"}:
                raise ValueError("Production requires S3 storage or Neon object storage")
            if not self.public_base_url and not self.render_external_hostname:
                raise ValueError("Production requires PUBLIC_BASE_URL or RENDER_EXTERNAL_HOSTNAME")
            if self.public_base_url and not self.public_base_url.startswith("https://"):
                raise ValueError("Production requires an HTTPS PUBLIC_BASE_URL")
        return self

    @property
    def hosts(self) -> list[str]:
        hosts = [host.strip() for host in self.allowed_hosts.split(",") if host.strip()]
        if self.render_external_hostname:
            hosts.append(self.render_external_hostname)
        return hosts
