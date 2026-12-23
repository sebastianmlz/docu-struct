"""Document processing REST endpoints with standalone security hardening."""

import asyncio
import logging
import time
import uuid

from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile, status

from docustruct.core.cache import document_cache
from docustruct.core.config import settings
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
router = APIRouter()


@router.post(
    "/process",
    response_model=DocumentProcessResponse,
    status_code=status.HTTP_200_OK,
    summary="Procesar un PDF",
    description=(
        "Recibe un PDF de hasta 10 páginas, convierte cada página en imagen y la manda al modelo "
        "multimodal. Devuelve las tablas (unidas si estaban cortadas entre páginas), los documentos "
        "de identidad, las firmas y el texto de cada página."
    ),
)
async def process_document(
    request: Request,
    response: Response,
    file: UploadFile = File(..., description="Archivo PDF a procesar (máximo 10 páginas)"),
) -> DocumentProcessResponse:
    start_time = time.perf_counter()
    document_id = str(uuid.uuid4())

    client_ip = get_client_ip(request)
    allowed, retry_after = rate_limiter.is_allowed(
        client_ip,
        max_requests=settings.RATE_LIMIT_PROCESS_PER_MINUTE,
        window_seconds=60,
    )
    if not allowed:
        logger.warning("Rate limit exceeded by IP '%s' on /process", client_ip)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Límite de procesamiento excedido ({settings.RATE_LIMIT_PROCESS_PER_MINUTE} peticiones/minuto). "
                f"Por favor reintenta en {retry_after} segundos."
            ),
            headers={"Retry-After": str(retry_after)},
        )

    filename = sanitize_filename(file.filename)
    # Logs name the document by its ID: a file name can hold personal data.
    logger.info("Processing request from IP '%s' (ID: %s)", client_ip, document_id)

    if not filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tipo de archivo inválido. Se requiere un archivo PDF (.pdf), pero se recibió '{filename}'.",
        )

    try:
        pdf_bytes = await file.read()
    except Exception as exc:
        logger.exception("Could not read the uploaded file: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Error de lectura de archivo al procesar la carga HTTP.",
        ) from exc

    if not pdf_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo PDF está vacío o no contiene datos.",
        )

    if len(pdf_bytes) > settings.max_upload_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"El archivo excede el tamaño máximo permitido de {settings.MAX_UPLOAD_SIZE_MB} MB "
                f"(tamaño recibido: {len(pdf_bytes) / (1024 * 1024):.2f} MB)."
            ),
        )

    try:
        validate_pdf_magic_bytes(pdf_bytes)
    except InvalidPDFMagicBytesError as exc:
        logger.warning("Invalid PDF signature (ID: %s, IP: %s): %s", document_id, client_ip, exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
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
        result_copy.metrics.duration_seconds = round(elapsed_time, 4)
        result_copy.message = (
            f"Documento '{filename}' recuperado desde la caché idempotente (sin consumo de cuota LLM)."
        )
        telemetry_registry.record_document_processed()
        logger.info("Served from the cache (ID: %s) in %.4fs", document_id, elapsed_time)
        return result_copy

    telemetry_registry.record_cache_miss()
    response.headers["X-Cache-Status"] = "MISS"

    async def _execute_analysis():
        # Rendering with pypdfium2, in memory and in a thread so the event loop stays free.
        pdf_converter = PDFConverterService()
        rendered_doc = await asyncio.to_thread(pdf_converter.convert, pdf_bytes)

        vision_service = VisionExtractorService()
        # Limits the concurrent model calls of one document.
        page_sem = asyncio.Semaphore(settings.PAGE_EXTRACTION_CONCURRENCY)

        async def _extract_single_page(page):
            async with page_sem:
                logger.info(
                    "Sending page %d/%d to the model",
                    page.page_number,
                    rendered_doc.total_pages,
                )
                try:
                    return await vision_service.aextract_page(
                        image_base64_uri=page.image_base64_uri,
                        page_number=page.page_number,
                        total_pages=rendered_doc.total_pages,
                        context=None,
                        max_attempts=4,
                    )
                except ExtractionModelError:
                    return None

        raw_extractions = await asyncio.gather(*[_extract_single_page(p) for p in rendered_doc.pages])
        page_extractions = [result for result in raw_extractions if result is not None]
        if not page_extractions:
            raise ExtractionModelError("No se pudo extraer ninguna página con el modelo multimodal.")

        postprocessor = DocumentPostprocessor()
        unified_result = postprocessor.process(
            document_id=document_id,
            filename=filename,
            pages=page_extractions,
        )

        unified_result.failed_pages = [
            page.page_number for page, result in zip(rendered_doc.pages, raw_extractions, strict=True) if result is None
        ]
        return unified_result

    try:
        async with concurrency_guard.acquire_slot():
            unified_result = await asyncio.wait_for(
                _execute_analysis(),
                timeout=settings.DOCUMENT_TIMEOUT_SECONDS,
            )

    except ServerCapacityExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
            headers={"Retry-After": "5"},
        ) from exc
    except TimeoutError as exc:
        logger.error("Time limit exceeded (ID: %s, %ds)", document_id, settings.DOCUMENT_TIMEOUT_SECONDS)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=f"El procesamiento del documento superó el límite de seguridad de {settings.DOCUMENT_TIMEOUT_SECONDS}s.",
        ) from exc
    except (CorruptPDFError, EmptyPDFError, ExceededPageLimitError, PageDimensionExceededError) as exc:
        logger.warning("PDF validation failed (ID: %s): %s", document_id, exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except OpenAIConfigurationError as exc:
        logger.error("Model credentials are not configured: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except ExtractionModelError as exc:
        logger.error("Model extraction failed (ID: %s)", document_id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    elapsed_time = time.perf_counter() - start_time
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
        message=(
            f"Documento '{filename}' procesado parcialmente."
            if partial
            else f"Documento '{filename}' analizado y estructurado con éxito."
        ),
        data=unified_result,
        metrics=metrics,
    )

    telemetry_registry.record_document_processed()
    if not partial:
        document_cache.set(cache_key, final_response)

    return final_response
