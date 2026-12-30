# DocuStruct

A service that reads PDFs of 1 to 10 pages and returns their content as JSON: tables, identity documents, signatures and stamps, headings and paragraphs, in the order they appear on the page.

I built it for scanned documents that mix several things: for example, an official resolution with a table that continues on the next page, a photocopy of an ID card in the middle and a signature with a stamp at the end.

## Upload privacy

**Use only synthetic PDFs without personal or confidential data in the public demo.**
DocuStruct renders PDFs in memory. On a cache miss, it sends images of entire pages to the configured
model provider for extraction. The provider's data use and retention policies apply.
If you enable LangSmith tracing, traces may also include page images and extracted content.
Leave tracing off for a public demo.

By default, each process caches up to 50 complete results in memory (`CACHE_MAX_ENTRIES`).
Results are valid for one hour (`CACHE_TTL_SECONDS=3600`). The cache checks expiry on lookup,
so expired results can remain in memory until lookup, eviction, cache clearing or process exit.
Visitors who upload identical PDF bytes with the same settings share the extracted content.
Each response uses the current upload's sanitized filename and a new document ID.
The cache status can reveal that someone uploaded the same PDF recently.
Set `CACHE_ENABLED=false` for a public demo.
The optional [daily limit](#daily-document-limit)
stores IP-derived counters in SQLite or PostgreSQL.

## How it works

```mermaid
flowchart TD
    api[FastAPI receives a PDF] --> cache{Result in memory cache?}
    cache -->|Yes| response[JSON response]
    cache -->|No| render[Render each page with pypdfium2]
    render --> extract[Extract blocks with Gemini or OpenAI]
    extract --> validate[Validate blocks with Pydantic]
    validate --> join[Join split tables in Python]
    join --> response
```

1. **PDF to images.** Each page is converted to an image at 150 DPI with `pypdfium2`, in memory, without writing files to disk.
2. **Extraction.** Each page is sent to a multimodal model (Gemini or OpenAI) through LangChain. The model returns the blocks on the page, and the response is validated with Pydantic models. Each page gets up to 4 attempts. Only rate limits, timeouts, network errors and server errors are retried. An answer that the model did not finish is an error and is never returned as a page.
3. **Joining tables.** A Python step, without the LLM, joins the tables that were split across pages or blocks:
   - Rows with the same headers, in any order, are placed under their column names. Headers are compared by whole words, ignoring case and accents. Currency symbols, `%` and `#` count as words.
   - Rows without headers are added by position, only if the number of columns matches, the model saw that the table goes on and the part before them kept the same columns in the same order.
   - A table that the model did not mark is joined only if it has the same headers, continues right at the top of the next page and nothing suggests another table or document.
   - If the table was too wide and the missing columns appear separately, they are added as new columns, only if both halves have the same number of rows. A column of both halves is kept once if its values are the same, and twice if not. Columns with a blank or numbered header are always added.
   - A first row that repeats the headers is dropped.
   - Cells beyond the headers are kept in new columns (`Col_N`) and reported.

   When the match is not certain, the tables stay separate.

Text that is crossed out or covered is marked as `[DATO_CENSURADO]` ("redacted data"), without shifting the other cells in the row.

The service caches only complete results. While a result is in memory, uploading the same PDF with the same
settings skips rendering, extraction and table joining.

## Evaluation

We ran `gemini-3.5-flash-lite` at 150 DPI with one page per call and temperature set to 0.
All pages succeeded on the first attempt. The scan baseline used a rotated, noisy copy of the
two-page split table from the clean set.

| Synthetic sample | Documents | Pages | Raw cells | Cells after joining | Expected joins found | False joins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Clean PDFs](docs/results/gemini-clean.json) | 6 | 7 | 87/87 | 81/81 | 2/2 | 0 |
| [Scan baseline](docs/results/issue15-split-baseline.json) | 1 | 2 | 42/42 | 39/39 | 1/1 | 0 |

The scorer compares the model's page output and the final tables with known answers. Each cell,
including each header, must match exactly by table, row and column. Joining removes repeated headers
and, in one clean case, a duplicate column. A join counts when the expected pair of table fragments
appears together. A separate offline check runs the joiner on the known page blocks.

The clean run also matched all four ID card fields and the one redaction, with no extra redactions.
The scan had neither cards nor redactions. These small samples cannot predict accuracy on real documents.
Scores exclude signatures, captions and prose. Results can vary between runs.

See the [scoring rules and instructions for repeating the runs](docs/evaluation.md).

## Stack

Python, FastAPI, LangChain, Pydantic, pypdfium2, Docker and GitHub Actions.

## Running it locally

You need [uv](https://docs.astral.sh/uv/) (or Docker) and an API key for Gemini (Google AI Studio) or OpenAI.

Create a `.env` file in the root folder. For Gemini, this is enough:

```env
GEMINI_API_KEY=your_key
```

The default model is `gemini-3.5-flash-lite`. To use another one, set `OPENAI_MODEL`, which has that name even when the model is from Gemini; the provider is chosen from the model name. To use OpenAI, set `OPENAI_API_KEY` and a `gpt-...` model. With `OPENAI_BASE_URL` you can also point to an OpenAI-compatible server, such as Ollama or vLLM.

The limits (file size, pages, DPI, requests per minute, cache, etc.) can also be changed with environment variables. They are all in `src/docustruct/core/config.py`.

With uv, which also installs Python 3.12 if you don't have it:

```bash
uv sync
uv run poe dev
```

With Docker:

```bash
docker compose up -d --build
```

Then open http://localhost:8000 to use the web interface, or http://localhost:8000/docs to try the API.

## API

The full OpenAPI specification is exported to [openapi.json](openapi.json). Regenerate it with `uv run poe openapi` after changing endpoints or schemas.

| Method | Path | What it does |
| --- | --- | --- |
| POST | `/api/v1/documents/process` | Takes the PDF in the `file` field and returns the JSON |
| POST | `/api/v1/documents/process/stream` | Streams page progress and the result as NDJSON |
| POST | `/api/v1/tables/export/{format}` | Downloads one table as `csv` or `xlsx` |
| GET | `/api/v1/health` | Service status and configured model |
| GET | `/metrics` | Metrics in Prometheus format |
| GET | `/api/v1/telemetry` | The same metrics, as JSON |

With `METRICS_ENABLED=false`, both `/metrics` and `/api/v1/telemetry` return HTTP 404
with the JSON error code `metrics_disabled`.

Example:

```bash
curl -F "file=@document.pdf" http://localhost:8000/api/v1/documents/process
```

Inside `data`, the response has:

- `unified_tables`: the tables, already joined.
- `table_warnings`: tables to review. Each warning has a `code` (`extra_cells`, `uneven_halves`,
  `different_repeated_column` or `join_rejected`), a `table_id` and the affected `rows`, counted from 0.
  `rows` is empty when the warning is about the whole table.
- `extracted_credentials`: the identity documents found, without duplicates.
- `extracted_signatures`: the signatures and stamps.
- `global_metadata`: title, date, folio number and issuing entity of the document.
- `pages`: the blocks of each page, in reading order.

Next to `data`, `metrics` says how many pages were processed, how long it took and which model was used.

### Download a table

Send one object from `data.unified_tables` as JSON (up to 1 MiB). Export runs in memory without
calling the model or using the daily document quota. This example uses a synthetic table.

```bash
curl --fail --output table.xlsx http://localhost:8000/api/v1/tables/export/xlsx \
  --json '{"headers":["Item","Count"],"rows":[["Pens","12"]],"split_metadata":{"table_id":"table_1"}}'
```

For CSV, change both occurrences of `xlsx` to `csv`. Excel files store all cells as text.
CSV adds a leading apostrophe to values that could be read as formulas.

CSV and XLSX share a limit of 10 requests per IP in any 60 seconds per worker.
Set `RATE_LIMIT_EXPORT_PER_MINUTE` to a value from 1 to 120 to change it.
Document processing has a separate rate limit.

### Live progress

Use the same multipart `file` field. The `-N` option makes curl print each event as it arrives.

```bash
curl -N -F "file=@document.pdf" http://localhost:8000/api/v1/documents/process/stream
```

Upload, rate limit and capacity errors use the HTTP errors below. Once the stream starts, HTTP 200
returns one JSON object per line (`application/x-ndjson`). Read through the final event.

- After rendering, `{"type":"progress","completed_pages":0,"total_pages":2}` gives the page count.
  Each page that finishes adds one to `completed_pages`, including failed pages. Pages can finish in any order.
- A final `result` event carries the full response from `/process` in its `result` field, including partial results.
  A cache hit sends only this event.
- A final `error` event carries the same error object as an HTTP error, for example
  `{"type":"error","error":{"code":"extraction_failed","message":"Could not extract any pages."}}`.

If the connection closes before either final event, treat the response as incomplete.

### Errors

HTTP errors return JSON such as `{"code":"empty_file","message":"The uploaded file is empty."}`.
Use the stable `code` for program logic. The English `message` may change.

| HTTP status | Codes |
| --- | --- |
| 400 | `invalid_multipart`, `invalid_file_type`, `upload_read_failed`, `empty_file`, `invalid_pdf_signature`, `corrupt_pdf`, `empty_pdf`, `page_limit_exceeded`, `page_too_large`, `cors_denied` |
| 404 | `not_found`, `metrics_disabled` |
| 405 | `method_not_allowed` |
| 413 | `file_too_large`, `table_too_large` |
| 422 | `validation_error`, `excel_limit_exceeded` |
| 429 | `rate_limit_exceeded` (processing or export), `daily_limit_exceeded` (processing only) |
| 500 | `internal_error` |
| 502 | `extraction_failed` |
| 503 | `server_busy`, `model_not_configured`, `quota_unavailable` |
| 504 | `processing_timeout` |

Other framework errors use `http_error`. For both 429 errors, `server_busy` and `quota_unavailable`, the
`Retry-After` header gives the time to wait in seconds.

If only some pages fail, HTTP 200 returns `status: partial_success`. Each failed page adds a
`page_extraction_failed` code and message to `errors`, in the same order as `data.failed_pages`.
Page numbers start at 1. A complete result has an empty `errors` list.

## Limits and security

The service accepts files from anyone, so:

- The first bytes of the file are checked to make sure it is a PDF, not only the extension.
- Pages with excessive dimensions are rejected.
- There is a limit on requests per IP, on documents processed at once and on the time per document (600 seconds by default).
- The Docker image runs as a non-root user.

The limit per IP uses the address of the connection and ignores headers such as `X-Forwarded-For`, which any client can write. Behind a reverse proxy, that address is the proxy's, so all clients share one limit. In that case, set `CLIENT_IP_HEADER` to the header that your proxy sets, for example `X-Forwarded-For`, `X-Real-IP` or `CF-Connecting-IP`. If the header holds a list, the service uses the last value, which the nearest proxy added. If the header is missing or empty, it uses the address of the connection. Set it only when every request comes through that proxy. Uvicorn runs with `--no-proxy-headers`, so this setting is the only one that decides.

### Daily document limit

Set `DAILY_DOCUMENT_LIMIT` to a positive number of processing attempts per IP across both upload endpoints.
The default is 0 (disabled). Cache hits, missing model configuration and invalid PDFs use no quota.
After all pages pass validation and render successfully, the service reserves one attempt just before
extraction. The attempt counts even if extraction fails. The limit resets at midnight UTC.

Set `DAILY_QUOTA_DB` (default `var/quota.sqlite3`) to a file in a writable, persistent directory
shared by all workers on one host. For multi-host or serverless deployments (such as Vercel), set
`DATABASE_URL` to a PostgreSQL connection string (for example, a Neon pooled connection string with
`sslmode=require`). When `DATABASE_URL` is unset or empty, DocuStruct falls back to SQLite at
`DAILY_QUOTA_DB`. Separate databases enforce separate limits. Behind a proxy, configure
`CLIENT_IP_HEADER` as described above only if the proxy controls that header and clients cannot bypass it.

For PostgreSQL, DocuStruct creates the `usage` table automatically on first use if it does not exist,
or you can pre-create it:

```sql
CREATE TABLE IF NOT EXISTS usage (
    day TEXT,
    visitor BYTEA,
    attempts BIGINT,
    PRIMARY KEY (day, visitor)
);
```

See [docs/demo.md](docs/demo.md#shared-daily-quotas-on-vercel-with-neon) for Neon setup, Vercel
environment variables and Preview verification steps.

SQLite and PostgreSQL store the UTC date, a digest of the date and normalized client IP, and the attempt count.
With `QUOTA_HASH_SECRET` unset or empty, the digest uses SHA-256. Anyone with the database can compare
guessed IP addresses against these hashes. Set `QUOTA_HASH_SECRET` to a strong random secret to use
HMAC-SHA256. Keep the secret separate from the database and use the same value on all workers.
Adding, rotating or removing the secret changes the digest and can reset the current day's counters.
Make changes at midnight UTC. The next successful quota check removes rows from earlier days.
If the database is unavailable, the service rejects new processing attempts with `quota_unavailable`.

## Tests and CI

The tests are written with pytest.

```bash
uv run poe check      # lint, format check, types and tests
uv run pytest --cov   # tests with coverage
```

On every pull request to `main` and every push to it, GitHub Actions:

- Runs the checks of `poe check` on Python 3.12.
- Audits the runtime dependencies for known vulnerabilities.
- If both pass, builds the Docker image once, starts it, checks that `/api/v1/health` responds and scans it with Trivy. The scan fails for critical or high vulnerabilities that have a fix.

On a push to `main`, that same image is then published to GitHub Container Registry as `ghcr.io/sebastianmlz/docu-struct`, with the commit SHA as its tag. A weekly run repeats all three steps to find new vulnerabilities, and publishes nothing.

A `v*.*.*` tag does not build an image. The [release](docs/git.md#releases) workflow adds the version tags to the image of that commit.

A change to only the Markdown files in the root folder, or to `docs/`, skips all of this.

## Project layout

```text
src/docustruct/
  api/        endpoints
  services/   PDF to images, extraction with the LLM and table joining
  schemas/    Pydantic models
  core/       configuration, cache, logs, metrics and security
  web/        web interface
tests/
docs/         Git workflow
```

## Contributing

[AGENTS.md](AGENTS.md) has the commands, conventions and rules for changing the code. [docs/git.md](docs/git.md) describes issues, branches, commits, pull requests and releases.

## License

[MIT](LICENSE)
