import unicodedata
from datetime import UTC, datetime

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.models import FileRecord, User


class Credentials(BaseModel):
    email: EmailStr = Field(max_length=254)
    password: str = Field(min_length=10, max_length=128)

    @field_validator("email", mode="after")
    @classmethod
    def normalize_email(cls, value):
        return str(value).lower()


class RenameFile(BaseModel):
    name: str = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if any(unicodedata.category(char).startswith("C") for char in value):
            raise ValueError("File names cannot contain control characters")
        value = value.strip()
        if not value or value in {".", ".."}:
            raise ValueError("Enter a file name")
        if any(char in value for char in ("/", "\\")) or any(
            unicodedata.category(char).startswith("C") for char in value
        ):
            raise ValueError("File names cannot contain path separators or control characters")
        return value


class StartUpload(RenameFile):
    size_bytes: int = Field(ge=0)
    content_type: str = Field(default="application/octet-stream", max_length=127)

    @field_validator("content_type")
    @classmethod
    def validate_content_type(cls, value: str) -> str:
        if not value or any(ord(char) < 32 or ord(char) > 126 for char in value):
            raise ValueError("Invalid content type")
        return value


def timestamp(value: datetime) -> str:
    return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")


def user_dict(user: User) -> dict:
    return {"id": user.id, "email": user.email, "created_at": timestamp(user.created_at)}


def file_dict(file: FileRecord) -> dict:
    return {
        "id": file.id,
        "name": file.name,
        "size_bytes": file.size_bytes,
        "content_type": file.content_type,
        "status": file.status,
        "created_at": timestamp(file.created_at),
    }
