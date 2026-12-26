"""The FastAPI application: lifespan, middleware, static files and metrics endpoints."""

import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.routing import iter_route_contexts
from fastapi.staticfiles import StaticFiles
from pydantic import TypeAdapter
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException

from docustruct.api.router import api_router
from docustruct.core.config import settings
from docustruct.core.logging import request_id_ctx, set_request_id, setup_logging
from docustruct.core.telemetry import telemetry_registry
from docustruct.schemas.api_response import ApiError, StreamEvent, TelemetryResponse
from docustruct.web.router import web_router

logger = logging.getLogger("docustruct.main")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "web" / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Sets up logging and reports the service configuration."""
    setup_logging()
    logger.info("=========================================================")
    logger.info("Starting %s (v%s)", settings.PROJECT_NAME, settings.VERSION)
    logger.info("Active model: %s", settings.OPENAI_MODEL)
    logger.info("Limits: %d pages, %d MB", settings.MAX_PAGES_PER_DOCUMENT, settings.MAX_UPLOAD_SIZE_MB)
    logger.info("Rendering resolution: %d DPI", settings.PDF_RENDER_DPI)
    logger.info(
        "Cache: %s (max %d documents, TTL %ds)",
        settings.CACHE_ENABLED,
        settings.CACHE_MAX_ENTRIES,
        settings.CACHE_TTL_SECONDS,
    )
    logger.info("Prometheus metrics: %s (/metrics)", settings.METRICS_ENABLED)
    if settings.is_gemini_configured:
        logger.info("Google Gemini API key: set")
    if settings.is_openai_configured:
        logger.info("OpenAI API key: set")
    if not settings.is_llm_configured:
        logger.warning(
            "No API key for the active provider (%s)",
            settings.get_provider_for_model(settings.OPENAI_MODEL),
        )
    logger.info("=========================================================")

    yield

    logger.info("Shutdown complete.")


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="Extract tables, identity documents, signatures and text from PDFs as JSON.",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    if isinstance(exc.detail, ApiError):
        error = exc.detail
    elif exc.status_code == 404:
        error = ApiError(code="not_found", message="Resource not found.")
    elif exc.status_code == 405:
        error = ApiError(code="method_not_allowed", message="Method not allowed.")
    else:
        error = ApiError(code="http_error", message="The request could not be processed.")
    return JSONResponse(error.model_dump(), status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    error = ApiError(code="validation_error", message="The request is invalid.")
    return JSONResponse(error.model_dump(), status_code=422)


class ApiCORSMiddleware(CORSMiddleware):
    def preflight_response(self, request_headers: Headers) -> Response:
        response = super().preflight_response(request_headers)
        if response.status_code == 400:
            error = ApiError(code="cors_denied", message="The CORS request was denied.")
            del response.headers["content-length"]
            del response.headers["content-type"]
            return JSONResponse(error.model_dump(), status_code=400, headers=response.headers)
        return response


def _route_template(request: Request) -> str:
    """Path template of the matched route. The raw path would let any client create metric labels."""
    matched = request.scope.get("endpoint")
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        # A mount, such as the static files, has an app and no endpoint.
        if context.path and matched is getattr(route, "endpoint", getattr(route, "app", None)):
            return context.path
    return "unmatched"


@app.middleware("http")
async def record_request_metrics(request: Request, call_next):
    start_time = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        telemetry_registry.record_request(
            method=request.method,
            endpoint=_route_template(request),
            status_code=status_code,
            duration_seconds=time.perf_counter() - start_time,
        )


cors_origins = settings.cors_origins_list
app.add_middleware(
    ApiCORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials="*" not in cors_origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_response_headers(request: Request, call_next):
    """Attach request IDs and security headers even when request processing or telemetry fails."""
    request_id = request.headers.get("X-Request-ID", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", request_id):
        request_id = str(uuid.uuid4())
    token = set_request_id(request_id)

    try:
        response: Response = await call_next(request)
    except Exception as exc:
        logger.error("Unhandled request error: %s", type(exc).__name__)
        error = ApiError(code="internal_error", message="An internal server error occurred.")
        response = JSONResponse(error.model_dump(), status_code=500)
    finally:
        request_id_ctx.reset(token)

    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"

    if settings.STRICT_CSP_ENABLED:
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "font-src 'self'; "
            "frame-ancestors 'none';"
        )
    return response


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(web_router)
app.include_router(api_router)


METRICS_ERRORS: dict[int | str, dict[str, object]] = {
    404: {"model": ApiError, "description": "Returns `metrics_disabled` when `METRICS_ENABLED=false`."},
    500: {"model": ApiError, "description": "Internal server error."},
}


def _require_metrics_enabled() -> None:
    if not settings.METRICS_ENABLED:
        raise HTTPException(status_code=404, detail=ApiError(code="metrics_disabled", message="Metrics are disabled."))


@app.get(
    "/metrics",
    response_class=Response,
    summary="Prometheus metrics (v0.0.4)",
    tags=["Telemetry"],
    responses={
        200: {
            "description": "Operational metrics in Prometheus text exposition format.",
            "content": {
                "text/plain; version=0.0.4; charset=utf-8": {
                    "schema": {"type": "string"},
                }
            },
        },
        **METRICS_ERRORS,
    },
)
async def prometheus_metrics():
    """Export operational metrics in Prometheus format."""
    _require_metrics_enabled()
    exposition = telemetry_registry.generate_prometheus_exposition()
    return Response(content=exposition, media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get(
    "/api/v1/telemetry",
    response_model=TelemetryResponse,
    summary="Operational summary as JSON",
    tags=["Telemetry"],
    responses=METRICS_ERRORS,
)
async def json_telemetry():
    """Return operational statistics as JSON."""
    _require_metrics_enabled()
    return telemetry_registry.to_json()


def _custom_openapi():
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    stream_schema = TypeAdapter(StreamEvent).json_schema(ref_template="#/components/schemas/{model}")
    components_schemas = schema.setdefault("components", {}).setdefault("schemas", {})
    for name, definition in stream_schema.pop("$defs", {}).items():
        components_schemas.setdefault(name, definition)
    components_schemas["StreamEvent"] = stream_schema
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = _custom_openapi  # type: ignore[method-assign]
