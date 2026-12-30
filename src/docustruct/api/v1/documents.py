"""Document processing REST endpoints with standalone security hardening."""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from threading import Event
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from starlette.datastructures import FormData
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.types import Receive, Scope, Send

from docustruct.core.cache import document_cache
from docustruct.core.config import settings
from docustruct.core.quota import QuotaUnavailableError, reserve_document
from docustruct.core.security import (
    InvalidPDFMagicBytesError,
    ServerCapacityExceededError,
    concurrency_guard,
    get_client_ip,
    rate_limiter,
    sanitize_filename,
    validate_pdf_magic_bytes,
)
from docustruct.core.telemetry import telemetry_registry
from docustruct.schemas.api_response import (
    ApiError,
    DocumentProcessResponse,
    ProcessingMetrics,
    ProcessingStatus,
)
from docustruct.services.pdf_converter import (
    CorruptPDFError,
    EmptyPDFError,
    ExceededPageLimitError,
    PageDimensionExceededError,
    PDFConverterService,
)
from docustruct.services.postprocessor import DocumentPostprocessor
from docustruct.services.vision_extractor import (
    ExtractionModelError,
    OpenAIConfigurationError,
    VisionExtractorService,
)

logger = logging.getLogger("docustruct.api.documents")


def upload_too_large() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail=ApiError(
            code="file_too_large", message=f"The file exceeds the size limit of {settings.MAX_UPLOAD_SIZE_MB} MB."
        ),
    )


async def bounded_body(request: Request) -> AsyncGenerator[bytes, None]:
    # Allow space for the multipart headers and boundaries.
    remaining = settings.max_upload_size_bytes + 64 * 1024
    async for chunk in request.stream():
        remaining -= len(chunk)
        if remaining < 0:
            raise upload_too_large()
        yield chunk


class PDFParser(MultiPartParser):
    file_size = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self.file_size += end - start
            if self.file_size > self.spool_max_size:
                raise upload_too_large()
        super().on_part_data(data, start, end)


def check_rate_limit(request: Request) -> None:
    allowed, retry_after = rate_limiter.is_allowed(
        get_client_ip(request),
        max_requests=settings.RATE_LIMIT_PROCESS_PER_MINUTE,
        window_seconds=60,
    )
    if not allowed:
        logger.warning("Rate limit exceeded on /process")
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=ApiError(code="rate_limit_exceeded", message="The processing rate limit was exceeded."),
            headers={"Retry-After": str(retry_after)},
        )


class PDFRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            check_rate_limit(request)
            if request.headers.get("content-type", "").partition(";")[0].strip().lower() == "multipart/form-data":
                parser = PDFParser(request.headers, bounded_body(request), max_files=1)
                parser.spool_max_size = settings.max_upload_size_bytes
                try:
                    # FastAPI reuses this form for validation and closes it after the request.
                    request._form = await parser.parse()
                except MultiPartException as exc:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        ApiError(code="invalid_multipart", message="The multipart upload is invalid."),
                    ) from exc
            else:
                request._form = FormData()
            response = await handler(request)
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


router = APIRouter(route_class=PDFRoute)


@dataclass
class ProcessingJob:
    document_id: str
    filename: str
    pdf_bytes: bytes
    cache_key: str
    start_time: float
    slot: AsyncExitStack
    client_ip: str


async def prepare_document(
    request: Request,
    response: Response,
    file: UploadFile = File(..., description="PDF to process"),
) -> AsyncIterator[ProcessingJob | DocumentProcessResponse]:
    start_time = time.perf_counter()
    document_id = str(uuid.uuid4())

    filename = sanitize_filename(file.filename)
    # Logs name the document by its ID: a file name can hold personal data.
    logger.info("Processing request (ID: %s)", document_id)

    if not filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ApiError(code="invalid_file_type", message="A PDF file (.pdf) is required."),
        )

    try:
        pdf_bytes = await file.read()
        await file.close()
    except Exception as exc:
        logger.error("Could not read the uploaded file (ID: %s)", document_id)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ApiError(code="upload_read_failed", message="Could not read the uploaded file."),
        ) from exc

    if not pdf_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ApiError(code="empty_file", message="The uploaded file is empty."),
        )

    try:
        validate_pdf_magic_bytes(pdf_bytes)
    except InvalidPDFMagicBytesError as exc:
        logger.warning("Invalid PDF signature (ID: %s)", document_id)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ApiError(code="invalid_pdf_signature", message="The file lacks the required PDF signature (%PDF-)."),
        ) from exc

    cache_key = document_cache.compute_cache_key(
        pdf_bytes=pdf_bytes,
        model_name=settings.OPENAI_MODEL,
        dpi=settings.PDF_RENDER_DPI,
    )

    cached_response = document_cache.get(cache_key)
    if cached_response is not None:
        telemetry_registry.record_cache_hit()
        response.headers["X-Cache-Status"] = "HIT"
        elapsed_time = time.perf_counter() - start_time
        result_copy = cached_response.model_copy(deep=True)
        result_copy.data.filename = filename
        result_copy.data.document_id = document_id
        result_copy.metrics.duration_seconds = round(elapsed_time, 4)
        result_copy.message = "Document served from the cache."
        telemetry_registry.record_document_processed()
        logger.info("Served from the cache (ID: %s) in %.4fs", document_id, elapsed_time)
        del pdf_bytes
        yield result_copy
        return

    telemetry_registry.record_cache_miss()
    response.headers["X-Cache-Status"] = "MISS"

    if not settings.is_llm_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=ApiError(code="model_not_configured", message="The model is not configured."),
        )

    try:
        async with AsyncExitStack() as slot:
            await slot.enter_async_context(concurrency_guard.acquire_slot())
            job = ProcessingJob(document_id, filename, pdf_bytes, cache_key, start_time, slot, get_client_ip(request))
            del pdf_bytes
            yield job
    except ServerCapacityExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=ApiError(code="server_busy", message="All processing slots are in use. Try again later."),
            headers={"Retry-After": "5"},
        ) from exc


PreparedDocument = Annotated[ProcessingJob | DocumentProcessResponse, Depends(prepare_document)]


class QuotaError(HTTPException):
    """Quota failures must reach the client before the stream starts."""


def check_daily_quota(client_ip: str, cancelled: Event) -> None:
    try:
        retry_after = reserve_document(client_ip, cancelled)
    except QuotaUnavailableError as exc:
        raise QuotaError(
            503,
            ApiError(code="quota_unavailable", message="Could not check the daily document limit."),
            headers={"Retry-After": "60"},
        ) from exc
    if retry_after:
        telemetry_registry.record_ratelimit_rejection()
        raise QuotaError(
            429,
            ApiError(code="daily_limit_exceeded", message="Daily document limit reached. Try again at 00:00 UTC."),
            headers={"Retry-After": str(retry_after)},
        )


async def analyze(job: ProcessingJob, progress: Callable[[int, int], None] | None = None) -> DocumentProcessResponse:
    document_id = job.document_id
    worker: asyncio.Task[object] | None = None

    async def _execute_analysis():
        nonlocal worker
        # Rendering with pypdfium2, in memory and in a thread so the event loop stays free.
        pdf_converter = PDFConverterService()
        render = asyncio.create_task(asyncio.to_thread(pdf_converter.convert, job.pdf_bytes))
        job.pdf_bytes = b""
        worker = render
        rendered_doc = await asyncio.shield(render)

        vision_service = VisionExtractorService()
        if settings.DAILY_DOCUMENT_LIMIT:
            cancelled = Event()
            worker = asyncio.create_task(asyncio.to_thread(check_daily_quota, job.client_ip, cancelled))
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        completed = 0
        if progress:
            progress(completed, rendered_doc.total_pages)
        # Limits the concurrent model calls of one document.
        page_sem = asyncio.Semaphore(settings.PAGE_EXTRACTION_CONCURRENCY)

        async def _extract_single_page(page):
            nonlocal completed
            async with page_sem:
                logger.info(
                    "Sending page %d/%d to the model",
                    page.page_number,
                    rendered_doc.total_pages,
                )
                try:
                    result = await vision_service.aextract_page(
                        image_base64_uri=page.image_base64_uri,
                        page_number=page.page_number,
                        total_pages=rendered_doc.total_pages,
                        max_attempts=4,
                    )
                except ExtractionModelError:
                    result = None
                completed += 1
                if progress:
                    progress(completed, rendered_doc.total_pages)
                return result

        tasks = [asyncio.create_task(_extract_single_page(page)) for page in rendered_doc.pages]
        try:
            raw_extractions = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        page_extractions = [result for result in raw_extractions if result is not None]
        if not page_extractions:
            raise ExtractionModelError("No pages could be extracted.")

        postprocessor = DocumentPostprocessor()
        unified_result = postprocessor.process(
            document_id=document_id,
            filename=job.filename,
            pages=page_extractions,
        )

        unified_result.failed_pages = [
            page.page_number for page, result in zip(rendered_doc.pages, raw_extractions, strict=True) if result is None
        ]
        return unified_result

    try:
        try:
            unified_result = await asyncio.wait_for(_execute_analysis(), timeout=settings.DOCUMENT_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            if worker is not None:
                await asyncio.shield(asyncio.gather(worker, return_exceptions=True))
            raise
        finally:
            if worker is not None and not worker.done():
                # A timeout cannot stop a worker thread. Transfer its slot to the cleanup task.
                cleanup = asyncio.create_task(release_after_worker(worker, job.slot.pop_all()))
                pending_cleanup.add(cleanup)
                cleanup.add_done_callback(pending_cleanup.discard)
            else:
                await job.slot.aclose()
    except TimeoutError as exc:
        logger.error("Time limit exceeded (ID: %s, %ds)", document_id, settings.DOCUMENT_TIMEOUT_SECONDS)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=ApiError(
                code="processing_timeout",
                message=f"Processing exceeded the time limit of {settings.DOCUMENT_TIMEOUT_SECONDS} seconds.",
            ),
        ) from exc
    except CorruptPDFError as exc:
        raise HTTPException(400, ApiError(code="corrupt_pdf", message="The PDF is invalid or damaged.")) from exc
    except EmptyPDFError as exc:
        raise HTTPException(400, ApiError(code="empty_pdf", message="The PDF has no pages.")) from exc
    except ExceededPageLimitError as exc:
        raise HTTPException(
            400,
            ApiError(
                code="page_limit_exceeded",
                message=f"The PDF exceeds the limit of {settings.MAX_PAGES_PER_DOCUMENT} pages.",
            ),
        ) from exc
    except PageDimensionExceededError as exc:
        raise HTTPException(
            400, ApiError(code="page_too_large", message="A page exceeds the maximum dimensions.")
        ) from exc
    except OpenAIConfigurationError as exc:
        logger.error("Model credentials are not configured")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=ApiError(code="model_not_configured", message="The model is not configured."),
        ) from exc
    except ExtractionModelError as exc:
        logger.error("Model extraction failed (ID: %s)", document_id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=ApiError(code="extraction_failed", message="Could not extract any pages."),
        ) from exc

    elapsed_time = time.perf_counter() - job.start_time
    total_pages = unified_result.total_pages
    metrics = ProcessingMetrics(
        total_pages_processed=total_pages,
        duration_seconds=round(elapsed_time, 2),
        llm_model_used=settings.OPENAI_MODEL,
    )

    logger.info("Document processed (ID: %s) in %.2f seconds (%d pages)", document_id, elapsed_time, total_pages)

    partial = bool(unified_result.failed_pages)
    final_response = DocumentProcessResponse(
        status=ProcessingStatus.PARTIAL_SUCCESS if partial else ProcessingStatus.SUCCESS,
        message="Document partially processed." if partial else "Document processed successfully.",
        errors=[
            ApiError(code="page_extraction_failed", message=f"Could not extract page {number}.")
            for number in unified_result.failed_pages
        ],
        data=unified_result,
        metrics=metrics,
    )

    telemetry_registry.record_document_processed()
    if not partial:
        cached_data = unified_result.model_copy(update={"filename": "", "document_id": ""})
        document_cache.set(job.cache_key, final_response.model_copy(update={"data": cached_data}))

    return final_response


pending_cleanup: set[asyncio.Task[None]] = set()


async def release_after_worker(worker: asyncio.Task[object], slot: AsyncExitStack) -> None:
    async with slot:
        await asyncio.gather(worker, return_exceptions=True)


_CACHE_STATUS_HEADER = {
    "X-Cache-Status": {
        "description": "Whether the response was served from the in-memory cache (`HIT` or `MISS`).",
        "schema": {"type": "string", "enum": ["HIT", "MISS"]},
    }
}

_RETRY_AFTER_HEADER = {
    "Retry-After": {
        "description": "Suggested wait time in seconds before retrying.",
        "schema": {"type": "string"},
    }
}

_PRE_STREAM_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    400: {"model": ApiError, "description": "Invalid upload or PDF document."},
    413: {"model": ApiError, "description": "Uploaded file exceeds the size limit."},
    422: {"model": ApiError, "description": "Request validation failed."},
    429: {
        "model": ApiError,
        "description": "Per-minute request limit or daily document limit exceeded.",
        "headers": _RETRY_AFTER_HEADER,
    },
    500: {"model": ApiError, "description": "Internal server error."},
    503: {
        "model": ApiError,
        "description": "Server busy, daily quota storage unavailable, or model not configured.",
        "headers": _RETRY_AFTER_HEADER,
    },
}


@router.post(
    "/process",
    response_model=DocumentProcessResponse,
    status_code=status.HTTP_200_OK,
    summary="Process a PDF",
    description="Extract tables, identity documents, signatures and text from a PDF.",
    responses={
        200: {
            "model": DocumentProcessResponse,
            "description": "Document processed completely or partially.",
            "headers": _CACHE_STATUS_HEADER,
        },
        **_PRE_STREAM_ERROR_RESPONSES,
        502: {"model": ApiError, "description": "Model extraction failed."},
        504: {"model": ApiError, "description": "Document processing timed out."},
    },
)
async def process_document(
    document: PreparedDocument,
) -> DocumentProcessResponse:
    if isinstance(document, DocumentProcessResponse):
        return document
    return await analyze(document)


class DocumentStream(StreamingResponse):
    body_iterator: AsyncGenerator[str, None]
    started = False

    async def stream_response(self, send: Send) -> None:
        first = await anext(self.body_iterator)
        self.started = True
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        await send({"type": "http.response.body", "body": first.encode(self.charset), "more_body": True})
        async for event in self.body_iterator:
            await send({"type": "http.response.body", "body": event.encode(self.charset), "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # ASGI 2.4 send failures cannot detect a disconnect between progress events.
        stream = asyncio.create_task(self.stream_response(send))
        disconnect = asyncio.create_task(self.listen_for_disconnect(receive))
        try:
            done, _ = await asyncio.wait({stream, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            stream.cancel()
            disconnect.cancel()
            await asyncio.gather(stream, disconnect, return_exceptions=True)
            await self.body_iterator.aclose()
        if not self.started:
            # The middleware still needs a response when the client disconnects before the first event.
            await Response(status_code=204)(scope, receive, send)


async def stream_events(document: ProcessingJob | DocumentProcessResponse) -> AsyncGenerator[str, None]:
    if isinstance(document, DocumentProcessResponse):
        yield json.dumps({"type": "result", "result": document.model_dump(mode="json")}) + "\n"
        return

    events: asyncio.Queue[dict | QuotaError] = asyncio.Queue()

    def progress(completed: int, total: int) -> None:
        events.put_nowait({"type": "progress", "completed_pages": completed, "total_pages": total})

    async def produce(job: ProcessingJob) -> None:
        try:
            result = await analyze(job, progress)
            events.put_nowait({"type": "result", "result": result.model_dump(mode="json")})
        except QuotaError as exc:
            events.put_nowait(exc)
        except (Exception, asyncio.CancelledError) as exc:
            producer = asyncio.current_task()
            if isinstance(exc, asyncio.CancelledError) and producer is not None and producer.cancelling():
                raise
            if isinstance(exc, HTTPException) and isinstance(exc.detail, ApiError):
                error = exc.detail
            else:
                logger.error("Document stream failed (ID: %s): %s", job.document_id, type(exc).__name__)
                error = ApiError(code="internal_error", message="An internal server error occurred.")
            events.put_nowait({"type": "error", "error": error.model_dump()})

    task = asyncio.create_task(produce(document))
    try:
        while True:
            event = await events.get()
            if isinstance(event, QuotaError):
                raise event
            yield json.dumps(event) + "\n"
            if event["type"] != "progress":
                return
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@router.post(
    "/process/stream",
    response_class=StreamingResponse,
    summary="Process a PDF with live page progress",
    description="Stream NDJSON progress events as pages finish, followed by a final result or error event.",
    responses={
        200: {
            "description": "Newline-delimited JSON stream of `progress`, `result`, or `error` events.",
            "headers": {
                **_CACHE_STATUS_HEADER,
                "X-Accel-Buffering": {
                    "description": "Disables reverse-proxy buffering (`no`).",
                    "schema": {"type": "string", "enum": ["no"]},
                },
            },
            "content": {
                "application/x-ndjson": {
                    "schema": {"$ref": "#/components/schemas/StreamEvent"},
                }
            },
        },
        **_PRE_STREAM_ERROR_RESPONSES,
    },
)
async def stream_document(document: PreparedDocument) -> StreamingResponse:
    cached = isinstance(document, DocumentProcessResponse)
    return DocumentStream(
        stream_events(document),
        media_type="application/x-ndjson",
        headers={"X-Cache-Status": "HIT" if cached else "MISS", "X-Accel-Buffering": "no"},
    )
