"""Joins the tables that are split across pages or blocks, without calling the model.

Two tables are joined only when the match is certain. No value is dropped or moved in silence.
Headers, captions, cells and table ids are document content, so they are never logged.

A join by position is valid only because of two assumptions:
a part without headers has the columns of the part just before it,
and two halves of a wide table with the same number of rows have them in the same order.
"""

import logging
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from docustruct.schemas.document import (
    BlockType,
    DocumentBlock,
    PageExtraction,
    TableJoin,
    TableJoinReason,
    TablePayload,
    TableSplitType,
    TableWarning,
    TableWarningCode,
    UnifiedTable,
)

logger = logging.getLogger("docustruct.table_joiner")

Row = list[str | None]

_PART = re.compile(r"[^\W_]+|\S")  # a run of letters and digits, or one other character
_INFERRED_HEADER = re.compile(r"(?:(?:col|columna|column|campo|field|c) ?)?(\d+)")
_DOCUMENT_FIELDS = ("document_title", "document_date", "folio_or_id", "issuing_entity")


def _words(text: str | None) -> tuple[str, ...]:
    """Words of a text, in lowercase and without accents.

    Symbols that change what a column measures, "%", "#" and the currency ones, are words too.
    """
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return tuple(
        part
        for part in _PART.findall(plain.lower())
        if part.isalnum() or part in "%#" or unicodedata.category(part) == "Sc"
    )


def _header_keys(headers: Sequence[str | None]) -> list[tuple[str, ...]]:
    # A header made only of other symbols, such as "✓" or "?", has no words and is compared as written.
    return [_words(header) or ((header or "").strip(),) for header in headers]


def _names(headers: Sequence[str | None]) -> list[tuple[str, ...]]:
    """The names a row of headers shows, in no particular order. Blank cells are not names."""
    return sorted(key for key in _header_keys(headers) if key != ("",))


def _moves_names(headers: Sequence[str | None], row: Sequence[str | None]) -> bool:
    """True if `row` shows at least two names of `headers` in columns that are not theirs.

    One such cell can be data, such as "Total". Two look like headers in another order, even with unread cells.
    """
    keys, names = _header_keys(headers), set(_names(headers))
    moved = [key for index, key in enumerate(_header_keys(row)) if key in names and keys[index : index + 1] != [key]]
    return len(moved) >= 2


def _is_inferred(header: str, position: int) -> bool:
    """True for an empty header or a numbered name, such as "Col_2", in its own position."""
    if not header.strip():
        return True
    match = _INFERRED_HEADER.fullmatch(" ".join(_words(header)))
    return match is not None and match[1].lstrip("0") == str(position)


def _has_real_headers(headers: Sequence[str]) -> bool:
    return not all(_is_inferred(header, position) for position, header in enumerate(headers, start=1))


def _column_order(headers: Sequence[str], other: Sequence[str | None]) -> Sequence[int] | None:
    """Position in `other` of each column of `headers`, or None if they are not certainly the same."""
    keys, other_keys = _header_keys(headers), _header_keys(other)
    if keys == other_keys:
        return range(len(keys))
    # With a repeated name in another order, it is unknown which column is which.
    if sorted(keys) != sorted(other_keys) or len(set(keys)) != len(keys):
        return None
    return [other_keys.index(key) for key in keys]


def _pad(cells: Row, width: int) -> Row:
    return cells + [None] * (width - len(cells))


def _pick(row: Row, columns: Sequence[int]) -> Row:
    return [row[i] if i < len(row) else None for i in columns]


def _rows_in_parent_order(
    parent: TablePayload, child: TablePayload, by_position: bool
) -> tuple[list[Row], bool, TableJoinReason] | None:
    """Rows of `child` arranged as the columns of `parent`, or None if they cannot be added.

    The flag says whether `child` had the columns in that order. Cells beyond the columns stay at the end of their row.
    """
    headers: Sequence[str | None] = child.headers
    rows = child.rows
    if not _has_real_headers(child.headers):
        if not (rows and _names(rows[0]) == _names(parent.headers)):
            width = len(child.headers) or max(map(len, rows), default=0)
            if not (by_position and rows and width == len(parent.headers)) or _moves_names(parent.headers, rows[0]):
                return None
            return rows, True, TableJoinReason.CONTINUATION_BY_POSITION
        if len(_names(rows[0])) == 1 and _header_keys(rows[0]) != _header_keys(parent.headers):
            return None  # one name in another column can be a header or data
        headers, rows = rows[0], rows[1:]  # the first row is the header

    if rows and _moves_names(headers, rows[0]):
        return None  # the header and the row below it contradict each other
    order = _column_order(parent.headers, headers) if _has_real_headers(parent.headers) else None
    if order is None:
        return None
    arranged = [_pick(row, order) + row[len(order) :] for row in rows]
    return arranged, list(order) == list(range(len(order))), TableJoinReason.MATCHING_HEADERS


def _name_columns(table: TablePayload) -> None:
    """Names the columns of a table without headers, as many as the cells of its first row."""
    if not table.headers and table.rows:
        table.headers = [f"Col_{position}" for position in range(1, len(table.rows[0]) + 1)]


def _column_texts(rows: list[Row], column: int) -> list[str]:
    """Cells of a column as compared between halves: no outer spaces, and a missing or null cell is empty."""
    return [(row[column] or "").strip() if column < len(row) else "" for row in rows]


def _add_columns(parent: TablePayload, child: TablePayload) -> set[int]:
    """Adds the columns of the other half of a wide table, which must have the same number of rows.

    A column with a name of the table is dropped if its values are the same. If not, it is added,
    and the rows where the values differ are returned. Extra cells of both halves stay at the end.
    """
    _name_columns(parent)
    _name_columns(child)
    width = len(parent.headers)
    keys = _header_keys(parent.headers)
    added: list[int] = []
    differing: set[int] = set()
    for column, (header, key) in enumerate(zip(child.headers, _header_keys(child.headers), strict=True)):
        name = header
        if header == f"Col_{column + 1}":
            name = f"Col_{len(parent.headers) + 1}"  # the placeholder the model is asked for, not text of the page
        elif not _is_inferred(header, column + 1) and key in keys:
            values = _column_texts(child.rows, column)
            same_name = [_column_texts(parent.rows, i) for i, other in enumerate(keys) if other == key]
            if values in same_name:
                continue
            differing.update(i for i, (a, b) in enumerate(zip(same_name[0], values, strict=True)) if a != b)
        added.append(column)
        parent.headers.append(name)

    parent.rows = [
        _pad(left[:width], width) + _pick(right, added) + left[width:] + right[len(child.headers) :]
        for left, right in zip(parent.rows, child.rows, strict=True)
    ]
    return differing


@dataclass
class _Piece:
    """A table as found on a page, with the blocks around it in reading order."""

    table: TablePayload
    page: int
    before: list[DocumentBlock]
    after: list[DocumentBlock]
    rejection: TableWarningCode | None = None

    @property
    def is_marked(self) -> bool:
        metadata = self.table.split_metadata
        return metadata.is_continuation or metadata.split_type != TableSplitType.NONE

    @property
    def document_values(self) -> set[tuple[str, tuple[str, ...]]]:
        """Values of the page headers that identify a document."""
        return {
            (name, _words(value))
            for block in self.before + self.after
            if block.block_type == BlockType.HEADER_METADATA and block.header_data
            for name in _DOCUMENT_FIELDS
            if (value := getattr(block.header_data, name))
        }


@dataclass
class _Joined:
    """A table of the result and what is known about its last piece."""

    table: UnifiedTable
    ids: set[str] = field(default_factory=set)  # ids the model gave to its pieces
    last_page: int = 0
    in_order: bool = True  # a piece without headers is known to have the columns of the table, in order
    ends_page: bool = False  # only footer notes follow it on that page
    document_values: set[tuple[str, tuple[str, ...]]] = field(default_factory=set)  # of the headers of that page
    warnings: defaultdict[TableWarningCode, set[int]] = field(default_factory=lambda: defaultdict(set))  # rows

    def record_join(self, page: int, reason: TableJoinReason) -> None:
        self.table.joins.append(TableJoin(from_page=self.last_page, to_page=page, reason=reason))
        if page != self.last_page:
            self.table.source_pages.append(page)

    def update(self, piece: _Piece) -> None:
        self.last_page = piece.page
        self.ends_page = all(block.block_type == BlockType.FOOTER_NOTE for block in piece.after)
        self.document_values = piece.document_values


class _TableJoiner:
    """Receives the pieces in reading order and builds the tables of the result."""

    def __init__(self) -> None:
        self.tables: list[_Joined] = []
        self.last: _Joined | None = None  # the table that received the previous piece

    def add(self, piece: _Piece, position: int) -> None:
        table = piece.table
        if (
            table.rows
            and _has_real_headers(table.headers)
            and _header_keys(table.rows[0]) == _header_keys(table.headers)
        ):
            table.rows = table.rows[1:]  # repeated header
        raw_id = table.split_metadata.table_id
        parent = self._join_marked(piece) if piece.is_marked else self._join_unmarked(piece)
        if parent is None:
            parent = self._start_table(piece, position)
        else:
            metadata = table.split_metadata
            parent.table.split_metadata.has_subsequent_continuation = metadata.has_subsequent_continuation
        parent.ids.add(raw_id)
        parent.update(piece)
        self.last = parent

    def _start_table(self, piece: _Piece, position: int) -> _Joined:
        metadata = piece.table.split_metadata
        metadata.is_continuation = False
        metadata.continuation_of_id = None
        metadata.split_type = TableSplitType.NONE

        used = {joined.table.split_metadata.table_id for joined in self.tables}
        while metadata.table_id in used:
            metadata.table_id += f"_p{piece.page}_b{position}"

        table = UnifiedTable.model_construct(
            caption=piece.table.caption,
            headers=piece.table.headers,
            rows=piece.table.rows,
            split_metadata=metadata,
            source_pages=[piece.page],
        )
        # A first row that moves the names of the headers leaves unknown which columns these are.
        # After an uneven half, it is unknown which half continues.
        contradicts_itself = bool(table.rows) and _moves_names(table.headers, table.rows[0])
        joined = _Joined(table, in_order=not contradicts_itself and piece.rejection != TableWarningCode.UNEVEN_HALVES)
        if piece.rejection:
            joined.warnings[piece.rejection] = set()  # about the whole table
        self.tables.append(joined)
        return joined

    def _named(self, table_id: str | None, page: int) -> _Joined | None:
        """Latest table with that id whose last piece is on that page."""
        return next((j for j in reversed(self.tables) if table_id in j.ids and j.last_page == page), None)

    def _join_marked(self, piece: _Piece) -> _Joined | None:
        piece.rejection = TableWarningCode.JOIN_REJECTED
        metadata = piece.table.split_metadata
        horizontal = metadata.split_type == TableSplitType.HORIZONTAL_CONTINUATION
        recent = self.last if self.last and self.last.last_page >= piece.page - 1 else None

        # The model saw both tables of a page, so that id is reliable.
        if same_page := self._named(metadata.continuation_of_id, piece.page):
            if horizontal:
                return self._join_halves(same_page, piece)
            return self._join_rows(same_page, piece, by_position=same_page is recent)

        # The model does not see the previous page, so that id is a guess.
        previous = self._named(metadata.continuation_of_id, piece.page - 1)
        if horizontal:
            parent = previous or recent
            return self._join_halves(parent, piece) if parent else None

        if recent and self._join_rows(recent, piece, by_position=True):
            return recent
        return self._join_rows(previous, piece, by_position=False) if previous else None

    def _join_unmarked(self, piece: _Piece) -> _Joined | None:
        parent = self.last
        # Any earlier table of this page would be the last one, so this also means it is the first of its page.
        if parent is None or parent.last_page != piece.page - 1:
            return None
        # A new title, date, folio or entity starts another document.
        if not piece.document_values <= parent.document_values:
            return None
        if parent.table.split_metadata.has_subsequent_continuation:
            return self._join_rows(parent, piece, by_position=True)

        caption = _words(piece.table.caption)
        continues_the_page = (
            parent.ends_page
            and all(block.block_type == BlockType.HEADER_METADATA for block in piece.before)
            and (not caption or caption == _words(parent.table.caption))
        )
        return self._join_rows(parent, piece, by_position=False) if continues_the_page else None

    def _join_rows(self, parent: _Joined, piece: _Piece, by_position: bool) -> _Joined | None:
        # Every join by position goes through here.
        arranged = _rows_in_parent_order(parent.table, piece.table, by_position and parent.in_order)
        if arranged is None:
            piece.rejection = TableWarningCode.JOIN_REJECTED
            return None
        rows, parent.in_order, reason = arranged
        parent.record_join(piece.page, reason)
        parent.table.rows += rows
        return parent

    def _join_halves(self, parent: _Joined, piece: _Piece) -> _Joined | None:
        # With the same headers these are more rows, whatever the model said.
        if self._join_rows(parent, piece, by_position=False):
            return parent
        headers = piece.table.headers
        # The same headers are never new columns, even if the rows could not be added.
        if _has_real_headers(headers) and _column_order(parent.table.headers, headers) is not None:
            return None
        if len(piece.table.rows) != len(parent.table.rows):
            piece.rejection = TableWarningCode.UNEVEN_HALVES
            return None
        if differing := _add_columns(parent.table, piece.table):
            parent.warnings[TableWarningCode.DIFFERENT_REPEATED_COLUMN].update(differing)
        parent.record_join(piece.page, TableJoinReason.HORIZONTAL_EQUAL_ROW_COUNT)
        parent.in_order = False  # a later piece without headers may not follow the new columns
        return parent


def _make_rectangular(table: TablePayload) -> list[int]:
    """Gives every row the same width, adding a column for each extra cell. Returns the rows that had them."""
    _name_columns(table)
    columns = len(table.headers)
    with_extra_cells = [index for index, row in enumerate(table.rows) if len(row) > columns]
    width = max([columns, *map(len, table.rows)])
    table.headers += [f"Col_{position}" for position in range(columns + 1, width + 1)]
    table.rows = [_pad(row, width) for row in table.rows]
    return with_extra_cells


def join_tables(pages: list[PageExtraction]) -> tuple[list[UnifiedTable], list[TableWarning]]:
    """Returns the joined tables and their warnings. The pages are not changed."""
    joiner = _TableJoiner()
    pieces = 0
    for page in sorted(pages, key=lambda p: p.page_number):
        blocks = sorted(page.blocks, key=lambda b: b.reading_order_index)
        position = 0
        for index, block in enumerate(blocks):
            if block.block_type != BlockType.TABLE or block.table_data is None:
                continue
            position += 1
            table = block.table_data.model_copy(deep=True)
            joiner.add(_Piece(table, page.page_number, blocks[:index], blocks[index + 1 :]), position)
        pieces += position

    for joined in joiner.tables:
        if with_extra_cells := _make_rectangular(joined.table):
            joined.warnings[TableWarningCode.EXTRA_CELLS].update(with_extra_cells)
    tables = [joined.table for joined in joiner.tables]
    warnings = [
        TableWarning(code=code, table_id=joined.table.split_metadata.table_id, rows=sorted(rows))
        for joined in joiner.tables
        for code, rows in joined.warnings.items()
    ]
    logger.info("Joined %d table pieces into %d tables, with %d warnings", pieces, len(tables), len(warnings))
    return tables, warnings
