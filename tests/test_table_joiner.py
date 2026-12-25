"""Tests for joining the tables that are split across pages or blocks."""

import logging
import random

import pytest

from docustruct.schemas.document import (
    BlockType,
    DocumentBlock,
    DocumentExtractionResult,
    FooterNotePayload,
    HeaderMetadataPayload,
    PageExtraction,
    TablePayload,
    TableSplitMetadata,
    TableSplitType,
    TextParagraphPayload,
)
from docustruct.services.postprocessor import DocumentPostprocessor

HEADERS = ["ID", "Name", "Amount"]
ROW_1 = ["1", "Ana", "10"]
ROW_2 = ["2", "Luis", "20"]
HORIZONTAL = TableSplitType.HORIZONTAL_CONTINUATION

Block = TablePayload | HeaderMetadataPayload | TextParagraphPayload | FooterNotePayload


def table(headers, rows, table_id="t1", caption=None, **split) -> TablePayload:
    metadata = TableSplitMetadata(table_id=table_id, **split)
    return TablePayload(caption=caption, headers=headers, rows=rows, split_metadata=metadata)


def continuation(headers, rows, table_id="t2", **kwargs) -> TablePayload:
    return table(headers, rows, table_id, is_continuation=True, **kwargs)


def page(number: int, *payloads: Block) -> PageExtraction:
    kinds = {
        TablePayload: (BlockType.TABLE, "table_data"),
        HeaderMetadataPayload: (BlockType.HEADER_METADATA, "header_data"),
        TextParagraphPayload: (BlockType.TEXT_PARAGRAPH, "text_data"),
        FooterNotePayload: (BlockType.FOOTER_NOTE, "footer_data"),
    }
    blocks = []
    for index, payload in enumerate(payloads, start=1):
        block_type, field = kinds[type(payload)]
        blocks.append(
            DocumentBlock.model_validate({"reading_order_index": index, "block_type": block_type, field: payload})
        )
    return PageExtraction(page_number=number, blocks=blocks)


def join(*pages: PageExtraction) -> DocumentExtractionResult:
    return DocumentPostprocessor().process("doc", "doc.pdf", list(pages))


def rows_of(result: DocumentExtractionResult) -> list[list[list[str | None]]]:
    return [t.rows for t in result.unified_tables]


def warnings_of(result: DocumentExtractionResult) -> list[dict]:
    return result.model_dump(mode="json")["table_warnings"]


# Placing rows by column name


def test_reordered_continuation_is_placed_by_column_name():
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, continuation(["Amount", "ID", "Name"], [["20", "2", "Luis"]])),
    )

    assert rows_of(result) == [[ROW_1, ROW_2]]
    assert result.unified_tables[0].headers == HEADERS


def test_reordered_repeated_header_row_is_dropped():
    reordered = ["Amount", "ID", "Name"]
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, continuation(reordered, [reordered, ["20", "2", "Luis"]])),
    )

    assert rows_of(result) == [[ROW_1, ROW_2]]


@pytest.mark.parametrize(
    "inferred",
    [["Col_1", "Col_2", "Col_3"], ["Columna 1", "campo_2", "3"], ["Col_01", "Col_02", "Col_03"], ["", "", ""], []],
)
def test_first_row_with_the_parent_headers_is_used_as_header(inferred):
    rows = [["Amount", "ID", "Name"], ["20", "2", "Luis"]]
    result = join(page(1, table(HEADERS, [ROW_1])), page(2, continuation(inferred, rows)))

    assert rows_of(result) == [[ROW_1, ROW_2]]


def test_year_headers_are_real_headers():
    result = join(
        page(1, table(["2023", "2024"], [["a", "b"]])),
        page(2, continuation(["2024", "2023"], [["d", "c"]])),
    )

    assert rows_of(result) == [[["a", "b"], ["c", "d"]]]


def test_other_year_headers_are_another_table():
    result = join(
        page(1, table(["2023", "2024"], [["a", "b"]])),
        page(2, continuation(["2021", "2022"], [["c", "d"]])),
    )

    assert rows_of(result) == [[["a", "b"]], [["c", "d"]]]


def test_repeated_names_in_another_order_are_not_a_match():
    result = join(
        page(1, table(["Total", "Date", "Total"], [["1", "May", "2"]])),
        page(2, continuation(["Date", "Total", "Total"], [["June", "3", "4"]])),
    )

    assert len(result.unified_tables) == 2


@pytest.mark.parametrize(
    ("headers", "marked"),
    [(["Col_1", "Col_2", "Col_3"], True), ([], True), (["Col_1", "Col_2", "Col_3"], False)],
    ids=["numbered headers", "no headers", "open and unmarked"],
)
def test_first_row_with_repeated_names_in_another_order_is_not_data(headers, marked):
    rows = [["Date", "Total", "Total"], ["June", "3", "4"]]
    parent = table(["Total", "Date", "Total"], [["1", "May", "2"]], has_subsequent_continuation=not marked)
    build = continuation if marked else table

    result = join(page(1, parent), page(2, build(headers, rows, table_id="t2")))

    assert rows_of(result) == [[["1", "May", "2"]], rows]


def test_repeated_names_in_the_same_order_are_a_match():
    headers = ["Total", "Date", "Total"]
    result = join(
        page(1, table(headers, [["1", "May", "2"]])),
        page(2, continuation(headers, [["3", "June", "4"]])),
    )

    assert rows_of(result) == [[["1", "May", "2"], ["3", "June", "4"]]]


NAMES = ["ID", "Name", "Net amount", "Date", "2023", "2024", "City", "Code"]


@pytest.mark.parametrize("seed", range(50))
def test_no_value_is_lost_or_moved_when_columns_are_shuffled(seed):
    """Splits a table across pages. A part shows its headers, shows them as its first row, or has none.

    Without headers, the order of a part is certain only if the part before it kept the order of the table.
    """
    rng = random.Random(seed)  # noqa: S311
    headers = rng.sample(NAMES, rng.randint(2, 6))
    rows = [[None if rng.random() < 0.1 else f"{r}/{h}" for h in headers] for r in range(rng.randint(4, 20))]
    cuts = sorted(rng.sample(range(1, len(rows)), rng.randint(2, 3)))

    parts = [table(headers, rows[: cuts[0]])]
    joined = rows[: cuts[0]]  # what the first table of the result must hold
    in_order = True  # the last part has the order of the table
    for number, (start, end) in enumerate(zip(cuts, [*cuts[1:], len(rows)], strict=True), start=2):
        kind = rng.choice(["headers", "header row", "none", "none"])
        certain = kind != "none" or in_order
        order = list(range(len(headers)))
        if not certain or (kind != "none" and rng.random() < 0.5):
            rng.shuffle(order)
        names = [headers[i] for i in order]
        part_rows = [[row[i] for i in order] for row in rows[start:end]]
        unnamed = rng.choice([[], [f"Col_{n}" for n in range(1, len(headers) + 1)]])
        if kind == "header row":
            part_rows = [[*names], *part_rows]

        build = rng.choice([table, continuation])
        # Without headers and unmarked, the part before has to say that the table goes on.
        if kind == "none" and build is table:
            parts[-1].split_metadata.has_subsequent_continuation = True
        parts.append(build(names if kind == "headers" else unnamed, part_rows, table_id=f"t{number}"))
        if not certain:
            break  # it stays apart, and no later page can reach the first table
        joined = rows[:end]
        if kind != "none":
            in_order = order == sorted(order)

    result = join(*[page(number, part) for number, part in enumerate(parts, start=1)])

    assert result.unified_tables[0].headers == headers
    assert result.unified_tables[0].rows == joined
    values = []
    for unified in result.unified_tables:
        for row in unified.rows:
            for name, cell in zip(unified.headers, row, strict=True):
                if cell and "/" in cell:
                    values.append(cell)
                    assert name not in NAMES or cell.endswith(f"/{name}")
    assert sorted(values) == sorted(cell for row in rows[:end] for cell in row if cell)


# A part without headers after a reordered one

COL_N = ["Col_1", "Col_2", "Col_3"]
ROW_3 = ["30", "3", "Eva"]  # in an unknown order
REORDERED = ["Amount", "ID", "Name"]
MOVED_2 = ["20", "2", "Luis"]


@pytest.mark.parametrize(
    "pages",
    [
        [[continuation(REORDERED, [MOVED_2])], [continuation([], [ROW_3], table_id="t3")]],
        [[continuation(REORDERED, [MOVED_2])], [continuation(COL_N, [ROW_3], table_id="t3")]],
        [
            [continuation(REORDERED, [MOVED_2], has_subsequent_continuation=True)],
            [table(COL_N, [ROW_3], table_id="t3")],
        ],
        [[continuation(COL_N, [REORDERED, MOVED_2])], [continuation(COL_N, [ROW_3], table_id="t3")]],
    ],
    ids=["no headers", "numbered headers", "open and unmarked", "order from the first row"],
)
@pytest.mark.parametrize("one_page", [False, True], ids=["three pages", "one page"])
def test_part_without_headers_after_a_reordered_one_stays_separate(pages, one_page):
    blocks = [[table(HEADERS, [ROW_1])], *pages]
    if one_page:
        document = [page(1, *[payload for part in blocks for payload in part])]
    else:
        document = [page(number, *part) for number, part in enumerate(blocks, start=1)]

    result = join(*document)

    assert rows_of(result) == [[ROW_1, ROW_2], [ROW_3]]


def test_named_part_of_the_same_page_does_not_join_after_a_reordered_one():
    result = join(
        page(
            1,
            table(HEADERS, [ROW_1]),
            continuation(REORDERED, [MOVED_2]),
            continuation(COL_N, [ROW_3], table_id="t3", continuation_of_id="t1"),
        )
    )

    assert rows_of(result) == [[ROW_1, ROW_2], [ROW_3]]


def test_headers_in_the_order_of_the_table_make_the_order_certain_again():
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, continuation(REORDERED, [MOVED_2])),
        page(3, continuation(HEADERS, [["3", "Eva", "30"]], table_id="t3")),
        page(4, continuation(COL_N, [["4", "Max", "40"]], table_id="t4")),
    )

    assert rows_of(result) == [[ROW_1, ROW_2, ["3", "Eva", "30"], ["4", "Max", "40"]]]


@pytest.mark.parametrize(
    ("headers", "first_row", "mark"),
    [
        (HEADERS, REORDERED, {}),
        (REORDERED, HEADERS, {}),
        (HEADERS, REORDERED, {"split_type": HORIZONTAL}),
    ],
    ids=["headers in order", "headers reordered", "marked horizontal"],
)
def test_part_whose_first_row_contradicts_its_headers_stays_separate(headers, first_row, mark):
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, continuation(headers, [first_row, ROW_2], **mark)),
    )

    assert rows_of(result) == [[ROW_1], [first_row, ROW_2]]


# Other ways to an order that is not certain


@pytest.mark.parametrize(
    ("first", "doubtful"),
    [
        (table(HEADERS, [ROW_1]), continuation(HEADERS, [REORDERED, MOVED_2])),
        (table(HEADERS, [ROW_1], has_subsequent_continuation=True), table(REORDERED, [HEADERS, ROW_2], "t2")),
    ],
    ids=["contradicts itself", "unmarked and contradicts itself"],
)
def test_part_without_headers_does_not_follow_a_part_with_moved_names(first, doubtful):
    result = join(page(1, first), page(2, doubtful), page(3, continuation(COL_N, [ROW_3], table_id="t3")))

    assert len(result.unified_tables) == 3
    assert rows_of(result)[2] == [ROW_3]


def test_part_without_headers_does_not_follow_a_first_table_that_contradicts_itself():
    result = join(page(1, table(HEADERS, [REORDERED, MOVED_2])), page(2, continuation(COL_N, [ROW_3])))

    assert rows_of(result) == [[REORDERED, MOVED_2], [ROW_3]]


@pytest.mark.parametrize(
    "rows",
    [
        [[*REORDERED, None], MOVED_2],
        [HEADERS, REORDERED, MOVED_2],
        [["Amount", "ID", None], MOVED_2],
        [[*HEADERS, None], ROW_2],
    ],
    ids=["blank cell after the names", "second header row", "one name not read", "blank cell after names in order"],
)
def test_doubtful_header_row_is_not_joined_by_position(rows):
    result = join(page(1, table(HEADERS, [ROW_1])), page(2, continuation(COL_N, rows)))

    assert len(result.unified_tables) == 2
    assert len(result.unified_tables[1].rows) == len(rows)


def test_part_whose_first_row_has_two_of_its_names_moved_stays_separate():
    first_row = ["Amount", "ID", None]

    result = join(page(1, table(HEADERS, [ROW_1])), page(2, continuation(HEADERS, [first_row, ROW_2])))

    assert rows_of(result) == [[ROW_1], [first_row, ROW_2]]


@pytest.mark.parametrize(
    ("headers", "row"),
    [(HEADERS, ["Name", "2", "20"]), (["Item", "Qty", "Total"], ["Total", None, "500"])],
    ids=["a name as a value", "line of totals"],
)
def test_one_column_name_in_a_data_row_is_still_data(headers, row):
    result = join(page(1, table(headers, [ROW_1])), page(2, continuation(COL_N, [row])))

    assert rows_of(result) == [[ROW_1, row]]


BUDGET = [["Income", "500"], ["Costs", "300"]]  # under one blank header and "Total"


@pytest.mark.parametrize(
    "rows",
    [[["Total", None], ["Tax", "40"]], [["Total", None]]],
    ids=["with more rows", "only row"],
)
def test_one_name_in_another_column_may_be_a_header_or_data(rows):
    result = join(page(1, table(["", "Total"], BUDGET)), page(2, continuation([], rows)))

    assert rows_of(result) == [BUDGET, rows]


@pytest.mark.parametrize(
    ("first_row", "added"),
    [(["Total", "500"], [["Total", "500"], ["Tax", "40"]]), (["", "Total"], [["Tax", "40"]])],
    ids=["total line is data", "repeated header"],
)
def test_first_row_under_one_blank_header(first_row, added):
    result = join(page(1, table(["", "Total"], BUDGET)), page(2, continuation([], [first_row, ["Tax", "40"]])))

    assert rows_of(result) == [[*BUDGET, *added]]


def test_part_without_headers_does_not_follow_added_columns():
    left = table(["ID"], [["1"]])
    right = continuation(["Name", "ID", "Amount"], [["Ana", "1", "10"]], split_type=HORIZONTAL)

    result = join(page(1, left, right), page(2, continuation(COL_N, [["Luis", "2", "20"]], table_id="t3")))

    assert rows_of(result) == [[["1", "Ana", "10"]], [["Luis", "2", "20"]]]


def test_headers_after_added_columns_make_the_order_certain_again():
    result = join(
        page(1, table(["ID", "Name"], [["1", "Ana"]]), continuation(["Amount"], [["10"]], split_type=HORIZONTAL)),
        page(2, continuation(HEADERS, [ROW_2], table_id="t3")),
        page(3, continuation(COL_N, [["3", "Eva", "30"]], table_id="t4")),
    )

    assert rows_of(result) == [[ROW_1, ROW_2, ["3", "Eva", "30"]]]


@pytest.mark.parametrize(
    ("before", "headers"),
    [
        ([table(["Debit", "Credit"], [["1", "0"]])], ["Credit", "Debit"]),
        ([table(["Total", "Date", "Total"], [ROW_1])], ["Date", "Total", "Total"]),
        ([table(HEADERS, [ROW_1]), table(["City"], [["Quito"]], table_id="t2")], REORDERED),
        ([table(HEADERS, [ROW_1]), continuation(["City"], [["Quito"]], split_type=HORIZONTAL)], REORDERED),
    ],
    ids=["swapped columns", "repeated names moved", "after another table", "after added columns"],
)
def test_new_table_with_clear_headers_defines_its_own_order(before, headers):
    first, second = [str(n) for n in range(len(headers))], [str(n) for n in range(10, 10 + len(headers))]

    result = join(
        page(1, *before, table(headers, [first], table_id="t3")),
        page(2, continuation([], [second], table_id="t4")),
    )

    assert result.unified_tables[-1].headers == headers
    assert result.unified_tables[-1].rows == [first, second]


def test_numbered_columns_are_not_placed_by_name():
    result = join(page(1, table(["1", "2"], [["a", "b"]])), page(2, continuation(["2", "1"], [["c", "d"]])))

    assert rows_of(result) == [[["a", "b"]], [["c", "d"]]]


# Comparing headers


@pytest.mark.parametrize(
    ("parent_headers", "child_headers"),
    [
        (["ID", "Nombre"], ["Cantidad", "Precio"]),
        (["Fecha", "Monto"], ["Fecha", "Monto neto"]),
        (["A", "B", "C"], ["A", "B", "D"]),
        (["Item", "%"], ["Item", "$"]),
        (["Item", "Monto ($)"], ["Item", "Monto (%)"]),
        (["Item", "Price €"], ["Item", "Price £"]),
        (["Item", "Order"], ["Item", "Order #"]),
        (["Item", "Price ¥"], ["Item", "Price ₩"]),
        (["Item", "✓"], ["Item", "✗"]),
    ],
)
def test_headers_are_not_matched_by_substring_or_percentage(parent_headers, child_headers):
    result = join(
        page(1, table(parent_headers, [["x"] * len(parent_headers)])),
        page(2, continuation(child_headers, [["y"] * len(child_headers)])),
    )

    assert len(result.unified_tables) == 2


def test_headers_are_compared_by_words():
    result = join(
        page(1, table(["MONTO_NETO", "Descripción"], [["1", "a"]])),
        page(2, continuation([" descripcion", "monto  neto "], [["b", "2"]])),
    )

    assert rows_of(result) == [[["1", "a"], ["2", "b"]]]


# Extra cells


def test_extra_cells_are_kept_and_reported():
    result = join(
        page(1, table(HEADERS, [ROW_1, [*ROW_2, "late", "paid"]])),
        page(2, continuation(HEADERS, [["3", "Eva", "30"]])),
    )

    unified = result.unified_tables[0]
    assert unified.rows == [
        [*ROW_1, None, None],
        [*ROW_2, "late", "paid"],
        ["3", "Eva", "30", None, None],
    ]
    assert unified.headers == [*HEADERS, "Col_4", "Col_5"]
    assert warnings_of(result) == [{"code": "extra_cells", "table_id": "t1", "rows": [1]}]


def test_extra_cells_of_several_pages_are_reported_once_per_table():
    result = join(
        page(1, table(HEADERS, [[*ROW_1, "x"]])),
        page(2, continuation(HEADERS, [[*ROW_2, "y"]])),
    )

    assert rows_of(result) == [[[*ROW_1, "x"], [*ROW_2, "y"]]]
    assert warnings_of(result) == [{"code": "extra_cells", "table_id": "t1", "rows": [0, 1]}]


def test_extra_cells_of_a_reordered_continuation_go_to_the_end():
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, continuation(["Amount", "ID", "Name"], [["20", "2", "Luis", "late"]])),
    )

    assert rows_of(result) == [[[*ROW_1, None], [*ROW_2, "late"]]]
    assert warnings_of(result) == [{"code": "extra_cells", "table_id": "t1", "rows": [1]}]


def test_tables_that_are_not_joined_are_rectangular_too():
    result = join(
        page(1, table(["A", "B"], [["1"], ["2", "3", "4"]])),
        page(2, table(["C"], [["5", "6"]], table_id="t2")),
    )

    assert rows_of(result) == [[["1", None, None], ["2", "3", "4"]], [["5", "6"]]]
    assert [t.headers for t in result.unified_tables] == [["A", "B", "Col_3"], ["C", "Col_2"]]
    assert warnings_of(result) == [
        {"code": "extra_cells", "table_id": "t1", "rows": [1]},
        {"code": "join_rejected", "table_id": "t2", "rows": []},
        {"code": "extra_cells", "table_id": "t2", "rows": [0]},
    ]


def test_table_without_problems_has_no_warnings():
    assert warnings_of(join(page(1, table(HEADERS, [ROW_1])))) == []


# Tables without a list of headers


def test_columns_of_a_table_without_headers_are_numbered_without_warning():
    result = join(page(1, table([], [["a", "b"], ["c"]])))

    assert result.unified_tables[0].headers == ["Col_1", "Col_2"]
    assert rows_of(result) == [[["a", "b"], ["c", None]]]
    assert warnings_of(result) == []


def test_rows_longer_than_the_first_one_are_extra_in_a_table_without_headers():
    result = join(page(1, table([], [["a", "b"], ["c", "d", "e"]])))

    assert result.unified_tables[0].headers == ["Col_1", "Col_2", "Col_3"]
    assert rows_of(result) == [[["a", "b", None], ["c", "d", "e"]]]
    assert warnings_of(result) == [{"code": "extra_cells", "table_id": "t1", "rows": [1]}]


def test_table_without_headers_is_still_joined_by_position():
    result = join(page(1, table(HEADERS, [ROW_1])), page(2, continuation([], [["2", "Luis"], ["3", "Eva", "30"]])))

    assert rows_of(result) == [[ROW_1, ["2", "Luis", None], ["3", "Eva", "30"]]]
    assert warnings_of(result) == []


def test_columns_are_added_after_those_of_a_table_without_headers():
    result = join(
        page(1, table([], [["1", "Ana"]]), continuation(["City"], [["Quito"]], split_type=HORIZONTAL)),
    )

    assert result.unified_tables[0].headers == ["Col_1", "Col_2", "City"]
    assert rows_of(result) == [[["1", "Ana", "Quito"]]]
    assert warnings_of(result) == []


def test_half_without_headers_adds_numbered_columns():
    result = join(page(1, table(HEADERS, [ROW_1]), continuation([], [["Quito"]], split_type=HORIZONTAL)))

    assert result.unified_tables[0].headers == [*HEADERS, "Col_4"]
    assert rows_of(result) == [[[*ROW_1, "Quito"]]]
    assert warnings_of(result) == []


# Choosing the parent of a marked continuation


def test_table_over_three_pages_that_names_the_first_one():
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, continuation(HEADERS, [ROW_2], continuation_of_id="t1")),
        page(3, continuation(HEADERS, [["3", "Eva", "30"]], table_id="t3", continuation_of_id="t1")),
    )

    assert rows_of(result) == [[ROW_1, ROW_2, ["3", "Eva", "30"]]]


@pytest.mark.parametrize(
    "child",
    [
        continuation(HEADERS, [["3", "Eva", "30"]], table_id="t3", continuation_of_id="t1"),
        table(HEADERS, [["3", "Eva", "30"]], table_id="t3"),
    ],
    ids=["marked with a guessed id", "unmarked"],
)
def test_rows_go_to_the_last_of_two_tables_with_the_same_headers(child):
    result = join(page(1, table(HEADERS, [ROW_1]), table(HEADERS, [ROW_2], table_id="t2")), page(2, child))

    assert rows_of(result) == [[ROW_1], [ROW_2, ["3", "Eva", "30"]]]


def test_named_table_of_the_previous_page_when_the_last_one_does_not_match():
    result = join(
        page(1, table(HEADERS, [ROW_1]), table(["City"], [["Quito"]], table_id="t2")),
        page(2, continuation(HEADERS, [ROW_2], table_id="t3", continuation_of_id="t1")),
    )

    assert rows_of(result) == [[ROW_1, ROW_2], [["Quito"]]]


def test_named_table_of_the_same_page_is_the_parent():
    result = join(
        page(
            1,
            table(HEADERS, [ROW_1]),
            table(HEADERS, [["9", "Max", "90"]], table_id="t2"),
            continuation(HEADERS, [ROW_2], table_id="t3", continuation_of_id="t1"),
        )
    )

    assert rows_of(result) == [[ROW_1, ROW_2], [["9", "Max", "90"]]]


@pytest.mark.parametrize("other_in_between", [False, True])
def test_named_table_of_the_same_page_takes_rows_by_position_only_if_it_is_the_last(other_in_between):
    other = [table(["City", "Zip"], [["Quito", "17"]], table_id="t2")] if other_in_between else []
    child = continuation(["Col_1", "Col_2", "Col_3"], [ROW_2], table_id="t3", continuation_of_id="t1")

    result = join(page(1, table(HEADERS, [ROW_1]), *other, child))

    assert rows_of(result)[0] == ([ROW_1] if other_in_between else [ROW_1, ROW_2])


@pytest.mark.parametrize("named", ["t1", "t2"])
def test_table_can_be_named_by_the_id_of_any_of_its_parts(named):
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, continuation(HEADERS, [ROW_2]), table(["City"], [["Quito"]], table_id="t3")),
        page(3, continuation(HEADERS, [["3", "Eva", "30"]], table_id="t4", continuation_of_id=named)),
    )

    assert rows_of(result) == [[ROW_1, ROW_2, ["3", "Eva", "30"]], [["Quito"]]]


def test_guessed_id_is_not_enough_to_join_by_position():
    result = join(
        page(1, table(HEADERS, [ROW_1]), table(["City", "Zip"], [["Quito", "17"]], table_id="t2")),
        page(2, continuation(["Col_1", "Col_2", "Col_3"], [ROW_2], table_id="t3", continuation_of_id="t1")),
    )

    assert len(result.unified_tables) == 3


def test_continuation_marked_only_by_split_type():
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, table(["Col_1", "Col_2", "Col_3"], [ROW_2], "t2", split_type=TableSplitType.VERTICAL_CONTINUATION)),
    )

    assert rows_of(result) == [[ROW_1, ROW_2]]


def test_position_join_needs_the_same_number_of_columns():
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, continuation(["Col_1", "Col_2"], [["2", "Luis"]])),
    )

    assert len(result.unified_tables) == 2


@pytest.mark.parametrize("marked", [True, False])
def test_missing_page_in_the_middle_is_not_joined(marked):
    build = continuation if marked else table
    result = join(page(1, table(HEADERS, [ROW_1])), page(3, build(HEADERS, [ROW_2])))

    assert len(result.unified_tables) == 2


def test_open_table_joins_the_first_table_of_the_next_page():
    result = join(
        page(1, table(HEADERS, [ROW_1], has_subsequent_continuation=True)),
        page(2, TextParagraphPayload(content="x"), table(["Col_1", "Col_2", "Col_3"], [ROW_2], table_id="t2")),
    )

    assert rows_of(result) == [[ROW_1, ROW_2]]


def test_open_table_does_not_join_an_unmarked_table_of_the_same_page():
    result = join(
        page(1, table(HEADERS, [ROW_1], has_subsequent_continuation=True), table(HEADERS, [ROW_2], table_id="t2"))
    )

    assert len(result.unified_tables) == 2


def test_horizontal_mark_with_the_same_headers_joins_rows():
    result = join(
        page(1, table(HEADERS, [ROW_1]), continuation(HEADERS, [ROW_2], split_type=HORIZONTAL)),
    )

    assert rows_of(result) == [[ROW_1, ROW_2]]


def test_horizontal_join_keeps_short_and_extra_cells_in_their_columns():
    result = join(
        page(
            1,
            table(["ID", "Name"], [["1"], ["2", "Luis", "late"]]),
            continuation(["Amount"], [["10"], ["20", "paid"]], split_type=HORIZONTAL),
        )
    )

    assert result.unified_tables[0].headers == ["ID", "Name", "Amount", "Col_4", "Col_5"]
    assert rows_of(result) == [[["1", None, "10", None, None], ["2", "Luis", "20", "late", "paid"]]]
    assert warnings_of(result) == [{"code": "extra_cells", "table_id": "t1", "rows": [1]}]


def test_columns_on_the_third_page_of_a_table_are_joined():
    result = join(
        page(1, table(HEADERS, [ROW_1])),
        page(2, continuation(HEADERS, [ROW_2])),
        page(3, continuation(["City"], [["Quito"], ["Loja"]], table_id="t3", split_type=HORIZONTAL)),
    )

    assert rows_of(result) == [[[*ROW_1, "Quito"], [*ROW_2, "Loja"]]]


def test_parts_with_nothing_in_them_are_kept_or_skipped():
    empty = page(2, table([], [], table_id="t2", is_continuation=True))
    for index, block_type in enumerate([BlockType.HEADER_METADATA, BlockType.TABLE], start=2):
        empty.blocks.append(DocumentBlock(reading_order_index=index, block_type=block_type))

    result = join(page(1, table(HEADERS, [ROW_1])), empty)

    assert rows_of(result) == [[ROW_1], []]
    assert warnings_of(result) == [warning("join_rejected", [], "t2")]


# Halves of a wide table


def half(headers, rows, table_id="t2", **kwargs) -> TablePayload:
    return continuation(headers, rows, table_id, split_type=HORIZONTAL, **kwargs)


def warning(code: str, rows: list[int], table_id: str = "t1") -> dict:
    return {"code": code, "table_id": table_id, "rows": rows}


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ([["1"], ["2"]], [["a"]]),
        ([["1"]], [["a"], ["b"]]),
        ([["1"]], [["a"], ["b"], ["c"]]),
        ([], [["a"]]),
        ([["1"]], []),
    ],
    ids=["fewer rows", "one more row", "two more rows", "no rows on the left", "no rows on the right"],
)
def test_halves_with_a_different_number_of_rows_stay_separate(left, right):
    result = join(page(1, table(["ID"], left), half(["City"], right)))

    assert rows_of(result) == [left, right]
    assert warnings_of(result) == [warning("uneven_halves", [], "t2")]


@pytest.mark.parametrize(
    "pages",
    [
        [[table(HEADERS, [ROW_1]), half(HEADERS, [["Amount", "ID", "Name"], ROW_2])]],
        [[table(["ID"], [["1"]])], [], [half(["City"], [])]],
    ],
    ids=["same headers", "no parent"],
)
def test_other_separate_tables_are_not_reported_as_uneven(pages):
    result = join(*[page(number, *part) for number, part in enumerate(pages, start=1)])

    assert len(result.unified_tables) == 2
    assert warnings_of(result) == [warning("join_rejected", [], "t2")]


@pytest.mark.parametrize(
    ("headers", "row", "after"),
    [
        (["Col_1", "Col_2"], ["3", "Eva"], [[["Quito", "17"]], [["3", "Eva"]]]),
        (["City", "Zip"], ["Loja", "11"], [[["Quito", "17"], ["Loja", "11"]]]),
    ],
    ids=["no headers", "headers of the half"],
)
def test_after_an_uneven_half_only_headers_say_which_table_continues(headers, row, after):
    people = [["1", "Ana"], ["2", "Luis"]]
    first = page(1, table(["ID", "Name"], people), half(["City", "Zip"], [["Quito", "17"]]))

    result = join(first, page(2, continuation(headers, [row], table_id="t3")))

    assert rows_of(result) == [people, *after]


PEOPLE = [["1", "Ana"], ["2", ""]]  # under "ID" and "Name"
CITIES = [["1", "Ana", "Quito"], ["2", "", "Loja"]]


@pytest.mark.parametrize(
    ("name", "values"),
    [("ID", ["1", "2"]), ("\u00edd.", ["1", "2"]), ("ID", [" 1 ", "2"])],
    ids=["same name", "other case and accents", "outer spaces"],
)
def test_repeated_column_with_the_same_values_is_dropped(name, values):
    right = half([name, "City"], [[values[0], "Quito"], [values[1], "Loja"]])

    result = join(page(1, table(["ID", "Name"], PEOPLE), right))

    assert result.unified_tables[0].headers == ["ID", "Name", "City"]
    assert rows_of(result) == [CITIES]
    assert warnings_of(result) == []


def test_null_and_empty_cells_are_the_same_value():
    result = join(page(1, table(["ID", "Name"], PEOPLE), half(["Name"], [["Ana"], [None]])))

    assert rows_of(result) == [PEOPLE]
    assert warnings_of(result) == []


@pytest.mark.parametrize(
    ("name", "values", "differing"),
    [
        ("ID", ["2", "1"], [0, 1]),
        ("ID", ["1", "3"], [1]),
        ("ID", ["1", None], [1]),
        ("id", ["9", "2"], [0]),
    ],
    ids=["rows in another order", "one value", "value against null", "other case"],
)
def test_repeated_column_with_other_values_is_added_and_reported(name, values, differing):
    right = half([name, "City"], [[values[0], "Quito"], [values[1], "Loja"]])

    result = join(page(1, table(["ID", "Name"], PEOPLE), right))

    assert result.unified_tables[0].headers == ["ID", "Name", name, "City"]
    assert rows_of(result) == [[["1", "Ana", values[0], "Quito"], ["2", "", values[1], "Loja"]]]
    assert warnings_of(result) == [warning("different_repeated_column", differing)]


@pytest.mark.parametrize(
    ("values", "added", "differing"),
    [(["1", "3"], False, []), (["2", "4"], False, []), (["1", "4"], True, [1])],
    ids=["as the first", "as the second", "as neither"],
)
def test_repeated_column_of_a_name_that_the_table_has_twice(values, added, differing):
    left = table(["Total", "Date", "Total"], [["1", "May", "2"], ["3", "June", "4"]])
    right = half(["Total", "City"], [[values[0], "Quito"], [values[1], "Loja"]])

    result = join(page(1, left, right))

    assert result.unified_tables[0].headers == ["Total", "Date", "Total", *(["Total"] if added else []), "City"]
    assert [row[:3] for row in rows_of(result)[0]] == [["1", "May", "2"], ["3", "June", "4"]]
    assert [row[-1] for row in rows_of(result)[0]] == ["Quito", "Loja"]
    assert warnings_of(result) == ([warning("different_repeated_column", differing)] if added else [])


@pytest.mark.parametrize(
    ("left", "right", "joined"),
    [
        (["ID", ""], ["", "City"], ["ID", "", "", "City"]),
        (["Col_1"], ["Col_1"], ["Col_1", "Col_2"]),
        (["ID", "Col_2"], ["Col_1", "Col_2"], ["ID", "Col_2", "Col_3", "Col_4"]),
        ([], [], ["Col_1", "Col_2"]),
        (["ID"], ["1", "2", "3"], ["ID", "1", "2", "3"]),
        (["ID"], ["Campo 1", "C2", "col_3", "Col_04"], ["ID", "Campo 1", "C2", "col_3", "Col_04"]),
    ],
    ids=[
        "blank in both",
        "same numbered",
        "numbered after names",
        "no headers",
        "bare numbers",
        "other numbered forms",
    ],
)
def test_columns_without_a_name_are_always_added(left, right, joined):
    first, second = (["x"] * max(len(headers), 1) for headers in (left, right))  # the same value everywhere

    result = join(page(1, table(left, [first]), half(right, [second])))

    assert result.unified_tables[0].headers == joined
    assert rows_of(result) == [[[*first, *second]]]
    assert warnings_of(result) == []


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ([["ID"], ["1"], ["2"]], [["Quito"], ["Loja"]]),
        ([["1"], ["2"]], [["City"], ["Quito"], ["Loja"]]),
        ([["ID"], ["1"], ["2"]], [["City"], ["Quito"], ["Loja"]]),
    ],
    ids=["in the first half", "in the second half", "in both halves"],
)
def test_repeated_header_row_of_a_half_is_dropped(left, right):
    result = join(page(1, table(["ID"], left), half(["City"], right)))

    assert rows_of(result) == [[["1", "Quito"], ["2", "Loja"]]]
    assert warnings_of(result) == []


def test_uneven_half_is_reported_with_its_final_id():
    result = join(page(1, table(["ID"], [["1"]]), half(["City"], [["a"], ["b"]], table_id="t1")))

    assert warnings_of(result) == [warning("uneven_halves", [], "t1_p1_b2")]


def test_different_column_is_reported_with_the_final_id_of_the_table():
    other = table(["Zip"], [["17"]])

    result = join(page(1, other, table(["ID"], [["1"]]), half(["ID", "City"], [["2", "Quito"]])))

    assert warnings_of(result) == [warning("different_repeated_column", [0], "t1_p1_b2")]


def test_different_columns_of_several_halves_are_reported_once():
    left = table(["ID"], [["1"], ["2"], ["3"]])
    first = half(["ID", "A"], [["1", "a"], ["9", "b"], ["9", "c"]])
    second = half(["ID", "B"], [["8", "d"], ["2", "e"], ["7", "f"]], table_id="t3")

    result = join(page(1, left, first, second))

    assert result.unified_tables[0].headers == ["ID", "ID", "A", "ID", "B"]
    assert warnings_of(result) == [warning("different_repeated_column", [0, 1, 2])]


def test_different_column_and_extra_cells_are_both_reported():
    result = join(page(1, table(["ID"], [["1", "late"]]), half(["ID", "City"], [["2", "Quito"]])))

    assert result.unified_tables[0].headers == ["ID", "ID", "City", "Col_4"]
    assert rows_of(result) == [[["1", "2", "Quito", "late"]]]
    assert warnings_of(result) == [warning("different_repeated_column", [0]), warning("extra_cells", [0])]


def test_uneven_half_and_its_extra_cells_are_both_reported():
    result = join(page(1, table(["ID"], [["1"]]), half(["City"], [["a", "late"], ["b"]])))

    assert warnings_of(result) == [warning("uneven_halves", [], "t2"), warning("extra_cells", [0], "t2")]


@pytest.mark.parametrize("seed", range(50))
def test_no_value_is_lost_or_changes_row_when_halves_are_joined(seed):
    """Splits a wide table in two halves. The second one may show columns of the first, some with another value."""
    rng = random.Random(seed)  # noqa: S311
    names = rng.sample(NAMES, rng.randint(2, 6))
    rows = [[None if rng.random() < 0.1 else f"{r}/{n}" for n in names] for r in range(rng.randint(1, 8))]
    cut = rng.randint(1, len(names) - 1)
    repeated = rng.sample(range(cut), rng.randint(0, cut))
    order = rng.sample([*repeated, *range(cut, len(names))], len(repeated) + len(names) - cut)
    right_headers = [rng.choice([names[i], names[i].upper(), names[i].lower()]) for i in order]
    right_rows = [[row[i] for i in order] for row in rows]
    changed = {}  # repeated column: the row where the second half has another value
    for column, source in enumerate(order):
        if source < cut and rng.random() < 0.3:
            changed[column] = rng.randrange(len(rows))
            right_rows[changed[column]][column] = f"{changed[column]}/other"

    # Either half may show its header again as its first row.
    left = [names[:cut]] if rng.random() < 0.5 else []
    right = [[*right_headers]] if rng.random() < 0.5 else []
    second = half(right_headers, [*right, *right_rows])
    first = table(names[:cut], [*left, *(row[:cut] for row in rows)])
    pages = [page(1, first, second)] if rng.random() < 0.5 else [page(1, first), page(2, second)]

    result = join(*pages)

    added = [column for column, source in enumerate(order) if source >= cut or column in changed]
    assert result.unified_tables[0].headers == [*names[:cut], *(right_headers[c] for c in added)]
    assert rows_of(result) == [[[*row[:cut], *(right_rows[r][c] for c in added)] for r, row in enumerate(rows)]]
    differing = sorted(set(changed.values()))
    assert warnings_of(result) == ([warning("different_repeated_column", differing)] if changed else [])


def test_half_goes_to_the_named_table_of_the_previous_page():
    right = half(["City"], [["Quito"]], table_id="t3", continuation_of_id="t1")

    result = join(page(1, table(["ID"], [["1"]]), table(["Zip"], [["17"]], table_id="t2")), page(2, right))

    assert rows_of(result) == [[["1", "Quito"]], [["17"]]]


# Unmarked continuation


def test_same_headers_at_the_top_of_the_next_page_are_joined():
    result = join(page(1, table(HEADERS, [ROW_1], caption="Staff")), page(2, table(HEADERS, [ROW_2], table_id="t2")))

    assert rows_of(result) == [[ROW_1, ROW_2]]


def test_repeated_page_header_and_footer_do_not_stop_the_join():
    letterhead = HeaderMetadataPayload(document_title="Payroll", issuing_entity="ACME S.A.")
    repeated = HeaderMetadataPayload(document_title="PAYROLL", issuing_entity="Acme, S.A.")
    result = join(
        page(1, letterhead, table(HEADERS, [ROW_1], caption="Staff"), FooterNotePayload(content="Page 1")),
        page(2, repeated, table(HEADERS, [ROW_2], table_id="t2", caption="STAFF")),
    )

    assert rows_of(result) == [[ROW_1, ROW_2]]


def invoice(number: int, folio: str, payload: TablePayload) -> PageExtraction:
    return page(number, HeaderMetadataPayload(document_title="Invoice", folio_or_id=folio), payload)


@pytest.mark.parametrize("open_parent", [False, True])
def test_two_invoices_with_the_same_format_stay_separate(open_parent):
    result = join(
        invoice(1, "F-001", table(HEADERS, [ROW_1], has_subsequent_continuation=open_parent)),
        invoice(2, "F-002", table(HEADERS, [ROW_2], table_id="t2")),
    )

    assert rows_of(result) == [[ROW_1], [ROW_2]]


@pytest.mark.parametrize("open_parent", [False, True])
def test_folio_below_the_table_starts_another_document(open_parent):
    result = join(
        invoice(1, "F-001", table(HEADERS, [ROW_1], has_subsequent_continuation=open_parent)),
        page(2, table(HEADERS, [ROW_2], table_id="t2"), HeaderMetadataPayload(folio_or_id="F-002")),
    )

    assert rows_of(result) == [[ROW_1], [ROW_2]]


@pytest.mark.parametrize(
    ("folio", "child"),
    [("F-001", table(HEADERS, [ROW_2], table_id="t2")), ("F-002", continuation(HEADERS, [ROW_2]))],
    ids=["same document header", "marked child"],
)
def test_open_table_is_joined_when_the_child_belongs_to_it(folio, child):
    parent = table(HEADERS, [ROW_1], has_subsequent_continuation=True)

    result = join(invoice(1, "F-001", parent), invoice(2, folio, child))

    assert rows_of(result) == [[ROW_1, ROW_2]]


PARENT = table(HEADERS, [ROW_1], caption="January expenses")
CHILD = table(HEADERS, [ROW_2], table_id="t2")
PARAGRAPH = TextParagraphPayload(content="Some text")


@pytest.mark.parametrize(
    ("first_page", "second_page"),
    [
        ([PARENT, PARAGRAPH], [CHILD]),
        ([PARENT], [PARAGRAPH, CHILD]),
        ([PARENT], [HeaderMetadataPayload(document_date="2026-02-01"), CHILD]),
        ([PARENT], [table(HEADERS, [ROW_2], table_id="t2", caption="February expenses")]),
        ([PARENT], [table(["Col_1", "Col_2", "Col_3"], [ROW_2], table_id="t2")]),
    ],
    ids=["text after parent", "text before child", "new document header", "other caption", "no real headers"],
)
def test_unmarked_table_that_may_be_another_one_is_not_joined(first_page, second_page):
    result = join(page(1, *first_page), page(2, *second_page))

    assert rows_of(result) == [[ROW_1], [ROW_2]]


# Result and logs


def test_table_ids_are_unique_and_pages_are_not_changed():
    pages = [
        page(2, continuation(["Amount", "ID", "Name"], [["20", "2", "Luis"]], table_id="t1")),
        page(1, table(HEADERS, [[*ROW_1, "x"]]), table(["City"], [["Quito"]])),
    ]
    before = [p.model_dump() for p in pages]

    result = join(*pages)

    ids = [t.split_metadata.table_id for t in result.unified_tables]
    assert len(set(ids)) == len(ids) == 3
    assert not any(t.split_metadata.is_continuation for t in result.unified_tables)
    assert [p.model_dump() for p in pages] == before


def test_pages_and_blocks_are_read_by_their_numbers():
    first = page(1, TextParagraphPayload(content="x"), table(HEADERS, [ROW_1]))
    second = page(2, table(HEADERS, [ROW_2], table_id="t2"), TextParagraphPayload(content="y"))
    first.blocks.reverse()
    second.blocks.reverse()

    assert rows_of(join(second, first)) == [[ROW_1, ROW_2]]


def test_table_that_is_not_joined_is_marked_as_independent():
    split = TableSplitType.VERTICAL_CONTINUATION
    child = continuation(["City"], [["Quito"]], continuation_of_id="t1", split_type=split)

    metadata = join(page(1, table(HEADERS, [ROW_1])), page(2, child)).unified_tables[1].split_metadata

    assert (metadata.is_continuation, metadata.continuation_of_id) == (False, None)
    assert metadata.split_type == TableSplitType.NONE


def test_logs_have_no_document_content(caplog):
    with caplog.at_level(logging.DEBUG):
        join(
            page(1, table(["SecretHeader", "B"], [["SecretCell", "1"]], "secret_id", caption="SecretCaption")),
            page(2, continuation(["Other", "B"], [["SecretCell", "1", "2"]], "secret_id_2")),
        )

    assert "secret" not in caplog.text.lower()
