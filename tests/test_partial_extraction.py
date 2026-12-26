"""Document processing when the model fails on individual pages."""

from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from docustruct.main import app
from docustruct.schemas.document import BlockType, DocumentBlock, PageExtraction, TablePayload, TableSplitMetadata
from docustruct.services.vision_extractor import ExtractionModelError, VisionExtractorService
from tests.test_api import create_synthetic_pdf

client = TestClient(app)
PROCESS = "/api/v1/documents/process"


def table_page(number: int) -> PageExtraction:
    table = TablePayload(
        headers=["Item"],
        rows=[[str(number)]],
        split_metadata=TableSplitMetadata(
            table_id=f"table_{number}",
            is_continuation=number == 3,
            continuation_of_id="table_1" if number == 3 else None,
            has_subsequent_continuation=number == 1,
        ),
    )
    block = DocumentBlock(reading_order_index=1, block_type=BlockType.TABLE, table_data=table)
    return PageExtraction(page_number=number, blocks=[block])


def test_partial_result_preserves_page_gaps_and_only_complete_retry_is_cached(monkeypatch):
    files = {"file": ("synthetic.pdf", create_synthetic_pdf(4), "application/pdf")}
    failures = {2, 4}

    async def extract(page_number, **kwargs):
        if page_number in failures:
            raise ExtractionModelError("private provider text")
        return table_page(page_number)

    mock = AsyncMock(side_effect=extract)
    monkeypatch.setattr(VisionExtractorService, "aextract_page", mock)
    response = client.post(PROCESS, files=files)
    assert response.status_code == 200
    assert "private provider text" not in response.text
    result = response.json()
    assert result["status"] == "partial_success"
    assert result["errors"] == [
        {"code": "page_extraction_failed", "message": f"Could not extract page {number}."} for number in (2, 4)
    ]
    data = result["data"]
    assert data["failed_pages"] == [2, 4]
    assert [page["page_number"] for page in data["pages"]] == [1, 3]
    assert data["total_pages"] == result["metrics"]["total_pages_processed"] == 2
    assert [table["rows"] for table in data["unified_tables"]] == [[["1"]], [["3"]]]

    failures.clear()
    for cache_status in ("MISS", "HIT"):
        retry = client.post(PROCESS, files=files)
        assert retry.status_code == 200
        assert retry.headers["X-Cache-Status"] == cache_status
        assert retry.json()["status"] == "success"
        assert retry.json()["errors"] == []
        assert retry.json()["data"]["failed_pages"] == []
        assert retry.json()["data"]["total_pages"] == 4
        assert mock.await_count == 8


def test_all_pages_failed_returns_safe_error(monkeypatch, caplog):
    mock = AsyncMock(side_effect=ExtractionModelError("private provider text"))
    monkeypatch.setattr(VisionExtractorService, "aextract_page", mock)
    files = {"file": ("synthetic.pdf", create_synthetic_pdf(2), "application/pdf")}
    response = client.post(PROCESS, files=files)
    assert response.status_code == 502
    assert response.json() == {"code": "extraction_failed", "message": "Could not extract any pages."}
    assert "private provider text" not in response.text
    assert "private provider text" not in caplog.text
