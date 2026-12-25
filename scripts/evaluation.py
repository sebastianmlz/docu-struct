"""Score the synthetic dataset without reading files or calling a model."""

from collections.abc import Sequence
from itertools import combinations

from docustruct.schemas.document import (
    CENSORED_SENTINEL,
    BlockType,
    DocumentExtractionResult,
    IdentityCredentialPayload,
    TablePayload,
)
from docustruct.services.postprocessor import DocumentPostprocessor

type Positions = dict[tuple[int, int, int, int] | tuple[int, int, str], str | None]


def _positions(document: DocumentExtractionResult, raw: bool) -> tuple[Positions, Positions]:
    cells: Positions = {}
    fields: Positions = {}

    def collect(page: int, tables: Sequence[TablePayload], cards: list[IdentityCredentialPayload]) -> None:
        for index, table in enumerate(tables):
            rows: list[list[str | None]] = [list(table.headers), *table.rows]
            for row, values in enumerate(rows):
                for column, value in enumerate(values):
                    cells[page, index, row, column] = value
        for index, card in enumerate(cards):
            for key, value in card.model_dump(exclude_none=True, exclude={"raw_ocr_text", "is_censored"}).items():
                fields[page, index, key] = value

    if raw:
        for page in document.pages:
            collect(
                page.page_number,
                [b.table_data for b in page.blocks if b.block_type == BlockType.TABLE and b.table_data],
                [
                    b.credential_data
                    for b in page.blocks
                    if b.block_type == BlockType.IDENTITY_CREDENTIAL and b.credential_data
                ],
            )
    else:
        collect(0, document.unified_tables, document.extracted_credentials)
    return cells, fields


def _values(table: TablePayload) -> set[str]:
    return {value for row in table.rows for value in row if value and value != CENSORED_SENTINEL}


def _joins(expected: DocumentExtractionResult, actual: DocumentExtractionResult) -> dict[str, int]:
    fragments = [
        _values(b.table_data)
        for page in expected.pages
        for b in page.blocks
        if b.block_type == BlockType.TABLE and b.table_data
    ]
    evidence = [values.difference(*fragments[:i], *fragments[i + 1 :]) for i, values in enumerate(fragments)]

    def pairs(document: DocumentExtractionResult) -> set[tuple[int, int]]:
        joined: set[tuple[int, int]] = set()
        for table in document.unified_tables:
            values = _values(table)
            present = [i for i, keys in enumerate(evidence) if len(keys & values) * 2 > len(keys)]
            joined.update(combinations(present, 2))
        return joined

    wanted, found = pairs(expected), pairs(actual)
    return {
        "joins_correct": len(wanted & found),
        "joins_expected": len(wanted),
        "joins_false": len(found - wanted),
    }


def _score(expected: DocumentExtractionResult, actual: DocumentExtractionResult, *, raw: bool) -> dict[str, int]:
    counts = {"redactions_correct": 0, "redactions_expected": 0, "redactions_false": 0}
    for label, wanted, found in zip(
        ("cells", "fields"), _positions(expected, raw), _positions(actual, raw), strict=True
    ):
        counts[f"{label}_total"] = len(wanted.keys() | found.keys())
        counts[f"{label}_correct"] = len(wanted.items() & found.items())
        hidden = {key for key, value in wanted.items() if value == CENSORED_SENTINEL}
        detected = {key for key, value in found.items() if value == CENSORED_SENTINEL}
        counts["redactions_correct"] += len(hidden & detected)
        counts["redactions_expected"] += len(hidden)
        counts["redactions_false"] += len(detected - hidden)
    if not raw:
        counts.update(_joins(expected, actual))
    return counts


def score_control(expected: DocumentExtractionResult) -> dict[str, int]:
    control = DocumentPostprocessor().process(expected.document_id, expected.filename, expected.pages)
    return _score(expected, control, raw=False)


def score_case(expected: DocumentExtractionResult, actual: DocumentExtractionResult) -> dict[str, dict[str, int]]:
    """Return counts for raw extraction, postprocessing the answers, and the full pipeline."""
    return {
        "model": _score(expected, actual, raw=True),
        "joiner": score_control(expected),
        "end_to_end": _score(expected, actual, raw=False),
    }
