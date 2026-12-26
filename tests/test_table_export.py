import csv
from io import BytesIO, StringIO
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest

from docustruct.schemas.document import TablePayload, TableSplitMetadata
from docustruct.services.table_export import TableExportError, export_csv, export_xlsx


@pytest.fixture
def table() -> TablePayload:
    return TablePayload(
        headers=["=1", " +2", "-3", "@name"],
        rows=[[None, "", 'Café, "茶"\nnext'], [], ["\t=1", "\r+2", "\n-3", "\ufeff@name", "001"]],
        split_metadata=TableSplitMetadata(table_id="sample"),
    )


def test_csv_quotes_fields_and_protects_formulas(table: TablePayload) -> None:
    data = StringIO(export_csv(table).decode("utf-8-sig"), newline="")
    assert list(csv.reader(data)) == [
        ["'=1", "' +2", "'-3", "'@name"],
        ["", "", 'Café, "茶"\nnext'],
        [],
        ["'\t=1", "'\r+2", "'\n-3", "'\ufeff@name", "001"],
    ]


def test_xlsx_stores_literal_strings_at_original_positions(table: TablePayload) -> None:
    with ZipFile(BytesIO(export_xlsx(table))) as workbook:
        sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))  # noqa: S314 - XML from the synthetic table.
        strings = ElementTree.fromstring(workbook.read("xl/sharedStrings.xml"))  # noqa: S314 - XML from the synthetic table.
    assert sheet.find(".//{*}f") is None
    values = [item.text or "" for item in strings.findall(".//{*}t")]
    cells = {}
    for cell in sheet.findall(".//{*}c"):
        assert cell.attrib["t"] == "s"
        cells[cell.attrib["r"]] = values[int(cell.findtext("{*}v") or "")]
    assert cells == {
        "A1": "=1",
        "B1": " +2",
        "C1": "-3",
        "D1": "@name",
        "A2": "",
        "B2": "",
        "C2": 'Café, "茶"\nnext',
        "A4": "\t=1",
        "B4": "_x000D_+2",
        "C4": "\n-3",
        "D4": "\ufeff@name",
        "E4": "001",
    }


@pytest.mark.parametrize("rows", [[["first"], [], []], [[], []]])
def test_xlsx_preserves_empty_rows(table: TablePayload, rows: list[list[str | None]]) -> None:
    table.headers = []
    table.rows = rows
    with ZipFile(BytesIO(export_xlsx(table))) as workbook:
        sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))  # noqa: S314 - XML from the synthetic table.
    assert [int(row.attrib["r"]) for row in sheet.findall(".//{*}row")] == list(range(1, len(rows) + 1))


def test_csv_without_headers(table: TablePayload) -> None:
    table.headers = []
    table.rows = [["first"]]
    assert export_csv(table).decode("utf-8-sig") == "first\r\n"


@pytest.mark.parametrize("row", [["x" * 32768], [""] * 16385])
def test_xlsx_rejects_truncation(table: TablePayload, row: list[str]) -> None:
    table.headers = row
    with pytest.raises(TableExportError):
        export_xlsx(table)
