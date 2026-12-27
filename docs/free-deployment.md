# Free interview demo

The default deployment uses one Render Free Docker web service and a Neon Free project for PostgreSQL and private Object Storage. It requires no AWS account. `render.yaml` provisions no paid resources.

## Account and usage limits

Keep both providers on their Free plans. Use a Render workspace without a payment method and set its build spend limit to $0. Render can bill supplementary bandwidth when a payment method is present; its build spend limit does not cap bandwidth. Review an existing account's billing setup before treating it as a strict zero-charge deployment. [Render free limits](https://render.com/docs/free)

Neon's current Free plan includes 1 GB of database storage, 5 GB of Object Storage, 100 CU-hours per project each month, and 5 GB of egress. It has no time limit or card requirement. Check the live plan before provisioning. [Neon pricing](https://neon.com/pricing)

The Blueprint caps the demo at 20 accounts, 20 files per account, and 2 MiB per file. With both staging and ready copies, this bounds the ordinary active file dataset to about 1.6 GiB. It is not a provider-wide spending or transfer limit: repeated activity, abandoned uploads, and delayed cleanup also consume resources. Free limits can interrupt the demo instead of allowing unlimited usage.

Render sleeps after 15 minutes without inbound traffic and can take about a minute to wake. Its filesystem is temporary, so users and files live in Neon. Free Render PostgreSQL expires after 30 days; this configuration uses Neon PostgreSQL instead. [Render free limits](https://render.com/docs/free)

## Create the Neon backend

1. Create a dedicated project on Neon **Free**, preferably in a region near Render Frankfurt. Keep the project on Free.
2. Obtain a PostgreSQL connection string with TLS enabled. Store it as Render's secret `DATABASE_URL`; keep it out of Git, screenshots, and logs.
3. Create a **private** Object Storage bucket. Obtain a branch-scoped storage credential with `storage:read` and `storage:write` scopes.
4. Copy the storage SDK environment values from Neon into Render's environment settings:

| Render variable | Value supplied by Neon |
| --- | --- |
| `AWS_REGION` | Storage region |
| `S3_ENDPOINT_URL` | Branch storage endpoint |
| `S3_BUCKET` | Private bucket name |
| `AWS_ACCESS_KEY_ID` | Storage access key ID |
| `AWS_SECRET_ACCESS_KEY` | Storage secret access key |

These AWS-named variables configure boto3 to use Neon. They are not AWS account credentials. Never send the persistent credential to the browser. [Neon storage authentication](https://neon.com/docs/storage/authentication)

## Deploy the web application

1. Confirm the latest [GitHub Actions run](https://github.com/Yanir-hub/cloudbox/actions) passes, including PostgreSQL tests and the Docker build.
2. Open [Deploy CloudBox on Render](https://render.com/deploy?repo=https://github.com/Yanir-hub/cloudbox), select the intended free workspace, and review the proposed service. Its compute plan must be **Free**, with no database or persistent disk in the plan.
3. Supply `DATABASE_URL` and the five storage values above when prompted. Render generates `SECRET_KEY`. Values marked `sync: false` are requested at initial Blueprint creation; add later changes on the service's Environment page. [Blueprint secrets](https://render.com/docs/blueprint-spec#prompting-for-secret-values)
4. Deploy. The Docker command runs migrations before starting the API. Wait for a successful deployment and `/health/ready` to return `{"status":"ready"}`.
5. Restrict the storage bucket's CORS origins to the exact deployed HTTPS origin and any local origin you actively use. Allow browser `POST` uploads and needed headers. A Neon-created bucket may initially allow every origin; replace that default for the demo. [Neon CORS](https://neon.com/docs/storage/s3-compatibility)
6. Verify the transfer and ownership checks below, then add the confirmed live URL to the README and GitHub repository description or website field.

The default Render hostname supplies CloudBox's public origin and allowed host. For a custom domain, set `PUBLIC_BASE_URL` to its HTTPS origin and add the hostname to `ALLOWED_HOSTS`.

## Verify the interview demo

Create two new accounts on the deployed application; local accounts are not seeded into Neon. Upload a small disposable file, complete it, download and compare its contents, rename it, then delete it. Check that the second account cannot list or download the first account's file. Refresh after a deletion if it is still queued.

Create only the accounts needed for the interview. Set `ALLOW_REGISTRATION=false` after setup if you want to close registration; existing accounts still sign in. The 20-account cap remains a fallback while registration is open.

Before the interview, open the demo early enough for a cold start, keep two account sessions available, and use sample files. Keep a local copy ready as a fallback for provider limits or outages.

## How Neon preserves accepted file contents

Neon's S3-compatible API does not enforce object versioning. CloudBox therefore presigns browser uploads only to a staging key, `objects/{owner_id}/{file_id}`. Completion verifies the upload and copies its snapshot to `ready/objects/{owner_id}/{file_id}` using server credentials. Downloads use the ready copy, and repeated completion reuses it rather than copying a later staging upload over it. [Neon S3 compatibility](https://neon.com/docs/storage/s3-compatibility)

The staging copy is retained until deletion, so a completed file can occupy twice its displayed size. Deletion removes both keys, and durable tombstones let cleanup remove staging data from uploads that finish late. Cleanup runs while the app is active; sleeping or unavailable instances delay it. Tombstones remain in PostgreSQL until an explicit retention policy is added.
