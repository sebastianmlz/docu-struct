"""Download one extracted table."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ValidationError

from docustruct.core.config import settings
from docustruct.core.security import export_rate_limiter, get_client_ip
from docustruct.schemas.api_response import ApiError
from docustruct.schemas.document import TablePayload
from docustruct.services.table_export import TableExportError, export_csv, export_xlsx

router = APIRouter()
MAX_TABLE_BYTES = 1024 * 1024
MEDIA_TYPES = {
    "csv": "text/csv",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _table_too_large() -> HTTPException:
    return HTTPException(413, ApiError(code="table_too_large", message="Table JSON exceeds 1 MiB."))


async def _read_table(request: Request) -> bytearray:
    allowed, retry_after = export_rate_limiter.is_allowed(get_client_ip(request), settings.RATE_LIMIT_EXPORT_PER_MINUTE)
    if not allowed:
        raise HTTPException(
            429,
            ApiError(code="rate_limit_exceeded", message="The table export rate limit was exceeded."),
            headers={"Retry-After": str(retry_after)},
        )

    length = request.headers.get("content-length", "").strip(" \t").lstrip("0")
    limit = str(MAX_TABLE_BYTES)
    if length.isascii() and length.isdecimal() and (len(length), length) > (len(limit), limit):
        raise _table_too_large()

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_TABLE_BYTES:
            raise _table_too_large()
        body.extend(chunk)
    return body


@router.post(
    "/export/{format}",
    response_class=Response,
    summary="Download a table as CSV or Excel",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/TablePayload"}}},
        }
    },
    responses={
        200: {
            "description": "Table attachment.",
            "headers": {"Content-Disposition": {"schema": {"type": "string"}}},
            "content": {mime: {"schema": {"type": "string", "format": "binary"}} for mime in MEDIA_TYPES.values()},
        },
        413: {"model": ApiError, "description": "Table JSON exceeds 1 MiB."},
        422: {"model": ApiError, "description": "Invalid table or format, or an Excel limit was exceeded."},
        429: {
            "model": ApiError,
            "description": "Table export rate limit exceeded.",
            "headers": {"Retry-After": {"description": "Seconds before retrying.", "schema": {"type": "string"}}},
        },
        500: {"model": ApiError, "description": "Internal server error."},
    },
)
def export_table(format: Literal["csv", "xlsx"], body: bytearray = Depends(_read_table)) -> Response:
    try:
        table = TablePayload.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, ApiError(code="validation_error", message="The table is invalid.")) from None

    try:
        data = export_csv(table) if format == "csv" else export_xlsx(table)
    except TableExportError:
        raise HTTPException(
            422, ApiError(code="excel_limit_exceeded", message="The table exceeds Excel limits.")
        ) from None

    return Response(
        data,
        media_type=MEDIA_TYPES[format],
        headers={"Content-Disposition": f'attachment; filename="table.{format}"', "Cache-Control": "no-store"},
    )
