# Local demo measurements

Run `uv run python -m scripts.measure_demo` from the repository root.
The script starts a fresh Uvicorn process on a local loopback port. It disables tracing,
the document cache and the daily quota. It mocks the extractor before serving requests.
Both processes ignore the project `.env` file and run with empty provider and tracing keys.
No provider calls or real documents are needed.

One run on Windows on 2026-12-26 gave these client timings.

| Request | HTTP status | Elapsed |
| --- | --- | --- |
| Process launch through the first response from `GET /api/v1/health` | 200 | 6.616 s |
| Upload at the default 25 MiB file limit (26,214,400 bytes) | 200 | 0.465 s |
| Upload one byte over the limit | 413 | 0.194 s |
| Extraction delayed by 15 seconds with a 10-second document timeout | 504 | 10.008 s |

The uploads use `POST /api/v1/documents/process`. The script pads a synthetic one-page PDF
in memory and keeps the PDF trailer readable. Rendering runs normally. The first extraction
returns immediately and the next waits. The timeout test uses the original small PDF.
The default `DOCUMENT_TIMEOUT_SECONDS` is 600. The run uses 10 seconds to exercise the
rendering and extraction deadline. It does not measure a 600-second request or provider latency.

## Before choosing a host

Repeat the checks through the public endpoint on each candidate host. Verify that its proxy
accepts the file plus multipart overhead. The application allows up to 64 KiB of overhead.
Measure the longest request the host permits, including idle limits for streaming responses,
and check whether the application can return its own timeout response. Measure startup after
scale-to-zero across several runs. Local startup excludes image pulls and platform scheduling.
These local results leave the hosting decision open.

## Deploying the public demo on Vercel

DocuStruct is configured for Vercel's zero-config FastAPI preset with Fluid Compute:

- **Entrypoint detection**: `app.py` at the repository root exposes `app` from `docustruct.main`
  (adding `src/` to `sys.path` if needed). Vercel detects `app.py` automatically without needing
  legacy `builds` or `routes` entries in `vercel.json` (which would disable the native FastAPI
  preset and Fluid Compute).
- **Dependency installation**: Vercel installs Python 3.12 (`.python-version`) and locked
  dependencies from `pyproject.toml` and `uv.lock`, while `.vercelignore` excludes non-runtime
  files (`tests/`, `docs/`, `scripts/`, container files, and local caches).
- **Request body limit (`MAX_UPLOAD_SIZE_MB=4`)**: Vercel Functions enforce a hard 4.5 MB request
  body limit. Because DocuStruct allows up to 64 KiB of multipart overhead on top of the uploaded
  file, configure `MAX_UPLOAD_SIZE_MB=4` (4 MiB = 4,194,304 bytes) on Vercel so valid uploads stay
  below 4.5 MB and oversized files receive DocuStruct's structured HTTP `413` response.

### Shared daily quotas with Neon

Serverless functions do not share a persistent local filesystem across invocations or instances.
To enforce `DAILY_DOCUMENT_LIMIT` consistently on Vercel, back the quota counter with Neon
PostgreSQL via `DATABASE_URL`.

### 1. Neon schema setup

Create a Neon database and copy its **pooled** connection string (hostname containing `-pooler`)
with `sslmode=require`, for example:

```text
postgresql://<user>:<password>@<endpoint>-pooler.<region>.aws.neon.tech/<database>?sslmode=require
```

DocuStruct connects with `prepare_threshold=None` so it works with Neon's PgBouncer transaction
pooling, and it creates the `usage` table automatically on cold start if needed. You can also
pre-create the table in the Neon SQL Editor:

```sql
CREATE TABLE IF NOT EXISTS usage (
    day TEXT,
    visitor BYTEA,
    attempts BIGINT,
    PRIMARY KEY (day, visitor)
);
```

### 2. Vercel environment variables

Configure these environment variables in your Vercel project (for Preview and Production):

| Variable | Recommended value | Notes |
| --- | --- | --- |
| `GEMINI_API_KEY` (or `OPENAI_API_KEY`) | Provider API key | Stored as a secret; set `GEMINI_API_KEY` for the default Gemini model or `OPENAI_API_KEY` with a `gpt-*` `OPENAI_MODEL`. |
| `MAX_UPLOAD_SIZE_MB` | `4` | Keeps 4 MiB uploads plus 64 KiB multipart overhead below Vercel's hard 4.5 MB request body limit. |
| `DOCUMENT_TIMEOUT_SECONDS` | Below Vercel function timeout (e.g., `120`) | Ensures DocuStruct returns a structured HTTP `504` before Vercel terminates the function. |
| `DATABASE_URL` | Neon pooled URL (`?sslmode=require`) | Stored as a secret; enables PostgreSQL quota storage. |
| `DAILY_DOCUMENT_LIMIT` | Positive integer (e.g., `5`) | Uncached document attempts per client IP per UTC day. |
| `QUOTA_HASH_SECRET` | Strong random secret | Enables HMAC-SHA256 for visitor digests; use the same value across all instances. |
| `CLIENT_IP_HEADER` | `X-Forwarded-For` | Reads the client IP injected by Vercel's edge proxy. |
| `CACHE_ENABLED` | `false` | Prevents sharing cached extraction results across public demo visitors. |
| `LANGSMITH_TRACING` | `false` (or unset) | Keeps tracing off so uploaded page images and extracted content are not sent to LangSmith. |

### 3. Local fallback

For local development and single-host self-hosted installations, leave `DATABASE_URL` unset or empty.
DocuStruct automatically falls back to SQLite at `DAILY_QUOTA_DB` (`var/quota.sqlite3` by default).

### 4. Verify shared quota persistence in Vercel Preview

1. Set the Preview environment variables above, temporarily using `DAILY_DOCUMENT_LIMIT=1` (or your desired test limit).
2. Deploy a Preview branch and upload a small synthetic PDF to `POST /api/v1/documents/process` (or `/api/v1/documents/process/stream`). Confirm HTTP `200`.
3. Immediately upload again from the same IP and confirm HTTP `429` with `{"code":"daily_limit_exceeded",...}` and a `Retry-After` header.
4. Trigger a fresh serverless instance (wait for scale-to-zero or trigger a Preview redeploy with no code change) and upload again from the same IP. Confirm the response is still HTTP `429` `daily_limit_exceeded`, proving the counter persisted outside the function instance.
5. In the Neon SQL Editor, verify a single row exists for today's UTC date with no raw IP stored:

   ```sql
   SELECT day, octet_length(visitor) AS digest_bytes, attempts FROM usage ORDER BY day DESC;
   ```

   Expect `digest_bytes = 32` and `attempts = 1` (or your configured limit).
6. Restore `DAILY_DOCUMENT_LIMIT` to the intended demo value when done.

## Production measurements on Vercel (2026-12-31)

The public demo is deployed on **Vercel Hobby (Fluid Compute)** at
`https://docu-struct.vercel.app`, backed by **Neon PostgreSQL** (`DATABASE_URL` pooled) with
`MAX_UPLOAD_SIZE_MB=4`, `DOCUMENT_TIMEOUT_SECONDS=120`, `DAILY_DOCUMENT_LIMIT=5`,
`CLIENT_IP_HEADER=X-Forwarded-For`, `CACHE_ENABLED=false`, and `LANGSMITH_TRACING=false`.

| Check through Vercel's public proxy | HTTP status | Elapsed | Notes |
| --- | --- | --- | --- |
| Cold start after redeploy (`GET /api/v1/health`) | 200 | 0.850 s – 1.871 s | Measured on fresh deployments; warm responses took 0.258 s – 0.434 s. |
| Home page (`GET /`) | 200 | 0.282 s – 0.412 s | Privacy notice and `4 MB` upload limit rendered. |
| Upload `4 MiB + 1 B` (4,194,305 bytes) | 413 | 13.848 s | `application/json` `file_too_large` from DocuStruct (confirms 4 MiB + multipart overhead reaches the app). |
| Upload `4.6 MiB` (4,823,449 bytes) | 413 | 13.832 s | `text/plain` `FUNCTION_PAYLOAD_TOO_LARGE` from Vercel's 4.5 MB edge cap. |
| Streaming 1-page synthetic PDF (`POST /api/v1/documents/process/stream`, 549 bytes) | 200 | 3.221 s | `application/x-ndjson`; 3 progressive events at 1.582 s, 3.219 s, and 3.220 s. |
| Post-redeploy quota check (temporary `DAILY_DOCUMENT_LIMIT=1`) | 429 | 0.425 s | `daily_limit_exceeded` + `Retry-After: 23688` with 0 model calls; Neon `usage` row confirmed `digest_bytes = 32` and `attempts = 1`. |

With Fluid Compute on Vercel Hobby (300 s maximum function duration), setting
`DOCUMENT_TIMEOUT_SECONDS=120` ensures DocuStruct returns its own structured HTTP `504` before
the platform terminates long-running requests.

### Provider request budget

`VisionExtractorService.aextract_page` sends 1 model request per page in the normal path and
retries transient errors up to `max_attempts = 4`. A document with `P` pages
(`1 <= P <= MAX_PAGES_PER_DOCUMENT`, default `10`) therefore consumes `P` model requests normally
and up to `4 * P` under sustained retries.

With the Gemini free-tier budget (~20 requests/day), `DAILY_DOCUMENT_LIMIT=5` comfortably covers
typical 1–2 page synthetic demo documents. If public usage grows or larger multi-page PDFs risk
exhausting the daily provider quota, lower `MAX_PAGES_PER_DOCUMENT` (for example, to `3` or `5`)
or `DAILY_DOCUMENT_LIMIT` in Vercel without code changes.
