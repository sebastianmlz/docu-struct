"""Unit tests for DocumentPostprocessor tabular reconciliation and entity consolidation."""

import pytest

from docustruct.schemas.document import (
    CENSORED_SENTINEL,
    BlockType,
    DocumentBlock,
    HeaderMetadataPayload,
    IdentityCredentialPayload,
    PageExtraction,
    StampSignaturePayload,
    TablePayload,
    TableSplitMetadata,
    TableSplitType,
)
from docustruct.services.postprocessor import DocumentPostprocessor


def test_vertical_table_stitching_multi_page():
    """Joins a table split vertically between page 1 and page 2."""
    postprocessor = DocumentPostprocessor()

    # Page 1: rows 1 and 2, marked as continuing
    table_p1 = TablePayload(
        caption="Nómina General de Empleados",
        headers=["ID", "Nombre", "Departamento", "Sueldo"],
        rows=[
            ["001", "Ana Gómez", "Finanzas", "$2500"],
            ["002", "Juan Soto", "TI", "$3000"],
        ],
        split_metadata=TableSplitMetadata(
            table_id="table_emp_1",
            has_subsequent_continuation=True,
        ),
    )

    page_1 = PageExtraction(
        page_number=1,
        blocks=[
            DocumentBlock(
                reading_order_index=1,
                block_type=BlockType.TABLE,
                table_data=table_p1,
            )
        ],
    )

    # Page 2: rows 3 and 4, declared continuation of table_emp_1
    table_p2 = TablePayload(
        caption="Nómina (Continuación Página 2)",
        headers=["ID", "Nombre", "Departamento", "Sueldo"],
        rows=[
            ["003", "Carlos Silva", "Ventas", "$2200"],
            ["004", "Elena Torres", "Operaciones", "$2800"],
        ],
        split_metadata=TableSplitMetadata(
            table_id="table_emp_1_part2",
            is_continuation=True,
            continuation_of_id="table_emp_1",
            split_type=TableSplitType.VERTICAL_CONTINUATION,
            has_subsequent_continuation=False,
        ),
    )

    page_2 = PageExtraction(
        page_number=2,
        blocks=[
            DocumentBlock(
                reading_order_index=1,
                block_type=BlockType.TABLE,
                table_data=table_p2,
            )
        ],
    )

    result = postprocessor.process("doc-123", "nomina.pdf", [page_1, page_2])

    assert len(result.unified_tables) == 1
    unified = result.unified_tables[0]
    assert unified.split_metadata.table_id == "table_emp_1"
    assert len(unified.rows) == 4
    assert unified.rows[0][1] == "Ana Gómez"
    assert unified.rows[2][1] == "Carlos Silva"
    assert unified.rows[3][1] == "Elena Torres"
    assert unified.split_metadata.has_subsequent_continuation is False


def test_horizontal_table_stitching_columns():
    """Joins a table split horizontally (the remaining columns are in the block below)."""
    postprocessor = DocumentPostprocessor()

    # Block 1: first columns
    table_left = TablePayload(
        caption="Matriz de Evaluación",
        headers=["RUT", "Nombre"],
        rows=[
            ["11.111.111-1", "Persona A"],
            ["22.222.222-2", "Persona B"],
        ],
        split_metadata=TableSplitMetadata(table_id="table_eval_1"),
    )

    # Block 2: extra columns that continue table_eval_1
    table_right = TablePayload(
        caption="Matriz de Evaluación (Columnas de Puntaje)",
        headers=["Puntaje Técnico", "Resultado Final"],
        rows=[
            ["95/100", "Aprobado"],
            ["82/100", "Aprobado"],
        ],
        split_metadata=TableSplitMetadata(
            table_id="table_eval_1_cols",
            is_continuation=True,
            continuation_of_id="table_eval_1",
            split_type=TableSplitType.HORIZONTAL_CONTINUATION,
        ),
    )

    page = PageExtraction(
        page_number=1,
        blocks=[
            DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_left),
            DocumentBlock(reading_order_index=2, block_type=BlockType.TABLE, table_data=table_right),
        ],
    )

    result = postprocessor.process("doc-eval", "evaluacion.pdf", [page])

    assert len(result.unified_tables) == 1
    unified = result.unified_tables[0]
    assert unified.headers == ["RUT", "Nombre", "Puntaje Técnico", "Resultado Final"]
    assert len(unified.rows) == 2
    assert unified.rows[0] == ["11.111.111-1", "Persona A", "95/100", "Aprobado"]
    assert unified.rows[1] == ["22.222.222-2", "Persona B", "82/100", "Aprobado"]


def test_heuristic_vertical_continuation_without_explicit_id():
    """The fallback heuristic joins a table to an open previous one with the same columns."""
    postprocessor = DocumentPostprocessor()

    table_p1 = TablePayload(
        caption="Tabla de Gastos",
        headers=["Item", "Monto"],
        rows=[["Papelería", "$50"]],
        split_metadata=TableSplitMetadata(
            table_id="t1",
            has_subsequent_continuation=True,
        ),
    )

    # The model set is_continuation=True but left out or got wrong continuation_of_id
    table_p2 = TablePayload(
        caption="Gastos Cont.",
        headers=["Item", "Monto"],
        rows=[["Transporte", "$120"]],
        split_metadata=TableSplitMetadata(
            table_id="t2",
            is_continuation=True,
            continuation_of_id=None,
        ),
    )

    p1 = PageExtraction(
        page_number=1, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p1)]
    )
    p2 = PageExtraction(
        page_number=2, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p2)]
    )

    result = postprocessor.process("doc-gastos", "gastos.pdf", [p1, p2])

    assert len(result.unified_tables) == 1
    assert len(result.unified_tables[0].rows) == 2
    assert result.unified_tables[0].rows[1][0] == "Transporte"


def test_censorship_detection_and_column_padding_defense():
    """Detects censored content and handles short rows in continued tables."""
    postprocessor = DocumentPostprocessor()

    table_p1 = TablePayload(
        caption="Contrato Confidencial",
        headers=["Cláusula", "Monto", "Beneficiario"],
        rows=[
            ["1.1", "$100.000", "Empresa X"],
        ],
        split_metadata=TableSplitMetadata(table_id="t_conf", has_subsequent_continuation=True),
    )

    # Row with a censored cell and fewer columns than expected
    table_p2 = TablePayload(
        caption="Contrato Confidencial Cont.",
        headers=["Cláusula", "Monto", "Beneficiario"],
        rows=[
            ["1.2", CENSORED_SENTINEL],  # The 3rd column is missing (it must be filled with None)
        ],
        split_metadata=TableSplitMetadata(
            table_id="t_conf_part2",
            is_continuation=True,
            continuation_of_id="t_conf",
        ),
    )

    p1 = PageExtraction(
        page_number=1, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p1)]
    )
    p2 = PageExtraction(
        page_number=2, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p2)]
    )

    result = postprocessor.process("doc-censor", "confidencial.pdf", [p1, p2])

    assert result.has_censored_content is True
    assert len(result.unified_tables) == 1
    # The second row was padded without raising IndexError
    assert len(result.unified_tables[0].rows[1]) == 3
    assert result.unified_tables[0].rows[1][1] == CENSORED_SENTINEL
    assert result.unified_tables[0].rows[1][2] is None


def test_credential_and_signature_aggregation_and_deduplication():
    """Collects credentials and signatures across pages and removes duplicate credentials."""
    postprocessor = DocumentPostprocessor()

    cred_1 = IdentityCredentialPayload(full_name="Pedro Soto", id_number="15.111.222-3")
    cred_duplicate = IdentityCredentialPayload(full_name="pedro soto", id_number="15.111.222-3")
    cred_2 = IdentityCredentialPayload(full_name="María Rojas", id_number="19.333.444-5")

    sig_1 = StampSignaturePayload(signer_name="Abogado Notario", has_stamp_or_seal=True)
    sig_2 = StampSignaturePayload(signer_name="Ministro de Fe", has_physical_signature=True)

    header = HeaderMetadataPayload(document_title="Certificado de Acreditación", folio_or_id="CERT-8877")

    p1 = PageExtraction(
        page_number=1,
        blocks=[
            DocumentBlock(reading_order_index=1, block_type=BlockType.HEADER_METADATA, header_data=header),
            DocumentBlock(reading_order_index=2, block_type=BlockType.IDENTITY_CREDENTIAL, credential_data=cred_1),
            DocumentBlock(reading_order_index=3, block_type=BlockType.STAMP_SIGNATURE, signature_data=sig_1),
        ],
    )

    p2 = PageExtraction(
        page_number=2,
        blocks=[
            DocumentBlock(
                reading_order_index=1, block_type=BlockType.IDENTITY_CREDENTIAL, credential_data=cred_duplicate
            ),
            DocumentBlock(reading_order_index=2, block_type=BlockType.IDENTITY_CREDENTIAL, credential_data=cred_2),
            DocumentBlock(reading_order_index=3, block_type=BlockType.STAMP_SIGNATURE, signature_data=sig_2),
        ],
    )

    result = postprocessor.process("doc-cred", "credenciales.pdf", [p1, p2])

    assert result.global_metadata.document_title == "Certificado de Acreditación"
    assert result.global_metadata.folio_or_id == "CERT-8877"
    # Duplicate credentials: Pedro Soto is on p1 and p2 with the same ID
    assert len(result.extracted_credentials) == 2
    ids = [c.id_number for c in result.extracted_credentials]
    assert "15.111.222-3" in ids
    assert "19.333.444-5" in ids
    # All signatures are kept
    assert len(result.extracted_signatures) == 2


def test_different_headers_rejected_as_independent_tables():
    """The PRUEBA.pdf case: tables with incompatible headers must not be joined vertically."""
    postprocessor = DocumentPostprocessor()

    table_p1 = TablePayload(
        headers=["ID", "PRODUCTO", "NOMBRE"],
        rows=[
            ["1234", "AAA", "A"],
            ["2", "BBB", "B"],
            ["3", "CCC", "C"],
        ],
        split_metadata=TableSplitMetadata(
            table_id="table_1",
            is_continuation=False,
            has_subsequent_continuation=False,
        ),
    )

    # The model wrongly set is_continuation=True towards table_1
    table_p2 = TablePayload(
        headers=["PRECIO", "STOCK"],
        rows=[
            ["2", "1231"],
            ["1", "12312"],
            ["23", "124"],
        ],
        split_metadata=TableSplitMetadata(
            table_id="table_1",  # Same ID, made up by the model
            is_continuation=True,
            continuation_of_id="table_1",
            split_type=TableSplitType.VERTICAL_CONTINUATION,
            has_subsequent_continuation=False,
        ),
    )

    p1 = PageExtraction(
        page_number=1, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p1)]
    )
    p2 = PageExtraction(
        page_number=2, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p2)]
    )

    result = postprocessor.process("doc-prueba", "PRUEBA.pdf", [p1, p2])

    # The result is 2 separate tables
    assert len(result.unified_tables) == 2

    # Table 1: products
    t1 = result.unified_tables[0]
    assert t1.headers == ["ID", "PRODUCTO", "NOMBRE"]
    assert len(t1.rows) == 3
    assert t1.rows[0] == ["1234", "AAA", "A"]

    # Table 2: prices and stock (with a new unique ID)
    t2 = result.unified_tables[1]
    assert t2.headers == ["PRECIO", "STOCK"]
    assert len(t2.rows) == 3
    assert t2.rows[0] == ["2", "1231"]
    assert t2.split_metadata.table_id != t1.split_metadata.table_id
    assert t2.split_metadata.is_continuation is False


def test_vertical_continuation_without_repeated_headers():
    """Continues a split table when page 2 starts with data and does not repeat the headers."""
    postprocessor = DocumentPostprocessor()

    table_p1 = TablePayload(
        caption="Inventario Parte 1",
        headers=["SKU", "Descripción", "Ubicación"],
        rows=[
            ["A01", "Tornillo 3mm", "Estante 1"],
            ["A02", "Tuerca 3mm", "Estante 1"],
        ],
        split_metadata=TableSplitMetadata(
            table_id="t_inv",
            has_subsequent_continuation=True,
        ),
    )

    # Page 2 starts with rows and has no real headers (or inferred Col_1, Col_2...)
    table_p2 = TablePayload(
        caption=None,
        headers=["Col_1", "Col_2", "Col_3"],
        rows=[
            ["A03", "Arandela 3mm", "Estante 2"],
            ["A04", "Clavo 2pulg", "Estante 3"],
        ],
        split_metadata=TableSplitMetadata(
            table_id="t_inv_cont",
            is_continuation=True,
            continuation_of_id="t_inv",
            split_type=TableSplitType.VERTICAL_CONTINUATION,
        ),
    )

    p1 = PageExtraction(
        page_number=1, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p1)]
    )
    p2 = PageExtraction(
        page_number=2, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p2)]
    )

    result = postprocessor.process("doc-inv", "inventario.pdf", [p1, p2])

    assert len(result.unified_tables) == 1
    unified = result.unified_tables[0]
    assert unified.headers == ["SKU", "Descripción", "Ubicación"]
    assert len(unified.rows) == 4
    assert unified.rows[2] == ["A03", "Arandela 3mm", "Estante 2"]
    assert unified.rows[3] == ["A04", "Clavo 2pulg", "Estante 3"]


def test_vertical_continuation_with_fuzzy_matching_headers_and_dedup():
    """Joins vertically when headers differ in accents or spaces, and drops a header row the model put in row 0."""
    postprocessor = DocumentPostprocessor()

    table_p1 = TablePayload(
        headers=["CÓDIGO", "DESCRIPCIÓN", "MONTO NETO"],
        rows=[["C1", "Item A", "100"]],
        split_metadata=TableSplitMetadata(table_id="t_fact", has_subsequent_continuation=True),
    )

    # Page 2 repeats the headers with small accent and space differences
    # and also has the header row as row 0 of rows
    table_p2 = TablePayload(
        headers=["codigo", "descripcion ", "monto neto"],
        rows=[
            ["CÓDIGO", "DESCRIPCIÓN", "MONTO NETO"],  # Row duplicated by the OCR
            ["C2", "Item B", "200"],
        ],
        split_metadata=TableSplitMetadata(
            table_id="t_fact_p2",
            is_continuation=True,
            continuation_of_id="t_fact",
            split_type=TableSplitType.VERTICAL_CONTINUATION,
        ),
    )

    p1 = PageExtraction(
        page_number=1, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p1)]
    )
    p2 = PageExtraction(
        page_number=2, blocks=[DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_p2)]
    )

    result = postprocessor.process("doc-fact", "factura.pdf", [p1, p2])

    assert len(result.unified_tables) == 1
    unified = result.unified_tables[0]
    # The duplicate header row in row 0 was dropped
    assert len(unified.rows) == 2
    assert unified.rows[0] == ["C1", "Item A", "100"]
    assert unified.rows[1] == ["C2", "Item B", "200"]


def test_multiple_independent_tables_same_page():
    """Two unrelated tables on the same page stay separate."""
    postprocessor = DocumentPostprocessor()

    table_a = TablePayload(
        caption="Resumen de Ventas",
        headers=["Zona", "Ventas"],
        rows=[["Norte", "5000"], ["Sur", "3000"]],
        split_metadata=TableSplitMetadata(table_id="t_resumen"),
    )

    table_b = TablePayload(
        caption="Detalle de Gastos",
        headers=["Categoría", "Gasto"],
        rows=[["Viáticos", "800"], ["Insumos", "1200"]],
        split_metadata=TableSplitMetadata(table_id="t_gastos"),
    )

    p1 = PageExtraction(
        page_number=1,
        blocks=[
            DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table_a),
            DocumentBlock(reading_order_index=2, block_type=BlockType.TABLE, table_data=table_b),
        ],
    )

    result = postprocessor.process("doc-same-page", "reporte.pdf", [p1])

    assert len(result.unified_tables) == 2
    assert result.unified_tables[0].split_metadata.table_id == "t_resumen"
    assert result.unified_tables[1].split_metadata.table_id == "t_gastos"


def test_horizontal_continuation_isolated_from_older_pages_with_same_local_id():
    """A horizontal continuation on page 3 resolves to the table on its own page.

    It must not join a table on page 1 that has the same local ID ('table_2').
    """
    postprocessor = DocumentPostprocessor()

    # Page 1: table_1 and an unrelated table_2 (price and stock)
    p1_t1 = TablePayload(
        headers=["ID", "PRODUCTO"],
        rows=[["PRD-01", "Servidor"]],
        split_metadata=TableSplitMetadata(table_id="table_1"),
    )
    p1_t2 = TablePayload(
        headers=["PRECIO_USD", "STOCK_DISPONIBLE", "UBICACIÓN_BODEGA"],
        rows=[["$ 3,450.00", "12", "Rack A"]],
        split_metadata=TableSplitMetadata(table_id="table_2"),
    )
    p1 = PageExtraction(
        page_number=1,
        blocks=[
            DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=p1_t1),
            DocumentBlock(reading_order_index=2, block_type=BlockType.TABLE, table_data=p1_t2),
        ],
    )

    # Page 3: table with local ID 'table_2' and horizontal continuation 'table_3' (continuation_of_id='table_2')
    p3_t2 = TablePayload(
        headers=["RUT", "NOMBRE", "CARGO"],
        rows=[["15.234.887-2", "Ricardo", "Cloud"]],
        split_metadata=TableSplitMetadata(table_id="table_2"),
    )
    p3_t3 = TablePayload(
        headers=["EVAL_Q1", "EVAL_Q2", "RESULTADO_GLOBAL"],
        rows=[["94.5%", "96.2%", "APROBADO"]],
        split_metadata=TableSplitMetadata(
            table_id="table_3",
            is_continuation=True,
            continuation_of_id="table_2",
            split_type=TableSplitType.HORIZONTAL_CONTINUATION,
        ),
    )
    p3 = PageExtraction(
        page_number=3,
        blocks=[
            DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=p3_t2),
            DocumentBlock(reading_order_index=2, block_type=BlockType.TABLE, table_data=p3_t3),
        ],
    )

    result = postprocessor.process("doc-cross-scope", "evaluacion.pdf", [p1, p3])

    # There are exactly 3 unified tables:
    # 1. p1_t1 (2 columns)
    # 2. p1_t2 (3 columns) - untouched, without the evaluation columns
    # 3. p3_t2 + p3_t3 (6 columns: RUT, NOMBRE, CARGO, EVAL_Q1, EVAL_Q2, RESULTADO_GLOBAL)
    assert len(result.unified_tables) == 3

    # Table 2 of page 1 is untouched
    t2_p1 = result.unified_tables[1]
    assert t2_p1.headers == ["PRECIO_USD", "STOCK_DISPONIBLE", "UBICACIÓN_BODEGA"]
    assert len(t2_p1.rows[0]) == 3

    # The joined table of page 3 has its 6 columns
    t_unified_p3 = result.unified_tables[2]
    assert t_unified_p3.headers == ["RUT", "NOMBRE", "CARGO", "EVAL_Q1", "EVAL_Q2", "RESULTADO_GLOBAL"]
    assert len(t_unified_p3.rows[0]) == 6
    assert t_unified_p3.rows[0] == ["15.234.887-2", "Ricardo", "Cloud", "94.5%", "96.2%", "APROBADO"]


@pytest.mark.parametrize("second_page", [1, 2], ids=["same_page", "two_pages"])
@pytest.mark.parametrize(
    ("first", "second", "expected_count"),
    [
        pytest.param((None, None), (None, None), 2, id="no_fields"),
        pytest.param(("  ", ""), ("  ", ""), 2, id="blank_fields"),
        pytest.param((CENSORED_SENTINEL, CENSORED_SENTINEL), (CENSORED_SENTINEL, CENSORED_SENTINEL), 2, id="covered"),
        pytest.param(("15.111.222-K", "Pedro Soto"), (" 15.111.222-k ", "  PEDRO SOTO "), 1, id="same_card"),
        pytest.param(("15.111.222-3", None), ("15.111.222-3", None), 1, id="same_number_only"),
        pytest.param(("15.111.222-3", None), ("15.111.222-3", "Pedro Soto"), 2, id="name_only_on_second"),
        pytest.param(("15.111.222-3", "Pedro Soto"), ("19.333.444-5", "Pedro Soto"), 2, id="same_name"),
        pytest.param(
            (f"15.111.{CENSORED_SENTINEL}", None), (f"15.111.{CENSORED_SENTINEL}", None), 2, id="partly_covered"
        ),
    ],
)
def test_credential_is_a_duplicate_only_when_there_is_data_to_compare(first, second, expected_count, second_page):
    cards = [IdentityCredentialPayload(id_number=number, full_name=name) for number, name in (first, second)]
    blocks = [
        DocumentBlock(reading_order_index=index, block_type=BlockType.IDENTITY_CREDENTIAL, credential_data=card)
        for index, card in enumerate(cards, start=1)
    ]
    if second_page == 1:
        pages = [PageExtraction(page_number=1, blocks=blocks)]
    else:
        pages = [PageExtraction(page_number=number, blocks=[block]) for number, block in enumerate(blocks, start=1)]

    result = DocumentPostprocessor().process("doc-cards", "cards.pdf", pages)

    assert result.extracted_credentials == cards[:expected_count]


def _page(*blocks: dict, number: int = 1, notices: tuple[str, ...] = ()) -> PageExtraction:
    ordered = [{"reading_order_index": index, **block} for index, block in enumerate(blocks, start=1)]
    return PageExtraction.model_validate({"page_number": number, "blocks": ordered, "visual_anomalies": notices})


def _paragraph(content: str, censored: bool = False) -> dict:
    data = {"content": content, "contains_censored_content": censored}
    return {"block_type": BlockType.TEXT_PARAGRAPH, "text_data": data}


def _id_card(name: str, censored: bool = False) -> dict:
    data = {"full_name": name, "is_censored": censored}
    return {"block_type": BlockType.IDENTITY_CREDENTIAL, "credential_data": data}


def _table(header: str, cell: str) -> dict:
    data = {"headers": [header], "rows": [[cell]], "split_metadata": {"table_id": "t1"}}
    return {"block_type": BlockType.TABLE, "table_data": data}


_STAMP = {"block_type": BlockType.STAMP_SIGNATURE, "signature_data": {"stamp_text": f"Notaría {CENSORED_SENTINEL}"}}


@pytest.mark.parametrize(
    ("pages", "expected"),
    [
        pytest.param([_page(notices=("Tachadura con plumón",))], True, id="notice_without_blocks"),
        pytest.param(
            [_page(), _page(number=2, notices=("Baja resolución", "Zona bloqueada"))], True, id="notice_on_page_2"
        ),
        pytest.param([_page(notices=("Text CENSORED with a black bar",))], True, id="notice_in_capitals"),
        pytest.param([_page(notices=("Barra de censura",))], True, id="notice_censura"),
        pytest.param([_page(_paragraph(f"Monto: {CENSORED_SENTINEL}"))], True, id="marker_in_paragraph"),
        pytest.param([_page(_id_card(CENSORED_SENTINEL))], True, id="marker_in_id_card"),
        pytest.param([_page(_table(CENSORED_SENTINEL, "1"))], True, id="marker_in_table_header"),
        pytest.param([_page(_table("Monto", CENSORED_SENTINEL))], True, id="marker_in_table_cell"),
        pytest.param([_page(_STAMP)], True, id="marker_in_stamp"),
        pytest.param([_page(_id_card("Pedro Soto", censored=True))], True, id="id_card_flag"),
        pytest.param(
            [_page(), _page(_paragraph("Uno"), _paragraph("Dos", censored=True), number=2)],
            True,
            id="paragraph_flag",
        ),
        pytest.param(
            [_page(_paragraph("Uno"), _id_card("Pedro Soto"), _table("Monto", "1"), notices=("Baja resolución",))],
            False,
            id="no_redaction",
        ),
    ],
)
def test_document_is_censored_when_any_page_shows_it(pages, expected):
    result = DocumentPostprocessor().process("doc-redacted", "redacted.pdf", pages)

    assert result.has_censored_content is expected
