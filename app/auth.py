import hashlib
import secrets
import threading
import time
from collections import OrderedDict, deque
from datetime import timedelta

from fastapi import Depends, Header, Request
from pwdlib import PasswordHash
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.errors import fail
from app.models import LoginSession, User, now
from app.schemas import user_dict

password_hasher = PasswordHash.recommended()
# Equalize the expensive password-check path for unknown accounts.
dummy_hash = password_hasher.hash("cloudbox-dummy-password-not-an-account")


class RateLimiter:
    """Bounded, per-process sliding window for the single-instance demo."""

    def __init__(self):
        self._entries = OrderedDict()
        self._lock = threading.Lock()

    def check(self, key: str, limit: int = 15, window: int = 60) -> None:
        current = time.monotonic()
        with self._lock:
            attempts = self._entries.setdefault(key, deque())
            self._entries.move_to_end(key)
            while attempts and attempts[0] <= current - window:
                attempts.popleft()
            if len(attempts) >= limit:
                fail(429, "rate_limited", "Too many attempts. Please try again in a minute.")
            attempts.append(current)
            while len(self._entries) > 10000:
                self._entries.popitem(last=False)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_token(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(32)
    return request.session["csrf"]


def require_csrf(
    request: Request,
    x_csrf_token: str | None = Header(
        default=None,
        description="CSRF token from GET /api/auth/session; refresh after login or registration.",
    ),
) -> None:
    expected = request.session.get("csrf", "")
    supplied = x_csrf_token or ""
    if not expected or not supplied.isascii() or not secrets.compare_digest(expected, supplied):
        fail(403, "csrf_failed", "Your session changed. Refresh the page and try again.")
    # CSRF tokens are the primary defense. Reject cross-origin browser requests too.
    origin = request.headers.get("origin")
    settings = request.app.state.settings
    expected_origin = settings.public_base_url
    if not expected_origin and settings.render_external_hostname:
        expected_origin = f"https://{settings.render_external_hostname}"
    expected_origin = expected_origin or str(request.base_url).rstrip("/")
    if origin and origin.rstrip("/") != expected_origin:
        fail(403, "origin_rejected", "Cross-origin requests are not allowed.")


def find_user(request: Request, db: Session) -> User | None:
    token = request.session.get("token")
    if not isinstance(token, str):
        return None
    login = db.get(LoginSession, token_hash(token))
    if login is None or login.expires_at <= now():
        request.session.pop("token", None)
        return None
    return db.get(User, login.user_id)


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = find_user(request, db)
    if user is None:
        fail(401, "authentication_required", "Please sign in to continue.")
    # End the auth read transaction before acquiring a file-lifecycle lock.
    db.commit()
    return user


def session_payload(request: Request, user: User | None) -> dict:
    settings = request.app.state.settings
    return {
        "user": user_dict(user) if user else None,
        "csrf_token": csrf_token(request),
        "config": {
            "max_file_size_bytes": settings.max_file_size_bytes,
            "storage_backend": settings.storage_backend,
        },
    }


def open_session(request: Request, db: Session, user: User) -> dict:
    previous = request.session.get("token")
    if previous:
        db.execute(delete(LoginSession).where(LoginSession.token_hash == token_hash(previous)))
    token = secrets.token_urlsafe(48)
    db.add(
        LoginSession(
            token_hash=token_hash(token),
            user_id=user.id,
            expires_at=now() + timedelta(seconds=request.app.state.settings.session_ttl_seconds),
        )
    )
    db.commit()
    request.session.clear()
    request.session.update({"token": token, "csrf": secrets.token_urlsafe(32)})
    return session_payload(request, user)


def get_email_user(db: Session, email: str) -> User | None:
    return db.scalar(select(User).where(User.email == email))
