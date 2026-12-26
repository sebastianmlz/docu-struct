"""API Response envelopes and schemas for DocuStruct endpoints."""

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from docustruct.schemas.document import DocumentExtractionResult


class ProcessingStatus(StrEnum):
    """Document processing outcome."""

    SUCCESS = "success"
    PARTIAL_SUCCESS = "partial_success"
    FAILED = "failed"


class ProcessingMetrics(BaseModel):
    """Processing metrics."""

    total_pages_processed: int = Field(ge=0, description="Número de páginas rasterizadas e inferidas.")
    duration_seconds: float = Field(ge=0.0, description="Tiempo total de procesamiento en segundos.")
    llm_model_used: str = Field(description="Identificador del modelo multimodal utilizado (e.g. 'gpt-4o').")
    timestamp: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
        description="Marca temporal UTC de finalización del proceso.",
    )


class ApiError(BaseModel):
    code: str
    message: str


class ApiResponse[T](BaseModel):
    """Standard API response."""

    status: ProcessingStatus
    message: str
    data: T | None = None
    errors: list[ApiError] = Field(default_factory=list)


class DocumentProcessResponse(ApiResponse[DocumentExtractionResult]):
    """Document processing result."""

    metrics: ProcessingMetrics | None = None
