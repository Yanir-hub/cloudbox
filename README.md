# CloudBox ☁️

A cloud file-storage application built to demonstrate backend engineering: ownership checks, database design, direct S3 uploads, failure recovery, automated tests, and deployment.

CloudBox includes a responsive browser dashboard and a documented REST API. It runs locally without an AWS account, and includes a production configuration for PostgreSQL and private AWS S3 storage.

## Features

- Register, sign in, and sign out using hashed passwords and revocable sessions.
- Upload files with progress feedback and a configurable 20 MiB default limit.
- List, search, paginate, rename, download, and delete your files.
- Keep every file operation scoped to its owner.
- Track uploads as `PENDING`, `READY`, or `DELETING`.
- Retry failed deletions, clean up abandoned uploads, and reconcile late S3 writes with durable deletion tombstones.
- Use temporary S3 upload/download authorization with version-pinned downloads.
- Inspect interactive API documentation and request IDs for troubleshooting.

Folders, public sharing, file previews, version-history UI, and collaborative editing are outside this version's scope.

## Stack

| Layer | Technology |
| --- | --- |
| API | Python 3.13+, FastAPI, Pydantic |
| Persistence | SQLAlchemy 2, Alembic, PostgreSQL; SQLite for quick local setup |
| Storage | Private versioned S3 in production; filesystem for local development |
| Authentication | Argon2 password hashing, signed cookies, database sessions, CSRF tokens |
| Frontend | HTML, CSS, and JavaScript served by the application |
| Delivery | Docker, Docker Compose, GitHub Actions, Render Blueprint |

## Run locally

Install Python 3.13 or newer. Docker and AWS credentials are optional.

**Windows PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -c constraints.txt -e '.[dev]'
Copy-Item .env.example .env
python -m alembic upgrade head
python -m uvicorn app.main:app --reload
```

If PowerShell blocks virtual-environment activation, use `.\.venv\Scripts\python.exe` in place of `python`; changing the machine's execution policy is unnecessary.

**macOS / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -c constraints.txt -e '.[dev]'
cp .env.example .env
python -m alembic upgrade head
python -m uvicorn app.main:app --reload
```

Open [CloudBox](http://127.0.0.1:8000) and create an account. The [interactive API reference](http://127.0.0.1:8000/docs) and [OpenAPI document](http://127.0.0.1:8000/openapi.json) are served by the same application.

The default database is `data/cloudbox.db`, and file contents are stored under `data/objects/`. These paths and `.env` are excluded from Git. Use one local application process with filesystem storage.

`constraints.txt` records the dependency versions exercised during development. Pip still resolves any additional dependencies required by your platform.

## Run with Docker and PostgreSQL

```bash
docker compose up --build
```

Open [CloudBox](http://127.0.0.1:8000). Compose starts PostgreSQL 16, waits for its health check, applies migrations, and starts CloudBox. Named volumes preserve metadata and local file contents across restarts. This Compose setup uses development credentials and filesystem storage.

```bash
docker compose down
```

Stopping the containers preserves the volumes. Export or back up data before intentionally removing volumes.

## Configuration

Copy `.env.example` for development. Production platforms should inject environment variables through their secret/configuration settings.

| Variable | Default / meaning |
| --- | --- |
| `APP_ENV` | `development`; use `production` for deployment |
| `SECRET_KEY` | Development value only; production requires a unique value of at least 32 characters |
| `DATABASE_URL` | `sqlite:///./data/cloudbox.db`; production requires PostgreSQL |
| `STORAGE_BACKEND` | `local` or `s3`; production requires `s3` |
| `LOCAL_STORAGE_PATH` | `./data/objects` |
| `COOKIE_SECURE` | `false` locally; production requires `true` and HTTPS |
| `ALLOWED_HOSTS` | Comma-separated hostnames, without schemes or ports |
| `PUBLIC_BASE_URL` | Canonical public origin, for example `https://cloudbox.example.com`; required in production unless Render supplies its hostname |
| `MAX_FILE_SIZE_BYTES` | `20971520` (20 MiB) |
| `MAX_FILES_PER_USER` | `1000`, including incomplete/deleting records |
| `UPLOAD_TTL_SECONDS` | `300` |
| `DOWNLOAD_TTL_SECONDS` | `60` |
| `UPLOAD_GRACE_SECONDS` | `120`; grace before final removal of expired upload records |
| `CLEANUP_INTERVAL_SECONDS` | `60`; `0` disables periodic cleanup |
| `SESSION_TTL_SECONDS` | `86400` |
| `ALLOW_REGISTRATION` | `true`; set `false` after creating demo accounts if desired |
| `AWS_REGION` | `us-east-1`; must match the bucket region |
| `S3_BUCKET` | Required when using S3; bucket must have versioning enabled |
| `S3_ENDPOINT_URL` | Optional endpoint override for a compatible service |

AWS credentials are resolved through boto3's standard credential chain. On Render, configure `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` as secrets. On AWS-hosted compute, prefer an assigned IAM role. CloudBox never sends AWS credentials to the browser.

Generate a production secret with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Render's `RENDER_EXTERNAL_HOSTNAME` is automatically added to the allowed hosts and supplies the default public HTTPS origin. For a custom domain, set `PUBLIC_BASE_URL=https://cloudbox.example.com` and add that hostname to `ALLOWED_HOSTS`. Other production hosts must set `PUBLIC_BASE_URL`. The explicit origin lets CSRF checks work behind a reverse proxy without trusting arbitrary forwarded headers.

## API overview

| Method | Path | Behavior |
| --- | --- | --- |
| `GET` | `/api/auth/session` | Get the current user and CSRF token |
| `POST` | `/api/auth/register` | Create an account and session |
| `POST` | `/api/auth/login` | Create a session |
| `POST` | `/api/auth/logout` | Revoke the current session |
| `GET` | `/api/files` | List files using `q`, `page`, and `page_size` |
| `POST` | `/api/files/uploads` | Create a pending file and get upload instructions |
| `PUT` | `/api/files/{id}/content` | Upload raw bytes when using local storage |
| `POST` | `/api/files/{id}/complete` | Verify storage and finalize the file |
| `PATCH` | `/api/files/{id}` | Rename a file |
| `POST` | `/api/files/{id}/download` | Get authorized download access |
| `DELETE` | `/api/files/{id}` | Delete, or queue a deletion for retry |
| `GET` | `/health/live` | Process health |
| `GET` | `/health/ready` | Database readiness |

Start an API session by calling `/api/auth/session`, keeping the returned cookie, and including its `csrf_token` in an `X-CSRF-Token` header on modifying API requests. Login and registration return a fresh token. The browser dashboard handles this automatically. S3 uploads use only the temporary form fields returned by the API; they do not receive the session cookie or CSRF token.

Errors contain an `error` object with a stable `code` and human-readable `message`, plus a `request_id`. Requests also receive an `X-Request-ID` response header.

## Checks and maintenance

```bash
python -m pytest
python -m ruff check .
python -m ruff format --check .
```

The test suite covers ownership isolation, authentication/CSRF, upload completion and limits, retries, and storage behavior. Tests run without real AWS credentials. CI runs the suite against SQLite and PostgreSQL, and builds the Docker image.

To exercise PostgreSQL locally, point `TEST_DATABASE_URL` at a **dedicated test database**, then run pytest. The test fixtures reset that database's application tables. Do not use a database containing data you want to keep.

Maintenance commands use the same configuration as the web application:

```bash
python -m app.cli check-storage
python -m app.cli cleanup
```

Cleanup normally runs inside the application at the configured interval. A scheduled invocation of `cleanup` can also run it. Production logs go to stdout with request IDs; never add passwords, cookie values, or signed S3 URLs to log messages.

Deletion immediately blocks downloads. Its `DELETING` record can remain until the upload authorization expires plus the grace period. The dashboard can show this pending state before cleanup removes the row. Final S3 deletion also records a durable tombstone: cleanup revisits deleted keys in batches of up to 100, removing versions from uploads that finished late. Cleanup outages delay this reconciliation, and tombstone metadata grows until an explicit retention policy is introduced.

## Deploy

The repository includes deployment configuration; it does not contain a provisioned live service.

1. Create a dedicated, private S3 bucket with versioning enabled. Follow [S3 setup](docs/s3-setup.md) for access permissions and browser CORS.
2. Push this repository to GitHub.
3. In Render, create a Blueprint from the repository's `render.yaml`.
4. Review the paid web/database resources and current provider pricing. Supply the bucket name, AWS region, and scoped AWS credentials when prompted.
5. Deploy. The Docker startup command applies migrations before starting the API. Production startup rejects an insecure cookie configuration, SQLite, filesystem storage, a missing public origin, or an unversioned S3 bucket. Render supplies the public origin automatically; a custom domain requires `PUBLIC_BASE_URL`.
6. Add the exact deployed HTTPS origin to the bucket CORS configuration. Create two accounts and test upload, download, rename, deletion, and ownership isolation.

The Blueprint uses a single application instance and a private database connection. Render waits for passing GitHub checks before automatic deployments. See the [Render Blueprint reference](https://render.com/docs/blueprint-spec) for current platform fields and plan IDs.

For an interview demo, keep the uploaded dataset small, use disposable sample files, and document the deployed URL in this README after deployment. Remove the Render resources and all S3 object versions when retiring the demo; deleting application files alone does not delete the bucket or database service.

## Publish to GitHub later

Create an empty GitHub repository, review `git status`, and verify that `.env`, credentials, `data/`, and virtual environments are excluded before publishing.

```bash
git add .
git commit -m "Build CloudBox file storage application"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/cloudbox.git
git push -u origin main
```

Replace the placeholder URL with your own repository. No GitHub publication is performed by local setup.

## Understand the project

- [Architecture and failure recovery](docs/architecture.md)
- [Design decisions and tradeoffs](docs/decisions.md)
- [Interview study and demo guide](docs/interview-guide.md)
- [Private S3 setup](docs/s3-setup.md)

This is a portfolio-scale application. It deliberately uses one backend service, offset pagination, and a small scheduled cleanup loop. Email verification, password recovery, malware scanning, organization sharing, distributed rate limiting, and high availability would be additional work before running a broad public file-hosting service.
