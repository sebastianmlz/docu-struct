"""Central API router aggregating all versioned endpoints."""

from fastapi import APIRouter

from docustruct.api.v1.documents import router as documents_router
from docustruct.api.v1.tables import router as tables_router
from docustruct.core.config import settings
from docustruct.schemas.api_response import ApiError, HealthResponse

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(documents_router, prefix="/documents", tags=["documents"])
api_router.include_router(tables_router, prefix="/tables", tags=["tables"])


@api_router.get(
    "/health",
    response_model=HealthResponse,
    tags=["system"],
    summary="Check API health",
    responses={500: {"model": ApiError, "description": "Internal server error."}},
)
async def health_check() -> HealthResponse:
    """Return service health and active configuration."""
    return HealthResponse(
        status="healthy",
        service=settings.PROJECT_NAME,
        version=settings.VERSION,
        llm_configured=settings.is_llm_configured,
        provider=settings.get_provider_for_model(settings.OPENAI_MODEL),
        active_model=settings.OPENAI_MODEL,
        max_pages_limit=settings.MAX_PAGES_PER_DOCUMENT,
        pdf_dpi=settings.PDF_RENDER_DPI,
    )
