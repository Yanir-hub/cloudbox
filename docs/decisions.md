# Design decisions

## 1. One backend service

**Decision:** Keep authentication, metadata, and storage coordination in one FastAPI application with separate modules.

**Reason:** A solo developer can build, test, deploy, and explain the complete request path. Internal boundaries allow later extraction without adding network failures to every operation now.

**Tradeoff:** Modules deploy and scale together. A dedicated worker becomes useful if cleanup or file processing grows independently of API traffic.

## 2. PostgreSQL for metadata; object storage for bytes

**Decision:** Store file ownership, names, sizes, status, and object references in SQL. Store contents in a private object-storage bucket.

**Reason:** SQL constraints, indexes, and transactions fit ownership and lifecycle queries. Object storage fits streamed file contents and direct transfers.

**Tradeoff:** Two systems introduce partial failures. Lifecycle state and retries replace any assumption of a transaction spanning both systems.

## 3. Direct browser uploads in production

**Decision:** Return a short-lived S3 POST policy with an exact object key and file-size condition.

**Reason:** Application memory and bandwidth do not grow with every transferred byte. S3 can enforce the authorized upload size before the backend accepts completion.

**Tradeoff:** The frontend handles two requests to different services, and S3 CORS must allow the deployed origin. Completion must inspect storage rather than trust a browser success message.

## 4. Pin S3 object versions

**Decision:** Require bucket versioning and record the version accepted during completion. Downloads explicitly request that version.

**Reason:** An unexpired upload authorization can be reused. Accepting a file must not allow a later overwrite to silently change what download returns.

**Tradeoff:** Extra versions consume storage, and deletion must remove all versions for the exact key. Automatic expiry of noncurrent versions can break ready file references, so lifecycle rules require care.

**Neon alternative:** The free demo's storage provider does not enforce versioning. That adapter promotes an accepted staging upload to a separate server-written ready key and downloads that copy. Repeated completion reuses the ready key. Keeping the staging copy until deletion can double storage use, but replaying browser authorization cannot overwrite the download copy. [Neon compatibility](https://neon.com/docs/storage/s3-compatibility)

## 5. Cookie sessions

**Decision:** Use a signed, HTTP-only cookie, SQL session records, expiry, and CSRF tokens for browser requests.

**Reason:** The frontend shares the backend's origin. SQL sessions make server-side logout straightforward and avoid exposing session secrets to dashboard JavaScript.

**Tradeoff:** CSRF defenses and secure proxy/cookie configuration are necessary. A separate mobile or external API client may justify another authentication interface later.

## 6. Easy local setup and managed deployment

**Decision:** Provide SQLite/filesystem mode for first run, PostgreSQL in Compose, and Render Free with Neon Free PostgreSQL/Object Storage for the interview demo. Keep AWS S3 as an alternative adapter.

**Reason:** Reviewers can run the project without Docker or cloud accounts. The hosted demo keeps data outside the web server's temporary filesystem and respects a free-tier budget.

**Tradeoff:** SQLite does not reproduce PostgreSQL's concurrency semantics, so CI also runs on PostgreSQL. Free compute can sleep and resource limits can interrupt the demo. Two providers add network and credential configuration. An AWS ECS/RDS migration would be a useful extension if infrastructure becomes a main learning goal.

## 7. Retry deletion rather than hide failure

**Decision:** Preserve a `DELETING` record when storage cannot be removed, return a pending result, and retry through cleanup. Final S3 deletion replaces the file record with a durable deletion tombstone that cleanup continues to revisit.

**Reason:** Losing the row first would lose the object reference and make cleanup harder. A visible lifecycle state is easier to investigate than an orphaned object. Tombstones preserve that reference for uploads that finish after the initial removal.

**Tradeoff:** Deletion is eventual and depends on cleanup operating. Batches of up to 100 tombstones bound work per sweep, but a growing backlog lengthens revisit times. Tombstones grow indefinitely; metrics, alerts, a dedicated worker, and an explicit retention policy would improve operation at larger scale.
