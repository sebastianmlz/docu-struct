import csv
import unicodedata
from collections.abc import Iterator, Sequence
from io import BytesIO, StringIO

from xlsxwriter import Workbook

from docustruct.schemas.document import TablePayload


class TableExportError(Exception):
    """The table exceeds the limits of the export format."""


def _rows(table: TablePayload) -> Iterator[Sequence[str | None]]:
    if table.headers:
        yield table.headers
    yield from table.rows


def _csv_cell(value: str | None) -> str:
    if value is None:
        return ""
    for char in value:
        if char.isspace() or unicodedata.category(char) in {"Cc", "Cf"}:
            continue
        if char in "=+-@":
            return "'" + value
        break
    return value


def export_csv(table: TablePayload) -> bytes:
    output = StringIO(newline="")
    writer = csv.writer(output)
    for row in _rows(table):
        writer.writerow(_csv_cell(value) for value in row)
    return output.getvalue().encode("utf-8-sig")


def export_xlsx(table: TablePayload) -> bytes:
    output = BytesIO()
    with Workbook(output, {"in_memory": True}) as workbook:
        sheet = workbook.add_worksheet()
        for index, row in enumerate(_rows(table)):
            if index >= 1_048_576 or len(row) > 16_384:
                raise TableExportError("The table exceeds the Excel worksheet size limit.")
            if not row:
                sheet.set_row(index)
            for column, value in enumerate(row):
                if sheet.write_string(index, column, value or "") != 0:
                    raise TableExportError("A cell exceeds the Excel text limit.")
    return output.getvalue()
