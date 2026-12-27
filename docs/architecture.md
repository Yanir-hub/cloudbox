# Architecture

CloudBox separates file metadata from file contents. SQL owns users, sessions, ownership, and lifecycle state. Storage owns bytes. A file becomes downloadable only after the backend verifies that its object exists and has the declared size.

```mermaid
flowchart LR
    Browser[Browser dashboard] -->|same-origin JSON + session cookie| API[FastAPI application]
    API --> DB[(PostgreSQL)]
    API -->|authorize / inspect / delete| Storage[(Private object storage)]
    Browser -->|temporary upload form / download URL| Storage
    Cleanup[Periodic cleanup] --> DB
    Cleanup --> Storage
```

The free hosted demo uses Neon PostgreSQL and private Neon Object Storage with Render Free compute. AWS S3 is an alternative storage adapter. For the quickest local setup, SQLite and the filesystem adapter replace the cloud services, and the browser sends file bytes through an authenticated endpoint. Production requires PostgreSQL and cloud storage.

## Boundaries

The application is one deployable service with internal modules for settings, database models, validation, authentication, file operations, and storage. The frontend and API share an origin, simplifying cookie authentication and avoiding broad API CORS rules. S3 has its own narrow CORS rule because uploads go to another origin.

No file name becomes a filesystem path or S3 key. A generated object key identifies the bytes, while the user-visible name is metadata. Renaming therefore requires one database update.

## Data model

```mermaid
erDiagram
    USERS ||--o{ SESSIONS : has
    USERS ||--o{ FILES : owns
    USERS {
        string id PK
        string email UK
        string password_hash
        datetime created_at
    }
    SESSIONS {
        string token_hash PK
        string user_id FK
        datetime expires_at
    }
    FILES {
        string id PK
        string owner_id FK
        string name
        string storage_key UK
        int size_bytes
        string content_type
        string status
        string version_id
        datetime upload_expires_at
        datetime created_at
        datetime updated_at
    }
    DELETED_OBJECTS {
        string storage_key PK
        datetime created_at
        datetime last_checked_at
    }
```

The user/creation-time index supports ordered file listings. Cleanup has an index on lifecycle status and upload expiry. Constraints reject negative sizes and unknown file statuses. Migrations describe the schema rather than creating tables implicitly at every startup.

## Upload lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING: create upload
    PENDING --> READY: verify object and size
    PENDING --> DELETING: expire or cancel
    READY --> DELETING: delete request
    DELETING --> [*]: remove object versions and record
```

1. The API checks the authenticated user, validates the requested name and size, and creates a `PENDING` row with an expiry.
2. With S3, it signs a POST policy for the exact key and size. No persistent AWS credentials reach the browser.
3. The browser uploads the bytes, then calls the completion endpoint.
4. The API reads object metadata and compares the actual size. In AWS S3 mode it records the object's `VersionId`. In Neon mode it promotes a server-side snapshot to a separate ready key. It then marks the row `READY`.
5. A duplicate completion request for a ready file returns the existing result. An unfinished or expired upload cannot become a downloadable file.

The database and S3 do not share a transaction. If upload succeeds but completion fails, the client can retry completion while its upload is valid. If the client disappears, cleanup eventually removes the pending object and row.

S3 authorizations can be replayed until expiry. Version-pinned downloads keep serving the version accepted during completion, even if another object version is uploaded with the same authorization later. Do not configure a blanket noncurrent-version expiry rule that could remove a version referenced by a ready row.

Neon's S3-compatible API does not enforce versioning. Its adapter signs uploads only for the staging key and copies a verified snapshot to `ready/{storage_key}` with server credentials. Downloads use that separate key, which has no browser upload authorization. If a previous promotion succeeded but its SQL commit failed, a retry reuses the existing ready copy. The staging copy remains until deletion, trading up to twice the displayed storage for a simple, stable completion path. [Neon compatibility](https://neon.com/docs/storage/s3-compatibility)

## Deletion and cleanup

A deletion first changes SQL state to `DELETING`, blocking future downloads and finalization. The application removes the storage object before removing the file row. If storage fails, the row remains available to cleanup for retry. Repeated deletion is safe.

S3 deletion enumerates versions and delete markers for the exact generated key. A prefix match alone must never authorize deleting a neighboring object. After upload expiry plus the configured grace period, final deletion atomically records a durable `deleted_objects` tombstone and removes the file row. An S3 upload accepted before authorization expired can still finish later, so grace alone cannot guarantee that no bytes will reappear.

Neon deletion removes both the staging and ready keys. It uses the same durable cleanup intent because a late signed upload can recreate a staging object after initial deletion.

Every cleanup sweep also revisits up to 100 tombstones, oldest checked first, and removes all versions for those exact keys again. Tombstones remain indefinitely so a late upload retains a reconciliation reference after its visible file row is gone. A failed cleanup run delays removal; the guarantee depends on cleanup continuing to operate. Bounded batches limit work per sweep, while a large backlog increases how long each key waits between checks.

This backstop trades eventual cleanup for indefinite metadata growth. A larger service would use a dedicated scheduled worker, metrics and alerts for cleanup failures/backlogs, and a retention strategy based on explicit upload-duration guarantees or object events. Database backups and bucket retention policies also need to be coordinated so a restored database does not reference objects already removed.

## Authentication and authorization

Passwords are hashed with Argon2 through an established library. Sessions use random opaque tokens; their hashes and expiry live in SQL, making logout revocable. The signed, HTTP-only cookie carries session state. Production requires secure cookies over HTTPS.

Modifying API requests require a session-bound CSRF token and use the configured canonical public origin for origin checks. In production, `PUBLIC_BASE_URL` supplies this origin, or Render's hostname supplies its default HTTPS origin. This avoids deriving the expected origin from arbitrary proxy headers. Every file lookup includes the authenticated owner ID. Missing and other-owner files use the same not-found behavior, so possession of a UUID does not grant access. The storage bucket stays private; the API grants short-lived access after checking ownership.

Downloads are attachments using an inert content type. User filenames are safely encoded for response headers and displayed as text in the dashboard.

## Operations and limits

- `/health/live` checks that the process is responding.
- `/health/ready` checks database connectivity; startup checks the required storage configuration.
- Request IDs connect browser errors to structured server logs.
- File size, file count, and optional account count are bounded by configuration. The free Blueprint uses 2 MiB, 20 files per account, and 20 accounts.
- The single-service deployment has no high-availability guarantee.
- Offset pagination and filename filtering are suitable for the bounded demo dataset; cursor pagination and tuned search indexes are natural future changes.

Local filesystem mode is intended for one process. PostgreSQL row locks provide the production coordination boundary. Before scaling the web service horizontally, move rate limiting and cleanup scheduling to shared infrastructure and load-test the flows that hold database locks around storage operations.

The free web service can sleep when idle. PostgreSQL and object contents stay in Neon, but cleanup pauses until the application wakes. The demo is designed for a small interview dataset and the providers' free limits, rather than an availability guarantee.
