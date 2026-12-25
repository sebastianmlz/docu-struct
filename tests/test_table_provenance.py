"""Check provenance on the final tables only."""

from docustruct.schemas.document import PageExtraction, TableSplitType
from docustruct.services.table_joiner import join_tables
from scripts.generate_dataset import table, table_page


def test_standalone_table_keeps_original_page_number() -> None:
    page = table_page(4, table("Data", ["Name"], [["Ada"]]))
    tables, _ = join_tables([page])
    assert tables[0].source_pages == [4]
    assert tables[0].joins == []
    fields = PageExtraction.model_json_schema()["$defs"]["TablePayload"]["properties"]
    assert "source_pages" not in fields and "joins" not in fields


def test_starting_a_table_preserves_edited_cells() -> None:
    payload = table("Data", ["Status"], [["Open"]])
    payload.rows[0][0] = "censored"
    tables, _ = join_tables([table_page(1, payload)])
    assert tables[0].rows == [["censored"]]


def test_reusing_a_unified_table_starts_fresh_provenance() -> None:
    first = table_page(1, table("Data", ["Name"], [["Ada"]]))
    second = table_page(2, table("Data", ["Name"], [["Bob"]]))
    previous, _ = join_tables([first, second])
    assert previous[0].joins

    tables, _ = join_tables([table_page(4, previous[0])])
    assert tables[0].source_pages == [4]
    assert tables[0].joins == []
    assert tables[0].rows == [["Ada"], ["Bob"]]


def test_horizontal_hint_with_matching_headers_records_a_row_join() -> None:
    first = table("Data", ["Name"], [["Ada"]])
    second = table("More", ["Name"], [["Bob"]])
    second.split_metadata.split_type = TableSplitType.HORIZONTAL_CONTINUATION
    tables, _ = join_tables([table_page(2, first), table_page(3, second)])
    assert len(tables) == 1
    assert tables[0].source_pages == [2, 3]
    assert tables[0].model_dump(mode="json")["joins"] == [{"from_page": 2, "to_page": 3, "reason": "matching_headers"}]


def test_rejected_horizontal_join_keeps_sources_separate() -> None:
    left = table("Data", ["Name"], [["Ada"], ["Bob"]])
    right = table("More", ["Age"], [["30"]])
    right.split_metadata.split_type = TableSplitType.HORIZONTAL_CONTINUATION
    tables, _ = join_tables([table_page(2, left), table_page(3, right)])
    assert [item.source_pages for item in tables] == [[2], [3]]
    assert all(not item.joins for item in tables)


def test_join_history_follows_pieces_in_reading_order() -> None:
    first = table("Data", ["Name"], [["Ada"]])
    second = table("Data", ["Name"], [["Bob"]])
    third = table("More", [], [["Cal"]])
    third.split_metadata.is_continuation = True
    right = table("Details", ["Age"], [["30"], ["31"], ["32"]])
    right.split_metadata.split_type = TableSplitType.HORIZONTAL_CONTINUATION
    tables, warnings = join_tables([table_page(4, third, right), table_page(3, second), table_page(2, first)])
    assert not warnings
    assert len(tables) == 1
    assert tables[0].source_pages == [2, 3, 4]
    assert tables[0].model_dump(mode="json")["joins"] == [
        {"from_page": 2, "to_page": 3, "reason": "matching_headers"},
        {"from_page": 3, "to_page": 4, "reason": "continuation_by_position"},
        {"from_page": 4, "to_page": 4, "reason": "horizontal_equal_row_count"},
    ]
