"""Score controlled changes to the synthetic answers."""

from unittest.mock import patch

import pytest

from docustruct.schemas.document import CENSORED_SENTINEL, BlockType, DocumentExtractionResult, UnifiedTable
from docustruct.services.postprocessor import DocumentPostprocessor
from scripts.evaluation import score_case
from scripts.generate_dataset import cases


def answer(name: str) -> DocumentExtractionResult:
    return next(case for case in cases() if case.document_id == name)


@pytest.mark.parametrize(("name", "raw", "unified"), [("split", 42, 39), ("wide", 24, 21)])
def test_join_with_new_ids_and_a_typo(name: str, raw: int, unified: int) -> None:
    expected = answer(name)
    actual = expected.model_copy(deep=True)
    table = actual.unified_tables[0]
    table.split_metadata.table_id = "other"
    table.rows[-1][-1] = "typo"
    scores = score_case(expected, actual)
    assert scores["model"]["cells_correct"] == scores["model"]["cells_total"] == raw
    assert scores["joiner"]["cells_correct"] == scores["joiner"]["cells_total"] == unified
    result = scores["end_to_end"]
    assert result["cells_correct"] == unified - 1
    assert result["joins_correct"] == result["joins_expected"] == 1
    assert result["joins_false"] == 0


@pytest.mark.parametrize("name", ["split", "wide"])
def test_separate_or_dropped_fragments(name: str) -> None:
    expected = answer(name)
    actual = expected.model_copy(deep=True)
    actual.unified_tables = [
        UnifiedTable(**block.table_data.model_dump(), source_pages=[page.page_number])
        for page in actual.pages
        for block in page.blocks
        if block.table_data
    ]
    for count in (2, 1, 0):
        actual.unified_tables = actual.unified_tables[:count]
        result = score_case(expected, actual)["end_to_end"]
        assert result["joins_expected"] == 1
        assert result["joins_correct"] == result["joins_false"] == 0
        assert result["cells_correct"] < result["cells_total"]


def test_false_join_requires_evidence_of_both_tables() -> None:
    expected = answer("adjacent")
    actual = expected.model_copy(deep=True)
    second = actual.unified_tables.pop()
    assert score_case(expected, actual)["end_to_end"]["joins_false"] == 0
    actual.unified_tables[0].rows.extend(second.rows)
    result = score_case(expected, actual)["end_to_end"]
    assert result["joins_false"] == 1
    assert result["joins_expected"] == result["joins_correct"] == 0


def test_missing_page_keeps_other_page_aligned() -> None:
    expected = answer("split")
    actual = expected.model_copy(deep=True)
    actual.pages.pop(0)
    result = score_case(expected, actual)["model"]
    assert result["cells_correct"] == 12
    assert result["cells_total"] == 42


def test_header_extra_missing_and_moved_redaction() -> None:
    expected = answer("redacted")
    actual = expected.model_copy(deep=True)
    table = actual.unified_tables[0]
    table.headers[0] = "Other"
    table.rows[0] = [CENSORED_SENTINEL, None]
    table.rows[1].append(None)
    result = score_case(expected, actual)["end_to_end"]
    assert result["cells_correct"] == 5
    assert result["cells_total"] == 10
    assert result["redactions_correct"] == 0
    assert result["redactions_expected"] == result["redactions_false"] == 1


def test_card_fields_and_misplaced_marker() -> None:
    expected = answer("credential")
    expected.extracted_credentials[0].id_number = CENSORED_SENTINEL
    actual = expected.model_copy(deep=True)
    card = actual.extracted_credentials[0]
    card.id_number = None
    card.full_name = CENSORED_SENTINEL
    card.nationality = "Extra"
    scores = score_case(expected, actual)
    for stage in ("model", "end_to_end"):
        result = scores[stage]
        assert result["fields_correct"] == 2
        assert result["fields_total"] == 5
        assert result["redactions_correct"] == 0
        assert result["redactions_expected"] == result["redactions_false"] == 1
    assert scores["joiner"]["redactions_correct"] == 1


@pytest.mark.parametrize(("name", "metric", "total"), [("redacted", "cells", 9), ("credential", "fields", 4)])
def test_wrong_block_type(name: str, metric: str, total: int) -> None:
    expected = answer(name)
    actual = expected.model_copy(deep=True)
    actual.pages[0].blocks[0].block_type = BlockType.TEXT_PARAGRAPH
    result = score_case(expected, actual)["model"]
    assert result[f"{metric}_total"] == total
    assert result[f"{metric}_correct"] == 0
    assert result["redactions_correct"] == 0


def test_redacted_cell_in_all_stages() -> None:
    expected = answer("redacted")
    scores = score_case(expected, expected)
    for stage in ("model", "joiner", "end_to_end"):
        assert scores[stage]["redactions_correct"] == scores[stage]["redactions_expected"] == 1
        assert scores[stage]["redactions_false"] == 0


def test_control_scores_postprocessor_output_on_expected_pages() -> None:
    expected = answer("split")
    actual = expected.model_copy(deep=True)
    actual.pages.pop()
    broken = expected.model_copy(deep=True)
    broken.unified_tables.clear()
    with patch.object(DocumentPostprocessor, "process", return_value=broken) as process:
        scores = score_case(expected, actual)
    process.assert_called_once_with(expected.document_id, expected.filename, expected.pages)
    assert scores["joiner"]["joins_correct"] == scores["joiner"]["cells_correct"] == 0
    assert scores["end_to_end"]["joins_correct"] == 1
