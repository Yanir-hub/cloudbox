# Interview study guide

Work through this guide with the code open. The aim is to understand the implementation well enough to change it, explain a failure, and defend a tradeoff.

## A five-minute demo

1. Start CloudBox, register a user, and show an empty dashboard.
2. Upload a small text file. Explain the pending record, byte transfer, verification, and ready state.
3. Search for it, rename it, and download it. Explain why renaming does not move an object.
4. Use a second browser profile for another account. Show that its file list is independent and that the first user's file ID does not grant access.
5. Start an upload and interrupt it. Show that incomplete files cannot be downloaded, and explain cleanup.
6. Delete the ready file. Explain the behavior when storage removal temporarily fails.

Use sample files without personal information. Prepare the interrupted-upload example before the interview so the demo does not depend on waiting for an expiry timer.

## Suggested learning sequence

| Session | Read and trace | Explain without notes |
| --- | --- | --- |
| 1 | Settings, app startup, a health request | How configuration reaches the app; liveness versus readiness |
| 2 | Models and migrations | Why files belong in object storage; what each SQL index supports |
| 3 | Registration, login, session lookup, logout | Password hashing, opaque session tokens, cookie flags, CSRF |
| 4 | Start upload and completion | Why browser success is insufficient; what makes completion retry-safe |
| 5 | Download, rename, and delete | Ownership checks, temporary access, version pinning, deletion state |
| 6 | Cleanup and failure tests | Partial failures; retry behavior; operating assumptions |
| 7 | Docker, CI, Render, and S3 configuration | How a change gets tested and deployed; where secrets and data live |

For each session, draw the request path, make one small change, and run the relevant tests. Reading alone can hide gaps in understanding.

## Questions to practice

**Why use PostgreSQL if S3 already stores objects?**

S3 holds contents. PostgreSQL provides user ownership, searchable names, ordering, lifecycle state, constraints, and transactions. Object keys are internal references, not the product's complete data model.

**Why not store every file in PostgreSQL?**

That is possible, but direct object-store transfers keep the backend out of the byte path and separate large payloads from metadata queries and database backups. The cost is coordinating two systems.

**What happens if S3 succeeds but the database fails?**

The file stays pending until completion can verify storage and commit the ready state. A client can retry. Cleanup removes abandoned work when the upload expires. Final S3 deletion retains a tombstone so cleanup can remove writes that finish late. No operation claims to atomically commit both systems.

**What happens if someone guesses another file ID?**

The database query also requires the authenticated owner's ID. The API responds as though the file does not exist. A random identifier helps avoid enumeration but is not an authorization rule.

**Can an S3 upload authorization be used twice?**

Yes, until expiry. Each write creates an object version. Completion records a version ID, and download names that version, preventing a later overwrite from changing the accepted file.

**What does idempotent mean here?**

Retrying a completed finalization preserves the ready file. Retrying deletion preserves the intended absent/deleting result. Starting a new upload is a separate operation and can create a new file record; do not claim that every endpoint is idempotent.

**Why keep deletion tombstones?**

An S3 request accepted before authorization expires can finish after the file row is removed. A tombstone preserves its generated key so cleanup can remove that late write. Each sweep revisits up to 100 deleted keys; the tradeoffs are eventual removal, dependence on cleanup availability, and indefinite metadata growth without a retention policy.

**Does declaring `Content-Type` prove that a file is safe?**

No. It is supplied metadata. This version downloads files as attachments and does not render previews or execute uploads. Malware scanning and content inspection would be separate processing work.

**What changes for large files?**

Use multipart/resumable uploads, track upload parts and cancellation, and revisit expiry, cleanup, proxy limits, and timeouts. The current small single-upload limit is deliberate.

**What would you change for more users?**

First measure latency, database query plans, connection counts, failure rates, and cleanup backlog. Likely changes include cursor pagination, a shared rate limiter, independent cleanup workers, appropriate indexes, and database/compute capacity. Caching or microservices should follow a measured need.

**What remains before a public production service?**

Email verification, account recovery, stronger abuse controls, malware scanning, explicit retention/quota policies, operational dashboards and alerts, backup/restore exercises, accessibility/browser review, and load/concurrency testing at the intended traffic level.

## Practice exercises

1. Write a test that proves a second user cannot rename the first user's file.
2. Trace the exact SQL and storage changes when an upload is interrupted.
3. Simulate a storage deletion failure and explain the remaining database row.
4. Add a sort option without weakening ownership filtering.
5. Inspect the query plan for a user's paginated file listing.
6. Explain which guarantees PostgreSQL provides that local SQLite mode does not.

## A short project introduction

> I built CloudBox, a file-storage application with a FastAPI backend, SQL metadata, and private S3 object storage. I focused on ownership isolation and the lifecycle around uploads and deletion. Files move through explicit states, completion verifies storage, and S3 downloads are pinned to the accepted object version. The application has local development mode, automated tests, a Docker image, and a deployment configuration. The most interesting tradeoff was recovering safely when the database and object store disagree.

Only describe deployments, tests, measurements, and contributions you can show. Replace this introduction with your own words after studying the implementation.
