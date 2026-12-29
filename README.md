# CloudBox ☁️

**[Open the live demo](https://cloudbox-cart.onrender.com)** · [Live API docs](https://cloudbox-cart.onrender.com/docs) · [Source on GitHub](https://github.com/Yanir-hub/cloudbox) · [Deploy your own free copy](https://render.com/deploy?repo=https://github.com/Yanir-hub/cloudbox)

The demo runs on free hosting. If it has been idle, allow about a minute for the first page to load, then create an account to try it.

A cloud file-storage application built to demonstrate backend engineering: ownership checks, database design, direct S3 uploads, failure recovery, automated tests, and deployment.

CloudBox includes a responsive browser dashboard and a documented REST API. It runs locally without cloud credentials. The default hosted-demo configuration uses Render Free, Neon PostgreSQL, and private Neon Object Storage; versioned AWS S3 remains available as a storage adapter.

## Features

- Register, sign in, and sign out using hashed passwords and revocable sessions.
- Upload files with progress feedback: 20 MiB by default locally, 2 MiB on the free demo.
- List, search, paginate, rename, download, and delete your files.
- Keep every file operation scoped to its owner.
- Track uploads as `PENDING`, `READY`, or `DELETING`.
- Retry failed deletions, clean up abandoned uploads, and reconcile late cloud writes with durable deletion tombstones.
- Use temporary upload/download authorization, with stable downloads through AWS version IDs or Neon server-side promotion.
- Inspect interactive API documentation and request IDs for troubleshooting.

Folders, public sharing, file previews, version-history UI, and collaborative editing are outside this version's scope.

## Stack

| Layer | Technology |
| --- | --- |
| API | Python 3.13+, FastAPI, Pydantic |
| Persistence | SQLAlchemy 2, Alembic, PostgreSQL; SQLite for quick local setup |
| Storage | Private Neon Object Storage for the free demo; versioned AWS S3 or local filesystem |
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
| `STORAGE_BACKEND` | `local`, `s3`, or `neon`; production requires cloud storage |
| `LOCAL_STORAGE_PATH` | `./data/objects` |
| `COOKIE_SECURE` | `false` locally; production requires `true` and HTTPS |
| `ALLOWED_HOSTS` | Comma-separated hostnames, without schemes or ports |
| `PUBLIC_BASE_URL` | Canonical public origin, for example `https://cloudbox.example.com`; required in production unless Render supplies its hostname |
| `MAX_FILE_SIZE_BYTES` | `20971520` (20 MiB) |
| `MAX_FILES_PER_USER` | `1000`, including incomplete/deleting records |
| `MAX_USERS` | `0` (uncapped locally); the hosted-demo Blueprint uses `20` |
| `UPLOAD_TTL_SECONDS` | `300` |
| `DOWNLOAD_TTL_SECONDS` | `60` |
| `UPLOAD_GRACE_SECONDS` | `120`; grace before final removal of expired upload records |
| `CLEANUP_INTERVAL_SECONDS` | `60`; `0` disables periodic cleanup |
| `SESSION_TTL_SECONDS` | `86400` |
| `ALLOW_REGISTRATION` | `true`; set `false` after creating demo accounts if desired |
| `AWS_REGION` | `us-east-1`; use the region supplied by your storage provider |
| `S3_BUCKET` | Private bucket name; AWS S3 mode requires versioning |
| `S3_ENDPOINT_URL` | Required for Neon storage; optional for AWS S3 |

Storage credentials are resolved through boto3's standard credential chain. On Render, configure `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` as secrets. For Neon mode, these contain Neon's scoped storage credentials, and no AWS account is needed. For AWS-hosted compute, prefer an assigned IAM role. CloudBox never sends persistent storage credentials to the browser.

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

Deletion immediately blocks downloads. Its `DELETING` record can remain until the upload authorization expires plus the grace period. The dashboard can show this pending state before cleanup removes the row. Final cloud deletion also records a durable tombstone: cleanup revisits deleted keys in batches of up to 100, removing late objects or versions. Cleanup outages delay this reconciliation, and tombstone metadata grows until an explicit retention policy is introduced.

## Deploy

Follow [the free deployment guide](docs/free-deployment.md). The repository's `render.yaml` creates one **Free** Docker web service. PostgreSQL and object storage come from a separate **Neon Free** project; the Blueprint creates no paid database or disk.

Use a Render workspace without a payment method and set its build spend limit to $0. A free compute plan alone does not prevent account-level bandwidth overages when a payment method is present. Neon must remain on its Free plan. [Render limits](https://render.com/docs/free), [Neon pricing](https://neon.com/pricing)

The demo limits registration to 20 accounts and uploads to 20 files per account, 2 MiB per file. Neon keeps a staging copy plus a stable download copy, so the active dataset can use roughly 1.6 GiB. Provider quotas, compute, transfer, and cleanup still have separate limits. Existing local demo accounts are not copied to the hosted database.

Render sleeps after 15 idle minutes; reopening can take about a minute. Open the demo before the interview. The Docker startup command applies migrations, and Render waits for passing GitHub checks before automatic updates.

For an AWS deployment, use `STORAGE_BACKEND=s3` and follow [S3 setup](docs/s3-setup.md). That route can incur AWS and hosting charges and is outside the free demo configuration.

## Update GitHub

The project is published at [Yanir-hub/cloudbox](https://github.com/Yanir-hub/cloudbox). After making and checking a local change:

```bash
git add .
git commit -m "Describe your change"
git push
```

Review `git status` before publishing. Local data, `.env`, credentials, and virtual environments must remain excluded.

## Understand the project

- [Architecture and failure recovery](docs/architecture.md)
- [Design decisions and tradeoffs](docs/decisions.md)
- [Interview study and demo guide](docs/interview-guide.md)
- [Private S3 setup](docs/s3-setup.md)
- [Free hosting and Neon setup](docs/free-deployment.md)

This is a portfolio-scale application. It deliberately uses one backend service, offset pagination, and a small scheduled cleanup loop. Email verification, password recovery, malware scanning, organization sharing, distributed rate limiting, and high availability would be additional work before running a broad public file-hosting service.
