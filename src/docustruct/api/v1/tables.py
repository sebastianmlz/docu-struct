"""Download one extracted table."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ValidationError

from docustruct.schemas.api_response import ApiError
from docustruct.schemas.document import TablePayload
from docustruct.services.table_export import TableExportError, export_csv, export_xlsx

router = APIRouter()
MAX_TABLE_BYTES = 1024 * 1024
MEDIA_TYPES = {
    "csv": "text/csv",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


async def _read_table(request: Request) -> bytearray:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_TABLE_BYTES:
            raise HTTPException(413, ApiError(code="table_too_large", message="Table JSON exceeds 1 MiB."))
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
