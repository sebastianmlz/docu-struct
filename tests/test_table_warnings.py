"""Check warnings on tables that stay separate."""

from unittest.mock import patch

import pytest

from docustruct.services.table_joiner import join_tables
from scripts.generate_dataset import table, table_page
from tests.test_api import client, create_synthetic_pdf


@pytest.mark.parametrize("hint", ["child", "parent", "boundary"])
def test_failed_join_warns_on_the_new_table(hint: str) -> None:
    first = table("Data", ["Name"], [["Ada"]])
    second = table("Data", ["Age"], [["30"]])
    first.split_metadata.has_subsequent_continuation = hint == "parent"
    second.split_metadata.is_continuation = hint == "child"
    tables, warnings = join_tables([table_page(1, first), table_page(2, second)])
    assert [item.rows for item in tables] == [[["Ada"]], [["30"]]]
    assert [warning.model_dump(mode="json") for warning in warnings] == [
        {"code": "join_rejected", "table_id": "Data_p2_b1", "rows": []}
    ]


def test_unrelated_tables_and_successful_fallback_do_not_warn() -> None:
    first = table("People", ["Name"], [["Ada"]])
    second = table("Inventory", ["Item"], [["Lamp"]])
    third = table("More", ["Name"], [["Bob"]])
    third.split_metadata.is_continuation = True
    third.split_metadata.continuation_of_id = "People"
    tables, warnings = join_tables([table_page(1, first, second), table_page(2, third)])
    assert tables[0].rows == [["Ada"], ["Bob"]]
    assert not warnings
    _, warnings = join_tables([table_page(1, first), table_page(2, second)])
    assert not warnings


def test_api_returns_missing_parent_and_row_warnings() -> None:
    child = table("Data", ["Name"], [["Ada", "30"]])
    child.split_metadata.is_continuation = True
    child.split_metadata.continuation_of_id = "Missing"
    with patch("docustruct.services.vision_extractor.VisionExtractorService.aextract_page") as extract:
        extract.return_value = table_page(1, child)
        response = client.post(
            "/api/v1/documents/process",
            files={"file": ("data.pdf", create_synthetic_pdf(), "application/pdf")},
        )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["unified_tables"][0]["source_pages"] == [1]
    assert data["unified_tables"][0]["joins"] == []
    assert data["table_warnings"] == [
        {"code": "join_rejected", "table_id": "Data", "rows": []},
        {"code": "extra_cells", "table_id": "Data", "rows": [0]},
    ]
