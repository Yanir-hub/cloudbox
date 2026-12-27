# Private S3 setup

CloudBox's production storage adapter uses a dedicated **private, versioned bucket**. The backend creates short-lived upload forms and download URLs after checking file ownership. The bucket does not serve a public website.

## 1. Create the bucket

In AWS S3, create a general-purpose bucket with a globally unique name in your chosen region.

- Keep **Block all public access** enabled.
- Use **Bucket owner enforced** object ownership; ACLs are disabled.
- Enable **bucket versioning**. CloudBox refuses unversioned S3 storage because completed downloads are pinned to a version ID.
- Keep default server-side encryption enabled. SSE-S3 is sufficient for the example permissions below. A customer-managed KMS key requires additional KMS permissions and configuration.
- Use a bucket dedicated to CloudBox so its retention and access rules are easy to reason about.

Set `AWS_REGION` to the bucket region, `S3_BUCKET` to its name, and `STORAGE_BACKEND=s3`.

## 2. Give the backend scoped access

Use a dedicated IAM principal with this policy, replacing every `YOUR_BUCKET_NAME`. On AWS-hosted compute, attach it to an application role. On a host without AWS role integration, provide that principal's access keys through the hosting platform's secret settings, and rotate them when appropriate.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadBucketVersioning",
      "Effect": "Allow",
      "Action": "s3:GetBucketVersioning",
      "Resource": "arn:aws:s3:::YOUR_BUCKET_NAME"
    },
    {
      "Sid": "ListCloudBoxObjectsAndVersions",
      "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:ListBucketVersions"],
      "Resource": "arn:aws:s3:::YOUR_BUCKET_NAME",
      "Condition": {
        "StringLike": {"s3:prefix": "objects/*"}
      }
    },
    {
      "Sid": "ManageCloudBoxObjects",
      "Effect": "Allow",
      "Action": [
        "s3:PutObject",
        "s3:GetObject",
        "s3:GetObjectVersion",
        "s3:DeleteObject",
        "s3:DeleteObjectVersion"
      ],
      "Resource": "arn:aws:s3:::YOUR_BUCKET_NAME/objects/*"
    }
  ]
}
```

There is no separate `s3:HeadObject` IAM action; object metadata inspection uses read-object permissions. Versioned reads and removal need their explicit version permissions. The backend does not need permissions to make the bucket public, edit bucket policies, change versioning, or delete the bucket.

CloudBox object keys have the form `objects/{owner_id}/{file_id}`. The server generates both IDs. Storage keys are never accepted from a browser as an access grant.

## 3. Allow browser uploads from the application origin

In the bucket's **Permissions → Cross-origin resource sharing (CORS)** section, add this JSON. Replace the example origin with the exact HTTPS origin of your deployed application. An origin contains the scheme and hostname, plus a port when applicable; it has no trailing path.

```json
[
  {
    "AllowedOrigins": ["https://YOUR_APP.onrender.com"],
    "AllowedMethods": ["POST"],
    "AllowedHeaders": ["*"],
    "ExposeHeaders": [],
    "MaxAgeSeconds": 300
  }
]
```

The browser uses a multipart POST with the fields returned by CloudBox. It does not send the app's cookie, authorization headers, or CSRF token to S3. Downloads navigate to a presigned attachment URL rather than reading its response with JavaScript, so this upload-only rule is sufficient for the dashboard.

For local development against the real bucket, add the exact local origin you use, such as `http://127.0.0.1:8000`. Remove development origins when they are no longer needed. CORS controls browser access; the signed policy and IAM permissions still authorize the upload.

See AWS's [CORS configuration reference](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ManageCorsUsing.html).

## 4. Configure and verify the app

```dotenv
STORAGE_BACKEND=s3
AWS_REGION=eu-central-1
S3_BUCKET=YOUR_BUCKET_NAME
```

Supply credentials through environment secrets or an IAM role, then run:

```bash
python -m app.cli check-storage
```

For a full production deployment, also set `APP_ENV=production`, a unique `SECRET_KEY`, PostgreSQL `DATABASE_URL`, `COOKIE_SECURE=true`, and the correct allowed hosts. Set `PUBLIC_BASE_URL=https://cloudbox.example.com` for your custom hostname or non-Render host; Render otherwise supplies its default HTTPS origin automatically. Use that same deployed HTTPS origin in CORS.

Test with two accounts: upload a small file, finalize it, download it, verify isolation, and delete it. Inspect both the database state and S3 object versions. The API's database readiness probe does not independently prove that every S3 permission or browser CORS rule is correct; the real transfer verifies those together.

## 5. Understand expiry and removal

By default, upload authorization lasts five minutes, while download access lasts one minute. Presigned requests can be reused while valid. CloudBox stores the accepted version ID so a later write does not silently replace a ready file's contents. AWS documents this reuse behavior in its [presigned URL guide](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html).

Deleting a file immediately removes its download eligibility. Its deletion record can remain until the outstanding upload authorization has expired plus the configured grace period. Cleanup retries removal of every object version and delete marker for that exact key. Final deletion atomically replaces the file row with a durable deletion tombstone.

Do not add a general rule that expires all noncurrent versions after a fixed age: a ready file may intentionally reference a noncurrent version. Similarly, Object Lock, legal holds, MFA Delete, or policies denying version deletion require an explicit retention design and can prevent CloudBox cleanup from succeeding.

An upload accepted before its authorization expires can finish after the grace period. To remove these late writes, each cleanup sweep revisits up to 100 tombstones, oldest checked first, and deletes any versions that have appeared for those exact keys. Tombstones remain indefinitely. Cleanup outages delay removal, and large tombstone counts increase revisit time and metadata use. A larger service should add cleanup/backlog alerts and consider object events plus an explicit retention design.

When retiring the demo, remove the hosting resources and empty **all versions and delete markers** before deleting the bucket. A versioned bucket can still contain billable data after ordinary object deletion.
