import asyncio
import contextlib
import json
import logging
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, delete, func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.auth import (
    RateLimiter,
    current_user,
    dummy_hash,
    find_user,
    get_email_user,
    open_session,
    password_hasher,
    require_csrf,
    session_payload,
    token_hash,
)
from app.config import Settings
from app.database import get_db, make_engine, make_session_factory
from app.errors import fail
from app.lifecycle import cleanup_once, finish_deletion
from app.models import FileRecord, LoginSession, User, new_id, now
from app.schemas import Credentials, RenameFile, StartUpload, file_dict
from app.storage import LocalStorage, ObjectMissing, StorageError, make_storage

ROOT = Path(__file__).parent
logger = logging.getLogger("cloudbox")
logging.basicConfig(level=logging.INFO, format="%(message)s")


def owned_file(db: Session, file_id: str, owner_id: str, lock: bool = False) -> FileRecord:
    query = select(FileRecord).where(FileRecord.id == file_id, FileRecord.owner_id == owner_id)
    file = db.scalar(query.with_for_update() if lock else query)
    if file is None:
        fail(404, "file_not_found", "File not found.")
    return file


def require_pending(file: FileRecord) -> None:
    if file.status != "PENDING":
        fail(409, "invalid_file_state", "This file is no longer awaiting an upload.")
    if file.upload_expires_at <= now():
        fail(410, "upload_expired", "The upload expired. Start a new upload.")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    async def cleanup_loop(application):
        while True:
            await asyncio.sleep(settings.cleanup_interval_seconds)
            try:
                result = await run_in_threadpool(cleanup_once, application)
                if result["cleaned"] or result["pending"]:
                    logger.info(json.dumps({"event": "cleanup", **result}))
            except Exception:
                logger.exception("cleanup_failed")

    @asynccontextmanager
    async def lifespan(application):
        await run_in_threadpool(application.state.storage.check)
        # Migrations are explicit: startup never silently creates or changes a schema.
        with application.state.engine.connect() as connection:
            connection.execute(select(User.id).limit(1))
        task = None
        if settings.cleanup_interval_seconds:
            task = asyncio.create_task(cleanup_loop(application))
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            application.state.engine.dispose()

    app = FastAPI(
        title="CloudBox API",
        version="1.0.0",
        description="Private file storage with ownership checks and recoverable uploads.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = make_engine(settings.database_url)
    app.state.session_factory = make_session_factory(app.state.engine)
    app.state.storage = make_storage(settings)
    app.state.file_lock = threading.RLock()
    app.state.rate_limiter = RateLimiter()
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie="cloudbox_session",
        max_age=settings.session_ttl_seconds,
        same_site="lax",
        https_only=settings.cookie_secure,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.hosts)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.request_id = str(uuid.uuid4())
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        # The UI uses local assets; S3 upload requests need HTTPS connect access.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self' https:; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
        )
        if request.url.path in {"/docs", "/redoc"}:
            # FastAPI's API explorers use a CDN bundle and an inline initializer.
            # The application itself keeps the stricter policy above.
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
                "style-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
                "img-src 'self' data: https://fastapi.tiangolo.com; "
                "font-src 'self' data: https:; connect-src 'self'; "
                "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
            )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if settings.cookie_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        logger.info(
            json.dumps(
                {
                    "event": "request",
                    "request_id": request.state.request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                }
            )
        )
        return response

    def error_response(request, status, code, message, headers=None):
        return JSONResponse(
            status_code=status,
            content={
                "error": {"code": code, "message": message},
                "request_id": getattr(request.state, "request_id", None),
            },
            headers=headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        return error_response(
            request,
            exc.status_code,
            detail.get("code", "request_failed"),
            detail.get("message", "The request failed."),
            exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"] if part != "body")
        message = f"{location}: {first['msg']}" if location else first["msg"]
        return error_response(request, 422, "validation_error", message)

    @app.exception_handler(StorageError)
    async def storage_error(request, exc):
        logger.warning("storage_unavailable", extra={"request_id": request.state.request_id})
        return error_response(
            request, 503, "storage_unavailable", "Storage is temporarily unavailable. Try again."
        )

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request, exc):
        logger.error("database_unavailable", extra={"request_id": request.state.request_id})
        return error_response(
            request, 503, "database_unavailable", "The database is temporarily unavailable."
        )

    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    templates = Jinja2Templates(directory=ROOT / "templates")

    @app.get("/", include_in_schema=False)
    def index(request: Request):
        return templates.TemplateResponse(request=request, name="index.html")

    @app.get("/health/live", tags=["Operations"])
    def live():
        return {"status": "ok"}

    @app.get("/health/ready", tags=["Operations"])
    def ready(db: Session = Depends(get_db)):
        db.execute(text("SELECT 1"))
        return {"status": "ready"}

    @app.get("/api/auth/session", tags=["Authentication"])
    def session_info(request: Request, db: Session = Depends(get_db)):
        return session_payload(request, find_user(request, db))

    def auth_rate_limit(request):
        host = request.client.host if request.client else "unknown"
        app.state.rate_limiter.check(f"auth:{host}")

    @app.post("/api/auth/register", status_code=201, tags=["Authentication"])
    def register(
        data: Credentials,
        request: Request,
        db: Session = Depends(get_db),
        _=Depends(require_csrf),
    ):
        auth_rate_limit(request)
        if not settings.allow_registration:
            fail(403, "registration_disabled", "Registration is currently disabled.")
        with app.state.file_lock:
            if settings.max_users:
                if db.get_bind().dialect.name == "postgresql":
                    # Serialize capped signups across processes until session creation commits.
                    db.execute(text("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE"))
                count = db.scalar(select(func.count()).select_from(User))
                if count >= settings.max_users:
                    fail(
                        403,
                        "registration_full",
                        "This interview demo has reached its account limit. "
                        "Please sign in with an existing account.",
                    )
            user = User(email=str(data.email), password_hash=password_hasher.hash(data.password))
            db.add(user)
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                fail(409, "email_unavailable", "That email is already registered. Try signing in.")
            return open_session(request, db, user)

    @app.post("/api/auth/login", tags=["Authentication"])
    def login(
        data: Credentials,
        request: Request,
        db: Session = Depends(get_db),
        _=Depends(require_csrf),
    ):
        auth_rate_limit(request)
        user = get_email_user(db, str(data.email))
        correct = password_hasher.verify(data.password, user.password_hash if user else dummy_hash)
        if not user or not correct:
            fail(401, "invalid_credentials", "Email or password is incorrect.")
        return open_session(request, db, user)

    @app.post("/api/auth/logout", tags=["Authentication"])
    def logout(request: Request, db: Session = Depends(get_db), _=Depends(require_csrf)):
        token = request.session.get("token")
        if token:
            db.execute(delete(LoginSession).where(LoginSession.token_hash == token_hash(token)))
            db.commit()
        request.session.clear()
        return session_payload(request, None)

    @app.get("/api/files", tags=["Files"])
    def list_files(
        q: str = Query(default="", max_length=255),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
    ):
        filters = [FileRecord.owner_id == user.id]
        if q.strip():
            filters.append(FileRecord.name.icontains(q.strip(), autoescape=True))
        total = db.scalar(select(func.count()).select_from(FileRecord).where(*filters))
        rows = db.scalars(
            select(FileRecord)
            .where(*filters)
            .order_by(FileRecord.created_at.desc(), FileRecord.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        stats = db.execute(
            select(
                func.coalesce(
                    func.sum(case((FileRecord.status == "READY", FileRecord.size_bytes), else_=0)),
                    0,
                ),
                func.count(case((FileRecord.status == "READY", 1))),
                func.count(case((FileRecord.status == "PENDING", 1))),
                func.count(),
            ).where(FileRecord.owner_id == user.id)
        ).one()
        return {
            "items": [file_dict(file) for file in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_bytes": stats[0],
            "ready_count": stats[1],
            "pending_count": stats[2],
            "account_total_count": stats[3],
        }

    @app.post("/api/files/uploads", status_code=201, tags=["Files"])
    def start_upload(
        data: StartUpload,
        request: Request,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
        _=Depends(require_csrf),
    ):
        app.state.rate_limiter.check(f"upload:{user.id}", limit=60)
        if data.size_bytes > settings.max_file_size_bytes:
            fail(413, "file_too_large", "The file exceeds the configured upload limit.")
        with app.state.file_lock:
            # The user row serializes concurrent capacity checks on PostgreSQL.
            db.scalar(select(User).where(User.id == user.id).with_for_update())
            count = db.scalar(
                select(func.count()).select_from(FileRecord).where(FileRecord.owner_id == user.id)
            )
            if count >= settings.max_files_per_user:
                fail(409, "file_limit_reached", "Your file limit is reached. Delete unused files.")
            file_id = new_id()
            key = f"objects/{user.id}/{file_id}"
            upload = app.state.storage.upload_form(key, data.size_bytes, data.content_type, file_id)
            file = FileRecord(
                id=file_id,
                owner_id=user.id,
                name=data.name,
                storage_key=key,
                size_bytes=data.size_bytes,
                content_type=data.content_type,
                upload_expires_at=now() + timedelta(seconds=settings.upload_ttl_seconds),
            )
            db.add(file)
            db.commit()
            return {"file": file_dict(file), "upload": upload}

    @app.put("/api/files/{file_id}/content", status_code=204, tags=["Files"])
    async def upload_local_content(
        file_id: str,
        request: Request,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
        _=Depends(require_csrf),
    ):
        if not isinstance(app.state.storage, LocalStorage):
            fail(404, "not_available", "Use the supplied S3 upload authorization.")
        file = owned_file(db, file_id, user.id)
        require_pending(file)
        expected_size = file.size_bytes
        db.rollback()
        # Bound memory and disk use while streaming. Do not hold locks during network I/O.
        with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as source:
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > expected_size:
                    fail(413, "upload_size_mismatch", "The upload exceeds its declared size.")
                await run_in_threadpool(source.write, chunk)
            if received != expected_size:
                fail(422, "upload_size_mismatch", "The upload does not match its declared size.")
            source.seek(0)

            def persist():
                with app.state.file_lock, app.state.session_factory() as write_db:
                    record = owned_file(write_db, file_id, user.id, lock=True)
                    require_pending(record)
                    app.state.storage.write(
                        record.storage_key, source, record.size_bytes, record.content_type
                    )
                    write_db.commit()

            await run_in_threadpool(persist)
        return Response(status_code=204)

    @app.post("/api/files/{file_id}/complete", tags=["Files"])
    def complete_upload(
        file_id: str,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
        _=Depends(require_csrf),
    ):
        with app.state.file_lock:
            file = owned_file(db, file_id, user.id, lock=True)
            if file.status == "READY":
                return file_dict(file)
            require_pending(file)
            try:
                stored = app.state.storage.inspect(file.storage_key)
            except ObjectMissing:
                fail(409, "upload_incomplete", "The file has not reached storage. Upload it first.")
            if stored.size_bytes != file.size_bytes:
                fail(
                    409, "upload_size_mismatch", "The stored file does not match its declared size."
                )
            if settings.storage_backend == "neon":
                # Neon has no immutable S3 versions. Copy to a server-only final
                # key so a still-valid staging upload cannot replace a READY file.
                stored = app.state.storage.promote(
                    file.storage_key, file.size_bytes, file.content_type
                )
            file.version_id = stored.version_id
            file.status = "READY"
            db.commit()
            return file_dict(file)

    @app.patch("/api/files/{file_id}", tags=["Files"])
    def rename_file(
        file_id: str,
        data: RenameFile,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
        _=Depends(require_csrf),
    ):
        with app.state.file_lock:
            file = owned_file(db, file_id, user.id, lock=True)
            if file.status == "DELETING":
                fail(409, "file_deleting", "This file is being deleted.")
            file.name = data.name
            db.commit()
            return file_dict(file)

    @app.post("/api/files/{file_id}/download", tags=["Files"])
    def create_download(
        file_id: str,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
        _=Depends(require_csrf),
    ):
        file = owned_file(db, file_id, user.id)
        if file.status != "READY":
            fail(409, "file_not_ready", "Only completed files can be downloaded.")
        if isinstance(app.state.storage, LocalStorage):
            return {"url": f"/api/files/{file_id}/content"}
        return {"url": app.state.storage.download_url(file.storage_key, file.name, file.version_id)}

    @app.get("/api/files/{file_id}/content", tags=["Files"])
    def download_local_content(
        file_id: str,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
    ):
        if not isinstance(app.state.storage, LocalStorage):
            fail(404, "not_available", "Request a temporary S3 download URL instead.")
        with app.state.file_lock:
            file = owned_file(db, file_id, user.id, lock=True)
            if file.status != "READY":
                fail(409, "file_not_ready", "Only completed files can be downloaded.")
            path = app.state.storage.local_path(file.storage_key)
            try:
                source = path.open("rb")
            except FileNotFoundError:
                fail(404, "object_missing", "The file is missing from storage.")
            db.commit()

        def chunks():
            try:
                while chunk := source.read(1024 * 1024):
                    yield chunk
            finally:
                source.close()

        return StreamingResponse(
            chunks(),
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(file.size_bytes),
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(file.name, safe='')}",
            },
            background=BackgroundTask(source.close),
        )

    @app.delete("/api/files/{file_id}", tags=["Files"])
    def delete_file(
        file_id: str,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
        _=Depends(require_csrf),
    ):
        with app.state.file_lock:
            # Repeated deletion is intentionally successful, without revealing ownership.
            file = db.scalar(
                select(FileRecord)
                .where(FileRecord.id == file_id, FileRecord.owner_id == user.id)
                .with_for_update()
            )
            if file is None:
                return Response(status_code=204)
            if file.status != "DELETING":
                file.status = "DELETING"
                db.commit()
                file = db.scalar(
                    select(FileRecord)
                    .where(FileRecord.id == file_id, FileRecord.owner_id == user.id)
                    .with_for_update()
                )
                if file is None:
                    return Response(status_code=204)
            deleted = finish_deletion(db, app.state.storage, settings, file)
            if deleted:
                return Response(status_code=204)
            return JSONResponse(status_code=202, content={"status": "DELETING"})

    return app


app = create_app()
