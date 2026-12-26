"""API Response envelopes and schemas for DocuStruct endpoints."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from docustruct.schemas.document import DocumentExtractionResult


class ProcessingStatus(StrEnum):
    """Document processing outcome."""

    SUCCESS = "success"
    PARTIAL_SUCCESS = "partial_success"
    FAILED = "failed"


class ProcessingMetrics(BaseModel):
    """Processing metrics."""

    total_pages_processed: int = Field(ge=0, description="Number of pages rasterized and extracted.")
    duration_seconds: float = Field(ge=0.0, description="Total processing time in seconds.")
    llm_model_used: str = Field(description="Multimodal model identifier used for extraction (for example, 'gpt-4o').")
    timestamp: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
        description="UTC timestamp when processing finished.",
    )


class ApiError(BaseModel):
    """Structured API error response."""

    code: str = Field(description="Stable machine-readable error code.")
    message: str = Field(description="Human-readable error message in English.")


class ApiResponse[T](BaseModel):
    """Standard API response."""

    status: ProcessingStatus
    message: str
    data: T | None = None
    errors: list[ApiError] = Field(default_factory=list)


class DocumentProcessResponse(ApiResponse[DocumentExtractionResult]):
    """Document processing result."""

    metrics: ProcessingMetrics | None = None


class StreamProgressEvent(BaseModel):
    """Progress update emitted while document pages are extracted."""

    type: Literal["progress"]
    completed_pages: int = Field(ge=0, description="Number of pages that have finished processing.")
    total_pages: int = Field(ge=0, description="Total number of pages in the document.")


class StreamResultEvent(BaseModel):
    """Final stream event carrying the completed document response."""

    type: Literal["result"]
    result: DocumentProcessResponse


class StreamErrorEvent(BaseModel):
    """Final stream event emitted when processing fails after streaming starts."""

    type: Literal["error"]
    error: ApiError


type StreamEvent = Annotated[
    StreamProgressEvent | StreamResultEvent | StreamErrorEvent,
    Field(discriminator="type"),
]


class HealthResponse(BaseModel):
    """Service health and active configuration summary."""

    status: Literal["healthy"]
    service: str
    version: str
    llm_configured: bool
    provider: str
    active_model: str
    max_pages_limit: int = Field(ge=1)
    pdf_dpi: int = Field(ge=1)


class TelemetryCacheSummary(BaseModel):
    """In-memory document cache counters."""

    hits: int = Field(ge=0)
    misses: int = Field(ge=0)


class TelemetrySecurityRejections(BaseModel):
    """Rate limit and concurrency rejection counters."""

    ratelimit_429: int = Field(ge=0)
    concurrency_503: int = Field(ge=0)


class TelemetryLatencySummary(BaseModel):
    """Aggregated HTTP request latency statistics."""

    total_requests: int = Field(ge=0)
    avg_duration_seconds: float = Field(ge=0.0)
    total_duration_seconds: float = Field(ge=0.0)


class TelemetryRequestCount(BaseModel):
    """Request count grouped by HTTP method, route template, and status code."""

    method: str
    endpoint: str
    status: int
    count: int = Field(ge=0)


class TelemetryResponse(BaseModel):
    """Operational telemetry summary returned as JSON."""

    uptime_seconds: float = Field(ge=0.0)
    active_concurrency_jobs: int = Field(ge=0)
    total_documents_processed: int = Field(ge=0)
    total_pages_rasterized: int = Field(ge=0)
    cache: TelemetryCacheSummary
    security_rejections: TelemetrySecurityRejections
    model_retries: int = Field(ge=0)
    latency_summary: TelemetryLatencySummary
    requests: list[TelemetryRequestCount]
