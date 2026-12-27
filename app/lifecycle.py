import logging
from datetime import timedelta

from sqlalchemy import delete, or_, select

from app.models import DeletedObject, FileRecord, LoginSession, now
from app.storage import StorageError

logger = logging.getLogger("cloudbox")


def finish_deletion(db, storage, settings, file: FileRecord) -> bool:
    """Retry storage first and preserve durable intent for late S3 uploads."""
    try:
        storage.delete(file.storage_key)
    except StorageError:
        logger.warning("storage_delete_retry", extra={"file_id": file.id})
        file.updated_at = now()
        db.commit()
        return False
    cutoff = file.upload_expires_at + timedelta(seconds=settings.upload_grace_seconds)
    if settings.storage_backend == "local" or now() >= cutoff:
        if (
            settings.storage_backend in {"s3", "neon"}
            and db.get(DeletedObject, file.storage_key) is None
        ):
            db.add(DeletedObject(storage_key=file.storage_key))
        db.delete(file)
        db.commit()
        return True
    # S3 POST authorization cannot be revoked individually. A later sweep
    # removes ordinary late versions. Durable tombstones also catch transfers
    # that started before expiry but finished after the grace period.
    file.updated_at = now()
    db.commit()
    return False


def cleanup_once(app) -> dict:
    settings = app.state.settings
    cleaned = 0
    retried = 0
    with app.state.file_lock, app.state.session_factory() as db:
        expired_before = now() - timedelta(seconds=settings.upload_grace_seconds)
        records = db.scalars(
            select(FileRecord)
            .where(
                or_(
                    FileRecord.status == "DELETING",
                    (FileRecord.status == "PENDING")
                    & (FileRecord.upload_expires_at < expired_before),
                )
            )
            .order_by(FileRecord.updated_at, FileRecord.id)
            .limit(100)
            .with_for_update(skip_locked=True)
        ).all()
        # Commit each state transition separately so storage errors are recoverable.
        ids = [file.id for file in records]
        db.rollback()
        for file_id in ids:
            file = db.scalar(select(FileRecord).where(FileRecord.id == file_id).with_for_update())
            if not file or file.status == "READY":
                db.rollback()
                continue
            if file.status == "PENDING":
                # Recheck after acquiring the lock in case another worker finalized it.
                if file.upload_expires_at >= expired_before:
                    db.rollback()
                    continue
                file.status = "DELETING"
                db.commit()
                file = db.scalar(
                    select(FileRecord).where(FileRecord.id == file_id).with_for_update()
                )
                if file is None:
                    continue
            if finish_deletion(db, app.state.storage, settings, file):
                cleaned += 1
            else:
                retried += 1
            db.rollback()
        db.execute(delete(LoginSession).where(LoginSession.expires_at < now()))
        db.commit()
        if settings.storage_backend in {"s3", "neon"}:
            # Keep tombstones indefinitely. A rotating bounded batch eventually
            # catches in-flight POSTs that complete after the normal grace window.
            tombstones = db.scalars(
                select(DeletedObject)
                .order_by(DeletedObject.last_checked_at, DeletedObject.storage_key)
                .limit(100)
                .with_for_update(skip_locked=True)
            ).all()
            for tombstone in tombstones:
                try:
                    app.state.storage.delete(tombstone.storage_key)
                except StorageError:
                    logger.warning("tombstone_delete_retry")
                tombstone.last_checked_at = now()
            db.commit()
    return {"cleaned": cleaned, "pending": retried}
