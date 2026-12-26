# Changelog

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
