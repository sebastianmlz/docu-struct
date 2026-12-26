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
