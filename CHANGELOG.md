# Changelog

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
