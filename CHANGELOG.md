# Changelog

## 1.0.1 - 2026-12-30

- **Uploads and exports.** The service checks rate limits before reading uploads. It rejects export requests
  before reading the body if `Content-Length` exceeds the size limit.
  CSV and XLSX share a separate limit of 10 requests per IP per minute per worker by default.
  Invalid multipart uploads now return `invalid_multipart`.
- **Daily quota.** Invalid PDFs and missing provider credentials no longer consume quota. Docker now has writable
  quota storage at `/app/var`. Compose mounts `quota-data` there. With standalone Docker, mount a volume there
  to keep counts across container replacements.
  SQLite uses WAL mode. Set `QUOTA_HASH_SECRET` to protect stored IP hashes with a secret key.
- **Configuration.** Process variables take precedence over `.env`. The service validates model settings and
  reuses provider clients across pages and retries. `MODEL_TIMEOUT_SECONDS` sets the client network timeout.
  It defaults to 60 seconds, capped by the document timeout. OpenAI applies it per network operation.
  Credentialed CORS requests require explicit origins. Allowed methods are GET, POST and OPTIONS.
- **Privacy and monitoring.** JSON document results and NDJSON streams use `Cache-Control: no-store`.
  The internal cache separates provider configurations and uses a monotonic clock for expiry.
  Request IDs are validated and isolated per request.
  Structured logs retain extra fields. Uptime uses a monotonic clock. Prometheus metrics now escape label values
  and include latency buckets for longer requests. `METRICS_ENABLED=false` disables both `/metrics`
  and `/api/v1/telemetry`.
- **Rendering.** The service releases upload memory and PDF resources sooner. Transparent grayscale images
  now render on white.
- **Maintenance.** Updated English route documentation, production settings, table warnings and bug report
  guidance. CI now checks scripts, enforces coverage and runs web, application lifecycle and PDF rendering tests.

## 1.0.0 - 2026-12-26

- **Compatibility.** HTTP errors now return a stable `code` and an English `message` in place of `detail`.
  Partial results now list error objects in `errors` instead of strings, one per failed page.
  Clients should use `code` for decisions. See [openapi.json](openapi.json) for the full API contract.
- **Live progress.** `POST /api/v1/documents/process/stream` streams page progress as NDJSON.
  Read through the final `result` or `error` event, even on HTTP 200.
- **Upload privacy.** The upload form explains how the service handles documents. Cache hits now use
  the current upload's sanitized filename and a new document ID.
- **Daily limit.** Set `DAILY_DOCUMENT_LIMIT` to cap processing attempts per IP across both upload endpoints.
  SQLite stores the counts. The limit resets at midnight UTC and excludes cache hits. It is off by default.
- **Table exports.** Send one table from `data.unified_tables` to `POST /api/v1/tables/export/{format}`
  to download it as CSV or XLSX. Exports use no model calls or daily quota.

## 0.3.0 - 2026-12-25

- **Tables.** Each table in `data.unified_tables` now lists its `source_pages` and `joins`. Each join records
  the two page numbers and the reason for joining.
- **Compatibility.** Page blocks no longer include the model's self-reported `confidence`. Clients should
  also accept the new `join_rejected` code in `data.table_warnings`.
- **Extraction defaults.** The default model changed from `gemini-3.8-flash` to `gemini-3.5-flash-lite`.
  It completed both synthetic runs at 150 DPI with one image per call. Sending the previous page as
  context did not improve the scan scores. Set `OPENAI_MODEL` to override the default.
- **Evaluation.** A synthetic PDF generator provides expected answers. The evaluation runner checks table
  joining offline and supports resumable model runs with a call limit. After joining, all 81 cells in six
  clean PDFs and all 39 cells in one simulated scan matched. These samples cannot predict accuracy on real
  documents. Scores exclude signatures, captions and prose. The README shows the pipeline and results.

## 0.2.0 - 2026-12-23

First tagged release. DocuStruct extracts structured JSON from PDFs of 1 to 10 pages using Gemini or OpenAI.

- **Partial results.** When extraction fails on some pages, the API returns the successful pages and lists the
  missing page numbers in `data.failed_pages`. Partial results are never cached. If extraction fails on every
  page, the API returns HTTP 502.
- **Tables.** Continued rows follow column names even when headers change order. Wide tables join only when
  both halves have the same row count. Check `data.table_warnings` for extra cells, uneven halves and conflicting
  values in repeated columns.
- **Operations.** PDF rendering runs outside the event loop. Shutdown waits for active requests up to the
  configured timeout. Logs omit upload names and model responses.
- **Compatibility.** Clients should check `status` for `partial_success` even on HTTP 200. Rate limits use the
  connection address by default. Behind a trusted proxy, set `CLIENT_IP_HEADER` to a header the proxy overwrites.
